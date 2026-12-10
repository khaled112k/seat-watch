@echo off
chcp 65001 >nul
REM تشغيل البوت على جهازك (ويندوز)
REM أول مرة فقط:  pip install -r requirements.txt  ثم  patchright install chromium

REM اختر المباراة (اسم المجلد داخل matches):
set MATCH=nassr-hilal

REM حط التوكن ورقم المحادثة وكوكيز ويبوك هنا على جهازك فقط — لا ترفع هذا الملف بعد ما تعدله
set TG_TOKEN=ضع_توكن_البوت_هنا
set TG_CHAT_ID=ضع_رقم_المحادثة_هنا

set SETTINGS_FILE=matches\%MATCH%\settings.txt
set STATE_FILE=matches\%MATCH%\state.json
set HEADLESS=0
python "%~dp0bot.py"
pause
