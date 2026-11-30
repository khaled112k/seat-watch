"""يراقب توفر مقاعد في مربعات L11 و L9 ويرسل تنبيه تيليجرام.

غير شيء واحد فقط: دالة fetch_seats() عشان ترجع قائمة مقاعد من مصدر البيانات الفعلي.
كل مقعد = dict فيه: section (اسم المربع) و status (حالة المقعد).
التنبيه يروح لمحادثتك الخاصة فقط: TG_CHAT_ID = رقم محادثتك أنت، مو القناة.
"""
import json
import os
import sys
import urllib.parse
import urllib.request

WATCH = {s.strip().upper() for s in os.environ.get("WATCH_SECTIONS", "L11,L9").split(",")}
SEATS_URL = os.environ.get("SEATS_URL", "")  # رابط JSON لبيانات المقاعد (تحدده أنت)
AVAILABLE = {"free", "available"}


def fetch_seats():
    if not SEATS_URL:
        sys.exit("SEATS_URL غير مضبوط: حط رابط بيانات المقاعد في GitHub Secrets")
    req = urllib.request.Request(SEATS_URL, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=30) as r:
        data = json.load(r)
    # عدّل هذا الجزء حسب شكل الرد الفعلي:
    return [{"section": s.get("section"), "status": s.get("status")} for s in data]


def notify(text):
    token, chat = os.environ.get("TG_TOKEN"), os.environ.get("TG_CHAT_ID")
    if not (token and chat):
        print(text)
        return
    body = urllib.parse.urlencode({"chat_id": chat, "text": text}).encode()
    urllib.request.urlopen(f"https://api.telegram.org/bot{token}/sendMessage", body, timeout=30)


def main():
    counts = {}
    for seat in fetch_seats():
        sec = str(seat["section"]).upper()
        if sec in WATCH and str(seat["status"]).lower() in AVAILABLE:
            counts[sec] = counts.get(sec, 0) + 1
    if counts:
        lines = [f"{s}: {n} مقعد متاح" for s, n in sorted(counts.items())]
        notify("🎟 توفرت مقاعد (النصر × الهلال)\n" + "\n".join(lines))
    else:
        print("لا مقاعد متاحة في", ", ".join(sorted(WATCH)))


if __name__ == "__main__":
    main()
