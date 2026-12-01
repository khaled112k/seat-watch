"""مراقب خريطة ويبوك: يصوّر الخريطة، وإذا تلوّن قسم تراقبه يرسل لك لقطته على تيليجرام.

الملفات (كلها في المستودع):
  watch_local.py   هذا السكربت (المنطق)
  sections.txt     الأقسام اللي تراقبها، مفصولة بفاصلة. مثال:  S54,S55
  sections.json    مواقع الأقسام على الخريطة بالبكسل (تتحدد مرة وحدة من لقطة الخريطة)
  .github/workflows/watch.yml  التشغيل التلقائي على GitHub
  .github/workflows/snap.yml   يلتقط لقطة للخريطة ويرسلها لك (للتأكد أو لتحديث المواقع)

الأسرار في GitHub (Settings > Secrets and variables > Actions):
  TG_TOKEN, TG_CHAT_ID  بيانات بوت تيليجرام ومحادثتك
  WEBOOK_STATE          كوكيز حسابك (ناتج الأمر --import-cookies)
  CAPTCHA_API_KEY       مفتاح 2Captcha لحل Turnstile و reCAPTCHA تلقائياً عند اكتشافه

الأوضاع:
  --ci              فحص واحد (أو حلقة مستمرة لو LOOP_MINUTES > 0)
  --snap            لقطة كاملة للخريطة تُرسل لك
  --test            رسالة تجربة على تيليجرام
  --import-cookies  يحوّل cookies.json (من Cookie-Editor) إلى session.json
"""
import argparse
import colorsys
import io
import json
import os
import re
import time
import urllib.parse
import urllib.request
import uuid
from pathlib import Path

from PIL import Image, ImageDraw
from playwright.sync_api import sync_playwright

# ======================================================================
# 1) الإعدادات: هنا تعدّل
# ======================================================================
HERE = Path(__file__).resolve().parent
EVENT_URL = os.environ.get("EVENT_URL") or "https://webook.com/ar/SA/RUH/sports-event/events/rsl-26-27-nassr-vs-al-hilal-m7g1a8l6z5/book"
VIEWPORT = {"width": 1400, "height": 1400}  # لا تغيّره بدون تحديث sections.json
SECTIONS_FILE = HERE / "sections.txt"
POSITIONS_FILE = HERE / "sections.json"
STATE_FILE = HERE / "state.json"
SESSION_FILE = HERE / "session.json"

SAT_MIN = 0.35    # أقل تشبّع لون يعتبر "ملوّن"
VAL_MIN = 0.25    # أقل سطوع
FRAC_MIN = 0.12   # أقل نسبة بكسلات ملوّنة داخل القسم لاعتباره متاح
BOX_W, BOX_H = 16, 12  # نصف عرض/ارتفاع المنطقة المقاسة حول مركز القسم
CROP = {"left": 130, "right": 70, "top": 130, "bottom": 130, "zoom": 2}  # قص وتكبير صورة التنبيه
LOOP_MINUTES = int(os.environ.get("LOOP_MINUTES") or 0)         # 0 = فحص واحد
INTERVAL_SECONDS = int(os.environ.get("INTERVAL_SECONDS") or 60)  # الفاصل بين الفحوصات في الحلقة

TURNSTILE_HOOK_SCRIPT = """
(() => {
    if (window.__turnstileHookInstalled) return;
    window.__turnstileHookInstalled = true;
    window.__turnstileCaptured = window.__turnstileCaptured || {
        sitekey: "",
        callback: null,
        expiredCallback: null,
        errorCallback: null
    };

    function wrapTurnstileObj(obj) {
        if (!obj || typeof obj.render !== "function" || obj.render.__wrapped) return;
        const origRender = obj.render.bind(obj);
        const wrappedRender = function(container, params) {
            try {
                if (params && typeof params === "object") {
                    if (params.sitekey) {
                        window.__turnstileCaptured.sitekey = params.sitekey;
                    }
                    if (typeof params.callback === "function") {
                        window.__turnstileCaptured.callback = params.callback;
                    } else if (typeof params.callback === "string" && typeof window[params.callback] === "function") {
                        window.__turnstileCaptured.callback = window[params.callback];
                    }
                    if (typeof params["expired-callback"] === "function") {
                        window.__turnstileCaptured.expiredCallback = params["expired-callback"];
                    }
                    if (typeof params["error-callback"] === "function") {
                        window.__turnstileCaptured.errorCallback = params["error-callback"];
                    }
                }
            } catch (e) {}
            return origRender(container, params);
        };
        wrappedRender.__wrapped = true;
        obj.render = wrappedRender;
    }

    let currentTurnstile = window.turnstile;
    wrapTurnstileObj(currentTurnstile);

    try {
        Object.defineProperty(window, "turnstile", {
            configurable: true,
            get() {
                return currentTurnstile;
            },
            set(val) {
                currentTurnstile = val;
                wrapTurnstileObj(currentTurnstile);
            }
        });
    } catch (e) {}
})();
"""


# ======================================================================
# 2) تيليجرام
# ======================================================================
def tg(method, fields, files=None):
    """يرسل طلبًا لتيليجرام (نص أو صورة أو ملف) لمحادثتك فقط."""
    token, chat = os.environ.get("TG_TOKEN"), os.environ.get("TG_CHAT_ID")
    if not (token and chat):
        print("(تيليجرام غير مضبوط: TG_TOKEN و TG_CHAT_ID)")
        return False
    fields = dict(fields, chat_id=chat)
    try:
        if files:
            boundary = uuid.uuid4().hex
            body = b""
            for k, v in fields.items():
                body += f'--{boundary}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'.encode()
            for k, (name, data) in files.items():
                body += (f'--{boundary}\r\nContent-Disposition: form-data; name="{k}"; filename="{name}"\r\n'
                         f'Content-Type: image/png\r\n\r\n').encode() + data + b"\r\n"
            body += f"--{boundary}--\r\n".encode()
            req = urllib.request.Request(f"https://api.telegram.org/bot{token}/{method}", body,
                                         {"Content-Type": f"multipart/form-data; boundary={boundary}"})
        else:
            req = urllib.request.Request(f"https://api.telegram.org/bot{token}/{method}",
                                         urllib.parse.urlencode(fields).encode())
        urllib.request.urlopen(req, timeout=30)
        return True
    except Exception as e:
        print("فشل إرسال تيليجرام:", e)
        return False


def send_alert(text, png):
    """تنبيه بصورة؛ وإذا فشلت الصورة يرسل النص فقط."""
    print(text)
    tg("sendPhoto", {"caption": text}, {"photo": ("alert.png", png)}) or tg("sendMessage", {"text": text})


# ======================================================================
# 2.5) اكتشاف وحل Turnstile و reCAPTCHA عبر 2Captcha في أي وقت تظهر فيه
# ======================================================================
def install_turnstile_hook(page):
    """يثبّت مراقب turnstile.render لالتقاط sitekey و callback في كل الإطارات."""
    try:
        page.add_init_script(TURNSTILE_HOOK_SCRIPT)
    except Exception:
        pass
    for frame in page.frames:
        try:
            frame.evaluate(TURNSTILE_HOOK_SCRIPT)
        except Exception:
            pass


def solve_captcha_2captcha(api_key, page_url, site_key, user_agent, captcha_type="turnstile"):
    """يطلب توكن Turnstile أو reCAPTCHA من 2Captcha ويُرجعه."""
    if captcha_type == "recaptcha":
        task = {
            "type": "RecaptchaV2TaskProxyless",
            "websiteURL": page_url,
            "websiteKey": site_key,
        }
    else:
        task = {
            "type": "TurnstileTaskProxyless",
            "websiteURL": page_url,
            "websiteKey": site_key,
            "userAgent": user_agent,
        }

    create_payload = json.dumps({
        "clientKey": api_key,
        "task": task,
    }).encode("utf-8")

    req = urllib.request.Request(
        "https://api.2captcha.com/createTask",
        data=create_payload,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=30) as resp:
        create_res = json.loads(resp.read().decode("utf-8"))

    if create_res.get("errorId") != 0:
        raise RuntimeError(f"فشل إنشاء مهمة 2Captcha: {create_res}")

    task_id = create_res["taskId"]
    for _ in range(40):
        time.sleep(3)
        res_payload = json.dumps({"clientKey": api_key, "taskId": task_id}).encode("utf-8")
        res_req = urllib.request.Request(
            "https://api.2captcha.com/getTaskResult",
            data=res_payload,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(res_req, timeout=30) as resp:
            result = json.loads(resp.read().decode("utf-8"))

        if result.get("errorId") != 0:
            raise RuntimeError(f"خطأ من 2Captcha: {result}")

        if result.get("status") == "ready":
            sol = result.get("solution") or {}
            return sol.get("token") or sol.get("gRecaptchaResponse") or ""

    raise TimeoutError("انتهت مهلة انتظار الحل من 2Captcha")


def _inject_and_trigger_token(frame, token, captcha_type):
    """يحقن التوكن عبر native setter ويطلق الأحداث وcallbacks وإرسال النموذج إن وجد."""
    if captcha_type == "recaptcha":
        frame.evaluate(
            """(tok) => {
                const setNativeVal = (el, val) => {
                    const proto = el.tagName === 'TEXTAREA'
                        ? window.HTMLTextAreaElement.prototype
                        : window.HTMLInputElement.prototype;
                    const desc = Object.getOwnPropertyDescriptor(proto, 'value');
                    if (desc && typeof desc.set === 'function') {
                        desc.set.call(el, val);
                    } else {
                        el.value = val;
                    }
                    el.textContent = val;
                    el.dispatchEvent(new Event('input', { bubbles: true }));
                    el.dispatchEvent(new Event('change', { bubbles: true }));
                };

                const areas = document.querySelectorAll('textarea[name="g-recaptcha-response"], #g-recaptcha-response');
                areas.forEach(el => {
                    el.style.display = "block";
                    setNativeVal(el, tok);
                });

                try {
                    const cfg = window.___grecaptcha_cfg;
                    if (cfg && cfg.clients) {
                        const visited = new WeakSet();
                        const walk = (obj, depth = 0) => {
                            if (!obj || typeof obj !== 'object' || depth > 5 || visited.has(obj)) return;
                            visited.add(obj);
                            if (typeof obj.callback === 'function') {
                                try { obj.callback(tok); } catch (e) {}
                            }
                            Object.values(obj).forEach(v => walk(v, depth + 1));
                        };
                        Object.values(cfg.clients).forEach(client => walk(client, 0));
                    }
                } catch (e) {}

                const els = document.querySelectorAll('[data-callback]');
                els.forEach(el => {
                    const cbName = el.getAttribute('data-callback');
                    if (cbName && typeof window[cbName] === 'function') {
                        try { window[cbName](tok); } catch (e) {}
                    }
                });

                areas.forEach(el => {
                    const form = el.closest('form');
                    if (form) {
                        try { form.dispatchEvent(new Event('submit', { bubbles: true, cancelable: true })); } catch (e) {}
                    }
                });
            }""",
            token,
        )
    else:
        frame.evaluate(
            """(tok) => {
                const setNativeVal = (el, val) => {
                    const proto = el.tagName === 'TEXTAREA'
                        ? window.HTMLTextAreaElement.prototype
                        : window.HTMLInputElement.prototype;
                    const desc = Object.getOwnPropertyDescriptor(proto, 'value');
                    if (desc && typeof desc.set === 'function') {
                        desc.set.call(el, val);
                    } else {
                        el.value = val;
                    }
                    el.dispatchEvent(new Event('input', { bubbles: true }));
                    el.dispatchEvent(new Event('change', { bubbles: true }));
                };

                const inputs = document.querySelectorAll(
                    'input[name="cf-turnstile-response"], textarea[name="cf-turnstile-response"]'
                );
                inputs.forEach(inp => setNativeVal(inp, tok));

                const cap = window.__turnstileCaptured || {};
                if (typeof cap.callback === "function") {
                    try { cap.callback(tok); } catch (e) {}
                }
                const els = document.querySelectorAll('[data-callback]');
                els.forEach(el => {
                    const cbName = el.getAttribute('data-callback');
                    if (cbName && typeof window[cbName] === 'function') {
                        try { window[cbName](tok); } catch (e) {}
                    }
                });
            }""",
            token,
        )


def _click_post_captcha_action_if_present(page):
    """يحاول النقر على زر متابعة/تحقق إذا كان مفعلاً بعد حقن الكابتشا."""
    labels = ["تحقق", "متابعة", "تأكيد", "Verify", "Continue", "Submit"]
    for frame in [page.main_frame] + list(page.frames):
        for lbl in labels:
            try:
                btn = frame.get_by_role("button", name=lbl).first
                if btn.is_visible(timeout=500) and btn.is_enabled(timeout=500):
                    btn.click(timeout=1500)
                    page.wait_for_timeout(1500)
                    return True
            except Exception:
                pass
    return False


def detect_and_solve_turnstile(page):
    """يفحص الصفحة وكل الإطارات؛ إذا اكتشف Turnstile أو reCAPTCHA يحله فوراً، وإذا لم يكتشف يكمل."""
    challenge_markers = ("يتم التحقق الآن", "فحص أمني سريع", "التحقق من أنك إنسان")
    target_frame = None

    for frame in list(page.frames):
        try:
            txt = frame.locator("body").inner_text(timeout=1000)
        except Exception:
            txt = ""
        try:
            has_widget = frame.locator(
                'iframe[src*="challenges.cloudflare.com"], iframe[src*="recaptcha"], [data-sitekey], .cf-turnstile, .g-recaptcha'
            ).count() > 0
        except Exception:
            has_widget = False

        if any(m in txt for m in challenge_markers) or has_widget or "challenges.cloudflare.com" in frame.url:
            target_frame = frame if "challenges.cloudflare.com" not in frame.url else (frame.parent_frame or page.main_frame)
            break

    if not target_frame:
        return False  # لا توجد حماية الآن

    api_key = os.environ.get("CAPTCHA_API_KEY", "").strip()
    if not api_key:
        print("تم اكتشاف حماية لكن CAPTCHA_API_KEY غير مضبوط.")
        return False

    site_key = ""
    captcha_type = ""
    has_cb = False

    # 1) البحث في __turnstileCaptured والسمات والـ iframes داخل الإطارات المتاحة
    for f in [target_frame, page.main_frame] + list(page.frames):
        try:
            info = f.evaluate(
                """() => {
                    const isTurnstileKey = (k) => typeof k === "string" && /^0x[0-9A-Za-z_-]{10,}$/.test(k.trim());
                    const isRecaptchaKey = (k) => typeof k === "string" && /^6L[0-9A-Za-z_-]{20,}$/.test(k.trim());
                    const cap = window.__turnstileCaptured || {};
                    let sitekey = "";
                    let ctype = "";
                    let foundCb = typeof cap.callback === "function";

                    if (isTurnstileKey(cap.sitekey)) {
                        sitekey = cap.sitekey.trim();
                        ctype = "turnstile";
                    }

                    if (!sitekey) {
                        const els = Array.from(document.querySelectorAll('[data-sitekey], [sitekey], .cf-turnstile, .g-recaptcha'));
                        for (const el of els) {
                            const val = (el.getAttribute('data-sitekey') || el.getAttribute('sitekey') || "").trim();
                            if (isTurnstileKey(val)) {
                                sitekey = val;
                                ctype = "turnstile";
                                break;
                            }
                            if (isRecaptchaKey(val)) {
                                sitekey = val;
                                ctype = "recaptcha";
                                break;
                            }
                        }
                    }

                    if (!sitekey) {
                        const iframes = Array.from(document.querySelectorAll('iframe'));
                        for (const ifr of iframes) {
                            const src = ifr.src || "";
                            const mTs = src.match(/0x[0-9A-Za-z_-]{10,}/) || src.match(/[?&](?:sitekey|k)=(0x[0-9A-Za-z_-]{10,})/);
                            if (mTs) {
                                sitekey = (mTs[1] || mTs[0]).trim();
                                ctype = "turnstile";
                                break;
                            }
                            const mRc = src.match(/[?&](?:k|sitekey)=(6L[0-9A-Za-z_-]{20,})/);
                            if (mRc) {
                                sitekey = mRc[1].trim();
                                ctype = "recaptcha";
                                break;
                            }
                        }
                    }

                    if (!foundCb && ctype === "recaptcha" && window.___grecaptcha_cfg && window.___grecaptcha_cfg.clients) {
                        try {
                            const s = JSON.stringify(Object.keys(window.___grecaptcha_cfg.clients));
                            if (s.length > 2) foundCb = true;
                        } catch (e) {}
                    }

                    return { sitekey, ctype, hasCallback: foundCb };
                }"""
            )
            if info and info.get("sitekey"):
                site_key = info["sitekey"]
                captcha_type = info.get("ctype") or ("recaptcha" if site_key.startswith("6L") else "turnstile")
                has_cb = info.get("hasCallback", False)
                target_frame = f
                break
        except Exception:
            pass

    # 2) بحث احتياطي في عناوين الإطارات أو محتوى الصفحة عن مفتاح 0x... أو 6L...
    if not site_key:
        for f in list(page.frames):
            m_ts = re.search(r"\b0x[0-9A-Za-z_-]{10,}\b", f.url or "")
            if m_ts:
                site_key = m_ts.group(0)
                captcha_type = "turnstile"
                target_frame = f.parent_frame or page.main_frame
                break
            m_rc = re.search(r"\b6L[0-9A-Za-z_-]{20,}\b", f.url or "")
            if m_rc:
                site_key = m_rc.group(0)
                captcha_type = "recaptcha"
                target_frame = f.parent_frame or page.main_frame
                break

    if not site_key:
        try:
            html_sample = page.content()
            ts_matches = re.findall(r"\b0x[0-9A-Za-z_-]{10,}\b", html_sample)
            if ts_matches:
                site_key = ts_matches[0]
                captcha_type = "turnstile"
            else:
                rc_matches = re.findall(r"\b6L[0-9A-Za-z_-]{20,}\b", html_sample)
                if rc_matches:
                    site_key = rc_matches[0]
                    captcha_type = "recaptcha"
        except Exception:
            pass

    if not site_key:
        if not getattr(detect_and_solve_turnstile, "_logged_missing_key", False):
            frames_info = [f.url for f in page.frames if f.url]
            print("تم اكتشاف حماية لكن تعذّر استخراج sitekey. الإطارات:", frames_info[:5])
            detect_and_solve_turnstile._logged_missing_key = True
        return False

    try:
        label = "reCAPTCHA" if captcha_type == "recaptcha" else "Turnstile"
        print(f"تم اكتشاف حماية {label} (sitekey={site_key[:10]}..., hasCallback={has_cb})، جاري الحل عبر 2Captcha...")
        ua = page.evaluate("navigator.userAgent")
        token = solve_captcha_2captcha(api_key, page.url, site_key, ua, captcha_type=captcha_type)
        if not token:
            raise RuntimeError("لم يُرجع 2Captcha توكن صالح")

        for f in [target_frame, page.main_frame] + list(page.frames):
            try:
                _inject_and_trigger_token(f, token, captcha_type)
            except Exception:
                pass

        _click_post_captcha_action_if_present(page)

        print(f"تم حقن توكن {label} بنجاح، انتظار ظهور الخريطة seatcloud...")
        for _ in range(30):
            for fr in page.frames:
                if "seatcloud" in fr.url:
                    print("ظهر إطار الخريطة seatcloud بعد حل الحماية.")
                    return True
            page.wait_for_timeout(1000)

        # محاولة إعادة الحقن مرة أخيرة بعد الانتظار إن لم يختفِ الفحص
        for f in [target_frame, page.main_frame] + list(page.frames):
            try:
                _inject_and_trigger_token(f, token, captcha_type)
            except Exception:
                pass
        _click_post_captcha_action_if_present(page)
        for _ in range(10):
            for fr in page.frames:
                if "seatcloud" in fr.url:
                    print("ظهر إطار الخريطة seatcloud بعد إعادة التفعيل.")
                    return True
            page.wait_for_timeout(1000)

        return True
    except Exception as e:
        print("فشل حل الحماية:", e)
        return False


# ======================================================================
# 3) فتح الخريطة
# ======================================================================
def get_playwright_proxy():
    """يبني إعداد البروكسي السكني لـ Playwright من متغيرات البيئة (يدعم IPRoyal وغيرها)."""
    server = (os.environ.get("PROXY_SERVER") or os.environ.get("IPROYAL_PROXY") or "").strip()
    if not server:
        return None
    if not server.startswith(("http://", "https://", "socks5://", "socks5h://")):
        server = f"http://{server}"

    parsed = urllib.parse.urlparse(server)
    username = (os.environ.get("PROXY_USERNAME") or os.environ.get("IPROYAL_USERNAME") or "").strip()
    password = (os.environ.get("PROXY_PASSWORD") or os.environ.get("IPROYAL_PASSWORD") or "").strip()

    if parsed.username and not username:
        username = urllib.parse.unquote(parsed.username)
    if parsed.password and not password:
        password = urllib.parse.unquote(parsed.password)

    if parsed.hostname and parsed.port:
        clean_server = f"{parsed.scheme or 'http'}://{parsed.hostname}:{parsed.port}"
    else:
        clean_server = server

    cfg = {"server": clean_server}
    if username:
        cfg["username"] = username
    if password:
        cfg["password"] = password
    return cfg


def make_context(browser, raw):
    """سياق متصفح مسجّل الدخول من الكوكيز (يقبل session.json أو تصدير Cookie-Editor مباشرة)."""
    data = json.loads(raw)
    items = data.get("cookies", []) if isinstance(data, dict) else data
    same_site = {"no_restriction": "None", "none": "None", "lax": "Lax", "strict": "Strict"}
    proxy_cfg = get_playwright_proxy()
    if proxy_cfg:
        print(f"استخدام بروكسي: {proxy_cfg['server']} (مستخدم={'نعم' if proxy_cfg.get('username') else 'لا'})")
    ctx = browser.new_context(viewport=VIEWPORT, device_scale_factor=1, proxy=proxy_cfg)
    added = 0
    for c in items:
        try:
            ss = same_site.get(str(c.get("sameSite", "")).lower(), "Lax")
            exp = c.get("expires", c.get("expirationDate"))
            ctx.add_cookies([{
                "name": str(c["name"]), "value": str(c["value"]), "domain": str(c["domain"]),
                "path": str(c.get("path") or "/"),
                "expires": float(exp) if exp not in (None, "", False) and not c.get("session") else -1,
                "httpOnly": bool(c.get("httpOnly")),
                "secure": bool(c.get("secure")) or ss == "None",
                "sameSite": ss,
            }])
            added += 1
        except Exception:
            pass  # كوكي ناقص أو غلط: نتجاوزه
    print("كوكيز محمّلة:", added, "من", len(items))
    return ctx


def dismiss_popups(page):
    """يقفل نافذة الكوكيز ونافذة شرح اختيار المقعد (الثانية داخل إطار الخريطة)."""
    for name in ["رفض الكل الغير ضروري", "حسناً", "حسنا"]:
        for frame in list(page.frames):
            try:
                frame.get_by_text(name, exact=True).first.click(timeout=2500)
                page.wait_for_timeout(1200)
                break
            except Exception:
                pass


def find_map_frame(page, timeout=75):
    """ينتظر إطار الخريطة (seatcloud) ويرجّعه، وإذا اكتشف حماية أثناء الانتظار يحله."""
    end = time.time() + timeout
    captcha_attempts = 0
    while time.time() < end:
        for frame in page.frames:
            if "seatcloud" in frame.url:
                return frame
        if captcha_attempts < 2:
            if detect_and_solve_turnstile(page):
                captcha_attempts += 1
        time.sleep(1)
    return None


def open_map(page, settle_ms=6000):
    """يفتح صفحة الحجز ويجهّز الخريطة للتصوير. يرجّع إطار الخريطة أو None."""
    page.goto(EVENT_URL, wait_until="domcontentloaded", timeout=60000)
    page.wait_for_timeout(5000)
    dismiss_popups(page)
    frame = find_map_frame(page)
    if not frame:
        return None
    page.wait_for_timeout(settle_ms)  # ينتظر رسم الخريطة
    dismiss_popups(page)              # نافذة الشرح تظهر بعد تحميل الخريطة
    page.wait_for_timeout(1500)
    return frame


def take_screenshot(page):
    page.mouse.move(2, 2)  # نبعد الماوس حتى لا يلوّن قسمًا بالتحويم
    page.wait_for_timeout(800)
    return page.screenshot(scale="css")


# ======================================================================
# 4) قياس الألوان
# ======================================================================
def load_positions():
    return {k.upper(): tuple(v) for k, v in json.loads(POSITIONS_FILE.read_text(encoding="utf-8")).items()}


def watched_sections(positions):
    """الأقسام المراقبة من sections.txt (أو متغير WATCH). الأسماء غير المعروفة تُتجاهل."""
    raw = os.environ.get("WATCH") or (SECTIONS_FILE.read_text(encoding="utf-8") if SECTIONS_FILE.exists() else "")
    names = [x.strip().upper() for x in raw.replace("\n", ",").split(",") if x.strip()]
    known = [n for n in names if n in positions]
    for n in names:
        if n not in positions:
            print("قسم غير معروف (غير موجود في sections.json):", n)
    return known


def colored_fraction(png, x, y):
    """نسبة البكسلات الملوّنة (تشبّع وسطوع كافيين) داخل مستطيل حول مركز القسم."""
    img = Image.open(io.BytesIO(png)).convert("RGB")
    total = colored = 0
    for i in range(max(0, x - BOX_W), min(img.width, x + BOX_W + 1)):
        for j in range(max(0, y - BOX_H), min(img.height, y + BOX_H + 1)):
            r, g, b = img.getpixel((i, j))
            _, sat, val = colorsys.rgb_to_hsv(r / 255, g / 255, b / 255)
            total += 1
            colored += sat >= SAT_MIN and val >= VAL_MIN
    return colored / max(total, 1)


# ======================================================================
# 5) صورة التنبيه
# ======================================================================
def make_alert_image(png, positions, hot):
    """يرسم إطارًا أحمر حول الأقسام اللي نزلت، ثم يقصّ المنطقة حولها ويكبّرها."""
    img = Image.open(io.BytesIO(png)).convert("RGB")
    draw = ImageDraw.Draw(img)
    for name in hot:
        x, y = positions[name]
        draw.rectangle((x - 24, y - 20, x + 24, y + 20), outline=(255, 40, 40), width=3)
    xs = [positions[n][0] for n in hot]
    ys = [positions[n][1] for n in hot]
    box = (max(0, min(xs) - CROP["left"]), max(0, min(ys) - CROP["top"]),
           min(img.width, max(xs) + CROP["right"]), min(img.height, max(ys) + CROP["bottom"]))
    crop = img.crop(box)
    crop = crop.resize((crop.width * CROP["zoom"], crop.height * CROP["zoom"]), Image.LANCZOS)
    out = io.BytesIO()
    crop.save(out, "PNG")
    return out.getvalue()


# ======================================================================
# 6) دورة الفحص
# ======================================================================
def check_once(page, positions, was, settle_ms=6000):
    """فحص واحد. يرجّع الحالة: ok / login / blocked، ويحدّث was (حالة كل قسم)."""
    frame = open_map(page, settle_ms)
    if not frame:
        try:
            text = page.locator("body").inner_text(timeout=5000)
        except Exception:
            text = ""
        return "login" if "تسجيل الدخول" in text else "blocked"
    png = take_screenshot(page)
    names = watched_sections(positions)
    now = {}
    for name in names:
        frac = colored_fraction(png, *positions[name])
        now[name] = frac >= FRAC_MIN
        print(time.strftime("%H:%M:%S"), name, "متاح!" if now[name] else "غير متاح", f"(نسبة={frac:.2f})")
    hot = [n for n in names if now[n] and not was.get(n)]  # نزلت الآن (كانت غير متاحة)
    if hot:
        send_alert(f"🎟 نزلت تذاكر في: {', '.join(hot)}\n{EVENT_URL}", make_alert_image(png, positions, [n for n in names if now[n]]))
    was.update(now)
    return "ok"


STATUS_MESSAGES = {
    "blocked": "⚠️ ويبوك/Cloudflare منع سيرفر GitHub من فتح الخريطة. المراقبة متوقفة حتى تتحسن الحالة.",
    "login": "⚠️ الجلسة المحفوظة انتهت. حدّث السر WEBOOK_STATE بكوكيز جديدة.",
    "error": "⚠️ خطأ أثناء الفحص على GitHub، راجع سجل تشغيل Actions.",
    "ok": "✅ المراقبة على GitHub رجعت تشتغل.",
}


def run_ci():
    """تشغيل GitHub: فحص واحد، أو حلقة مستمرة LOOP_MINUTES دقيقة. الحالة تنحفظ في state.json."""
    raw = os.environ["WEBOOK_STATE"]
    positions = load_positions()
    state = json.loads(STATE_FILE.read_text(encoding="utf-8")) if STATE_FILE.exists() else {}
    was = state.get("was", {})
    status = state.get("status", "ok")
    end = time.time() + LOOP_MINUTES * 60
    failures = 0
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        page = make_context(browser, raw).new_page()
        install_turnstile_hook(page)
        while True:
            try:
                new_status = check_once(page, positions, was, settle_ms=10000 if not LOOP_MINUTES else 5000)
            except Exception as e:
                print("خطأ:", e)
                new_status = "error"
            if new_status != status:  # نبلّغك فقط عند تغيّر الحالة
                tg("sendMessage", {"text": STATUS_MESSAGES.get(new_status, new_status)})
                status = new_status
            STATE_FILE.write_text(json.dumps({"status": status, "was": was}), encoding="utf-8")
            failures = failures + 1 if new_status != "ok" else 0
            if time.time() + INTERVAL_SECONDS >= end or failures >= 5:
                break
            time.sleep(INTERVAL_SECONDS)
        browser.close()
    print("انتهى. الحالة:", status)


def run_snap():
    """يلتقط الخريطة كاملة ويرسلها لك كملف (لمعرفة المواقع أو التأكد أن الخريطة تفتح)."""
    raw = os.environ["WEBOOK_STATE"]
    result, png = "error", None
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        page = make_context(browser, raw).new_page()
        install_turnstile_hook(page)
        try:
            result = "الخريطة فتحت" if open_map(page, settle_ms=12000) else "الخريطة ما فتحت (دخول أو حماية)"
            png = page.screenshot(scale="css")
        except Exception as e:
            print("خطأ:", e)
        browser.close()
    print(result)
    if png:
        tg("sendDocument", {"caption": f"لقطة الخريطة - {result}"}, {"document": ("map.png", png)})
    else:
        tg("sendMessage", {"text": f"فشل التصوير - {result}"})


def import_cookies():
    """يحوّل cookies.json (تصدير Cookie-Editor) إلى session.json؛ محتواه هو السر WEBOOK_STATE."""
    src = HERE / "cookies.json"
    if not src.exists():
        raise SystemExit("ما لقيت cookies.json بجانب السكربت")
    SESSION_FILE.write_text(json.dumps({"cookies": json.loads(src.read_text(encoding="utf-8"))}), encoding="utf-8")
    print("تم إنشاء", SESSION_FILE, "- حط محتواه في السر WEBOOK_STATE ثم احذف cookies.json")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--ci", action="store_true")
    ap.add_argument("--snap", action="store_true")
    ap.add_argument("--test", action="store_true")
    ap.add_argument("--import-cookies", action="store_true")
    a = ap.parse_args()
    if a.test:
        print("تم" if tg("sendMessage", {"text": "✅ تجربة تنبيه seat-watch"}) else "فشل")
    elif a.import_cookies:
        import_cookies()
    elif a.snap:
        run_snap()
    elif a.ci:
        run_ci()
    else:
        ap.print_help()


if __name__ == "__main__":
    main()
