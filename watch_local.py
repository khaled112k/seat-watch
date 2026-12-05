"""
مراقب مقاعد ويبوك مع تجاوز نافذة الكوكيز، حل الحماية الأمنية، وإرسال لقطة شاشة لكل خطوة عبر تيليجرام.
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
# 1) الإعدادات
# ======================================================================
HERE = Path(__file__).resolve().parent
EVENT_URL = (
    os.environ.get("EVENT_URL")
    or "https://webook.com/ar/SA/RUH/sports-event/events/rsl-26-27-nassr-vs-al-hilal-m7g1a8l6z5/book"
)
VIEWPORT = {"width": 1400, "height": 1400}
SECTIONS_FILE = HERE / "sections.txt"
POSITIONS_FILE = HERE / "sections.json"

SAT_MIN = 0.15
VAL_MIN = 0.20
FRAC_MIN = 0.10

BOX_W, BOX_H = 10, 10
INTERVAL_SECONDS = int(os.environ.get("INTERVAL_SECONDS") or 30)
DEBUG_STEPS = os.environ.get("DEBUG_STEPS", "1") == "1"

TURNSTILE_HOOK_SCRIPT = """
(() => {
    if (window.__turnstileHookInstalled) return;
    window.__turnstileHookInstalled = true;
    window.__turnstileCaptured = window.__turnstileCaptured || { sitekey: "", callback: null };

    function wrap(obj) {
        if (!obj || typeof obj.render !== "function" || obj.render.__wrapped) return;
        const orig = obj.render.bind(obj);
        obj.render = function(container, params) {
            try {
                if (params && params.sitekey) {
                    window.__turnstileCaptured.sitekey = params.sitekey;
                }
                if (params && typeof params.callback === "function") {
                    window.__turnstileCaptured.callback = params.callback;
                }
            } catch (e) {}
            return orig(container, params);
        };
        obj.render.__wrapped = true;
    }

    let ts = window.turnstile;
    wrap(ts);
    Object.defineProperty(window, "turnstile", {
        configurable: true,
        get() { return ts; },
        set(val) {
            ts = val;
            wrap(ts);
        }
    });
})();
"""

# ======================================================================
# 2) تيليجرام والتصوير المرحلي
# ======================================================================
def tg(method, fields, files=None):
    token = (os.environ.get("TG_TOKEN") or "").strip()
    chat = (os.environ.get("TG_CHAT_ID") or "").strip()
    if not (token and chat):
        print("⚠️ TG_TOKEN أو TG_CHAT_ID غير مضبوط")
        return False

    payload_fields = dict(fields, chat_id=chat)
    try:
        if files:
            boundary = uuid.uuid4().hex
            body = bytearray()
            for k, v in payload_fields.items():
                body.extend(
                    f'--{boundary}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'.encode("utf-8")
                )
            for field_name, (filename, data) in files.items():
                body.extend(
                    (
                        f'--{boundary}\r\nContent-Disposition: form-data; name="{field_name}"; filename="{filename}"\r\n'
                        f"Content-Type: image/png\r\n\r\n"
                    ).encode("utf-8")
                )
                body.extend(data)
                body.extend(b"\r\n")
            body.extend(f"--{boundary}--\r\n".encode("utf-8"))

            req = urllib.request.Request(
                f"https://api.telegram.org/bot{token}/{method}",
                data=bytes(body),
                headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
                method="POST",
            )
        else:
            req = urllib.request.Request(
                f"https://api.telegram.org/bot{token}/{method}",
                data=urllib.parse.urlencode(payload_fields).encode("utf-8"),
                method="POST",
            )

        with urllib.request.urlopen(req, timeout=30) as resp:
            return resp.status == 200
    except Exception as e:
        print("Telegram Error:", e)
        return False


def send_alert(text, png=None):
    print(text)
    if png:
        sent = tg("sendPhoto", {"caption": text[:1020]}, {"photo": ("alert.png", png)})
        if sent:
            return
    tg("sendMessage", {"text": text[:4000]})


def send_step(page, title):
    if not DEBUG_STEPS:
        return
    try:
        png = page.screenshot(scale="css", full_page=False)
        caption = f"📸 {title}\n🔗 {page.url}"
        send_alert(caption, png)
    except Exception as e:
        send_alert(f"⚠️ تعذر تصوير خطوة ({title}): {e}", None)


# ======================================================================
# 3) إغلاق نافذة الكوكيز، أزرار المتابعة، وحل الكابتشا
# ======================================================================
def dismiss_cookie_banner(page):
    """يغلق نافذة الكوكيز إن ظهرت (قبول الكل أو رفض الكل الغير ضروري)"""
    button_texts = [
        "قبول الكل",
        "رفض الكل الغير ضروري",
        "Accept All",
        "Reject All",
    ]
    for label in button_texts:
        try:
            btn = page.get_by_role("button", name=label).first
            if btn.is_visible(timeout=1200):
                btn.click()
                print(f"🍪 تم إغلاق نافذة الكوكيز بالضغط على: {label}")
                page.wait_for_timeout(800)
                return True
        except Exception:
            pass

    for label in button_texts:
        try:
            btn = page.get_by_text(label, exact=False).first
            if btn.is_visible(timeout=800):
                btn.click()
                print(f"🍪 تم إغلاق نافذة الكوكيز عبر النص: {label}")
                page.wait_for_timeout(800)
                return True
        except Exception:
            pass

    return False


def click_next_if_enabled(page):
    """يحاول الضغط على زر المتابعة أو التالي إن كان مفعلاً"""
    labels = [
        "اختر التذاكر للمتابعة",
        "اختر التذاكر",
        "التالي",
        "متابعة",
        "Continue",
        "Next",
    ]
    for label in labels:
        try:
            btn = page.get_by_role("button", name=label).first
            if btn.is_visible(timeout=1000) and btn.is_enabled(timeout=1000):
                btn.click(timeout=3000)
                print(f"➡️ تم الضغط على الزر: {label}")
                page.wait_for_timeout(1500)
                return True
        except Exception:
            pass
    return False


def install_turnstile_hook(page):
    try:
        page.add_init_script(TURNSTILE_HOOK_SCRIPT)
    except Exception:
        pass
    for frame in list(page.frames):
        try:
            frame.evaluate(TURNSTILE_HOOK_SCRIPT)
        except Exception:
            pass


def solve_captcha_2captcha(api_key, page_url, site_key, user_agent, captcha_type="turnstile"):
    task_type = "RecaptchaV2TaskProxyless" if captcha_type == "recaptcha" else "TurnstileTaskProxyless"
    task = {
        "type": task_type,
        "websiteURL": page_url,
        "websiteKey": site_key,
    }
    if captcha_type == "turnstile" and user_agent:
        task["userAgent"] = user_agent

    create_payload = json.dumps({"clientKey": api_key, "task": task}).encode("utf-8")
    req = urllib.request.Request(
        "
