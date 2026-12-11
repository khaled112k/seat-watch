"""
seat-watch — مراقبة مقاعد ويبوك عن طريق بيانات seatcloud (بدون لقطات شاشة)

الفكرة:
  1) يفتح صفحة الحجز في متصفح، والصفحة نفسها تجيب hold_token.
  2) يلتقط طلب items من api.seatcloud.com (قائمة المقاعد المتاحة).
  3) يفك الرد: XOR مع اسم الحدث ثم gzip، فيطلع JSON.
  4) يجمع availableCount لكل مربع (section).
  5) إذا مربع مراقَب كان صفر وصار فيه تذاكر يرسل تنبيه تيليجرام.
  6) يتناغم مع دورة الـ 10 دقائق في ويبوك لتجديد الجلسة بأقل توقف ممكن.

الإعدادات كلها في settings.txt
الأسرار (GitHub Secrets أو متغيرات بيئة):
  TG_TOKEN, TG_CHAT_ID, WEBOOK_STATE (اختياري),
  TWOCAPTCHA_API_KEY (مهم لتجاوز 600010), PROXY_SERVER, PROXY_USERNAME, PROXY_PASSWORD (اختياري)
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
# كل مباراة لها مجلد في matches/ فيه settings.txt و state.json (يحددها الـ workflow)
SETTINGS_FILE = os.path.join(HERE, os.environ.get("SETTINGS_FILE", "settings.txt"))
STATE_FILE = os.path.join(HERE, os.environ.get("STATE_FILE", "state.json"))
STATIC_CACHE_FILE = os.path.join(os.path.dirname(STATE_FILE), "static_cache.json.gz")

TWOCAPTCHA_API_KEY = os.environ.get("TWOCAPTCHA_API_KEY", "").strip()
FAST_2CAPTCHA = os.environ.get("FAST_2CAPTCHA", "1").strip() != "0"

VISIBLE_CHALLENGE_RE = re.compile(
    r"فحص أمني سريع|quick security check|verify you are human|تحقق أنك إنسان|verification failed|600010",
    re.I,
)

# كود يعمل داخل البيئة الرئيسية للصفحة (Main World) لاعتراض window.turnstile.render وتخزين callback
MAIN_WORLD_HOOK_SRC = r"""(function() {
  if (window.__cfTsHookInstalled) return;
  window.__cfTsHookInstalled = true;
  window.__cfTsInfo = window.__cfTsInfo || { widgets: [] };

  function resolveEl(container) {
    try {
      if (typeof container === 'string') return document.querySelector(container);
      if (container && typeof container.getBoundingClientRect === 'function') return container;
    } catch (_) {}
    return null;
  }

  function resolveCb(cb) {
    if (typeof cb === 'function') return cb;
    if (typeof cb === 'string' && typeof window[cb] === 'function') return window[cb];
    return null;
  }

  function wrapTurnstile(ts) {
    if (!ts || typeof ts.render !== 'function' || ts.__hooked) return ts;
    ts.__hooked = true;
    const origRender = ts.render.bind(ts);
    ts.render = function(container, params) {
      const el = resolveEl(container);
      const entry = { container: el, params: params || {} };
      if (el) window.__cfTsInfo.container = el;
      if (params && typeof params === 'object') {
        if (params.sitekey) {
          window.__cfTsInfo.sitekey = params.sitekey;
          entry.sitekey = params.sitekey;
        }
        const fn = resolveCb(params.callback);
        if (fn) {
          window.__cfTsInfo.callback = fn;
          entry.callback = fn;
        }
      }
      const wid = origRender(container, params);
      window.__cfTsInfo.widgetId = wid;
      entry.widgetId = wid;
      window.__cfTsInfo.widgets.push(entry);
      return wid;
    };
    return ts;
  }

  if (window.turnstile) {
    wrapTurnstile(window.turnstile);
  }
  let _ts = window.turnstile;
  try {
    Object.defineProperty(window, 'turnstile', {
      configurable: true,
      enumerable: true,
      get() { return _ts; },
      set(val) { _ts = wrapTurnstile(val); }
    });
  } catch (_) {}

  let checks = 0;
  const iv = setInterval(() => {
    if (window.turnstile && !window.turnstile.__hooked) {
      wrapTurnstile(window.turnstile);
    }
    if (++checks > 4000) clearInterval(iv);
  }, 15);
})();"""

# يحقن كود الاعتراض داخل Main World عبر وسم <script> لتجاوز عزل Patchright Isolated World
TURNSTILE_HOOK_JS = (
    "() => {\n"
    f"  const code = {json.dumps(MAIN_WORLD_HOOK_SRC)};\n"
    "  function inject() {\n"
    "    const root = document.head || document.documentElement;\n"
    "    if (!root) return false;\n"
    "    const s = document.createElement('script');\n"
    "    s.textContent = code;\n"
    "    root.appendChild(s);\n"
    "    s.remove();\n"
    "    return true;\n"
    "  }\n"
    "  if (!inject()) {\n"
    "    const obs = new MutationObserver(() => {\n"
    "      if (inject()) obs.disconnect();\n"
    "    });\n"
    "    obs.observe(document, { childList: true, subtree: true });\n"
    "  }\n"
    "}"
)

# إغلاق شريط الكوكيز فقط (بدون كلمة close/إغلاق حتى لا يضغط زر X الخاص بنافذة الحجز)
COOKIE_DISMISS_JS = r"""() => {
  const words = [
    'reject all non-essential', 'رفض جميع غير الضرورية', 'رفض غير الضرورية',
    'reject all', 'رفض الكل', 'accept all', 'قبول الكل',
    'accept cookies', 'قبول ملفات تعريف الارتباط'
  ];
  for (const btn of document.querySelectorAll('button, [role="button"]')) {
    const r = btn.getBoundingClientRect();
    if (r.width <= 0 || r.height <= 0) continue;
    const t = (btn.innerText || '').trim().toLowerCase();
    if (!t || t.length > 45) continue;
    if (words.some(w => t === w)) {
      try { btn.click(); } catch (_) {}
    }
  }
}"""

TURNSTILE_SITEKEY_JS = r"""() => {
  try {
    const root = document.head || document.documentElement;
    if (root) {
      const s = document.createElement('script');
      s.textContent = `(() => {
        const k = (window.__cfTsInfo && window.__cfTsInfo.sitekey) || '';
        if (k) document.documentElement.setAttribute('data-cf-ts-sk', k);
      })();`;
      root.appendChild(s);
      s.remove();
      const mwSk = document.documentElement.getAttribute('data-cf-ts-sk');
      document.documentElement.removeAttribute('data-cf-ts-sk');
      if (mwSk) return mwSk;
    }
  } catch (_) {}

  if (window.__cfTsInfo && window.__cfTsInfo.sitekey) {
    return window.__cfTsInfo.sitekey;
  }
  const selectors = [
    '[data-sitekey]',
    '.cf-turnstile',
    '[id*="turnstile"]',
    '[class*="turnstile"]',
    'iframe[src*="challenges.cloudflare.com"]',
    'iframe[src*="turnstile"]'
  ];
  for (const sel of selectors) {
    for (const el of document.querySelectorAll(sel)) {
      const k = el.getAttribute('data-sitekey');
      if (k && k.trim()) return k.trim();
      const src = el.getAttribute('src') || el.getAttribute('data-src') || '';
      const m = src.match(/\/(0x[0-9A-Za-z_-]{12,})(?:\/|$|\?)/);
      if (m && m[1]) return m[1];
    }
  }
  const html = document.documentElement ? document.documentElement.innerHTML : '';
  const mKey = html.match(/["']?(?:data-)?sitekey["']?\s*[:=]\s*["'](0x[0-9A-Za-z_-]{12,})["']/i);
  if (mKey && mKey[1]) return mKey[1].trim();
  return null;
}"""

# حقن التوكن داخل Main World + مسح شامل لشجرة مكونات React في Next.js (#__next) لتشغيل callback
MAIN_WORLD_INJECT_BODY = r"""(function(token) {
  let applied = false;
  let callbacks = 0;
  const calledFns = new Set();

  function safeCall(fn) {
    if (typeof fn !== 'function' || calledFns.has(fn)) return;
    calledFns.add(fn);
    try {
      fn(token);
      applied = true;
      callbacks++;
    } catch (_) {}
  }

  if (window.turnstile) {
    try { window.turnstile.getResponse = () => token; } catch (_) {}
  }

  for (const inp of document.querySelectorAll('input[name="cf-turnstile-response"], textarea[name="cf-turnstile-response"], input[name*="turnstile"]')) {
    inp.value = token;
    inp.dispatchEvent(new Event('input', {bubbles: true}));
    inp.dispatchEvent(new Event('change', {bubbles: true}));
    applied = true;
  }

  if (window.__cfTsInfo) {
    safeCall(window.__cfTsInfo.callback);
    if (Array.isArray(window.__cfTsInfo.widgets)) {
      for (const w of window.__cfTsInfo.widgets) {
        if (w) safeCall(w.callback);
      }
    }
  }

  function isTurnstileProps(props, fiberType) {
    if (!props || typeof props !== 'object') return false;
    if (props.siteKey || props.sitekey) return true;
    if (props.options && typeof props.options === 'object' && (props.options.sitekey || props.options.siteKey)) return true;
    const tName = (fiberType && (fiberType.displayName || fiberType.name)) || '';
    if (/turnstile|captcha|challenge/i.test(String(tName))) return true;
    for (const k of Object.keys(props)) {
      if (/turnstile|captcha/i.test(k) && typeof props[k] === 'function') return true;
    }
    return false;
  }

  function triggerFromProps(props) {
    if (!props || typeof props !== 'object') return;
    for (const fnName of ['onSuccess', 'onVerify', 'callback', 'onChange', 'onToken', 'onCaptchaSuccess', 'onTurnstileSuccess']) {
      safeCall(props[fnName]);
    }
    for (const k of Object.keys(props)) {
      if (/turnstile|captcha/i.test(k) && typeof props[k] === 'function') {
        safeCall(props[k]);
      }
    }
    if (props.options && typeof props.options === 'object') {
      safeCall(props.options.callback);
    }
  }

  // 1) فحص العناصر القريبة من حاوية Turnstile أو إطار Cloudflare
  const roots = [];
  if (window.__cfTsInfo && window.__cfTsInfo.container) roots.push(window.__cfTsInfo.container);
  for (const el of document.querySelectorAll('iframe[src*="challenges.cloudflare.com"], iframe[src*="turnstile"], [data-sitekey], .cf-turnstile, [id*="cf-chl-widget"]')) {
    let cur = el;
    for (let up = 0; cur && up < 8; up++, cur = cur.parentElement) {
      if (!roots.includes(cur)) roots.push(cur);
    }
  }
  for (const el of roots) {
    for (const k of Object.keys(el)) {
      if (k.startsWith('__reactProps$') || k.startsWith('__reactFiber$') || k.startsWith('__reactInternalInstance$')) {
        let obj = el[k];
        for (let depth = 0; obj && depth < 20; depth++) {
          const props = obj.memoizedProps || obj.pendingProps || obj;
          triggerFromProps(props);
          obj = obj.return;
        }
      }
    }
  }

  // 2) مسح شامل لشجرة ألياف React (#__next وجميع العناصر) للوصول لمكون Turnstile حتى لو كان داخل Shadow DOM مغلق
  const visited = new Set();
  const stack = [];
  const nextRoot = document.getElementById('__next') || document.body || document.documentElement;
  if (nextRoot) {
    for (const k of Object.keys(nextRoot)) {
      if (k.startsWith('__reactContainer$') || k.startsWith('__reactFiber$') || k.startsWith('__reactInternalInstance$')) {
        const val = nextRoot[k];
        if (val && typeof val === 'object') {
          stack.push(val.current || val);
        }
      }
    }
  }
  for (const el of document.querySelectorAll('div, section, form, main')) {
    for (const k of Object.keys(el)) {
      if (k.startsWith('__reactFiber$') || k.startsWith('__reactInternalInstance$')) {
        if (el[k]) stack.push(el[k]);
      }
    }
  }

  let steps = 0;
  while (stack.length > 0 && steps < 25000) {
    const fiber = stack.pop();
    if (!fiber || typeof fiber !== 'object' || visited.has(fiber)) continue;
    visited.add(fiber);
    steps++;

    for (const props of [fiber.memoizedProps, fiber.pendingProps]) {
      if (isTurnstileProps(props, fiber.type)) {
        triggerFromProps(props);
      }
    }

    if (fiber.child) stack.push(fiber.child);
    if (fiber.sibling) stack.push(fiber.sibling);
  }

  for (const host of document.querySelectorAll('[data-callback]')) {
    const cbName = host.getAttribute('data-callback');
    if (cbName && typeof window[cbName] === 'function') {
      safeCall(window[cbName]);
    }
  }

  return { applied, callbacks };
})"""

TURNSTILE_INJECT_JS = (
    "(token) => {\n"
    f"  const runner = {MAIN_WORLD_INJECT_BODY};\n"
    "  try {\n"
    "    const root = document.head || document.documentElement;\n"
    "    if (root) {\n"
    "      const s = document.createElement('script');\n"
    "      s.textContent = `(() => {\n"
    "        const res = (${runner.toString()})(${JSON.stringify(token)});\n"
    "        document.documentElement.setAttribute('data-cf-ts-res', JSON.stringify(res));\n"
    "      })();`;\n"
    "      root.appendChild(s);\n"
    "      s.remove();\n"
    "      const raw = document.documentElement.getAttribute('data-cf-ts-res');\n"
    "      document.documentElement.removeAttribute('data-cf-ts-res');\n"
    "      if (raw) return JSON.parse(raw);\n"
    "    }\n"
    "  } catch (_) {}\n"
    "  return runner(token);\n"
    "}"
)

FIND_TURNSTILE_BOX_JS = r"""() => {
  const c = window.__cfTsInfo && window.__cfTsInfo.container;
  if (c && typeof c.getBoundingClientRect === 'function') {
    const r = c.getBoundingClientRect();
    if (r.width >= 30 && r.height >= 20 && r.top >= 0 && r.left >= 0) {
      return {x: r.left, y: r.top, width: r.width, height: r.height, source: 'HOOK_CONTAINER'};
    }
  }
  for (const el of document.querySelectorAll('[data-sitekey], .cf-turnstile, [id*="cf-chl-widget"], iframe[src*="challenges.cloudflare.com"], iframe[src*="turnstile"]')) {
    const r = el.getBoundingClientRect();
    if (r.width >= 30 && r.height >= 20 && r.top >= 0 && r.left >= 0) {
      return {x: r.left, y: r.top, width: r.width, height: r.height, source: 'DIRECT'};
    }
  }
  const walker = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT);
  let node;
  while ((node = walker.nextNode())) {
    const txt = (node.nodeValue || '').trim().toLowerCase();
    if (txt.includes('quick security check') || txt.includes('فحص أمني سريع')) {
      const headingEl = node.parentElement;
      if (!headingEl) continue;
      const hr = headingEl.getBoundingClientRect();
      if (hr.width <= 0 || hr.height <= 0) continue;
      let cur = headingEl;
      for (let lvl = 0; lvl < 4 && cur; lvl++, cur = cur.parentElement) {
        for (const sub of cur.querySelectorAll('div, iframe')) {
          const r = sub.getBoundingClientRect();
          if (r.top >= hr.bottom - 2 && r.top <= hr.bottom + 40 && r.width >= 200 && r.width <= 450 && r.height >= 45 && r.height <= 95) {
            return {x: r.left, y: r.top, width: r.width, height: r.height, source: 'SIBLING_BOX'};
          }
        }
      }
      return {x: hr.left, y: hr.bottom + 14, width: 300, height: 65, source: 'HEADING_OFFSET'};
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
    """يغلق شريط الكوكيز فقط دون لمس زر إغلاق نافذة الحجز."""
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


def get_turnstile_status(page):
    """يرجع ('600010' عند فشل التحقق، 'VISIBLE' عند ظهور الصندوق، أو None)."""
    try:
        body = (page.locator("body").inner_text(timeout=2000) or "")[:2000]
        if "600010" in body or "verification failed" in body.lower():
            return "600010"
        if VISIBLE_CHALLENGE_RE.search(body):
            return "VISIBLE"
    except Exception:
        pass
    for fr in page_frames(page):
        u = (fr.url or "").lower()
        if "challenges.cloudflare.com" in u or "turnstile" in u:
            return "VISIBLE"
    return None


def is_404_page(page):
    """يتحقق إذا فتحت صفحة 404 (رابط منتهي أو مسار غير موجود)."""
    try:
        body = (page.locator("body").inner_text(timeout=2000) or "")[:800].lower()
        return "page not found" in body or "404" in body
    except Exception:
        return False


def human_click_at(page, x, y):
    """يحرك الفأرة بسرعة وطبيعية ثم يضغط على الإحداثيات المطلوبة."""
    try:
        page.mouse.move(x - random.uniform(25, 55), y + random.uniform(-15, 15), steps=random.randint(6, 10))
        page.wait_for_timeout(random.randint(60, 110))
        page.mouse.move(x, y, steps=random.randint(4, 8))
        page.wait_for_timeout(random.randint(50, 90))
        page.mouse.down()
        page.wait_for_timeout(random.randint(40, 80))
        page.mouse.up()
        return True
    except Exception:
        return False


def click_turnstile_checkbox(page, attempt=1):
    """يضغط على مربع التحقق 'Verify you are human'."""
    x_offset = 28.0 + ((attempt - 1) % 3) * 4.0

    for fr in page_frames(page):
        u = (fr.url or "").lower()
        if "challenges.cloudflare.com" in u or "turnstile" in u:
            try:
                fe = fr.frame_element()
                bb = fe.bounding_box()
                if bb and bb.get("width", 0) >= 30 and bb.get("height", 0) >= 20:
                    cx = bb["x"] + x_offset
                    cy = bb["y"] + (bb["height"] * 0.5)
                    if human_click_at(page, cx, cy):
                        print(f"[TS] محاولة {attempt}: نقر عبر frame_element عند ({int(cx)}, {int(cy)})")
                        return True
            except Exception:
                pass

    try:
        box = page.evaluate(FIND_TURNSTILE_BOX_JS)
        if box and box.get("width", 0) >= 30 and box.get("height", 0) >= 20:
            cx = box["x"] + x_offset
            cy = box["y"] + (box["height"] * 0.5)
            if human_click_at(page, cx, cy):
                print(f"[TS] محاولة {attempt}: نقر عبر ({box.get('source')}) عند ({int(cx)}, {int(cy)})")
                return True
    except Exception as e:
        print("[TS] خطأ في تحديد إحداثيات الصندوق:", e)

    for fr in page_frames(page):
        u = (fr.url or "").lower()
        if "challenges.cloudflare.com" in u or "turnstile" in u:
            try:
                cb = fr.locator('input[type="checkbox"], .cb-i, label, body').first
                cb.click(position={"x": int(x_offset), "y": 32}, timeout=1500, force=True)
                print(f"[TS] محاولة {attempt}: نقر داخل إطار Cloudflare مباشرة")
                return True
            except Exception:
                continue
    return False


def extract_turnstile_sitekey(page, captured_sitekey=None):
    """يستخرج sitekey من الشبكة أو رابط إطار Cloudflare أو hook الصفحة."""
    if captured_sitekey:
        return captured_sitekey
    for fr in page_frames(page):
        u = fr.url or ""
        if "challenges.cloudflare.com" in u or "turnstile" in u:
            m = re.search(r"/(0x[0-9A-Za-z_-]{12,})(?:/|$|\?)", u)
            if m:
                return m.group(1)

    for fr in page_frames(page):
        try:
            k = fr.evaluate(TURNSTILE_SITEKEY_JS)
            if k:
                return k
        except Exception:
            continue
    return None


def reset_turnstile_widgets(page):
    """يعيد ضبط عنصر Turnstile داخل Main World قبل محاولة حل جديدة إذا انتهت صلاحية التحدي."""
    for fr in page_frames(page):
        try:
            fr.evaluate("""() => {
              try {
                const root = document.head || document.documentElement;
                if (root) {
                  const s = document.createElement('script');
                  s.textContent = 'if (window.turnstile && typeof window.turnstile.reset === "function") window.turnstile.reset();';
                  root.appendChild(s);
                  s.remove();
                }
              } catch (_) {}
              if (window.turnstile && typeof window.turnstile.reset === 'function') window.turnstile.reset();
            }""")
        except Exception:
            continue


def solve_with_2captcha(page, fallback_url, captured_sitekey=None):
    """يحل تحدي Turnstile عبر 2Captcha بالبروكسي المطابق للمتصفح ويفعل callback في Main World.
    يرجع (ok: bool, callbacks_fired: int).
    """
    if not TWOCAPTCHA_API_KEY:
        print("[TS] تنبيه: ظهر خطأ 600010 ومفتاح TWOCAPTCHA_API_KEY غير مضبوط في GitHub Secrets")
        return False, 0

    try:
        from twocaptcha import TwoCaptcha
    except ImportError:
        print("[TS] تنبيه: مكتبة 2captcha-python غير مثبتة في requirements.txt")
        return False, 0

    sitekey = None
    for _ in range(8):
        sitekey = extract_turnstile_sitekey(page, captured_sitekey)
        if sitekey:
            break
        page.wait_for_timeout(300)

    if not sitekey:
        print("[TS] تعذر استخراج sitekey لـ 2Captcha")
        return False, 0

    t0 = time.time()
    print(f"[TS] إرسال التحدي إلى 2Captcha (sitekey={sitekey[:12]}...)...")
    try:
        kwargs = {"sitekey": sitekey, "url": page.url or fallback_url}
        px = proxy_for_2captcha()
        if px:
            kwargs["proxy"] = px
        res = TwoCaptcha(TWOCAPTCHA_API_KEY).turnstile(**kwargs)
        token = (res or {}).get("code")
    except Exception as e:
        print("[TS] فشل 2Captcha:", e)
        return False, 0

    if not token:
        print("[TS] 2Captcha لم يُرجع توكن")
        return False, 0

    total_cbs = 0
    for fr in page_frames(page):
        try:
            info = fr.evaluate(TURNSTILE_INJECT_JS, token)
            if isinstance(info, dict):
                total_cbs += int(info.get("callbacks") or 0)
        except Exception:
            continue
    print(f"[TS] تم استلام توكن 2Captcha خلال {time.time() - t0:.1f} ثانية وحقنه (callbacks={total_cbs})...")
    page.wait_for_timeout(1500)
    return True, total_cbs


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
    names = [] if watch_all else [s.strip().upper() for s in secs.split(",") if s.strip()]
    sections = {s for s in names if not s.endswith("*")}
    patterns = [s[:-1] for s in names if s.endswith("*")]  # C* = كل مربعات C

    return {
        "url": raw["رابط_المباراة"],
        "name": raw.get("اسم_المباراة", "المباراة"),
        "watch_all": watch_all,
        "sections": sections,
        "patterns": patterns,
        "interval": float(raw.get("الفحص_كل_ثانية", "5")),
        "peak_from": int(raw.get("ساعة_الذروة_من", "0")),
        "peak_to": int(raw.get("ساعة_الذروة_الى", "24")),
        "off_interval": float(raw.get("الفحص_خارج_الذروة", raw.get("الفحص_كل_ثانية", "5"))),
        "start_hour": int(raw.get("ساعة_البداية", "0")),
        "end_hour": int(raw.get("ساعة_النهاية", "24")),
        "repeat_gap_min": float(raw.get("منع_التكرار_دقيقة", "30")),
        "min_increase": int(raw.get("تنبيه_عند_زيادة", "0")),
        "photo": raw.get("صورة_مع_التنبيه", "نعم").strip() in ("نعم", "yes", "1", "true"),
        "start_summary": raw.get("ملخص_عند_البداية", "نعم").strip() in ("نعم", "yes", "1", "true"),
        "last_day": raw.get("آخر_يوم_للمراقبة", "").strip(),
        "kickoff": raw.get("بداية_المباراة", "").strip(),
        "stop_before": int(raw.get("إيقاف_قبل_المباراة_دقيقة", "60") or 60),
        "exclude": {x.strip().upper() for x in raw.get("مربعات_مستثناة", "").split(",") if x.strip()},
    }


def is_watched(sec, settings):
    """هل المربع ضمن المراقبة؟ (اسم كامل مثل C3، أو نمط مثل C* = كل مربعات C)"""
    if sec in settings.get("exclude", set()):
        return False  # مربع مستثنى: ما ننبه عليه
    if settings["watch_all"]:
        return True
    if sec in settings["sections"]:
        return True
    return any(re.fullmatch(re.escape(p) + r"\d+", sec) for p in settings.get("patterns", []))


def watched_names(settings, *dicts):
    names = set() if settings["watch_all"] else set(settings["sections"]) - settings.get("exclude", set())
    for d in dicts:
        names |= {k for k in d if is_watched(k, settings)}
    return names


def watch_label(settings):
    if settings["watch_all"]:
        ex = settings.get("exclude")
        return "الكل" + (f" ما عدا {'، '.join(sorted(ex))}" if ex else "")
    return "، ".join(sorted(settings["sections"]) + [p + "*" for p in settings.get("patterns", [])])


# ───────────────────────── الخطوة 2: فك بيانات seatcloud ─────────────────────────
def event_key_from_url(items_url):
    path = urllib.parse.urlparse(items_url).path
    return path.split("/event/", 1)[1].split("/", 1)[0]


def hold_token_from_url(items_url):
    """يستخرج قيمة hold_token فقط من الرابط حتى لا يتأثر مؤقت الفحص بتغيّر trace_id."""
    if not items_url:
        return ""
    return dict(urllib.parse.parse_qsl(urllib.parse.urlparse(items_url).query)).get("hold_token", "")


def decode_items(body: bytes, event_key: str):
    if body[:1] in (b"[", b"{"):
        return json.loads(body)
    key = event_key.encode()
    plain = bytes(b ^ key[i % len(key)] for i, b in enumerate(body))
    return json.loads(gzip.decompress(plain))


def count_by_section(items):
    out = {}
    for it in items:
        sec = str(it.get("section") or "?").strip().upper()
        n = it.get("availableCount") or 0
        out[sec] = out.get(sec, 0) + max(int(n), 0)
    return out


def alloc_by_section(items):
    """قناة البيع (allocationName) لكل مربع فيه تذاكر."""
    out = {}
    for it in items:
        sec = str(it.get("section") or "?").strip().upper()
        name = it.get("allocationName")
        if name and (it.get("availableCount") or 0) > 0:
            out.setdefault(sec, set()).add(str(name))
    return out


def fresh_trace_url(items_url):
    u = urllib.parse.urlparse(items_url)
    q = urllib.parse.parse_qsl(u.query, keep_blank_values=True)
    tid = f"{int(time.time()*1000)}-" + "".join(random.choices(string.ascii_lowercase + string.digits, k=11))
    q = [(k, tid if k == "trace_id" else v) for k, v in q]
    return urllib.parse.urlunparse(u._replace(query=urllib.parse.urlencode(q, safe=",")))


# ───────────────────────── الخطوة 3: منطق التنبيه ─────────────────────────
def find_new_drops(counts, state, settings, now):
    prev = state.setdefault("prev", {})
    zero_since = state.setdefault("zero_since", {})
    zero_streak = state.setdefault("zero_streak", {})
    alerted = state.setdefault("alerted", {})
    first_run = not state.get("initialized")
    gap = settings["repeat_gap_min"] * 60

    watched = watched_names(settings, counts, prev)
    drops = []

    for sec in sorted(watched):
        now_n = counts.get(sec, 0)
        old_n = prev.get(sec, 0)

        if now_n == 0:
            # ما نعتبر المربع خلص إلا إذا طلع صفر 3 فحوصات ورا بعض (يمنع التنبيهات الغلط)
            zero_streak[sec] = zero_streak.get(sec, 0) + 1
            if old_n > 0 and zero_streak[sec] < 3:
                continue
            zero_since.setdefault(sec, now)
            if sec in alerted and now - zero_since[sec] >= gap:
                alerted.pop(sec, None)
        else:
            zero_streak.pop(sec, None)
            was_zero_for = now - zero_since.pop(sec, now) if old_n == 0 else 0
            if first_run:
                pass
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
    secs = counts if settings["watch_all"] else {k: counts.get(k, 0) for k in watched_names(settings, counts)}
    rows = sorted(secs.items(), key=lambda kv: (-kv[1], kv[0]))
    avail = [(k, v) for k, v in rows if v > 0]
    empty = [k for k, v in rows if v == 0]
    head = [f"✅ seat-watch بدأ المراقبة — {settings['name']}",
            f"المربعات المراقبة: {watch_label(settings)}",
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


def alert_text(settings, drops, allocs=None):
    match_url = settings["url"].rsplit("/book", 1)[0]
    lines = [f"🎟 طرح دفعة تذاكر {settings['name']}", "", "الفئات المطروحة:"]
    lines += [f"• {sec} — {n} تذكرة" for sec, n in drops]
    lines += ["", "رابط المباراة:", match_url]
    return "\n".join(lines)


# ───────────────────────── الخطوة 5: المتصفح ─────────────────────────
SAMESITE = {"strict": "Strict", "lax": "Lax", "none": "None", "no_restriction": "None", "unspecified": "Lax"}


def load_webook_state(raw):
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


JS_FETCH_ALL = r"""async (urls) => {
  return await Promise.all(urls.map(async (u) => {
    const r = await fetch(u, {credentials: 'omit'});
    const b = new Uint8Array(await r.arrayBuffer());
    let s = ''; const C = 0x8000;
    for (let i = 0; i < b.length; i += C) s += String.fromCharCode.apply(null, b.subarray(i, i + C));
    return {url: u, status: r.status, b64: btoa(s)};
  }));
}"""


# ───────────────────────── توفير بيانات البروكسي ─────────────────────────
BLOCK_TYPES = {"image", "media", "font"}
BLOCK_DOMAINS = (
    "google-analytics.com", "googletagmanager.com", "doubleclick.net", "facebook.net",
    "facebook.com", "tiktok.com", "snapchat.com", "sc-static.net", "hotjar.com", "hotjar.io",
    "clarity.ms", "crazyegg.com", "amplitude.com", "adform.net", "ads-twitter.com",
    "analytics.twitter.com", "t.co", "app-us1.com", "cloudflareinsights.com",
    "sentry.io", "segment.io", "segment.com", "intercom.io", "mixpanel.com",
    "datadoghq.com", "browser-intake-datadoghq.com", "newrelic.com", "nr-data.net",
    "bing.com", "bat.bing.com", "branch.io", "app.link", "onesignal.com",
)

# استثناء الملفات الثابتة وبيانات المقاعد الدورية (api.seatcloud.com) من البروكسي لتوفير ~85%-95% من الاستهلاك
BYPASS_SEATCLOUD = os.environ.get("BYPASS_SEATCLOUD", "1").strip() != "0"
_BASE_BYPASS = (
    "wbk-assets.webook.com,wbk-assets-backup.s3.eu-west-1.amazonaws.com,r2.webook.com,"
    "www.gstatic.com,chart.seatcloud.com,use.fontawesome.com,fonts.googleapis.com,fonts.gstatic.com"
)
PROXY_BYPASS = _BASE_BYPASS + (",api.seatcloud.com" if BYPASS_SEATCLOUD else "")


def should_block(url, resource_type):
    host = urllib.parse.urlparse(url).hostname or ""
    if "challenges.cloudflare.com" in host:
        return False
    if resource_type in BLOCK_TYPES:
        return True
    return any(host == d or host.endswith("." + d) for d in BLOCK_DOMAINS)


STATIC_CACHE = {}  # key -> (headers, body) لخريطة الملعب وملفات Next.js الثابتة
MAX_CACHE_ENTRIES = 220
_STATIC_CACHE_DIRTY = [False]


def load_static_cache(path=STATIC_CACHE_FILE):
    """يحمل الكاش الثابت المحفوظ على القرص بين التشغيلات لتوفير البروكسي من أول ثانية."""
    try:
        if not os.path.exists(path):
            return
        with gzip.open(path, "rt", encoding="utf-8") as f:
            raw = json.load(f)
        if not isinstance(raw, dict):
            return
        loaded = 0
        for k, entry in list(raw.items())[:MAX_CACHE_ENTRIES]:
            if isinstance(entry, dict) and "h" in entry and "b" in entry:
                STATIC_CACHE[k] = (entry["h"], base64.b64decode(entry["b"]))
                loaded += 1
        if loaded:
            print(f"حملنا {loaded} ملف ثابت من الكاش المحلي على القرص")
    except Exception:
        pass


def save_static_cache(path=STATIC_CACHE_FILE):
    """يحفظ الكاش الثابت على القرص بصيغة مضغوطة عند إضافة ملفات جديدة."""
    if not _STATIC_CACHE_DIRTY[0] or not STATIC_CACHE:
        return
    tmp = path + ".tmp"
    try:
        os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
        payload = {
            k: {"h": h, "b": base64.b64encode(b).decode("ascii")}
            for k, (h, b) in list(STATIC_CACHE.items())[:MAX_CACHE_ENTRIES]
        }
        with gzip.open(tmp, "wt", encoding="utf-8") as f:
            json.dump(payload, f)
        os.replace(tmp, path)
        _STATIC_CACHE_DIRTY[0] = False
    except Exception:
        try:
            if os.path.exists(tmp):
                os.remove(tmp)
        except Exception:
            pass


# ── قياس استهلاك البروكسي: كم KB مر من البروكسي ومن أي موقع ──
PROXY_STATS = {}          # host -> [bytes, requests]
PROXY_T0 = time.time()
FROM_CACHE = {}           # url -> count (طلبات رجعت من الكاش وما مرت على الشبكة)
_last_proxy_report = [time.time()]


def _bypassed(host):
    return any(host == h or host.endswith("." + h) for h in PROXY_BYPASS.split(","))


def count_proxy(req):
    """يحسب حجم كل طلب خلص ومر من البروكسي (الهيدرز + المحتوى المضغوط)."""
    try:
        if not PROXY_CFG:
            return
        if FROM_CACHE.get(req.url, 0) > 0:
            FROM_CACHE[req.url] -= 1
            if FROM_CACHE[req.url] <= 0:
                FROM_CACHE.pop(req.url, None)
            return
        host = urllib.parse.urlparse(req.url).hostname or ""
        if not host or _bypassed(host):
            return
        z = req.sizes()
        n = sum(max(0, z.get(k, 0)) for k in
                ("requestHeadersSize", "requestBodySize", "responseHeadersSize", "responseBodySize"))
        st = PROXY_STATS.setdefault(host, [0, 0])
        st[0] += n
        st[1] += 1
    except Exception:
        pass


def proxy_report(force=False, every=900):
    """يطبع ملخص الاستهلاك كل 15 دقيقة في سجل التشغيل."""
    if not PROXY_CFG or (not force and time.time() - _last_proxy_report[0] < every):
        return
    _last_proxy_report[0] = time.time()
    total = sum(v[0] for v in PROXY_STATS.values())
    hrs = max((time.time() - PROXY_T0) / 3600, 1e-6)
    top = sorted(PROXY_STATS.items(), key=lambda kv: -kv[1][0])[:8]
    parts = "، ".join(f"{h}: {v[0] // 1024} KB/{v[1]} طلب" for h, v in top)
    print(f"[استهلاك البروكسي] {total / 1048576:.2f} MB خلال {hrs * 60:.0f} دقيقة "
          f"(≈ {total / 1048576 / hrs:.2f} MB/ساعة) — {parts}")


def is_cacheable_static(url):
    """خريطة الملعب وملفات Next.js الثابتة (/_next/static/) تتحمّل مرة وحدة وتنحفظ بالذاكرة والقرص."""
    u = urllib.parse.urlparse(url)
    if u.hostname == "api.seatcloud.com" and "/map/" in u.path and u.path.endswith("/data"):
        return True
    if u.hostname and u.hostname.endswith("webook.com") and u.path.startswith("/_next/static/"):
        return True
    return False


def block_heavy(route):
    """يمنع الصور والفيديو والخطوط وأكواد التتبع، ويخزن ملفات الموقع الثابتة وخريطة الملعب في الذاكرة والقرص."""
    try:
        req = route.request
        if should_block(req.url, req.resource_type):
            route.abort()
            return
        if req.method == "GET" and is_cacheable_static(req.url):
            u = urllib.parse.urlparse(req.url)
            key = f"{u.hostname}{u.path}"
            cached = STATIC_CACHE.get(key)
            if cached is None:
                resp = route.fetch()
                body = resp.body()
                headers = {k: v for k, v in resp.headers.items()
                           if k.lower() not in ("content-encoding", "content-length", "transfer-encoding")}
                if resp.status == 200 and body and len(STATIC_CACHE) < MAX_CACHE_ENTRIES:
                    STATIC_CACHE[key] = (headers, body)
                    _STATIC_CACHE_DIRTY[0] = True
                    if "/map/" in u.path:
                        print(f"حفظنا خريطة الملعب ({len(body) // 1024} KB) — التجديدات الجاية بدون تحميلها")
                route.fulfill(status=resp.status, headers=headers, body=body)
            else:
                headers, body = cached
                FROM_CACHE[req.url] = FROM_CACHE.get(req.url, 0) + 1
                route.fulfill(status=200, headers=headers, body=body)
            return
        route.continue_()
    except Exception:
        try:
            route.continue_()
        except Exception:
            pass


class Watcher:
    def __init__(self, pw, settings, headless, is_patchright=False):
        self.s = settings
        launch = dict(
            headless=headless,
            args=["--no-sandbox", "--disable-dev-shm-usage", "--disable-gpu"],
        )
        if not is_patchright:
            launch["args"].append("--disable-blink-features=AutomationControlled")
            launch["ignore_default_args"] = ["--enable-automation"]
        if PROXY_CFG:
            launch["proxy"] = dict(PROXY_CFG, bypass=PROXY_BYPASS)
        try:
            self.browser = pw.chromium.launch(channel="chrome", **launch)
        except Exception:
            self.browser = pw.chromium.launch(**launch)

        storage = load_webook_state(os.environ.get("WEBOOK_STATE", ""))
        ctx_kwargs = dict(
            storage_state=storage,
            viewport={"width": 1400, "height": 1000},
        )
        if not is_patchright:
            ctx_kwargs["user_agent"] = (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
            )
        self.ctx = self.browser.new_context(**ctx_kwargs)
        self.ctx.add_init_script(TURNSTILE_HOOK_JS)
        self.ctx.route("**/*", block_heavy)  # توفير بيانات البروكسي
        self.ctx.on("requestfinished", count_proxy)  # قياس استهلاك البروكسي
        self.page = self.ctx.new_page()
        self.items_url = None
        self.first_body = None
        self.items_urls = {}
        self.empty_items_urls = {}
        self.captured_sitekey = None
        self.last_600010 = False
        self.loaded_at = 0
        self.page.on("response", self._on_response)
        self.page.on("request", self._on_request)

    def _on_request(self, req):
        try:
            u = req.url
            if "challenges.cloudflare.com" in u or "turnstile" in u:
                m = re.search(r"/(0x[0-9A-Za-z_-]{12,})(?:/|$|\?)", u)
                if m:
                    self.captured_sitekey = m.group(1)
        except Exception:
            pass

    def _on_response(self, resp):
        try:
            if "api.seatcloud.com" in resp.url and "/items" in resp.url:
                if resp.status != 200:
                    print(f"[SeatCloud] استجابة غير متوقعة: status={resp.status}")
                    return
                key = dict(urllib.parse.parse_qsl(urllib.parse.urlparse(resp.url).query)).get("allocations", "")
                is_new = key not in self.items_urls and key not in self.empty_items_urls
                try:
                    n = len(decode_items(resp.body(), event_key_from_url(resp.url)))
                except Exception:
                    n = -1
                if n == 0:
                    self.empty_items_urls[key] = resp.url
                    if not self.items_urls:
                        self.items_url = resp.url
                    if is_new:
                        print(f"استبعدنا رابط مقاعد فارغ: {len(key.split(',')) if key else 0} قناة بيع، 0 عنصر")
                    return
                self.items_urls[key] = resp.url
                self.items_url = resp.url
                if is_new:
                    print(f"التقطنا طلب مقاعد: {len(key.split(',')) if key else 0} قناة بيع، {n} عنصر")
        except Exception:
            pass

    def reset_session_urls(self):
        """يمسح روابط المقاعد القديمة فوراً عند انتهاء جلسة الـ 10 دقائق."""
        self.items_url = None
        self.first_body = None
        self.items_urls = {}
        self.empty_items_urls = {}

    def _navigate_and_recover_404(self):
        target = self.s["url"]
        self.page.goto(target, wait_until="domcontentloaded", timeout=90_000)
        self.page.wait_for_timeout(1200)

        if is_404_page(self.page) and "/book" in target:
            match_url = target.rsplit("/book", 1)[0]
            print("ظهر 404 على رابط الحجز المباشر — نفتح صفحة المباراة الرئيسية:", match_url)
            self.page.goto(match_url, wait_until="domcontentloaded", timeout=90_000)
            self.page.wait_for_timeout(1200)
            self.close_cookies()
            for label in ("احجز الآن", "احجز التذاكر", "Book now", "Book tickets", "Get tickets"):
                try:
                    btn = self.page.get_by_role("button", name=label, exact=False).first
                    if btn.is_visible(timeout=500):
                        btn.click(timeout=3000)
                        self.page.wait_for_timeout(1200)
                        return
                    lnk = self.page.get_by_role("link", name=label, exact=False).first
                    if lnk.is_visible(timeout=500):
                        lnk.click(timeout=3000)
                        self.page.wait_for_timeout(1200)
                        return
                except Exception:
                    continue

    def open(self, timeout=110, wait_auto_reload=False):
        """يفتح صفحة الحجز (أو يلتقط تحديث ويبوك التلقائي بعد 10 دقائق) ويحل الكابتشا بأسرع وقت."""
        self.reset_session_urls()
        self.last_600010 = False
        need_goto = True

        if wait_auto_reload:
            # ننتظر حتى 4 ثوانٍ لالتقاط التحديث التلقائي من ويبوك بدون إعادة تحميل الصفحة من الصفر
            deadline = time.time() + 4.0
            while time.time() < deadline:
                if self.items_url:
                    self.page.wait_for_timeout(1500)
                    self.loaded_at = time.time()
                    save_static_cache()
                    return True
                cur_url = (self.page.url or "").lower()
                if "/book" in self.s["url"].lower() and "/book" not in cur_url:
                    print("التحديث التلقائي طرد المتصفح خارج /book — إعادة الدخول لصفحة الحجز فوراً")
                    break
                if get_turnstile_status(self.page) is not None:
                    print("التقطنا التحديث التلقائي لصفحة الحجز — جاري تجاوز التحقق مباشرة")
                    need_goto = False
                    break
                self.page.wait_for_timeout(400)

        if need_goto:
            self._navigate_and_recover_404()
            self.close_cookies()
            dismiss_cookies_fast(self.page)
            self.page.wait_for_timeout(1000)

        click_attempts = 0
        captcha_attempts = 0
        last_action = 0.0
        end = time.time() + timeout

        while time.time() < end:
            if self.items_url:
                self.page.wait_for_timeout(2000)  # ننتظر شوي لو الصفحة ترسل طلبات مقاعد ثانية
                self.loaded_at = time.time()
                save_static_cache()
                return True

            status = get_turnstile_status(self.page)
            if status == "600010":
                self.last_600010 = True
                if TWOCAPTCHA_API_KEY and captcha_attempts < 2:
                    wait_gap = 1.5 if captcha_attempts == 0 else 10.0
                    if time.time() - last_action >= wait_gap:
                        if captcha_attempts > 0:
                            print("[TS] إعادة ضبط تحدي Turnstile لمحاولة 2Captcha ثانية...")
                            reset_turnstile_widgets(self.page)
                            self.page.wait_for_timeout(1000)
                        ok, cbs = solve_with_2captcha(self.page, self.s["url"], self.captured_sitekey)
                        if ok and cbs == 0:
                            print("[TS] تنبيه: تم حقن التوكن بدون العثور على callback — إيقاف تكرار 2Captcha لتوفير الرصيد")
                            captcha_attempts = 2
                        else:
                            captcha_attempts += 1
                        last_action = time.time()
            elif status == "VISIBLE":
                if TWOCAPTCHA_API_KEY and (FAST_2CAPTCHA or click_attempts >= 1):
                    if captcha_attempts < 2:
                        wait_gap = 1.5 if captcha_attempts == 0 else 12.0
                        if time.time() - last_action >= wait_gap:
                            if captcha_attempts > 0:
                                print("[TS] انتهت صلاحية التوكن السابق أو لم يكتمل — إعادة المحاولة عبر 2Captcha...")
                                reset_turnstile_widgets(self.page)
                                self.page.wait_for_timeout(1000)
                            ok, cbs = solve_with_2captcha(self.page, self.s["url"], self.captured_sitekey)
                            if ok and cbs == 0:
                                print("[TS] تنبيه: تم حقن التوكن بدون العثور على callback — إيقاف تكرار 2Captcha لتوفير الرصيد")
                                captcha_attempts = 2
                            else:
                                captcha_attempts += 1
                            last_action = time.time()
                elif not TWOCAPTCHA_API_KEY or not FAST_2CAPTCHA:
                    max_clicks = 4 if not TWOCAPTCHA_API_KEY else 1
                    if click_attempts < max_clicks and time.time() - last_action >= 3.5:
                        click_attempts += 1
                        click_turnstile_checkbox(self.page, attempt=click_attempts)
                        last_action = time.time()

            self.page.wait_for_timeout(600)
        save_static_cache()
        return False

    def close_cookies(self):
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
        """يجيب المقاعد بالتوازي من روابط items غير الفارغة ويدمجها."""
        active_bases = list(self.items_urls.values()) or list(self.empty_items_urls.values())
        if not active_bases:
            return -1, None
        urls = [fresh_trace_url(base) for base in active_bases]
        merged, seen = [], set()
        fr = self.chart_frame()
        if fr is not None:
            results = fr.evaluate(JS_FETCH_ALL, urls)
            for res in results:
                if res["status"] != 200:
                    return res["status"], None
                body = base64.b64decode(res["b64"])
                for it in decode_items(body, event_key_from_url(res["url"])) or []:
                    k = it.get("uuid") or (it.get("section"), it.get("name"))
                    if k not in seen:
                        seen.add(k)
                        merged.append(it)
        else:
            for url in urls:
                r = self.ctx.request.get(url, headers={"referer": "https://chart.seatcloud.com/"})
                if r.status != 200:
                    return r.status, None
                for it in decode_items(r.body(), event_key_from_url(url)) or []:
                    k = it.get("uuid") or (it.get("section"), it.get("name"))
                    if k not in seen:
                        seen.add(k)
                        merged.append(it)
        return 200, merged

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
def stop_time(s):
    """وقت انتهاء المراقبة: قبل بداية المباراة بـ (إيقاف_قبل_المباراة_دقيقة)، بتوقيت الرياض."""
    if not s.get("kickoff"):
        return None
    ko = datetime.strptime(s["kickoff"], "%Y-%m-%d %H:%M").replace(tzinfo=RIYADH)
    return ko - timedelta(minutes=s.get("stop_before", 60))


def in_window(s, now=None):
    now = now or datetime.now(RIYADH)
    st = stop_time(s)
    if st and now >= st:
        return False
    if s.get("last_day") and now.date().isoformat() > s["last_day"]:
        return False
    return s["start_hour"] <= now.hour < s["end_hour"]


def current_interval(s, now=None):
    """كل كم ثانية يفحص الحين: وقت الذروة (مثلاً 14-22) أسرع، وباقي اليوم أبطأ."""
    h = (now or datetime.now(RIYADH)).hour
    return s["interval"] if s["peak_from"] <= h < s["peak_to"] else s["off_interval"]


def safe_open(w, wait_auto_reload=False):
    """يفتح الصفحة، وإذا صار خطأ (مثل ERR_ABORTED) يعتبرها محاولة فاشلة بدل ما يطيح البوت."""
    try:
        return w.open(wait_auto_reload=wait_auto_reload)
    except Exception as e:
        print("فشل فتح الصفحة:", e)
        return False


def main():
    try:
        from patchright.sync_api import sync_playwright
        is_patchright = True
        print("محرك المتصفح: Patchright (تخفي CDP نشط)")
    except ImportError:
        from playwright.sync_api import sync_playwright
        is_patchright = False
        print("محرك المتصفح: Playwright القياسي")

    s = load_settings(SETTINGS_FILE)
    headless = os.environ.get("HEADLESS", "1") != "0"
    run_minutes = float(os.environ.get("RUN_MINUTES", "0"))
    stop_at = time.time() + run_minutes * 60 if run_minutes else float("inf")
    refresh_every = lambda: random.uniform(25 * 60, 30 * 60)

    if not in_window(s):
        print("خارج وقت المراقبة، خروج.")
        return

    load_static_cache()
    state = load_state()
    state["initialized"] = False  # أول قراءة في كل دورة بدون تنبيه
    print(f"مراقبة: {watch_label(s)}")
    if PROXY_CFG:
        print(f"البروكسي: {PROXY_CFG['server']} (تجاوز seatcloud: {'نعم' if BYPASS_SEATCLOUD else 'لا'})")
    print(f"2Captcha: {'مفعّل (مباشر سريع)' if (TWOCAPTCHA_API_KEY and FAST_2CAPTCHA) else ('مفعّل' if TWOCAPTCHA_API_KEY else 'غير مضبوط')}")

    with sync_playwright() as pw:
        w = None
        fails = 0
        next_refresh = 0
        wait_auto_reload = False
        summary_sent = False
        fail_since = 0
        fail_notified = False
        glitch = 0
        fetch_fails = 0
        zero_all_since = 0
        zero_warned_at = 0
        try:
            w = Watcher(pw, s, headless, is_patchright=is_patchright)
            while time.time() < stop_at and in_window(s):
                proxy_report()
                if w.items_url is None or time.time() >= next_refresh:
                    if not safe_open(w, wait_auto_reload=wait_auto_reload):
                        wait_auto_reload = False
                        fails += 1
                        fail_since = fail_since or time.time()
                        shot = w.screenshot()
                        extra = " (Cloudflare أعطى 600010 — أضف بروكسي سكني PROXY_SERVER أو TWOCAPTCHA_API_KEY)" if w.last_600010 else ""
                        msg = f"⚠️ seat-watch: ما تحمّلت خريطة المقاعد (محاولة {fails}){extra}."
                        if time.time() - fail_since >= 600 and (not fail_notified or fails % 10 == 0):
                            tg_photo(shot, msg) if shot else tg_text(msg)
                            fail_notified = True
                        time.sleep(min(60 * fails, 600))
                        continue
                    wait_auto_reload = False
                    if fail_notified:
                        tg_text("✅ seat-watch: رجعت الخريطة تشتغل.")
                    fails = 0
                    fail_since = 0
                    fail_notified = False
                    next_refresh = time.time() + refresh_every()

                token_before = hold_token_from_url(w.items_url)
                try:
                    status, items = w.fetch_items()
                except Exception as e:
                    print("خطأ في الجلب:", e)
                    status, items = -1, None
                if items is None:
                    if w.items_url and hold_token_from_url(w.items_url) != token_before:
                        print("الصفحة تجددت بنفسها — نكمل بالتوكن الجديد")
                        continue
                    if status in (401, 403):
                        print(f"status {status} (انتهت جلسة الـ 10 دقائق) → تجديد الجلسة فوراً")
                        w.reset_session_urls()
                        fetch_fails = 0
                        wait_auto_reload = True
                        next_refresh = 0
                        continue
                    fetch_fails += 1
                    if fetch_fails < 2:
                        try:
                            w.page.wait_for_timeout(2000)
                        except Exception:
                            time.sleep(2)
                        continue
                    print("status", status, "→ تجديد الصفحة")
                    w.reset_session_urls()
                    fetch_fails = 0
                    next_refresh = 0
                    continue
                fetch_fails = 0

                counts = count_by_section(items)
                total = sum(counts.values())
                last_total = state.get("last_total", 0)
                if last_total and total < last_total * 0.5 and glitch < 2:
                    glitch += 1
                    print(f"قراءة مشكوك فيها ({total} بدل {last_total}) — تجاهلناها")
                    time.sleep(s["interval"])
                    continue
                glitch = 0
                state["last_total"] = total
                if total == 0:
                    zero_all_since = zero_all_since or time.time()
                    if time.time() - zero_all_since >= 1800 and time.time() - zero_warned_at >= 6 * 3600:
                        zero_warned_at = time.time()
                        shot = w.screenshot()
                        msg = ("⚠️ seat-watch: البوت يشوف 0 تذاكر في الملعب كله من 30 دقيقة. "
                               "إذا الخريطة في متصفحك فيها مربعات ملونة، فغالباً كوكيز ويبوك (WEBOOK_STATE) انتهت "
                               "أو حساب البوت مو على الفريق الصحيح — حدّث WEBOOK_STATE بكوكيز جديدة.")
                        tg_photo(shot, msg) if shot else tg_text(msg)
                else:
                    zero_all_since = 0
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
                    text = alert_text(s, drops, alloc_by_section(items))
                    shot = w.screenshot() if s["photo"] else None
                    tg_photo(shot, text) if shot else tg_text(text)

                wait_until = time.time() + current_interval(s) * random.uniform(0.85, 1.15)
                token_before = hold_token_from_url(w.items_url)
                while time.time() < wait_until:
                    try:
                        w.page.wait_for_timeout(1000)
                    except Exception:
                        time.sleep(1)
                    if hold_token_from_url(w.items_url) != token_before:
                        break
        except Exception as e:
            tg_text(f"⚠️ seat-watch توقف بخطأ: {e}")
            raise
        finally:
            proxy_report(force=True)
            save_static_cache()
            save_state(state)
            if w:
                w.close()
        st = stop_time(s)
        if st and datetime.now(RIYADH) >= st and not state.get("ended_notified"):
            tg_text(f"🏁 انتهت مراقبة {s['name']} — باقي ساعة على بداية المباراة.")
            state["ended_notified"] = True
            save_state(state)


if __name__ == "__main__":
    sys.exit(main())
