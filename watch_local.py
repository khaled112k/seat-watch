"""يراقب خريطة ويبوك التفاعلية (النصر x الهلال) بالتصوير فقط، وينبّهك لما يتلوّن مربع L9 أو L11.

الفكرة: المربع اللي ما فيه مقاعد يظهر رمادي/داكن، ولما يتوفر فيه مقاعد يتلوّن.
السكربت يصوّر الصفحة، ويقيس تشبّع اللون عند موقع كل مربع، وإذا صار ملوّن يرسل لك لقطة على تيليجرام.

التثبيت (مرة وحدة):
    pip install playwright pillow
    playwright install chrome

الخطوات:
1) python watch_local.py --login        سجّل دخولك بنفسك في النافذة ثم Enter (مرة وحدة)
2) python watch_local.py --calibrate    اضغط على مربع L9 ثم L11 في الخريطة (مرة وحدة)
3) python watch_local.py --test         يرسل رسالة تجربة لمحادثتك
4) python watch_local.py --interval 60  المراقبة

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
URL = "https://webook.com/ar/sa/ruh/sports-event/events/rsl-26-27-nassr-vs-al-hilal-m7g1a8l6z5/book"
PROFILE = str(HERE / "chrome_profile")  # ملف تعريف منفصل، ما يلمس كرومك العادي
POS_FILE = HERE / "positions.json"
VIEWPORT = {"width": 1400, "height": 900}  # لازم يكون ثابت بين المعايرة والمراقبة
SECTIONS = ["L9", "L11"]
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


def open_map(page):
    page.goto(URL)
    f = chart_frame(page)
    page.wait_for_timeout(6000)  # يخلص تحميل الخريطة
    return f


def shot(page):
    page.mouse.move(2, 2)  # نبعد الماوس عشان ما يلوّن المربع (hover)
    page.wait_for_timeout(800)
    return page.screenshot(scale="css")


def measure(png, x, y):
    img = Image.open(io.BytesIO(png)).convert("RGB")
    box = img.crop((int(x) - RADIUS, int(y) - RADIUS, int(x) + RADIUS + 1, int(y) + RADIUS + 1))
    px = list(box.getdata())
    sat = sum(colorsys.rgb_to_hsv(r / 255, g / 255, b / 255)[1] for r, g, b in px) / len(px)
    val = sum(colorsys.rgb_to_hsv(r / 255, g / 255, b / 255)[2] for r, g, b in px) / len(px)
    return sat, val


def is_colored(sat, val):
    return sat >= SAT_MIN and val >= VAL_MIN


def calibrate(page):
    pos = {}
    for s in SECTIONS:
        f = open_map(page)
        if not f:
            raise SystemExit("الخريطة ما فتحت، شغّل --login أول")
        input(f"اضغط بالماوس على وسط مربع {s} في الخريطة (بدون اختيار مقعد)، وبعدها اضغط Enter هنا...")
        last = f.evaluate("window.__lc || null")
        if not last:
            raise SystemExit("ما التقطت ضغطتك، جرّب مرة ثانية")
        off = f.frame_element().bounding_box()
        pos[s] = [off["x"] + last[0], off["y"] + last[1]]
        print(s, "->", pos[s])
    POS_FILE.write_text(json.dumps(pos), encoding="utf-8")
    print("تم حفظ المواقع في", POS_FILE)


def monitor(page, interval):
    if not POS_FILE.exists():
        raise SystemExit("شغّل --calibrate أول")
    pos = json.loads(POS_FILE.read_text(encoding="utf-8"))
    was = {s: False for s in SECTIONS}
    while True:
        try:
            f = open_map(page)
            if not f:
                print(time.strftime("%H:%M:%S"), "الخريطة ما فتحت (قد تحتاج --login)")
            else:
                png = shot(page)
                for s in SECTIONS:
                    sat, val = measure(png, *pos[s])
                    now = is_colored(sat, val)
                    print(time.strftime("%H:%M:%S"), s, "ملوّن!" if now else "ما فيه", f"(تشبع={sat:.2f} سطوع={val:.2f})")
                    if now and not was[s]:
                        alert(f"🎟 تلوّن مربع {s} (النصر × الهلال) - تحقق الآن", png)
                    was[s] = now
        except Exception as e:
            print("خطأ:", e)
        time.sleep(interval)


def main():
    load_env()
    ap = argparse.ArgumentParser()
    ap.add_argument("--login", action="store_true")
    ap.add_argument("--calibrate", action="store_true")
    ap.add_argument("--test", action="store_true")
    ap.add_argument("--interval", type=int, default=60)
    a = ap.parse_args()

    if a.test:
        print("تم" if tg("sendMessage", {"text": "✅ تجربة تنبيه seat-watch"}) else "فشل")
        return

    with sync_playwright() as p:
        ctx = p.chromium.launch_persistent_context(
            PROFILE, channel="chrome", headless=False, viewport=VIEWPORT, device_scale_factor=1)
        ctx.add_init_script(TRACK_JS)
        page = ctx.pages[0] if ctx.pages else ctx.new_page()
        if a.login:
            page.goto(URL)
            input("سجّل دخولك في النافذة، وبعدها اضغط Enter هنا...")
        elif a.calibrate:
            calibrate(page)
        else:
            monitor(page, a.interval)
        ctx.close()


if __name__ == "__main__":
    main()
