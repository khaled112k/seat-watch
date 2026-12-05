"""
مراقب مقاعد الهلال (L1-L13) على ويبوك.
يعمل على GitHub Actions باستخدام Playwright و 2Captcha.
يقوم بالفحص البصري فقط ولا يحجز أي شيء.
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
EVENT_URL = os.environ.get("EVENT_URL") or "https://webook.com/ar/SA/RUH/sports-event/events/rsl-26-27-nassr-vs-al-hilal-m7g1a8l6z5/book"
VIEWPORT = {"width": 1400, "height": 1400}
SECTIONS_FILE = HERE / "sections.txt"
POSITIONS_FILE = HERE / "sections.json"
STATE_FILE = HERE / "state.json"

# عتبات الألوان (لتحديد ما إذا كان المربع ملوناً "متاحاً" أم رمادياً "غير متاح")
SAT_MIN = 0.15    # تشبع اللون (الرمادي تشبعه قريب من 0)
VAL_MIN = 0.20    # سطوع اللون
FRAC_MIN = 0.10   # نسبة البكسلات الملونة المطلوبة لاعتبار المربع "متاحاً"

BOX_W, BOX_H = 10, 10  # حجم منطقة الفحص حول المركز (بكسل)
CROP_ZOOM = 2    # تكبير صورة التنبيه

LOOP_MINUTES = int(os.environ.get("LOOP_MINUTES") or 0)
INTERVAL_SECONDS = int(os.environ.get("INTERVAL_SECONDS") or 30) # محاولة التقريب لـ 30 ثانية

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
                if (params && params.sitekey) window.__turnstileCaptured.sitekey = params.sitekey;
                if (params && typeof params.callback === "function") window.__turnstileCaptured.callback = params.callback;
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
        set(val) { ts = val; wrap(ts); }
    });
})();
"""

# ======================================================================
# 2) تيليجرام
# ======================================================================
def tg(method, fields, files=None):
    token, chat = os.environ.get("TG_TOKEN"), os.environ.get("TG_CHAT_ID")
    if not (token and chat): return False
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
        print("Telegram Error:", e)
        return False

def send_alert(text, png):
    print(text)
    tg("sendPhoto", {"caption": text}, {"photo": ("alert.png", png)}) or tg("sendMessage", {"text": text})

# ======================================================================
# 3) حل الكابتشا
# ======================================================================
def install_turnstile_hook(page):
    try: page.add_init_script(TURNSTILE_HOOK_SCRIPT)
    except: pass
    for frame in page.frames:
        try: frame.evaluate(TURNSTILE_HOOK_SCRIPT)
        except: pass

def solve_captcha_2captcha(api_key, page_url, site_key, user_agent, captcha_type="turnstile"):
    task_type = "RecaptchaV2TaskProxyless" if captcha_type == "recaptcha" else "TurnstileTaskProxyless"
    task = {"type": task_type, "websiteURL": page_url, "websiteKey": site_key}
    if captcha_type == "turnstile": task["userAgent"] = user_agent
    
    create_payload = json.dumps({"clientKey": api_key, "task": task}).encode("utf-8")
    req = urllib.request.Request("https://api.2captcha.com/createTask", data=create_payload,
                                 headers={"Content-Type": "application/json"}, method="POST")
    with urllib.request.urlopen(req, timeout=30) as resp:
        create_res = json.loads(resp.read().decode("utf-8"))
    if create_res.get("errorId") != 0: raise RuntimeError(f"2Captcha Create Error: {create_res}")
    
    task_id = create_res["taskId"]
    for _ in range(25): # انتظار أقصر قليلاً
        time.sleep(2)
        res_req = urllib.request.Request("https://api.2captcha.com/getTaskResult",
                                         data=json.dumps({"clientKey": api_key, "taskId": task_id}).encode("utf-8"),
                                         headers={"Content-Type": "application/json"}, method="POST")
        with urllib.request.urlopen(res_req, timeout=30) as resp:
            result = json.loads(resp.read().decode("utf-8"))
        if result.get("status") == "ready":
            sol = result.get("solution") or {}
            return sol.get("token") or sol.get("gRecaptchaResponse") or ""
    raise TimeoutError("2Captcha Timeout")

def detect_and_solve_turnstile(page):
    challenge_markers = ["يتم التحقق الآن", "فحص أمني", "Checking your browser"]
    target_frame = None
    for frame in list(page.frames):
        try: txt = frame.locator("body").inner_text(timeout=1000)
        except: txt = ""
        try: has_widget = frame.locator('iframe[src*="challenges.cloudflare.com"], .cf-turnstile').count() > 0
        except: has_widget = False
        
        if any(m in txt for m in challenge_markers) or has_widget or "challenges.cloudflare.com" in frame.url:
            target_frame = frame if "challenges.cloudflare.com" not in frame.url else (frame.parent_frame or page.main_frame)
            break
            
    if not target_frame: return False
    
    api_key = os.environ.get("CAPTCHA_API_KEY", "").strip()
    if not api_key:
        print("⚠️ كشف حماية لكن لا يوجد CAPTCHA_API_KEY")
        return False

    site_key = ""
    captcha_type = "turnstile"
    # استخراج المفتاح (نفس المنطق السابق باختصار)
    for f in [target_frame, page.main_frame] + list(page.frames):
        try:
            info = f.evaluate("""() => {
                const cap = window.__turnstileCaptured || {};
                if (cap.sitekey && /^0x/.test(cap.sitekey)) return { key: cap.sitekey, type: 'turnstile' };
                const el = document.querySelector('[data-sitekey]');
                if (el) {
                    const k = el.getAttribute('data-sitekey');
                    return { key: k, type: k.startsWith('6L') ? 'recaptcha' : 'turnstile' };
                }
                return null;
            }""")
            if info and info['key']:
                site_key = info['key']
                captcha_type = info['type']
                target_frame = f
                break
        except: pass
        
    if not site_key:
        # بحث احتياطي في URL
        for f in page.frames:
            m = re.search(r"0x[0-9A-Za-z_-]{10,}", f.url)
            if m: site_key, captcha_type, target_frame = m.group(0), "turnstile", f; break
            
    if not site_key: return False

    try:
        print(f"🛡️ جاري حل {captcha_type}...")
        ua = page.evaluate("navigator.userAgent")
        token = solve_captcha_2captcha(api_key, page.url, site_key, ua, captcha_type)
        if not token: raise RuntimeError("No Token")
        
        if captcha_type == "recaptcha":
            target_frame.evaluate(f"""() => {{
                const t = document.querySelector('#g-recaptcha-response, textarea[name="g-recaptcha-response"]');
                if(t) {{ t.value = "{token}"; t.dispatchEvent(new Event('change', {{bubbles:true}})); }}
            }}""")
        else:
            target_frame.evaluate(f"""() => {{
                const t = document.querySelector('input[name="cf-turnstile-response"]');
                if(t) {{ t.value = "{token}"; t.dispatchEvent(new Event('change', {{bubbles:true}})); }}
                const cap = window.__turnstileCaptured || {};
                if (typeof cap.callback === "function") cap.callback("{token}");
            }}""")
        print("✅ تم حقن التوكن")
        page.wait_for_timeout(3000) # انتظار بعد الحل
        return True
    except Exception as e:
        print(f"❌ فشل الحل: {e}")
        return False

# ======================================================================
# 4) المتصفح والخريطة
# ======================================================================
def make_context(browser, raw_cookies):
    data = json.loads(raw_cookies)
    items = data.get("cookies", []) if isinstance(data, dict) else data
    proxy_cfg = None
    ps = os.environ.get("PROXY_SERVER")
    if ps:
        proxy_cfg = {"server": ps}
        if os.environ.get("PROXY_USERNAME"): proxy_cfg["username"] = os.environ["PROXY_USERNAME"]
        if os.environ.get("PROXY_PASSWORD"): proxy_cfg["password"] = os.environ["PROXY_PASSWORD"]
        
    ctx = browser.new_context(viewport=VIEWPORT, proxy=proxy_cfg)
    for c in items:
        try:
            ctx.add_cookies([{
                "name": str(c["name"]), "value": str(c["value"]), "domain": str(c["domain"]),
                "path": str(c.get("path") or "/"),
                "expires": float(c.get("expirationDate") or -1),
                "httpOnly": bool(c.get("httpOnly")), "secure": bool(c.get("secure")),
                "sameSite": "Lax"
            }])
        except: pass
    return ctx

def select_hilal_team(page):
    """يختار فريق الهلال إذا طُلب ذلك"""
    try:
        # البحث عن زر أو نص "الهلال"
        hilal_btn = page.get_by_text("الهلال").first
        if hilal_btn.is_visible(timeout=3000):
            hilal_btn.click()
            print("✅ تم اختيار الهلال")
            # الموافقة على الشروط إذا ظهرت
            try:
                checkbox = page.locator("input[type='checkbox']").first
                if checkbox.is_visible(timeout=2000):
                    checkbox.check()
                    print("✅ تم تحديد الموافقة")
            except: pass
            # زر المتابعة
            try:
                page.get_by_text("اختر التذاكر").first.click(timeout=3000)
                print("➡️ الضغط على اختر التذاكر")
            except: pass
    except Exception as e:
        print(f"⚠️ لم تظهر خطوة اختيار الفريق أو حدث خطأ: {e}")

def open_map_and_prepare(page):
    page.goto(EVENT_URL, wait_until="domcontentloaded", timeout=60000)
    page.wait_for_timeout(3000)
    
    # حل الكابتشا الأولية إن وجدت
    detect_and_solve_turnstile(page)
    
    # اختيار الفريق
    select_hilal_team(page)
    
    page.wait_for_timeout(5000) # انتظار تحميل الخريطة
    
    # البحث عن إطار الخريطة
    map_frame = None
    for _ in range(10):
        for f in page.frames:
            if "seatcloud" in f.url:
                map_frame = f
                break
        if map_frame: break
        detect_and_solve_turnstile(page) # محاولة حل كابتشا قد تظهر أثناء التحميل
        time.sleep(1)
        
    if not map_frame:
        print("❌ لم يتم العثور على خريطة المقاعد")
        return None
        
    page.wait_for_timeout(3000) # استقرار الخريطة
    return page # نعود بالصفحة الرئيسية لأخذ لقطة كاملة أو محددة

def check_availability(page, positions, watched_names):
    """يأخذ لقطة ويفحص الألوان في المناطق المحددة"""
    # أخذ لقطة للصفحة كاملة (أو للإطار إذا أمكن، لكن لقطة الصفحة أسهل للتعامل مع الإحداثيات الثابتة)
    png = page.screenshot(scale="css")
    img = Image.open(io.BytesIO(png)).convert("RGB")
    
    available_sections = []
    
    for name in watched_names:
        if name not in positions: continue
        x, y = positions[name]
        
        # فحص المنطقة حول النقطة
        total_px = 0
        colored_px = 0
        for i in range(max(0, x - BOX_W), min(img.width, x + BOX_W)):
            for j in range(max(0, y - BOX_H), min(img.height, y + BOX_H)):
                r, g, b = img.getpixel((i, j))
                h, s, v = colorsys.rgb_to_hsv(r/255, g/255, b/255)
                total_px += 1
                if s > SAT_MIN and v > VAL_MIN:
                    colored_px += 1
                    
        fraction = colored_px / max(total_px, 1)
        is_available = fraction >= FRAC_MIN
        
        if is_available:
            print(f"🟢 {name}: متاح (نسبة لون: {fraction:.2f})")
            available_sections.append(name)
        else:
            print(f"⚪ {name}: غير متاح (رمادي)")
            
    return available_sections, png

# ======================================================================
# ... (تكملة للدوال السابقة)
def load_positions():
    if not POSITIONS_FILE.exists():
        raise FileNotFoundError("ملف sections.json غير موجود. يرجى إنشاءه أولاً.")
    return {k.upper(): tuple(v) for k, v in json.loads(POSITIONS_FILE.read_text(encoding="utf-8")).items()}

def get_watched_sections(positions):
    raw = os.environ.get("WATCH") or (SECTIONS_FILE.read_text(encoding="utf-8") if SECTIONS_FILE.exists() else "")
    names = [x.strip().upper() for x in raw.replace("\n", ",").split(",") if x.strip()]
    # تصفية الأقسام الموجودة فقط في ملف الإحداثيات
    known = [n for n in names if n in positions]
    unknown = [n for n in names if n not in positions]
    if unknown:
        print(f"⚠️ الأقسام التالية غير موجودة في sections.json وتم تجاهلها: {unknown}")
    return known

def run_check():
    """الدالة الرئيسية للفحص الدوري"""
    raw_cookies = os.environ.get("WEBOOK_STATE")
    if not raw_cookies:
        raise EnvironmentError("المتغير WEBOOK_STATE غير مضبوط في الأسرار.")
    
    positions = load_positions()
    watched_names = get_watched_sections(positions)
    
    if not watched_names:
        print("❌ لا توجد أقسام للمراقبة. تأكد من ملف sections.txt و sections.json")
        return

    print(f"🚀 بدء المراقبة للأقسام: {watched_names}")
    
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True, args=['--no-sandbox', '--disable-setuid-sandbox'])
        context = make_context(browser, raw_cookies)
        page = context.new_page()
        install_turnstile_hook(page)
        
        try:
            # 1. فتح الصفحة واختيار الفريق وحل الكابتشا
            active_page = open_map_and_prepare(page)
            
            if not active_page:
                send_alert("❌ فشل في تحميل خريطة الملعب أو تجاوز الحماية.", None)
                return

            # 2. فحص التوفر
            available, screenshot_png = check_availability(active_page, positions, watched_names)
            
            # 3. إرسال التنبيهات
            if available:
                msg = f"🎟️ **تذاكر متاحة!**\nالأقسام: {', '.join(available)}\nالرابط: {EVENT_URL}"
                # قص الصورة للتركيز على المناطق المتاحة (اختياري، هنا نرسل كاملة للتوضيح)
                send_alert(msg, screenshot_png)
            else:
                print("💤 لا توجد تذاكر في هذه الدورة.")
                
        except Exception as e:
            print(f"❌ خطأ غير متوقع: {e}")
            send_alert(f"⚠️ حدث خطأ أثناء التشغيل: {str(e)[:100]}", None)
        finally:
            browser.close()

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--ci", action="store_true", help="تشغيل دورة فحص واحدة (مناسب لـ GitHub Actions)")
    ap.add_argument("--loop", action="store_true", help="تشغيل حلقة مستمرة (للأجهزة المحلية)")
    ap.add_argument("--test-tg", action="store_true", help="اختبار اتصال تيليجرام")
    
    args = ap.parse_args()
    
    if args.test_tg:
        success = tg("sendMessage", {"text": "✅ البوت يعمل ويرسل الرسائل بنجاح!"})
        print("تم" if success else "فشل")
    elif args.loop:
        while True:
            try:
                run_check()
            except Exception as e:
                print(f"خطأ في الحلقة: {e}")
            print(f"⏳ انتظار {INTERVAL_SECONDS} ثانية...")
            time.sleep(INTERVAL_SECONDS)
    else:
        # الوضع الافتراضي هو CI (فحص واحد)
        run_check()

if __name__ == "__main__":
    main()
