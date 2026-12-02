import os
import re
import time
import json
import requests
from PIL import Image, ImageChops
from playwright.sync_api import sync_playwright

# ---------------- الإعدادات ----------------
TARGET_URL   = "https://webook.com/ar/sa/ruh/sports-event/events/rsl-26-27-nassr-vs-al-qadsiah-d5g4z7t2/book"
API_KEY      = os.environ.get("CAPTCHA_API_KEY", "").strip()
TG_TOKEN     = os.environ.get("TG_TOKEN", "").strip()
TG_CHAT      = os.environ.get("TG_CHAT_ID", "").strip()
REGIONS_FILE = "regions.json"
STATE_FILE   = "regions_state.json"
DIFF_THRESHOLD = 1200   # حساسية الفرق البصري (كلما قل، زادت الحساسية)


# ---------------- Telegram ----------------
def send_telegram(text, image_path=None):
    if not TG_TOKEN or not TG_CHAT:
        print("إعدادات تيليجرام ناقصة، تخطّي الإرسال.")
        return
    try:
        if image_path and os.path.exists(image_path):
            url = f"https://api.telegram.org/bot{TG_TOKEN}/sendPhoto"
            with open(image_path, "rb") as f:
                requests.post(url, data={"chat_id": TG_CHAT, "caption": text},
                              files={"photo": f}, timeout=30)
        else:
            url = f"https://api.telegram.org/bot{TG_TOKEN}/sendMessage"
            requests.post(url, data={"chat_id": TG_CHAT, "text": text}, timeout=30)
    except Exception as e:
        print(f"خطأ تيليجرام: {e}")


# ---------------- 2Captcha (Turnstile) ----------------
def solve_captcha_2captcha(api_key, page_url, site_key, user_agent, captcha_type="turnstile"):
    """يرسل الطلب لـ 2Captcha ويرجع التوكن."""
    try:
        resp = requests.post("https://2captcha.com/in.php", data={
            "key": api_key,
            "method": "turnstile",
            "sitekey": site_key,
            "pageurl": page_url,
            "userAgent": user_agent,
            "json": 1
        }, timeout=30).json()

        if resp.get("status") != 1:
            print(f"رفض 2Captcha الطلب: {resp.get('request')}")
            return None

        req_id = resp["request"]
        print(f"تم إرسال المهمة (id={req_id})، جاري الانتظار...")

        # الاستطلاع حتى الحل
        for _ in range(40):  # ~2 دقيقة كحد أقصى
            time.sleep(3)
            res = requests.get("https://2captcha.com/res.php", params={
                "key": api_key, "action": "get", "id": req_id, "json": 1
            }, timeout=30).json()

            if res.get("status") == 1:
                print("تم استلام التوكن.")
                return res["request"]
            if res.get("request") != "CAPCHA_NOT_READY":
                print(f"خطأ أثناء الحل: {res.get('request')}")
                return None
        print("انتهت المهلة بدون حل.")
        return None
    except Exception as e:
        print(f"استثناء 2Captcha: {e}")
        return None


def solve_turnstile_simple(page):
    """النسخة المبسطة: استخراج sitekey -> 2Captcha -> حقن التوكن."""
    if not API_KEY:
        print("CAPTCHA_API_KEY مفقود، تخطّي الحماية.")
        return False

    # 1) استخراج sitekey من الـ DOM أو الـ Hook أو عبر Regex
    site_key = ""
    try:
        site_key = page.evaluate("""() => {
            if (window.__turnstileCaptured && window.__turnstileCaptured.sitekey)
                return window.__turnstileCaptured.sitekey;
            const el = document.querySelector('[data-sitekey]');
            return el ? el.getAttribute('data-sitekey') : "";
        }""") or ""
    except Exception:
        pass

    if not site_key:
        m = re.search(r'\b0x[0-9A-Za-z_-]{10,}\b', page.content())
        if m:
            site_key = m.group(0)

    if not site_key:
        print("تعذر استخراج sitekey.")
        return False

    print(f"sitekey: {site_key[:12]}...  جاري الحل...")
    ua = page.evaluate("navigator.userAgent")
    token = solve_captcha_2captcha(API_KEY, page.url, site_key, ua)
    if not token:
        return False

    # 2) حقن التوكن بطرق متعددة
    try:
        page.evaluate("""(tok) => {
            document.querySelectorAll(
                'input[name="cf-turnstile-response"], textarea[name="cf-turnstile-response"]'
            ).forEach(i => i.value = tok);
            if (window.__turnstileCaptured &&
                typeof window.__turnstileCaptured.callback === 'function') {
                window.__turnstileCaptured.callback(tok);
            }
            window.dispatchEvent(new Event('cf-turnstile-solved'));
        }""", token)
    except Exception as e:
        print(f"خطأ أثناء الحقن: {e}")
        return False

    page.wait_for_timeout(5000)
    print("تم حقن التوكن.")
    return True


# ---------------- إغلاق النوافذ ----------------
def dismiss_popups(page):
    """يغلق الكوكيز والتنبيهات في الإطار الرئيسي فقط."""
    for label in ("رفض الكل", "قبول الكل", "حسناً", "موافق", "Accept"):
        try:
            btn = page.main_frame.locator(f'button:has-text("{label}")')
            if btn.count() > 0:
                btn.first.click(timeout=2000)
                page.wait_for_timeout(800)
        except Exception:
            pass


# ---------------- فتح الخريطة ----------------
def open_map(page):
    """التسلسل الصحيح: إغلاق النوافذ -> حل الحماية -> انتظار الخريطة."""
    page.goto(TARGET_URL, wait_until="domcontentloaded", timeout=60000)
    page.wait_for_timeout(3000)

    dismiss_popups(page)
    solve_turnstile_simple(page)

    # انتظار ظهور إطار الخريطة
    end = time.time() + 60
    while time.time() < end:
        for frame in page.frames:
            if "seatcloud" in frame.url:
                print("ظهرت الخريطة.")
                return frame
        time.sleep(1)
    print("لم تظهر الخريطة خلال المهلة.")
    return None


# ---------------- المقارنة البصرية ----------------
def load_json(path, default):
    if os.path.exists(path):
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    return default


def capture_regions(page, regions):
    """يلتقط screenshot كامل ويقصّ المناطق المحددة."""
    full = "full.png"
    page.screenshot(path=full, full_page=True)
    img = Image.open(full)
    crops = {}
    for name, box in regions.items():
        x, y, w, h = box["x"], box["y"], box["w"], box["h"]
        crop_path = f"crop_{name}.png"
        img.crop((x, y, x + w, y + h)).save(crop_path)
        crops[name] = crop_path
    return crops


def image_diff_score(path_a, path_b):
    """يرجع قيمة الفرق بين صورتين."""
    a = Image.open(path_a).convert("RGB")
    b = Image.open(path_b).convert("RGB")
    if a.size != b.size:
        b = b.resize(a.size)
    diff = ImageChops.difference(a, b)
    return sum(diff.getdata(0)) if hasattr(diff, "getdata") else \
           sum(sum(px) for px in diff.getdata())


# ---------------- المنطق الرئيسي ----------------
def main():
    regions = load_json(REGIONS_FILE, {})
    if not regions:
        print("ملف regions.json فارغ أو غير موجود.")
        return

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True, args=["--no-sandbox"])
        ctx_args = {}
        if os.path.exists("state.json"):
            ctx_args["storage_state"] = "state.json"
        context = browser.new_context(**ctx_args)
        page = context.new_page()

        # Hook لالتقاط sitekey/callback الخاص بـ Turnstile
        page.add_init_script("""
            window.__turnstileCaptured = null;
            const orig = window.turnstile;
            Object.defineProperty(window, 'turnstile', {
                configurable: true,
                get() { return this._ts; },
                set(v) {
                    this._ts = v;
                    const render = v.render;
                    v.render = (el, opts) => {
                        window.__turnstileCaptured = {
                            sitekey: opts.sitekey,
                            callback: opts.callback
                        };
                        return render(el, opts);
                    };
                }
            });
        """)

        frame = open_map(page)
        if not frame:
            send_telegram("⚠️ فشل تحميل الخريطة.")
            browser.close()
            return

        page.wait_for_timeout(2000)
        new_crops = capture_regions(page, regions)
        old_state = load_json(STATE_FILE, {})
        changes = []

        for name, new_path in new_crops.items():
            old_path = old_state.get(name)
            if old_path and os.path.exists(old_path):
                score = image_diff_score(old_path, new_path)
                print(f"[{name}] فرق = {score}")
                if score > DIFF_THRESHOLD:
                    changes.append((name, new_path))
            else:
                print(f"[{name}] أول التقاط، تخزين كمرجع.")

        # حفظ الحالة الجديدة
        for name, path in new_crops.items():
            old_state[name] = path.replace("crop_", "ref_")
            os.replace(path, old_state[name])
        with open(STATE_FILE, "w", encoding="utf-8") as f:
            json.dump(old_state, f, ensure_ascii=False, indent=2)

        # إشعار بالتغييرات
        if changes:
            for name, _ in changes:
                send_telegram(f"🎟️ تغيّر في المنطقة: {name}", old_state[name])
        else:
            print("لا تغييرات.")

        # حفظ الجلسة
        context.storage_state(path="state.json")
        browser.close()


if __name__ == "__main__":
    main()
