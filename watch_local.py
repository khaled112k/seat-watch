import io
import json
import os
import time
import urllib.request
from pathlib import Path
from PIL import Image, ImageDraw
from playwright.sync_api import sync_playwright

# ======================================================================
# إعدادات عامة وهوية موحدة بدون بروكسي
# ======================================================================
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)

STATE_FILE = Path("state.json")
LOOP_MINUTES = int(os.getenv("LOOP_MINUTES", "0"))
INTERVAL_SECONDS = int(os.getenv("INTERVAL_SECONDS", "30"))
FRAC_MIN = float(os.getenv("FRAC_MIN", "0.15"))
EVENT_URL = os.getenv("https://webook.com/ar/SA/RUH/sports-event/events/rsl-26-27-nassr-vs-al-hilal-m7g1a8l6z5/book", "")
CROP = {"left": 120, "top": 120, "right": 120, "bottom": 120, "zoom": 2}

TURNSTILE_HOOK_SCRIPT = """
(() => {
    if (window.__turnstileHookInstalled) return;
    window.__turnstileHookInstalled = true;
    window.__turnstileCaptured = window.__turnstileCaptured || {
        sitekey: "",
        callback: null,
        expiredCallback: null,
        errorCallback: null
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
                    if (typeof params["expired-callback"] === "function") {
                        window.__turnstileCaptured.expiredCallback = params["expired-callback"];
                    }
                    if (typeof params["error-callback"] === "function") {
                        window.__turnstileCaptured.errorCallback = params["error-callback"];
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
# 4.5) التعامل مع Cloudflare Turnstile (بعد إغلاق الكوكيز)
# ======================================================================
def install_turnstile_hook(page):
    """يثبّت مراقب turnstile.render لالتقاط sitekey ودالة callback تلقائياً."""
    try:
        page.add_init_script(TURNSTILE_HOOK_SCRIPT)
        page.evaluate(TURNSTILE_HOOK_SCRIPT)
    except Exception as e:
        print(f"[Turnstile] تعذّر تثبيت Hook: {e}")


def solve_turnstile_2captcha(api_key: str, page_url: str, site_key: str, user_agent: str) -> str:
    """يطلب توكن Turnstile بدون بروكسي مع مطابقة User-Agent."""
    print(f"[Turnstile] إرسال طلب حل الكابتشا... sitekey={site_key[:10]}...")
    create_payload = json.dumps({
        "clientKey": api_key,
        "task": {
            "type": "TurnstileTaskProxyless",
            "websiteURL": page_url,
            "websiteKey": site_key,
            "userAgent": user_agent,
        },
    }).encode("utf-8")

    req = urllib.request.Request(
        "https://api.2captcha.com/createTask",
        data=create_payload,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=30) as resp:
        create_res = json.loads(resp.read().decode("utf-8"))

    if create_res.get("errorId") != 0:
        raise RuntimeError(f"فشل إنشاء مهمة 2Captcha: {create_res}")

    task_id = create_res["taskId"]
    print(f"[Turnstile] تم إنشاء المهمة بنجاح (taskId={task_id})، بانتظار الحل...")

    for attempt in range(1, 25):
        time.sleep(3)
        res_payload = json.dumps({"clientKey": api_key, "taskId": task_id}).encode("utf-8")
        res_req = urllib.request.Request(
            "https://api.2captcha.com/getTaskResult",
            data=res_payload,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(res_req, timeout=30) as resp:
            result = json.loads(resp.read().decode("utf-8"))

        if result.get("errorId") != 0:
            raise RuntimeError(f"خطأ أثناء جلب نتيجة 2Captcha: {result}")

        if result.get("status") == "ready":
            token = result["solution"]["token"]
            print(f"[Turnstile] تم استلام التوكن بنجاح بعد {attempt * 3} ثانية.")
            return token

    raise TimeoutError("انتهت مهلة انتظار توكن Turnstile من 2Captcha.")


def extract_turnstile_info(page) -> dict:
    """يستخرج sitekey ووجود callback من turnstile.render أولاً ثم من عناصر الصفحة كاحتياط."""
    try:
        info = page.evaluate(
            """() => {
                const cap = window.__turnstileCaptured || {};
                let sitekey = cap.sitekey || "";
                if (!sitekey) {
                    const el = document.querySelector('[data-sitekey], .cf-turnstile');
                    if (el && el.getAttribute('data-sitekey')) {
                        sitekey = el.getAttribute('data-sitekey');
                    }
                }
                if (!sitekey) {
                    const iframes = Array.from(document.querySelectorAll('iframe[src*="challenges.cloudflare.com"]'));
                    for (const f of iframes) {
                        const m = f.src.match(/0x[0-9A-Za-z_-]{10,}/);
                        if (m) {
                            sitekey = m[0];
                            break;
                        }
                    }
                }
                return {
                    sitekey,
                    hasCallback: typeof cap.callback === "function"
                };
            }"""
        )
        return info or {"sitekey": "", "hasCallback": False}
    except Exception:
        return {"sitekey": "", "hasCallback": False}


def apply_turnstile_token(page, token: str) -> dict:
    """يضع التوكن في cf-turnstile-response ويستدعي callback الملتقط فوراً."""
    return page.evaluate(
        """(tok) => {
            const inputs = document.querySelectorAll(
                'input[name="cf-turnstile-response"], textarea[name="cf-turnstile-response"]'
            );
            inputs.forEach(inp => {
                inp.value = tok;
                inp.dispatchEvent(new Event('input', { bubbles: true }));
                inp.dispatchEvent(new Event('change', { bubbles: true }));
            });

            const cap = window.__turnstileCaptured || {};
            let callbackCalled = false;
            if (typeof cap.callback === "function") {
                cap.callback(tok);
                callbackCalled = true;
            }
            return {
                inputsCount: inputs.length,
                callbackCalled
            };
        }""",
        token,
    )


def handle_turnstile_if_needed(page, auto_wait_sec=10) -> bool:
    """
    ينتظر الفحص التلقائي بعد إغلاق الكوكيز، وإذا لم يكتمل يحل Turnstile عبر 2Captcha
    ثم يعبّئ cf-turnstile-response ويستدعي callback فوراً.
    """
    deadline = time.time() + auto_wait_sec
    while time.time() < deadline:
        try:
            body_text = page.locator("body").inner_text(timeout=2000)
        except Exception:
            body_text = ""

        if "يتم التحقق الآن" not in body_text and "فحص أمني سريع" not in body_text:
            return True
        time.sleep(1)

    print("[Turnstile] الفحص التلقائي لم يكتمل، جاري محاولة الحل عبر API...")
    api_key = os.getenv("CAPTCHA_API_KEY", "").strip()
    if not api_key:
        print("[Turnstile] متغير CAPTCHA_API_KEY غير مضبوط.")
        return False

    info = extract_turnstile_info(page)
    site_key = info.get("sitekey", "")
    print(f"[Turnstile] sitekey={site_key[:10] + '...' if site_key else 'غير موجود'} | hasCallback={info.get('hasCallback')}")
    if not site_key:
        print("[Turnstile] تعذّر استخراج sitekey من turnstile.render أو الصفحة.")
        return False

    try:
        current_ua = page.evaluate("navigator.userAgent")
        token = solve_turnstile_2captcha(api_key, page.url, site_key, current_ua)
        apply_res = apply_turnstile_token(page, token)
        print(f"[Turnstile] تم الحقن: inputs={apply_res.get('inputsCount')} | callbackCalled={apply_res.get('callbackCalled')}")

        time.sleep(4)
        body_text = page.locator("body").inner_text(timeout=3000)
        passed = "يتم التحقق الآن" not in body_text and "فحص أمني سريع" not in body_text
        print("[Turnstile] نتيجة التحقق بعد استدعاء callback:", "نجح ✅" if passed else "لا يزال معلقاً ❌")
        return passed
    except Exception as e:
        print(f"[Turnstile] فشل الحل أو الحقن: {e}")
        return False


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

    # يفترض أن إغلاق نافذة الكوكيز يتم قبل أو أثناء هذه الخطوة؛ هنا نتحقق من Turnstile ونتجاوزه إن ظهر
    if not handle_turnstile_if_needed(page, auto_wait_sec=10):
        return "blocked"

    if not frame:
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
        # تأكد أن make_context يستخدم USER_AGENT عند إنشاء السياق
        page = make_context(browser, raw).new_page()
        install_turnstile_hook(page)
        print("User-Agent الفعلي:", page.evaluate("navigator.userAgent"))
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
```[cite: 1, 2, 3]

### طريقة التحقق قبل الاعتماد
* **التحقق:** تأكد أن الدوال `make_context`، `open_map`، `take_screenshot`، `watched_sections`، `colored_fraction`، `send_alert`، `load_positions`، و`tg` موجودة ومُعرّفة في ملفك الأساسي، وأن `make_context` يمرر `user_agent=USER_AGENT`، ثم شغّل تجربة قصيرة وراقب مخرجات `[Turnstile]` في السجل[cite: 2, 3].
