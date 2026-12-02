"""مراقب خريطة ويبوك - نسخة معدّلة لحل تحدّي Cloudflare (Interstitial) عبر 2Captcha TurnstileTask مع بروكسي."""
import argparse, colorsys, io, json, os, re, time, urllib.parse, urllib.request, uuid
from pathlib import Path
from PIL import Image, ImageDraw
from playwright.sync_api import sync_playwright

HERE = Path(__file__).resolve().parent
EVENT_URL = os.environ.get("EVENT_URL") or "https://webook.com/ar/SA/RUH/sports-event/events/rsl-26-27-nassr-vs-al-hilal-m7g1a8l6z5/book"
VIEWPORT = {"width": 1400, "height": 1400}
SECTIONS_FILE = HERE / "sections.txt"
POSITIONS_FILE = HERE / "sections.json"
STATE_FILE = HERE / "state.json"

SAT_MIN, VAL_MIN, FRAC_MIN = 0.35, 0.25, 0.12
BOX_W, BOX_H = 16, 12
CROP = {"left": 130, "right": 70, "top": 130, "bottom": 130, "zoom": 2}
LOOP_MINUTES = int(os.environ.get("LOOP_MINUTES") or 0)
INTERVAL_SECONDS = int(os.environ.get("INTERVAL_SECONDS") or 60)

TURNSTILE_HOOK_SCRIPT = """
(() => {
  if (window.__tsHook) return; window.__tsHook = true;
  window.__cap = window.__cap || {sitekey:"",callback:null,action:"",cData:"",pagedata:""};
  function wrap(o){
    if(!o||typeof o.render!=="function"||o.render.__w) return;
    const orig=o.render.bind(o);
    const w=function(c,p){try{if(p&&typeof p==="object"){
      if(p.sitekey)window.__cap.sitekey=p.sitekey;
      if(typeof p.callback==="function")window.__cap.callback=p.callback;
      if(p.action)window.__cap.action=p.action;
      if(p.cData)window.__cap.cData=p.cData;
      if(p.pagedata||p.chlPageData)window.__cap.pagedata=p.pagedata||p.chlPageData;
    }}catch(e){}return orig(c,p);};
    w.__w=true;o.render=w;
  }
  let cur=window.turnstile; wrap(cur);
  try{Object.defineProperty(window,"turnstile",{configurable:true,
    get(){return cur;},set(v){cur=v;wrap(cur);}});}catch(e){}
})();
"""

# ===================== تيليجرام =====================
def tg(method, fields, files=None):
    token, chat = os.environ.get("TG_TOKEN"), os.environ.get("TG_CHAT_ID")
    if not (token and chat): 
        print("(تيليجرام غير مضبوط)"); return False
    fields = dict(fields, chat_id=chat)
    try:
        if files:
            b = uuid.uuid4().hex; body = b""
            for k, v in fields.items():
                body += f'--{b}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'.encode()
            for k, (name, data) in files.items():
                ctype = "text/html" if name.endswith(".html") else "image/png"
                body += (f'--{b}\r\nContent-Disposition: form-data; name="{k}"; filename="{name}"\r\n'
                         f'Content-Type: {ctype}\r\n\r\n').encode() + data + b"\r\n"
            body += f"--{b}--\r\n".encode()
            req = urllib.request.Request(f"https://api.telegram.org/bot{token}/{method}", body,
                                         {"Content-Type": f"multipart/form-data; boundary={b}"})
        else:
            req = urllib.request.Request(f"https://api.telegram.org/bot{token}/{method}",
                                         urllib.parse.urlencode(fields).encode())
        urllib.request.urlopen(req, timeout=30); return True
    except Exception as e:
        print("فشل تيليجرام:", e); return False

def send_alert(text, png):
    print(text)
    tg("sendPhoto", {"caption": text}, {"photo": ("alert.png", png)}) or tg("sendMessage", {"text": text})

def send_debug(page, note):
    """عند فشل الاستخراج/الخريطة: يرسل لقطة + HTML حتى تشوف وش صار فعلاً."""
    try:
        png = page.screenshot()
        tg("sendPhoto", {"caption": f"🐞 تشخيص: {note}"}, {"photo": ("debug.png", png)})
    except Exception: pass
    try:
        html = page.content().encode("utf-8", "ignore")
        tg("sendDocument", {"caption": "HTML اللحظة"}, {"document": ("page.html", html)})
    except Exception: pass

# ===================== البروكسي =====================
def parse_proxy():
    server = (os.environ.get("PROXY_SERVER") or os.environ.get("IPROYAL_PROXY") or "").strip()
    if not server: return None
    if not server.startswith(("http://","https://","socks5://","socks5h://")):
        server = "http://" + server
    p = urllib.parse.urlparse(server)
    user = (os.environ.get("PROXY_USERNAME") or p.username or "").strip()
    pwd  = (os.environ.get("PROXY_PASSWORD") or p.password or "").strip()
    if p.username and not user: user = urllib.parse.unquote(p.username)
    if p.password and not pwd:  pwd  = urllib.parse.unquote(p.password)
    return {"scheme": p.scheme or "http", "host": p.hostname, "port": p.port,
            "user": user, "pwd": pwd}

def playwright_proxy(pp):
    if not pp: return None
    cfg = {"server": f"{pp['scheme']}://{pp['host']}:{pp['port']}"}
    if pp["user"]: cfg["username"] = pp["user"]
    if pp["pwd"]:  cfg["password"] = pp["pwd"]
    return cfg

# ===================== حل الكابتشا =====================
def install_turnstile_hook(page):
    try: page.add_init_script(TURNSTILE_HOOK_SCRIPT)
    except Exception: pass

def solve_2captcha(api_key, url, site_key, ua, pp, action="", cdata="", pagedata=""):
    """TurnstileTask مع بروكسي = ضروري لصفحة تحدّي Cloudflare (توكن مربوط بالـ IP)."""
    task = {"type": "TurnstileTask", "websiteURL": url, "websiteKey": site_key, "userAgent": ua}
    if action:   task["action"]   = action
    if cdata:     task["data"]      = cdata
    if pagedata: task["pagedata"] = pagedata
    if
