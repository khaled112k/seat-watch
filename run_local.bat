@echo off
chcp 65001 >nul
REM تشغيل البوت على جهازك (ويندوز) بمتصفح كروم ظاهر
REM أول مرة فقط:  pip install playwright==1.49.1
REM حط التوكن ورقم المحادثة تحت:
set TG_TOKEN=ضع_توكن_البوت_هنا
set TG_CHAT_ID=ضع_رقم_المحادثة_هنا
set HEADLESS=0
python "%~dp0bot.py"
pause
