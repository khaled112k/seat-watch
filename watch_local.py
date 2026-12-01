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
  CAPTCHA_API_KEY       مفتاح 2Captcha لحل Turnstile تلقائياً عند اكتشافه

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
import re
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

TURNSTILE_HOOK_SCRIPT = """
(() => {
    if (window.__turnstileHookInstalled) return;
    window.__turnstileHookInstalled = true;
    window.__turnstileCaptured = window.__turnstileCaptured || {
        sitekey: "",
        callback: null
    };

    function wrapTurnstileObj(obj) {
        if (!obj || typeof obj.render !== "function" || obj.render.__wrapped) return;
        const origRender = obj.render.bind(obj);
        const wrappedRender = function(container, params) {
            try {
                if (params && typeof params === "object") {
                    if (params.sitekey) {
                        window.__turnstileCaptured.sitekey = params.sitekey;
                    }
                    if (typeof params.callback === "function") {
                        window.__turnstileCaptured.callback = params.callback;
                    }
                }
            } catch (e) {}
            return origRender(container, params);
        };
        wrappedRender.__wrapped = true;
        obj.render = wrappedRender;
    }

    let currentTurnstile = window.turnstile;
    wrapTurnstileObj(currentTurnstile);

    try {
        Object.defineProperty(window, "turnstile", {
            configurable: true,
            get() {
                return currentTurnstile;
            },
            set(val) {
                currentTurnstile = val;
                wrapTurnstileObj(currentTurnstile);
            }
        });
    } catch (e) {}
})();
"""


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
            boundary = uuid.
