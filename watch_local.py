"""يفتح صفحة حجز مباراة النصر x الهلال على ويبوك ويفحص مربعات L9 و L11 كل فترة.

التشغيل (مرة وحدة للتثبيت):
    pip install playwright
    playwright install chrome

1) تسجيل الدخول (مرة وحدة): تفتح نافذة، سجّل دخولك بنفسك، ثم اقفل النافذة
    python watch_local.py --login

2) تعرّف على شكل البيانات (أول مرة، عشان نضبط الفحص):
    python watch_local.py --discover

3) المراقبة:
    python watch_local.py --interval 120

للتنبيه على تيليجرام (لمحادثتك الخاصة فقط): اضبط TG_TOKEN و TG_CHAT_ID كمتغيرات بيئة.
"""
import argparse
import os
import re
import time
import urllib.parse
import urllib.request
from pathlib import Path

from playwright.sync_api import sync_playwright

URL = "https://webook.com/ar/sa/ruh/sports-event/events/rsl-26-27-nassr-vs-al-hilal-m7g1a8l6z5/book"
PROFILE = str(Path(__file__).with_name("chrome_profile"))  # ملف تعريف منفصل، ما يلمس كرومك العادي
SECTIONS = ["L9", "L11"]
NONE_TEXT = "لا توجد مقاعد متاحة"  # النص اللي يظهر على مربع ما فيه مقاعد


def dm(msg):
    """تنبيه تيليجرام لمحادثتك الخاصة فقط (TG_CHAT_ID = رقم محادثتك أنت، مو القناة)."""
    token, chat = os.environ.get("TG_TOKEN"), os.environ.get("TG_CHAT_ID")
    if not (token and chat):
        return
    try:
        data = urllib.parse.urlencode({"chat_id": chat, "text": msg}).encode()
        urllib.request.urlopen(f"https://api.telegram.org/bot{token}/sendMessage", data, timeout=20)
    except Exception as e:
        print("فشل إرسال تيليجرام:", e)


def beep(msg):
    dm(msg)
    print("\n" + "=" * 50 + f"\n{msg}\n" + "=" * 50)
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


def check_section(page, frame, name):
    """يرجع True لو فيه مقاعد، False لو ما فيه، None لو ما قدر يحدد."""
    loc = frame.get_by_text(re.compile(rf"^\s*{name}\s*$")).first
    if loc.count() == 0:
        return None
    loc.hover(force=True, timeout=5000)
    page.wait_for_timeout(700)
    body = frame.locator("body").inner_text() + page.locator("body").inner_text()
    return NONE_TEXT not in body


def discover(page):
    out = Path(__file__).with_name("discover")
    out.mkdir(exist_ok=True)
    hits = []

    def on_resp(r):
        try:
            t = r.text()
            if any(s in t for s in SECTIONS):
                hits.append(r.url.split("?")[0])
                (out / f"resp_{len(hits)}.txt").write_text(t[:200000], encoding="utf-8")
        except Exception:
            pass

    page.on("response", on_resp)
    page.goto(URL)
    f = chart_frame(page)
    page.wait_for_timeout(15000)
    if f:
        (out / "frame.html").write_text(f.content(), encoding="utf-8")
    print("ردود فيها L9/L11:", hits or "ما لقيت")
    print("الملفات في:", out)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--login", action="store_true")
    ap.add_argument("--discover", action="store_true")
    ap.add_argument("--interval", type=int, default=120)
    a = ap.parse_args()

    with sync_playwright() as p:
        ctx = p.chromium.launch_persistent_context(PROFILE, channel="chrome", headless=False)
        page = ctx.pages[0] if ctx.pages else ctx.new_page()
        if a.login:
            page.goto(URL)
            input("سجّل دخولك في النافذة، وبعدها اضغط Enter هنا...")
        elif a.discover:
            discover(page)
            input("اضغط Enter للإغلاق...")
        else:
            while True:
                try:
                    page.goto(URL)
                    f = chart_frame(page)
                    page.wait_for_timeout(5000)
                    if not f:
                        print(time.strftime("%H:%M:%S"), "الخريطة ما فتحت (قد تحتاج تسجيل دخول)")
                    else:
                        for s in SECTIONS:
                            r = check_section(page, f, s)
                            print(time.strftime("%H:%M:%S"), s, {True: "متاح!", False: "ما فيه", None: "ما قدرت أحدد"}[r])
                            if r:
                                page.screenshot(path=f"{s}_{int(time.time())}.png")
                                beep(f"توفرت مقاعد في {s}")
                except Exception as e:
                    print("خطأ:", e)
                time.sleep(a.interval)
        ctx.close()


if __name__ == "__main__":
    main()
