import asyncio
import json
import os
import io
import hashlib
from pathlib import Path

import requests
from PIL import Image, ImageChops, ImageStat
from playwright.async_api import async_playwright

# ===== الإعدادات من متغيرات البيئة (GitHub Secrets) =====
TARGET_URL  = os.environ["TARGET_URL"]
TG_TOKEN    = os.environ["TG_TOKEN"]
TG_CHAT_ID  = os.environ["TG_CHAT_ID"]
STATE_FILE  = os.environ.get("WEBOOK_STATE", "state.json")  # كوكيز الجلسة

# ملفات العمل
REGIONS_FILE = "regions.json"
HASH_STORE   = "regions_state.json"   # يحفظ آخر بصمة لكل منطقة
MAP_SELECTOR = "canvas, svg, #seatmap, .seatmap"  # عدّله حسب عنصر الخريطة الحقيقي


def load_regions():
    with open(REGIONS_FILE, encoding="utf-8") as f:
        data = json.load(f)
    return data["regions"], float(data.get("threshold", 6.0))


def load_prev_state():
    if Path(HASH_STORE).exists():
        with open(HASH_STORE, encoding="utf-8") as f:
            return json.load(f)
    return {}


def save_state(state):
    with open(HASH_STORE, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2)


def region_fingerprint(img):
    """بصمة سريعة: متوسط الألوان لكل قناة."""
    stat = ImageStat.Stat(img.convert("RGB"))
    return [round(v, 2) for v in stat.mean]


def diff_percent(img_a, img_b):
    """نسبة الاختلاف البصري بين صورتين لنفس المنطقة."""
    if img_a.size != img_b.size:
        img_b = img_b.resize(img_a.size)
    diff = ImageChops.difference(img_a.convert("RGB"), img_b.convert("RGB"))
    stat = ImageStat.Stat(diff)
    # متوسط الفرق على القنوات الثلاث منسوب لـ255
    return (sum(stat.mean) / 3.0) / 255.0 * 100.0


def send_telegram_photo(img_bytes, caption):
    url = f"https://api.telegram.org/bot{TG_TOKEN}/sendPhoto"
    files = {"photo": ("region.png", img_bytes, "image/png")}
    data  = {"chat_id": TG_CHAT_ID, "caption": caption}
    try:
        requests.post(url, data=data, files=files, timeout=30)
    except Exception as e:
        print(f"[خطأ تلقرام] {e}")


def send_telegram_text(text):
    url = f"https://api.telegram.org/bot{TG_TOKEN}/sendMessage"
    try:
        requests.post(url, data={"chat_id": TG_CHAT_ID, "text": text}, timeout=30)
    except Exception as e:
        print(f"[خطأ تلقرام] {e}")


async def capture_map(page):
    """يصوّر كامل منطقة الخريطة ويرجعها كصورة PIL."""
    # ننتظر تحميل الخريطة
    await page.wait_for_timeout(4000)
    try:
        el = await page.query_selector(MAP_SELECTOR)
        if el:
            png = await el.screenshot()
        else:
            png = await page.screenshot(full_page=True)
    except Exception:
        png = await page.screenshot(full_page=True)
    return Image.open(io.BytesIO(png))


def crop_region(full_img, r):
    box = (r["x"], r["y"], r["x"] + r["w"], r["y"] + r["h"])
    return full_img.crop(box)


async def main():
    regions, threshold = load_regions()
    prev_state = load_prev_state()
    new_state  = dict(prev_state)

    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True, args=["--no-sandbox"])

        context_kwargs = {"viewport": {"width": 1600, "height": 1000}}
        if Path(STATE_FILE).exists():
            context_kwargs["storage_state"] = STATE_FILE

        context = await browser.new_context(**context_kwargs)
        page = await context.new_page()

        print("فتح الصفحة...")
        await page.goto(TARGET_URL, wait_until="networkidle", timeout=90000)

        full_img = await capture_map(page)
        full_img.save("last_full_map.png")  # للتشخيص: شوفها عشان تضبط الإحداثيات

        alerts = 0
        for r in regions:
            name = r["name"]
            crop = crop_region(full_img, r)

            # نحفظ صورة المنطقة الحالية
            buf = io.BytesIO()
            crop.save(buf, format="PNG")
            crop_bytes = buf.getvalue()

            fp = region_fingerprint(crop)
            prev = prev_state.get(name)

            if prev is None:
                # أول مرة نشوف المنطقة — نسجّل فقط
                print(f"[تسجيل أولي] {name}")
                new_state[name] = {"fp": fp}
                continue

            # مقارنة بصرية: نعيد بناء بصمة ونقارن متوسط الفرق
            # (نقارن البصمة اللونية كتقدير سريع)
            fp_prev = prev["fp"]
            delta = sum(abs(a - b) for a, b in zip(fp, fp_prev)) / 3.0 / 255.0 * 100.0

            print(f"[{name}] نسبة التغيّر ≈ {delta:.2f}%")

            if delta >= threshold:
                alerts += 1
                caption = (f"🎟️ تغيّر في: {name}\n"
                           f"نسبة التغيّر ≈ {delta:.1f}%\n"
                           f"يمكن فتح مقاعد جديدة! افتح الرابط فوراً.")
                send_telegram_photo(crop_bytes, caption)
                new_state[name] = {"fp": fp}
            else:
                new_state[name] = {"fp": fp}

        if alerts == 0:
            print("لا يوجد تغيّر في المناطق المراقَبة.")

        # نحفظ الجلسة محدّثة والحالة
        await context.storage_state(path=STATE_FILE)
        await browser.close()

    save_state(new_state)


if __name__ == "__main__":
    asyncio.run(main())
