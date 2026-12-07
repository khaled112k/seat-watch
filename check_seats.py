import base64
import json
import math
import os
import sys
import time
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import requests
from PIL import Image
from playwright.sync_api import sync_playwright

TARGET_URL = (
    "https://webook.com/ar/sa/riyadh/sports-event/events/"
    "rsl-26-27-nassr-vs-al-hilal-m7g1a8l6z5/book"
)
RIYADH_TZ = ZoneInfo("Asia/Riyadh")
SCREENSHOT_DIR = Path("artifacts")

MAP_KEYWORDS = (
    "seatcloud",
    "seats.io",
    "chart",
    "sections",
    "availability",
    "seats",
    "venue",
    "zones",
)


def now_riyadh_str() -> str:
    return datetime.now(RIYADH_TZ).strftime("%Y-%m-%d %H:%M:%S %Z")


def send_telegram_message(text: str, photo_paths: list[Path] | None = None) -> None:
    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = os.getenv("TELEGRAM_CHAT_ID", "").strip()
    if not token or not chat_id:
        print("[WARN] TELEGRAM_BOT_TOKEN أو TELEGRAM_CHAT_ID غير مضبوط؛ تم تخطي الإشعار.")
        return

    try:
        requests.post(
            f"https://api.telegram.org/bot{token}/sendMessage",
            json={"chat_id": chat_id, "text": text},
            timeout=15,
        )
        if photo_paths:
            for p in photo_paths:
                if p.exists():
                    with p.open("rb") as f:
                        requests.post(
                            f"https://api.telegram.org/bot{token}/sendPhoto",
                            data={"chat_id": chat_id, "caption": p.name},
                            files={"photo": f},
                            timeout=20,
                        )
    except Exception as exc:
        print(f"[WARN] فشل إرسال إشعار التليقرام: {exc}")


def run_with_retries(fn, step_name: str, max_attempts: int = 3):
    last_err = None
    for attempt in range(1, max_attempts + 1):
        try:
            return fn()
        except Exception as exc:
            last_err = exc
            print(f"[RETRY {attempt}/{max_attempts}] خطأ في ({step_name}): {exc}")
            time.sleep(1.5)
    raise RuntimeError(f"فشلت خطوة [{step_name}] بعد {max_attempts} محاولات: {last_err}")


def build_proxy_config() -> dict | None:
    server = os.getenv("PROXY_SERVER", "").strip()
    if not server:
        return None
    cfg: dict[str, str] = {"server": server}
    username = os.getenv("PROXY_USERNAME", "").strip()
    password = os.getenv("PROXY_PASSWORD", "").strip()
    if username:
        cfg["username"] = username
    if password:
        cfg["password"] = password
    return cfg


def is_login_wall(page) -> bool:
    url_l = page.url.lower()
    if "login" in url_l or "signin" in url_l or "auth" in url_l:
        return True
    email_inputs = page.locator(
        "input[type='email'], input[name*='email' i], input[autocomplete='email' i]"
    )
    if email_inputs.count() > 0 and email_inputs.first.is_visible():
        return True
    login_texts = ["تسجيل الدخول", "البريد الإلكتروني", "أدخل بريدك", "sign in"]
    body_text = page.inner_text("body") if page.locator("body").count() else ""
    return any(t in body_text for t in login_texts) and ("الهلال" not in body_text)


def handle_cloudflare_if_present(page, wait_seconds: int = 12) -> None:
    deadline = time.time() + wait_seconds
    while time.time() < deadline:
        body_text = page.inner_text("body") if page.locator("body").count() else ""
        title = (page.title() or "").lower()
        challenge_markers = [
            "التحقق من أنك إنسان",
            "checking your browser",
            "just a moment",
            "verify you are human",
            "cloudflare",
        ]
        if not any(m in body_text.lower() or m in title for m in challenge_markers):
            return
        time.sleep(1)


def apply_captcha_token_after_login(page) -> bool:
    token = os.getenv("CAPTCHA_TOKEN", "").strip()
    if not token:
        return False

    injected_count = page.evaluate(
        """(tok) => {
            window.__CAPTCHA_TOKEN__ = tok;
            const selectors = [
                'input[name="cf-turnstile-response"]',
                'textarea[name="cf-turnstile-response"]',
                'input[name="g-recaptcha-response"]',
                'textarea[name="g-recaptcha-response"]',
                'input[name="h-captcha-response"]',
                'textarea[name="h-captcha-response"]',
                'input[name*="captcha" i]',
                'textarea[name*="captcha" i]',
                'input[name*="turnstile" i]',
                'textarea[name*="turnstile" i]'
            ];
            let count = 0;
            for (const sel of selectors) {
                const els = document.querySelectorAll(sel);
                for (const el of els) {
                    el.value = tok;
                    el.dispatchEvent(new Event('input', { bubbles: true }));
                    el.dispatchEvent(new Event('change', { bubbles: true }));
                    count += 1;
                }
            }
            return count;
        }""",
        token,
    )
    print(f"[INFO] تم تمرير توكن الكابتشا بعد الدخول (الحقول المحدّثة: {injected_count}).")
    return True


def select_hilal_team_if_needed(page) -> None:
    body_text = page.inner_text("body") if page.locator("body").count() else ""
    if "اختر فريقك" in body_text or "الهلال" in body_text:
        hilal_candidates = [
            page.get_by_role("button", name="الهلال"),
            page.get_by_role("radio", name="الهلال"),
            page.locator("label", has_text="الهلال").first,
            page.locator("button, div, span", has_text="الهلال").first,
        ]
        for loc in hilal_candidates:
            try:
                if loc.count() > 0 and loc.first.is_visible():
                    loc.first.click(timeout=3000)
                    break
            except Exception:
                continue

        checkboxes = page.locator("input[type='checkbox']")
        for i in range(checkboxes.count()):
            cb = checkboxes.nth(i)
            try:
                if cb.is_visible() and not cb.is_checked():
                    cb.check(force=True, timeout=3000)
            except Exception:
                pass

        next_btn = page.get_by_role("button", name="اختر التذاكر")
        if next_btn.count() > 0 and next_btn.first.is_visible():
            next_btn.first.click(timeout=4000)


def attach_map_network_monitor(page, captured_events: list[dict]) -> None:
    def _on_response(response):
        try:
            if not response.ok:
                return
            url = response.url.lower()
            content_type = (response.headers.get("content-type") or "").lower()

            is_text_like = any(
                t in content_type for t in ("json", "text/", "javascript", "x-ndjson")
            )
            if not is_text_like:
                return

            if not any(k in url for k in MAP_KEYWORDS) and "json" not in content_type:
                return

            body_text = response.text()
            if not body_text or len(body_text) > 1_500_000:
                return

            has_l_ref = any(f"l{i}" in body_text.lower() for i in range(1, 14))
            if not has_l_ref and not any(
                k in url for k in ("seatcloud", "seats.io", "availability", "sections")
            ):
                return

            parsed = None
            if "json" in content_type or body_text.lstrip().startswith(("{", "[")):
                try:
                    parsed = json.loads(body_text)
                except Exception:
                    parsed = None

            captured_events.append(
                {
                    "url": response.url,
                    "status": response.status,
                    "parsed": parsed,
                }
            )
        except Exception:
            pass

    page.on("response", _on_response)


def evaluate_network_l_availability(captured_events: list[dict]) -> list[str]:
    hits: list[str] = []
    target_sections = {f"L{i}" for i in range(1, 14)}

    def _walk(obj):
        if isinstance(obj, dict):
            label = str(
                obj.get("key")
                or obj.get("label")
                or obj.get("name")
                or obj.get("section")
                or obj.get("id")
                or ""
            ).strip()
            norm_label = label.upper()

            if norm_label in target_sections:
                status_val = str(obj.get("status") or obj.get("state") or "").lower()
                available_cnt = obj.get("available") or obj.get("freeCount") or obj.get("count")
                if status_val in {"unavailable", "sold_out", "soldout", "disabled", "none"}:
                    return
                if isinstance(available_cnt, (int, float)) and available_cnt <= 0:
                    return
                hits.append(f"{norm_label} (شبكة: {status_val or available_cnt or 'متاح'})")

            for v in obj.values():
                _walk(v)

        elif isinstance(obj, list):
            for item in obj:
                _walk(item)

    for ev in captured_events:
        if ev.get("parsed") is not None:
            _walk(ev["parsed"])

    return hits


def detect_non_gray_clusters(
    image_path: Path,
    min_chroma: int = 28,
    min_cluster_pixels: int = 12,
    cluster_radius: float = 22.0,
    max_clusters: int = 8,
) -> list[dict]:
    if not image_path.exists():
        return []

    with Image.open(image_path).convert("RGB") as img:
        width, height = img.size
        pixels = img.load()

        colored_pts: list[tuple[int, int, tuple[int, int, int]]] = []
        for y in range(0, height, 2):
            for x in range(0, width, 2):
                r, g, b = pixels[x, y]
                chroma = max(r, g, b) - min(r, g, b)
                if chroma >= min_chroma:
                    colored_pts.append((x, y, (r, g, b)))

    clusters: list[dict] = []
    for x, y, rgb in colored_pts:
        placed = False
        for c in clusters:
            if math.hypot(x - c["cx"], y - c["cy"]) <= cluster_radius:
                n = c["count"]
                c["cx"] = (c["cx"] * n + x) / (n + 1)
                c["cy"] = (c["cy"] * n + y) / (n + 1)
                c["r_sum"] += rgb[0]
                c["g_sum"] += rgb[1]
                c["b_sum"] += rgb[2]
                c["count"] = n + 1
                placed = True
                break
        if not placed:
            clusters.append(
                {
                    "cx": float(x),
                    "cy": float(y),
                    "r_sum": rgb[0],
                    "g_sum": rgb[1],
                    "b_sum": rgb[2],
                    "count": 1,
                }
            )

    filtered = []
    for c in clusters:
        if c["count"] >= min_cluster_pixels:
            cnt = c["count"]
            filtered.append(
                {
                    "x": round(c["cx"]),
                    "y": round(c["cy"]),
                    "rgb": (
                        round(c["r_sum"] / cnt),
                        round(c["g_sum"] / cnt),
                        round(c["b_sum"] / cnt),
                    ),
                    "samples": cnt,
                }
            )

    filtered.sort(key=lambda item: item["samples"], reverse=True)
    return filtered[:max_clusters]


def capture_l_sections_and_hover(page) -> tuple[list[Path], str, list[str]]:
    SCREENSHOT_DIR.mkdir(parents=True, exist_ok=True)
    saved_paths: list[Path] = []
    hover_notes: list[str] = []
    detected_findings: list[str] = []

    deadline = time.time() + 10
    while time.time() < deadline:
        if page.locator("iframe[src*='seatcloud'], iframe[src*='seats.io'], iframe").count() > 0:
            break
        time.sleep(0.5)

    time.sleep(2.5)

    vp = page.viewport_size or {"width": 1024, "height": 768}
    page.mouse.move(vp["width"] * 0.65, vp["height"] * 0.65)
    for _ in range(4):
        page.mouse.wheel(250, 350)
        time.sleep(0.35)

    full_l_view = SCREENSHOT_DIR / "l_area_overview.png"
    page.screenshot(path=str(full_l_view), full_page=False)
    saved_paths.append(full_l_view)

    for _ in range(3):
        page.mouse.wheel(200, 220)
        time.sleep(0.3)

    zoom_l_view = SCREENSHOT_DIR / "l_area_zoom_l1_l13.png"
    page.screenshot(path=str(zoom_l_view), full_page=False)
    saved_paths.append(zoom_l_view)

    for shot in (full_l_view, zoom_l_view):
        clusters = detect_non_gray_clusters(shot)
        if clusters:
            coords_str = ", ".join(
                f"({item['x']}, {item['y']}) RGB{item['rgb']} [نقاط:{item['samples']}]"
                for item in clusters
            )
            detected_findings.append(f"{shot.name}: {coords_str}")

    raw_points = os.getenv("HOVER_POINTS_JSON", "[]").strip()
    if raw_points:
        try:
            points = json.loads(raw_points)
            for idx, pt in enumerate(points):
                x = float(pt["x"])
                y = float(pt["y"])
                name = str(pt.get("name", f"point_{idx+1}"))
                page.mouse.move(x, y, steps=6)
                time.sleep(0.8)
                shot = SCREENSHOT_DIR / f"hover_{idx+1}_{name}.png"
                page.screenshot(path=str(shot), full_page=False)
                saved_paths.append(shot)
                hover_notes.append(f"{name} ({x},{y}) -> {shot.name}")
        except Exception as exc:
            hover_notes.append(f"تعذر قراءة HOVER_POINTS_JSON: {exc}")

    return saved_paths, " | ".join(hover_notes), detected_findings


def main() -> int:
    timestamp = now_riyadh_str()
    storage_b64 = os.getenv("PW_STORAGE_STATE_B64", "").strip()
    storage_path = None
    proxy_cfg = build_proxy_config()
    captured_events: list[dict] = []

    if storage_b64:
        storage_path = Path("/tmp/storage_state.json")
        storage_path.write_bytes(base64.b64decode(storage_b64))

    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            context = browser.new_context(
                storage_state=str(storage_path) if storage_path else None,
                viewport={"width": 1024, "height": 768},
                proxy=proxy_cfg,
            )
            page = context.new_page()
            attach_map_network_monitor(page, captured_events)

            try:
                run_with_retries(
                    lambda: page.goto(TARGET_URL, wait_until="domcontentloaded", timeout=30000),
                    "فتح صفحة الحجز",
                )

                handle_cloudflare_if_present(page, wait_seconds=12)

                if is_login_wall(page):
                    msg = (
                        f"انتهت الجلسة ويتطلب الأمر تسجيل الدخول في كروم "
                        f"لفحص مباراة النصر ضد الهلال ({timestamp})."
                    )
                    send_telegram_message(msg)
                    print(f"توقف: الجلسة انتهت ويحتاج المستخدم لتسجيل الدخول ({timestamp})")
                    return 0

                run_with_retries(
                    lambda: apply_captcha_token_after_login(page),
                    "تطبيق توكن الكابتشا بعد خطوة الدخول",
                )

                run_with_retries(
                    lambda: select_hilal_team_if_needed(page),
                    "اختيار فريق الهلال والانتقال للتذاكر",
                )

                handle_cloudflare_if_present(page, wait_seconds=8)

                if is_login_wall(page):
                    msg = (
                        f"انتهت الجلسة ويتطلب الأمر تسجيل الدخول في كروم "
                        f"لفحص مباراة النصر ضد الهلال ({timestamp})."
                    )
                    send_telegram_message(msg)
                    print(f"توقف: الجلسة انتهت ويحتاج المستخدم لتسجيل الدخول ({timestamp})")
                    return 0

                time.sleep(3)
                net_hits = evaluate_network_l_availability(captured_events)

                avail_summary = os.getenv("AVAILABLE_SEAT_SUMMARY", "").strip()
                if avail_summary or net_hits:
                    details = avail_summary or " | ".join(net_hits)
                    alert_text = (
                        f"توفرت مقاعد في مربعات L ({details}) "
                        f"لمباراة النصر ضد الهلال ({timestamp})"
                    )
                    send_telegram_message(alert_text)
                    print(alert_text)
                    return 0

                shots, hover_summary, detected_findings = run_with_retries(
                    lambda: capture_l_sections_and_hover(page),
                    "التقاط صور منطقة L والفحص التلقائي للبكسل",
                )

                if detected_findings:
                    details = " | ".join(detected_findings)
                    alert_text = (
                        f"توفرت مقاعد في مربعات L (رصد ألوان غير رمادية: {details}) "
                        f"لمباراة النصر ضد الهلال ({timestamp})"
                    )
                    send_telegram_message(alert_text, photo_paths=shots)
                    print(alert_text)
                else:
                    print(f"لا توجد مقاعد متاحة في مربعات L - {timestamp}")
                    if hover_summary:
                        print(f"[INFO] {hover_summary}")

            finally:
                try:
                    page.close()
                except Exception:
                    pass
                try:
                    context.close()
                except Exception:
                    pass
                try:
                    browser.close()
                except Exception:
                    pass

        return 0

    except Exception as exc:
        print(f"خطأ أثناء تنفيذ الفحص ({timestamp}): {exc}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
