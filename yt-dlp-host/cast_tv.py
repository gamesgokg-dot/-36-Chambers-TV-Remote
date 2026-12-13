import socket, time, threading, subprocess, urllib.request, json, os
import xml.etree.ElementTree as ET
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import urljoin, urlparse, parse_qs
from xml.sax.saxutils import escape

OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))
RING = deque()
RING_BYTES = 0
RING_MAX_BYTES = 10 * 1024 * 1024
RING_LOCK = threading.Lock()
RING_COND = threading.Condition(RING_LOCK)
SEQ = 0
PROC = None
CURRENT_URL = ""
CURRENT_START = 0
IS_PAUSED = False
STREAM_STARTED_AT = 0.0
DURATION = 0.0
STREAM_PORT = 12345
PLAYBACK_DELAY = 10.0

HTML_LINES = (
    '<!DOCTYPE html><html><head><meta charset="UTF-8">',
    '<meta name="viewport" content="width=device-width,initial-scale=1">',
    '<title>Wu-Tang TV Remote</title><style>',
    'body{font-family:system-ui,sans-serif;background:#121212;color:#f1f1f1;display:flex;justify-content:center;padding:24px;margin:0}',
    '.card{background:#1e1e1e;border-radius:16px;padding:24px;width:100%;max-width:440px;box-shadow:0 10px 30px rgba(0,0,0,.5)}',
    'h2{margin:0 0 6px;color:#f5c518;font-size:22px}.status{font-size:13px;color:#aaa;margin-bottom:18px}',
    'input[type=text]{width:100%;box-sizing:border-box;padding:12px;border-radius:10px;border:1px solid #333;background:#121212;color:#fff;font-size:14px;margin-bottom:10px}',
    '.row{display:flex;gap:10px;margin-bottom:14px;align-items:center}',
    'button{flex:1;padding:12px;border:none;border-radius:10px;background:#2c2c2c;color:#fff;font-weight:600;cursor:pointer;font-size:14px}',
    'button:hover{background:#3a3a3a}button.primary{background:#f5c518;color:#111}button.danger{background:#c92a2a}',
    'input[type=range]{flex:1;accent-color:#f5c518;cursor:pointer}.label{font-size:13px;color:#ccc;min-width:68px}',
    '</style></head><body><div class="card"><h2>36 Chambers TV Remote</h2><div class="status" id="st">Connected to TV</div>',
    '<input type="text" id="u" placeholder="Paste YouTube URL (supports ?t=120)...">',
    '<div class="row"><button class="primary" onclick="playNew()">Cast Video</button><button onclick="cmd(\'pause\')">Pause / Play</button><button class="danger" onclick="cmd(\'stop\')">Stop</button></div>',
    '<div class="row"><span class="label" id="tl">00:00</span><input type="range" id="sb" min="0" max="100" value="0" oninput="prev(this.value)" onchange="seekTo(this.value)"><span class="label" id="tt" style="text-align:right">--:--</span></div>',
    '<div class="row"><span class="label" id="vl">Vol: 15</span><input type="range" id="vb" min="0" max="100" value="15" oninput="setVol(this.value)"><button style="flex:0 0 75px" onclick="cmd(\'mute\')">Mute</button></div>',
    '</div><script>',
    'let bs=0,sa=0,pa=false,dur=0,seeking=false;',
    'function fmt(s){s=Math.max(0,Math.floor(s));const h=Math.floor(s/3600),m=Math.floor((s%3600)/60),c=s%60;return(h>0?h+":":"")+String(m).padStart(2,"0")+":"+String(c).padStart(2,"0")}',
    'function prev(v){document.getElementById("tl").textContent=fmt(v)}',
    'function dragging(){const e=document.getElementById("sb");return e.matches(":active")||document.activeElement===e}',
    'function setTime(p){if(dragging())return;const e=document.getElementById("sb");e.value=p;document.getElementById("tl").textContent=fmt(p)}',
    'function setDur(d){dur=d||0;const e=document.getElementById("sb");if(dur>0){e.max=Math.floor(dur);e.style.flex="1"}else{e.max=100}e.value=Math.min(e.value,e.max);document.getElementById("tt").textContent=dur>0?fmt(dur):"--:--"}',
    'async function playNew(){const u=document.getElementById("u").value.trim();if(!u)return;document.getElementById("st").textContent="Buffering...";setDur(0);try{const r=await fetch("/api/play?url="+encodeURIComponent(u));const d=await r.json();bs=d.start||0;sa=Date.now()/1000;pa=false;setDur(d.duration||0);setTime(bs);document.getElementById("st").textContent="Playing from "+fmt(bs)}catch(e){document.getElementById("st").textContent="Error casting"}}',
    'async function seekTo(s){document.getElementById("st").textContent="Jumping to "+fmt(s)+"...";seeking=true;try{const r=await fetch("/api/seek?t="+s);const d=await r.json();bs=d.start||0;sa=Date.now()/1000;pa=false;if(d.duration)setDur(d.duration);setTime(bs);document.getElementById("st").textContent="Playing from "+fmt(bs)}catch(e){document.getElementById("st").textContent="Error seeking"}seeking=false}',
    'async function setVol(v){document.getElementById("vl").textContent="Vol: "+v;try{await fetch("/api/vol?v="+v)}catch(e){}}',
    'async function cmd(c){try{const r=await fetch("/api/"+c);const d=await r.json();if(c==="pause"){pa=!!d.paused;document.getElementById("st").textContent=pa?"Paused":"Playing"}if(c==="stop"){sa=0;bs=0;pa=false;setDur(0);setTime(0);document.getElementById("st").textContent="Stopped"}}catch(e){}}',
    'function tick(){if(sa>0&&!pa&&!dragging()&&!seeking){const cur=bs+(Date.now()/1000-sa);setTime(cur)}}',
    'async function poll(){if(seeking)return;try{const r=await fetch("/api/status");const d=await r.json();if(d.has_video){pa=!!d.paused;bs=d.position;sa=Date.now()/1000;if(d.duration)setDur(d.duration);setTime(d.position);document.getElementById("st").textContent=d.paused?"Paused":"Playing"}else{sa=0;bs=0;pa=false;setDur(0);setTime(0)}}catch(e){}}',
    'setInterval(tick,1000);',
    'setInterval(poll,2000);',
    '</script></body></html>'
)
HTML_PAGE = "\n".join(HTML_LINES)


def get_lan_ip():
    _, _, ips = socket.gethostbyname_ex(socket.gethostname())
    for ip in ips:
        if ip.startswith("192.") or ip.startswith("10."):
            return ip
    return "192.168.1.217"


def udp_reader():
    global SEQ, RING_BYTES
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 8 * 1024 * 1024)
    sock.bind(("", STREAM_PORT))
    while True:
        data, _ = sock.recvfrom(65536)
        with RING_LOCK:
            SEQ += 1
            RING.append((SEQ, data))
            RING_BYTES += len(data)
            while RING_BYTES > RING_MAX_BYTES and len(RING) > 1:
                _, old = RING.popleft()
                RING_BYTES -= len(old)
            RING_COND.notify_all()


def probe_host(ip):
    for url in (f"http://{ip}:7676/smp_25_", f"http://{ip}:7676/smp_15_"):
        try:
            root = ET.fromstring(OPENER.open(url, timeout=0.6).read())
            name, av_ctrl, rc_ctrl = "", "", ""
            for el in root.iter():
                if el.tag.endswith("friendlyName") and el.text:
                    name = el.text
                if el.tag.endswith("service"):
                    stype = el.findtext("{*}serviceType") or ""
                    ctrl = el.findtext("{*}controlURL") or ""
                    if "AVTransport:1" in stype:
                        av_ctrl = urljoin(url, ctrl)
                    if "RenderingControl:1" in stype:
                        rc_ctrl = urljoin(url, ctrl)
            if av_ctrl:
                return name or f"Samsung TV ({ip})", av_ctrl, rc_ctrl
        except Exception:
            continue
    return None


def find_tv(lan_ip):
    a, b, c, _ = lan_ip.split(".")
    prefix = f"{a}.{b}.{c}"
    tv_guess = f"{prefix}.138"
    res = probe_host(tv_guess)
    if res:
        return res
    ips = (f"{prefix}.{i}" for i in range(1, 255) if f"{prefix}.{i}" not in (lan_ip, tv_guess))
    with ThreadPoolExecutor(max_workers=64) as ex:
        for res in ex.map(probe_host, ips):
            if res:
                return res
    return "[TV]WU~TANG", f"http://{tv_guess}:7676/smp_26_", f"http://{tv_guess}:7676/smp_16_"


def soap_call(ctrl_url, service, action, body_xml, timeout=5):
    if not ctrl_url:
        return ""
    envelope = (
        '<?xml version="1.0" encoding="utf-8"?>'
        '<s:Envelope xmlns:s="http://xmlsoap.org" '
        's:encodingStyle="http://xmlsoap.org">'
        f'<s:Body><u:{action} xmlns:u="urn:schemas-upnp-org:service:{service}:1">'
        f'{body_xml}</u:{action}></s:Body>'
        '</s:Envelope>'
    ).encode("utf-8")
    req = urllib.request.Request(
        ctrl_url,
        data=envelope,
        headers={
            "Content-Type": 'text/xml; charset="utf-8"',
            "SOAPACTION": f'"urn:schemas-upnp-org:service:{service}:1#{action}"',
        },
    )
    return OPENER.open(req, timeout=timeout).read().decode(errors="ignore")


def kill_pipeline():
    global PROC
    if PROC:
        try:
            subprocess.run(("taskkill", "/F", "/T", "/PID", str(PROC.pid)),
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except Exception:
            pass
        PROC = None
    subprocess.run(("taskkill", "/F", "/T", "/IM", "ffmpeg.exe"),
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    subprocess.run(("taskkill", "/F", "/T", "/IM", "yt-dlp.exe"),
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def parse_start_seconds(url):
    qs = parse_qs(urlparse(url).query)
    if "t" in qs and qs["t"]:
        raw = "".join(ch for ch in qs["t"][0] if ch.isdigit())
        return int(raw) if raw else 0
    return 0


def fetch_duration(yt_url):
    try:
        out = subprocess.run(
            ("yt-dlp", "--proxy", "", "--cookies-from-browser", "firefox",
             "--skip-download", "--print", "duration", yt_url),
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            timeout=25, text=True,
        )
        for line in out.stdout.splitlines():
            line = line.strip()
            if line and line.replace(".", "", 1).isdigit():
                return float(line)
    except Exception:
        pass
    return 0.0


def build_didl(stream_url):
    return escape(
f'<DIDL-Lite xmlns="urn:schemas-upnp-org:metadata-1-0/DIDL-Lite/" '
f'xmlns:dc="purl.org" '
f'xmlns:upnp="urn:schemas-upnp-org:metadata-1-0/upnp/">'
f''
f'dc:titleYouTube Stream</dc:title>'
f'upnp:classobject.item.videoItem</upnp:class>'
f'{stream_url}'
f''
)
def _pipeline_cmd(yt_url, start_sec):
ss = f'-ss {int(start_sec)} ' if start_sec > 0 else ''
return (
f'yt-dlp --proxy "" --cookies-from-browser firefox '
f'-f "best[height<=720][ext=mp4]/best[height<=720]" -o - "{yt_url}" | '
f'ffmpeg -re -i pipe:0 {ss}'
f'-c:v libx264 -profile:v main -level:v 3.1 '
f'-preset veryfast -crf 23 -maxrate 3500k -bufsize 7000k -g 60 -pix_fmt yuv420p '
f'-c:a aac -b:a 128k -ar 44100 -ac 2 '
f'-bsf:v h264_mp4toannexb -mpegts_flags +resend_headers -f mpegts "udp://127.0.0.1:{STREAM_PORT}?pkt_size=1316"'
)
def _update_duration(yt_url):
global DURATION
DURATION = fetch_duration(yt_url)
def start_stream(yt_url, start_sec=0):
global PROC, CURRENT_URL, CURRENT_START, IS_PAUSED, STREAM_STARTED_AT, DURATION, SEQ, RING_BYTES
kill_pipeline()
with RING_LOCK:
RING.clear()
RING_BYTES = 0
SEQ = 0
CURRENT_URL = yt_url
CURRENT_START = int(start_sec)
IS_PAUSED = False
STREAM_STARTED_AT = 0.0
DURATION = 0.0
threading.Thread(target=_update_duration, args=(yt_url,), daemon=True).start()
PROC = subprocess.Popen(_pipeline_cmd(yt_url, CURRENT_START), shell=True)
deadline = time.time() + 30.0
while time.time() < deadline:
with RING_LOCK:
print(f"[TV-Cast] Buffered: {RING_BYTES} bytes", flush=True)
if RING_BYTES >= 512 * 1024:
break
time.sleep(0.1)
stream_url = f"http://{LAN_IP}:8090/stream.ts?t={int(time.time())}"
didl = build_didl(stream_url)
try:
soap_call(AV_CTRL, "AVTransport", "Stop", "0", timeout=10)
except Exception:
pass
time.sleep(0.3)
soap_call(
AV_CTRL, "AVTransport", "SetAVTransportURI",
f"0{stream_url}{didl}",
timeout=10,
)
soap_call(AV_CTRL, "AVTransport", "Play", "01", timeout=10)
STREAM_STARTED_AT = time.time()
def seek_stream(yt_url, start_sec):
global PROC, CURRENT_START, IS_PAUSED, STREAM_STARTED_AT
old_proc = PROC
CURRENT_START = int(start_sec)
IS_PAUSED = False
new_proc = subprocess.Popen(_pipeline_cmd(yt_url, CURRENT_START), shell=True)
with RING_LOCK:
new_bytes_start = RING_BYTES
deadline = time.time() + PLAYBACK_DELAY + 20.0
while time.time() < deadline:
with RING_LOCK:
fresh = RING_BYTES - new_bytes_start if RING_BYTES > new_bytes_start else 0
if fresh >= 0.5 * 1024 * 1024 * PLAYBACK_DELAY:
break
time.sleep(0.2)
stream_url = f"http://{LAN_IP}:8090/stream.ts?t={int(time.time())}"
didl = build_didl(stream_url)
try:
soap_call(AV_CTRL, "AVTransport", "Stop", "0", timeout=10)
except Exception:
pass
time.sleep(0.3)
try:
soap_call(
AV_CTRL, "AVTransport", "SetAVTransportURI",
f"0{stream_url}{didl}",
timeout=10,
)
except Exception as e:
print(f"[seek] SetAVTransportURI failed: {e}")
try:
soap_call(AV_CTRL, "AVTransport", "Play", "01", timeout=10)
except Exception:
pass
if old_proc:
try:
subprocess.run(("taskkill", "/F", "/T", "/PID", str(old_proc.pid)),
stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
except Exception:
pass
PROC = new_proc
STREAM_STARTED_AT = time.time()
class SilentHTTPServer(ThreadingHTTPServer):
allow_reuse_address = True
def handle_error(self, request, client_address):
pass
class Handler(BaseHTTPRequestHandler):
protocol_version = "HTTP/1.1"
def send_json(self, text):
data = text.encode("utf-8")
self.send_response(200)
self.send_header("Content-Type", "application/json")
self.send_header("Access-Control-Allow-Origin", "*")
self.send_header("Content-Length", str(len(data)))
self.end_headers()
self.wfile.write(data)
def send_dlna_headers(self):
self.send_response(200)
self.send_header("Content-Type", "video/mp2t")
self.send_header("transferMode.dlna.org", "Streaming")
self.send_header(
"contentFeatures.dlna.org",
"DLNA.ORG_PN=AVC_TS_MP_HD_AAC_MULT5;DLNA.ORG_OP=00;DLNA.ORG_CI=1;"
"DLNA.ORG_FLAGS=01700000000000000000000000000000",
)
self.send_header("Connection", "close")
self.end_headers()
def do_HEAD(self):
self.send_dlna_headers()
def do_GET(self):
global IS_PAUSED, CURRENT_START, STREAM_STARTED_AT, CURRENT_URL, DURATION
parsed = urlparse(self.path)
qs = parse_qs(parsed.query)
if parsed.path in ("/", "/remote"):
body = HTML_PAGE.encode("utf-8")
self.send_response(200)
self.send_header("Content-Type", "text/html; charset=utf-8")
self.send_header("Content-Length", str(len(body)))
self.end_headers()
self.wfile.write(body)
return
if parsed.path == "/api/play":
u = "".join(qs.get("url", ()))
sec = parse_start_seconds(u)
start_stream(u, sec)
self.send_json(f'{{"ok":true,"start":{sec},"duration":{DURATION:.2f}}}')
return
if parsed.path == "/api/seek":
sec = int("".join(qs.get("t", ("0",))))
if CURRENT_URL:
seek_stream(CURRENT_URL, sec)
self.send_json(f'{{"ok":true,"start":{sec},"duration":{DURATION:.2f}}}')
return
if parsed.path == "/api/status":
elapsed = 0.0
if STREAM_STARTED_AT and CURRENT_URL and not IS_PAUSED:
elapsed = max(0.0, time.time() - STREAM_STARTED_AT)
pos = CURRENT_START + elapsed
if DURATION > 0 and pos > DURATION:
pos = DURATION
with RING_LOCK:
buffered = RING_BYTES
self.send_json(
f'{{"playing":{str(bool(CURRENT_URL and not IS_PAUSED)).lower()},'
f'"paused":{str(IS_PAUSED).lower()},'
f'"position":{pos:.2f},'
f'"start":{CURRENT_START},'
f'"duration":{DURATION:.2f},'
f'"buffered":{buffered},'
f'"has_video":{str(bool(CURRENT_URL)).lower()}}}'
)
return
if parsed.path == "/api/vol":
v = int("".join(qs.get("v", ("15",))))
try:
soap_call(
RC_CTRL, "RenderingControl", "SetVolume",
f"0Master{v}"
)
except Exception:
pass
self.send_json('{"ok":true}')
return
if parsed.path == "/api/mute":
try:
soap_call(
RC_CTRL, "RenderingControl", "SetMute",
"0Master1"
)
except Exception:
pass
self.send_json('{"ok":true}')
return
if parsed.path == "/api/pause":
IS_PAUSED = not IS_PAUSED
action = "Pause" if IS_PAUSED else "Play"
body_xml = "0" if IS_PAUSED else "01"
try:
soap_call(AV_CTRL, "AVTransport", action, body_xml, timeout=10)
except Exception:
pass
if IS_PAUSED:
if STREAM_STARTED_AT and CURRENT_URL:
CURRENT_START = CURRENT_START + int(time.time() - STREAM_STARTED_AT)
STREAM_STARTED_AT = 0.0
else:
STREAM_STARTED_AT = time.time()
self.send_json(f'{{"ok":true,"paused":{"true" if IS_PAUSED else "false"}}}')
return
if parsed.path == "/api/stop":
kill_pipeline()
CURRENT_START = 0
STREAM_STARTED_AT = 0.0
CURRENT_URL = ""
DURATION = 0.0
try:
soap_call(AV_CTRL, "AVTransport", "Stop", "0", timeout=10)
except Exception:
pass
self.send_json('{"ok":true}')
return
self.send_dlna_headers()
with RING_LOCK:
last_seq = RING[0][0] - 1 if RING else SEQ
try:
while True:
with RING_LOCK:
while SEQ <= last_seq:
RING_COND.wait(timeout=1.0)
new_batch = [(s, d) for (s, d) in RING if s > last_seq]
if new_batch:
last_seq = new_batch[-1][0]
for _, chunk in new_batch:
self.wfile.write(chunk)
self.wfile.flush()
except Exception:
pass
def log_message(self, *args):
pass
if name == "main":
LAN_IP = get_lan_ip()
print(f"[TV-Cast] Scanning Wi-Fi ({LAN_IP}) for Samsung TV...")
TV_NAME, AV_CTRL, RC_CTRL = find_tv(LAN_IP)
print(f"[TV-Cast] Connected to {TV_NAME}!")
print("[TV-Cast] Remote Control ready at: http://localhost:8090")
threading.Thread(target=udp_reader, daemon=True).start()
SilentHTTPServer(("", 8090), Handler).serve_forever()