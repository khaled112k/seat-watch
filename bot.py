"""
seat-watch — مراقبة مقاعد ويبوك عن طريق بيانات seatcloud (بدون لقطات شاشة)

الفكرة:
  1) يفتح صفحة الحجز في متصفح، والصفحة نفسها تجيب hold_token.
  2) يلتقط طلب items من api.seatcloud.com (قائمة المقاعد المتاحة).
  3) يفك الرد: XOR مع اسم الحدث ثم gzip، فيطلع JSON.
  4) يجمع availableCount لكل مربع (section).
  5) إذا مربع مراقَب كان صفر وصار فيه تذاكر يرسل تنبيه تيليجرام.
  6) يجدد الصفحة كل ~9 دقائق (لأن hold_token مؤقت 10 دقائق).

الإعدادات كلها في settings.txt
الأسرار (GitHub Secrets أو متغيرات بيئة):
  TG_TOKEN, TG_CHAT_ID, WEBOOK_STATE (اختياري),
  TWOCAPTCHA_API_KEY (اختياري), PROXY_SERVER, PROXY_USERNAME, PROXY_PASSWORD (اختياري)
"""

import base64
import gzip
import json
import os
import random
import re
import string
import sys
import time
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from urllib.parse import urlparse

RIYADH = timezone(timedelta(hours=3))
HERE = os.path.dirname(os.path.abspath(__file__))
STATE_FILE = os.path.join(HERE, "state.json")

TWOCAPTCHA_API_KEY = os.environ.get("TWOCAPTCHA_API_KEY", "").strip()
TURNSTILE_RE = re.compile(
    r"turnstile|cf-turnstile|challenges\.cloudflare\.com/turnstile|فحص أمني سريع|quick security check|verify you are human",
    re.I,
)

TURNSTILE_HOOK_INIT_JS = r"""() => {
  window.__cfTsInfo = window.__cfTsInfo || {};
  const wrapTurnstile = (ts) => {
    if (!ts || ts.__wrapped) return ts;
    ts.__wrapped = true;
    if (typeof ts.render === 'function') {
      const origRender = ts.render.bind(ts);
      ts.render = function(container, params) {
        if (params && typeof params === 'object') {
          if (params.sitekey) window.__cfTsInfo.sitekey = params.sitekey;
          if (typeof params.callback === 'function') window.__cfTsInfo.callback = params.callback;
          if (typeof params.callback === 'string' && typeof window[params.callback] === 'function') {
            window.__cfTsInfo.callback = window[params.callback];
          }
        }
        return origRender(container, params);
      };
    }
    return ts;
  };
  let _ts = window.turnstile;
  if (_ts) wrapTurnstile(_ts);
  try {
    Object.defineProperty(window, 'turnstile', {
      configurable: true,
      get() { return _ts; },
      set(v) { _ts = wrapTurnstile(v); }
    });
  } catch (_) {}
}"""

COOKIE_DISMISS_JS = r"""() => {
  const words = ['accept', 'agree', 'allow', 'close', 'got it', 'ok', 'موافق', 'قبول', 'إغلاق', 'حسناً', 'حسنا'];
  for (const btn of document.querySelectorAll('button, [role="button"]')) {
    const r = btn.getBoundingClientRect();
    if (r.width <= 0 || r.height <= 0) continue;
    const t = (btn.innerText || btn.getAttribute('aria-label') || '').trim().toLowerCase();
    if (!t || t.length > 40) continue;
    if (words.some(w => t === w || t.startsWith(w + ' '))) {
      try { btn.click(); } catch (_) {}
    }
  }
}"""

TURNSTILE_SITEKEY_JS = r"""() => {
  if (window.__cfTsInfo && window.__cfTsInfo.sitekey) {
    return window.__cfTsInfo.sitekey;
  }
  const selectors = [
    '[data-sitekey]',
    '.cf-turnstile',
    '[id*="turnstile"]',
    '[class*="turnstile"]',
    'iframe[src*="turnstile"]',
    'iframe[src*="challenges.cloudflare.com"]'
  ];
  for (const sel of selectors) {
    for (const el of document.querySelectorAll(sel)) {
      const k = el.getAttribute('data-sitekey');
      if (k && k.trim()) return k.trim();
      const src = el.getAttribute('src') || el.getAttribute('data-src') || '';
      if (src) {
        try {
          const u = new URL(src, location.href);
          const qk = u.searchParams.get('sitekey') || u.searchParams.get('k');
          if (qk && qk.trim()) return qk.trim();
          const m = src.match(/\/turnstile\/v0\/(?:api\.js|b|h|g)\/[^/]+\/([^/?#]+)/i)
            || src.match(/\/(0x[0-9A-Za-z_-]{10,})(?:\/|$|\?)/)
            || src.match(/[?&](?:sitekey|k)=([^&]+)/i);
          if (m && m[1]) return decodeURIComponent(m[1]).trim();
        } catch (_) {}
      }
    }
  }
  for (const sc of document.querySelectorAll('script[src]')) {
    const src = sc.getAttribute('src') || '';
    try {
      const qk = new URL(src, location.href).searchParams.get('sitekey');
      if (qk && qk.trim()) return qk.trim();
    } catch (_) {}
  }
  const html = document.documentElement ? document.documentElement.innerHTML : '';
  const mKey = html.match(/["']?data-sitekey["']?\s*[:=]\s*["']([0-9A-Za-z_-]{10,})["']/i)
    || html.match(/["']?sitekey["']?\s*[:=]\s*["'](0x[0-9A-Za-z_-]{8,})["']/i);
  if (mKey && mKey[1]) return mKey[1].trim();
  return null;
}"""

TURNSTILE_INJECT_JS = r"""(token) => {
  let applied = false;
  for (const inp of document.querySelectorAll('input[name="cf-turnstile-response"], textarea[name="cf-turnstile-response"], input[name*="turnstile"]')) {
    inp.value = token;
    inp.dispatchEvent(new Event('input', {bubbles: true}));
    inp.dispatchEvent(new Event('change', {bubbles: true}));
    applied = true;
  }
  if (window.__cfTsInfo && typeof window.__cfTsInfo.callback === 'function') {
    try {
      window.__cfTsInfo.callback(token);
      applied = true;
    } catch (_) {}
  }
  const host = document.querySelector('.cf-turnstile[data-callback], [data-sitekey][data-callback]');
  const cbName = host && host.getAttribute('data-callback');
  if (cbName && typeof window[cbName] === 'function') {
    window[cbName](token);
    applied = true;
  }
  return applied;
}"""

FIND_TURNSTILE_BOX_JS = r"""() => {
  const candidates = [
    ...document.querySelectorAll('iframe[src*="challenges.cloudflare.com"], iframe[src*="turnstile"], iframe[title*="Cloudflare"], iframe[title*="widget"], [data-sitekey], .cf-turnstile, [id*="cf-chl-widget"], [id*="turnstile"]')
  ];
  for (const el of candidates) {
    const r = el.getBoundingClientRect();
    if (r.width >= 30 && r.height >= 20 && r.top >= 0 && r.left >= 0) {
      return {x: r.left, y: r.top, width: r.width, height: r.height, tag: el.tagName};
    }
  }
  const walker = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT);
  let node;
  while ((node = walker.nextNode())) {
    const txt = (node.nodeValue || '').trim().toLowerCase();
    if (txt.includes('quick security check') || txt.includes('فحص أمني سريع')) {
      const parent = node.parentElement && node.parentElement.parentElement;
      if (parent) {
        for (const sub of parent.querySelectorAll('iframe, div')) {
          const r = sub.getBoundingClientRect();
          if (r.width >= 240 && r.width <= 420 && r.height >= 50 && r.height <= 90) {
            return {x: r.left, y: r.top, width: r.width, height: r.height, tag: 'TEXT_NEAR'};
          }
        }
      }
    }
  }
  return null;
}"""


def build_proxy():
    """يبني إعداد البروكسي من PROXY_SERVER و PROXY_USERNAME و PROXY_PASSWORD."""
    server = (os.environ.get("PROXY_SERVER") or "").strip()
    if not server:
        return None
    if "://" not in server:
        server = "http://" + server
    cfg = {"server": server}
    username = (os.environ.get("PROXY_USERNAME") or "").strip()
    password = (os.environ.get("PROXY_PASSWORD") or "").strip()
    if username:
        cfg["username"] = username
    if password:
        cfg["password"] = password
    return cfg


PROXY_CFG = build_proxy()


def proxy_for_2captcha():
    """يحوّل إعداد البروكسي لصيغة 2Captcha ليتطابق عنوان الـ IP مع المتصفح."""
    if not PROXY_CFG or not PROXY_CFG.get("server"):
        return None
    u = urlparse(PROXY_CFG["server"])
    ptype = (u.scheme or "HTTP").upper()
    if ptype not in ("HTTP", "HTTPS", "SOCKS4", "SOCKS5"):
        ptype = "HTTP"
    hostport = f"{u.hostname}:{u.port}" if u.port else (u.hostname or "")
    if not hostport:
        return None
    user, pwd = PROXY_CFG.get("username"), PROXY_CFG.get("password")
    uri = f"{user}:{pwd}@{hostport}" if (user and pwd) else hostport
    return {"type": ptype, "uri": uri}


def dismiss_cookies_fast(page):
    """يغلق نوافذ الكوكيز/الإشعارات البسيطة دون التأثير على منطق الصفحة."""
    try:
        page.evaluate(COOKIE_DISMISS_JS)
    except Exception:
        pass


def page_frames(page):
    out = []
    for fr in [page.main_frame] + list(page.frames):
        if fr not in out:
            out.append(fr)
    return out


def has_turnstile(page):
    """يتحقق من وجود تحدي Turnstile في الصفحة أو إطاراتها."""
    try:
        title = page.title()
        html = page.content()[:14000]
        body = (page.locator("body").inner_text(timeout=3000) or "")[:1500]
    except Exception:
        title, html, body = "", "", ""
    if TURNSTILE_RE.search(title + " " + body + " " + html):
        return True
    for fr in page_frames(page):
        try:
            f_url = (fr.url or "").lower()
            if "turnstile" in f_url or "challenges.cloudflare.com" in f_url:
                return True
            if TURNSTILE_RE.search(fr.content()[:6000]):
                return True
        except Exception:
            continue
    return False


def human_click_at(page, x, y):
    """يحرك الفأرة بشكل طبيعي ثم يضغط على الإحداثيات المطلوبة."""
    try:
        page.mouse.move(x - random.uniform(25, 60), y + random.uniform(-15, 15), steps=random.randint(6, 12))
        page.wait_for_timeout(random.randint(80, 180))
        page.mouse.move(x, y, steps=random.randint(4, 8))
        page.wait_for_timeout(random.randint(60, 140))
        page.mouse.down()
        page.wait_for_timeout(random.randint(45, 110))
        page.mouse.up()
        return True
    except Exception:
        return False


def click_turnstile_checkbox(page):
    """يضغط فعلياً على مربع التحقق 'Verify you are human' في Turnstile."""
    # 1) البحث عن إطار Cloudflare Turnstile والضغط في موضع مربع الاختيار داخل الإطار
    for sel in (
        'iframe[src*="challenges.cloudflare.com"]',
        'iframe[src*="turnstile"]',
        'iframe[title*="Cloudflare"]',
        'iframe[title*="widget"]',
        '[id*="cf-chl-widget"]',
        '[data-sitekey]',
        '.cf-turnstile',
    ):
        try:
            loc = page.locator(sel)
            cnt = loc.count()
            for i in range(min(cnt, 4)):
                el = loc.nth(i)
                if el.is_visible(timeout=400):
                    box = el.bounding_box(timeout=600)
                    if box and box["width"] >= 30 and box["height"] >= 20:
                        cx = box["x"] + min(28.0, box["width"] * 0.12)
                        cy = box["y"] + box["height"] * 0.5
                        if human_click_at(page, cx, cy):
                            print(f"تم النقر على مربع التحقق عند ({int(cx)}, {int(cy)})")
                            return True
        except Exception:
            continue

    # 2) محاولة تحديد الإحداثيات عبر JavaScript (يشمل البحث قرب نص Quick security check)
    try:
        box = page.evaluate(FIND_TURNSTILE_BOX_JS)
        if box and box.get("width", 0) >= 30 and box.get("height", 0) >= 20:
            cx = box["x"] + min(28.0, box["width"] * 0.12)
            cy = box["y"] + box["height"] * 0.5
            if human_click_at(page, cx, cy):
                print(f"تم النقر على مربع التحقق (JS) عند ({int(cx)}, {int(cy)})")
                return True
    except Exception:
        pass

    # 3) محاولة النقر على أي عنصر checkbox مرئي داخل الإطارات
    for fr in page_frames(page):
        for loc_fn in (
            lambda f=fr: f.locator('input[type="checkbox"]'),
            lambda f=fr: f.get_by_role("checkbox"),
            lambda f=fr: f.locator('.cb-i, .cb-lb, [class*="checkbox"], label'),
        ):
            try:
                loc = loc_fn()
                cnt = loc.count()
                for i in range(min(cnt, 5)):
                    el = loc.nth(i)
                    if el.is_visible(timeout=400):
                        box = el.bounding_box(timeout=500)
                        if box and box["width"] > 5 and box["height"] > 5:
                            cx = box["x"] + box["width"] / 2
                            cy = box["y"] + box["height"] / 2
                            if human_click_at(page, cx, cy):
                                print(f"تم النقر على checkbox داخل الإطار عند ({int(cx)}, {int(cy)})")
                                return True
            except Exception:
                continue
    return False


def solve_turnstile_if_present(page, fallback_url, try_2captcha=True):
    """يضغط على مربع التحقق في Turnstile، ويستخدم 2Captcha أيضاً عند توفره."""
    if not has_turnstile(page):
        return False

    # أولاً: النقر الفعلي على مربع التحقق "Verify you are human"
    clicked = click_turnstile_checkbox(page)
    if clicked:
        page.wait_for_timeout(3500)
        if not has_turnstile(page):
            return True

    if not try_2captcha:
        return clicked

    if not TWOCAPTCHA_API_KEY:
        print("تنبيه: ظهر Turnstile وتمت محاولة النقر، و TWOCAPTCHA_API_KEY غير مضبوط")
        return clicked

    try:
        from twocaptcha import TwoCaptcha
    except ImportError:
        print("تنبيه: مكتبة 2captcha-python غير مثبتة")
        return clicked

    sitekey = None
    for _ in range(5):
        for fr in page_frames(page):
            try:
                k = fr.evaluate(TURNSTILE_SITEKEY_JS)
                if k:
                    sitekey = k
                    break
            except Exception:
                continue
        if sitekey:
            break
        page.wait_for_timeout(1000)

    if not sitekey:
        print("تنبيه: تعذر العثور على Turnstile sitekey بعد النقر المباشر")
        return clicked

    try:
        kwargs = {"sitekey": sitekey, "url": page.url or fallback_url}
        px = proxy_for_2captcha()
        if px:
            kwargs["proxy"] = px
        res = TwoCaptcha(TWOCAPTCHA_API_KEY).turnstile(**kwargs)
        token = (res or {}).get("code")
    except Exception as e:
        print("فشل حل Turnstile عبر 2Captcha:", e)
        return clicked

    if not token:
        print("2Captcha لم يُرجع توكن Turnstile")
        return clicked

    for fr in page_frames(page):
        try:
            fr.evaluate(TURNSTILE_INJECT_JS, token)
        except Exception:
            continue
    dismiss_cookies_fast(page)
    page.wait_for_timeout(2500)
    return True


# ───────────────────────── الخطوة 1: قراءة الإعدادات ─────────────────────────
def load_settings(path=os.path.join(HERE, "settings.txt")):
    raw = {}
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            raw[k.strip()] = v.strip()

    secs = raw.get("المربعات", "الكل").strip()
    watch_all = secs in ("الكل", "all", "ALL", "*", "")
    sections = set() if watch_all else {s.strip().upper() for s in secs.split(",") if s.strip()}

    return {
        "url": raw["رابط_المباراة"],
        "name": raw.get("اسم_المباراة", "المباراة"),
        "watch_all": watch_all,
        "sections": sections,
        "interval": float(raw.get("الفحص_كل_ثانية", "5")),
        "start_hour": int(raw.get("ساعة_البداية", "0")),
        "end_hour": int(raw.get("ساعة_النهاية", "24")),
        "repeat_gap_min": float(raw.get("منع_التكرار_دقيقة", "30")),
        "min_increase": int(raw.get("تنبيه_عند_زيادة", "0")),
        "photo": raw.get("صورة_مع_التنبيه", "نعم").strip() in ("نعم", "yes", "1", "true"),
        "start_summary": raw.get("ملخص_عند_البداية", "نعم").strip() in ("نعم", "yes", "1", "true"),
    }


# ───────────────────────── الخطوة 2: فك بيانات seatcloud ─────────────────────────
def event_key_from_url(items_url):
    """اسم الحدث من الرابط: .../event/al-nassr-vs-al-hilal/items → al-nassr-vs-al-hilal"""
    path = urllib.parse.urlparse(items_url).path
    return path.split("/event/", 1)[1].split("/", 1)[0]


def decode_items(body: bytes, event_key: str):
    """الرد = gzip(JSON) معمول له XOR بمفتاح = اسم الحدث يتكرر."""
    if body[:1] in (b"[", b"{"):  # لو رجع JSON عادي
        return json.loads(body)
    key = event_key.encode()
    plain = bytes(b ^ key[i % len(key)] for i, b in enumerate(body))
    return json.loads(gzip.decompress(plain))


def count_by_section(items):
    """{المربع: عدد المتاح}"""
    out = {}
    for it in items:
        sec = str(it.get("section") or "?").strip().upper()
        n = it.get("availableCount") or 0
        out[sec] = out.get(sec, 0) + max(int(n), 0)
    return out


def fresh_trace_url(items_url):
    """يغيّر trace_id لكل طلب جديد مثل ما يسوي الموقع."""
    u = urllib.parse.urlparse(items_url)
    q = urllib.parse.parse_qsl(u.query, keep_blank_values=True)
    tid = f"{int(time.time()*1000)}-" + "".join(random.choices(string.ascii_lowercase + string.digits, k=11))
    q = [(k, tid if k == "trace_id" else v) for k, v in q]
    return urllib.parse.urlunparse(u._replace(query=urllib.parse.urlencode(q, safe=",")))


# ───────────────────────── الخطوة 3: منطق التنبيه ─────────────────────────
def find_new_drops(counts, state, settings, now):
    """
    يرجّع قائمة [(مربع, عدد)] اللي يستاهل تنبيه.
    state["prev"]       آخر عدد لكل مربع
    state["zero_since"] متى صار المربع صفر (epoch)
    state["alerted"]    مربعات أرسلنا لها تنبيه ولسى ما خلصت مدة منع التكرار
    """
    prev = state.setdefault("prev", {})
    zero_since = state.setdefault("zero_since", {})
    alerted = state.setdefault("alerted", {})
    first_run = not state.get("initialized")
    gap = settings["repeat_gap_min"] * 60

    watched = (set(counts) | set(prev)) if settings["watch_all"] else settings["sections"]
    drops = []

    for sec in sorted(watched):
        now_n = counts.get(sec, 0)
        old_n = prev.get(sec, 0)

        if now_n == 0:
            zero_since.setdefault(sec, now)
            # إذا ظل صفر مدة منع التكرار، نسمح بتنبيه جديد له
            if sec in alerted and now - zero_since[sec] >= gap:
                alerted.pop(sec, None)
        else:
            was_zero_for = now - zero_since.pop(sec, now) if old_n == 0 else 0
            if first_run:
                pass  # أول فحص: نسجل الوضع الحالي بدون تنبيه
            elif old_n == 0:
                if sec not in alerted or was_zero_for >= gap:
                    drops.append((sec, now_n))
                    alerted[sec] = now
            elif settings["min_increase"] > 0 and now_n - old_n >= settings["min_increase"]:
                drops.append((sec, now_n))
                alerted[sec] = now

        prev[sec] = now_n

    state["initialized"] = True
    return drops


def load_state():
    try:
        with open(STATE_FILE, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def save_state(state):
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False)


# ───────────────────────── الخطوة 4: تيليجرام ─────────────────────────
TG_TOKEN = os.environ.get("TG_TOKEN", "")
TG_CHAT_ID = os.environ.get("TG_CHAT_ID", "")


def tg_text(text):
    if not TG_TOKEN:
        print("[TG]", text)
        return
    data = urllib.parse.urlencode({"chat_id": TG_CHAT_ID, "text": text, "disable_web_page_preview": "true"}).encode()
    try:
        urllib.request.urlopen(f"https://api.telegram.org/bot{TG_TOKEN}/sendMessage", data, timeout=20)
    except Exception as e:
        print("tg_text failed:", e)


def tg_photo(png: bytes, caption):
    if not TG_TOKEN:
        print("[TG photo]", caption)
        return
    boundary = "----sw" + "".join(random.choices(string.ascii_letters, k=16))
    parts = []
    for k, v in (("chat_id", TG_CHAT_ID), ("caption", caption[:1000])):
        parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'.encode())
    parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="photo"; filename="map.png"\r\n'
                 f"Content-Type: image/png\r\n\r\n".encode() + png + b"\r\n")
    parts.append(f"--{boundary}--\r\n".encode())
    req = urllib.request.Request(f"https://api.telegram.org/bot{TG_TOKEN}/sendPhoto", data=b"".join(parts),
                                 headers={"Content-Type": f"multipart/form-data; boundary={boundary}"})
    try:
        urllib.request.urlopen(req, timeout=30)
    except Exception as e:
        print("tg_photo failed:", e)
        tg_text(caption)


def summary_texts(settings, counts):
    """رسالة البداية: المتاح الحين في المربعات المراقبة (مقسّمة لو طويلة)."""
    secs = counts if settings["watch_all"] else {k: counts.get(k, 0) for k in settings["sections"]}
    rows = sorted(secs.items(), key=lambda kv: (-kv[1], kv[0]))
    avail = [(k, v) for k, v in rows if v > 0]
    empty = [k for k, v in rows if v == 0]
    head = [f"✅ seat-watch بدأ المراقبة — {settings['name']}",
            f"المتاح الحين: {sum(v for _, v in avail)} تذكرة في {len(avail)} مربع", ""]
    body = [f"{k}: {v}" for k, v in avail]
    if empty:
        body += ["", "مربعات بدون تذاكر: " + "، ".join(empty)]
    msgs, cur = [], "\n".join(head)
    for line in body:
        if len(cur) + len(line) + 1 > 3800:
            msgs.append(cur); cur = ""
        cur += "\n" + line
    msgs.append(cur)
    return msgs


def alert_text(settings, drops):
    match_url = settings["url"].rsplit("/book", 1)[0]
    lines = [f"🎟 {settings['name']}", "تم طرح تذاكر", "", "المربعات المطروحة:"]
    lines += [f"• {sec} — {n} تذكرة" for sec, n in drops]
    lines += ["", "رابط المباراة:", match_url]
    return "\n".join(lines)


# ───────────────────────── الخطوة 5: المتصفح ─────────────────────────
SAMESITE = {"strict": "Strict", "lax": "Lax", "none": "None", "no_restriction": "None", "unspecified": "Lax"}


def load_webook_state(raw):
    """يقبل ملف Playwright أو كوكيز مصدّرة من Cookie-Editor ويحوّلها للصيغة الصحيحة."""
    raw = (raw or "").strip()
    if not raw:
        return None
    try:
        data = json.loads(raw)
    except Exception:
        print("WEBOOK_STATE غير صالح، نكمل بدونه")
        return None
    cookies = data if isinstance(data, list) else data.get("cookies", [])
    origins = [] if isinstance(data, list) else data.get("origins", [])
    fixed = []
    for c in cookies:
        if not c.get("name") or "value" not in c or not c.get("domain"):
            continue
        ck = {"name": c["name"], "value": str(c["value"]), "domain": c["domain"], "path": c.get("path") or "/",
              "httpOnly": bool(c.get("httpOnly", False)), "secure": bool(c.get("secure", False)),
              "sameSite": SAMESITE.get(str(c.get("sameSite") or "lax").lower(), "Lax")}
        exp = c.get("expires", c.get("expirationDate"))
        ck["expires"] = float(exp) if exp not in (None, "", -1) and not c.get("session") else -1
        if ck["sameSite"] == "None":
            ck["secure"] = True
        fixed.append(ck)
    return {"cookies": fixed, "origins": origins}


JS_FETCH = r"""async (u) => {
  const r = await fetch(u, {credentials: 'omit'});
  const b = new Uint8Array(await r.arrayBuffer());
  let s = ''; const C = 0x8000;
  for (let i = 0; i < b.length; i += C) s += String.fromCharCode.apply(null, b.subarray(i, i + C));
  return {status: r.status, b64: btoa(s)};
}"""


class Watcher:
    def __init__(self, pw, settings, headless):
        self.s = settings
        launch = dict(headless=headless, args=["--disable-blink-features=AutomationControlled"])
        if PROXY_CFG:
            launch["proxy"] = PROXY_CFG
        try:
            self.browser = pw.chromium.launch(channel="chrome", **launch)
        except Exception:
            self.browser = pw.chromium.launch(**launch)

        storage = load_webook_state(os.environ.get("WEBOOK_STATE", ""))
        self.ctx = self.browser.new_context(storage_state=storage, viewport={"width": 1400, "height": 1000},
                                            locale="ar-SA", timezone_id="Asia/Riyadh")
        self.ctx.add_init_script(TURNSTILE_HOOK_INIT_JS)
        self.page = self.ctx.new_page()
        self.items_url = None
        self.first_body = None
        self.loaded_at = 0
        self.page.on("response", self._on_response)

    def _on_response(self, resp):
        try:
            if "api.seatcloud.com" in resp.url and "/items" in resp.url and resp.status == 200:
                self.items_url = resp.url
                self.first_body = resp.body()
        except Exception:
            pass

    def open(self, timeout=120):
        """يفتح صفحة الحجز، يغلق الكوكيز، يضغط/يحل Turnstile إن ظهرت، ويستنى طلب items."""
        self.items_url, self.first_body = None, None
        self.page.goto(self.s["url"], wait_until="domcontentloaded", timeout=90_000)
        self.page.wait_for_timeout(2000)
        self.close_cookies()
        dismiss_cookies_fast(self.page)

        last_ts_attempt = 0.0
        used_2captcha = False
        end = time.time() + timeout
        while time.time() < end:
            if self.items_url:
                self.loaded_at = time.time()
                return True
            self.close_cookies()
            dismiss_cookies_fast(self.page)
            if has_turnstile(self.page) and (time.time() - last_ts_attempt >= 5.0):
                last_ts_attempt = time.time()
                solve_turnstile_if_present(self.page, self.s["url"], try_2captcha=(not used_2captcha))
                used_2captcha = True
                if self.items_url:
                    self.loaded_at = time.time()
                    return True
            self.page.wait_for_timeout(1000)
        return False

    def close_cookies(self):
        """يغلق نافذة الكوكيز (يضغط رفض غير الضرورية، أو القبول إذا ما لقى الرفض)."""
        for label in ("Reject all non-essential", "رفض جميع غير الضرورية", "رفض غير الضرورية",
                      "Reject all", "رفض الكل", "Accept all", "قبول الكل"):
            try:
                btn = self.page.get_by_role("button", name=label, exact=False).first
                if btn.is_visible(timeout=300):
                    btn.click(timeout=2000)
                    return True
            except Exception:
                pass
        return False

    def chart_frame(self):
        for fr in self.page.frames:
            if "seatcloud.com" in fr.url:
                return fr
        return None

    def fetch_items(self):
        """يرجّع (status, items أو None)."""
        if self.first_body is not None:  # أول رد بعد فتح الصفحة
            body, self.first_body = self.first_body, None
            return 200, decode_items(body, event_key_from_url(self.items_url))
        url = fresh_trace_url(self.items_url)
        fr = self.chart_frame()
        if fr is not None:
            res = fr.evaluate(JS_FETCH, url)
            status, body = res["status"], base64.b64decode(res["b64"])
        else:
            r = self.ctx.request.get(url, headers={"referer": "https://chart.seatcloud.com/"})
            status, body = r.status, r.body()
        if status != 200:
            return status, None
        return 200, decode_items(body, event_key_from_url(url))

    def screenshot(self):
        try:
            return self.page.screenshot(type="png")
        except Exception:
            return None

    def close(self):
        try:
            self.browser.close()
        except Exception:
            pass


# ───────────────────────── الخطوة 6: الحلقة الرئيسية ─────────────────────────
def in_window(s, now=None):
    h = (now or datetime.now(RIYADH)).hour
    return s["start_hour"] <= h < s["end_hour"]


def main():
    from playwright.sync_api import sync_playwright

    s = load_settings()
    headless = os.environ.get("HEADLESS", "1") != "0"
    run_minutes = float(os.environ.get("RUN_MINUTES", "0"))  # 0 = بدون حد
    stop_at = time.time() + run_minutes * 60 if run_minutes else float("inf")
    refresh_every = lambda: random.uniform(8 * 60, 9.5 * 60)

    if not in_window(s):
        print("خارج وقت المراقبة، خروج.")
        return

    state = load_state()
    print(f"مراقبة: {'الكل' if s['watch_all'] else ','.join(sorted(s['sections']))}")
    if PROXY_CFG:
        print(f"البروكسي: {PROXY_CFG['server']}")

    with sync_playwright() as pw:
        w = None
        fails = 0
        next_refresh = 0
        summary_sent = False
        try:
            w = Watcher(pw, s, headless)
            while time.time() < stop_at and in_window(s):
                # (أ) فتح أو تجديد الصفحة عشان hold_token جديد
                if w.items_url is None or time.time() >= next_refresh:
                    if not w.open():
                        fails += 1
                        shot = w.screenshot()
                        msg = f"⚠️ seat-watch: ما تحمّلت خريطة المقاعد (محاولة {fails}). يمكن فحص أمان Cloudflare أو انتهت كوكيز ويبوك."
                        if fails in (1, 3) or fails % 10 == 0:
                            tg_photo(shot, msg) if shot else tg_text(msg)
                        time.sleep(min(60 * fails, 600))
                        continue
                    if fails >= 1:
                        tg_text("✅ seat-watch: رجعت الخريطة تشتغل.")
                    fails = 0
                    next_refresh = time.time() + refresh_every()

                # (ب) جلب وفك قائمة المقاعد
                try:
                    status, items = w.fetch_items()
                except Exception as e:
                    print("خطأ في الجلب:", e)
                    status, items = -1, None
                if items is None:
                    print("status", status, "→ تجديد الصفحة")
                    next_refresh = 0
                    continue

                # (ج) المقارنة والتنبيه
                counts = count_by_section(items)
                if not summary_sent and s["start_summary"]:
                    for m in summary_texts(s, counts):
                        tg_text(m)
                    summary_sent = True
                drops = find_new_drops(counts, state, s, time.time())
                save_state(state)
                stamp = datetime.now(RIYADH).strftime("%H:%M:%S")
                print(f"{stamp} متاح {sum(counts.values())} في {sum(1 for v in counts.values() if v)} مربع"
                      + (f" | تنبيه: {drops}" if drops else ""))
                if drops:
                    text = alert_text(s, drops)
                    shot = w.screenshot() if s["photo"] else None
                    tg_photo(shot, text) if shot else tg_text(text)

                time.sleep(s["interval"] * random.uniform(0.85, 1.15))
        except Exception as e:
            tg_text(f"⚠️ seat-watch توقف بخطأ: {e}")
            raise
        finally:
            save_state(state)
            if w:
                w.close()


if __name__ == "__main__":
    sys.exit(main())
