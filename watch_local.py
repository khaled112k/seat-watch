def click_next_if_enabled(page):
    """يحاول الضغط على زر المتابعة أو التالي إن كان مفعلاً"""
    labels = ["اختر التذاكر للمتابعة", "اختر التذاكر", "التالي", "متابعة", "Continue", "Next"]
    for label in labels:
        try:
            btn = page.get_by_role("button", name=label).first
            if btn.is_visible(timeout=1000) and btn.is_enabled(timeout=1000):
                btn.click(timeout=3000)
                print(f"➡️ تم الضغط على الزر: {label}")
                page.wait_for_timeout(1500)
                return True
        except Exception:
            pass
    return False
