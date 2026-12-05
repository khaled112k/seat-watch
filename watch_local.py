"""
مراقب مقاعد ويبوك مع تجاوز نافذة الكوكيز، حل Cloudflare Turnstile / reCAPTCHA،
والانتظار الذكي لظهور إطار خريطة المقاعد (seatcloud) وإرسال لقطات الخطوات عبر تيليجرام.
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

TURNSTILE_HOOK_SCRIPT = (
    "(() => {"
    "  if (window.__turnstileHookInstalled) return;"
    "  window.__turnstileHookInstalled = true;"
    "  window.__turnstileCaptured = window.__turnstileCaptured || { sitekey: '', callback: null };"
    "  function wrap(obj) {"
    "    if (!obj || typeof obj.render !== 'function' || obj.render.__wrapped) return;"
    "    const orig = obj.render.bind(obj);"
    "    obj.render = function(container, params) {"
    "      try {"
    "        if (params && params.sitekey) window.__turnstileCaptured.sitekey = params.sitekey;"
    "        if (params && typeof params.callback === 'function') window.__turnstileCaptured.callback = params.callback;"
    "      } catch (e) {}"
    "      return orig(container, params);"
    "    };"
    "    obj.render.__wrapped = true;"
    "  }"
    "  let ts = window.turnstile;"
    "  wrap(ts);"
    "  Object.defineProperty(window, 'turnstile', {"
    "    configurable: true,"
    "    get() { return ts; },"
    "    set(val) { ts = val; wrap(ts); }"
    "  });"
    "})();"
)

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
        "https://api.2captcha.com/createTask",
        data=create_payload,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=30) as resp:
        create_res = json.loads(resp.read().decode("utf-8"))

    if create_res.get("errorId") != 0:
        raise RuntimeError(f"2Captcha Create Error: {create_res}")

    task_id = create_res.get("taskId")
    if not task_id:
        raise RuntimeError(f"2Captcha Missing taskId: {create_res}")

    for _ in range(35):
        time.sleep(2)
        res_payload = json.dumps({"clientKey": api_key, "taskId": task_id}).encode("utf-8")
        res_req = urllib.request.Request(
            "https://api.2captcha.com/getTaskResult",
            data=res_payload,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(res_req, timeout=30) as resp:
            result = json.loads(resp.read().decode("utf-8"))

        if result.get("errorId") not in (0, None):
            raise RuntimeError(f"2Captcha Result Error: {result}")

        if result.get("status") == "ready":
            sol = result.get("solution") or {}
            return sol.get("token") or sol.get("gRecaptchaResponse") or ""

    raise TimeoutError("2Captcha Timeout")


def detect_and_solve_turnstile(page):
    dismiss_cookie_banner(page)
    challenge_markers = [
        "يتم التحقق الآن",
        "فحص أمني",
        "فحص أمني سريع",
        "فحص أمني سريع قبل اختيار مقاعدك",
        "Checking your browser",
        "Verify you are human",
    ]
    target_frame = None
    found_challenge = False

    for frame in list(page.frames):
        try:
            txt = frame.locator("body").inner_text(timeout=1200)
        except Exception:
            txt = ""
        try:
            has_widget = (
                frame.locator(
                    'iframe[src*="challenges.cloudflare.com"], iframe[src*="recaptcha"], .cf-turnstile, .g-recaptcha'
                ).count()
                > 0
            )
        except Exception:
            has_widget = False

        if any(m in txt for m in challenge_markers) or has_widget or "challenges.cloudflare.com" in (frame.url or ""):
            found_challenge = True
            if "challenges.cloudflare.com" in (frame.url or ""):
                target_frame = frame.parent_frame or page.main_frame
            else:
                target_frame = frame
            break

    if not found_challenge:
        return False

    try:
        cf_frame = page.locator('iframe[src*="challenges.cloudflare.com"]').first
        if cf_frame.is_visible(timeout=1000):
            cf_frame.click(timeout=2000)
            page.wait_for_timeout(1000)
    except Exception:
        pass

    api_key = (os.environ.get("CAPTCHA_API_KEY") or "").strip()
    if not api_key:
        msg = "⚠️ تم كشف فحص Cloudflare Turnstile لكن CAPTCHA_API_KEY غير مضبوط"
        print(msg)
        send_step(page, msg)
        return False

    site_key = ""
    captcha_type = "turnstile"

    extract_js = (
        "() => {"
        "  const cap = window.__turnstileCaptured || {};"
        "  if (cap.sitekey && /^0x[0-9A-Za-z_-]{10,}$/.test(cap.sitekey.trim())) {"
        "    return { key: cap.sitekey.trim(), type: 'turnstile' };"
        "  }"
        "  const el = document.querySelector('[data-sitekey]');"
        "  if (el) {"
        "    const k = (el.getAttribute('data-sitekey') || '').trim();"
        "    if (k) return { key: k, type: k.startsWith('6L') ? 'recaptcha' : 'turnstile' };"
        "  }"
        "  for (const fr of document.querySelectorAll('iframe')) {"
        "    const src = fr.src || '';"
        "    const srcdoc = fr.getAttribute('srcdoc') || '';"
        "    const mTurn = (src + ' ' + srcdoc).match(/0x[0-9A-Za-z_-]{10,}/);"
        "    if (mTurn) return { key: mTurn[0], type: 'turnstile' };"
        "    const mRecap = (src + ' ' + srcdoc).match(/[?&]k=([0-9A-Za-z_-]{20,})/);"
        "    if (mRecap) return { key: mRecap[1], type: 'recaptcha' };"
        "  }"
        "  const html = document.documentElement ? document.documentElement.innerHTML : '';"
        "  const mHtml = html.match(/0x[0-9A-Za-z_-]{15,}/);"
        "  if (mHtml) return { key: mHtml[0], type: 'turnstile' };"
        "  return null;"
        "}"
    )

    for f in ([target_frame] if target_frame else []) + [page.main_frame] + list(page.frames):
        try:
            info = f.evaluate(extract_js)
            if info and info.get("key"):
                site_key = info["key"]
                captcha_type = info.get("type") or "turnstile"
                target_frame = f
                break
        except Exception:
            pass

    if not site_key:
        for f in list(page.frames):
            u = f.url or ""
            m_turn = re.search(r"0x[0-9A-Za-z_-]{10,}", u)
            if m_turn:
                site_key, captcha_type, target_frame = m_turn.group(0), "turnstile", f
                break
            m_recap = re.search(r"[?&]k=([0-9A-Za-z_-]{20,})", u)
            if m_recap:
                site_key, captcha_type, target_frame = m_recap.group(1), "recaptcha", f
                break

    if not site_key:
        print("⚠️ شاشة الفحص الأمني ظاهرة لكن لم يُعثر على sitekey بعد في هذه المحاولة")
        return False

    try:
        print(f"🛡️ جاري حل {captcha_type} (sitekey={site_key[:8]}...)")
        ua = page.evaluate("() => navigator.userAgent")
        token = solve_captcha_2captcha(api_key, page.url, site_key, ua, captcha_type)
        if not token:
            raise RuntimeError("Empty token")

        if captcha_type == "recaptcha":
            inject_js = (
                "(token) => {"
                "  const nodes = document.querySelectorAll('#g-recaptcha-response, textarea[name=\"g-recaptcha-response\"]');"
                "  for (const el of nodes) {"
                "    el.value = token;"
                "    el.dispatchEvent(new Event('input', { bubbles: true }));"
                "    el.dispatchEvent(new Event('change', { bubbles: true }));"
                "  }"
                "}"
            )
            target_frame.evaluate(inject_js, token)
        else:
            inject_js = (
                "(token) => {"
                "  const inputs = document.querySelectorAll('input[name=\"cf-turnstile-response\"], textarea[name=\"cf-turnstile-response\"]');"
                "  for (const el of inputs) {"
                "    el.value = token;"
                "    el.dispatchEvent(new Event('input', { bubbles: true }));"
                "    el.dispatchEvent(new Event('change', { bubbles: true }));"
                "  }"
                "  const cap = window.__turnstileCaptured || {};"
                "  if (typeof cap.callback === 'function') cap.callback(token);"
                "}"
            )
            target_frame.evaluate(inject_js, token)

        print("✅ تم حقن التوكن بنجاح")
        page.wait_for_timeout(2000)
        click_next_if_enabled(page)
        page.wait_for_timeout(3000)
        return True
    except Exception as e:
        msg = f"❌ فشل حل الكابتشا: {str(e)[:150]}"
        print(msg)
        send_step(page, msg)
        return False


# ======================================================================
# 4) المتصفح والخريطة
# ======================================================================
def normalize_proxy_server(raw_server):
    s = (raw_server or "").strip()
    if not s:
        return None
    if not re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*://", s):
        s = f"http://{s}"
    return s


def make_context(browser, raw_cookies):
    data = json.loads(raw_cookies)
    items = data.get("cookies", []) if isinstance(data, dict) else data

    proxy_cfg = None
    ps = normalize_proxy_server(os.environ.get("PROXY_SERVER"))
    if ps:
        proxy_cfg = {"server": ps}
        pu = (os.environ.get("PROXY_USERNAME") or "").strip()
        pp = (os.environ.get("PROXY_PASSWORD") or "").strip()
        if pu:
            proxy_cfg["username"] = pu
        if pp:
            proxy_cfg["password"] = pp

    default_ua = (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/131.0.0.0 Safari/537.36"
    )
    ctx = browser.new_context(
        viewport=VIEWPORT,
        proxy=proxy_cfg,
        user_agent=default_ua,
        ignore_https_errors=bool(proxy_cfg),
    )
    ctx.add_init_script(
        "Object.defineProperty(navigator, 'webdriver', { get: () => undefined });"
    )

    valid_cookies = []
    for c in items:
        if not isinstance(c, dict) or not c.get("name") or not c.get("domain"):
            continue
        cookie_obj = {
            "name": str(c["name"]),
            "value": str(c.get("value") or ""),
            "domain": str(c["domain"]),
            "path": str(c.get("path") or "/"),
            "httpOnly": bool(c.get("httpOnly")),
            "secure": bool(c.get("secure")),
            "sameSite": "Lax",
        }
        exp = c.get("expirationDate")
        if exp is not None:
            try:
                exp_f = float(exp)
                if exp_f > 0:
                    cookie_obj["expires"] = exp_f
            except Exception:
                pass
        valid_cookies.append(cookie_obj)

    if valid_cookies:
        try:
            ctx.add_cookies(valid_cookies)
        except Exception as e:
            print(f"⚠️ تحذير أثناء إضافة الكوكيز: {e}")

    return ctx


def select_hilal_team(page):
    dismiss_cookie_banner(page)
    try:
        hilal_btn = page.get_by_text("الهلال", exact=False).first
        if hilal_btn.is_visible(timeout=2500):
            hilal_btn.click()
            print("✅ تم اختيار الهلال")
            page.wait_for_timeout(500)

            try:
                checkbox = page.locator("input[type='checkbox']").first
                if checkbox.is_visible(timeout=1500) and not checkbox.is_checked():
                    checkbox.check()
                    print("✅ تم تحديد الموافقة")
            except Exception:
                pass

            click_next_if_enabled(page)
    except Exception as e:
        print(f"ℹ️ لم تظهر خطوة اختيار الفريق أو تم تجاوزها: {e}")


def open_map_and_prepare(page):
    page.goto(EVENT_URL, wait_until="domcontentloaded", timeout=60000)
    page.wait_for_timeout(3000)
    dismiss_cookie_banner(page)
    send_step(page, "1️⃣ فتح الصفحة بعد إغلاق الكوكيز")

    select_hilal_team(page)
    dismiss_cookie_banner(page)

    map_frame = None
    solved_once = False

    for _ in range(18):
        dismiss_cookie_banner(page)

        for f in list(page.frames):
            if "seatcloud" in (f.url or "").lower():
                map_frame = f
                break
        if map_frame:
            break

        if not solved_once:
            if detect_and_solve_turnstile(page):
                solved_once = True
                send_step(page, "2️⃣ بعد محاولة حل الكابتشا")

        click_next_if_enabled(page)
        page.wait_for_timeout(2000)

    if not map_frame:
        frames_urls = [f.url for f in page.frames]
        body_preview = ""
        try:
            body_preview = re.sub(r"\s+", " ", page.locator("body").inner_text(timeout=1500))[:180]
        except Exception:
            pass
        send_step(
            page,
            f"❌ لم يفتح seatcloud بعد الانتظار | النص: {body_preview} | الإطارات: {frames_urls[:6]}",
        )
        return None

    page.wait_for_timeout(3000)
    dismiss_cookie_banner(page)
    send_step(page, "4️⃣ تم تحميل إطار خريطة المقاعد")
    return page


def check_availability(page, positions, watched_names):
    png = page.screenshot(scale="css", full_page=False)
    img = Image.open(io.BytesIO(png)).convert("RGB")
    annotated = img.copy()
    draw = ImageDraw.Draw(annotated)

    available_sections = []
    target_names = watched_names if watched_names else list(positions.keys())

    for name in target_names:
        if name not in positions:
            continue
        x, y = positions[name]

        x1 = max(0, x - BOX_W)
        y1 = max(0, y - BOX_H)
        x2 = min(img.width, x + BOX_W)
        y2 = min(img.height, y + BOX_H)

        total_px = 0
        colored_px = 0
        for i in range(x1, x2):
            for j in range(y1, y2):
                r, g, b = img.getpixel((i, j))
                _, s, v = colorsys.rgb_to_hsv(r / 255.0, g / 255.0, b / 255.0)
                total_px += 1
                if s > SAT_MIN and v > VAL_MIN:
                    colored_px += 1

        fraction = colored_px / max(total_px, 1)
        is_available = fraction >= FRAC_MIN

        if is_available:
            print(f"🟢 {name}: متاح (نسبة لون: {fraction:.2f})")
            available_sections.append(name)
            draw.rectangle([x1 - 2, y1 - 2, x2 + 2, y2 + 2], outline=(0, 255, 0), width=2)
        else:
            print(f"⚪ {name}: غير متاح (نسبة لون: {fraction:.2f})")
            draw.rectangle([x1 - 1, y1 - 1, x2 + 1, y2 + 1], outline=(255, 0, 0), width=1)

    out_buf = io.BytesIO()
    annotated.save(out_buf, format="PNG")
    return available_sections, out_buf.getvalue()


# ======================================================================
# 5) الإعدادات والتشغيل
# ======================================================================
def load_positions():
    if not POSITIONS_FILE.exists():
        print(f"⚠️ ملف {POSITIONS_FILE.name} غير موجود!")
        return {}
    raw = json.loads(POSITIONS_FILE.read_text(encoding="utf-8"))
    positions = {}
    for k, v in raw.items():
        if isinstance(v, (list, tuple)) and len(v) >= 2:
            positions[str(k).strip().upper()] = (int(v[0]), int(v[1]))
    return positions


def get_watched_sections(positions):
    raw = os.environ.get("WATCH") or (SECTIONS_FILE.read_text(encoding="utf-8") if SECTIONS_FILE.exists() else "")
    names = [x.strip().upper() for x in raw.replace("\n", ",").split(",") if x.strip()]
    known = [n for n in names if n in positions]
    unknown = [n for n in names if n not in positions]
    if unknown:
        msg = (
            f"⚠️ عدم تطابق في الأسماء!\n"
            f"المطلوب مراقبته: {unknown}\n"
            f"الموجود في sections.json: {list(positions.keys())}"
        )
        send_alert(msg, None)
    return known


def run_check():
    raw_cookies = (os.environ.get("WEBOOK_STATE") or "").strip()
    if not raw_cookies:
        raise EnvironmentError("المتغير WEBOOK_STATE غير مضبوط في الأسرار (Secrets).")

    positions = load_positions()
    watched_names = get_watched_sections(positions)

    print(f"🚀 بدء المراقبة | الأقسام المتطابقة: {watched_names} | كل الإحداثيات: {list(positions.keys())}")

    with sync_playwright() as p:
        browser = p.chromium.launch(
            headless=True,
            args=[
                "--no-sandbox",
                "--disable-setuid-sandbox",
                "--disable-dev-shm-usage",
                "--disable-blink-features=AutomationControlled",
            ],
        )
        context = make_context(browser, raw_cookies)
        page = context.new_page()
        install_turnstile_hook(page)

        try:
            active_page = open_map_and_prepare(page)
            if not active_page:
                return

            available, screenshot_png = check_availability(active_page, positions, watched_names)

            if available:
                msg = f"🎟️ تذاكر متاحة!\nالأقسام: {', '.join(available)}\nالرابط: {EVENT_URL}"
                send_alert(msg, screenshot_png)
            else:
                send_step(
                    active_page,
                    f"5️⃣ اكتمل الفحص ولا توجد تذاكر حالياً (تم فحص: {watched_names or list(positions.keys())})",
                )

        except Exception as e:
            print(f"❌ خطأ غير متوقع: {e}")
            send_step(page, f"⚠️ حدث خطأ أثناء التشغيل: {str(e)[:200]}")
        finally:
            browser.close()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--ci", action="store_true", help="تشغيل دورة فحص واحدة")
    ap.add_argument("--loop", action="store_true", help="تشغيل حلقة مستمرة")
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
        run_check()


if __name__ == "__main__":
    main()
