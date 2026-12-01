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
# 3) فتح الخريطة
# ======================================================================
def make_context(browser, raw):
    """سياق متصفح مسجّل الدخول من الكوكيز (يقبل session.json أو تصدير Cookie-Editor مباشرة)."""
    data = json.loads(raw)
    items = data.get("cookies", []) if isinstance(data, dict) else data
    same_site = {"no_restriction": "None", "none": "None", "lax": "Lax", "strict": "Strict"}
    ctx = browser.new_context(viewport=VIEWPORT, device_scale_factor=1)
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


def find_map_frame(page, timeout=40):
    """ينتظر إطار الخريطة (seatcloud) ويرجّعه، أو None."""
    end = time.time() + timeout
    while time.time() < end:
        for frame in page.frames:
            if "seatcloud" in frame.url:
                return frame
        time.sleep(1)
    return None


def open_map(page, settle_ms=6000):
    """يفتح صفحة الحجز ويجهّز الخريطة للتصوير. يرجّع إطار الخريطة أو None."""
    page.goto(EVENT_URL, wait_until="domcontentloaded", timeout=60000)
    page.wait_for_timeout(5000)
    dismiss_popups(page)
    frame = find_map_frame(page)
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
