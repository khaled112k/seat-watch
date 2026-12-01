# seat-watch

بوت يراقب خريطة مقاعد ويبوك (صور فقط) ويرسل تنبيه تيليجرام خاص مع صورة مقصوصة ومكبّرة وإطار أحمر على المربع الذي نزلت فيه تذاكر.

## الملفات
- watch_local.py : السكربت (مقسّم لخطوات مرقمة 1..6، الإعدادات في أوله)
- sections.txt : المربعات اللي تبي تراقبها، مفصولة بفاصلة. مثال: S54,S55
- sections.json : مواقع مراكز المربعات بالبكسل (1400x1400)
- state.json : حالة آخر فحص (تُحفظ تلقائياً)
- .github/workflows/watch.yml : الفحص الدوري
- .github/workflows/snap.yml : يرسل لقطة كاملة للخريطة (للمعايرة)

## Secrets المطلوبة (Settings > Secrets > Actions)
TG_TOKEN و TG_CHAT_ID و WEBOOK_STATE (كوكيز ويبوك JSON)

## الاستخدام
غيّر sections.txt إلى أي مربع من sections.json (S07-S70، 101-111، 201-209) ثم Actions > seat-watch > Run workflow.
