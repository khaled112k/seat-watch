"""يراقب خريطة ويبوك التفاعلية بالتصوير فقط، وينبّهك لما يتلوّن قسم تراقبه (مثل S54).

الفكرة: المربع اللي ما فيه مقاعد يظهر رمادي/داكن، ولما يتوفر فيه مقاعد يتلوّن.
السكربت يصوّر الصفحة، ويقيس تشبّع اللون عند موقع كل مربع، وإذا صار ملوّن يرسل لك لقطة على تيليجرام.

التثبيت (مرة وحدة):
    pip install playwright pillow
    playwright install chrome

الخطوات على جهازك:
1) python watch_local.py --login            سجّل دخولك بنفسك في النافذة ثم Enter
2) اكتب في sections.txt الأقسام اللي تبيها (مثال: S54,S55)
3) python watch_local.py --test             رسالة تجربة لمحادثتك
4) python watch_local.py --interval 60      المراقبة

للتشغيل على GitHub Actions (وضع --ci):
- python watch_local.py --export-session    بعد --login: يحفظ session.json (سرّي، لا ترفعه)
- أو بدون تسجيل دخول في نافذة السكربت: سجّل دخولك في كروم العادي، صدّر الكوكيز بإضافة Cookie-Editor
  (Export ثم JSON) باسم cookies.json بجانب السكربت، ثم: python watch_local.py --import-cookies
- أضف في Secrets بالمستودع: WEBOOK_STATE (محتوى session.json)
  و TG_TOKEN و TG_CHAT_ID. الرابط يتغير بمتغير EVENT_URL إن احتجت.
- بروكسي (اختياري، مثلًا سعودي سكني عشان الأسعار بالريال): سر باسم PROXY_URL بصيغة http://user:pass@host:port
- قد تمنعه حماية Cloudflare على سيرفرات GitHub؛ السكربت يبلّغك على تيليجرام لو صار كذا.

التنبيه لمحادثتك الخاصة فقط: ضع TG_TOKEN و TG_CHAT_ID في ملف .env بجانب السكربت
(سطرين: TG_TOKEN=... و TG_CHAT_ID=...) أو كمتغيرات بيئة. لا ترفع .env على GitHub.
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

from PIL import Image
from playwright.sync_api import sync_playwright

HERE = Path(__file__).resolve().parent
DEFAULT_URL = "https://webook.com/ar/events/afc-elite-al-hilal-vs-al-ain-17635907/book"
URL = os.environ.get("EVENT_URL") or DEFAULT_URL
PROFILE = str(HERE / "chrome_profile")  # ملف تعريف منفصل، ما يلمس كرومك العادي
POS_FILE = HERE / "positions.json"
STATE_FILE = HERE / "state.json"
SESSION_FILE = HERE / "session.json"
VIEWPORT = {"width": 1400, "height": 900}  # لازم يكون ثابت بين المعايرة والمراقبة
SECTIONS_FILE = HERE / "sections.txt"  # الأقسام اللي تراقبها، مفصولة بفاصلة (مثال: S54,S55)
FRAC_MIN = 0.12  # أقل نسبة بكسلات ملوّنة داخل القسم لاعتباره "متاح"
# مواقع الأقسام بالبكسل (لقطة 1400x900) محسوبة من لقطة الخريطة؛ مركز كل قسم
_SCREEN = {
    "S50": (1060, 457), "S51": (1098, 457), "S52": (1149, 457),
    "S53": (1060, 494), "S54": (1098, 494), "S55": (1149, 494),
    "S56": (1060, 534), "S57": (1098, 534), "S58": (1149, 534),
    "S59": (1060, 574), "S60": (1098, 574), "S61": (1149, 574),
    "S62": (1060, 614), "S63": (1098, 614), "S64": (1149, 614),
    "S65": (1060, 654), "S66": (1098, 654), "S67": (1149, 654),
    "S68": (1060, 687), "S69": (1098, 687), "S70": (1149, 687),
    "S27": (620, 460), "S26": (680, 460), "S25": (722, 461),
    "S24": (620, 491), "S23": (680, 491), "S22": (722, 491),
    "S21": (620, 528), "S20": (680, 528), "S19": (722, 528),
    "S18": (620, 570), "S17": (680, 570), "S16": (722, 570),
    "S15": (620, 611), "S14": (680, 611), "S13": (722, 611),
    "S12": (620, 651), "S11": (680, 651), "S10": (722, 651),
    "S09": (620, 682), "S08": (680, 682), "S07": (722, 682),
}
SEC_POS = {k: (round((x - 86) / 0.852), round(y / 0.852)) for k, (x, y) in _SCREEN.items()}
SAT_MIN = 0.35  # أقل تشبّع يعتبر "ملوّن"
VAL_MIN = 0.25  # أقل سطوع
RADIUS = 3      # نصف قطر المنطقة المقاسة بالبكسل حول نقطة المربع

TRACK_JS = "window.addEventListener('click', function(e){window.__lc=[e.clientX,e.clientY];}, true);"


def load_env():
    f = HERE / ".env"
    if f.exists():
        for line in f.read_text(encoding="utf-8").splitlines():
            if "=" in line and not line.strip().startswith("#"):
                k, v = line.split("=", 1)
                os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


def proxy_cfg():
    """بروكسي اختياري من PROXY_URL (مثل http://user:pass@host:port). يمرّر لبلاي رايت بدون طباعة البيانات."""
    raw = (os.environ.get("PROXY_URL") or "").strip()
    if not raw:
        return None
    if "://" not in raw:
        raw = "http://" + raw
    u = urllib.parse.urlparse(raw)
    cfg = {"server": f"{u.scheme}://{u.hostname}:{u.port}"}
    if u.username:
        cfg["username"] = urllib.parse.unquote(u.username)
        cfg["password"] = urllib.parse.unquote(u.password or "")
    print("بروكسي مفعّل:", u.hostname)
    return cfg


def tg(method, fields, files=None):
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
                body += f'--{boundary}\r\nContent-Disposition: form-data; name="{k}"; filename="{name}"\r\nContent-Type: image/png\r\n\r\n'.encode()
                body += data + b"\r\n"
            body += f"--{boundary}--\r\n".encode()
            req = urllib.request.Request(
                f"https://api.telegram.org/bot{token}/{method}", body,
                {"Content-Type": f"multipart/form-data; boundary={boundary}"})
        else:
            req = urllib.request.Request(
                f"https://api.telegram.org/bot{token}/{method}", urllib.parse.urlencode(fields).encode())
        urllib.request.urlopen(req, timeout=30)
        return True
    except Exception as e:
        print("فشل إرسال تيليجرام:", e)
        return False


def alert(text, png):
    print("\n" + "=" * 50 + f"\n{text}\n" + "=" * 50)
    tg("sendPhoto", {"caption": text}, {"photo": ("map.png", png)}) or tg("sendMessage", {"text": text})
    try:
        import winsound
        for _ in range(5):
            winsound.Beep(1200, 400)
    except Exception:
        print("\a")


def chart_frame(page, timeout=60):
    end = time.time() + timeout
    while time.time() < end:
        for f in page.frames:
            if "seatcloud" in f.url and f.url != "about:blank":
                return f
        time.sleep(1)
    return None


def dismiss(page):
    """يقفل نافذة الكوكيز ونافذة شرح اختيار المقعد (الثانية داخل إطار الخريطة)."""
    for name in ["رفض الكل الغير ضروري", "حسناً", "حسنا"]:
        for fr in list(page.frames):
            try:
                fr.get_by_text(name, exact=True).first.click(timeout=2500)
                page.wait_for_timeout(1200)
                break
            except Exception:
                pass


def open_map(page, settle=6000):
    page.goto(URL, wait_until="domcontentloaded", timeout=60000)
    page.wait_for_timeout(5000)
    dismiss(page)
    f = chart_frame(page, timeout=40)
    page.wait_for_timeout(settle)  # يخلص تحميل الخريطة
    dismiss(page)  # نافذة الشرح تظهر بعد تحميل الخريطة
    page.wait_for_timeout(1500)
    return f


def shot(page):
    page.mouse.move(2, 2)  # نبعد الماوس عشان ما يلوّن المربع (hover)
    page.wait_for_timeout(800)
    return page.screenshot(scale="css")


def watched():
    raw = os.environ.get("WATCH") or (SECTIONS_FILE.read_text(encoding="utf-8") if SECTIONS_FILE.exists() else "S54")
    names = [x.strip().upper() for x in raw.replace("\n", ",").split(",") if x.strip()]
    return [n for n in names if n in SEC_POS] or ["S54"]


def colored_frac(png, x, y, w=16, h=12):
    """نسبة البكسلات الملوّنة (تشبّع وسطوع كافيين) داخل مستطيل حول مركز القسم."""
    img = Image.open(io.BytesIO(png)).convert("RGB")
    n = c = 0
    for i in range(max(0, x - w), min(img.width, x + w + 1)):
        for j in range(max(0, y - h), min(img.height, y + h + 1)):
            r, g, b = img.getpixel((i, j))
            _, sat, val = colorsys.rgb_to_hsv(r / 255, g / 255, b / 255)
            n += 1
            c += sat >= SAT_MIN and val >= VAL_MIN
    return c / max(n, 1)


def annotate(png, names, hot):
    """يقصّ المنطقة حول الأقسام اللي نزلت، يكبّرها، ويحط إطار أحمر عليها."""
    from PIL import ImageDraw
    img = Image.open(io.BytesIO(png)).convert("RGB")
    d = ImageDraw.Draw(img)
    for n in hot:
        x, y = SEC_POS[n]
        d.rectangle((x - 24, y - 20, x + 24, y + 20), outline=(255, 40, 40), width=3)
    xs = [SEC_POS[n][0] for n in hot]
    ys = [SEC_POS[n][1] for n in hot]
    left, right = max(0, min(xs) - 130), min(img.width, max(xs) + 70)
    top, bottom = max(0, min(ys) - 130), min(img.height, max(ys) + 130)
    crop = img.crop((left, top, right, bottom))
    crop = crop.resize((crop.width * 2, crop.height * 2), Image.LANCZOS)
    out = io.BytesIO()
    crop.save(out, "PNG")
    return out.getvalue()


def import_cookies():
    """يحوّل كوكيز Cookie-Editor (cookies.json) إلى session.json بصيغة Playwright، بدون فتح متصفح."""
    src = HERE / "cookies.json"
    if not src.exists():
        raise SystemExit("ما لقيت cookies.json بجانب السكربت")
    same = {"no_restriction": "None", "lax": "Lax", "strict": "Strict"}
    cookies = []
    for c in json.loads(src.read_text(encoding="utf-8")):
        ss = same.get(str(c.get("sameSite", "")).lower(), "Lax")
        exp = c.get("expirationDate")
        cookies.append({
            "name": c["name"],
            "value": c["value"],
            "domain": c["domain"],
            "path": c.get("path", "/"),
            "expires": float(exp) if exp and not c.get("session") else -1,
            "httpOnly": bool(c.get("httpOnly")),
            "secure": bool(c.get("secure")) or ss == "None",
            "sameSite": ss,
        })
    SESSION_FILE.write_text(json.dumps({"cookies": cookies, "origins": []}), encoding="utf-8")
    print("تم تحويل", len(cookies), "كوكي إلى", SESSION_FILE, "- سرّي: حطه في GitHub Secret باسم WEBOOK_STATE ثم احذف cookies.json")


SAME_SITE = {"no_restriction": "None", "none": "None", "lax": "Lax", "strict": "Strict"}


def clean_cookies(items):
    """يرتّب الكوكيز بصيغة يقبلها Playwright ويتجاوز أي كوكي ناقص أو غلط."""
    out = []
    for c in items:
        try:
            ss = SAME_SITE.get(str(c.get("sameSite", "")).lower(), "Lax")
            exp = c.get("expires", c.get("expirationDate"))
            exp = float(exp) if exp not in (None, "", False) and not c.get("session") else -1
            out.append({
                "name": str(c["name"]),
                "value": str(c["value"]),
                "domain": str(c["domain"]),
                "path": str(c.get("path") or "/"),
                "expires": exp,
                "httpOnly": bool(c.get("httpOnly")),
                "secure": bool(c.get("secure")) or ss == "None",
                "sameSite": ss,
            })
        except Exception:
            continue
    return out


def make_context(browser, raw):
    """ينشئ سياق متصفح ويضيف الكوكيز واحد واحد (يقبل session.json أو تصدير Cookie-Editor)."""
    data = json.loads(raw)
    items = data.get("cookies", []) if isinstance(data, dict) else data
    cookies = clean_cookies(items)
    print("كوكيز:", len(cookies), "من", len(items))
    ctx = browser.new_context(viewport=VIEWPORT, device_scale_factor=1)
    bad = []
    for c in cookies:
        try:
            ctx.add_cookies([c])
        except Exception:
            bad.append(c["name"])
    if bad:
        print("كوكيز مرفوضة (أسماء فقط):", bad)
    return ctx


def check_cycle(page, was, settle=6000):
    """يفحص مرة وحدة. يرجع الحالة: ok / login / blocked، ويحدّث was."""
    f = open_map(page, settle)
    if not f:
        text = ""
        try:
            text = page.locator("body").inner_text(timeout=5000)
        except Exception:
            pass
        return "login" if "تسجيل الدخول" in text else "blocked"
    png = shot(page)
    names = watched()
    now_map = {}
    for s in names:
        fr = colored_frac(png, *SEC_POS[s])
        now_map[s] = fr >= FRAC_MIN
        print(time.strftime("%H:%M:%S"), s, "متاح!" if now_map[s] else "غير متاح", f"(نسبة={fr:.2f})")
    new = [s for s in names if now_map[s] and not was.get(s)]
    if new:
        alert(f"🎟 نزلت تذاكر في: {', '.join(new)}\n{URL}", annotate(png, names, new))
    for s in names:
        was[s] = now_map[s]
    return "ok"


def monitor(page, interval):
    was = {}
    while True:
        try:
            st = check_cycle(page, was)
            if st != "ok":
                print(time.strftime("%H:%M:%S"), "الخريطة ما فتحت:", st, "(قد تحتاج --login)")
        except Exception as e:
            print("خطأ:", e)
        time.sleep(interval)


def ci_run():
    """تشغيل مرة وحدة على GitHub Actions: جلسة محفوظة + متصفح بدون واجهة."""
    raw = os.environ["WEBOOK_STATE"]
    state = json.loads(STATE_FILE.read_text(encoding="utf-8")) if STATE_FILE.exists() else {}
    was = state.get("was", {})
    prev = state.get("status", "ok")
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True, proxy=proxy_cfg())
        ctx = make_context(browser, raw)
        page = ctx.new_page()
        try:
            st = check_cycle(page, was, settle=10000)
        except Exception as e:
            print("خطأ:", e)
            st = "error"
        browser.close()
    print("الحالة:", st)
    if st != prev:  # نبلّغك فقط عند تغيّر الحالة، عشان ما تنزعج كل 10 دقايق
        msgs = {
            "blocked": "⚠️ ويبوك/Cloudflare منع سيرفر GitHub من فتح الخريطة. المراقبة متوقفة حتى تتحسن الحالة.",
            "login": "⚠️ الجلسة المحفوظة انتهت. سجّل دخول محليًا وحدّث السر WEBOOK_STATE.",
            "error": "⚠️ خطأ أثناء الفحص على GitHub، راجع سجل تشغيل Actions.",
            "ok": "✅ المراقبة على GitHub رجعت تشتغل.",
        }
        tg("sendMessage", {"text": msgs.get(st, st)})
    STATE_FILE.write_text(json.dumps({"status": st, "was": was}), encoding="utf-8")


def snap_run():
    """يفتح الخريطة على GitHub ويرسل لقطة الشاشة (ملف PNG كامل الدقة) لمحادثتك. لا يحتاج positions."""
    raw = os.environ["WEBOOK_STATE"]
    st = "error"
    png = None
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True, proxy=proxy_cfg())
        ctx = make_context(browser, raw)
        page = ctx.new_page()
        try:
            f = open_map(page, settle=12000)
            st = "الخريطة فتحت" if f else "الخريطة ما فتحت (دخول أو حماية)"
            print("الإطارات:", [fr.url[:60] for fr in page.frames])
        except Exception as e:
            print("خطأ:", e)
        try:
            png = page.screenshot(scale="css")
        except Exception as e:
            print("خطأ بالتصوير:", e)
        browser.close()
    print("الحالة:", st)
    if png:
        tg("sendDocument", {"caption": f"لقطة الخريطة - {st}"}, {"document": ("map.png", png)})
    else:
        tg("sendMessage", {"text": f"فشل التصوير - {st}"})


def main():
    load_env()
    ap = argparse.ArgumentParser()
    ap.add_argument("--login", action="store_true")
    ap.add_argument("--export-session", action="store_true")
    ap.add_argument("--import-cookies", action="store_true")
    ap.add_argument("--ci", action="store_true")
    ap.add_argument("--snap", action="store_true")
    ap.add_argument("--test", action="store_true")
    ap.add_argument("--interval", type=int, default=60)
    a = ap.parse_args()

    if a.test:
        print("تم" if tg("sendMessage", {"text": "✅ تجربة تنبيه seat-watch"}) else "فشل")
        return
    if a.import_cookies:
        import_cookies()
        return
    if a.ci:
        ci_run()
        return
    if a.snap:
        snap_run()
        return

    with sync_playwright() as p:
        ctx = p.chromium.launch_persistent_context(
            PROFILE, channel="chrome", headless=False, viewport=VIEWPORT, device_scale_factor=1)
        ctx.add_init_script(TRACK_JS)
        if SESSION_FILE.exists() and not a.export_session:
            try:  # يستخدم كوكيز الجلسة المستوردة، فتفتح النافذة وأنت مسجّل دخول
                ctx.add_cookies(json.loads(SESSION_FILE.read_text(encoding="utf-8"))["cookies"])
            except Exception as e:
                print("ما قدرت أحمّل session.json:", e)
        page = ctx.pages[0] if ctx.pages else ctx.new_page()
        if a.login:
            page.goto(URL)
            input("سجّل دخولك في النافذة، وبعدها اضغط Enter هنا...")
        elif a.export_session:
            ctx.storage_state(path=str(SESSION_FILE))
            print("تم حفظ الجلسة في", SESSION_FILE, "- سرّي: حطه في GitHub Secret باسم WEBOOK_STATE ولا تشاركه")
        else:
            monitor(page, a.interval)
        ctx.close()


if __name__ == "__main__":
    main()
