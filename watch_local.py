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


def _has_turnstile_signals(page):
    """يتحقق هل الواجهة الحالية تعرض تحدي Cloudflare Turnstile."""
    for fr in list(page.frames):
        url = fr.url or ""
        if "challenges.cloudflare.com" in url or "turnstile" in url:
            return True
        try:
            txt = fr.locator("body").inner_text(timeout=700)
            if any(k in txt for k in ("التحقق من أنك إنسان", "CLOUDFLARE", "فحص أمني سريع")):
                return True
        except Exception:
            pass
        try:
            if fr.locator('.cf-turnstile, iframe[src*="challenges.cloudflare.com"]').count() > 0:
                return True
        except Exception:
            pass
    return False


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
