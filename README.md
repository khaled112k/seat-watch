# seat-watch
مراقبة مقاعد L9 و L11 في مباراة النصر x الهلال (ويبوك).

- `watch_local.py`: يشتغل على جهازك (Playwright)، الأنسب لأن ويبوك خلف Cloudflare.
- `watch.py` + `.github/workflows/watch.yml`: نسخة GitHub Actions، تحتاج رابط بيانات المقاعد `SEATS_URL` وما اكتُشف بعد.

التنبيهات تروح لمحادثتك الخاصة فقط: ضع `TG_TOKEN` و`TG_CHAT_ID` (رقم محادثتك الشخصية، مو القناة).
لا تحط أي توكن داخل الملفات؛ استخدم متغيرات البيئة أو GitHub Secrets.
