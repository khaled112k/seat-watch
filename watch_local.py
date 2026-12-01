import os
import re
import time
import requests
from datetime import datetime
from playwright.sync_api import sync_playwright
from PIL import Image

# ==========================================
# إعدادات التلجرام والكابتشا
# ==========================================
TG_TOKEN = os.environ.get("TG_TOKEN")
TG_CHAT_ID = os.environ.get("TG_CHAT_ID")
CAPTCHA_API_KEY = os.environ.get("CAPTCHA_API_KEY")

# ==========================================
# دوال مساعدة (تلجرام وكابتشا)
# ==========================================

def send_telegram_message(text):
    """إرسال رسالة نصية إلى تيليجرام."""
    if not TG_TOKEN or not TG_CHAT_ID:
        print("Telegram credentials missing.")
        return
    url = f"https://api.telegram.org/bot{TG_TOKEN}/sendMessage"
    try:
        requests.post(url, json={"chat_id": TG_CHAT_ID, "text": text})
    except Exception as e:
        print(f"Telegram error: {e}")

def solve_captcha_2captcha(api_key, page_url, site_key, user_agent, captcha_type="turnstile"):
    """إرسال طلب حل الكابتشا إلى 2Captcha والانتظار للحصول على التوكن."""
    # إنشاء المهمة
    create_url = "http://2captcha.com/in.php"
    data = {
        "key": api_key,
        "method": "turnstile", # أو userrecaptcha حسب النوع
        "sitekey": site_key,
        "pageurl": page_url,
        "json": 1,
        "userAgent": user_agent
    }
    
    # تعديل بسيط إذا كان النوع reCAPTCHA v3
    if "recaptcha" in captcha_type.lower():
        data["method"] = "userrecaptcha"
        data["version"] = "v3"
        data["min_score"] = "0.3"
        data["action"] = "verify"

    try:
        resp = requests.post(create_url, data=data)
        resp.raise_for_status()
        result = resp.json()
        
        if result["status"] != 1:
            print(f"2Captcha Error: {result.get('request')}")
            return None
        
        task_id = result["request"]
        print(f"تم إنشاء مهمة الكابتشا: {task_id}. جاري الانتظار...")
        
        # استطلاع النتيجة
        retrieve_url = "http://2captcha.com/res.php"
        for _ in range(20): # محاولة لمدة دقيقة تقريباً
            time.sleep(3)
            params = {
                "key": api_key,
                "action": "get",
                "id": task_id,
                "json": 1
            }
            resp = requests.get(retrieve_url, params=params)
            resp.raise_for_status()
            result = resp.json()
            
            if result["status"] == 1:
                print("تم حل الكابتشا بنجاح.")
                return result["request"]
            elif result["request"] == "CAPCHA_NOT_READY":
                print("الكابتشا جاري الحل...")
            else:
                print(f"فشل الحل: {result.get('request')}")
                return None
    except Exception as e:
        print(f"خطأ في الاتصال بـ 2Captcha: {e}")
        return None

# ==========================================
# دوال التشغيل الرئيسية
# ==========================================

def dismiss_popups(page):
    """يقفل النوافذ المنبثقة في الإطار الرئيسي فقط."""
    try:
        main = page.main_frame
        # زر "رفض الكل" للكوكيز
        if main.locator('button:has-text("رفض الكل")').count() > 0:
            main.click('button:has-text("رفض الكل")', timeout=2000)
            page.wait_for_timeout(1000)
        # زر "حسناً" أو أي تنبيهات أخرى
        if main.locator('button:has-text("حسناً")').count() > 0:
            main.click('button:has-text("حسناً")', timeout=2000)
            page.wait_for_timeout(1000)
    except Exception as e:
        print(f"خطأ أثناء إغلاق النوافذ: {e}")

def detect_and_solve_turnstile(page):
    """يكتشف ويحل Turnstile مع حقن توكن متعدد الطرق."""
    # كلمات مفتاحية تدل على وجود الحماية
    challenge_markers
