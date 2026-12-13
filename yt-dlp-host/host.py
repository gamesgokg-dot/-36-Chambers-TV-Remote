import sys, os, re, json, struct, subprocess, socket, threading, time, traceback, shutil
import urllib.request
import xml.etree.ElementTree as ET
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urljoin, urlparse, parse_qs
from xml.sax.saxutils import escape

TV_IP        = "192.168.1.138"
HOST_DIR     = r"C:\yt-dlp-host"
CACHE_DIR    = os.path.join(HOST_DIR, "cache")             # downloaded videos (auto-cleaned)
LOG_FILE     = os.path.join(HOST_DIR, "error.log")
CONN_LOG     = os.path.join(HOST_DIR, "conn.log")
YTDLP_LOG    = os.path.join(HOST_DIR, "ytdlp.log")
FFMPEG_LOG   = os.path.join(HOST_DIR, "ffmpeg.log")
PID_FILE     = os.path.join(HOST_DIR, "host.pid")
COOKIES      = os.path.join(HOST_DIR, "cookies.txt")      # written from Brave by the extension
COOKIES_RUN  = os.path.join(HOST_DIR, "cookies_run.txt")  # private copy yt-dlp may rewrite
NEXT_LOG     = os.path.join(HOST_DIR, "ytdlp_next.log")   # yt-dlp output while preparing the next video
TV_HTTP_PORT = 8765
MIN_BUFFER   = 96 * 1024           # bytes buffered before telling the TV to play
MIN_FILE     = 1536 * 1024         # bytes downloaded before ffmpeg starts reading the file
MAX_BUFFER   = 16 * 1024 * 1024    # ring buffer size
MAX_UNREAD   = 3 * 1024 * 1024     # ffmpeg is paused when the TV is this far behind
TS_BLOCK     = 188 * 28            # ~5 KB, always a multiple of the TS packet size
BURST_SEC    = 6                   # seconds of video the TV may buffer ahead (= delay of a seek)
CACHE_HOURS  = 24                  # cached videos older than this are deleted at start
CACHE_MAX_MB = 100                 # total size limit of the video cache
COPY_MODE    = True                # True: no re-encode (fast, ~0% CPU). False: x264 transcode
SEAMLESS_SEEK = True               # seek without reconnecting the TV (False: restart TV player)
FMT_COPY     = "best[height<=720][ext=mp4][vcodec^=avc1]/best[height<=720][ext=mp4]/best[height<=720]"
FMT_TRANS    = "best[height<=720][ext=mp4]/best[height<=720]"
NOWIN        = getattr(subprocess, "CREATE_NO_WINDOW", 0)

OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))

RING = deque()
RING_BYTES = 0
UNREAD = 0
SEQ = 0
READ_SEQ = 0
GEN = 0
SESSION = 0                        # changes only on a new cast / stop (not on seek)
CLIENTS = 0                        # TV connections currently streaming
STARTED = False
FINISHED = False
COND = threading.Condition()
COOKIE_LOCK = threading.Lock()
FF_PROC = None
DL_PROC = None
DL_VID = ""
DL_STATE = "idle"                  # idle | running | ok | failed
AV_CTRL = None
RC_CTRL = None
OUT_LOCK = threading.Lock()
LAST_PCR = 0.0                     # last MPEG-TS clock value (s) produced by ffmpeg
SENT_PCR = 0.0                     # last MPEG-TS clock value (s) actually handed to the TV
GEN_PCR0 = None                    # clock value of the first data of the current generation
ADVANCING = False                  # True while the host switches to the next video without a gap
NEXT_LOCK = threading.Lock()
NEXT = {"url": "", "vid": "", "meta": None, "state": "idle"}   # next queue item, prepared in advance
PURGE_LATER = {}                   # video id -> failed attempts: removed from the queue, file not deletable yet
FLUSH_SEQ = 0                      # chunks up to this number were dropped by a seek

P = {"url": "", "id": "", "title": "", "duration": 0.0, "size_est": 0.0,
     "start": 0, "play_t0": 0.0, "paused_at": 0.0, "paused_total": 0.0,
     "state": "idle", "error": "", "muted": False, "volume": None, "seek_gen": None,
     "info_url": "", "info_time": 0.0, "ended_sent": False, "end_seen": 0.0,
     "seek_lead": 0.0, "fmt_id": "", "v_ok": True, "a_ok": True, "codecs": "", "sb": None,
     "stage": "", "stage_t": 0.0}


def log(text):
    try:
        with open(LOG_FILE, "a", encoding="utf-8") as f:
            f.write(time.strftime("%H:%M:%S ") + text + "\n")
    except Exception:
        pass


def clog(text):
    """Connection diagnostics: one line per TV connection event."""
    try:
        with open(CONN_LOG, "a", encoding="utf-8") as f:
            f.write(time.strftime("%H:%M:%S ") + text + "\n")
    except Exception:
        pass


def set_stage(text):
    P["stage"] = text
    P["stage_t"] = time.time()


def tail(path, n=400):
    try:
        with open(path, "rb") as f:
            data = f.read()[-n:].decode("utf-8", "replace").strip()
        return data.splitlines()[-1] if data else ""
    except Exception:
        return ""


def video_id(url):
    u = urlparse(url)
    if u.netloc.endswith("youtu.be"):
        return u.path.strip("/")
    return (parse_qs(u.query).get("v") or [""])[0]


# ---------- native messaging ----------
def get_msg():
    raw = sys.stdin.buffer.read(4)
    if len(raw) < 4:
        return None                      # browser closed the port
    n = struct.unpack("@I", raw)[0]
    return json.loads(sys.stdin.buffer.read(n).decode("utf-8"))


def send_msg(msg):
    enc = json.dumps(msg).encode("utf-8")
    with OUT_LOCK:
        sys.stdout.buffer.write(struct.pack("@I", len(enc)) + enc)
        sys.stdout.buffer.flush()


# ---------- helpers ----------
def kill_old():
    if os.path.exists(PID_FILE):
        try:
            old = int(open(PID_FILE).read().strip())
            if old != os.getpid():
                subprocess.run(["taskkill", "/F", "/PID", str(old), "/T"],
                               stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                               stderr=subprocess.DEVNULL, creationflags=NOWIN)
        except Exception:
            pass
    with open(PID_FILE, "w") as f:
        f.write(str(os.getpid()))


def lan_ip():
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect((TV["ip"], 80))
        return s.getsockname()[0]
    except Exception:
        return "192.168.1.217"
    finally:
        s.close()


def ytdlp_cmd():
    exe = shutil.which("yt-dlp")
    return [exe] if exe else [sys.executable, "-m", "yt_dlp"]


def save_cookies(cookies):
    """Write cookies sent by the extension as a Netscape cookies.txt (atomic)."""
    lines = ["# Netscape HTTP Cookie File"]
    for c in cookies:
        domain = c.get("domain") or ""
        name = c.get("name") or ""
        value = c.get("value") or ""
        if not domain or not name or any(ch in value for ch in "\t\r\n"):
            continue
        exp = c.get("expirationDate")
        exp = str(int(exp)) if exp and not c.get("session") else "0"
        lines.append("\t".join([
            ("#HttpOnly_" if c.get("httpOnly") else "") + domain,
            "TRUE" if domain.startswith(".") else "FALSE",
            c.get("path") or "/",
            "TRUE" if c.get("secure") else "FALSE",
            exp, name, value,
        ]))
    data = "\n".join(lines) + "\n"
    with COOKIE_LOCK:                                  # one writer at a time
        tmp = COOKIES + f".{threading.get_ident()}.tmp"
        with open(tmp, "w", encoding="utf-8", newline="\n") as f:
            f.write(data)
        for attempt in range(8):                       # Windows: file may be briefly locked
            try:
                os.replace(tmp, COOKIES)
                break
            except OSError:
                time.sleep(0.25)
        else:
            try:                                       # last resort: write in place
                with open(COOKIES, "w", encoding="utf-8", newline="\n") as f:
                    f.write(data)
                os.remove(tmp)
            except OSError:
                log("save_cookies: cannot write cookies.txt: " + traceback.format_exc())
    return len(lines) - 1


def cookie_args():
    if os.path.exists(COOKIES):
        with COOKIE_LOCK:
            for attempt in range(8):
                try:
                    shutil.copyfile(COOKIES, COOKIES_RUN)   # yt-dlp may rewrite its cookie file
                    break
                except OSError:
                    time.sleep(0.25)
        return ["--cookies", COOKIES_RUN]
    log("cookies.txt missing - extension has not saved cookies yet")
    return []


# ---------- DLNA ----------
def find_tv():
    global AV_CTRL, RC_CTRL
    if AV_CTRL:
        return AV_CTRL
    for p in [f"smp_{i}_" for i in (25, 15, 7, 26, 16, 17, 18, 19, 20)]:
        u = f"http://{TV['ip']}:7676/{p}"
        try:
            root = ET.fromstring(OPENER.open(u, timeout=1.5).read())
            av = rc = cm = ""
            for el in root.iter():
                if el.tag.endswith("service"):
                    st = el.findtext("{*}serviceType") or ""
                    ctrl = el.findtext("{*}controlURL") or ""
                    if "AVTransport:1" in st and ctrl:
                        av = urljoin(u, ctrl)
                    if "RenderingControl:1" in st and ctrl:
                        rc = urljoin(u, ctrl)
                    if "ConnectionManager:1" in st and ctrl:
                        cm = urljoin(u, ctrl)
            if av:
                AV_CTRL, RC_CTRL = av, rc
                TV["cm"] = cm or TV["cm"]
                return av
        except Exception:
            continue
    raise RuntimeError(f"AVTransport not found at {TV['ip']}")


def soap(ctrl, action, body, service="AVTransport"):
    env = (
        '<?xml version="1.0" encoding="utf-8"?>'
        '<s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/" '
        's:encodingStyle="http://schemas.xmlsoap.org/soap/encoding/">'
        '<s:Body>'
        f'<u:{action} xmlns:u="urn:schemas-upnp-org:service:{service}:1">'
        f'{body}'
        f'</u:{action}>'
        '</s:Body></s:Envelope>'
    ).encode("utf-8")
    req = urllib.request.Request(ctrl, data=env, headers={
        "Content-Type": 'text/xml; charset="utf-8"',
        "SOAPACTION": f'"urn:schemas-upnp-org:service:{service}:1#{action}"'
    })
    return OPENER.open(req, timeout=10).read()


# ---------- TV discovery and codec profile ----------
CONFIG_FILE = os.path.join(HOST_DIR, "config.json")
QUALITY_CAP = 720                  # highest picture height we fetch; the TV profile can lower it

DEFAULT_PROFILE = {                # what works on the Samsung UE40EH5300 (the former fixed settings)
    "name": "standard (H.264 / MPEG-TS / AAC)", "mime": "video/mp2t", "pn": "AVC_TS_MP_HD_AAC_MULT5",
    "audio_copy": ["aac"], "audio_target": "aac", "max_height": 1080,
    "h264_max_level": 41, "h264_profiles": [66, 77, 88, 100], "hevc": False,
    "force_transcode": False, "notes": [], "source": "default",
}
TV = {"ip": TV_IP, "name": "", "model": "", "manufacturer": "", "udn": "", "location": "",
      "av": None, "rc": None, "cm": None, "profile": dict(DEFAULT_PROFILE), "sink_count": 0,
      "overrides": {}}
LAST_SCAN = []
TV_LOCK = threading.Lock()


def prof():
    return TV["profile"]


def load_config():
    try:
        with open(CONFIG_FILE, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def save_config(**changes):
    cfg = load_config()
    cfg.update(changes)
    try:
        tmp = CONFIG_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(cfg, f, indent=2)
        os.replace(tmp, CONFIG_FILE)
    except OSError:
        log("cannot save config.json: " + traceback.format_exc())


# ----- finding TVs: SSDP (the same discovery phones and DLNA apps use) -----
def local_ipv4s():
    ips = set()
    try:
        for ip in socket.gethostbyname_ex(socket.gethostname())[2]:
            if not ip.startswith("127."):
                ips.add(ip)
    except OSError:
        pass
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("192.168.1.1", 80))
        ips.add(s.getsockname()[0])
        s.close()
    except OSError:
        pass
    return sorted(ips) or [""]


def ssdp_discover(timeout=3.0, group=("239.255.255.250", 1900), bind_ips=None):
    """Ask the network which media renderers (TVs) exist. Returns [{ip, location, usn, server}]."""
    sts = ("urn:schemas-upnp-org:device:MediaRenderer:1", "urn:schemas-upnp-org:service:AVTransport:1")
    socks = []
    for ip in (bind_ips if bind_ips is not None else local_ipv4s()):
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            s.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 2)
            s.bind((ip, 0))
            if ip:
                try:
                    s.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_IF, socket.inet_aton(ip))
                except OSError:
                    pass
            s.settimeout(0.3)
            for st in sts:
                msg = ("M-SEARCH * HTTP/1.1\r\nHOST: 239.255.255.250:1900\r\nMAN: \"ssdp:discover\"\r\n"
                       f"MX: 2\r\nST: {st}\r\n\r\n").encode()
                for _ in range(2):
                    s.sendto(msg, group)
            socks.append(s)
        except OSError:
            continue
    found = {}
    end = time.time() + timeout
    while time.time() < end and socks:
        for s in socks:
            try:
                data, addr = s.recvfrom(65535)
            except (socket.timeout, OSError):
                continue
            hdr = {}
            for line in data.decode("utf-8", "replace").split("\r\n")[1:]:
                if ":" in line:
                    k, v = line.split(":", 1)
                    hdr[k.strip().lower()] = v.strip()
            loc = hdr.get("location")
            if loc and loc not in found:
                found[loc] = {"ip": addr[0], "location": loc, "usn": hdr.get("usn", ""), "server": hdr.get("server", "")}
    for s in socks:
        s.close()
    return list(found.values())


def describe(location, ip=""):
    """Read a device description: name, model and the control addresses of its services."""
    root = ET.fromstring(OPENER.open(location, timeout=3).read())
    base = root.findtext("{*}URLBase") or location
    dev = root.find("{*}device")
    if dev is None:
        return None
    svc = {}
    for s in dev.findall(".//{*}service"):          # (iter() does not understand the {*} wildcard)
        st = s.findtext("{*}serviceType") or ""
        ctrl = s.findtext("{*}controlURL") or ""
        for short in ("AVTransport", "RenderingControl", "ConnectionManager"):
            if f":{short}:" in st and ctrl and short not in svc:
                svc[short] = urljoin(base if root.findtext("{*}URLBase") else location, ctrl)
    if "AVTransport" not in svc:
        return None                                              # not a TV / player
    return {"name": (dev.findtext("{*}friendlyName") or "").strip(),
            "manufacturer": (dev.findtext("{*}manufacturer") or "").strip(),
            "model": (dev.findtext("{*}modelName") or "").strip(),
            "model_number": (dev.findtext("{*}modelNumber") or "").strip(),
            "udn": (dev.findtext("{*}UDN") or "").strip(), "location": location,
            "ip": ip or urlparse(location).hostname or "",
            "av": svc["AVTransport"], "rc": svc.get("RenderingControl"), "cm": svc.get("ConnectionManager")}


def get_sink(cm_ctrl):
    """The list of formats the TV says it can play (ConnectionManager.GetProtocolInfo)."""
    root = ET.fromstring(soap(cm_ctrl, "GetProtocolInfo", "", service="ConnectionManager"))
    for el in root.iter():
        if el.tag.endswith("Sink") and el.text:
            return [x.strip() for x in el.text.split(",") if x.strip()]
    return []


def parse_sink(items):
    caps = {"mimes": [], "pns": [], "video": set(), "audio": set(), "hd": False, "sd": False, "ts": False,
            "mp4": False, "avc_hd": False, "avc_sd": False}
    for it in items:
        p = it.split(":", 3)
        if len(p) < 3 or not p[2].lower().startswith("video/"):
            continue
        mime, add = p[2].lower(), (p[3] if len(p) > 3 else "")
        if mime not in caps["mimes"]:
            caps["mimes"].append(mime)
        m = re.search(r"DLNA\.ORG_PN=([^;]+)", add)
        pn = m.group(1).strip().upper() if m else ""
        if pn and pn not in caps["pns"]:
            caps["pns"].append(pn)
        t = pn.split("_")
        if mime in ("video/mp2t", "video/vnd.dlna.mpeg-tts") or pn.startswith(("AVC_TS", "MPEG_TS", "HEVC_TS")):
            caps["ts"] = True
        if mime == "video/mp4" or "MP4" in t:
            caps["mp4"] = True
        if "AVC" in t:
            caps["video"].add("h264")
        if "HEVC" in t:
            caps["video"].add("hevc")
        if t and t[0] == "MPEG" or "MPEG4" in t:
            caps["video"].add("mpeg")
        hd = "HD" in t
        sd = "SD" in t or any(x.startswith(("CIF", "QCIF")) for x in t)
        caps["hd"] = caps["hd"] or hd
        caps["sd"] = caps["sd"] or sd
        if "AVC" in t:
            caps["avc_hd"] = caps["avc_hd"] or hd
            caps["avc_sd"] = caps["avc_sd"] or sd
        for x in t:
            if x.startswith("AAC") or x == "HEAAC":
                caps["audio"].add("aac")
            elif x.startswith("AC3"):
                caps["audio"].add("ac3")
            elif x.startswith("MP3"):
                caps["audio"].add("mp3")
    return caps


def _pn_audio(pn):
    t = pn.split("_")
    if any(x.startswith("AAC") or x == "HEAAC" for x in t):
        return "aac"
    if any(x.startswith("AC3") for x in t):
        return "ac3"
    if any(x.startswith("MP3") for x in t):
        return "mp3"
    return ""


def _pn_rank(pn):
    t = pn.split("_")
    return (("HD" in t), ("HP" in t) * 2 + ("MP" in t), ("MULT5" in t or "ISO" in t))


def samsung_year(model):
    m = re.match(r"^(?:UE|UN|QE|QN)(\d{2})([A-Z])", model or "")
    years = {"C": 2010, "D": 2011, "E": 2012, "F": 2013, "H": 2014, "J": 2015, "K": 2016, "M": 2017,
             "N": 2018, "R": 2019, "T": 2020}
    return (years.get(m.group(2)), int(m.group(1))) if m else (None, None)


def derive_profile(dev, caps):
    """Turn what the TV reports into streaming settings.
    Samsung TVs keep the known-good standard profile (it is proven to work); other brands follow
    the format list the TV reports. Nothing is ever switched to slow re-encoding automatically."""
    p = dict(DEFAULT_PROFILE)
    p["notes"] = []
    samsung = "samsung" in (dev.get("manufacturer", "") + " " + dev.get("model", "")).lower()
    if not caps["mimes"]:
        p["notes"].append("The TV did not report its formats - using the standard profile.")
        return p
    p["source"] = "detected"
    ts_pns = [x for x in caps["pns"] if x.startswith("AVC_TS") and not x.endswith("_T")]   # _T = 192-byte packets
    if samsung:
        p["notes"].append("Samsung TV: the proven standard profile is used (H.264 + AAC in MPEG-TS).")
    elif ts_pns:
        if DEFAULT_PROFILE["pn"] in ts_pns:
            p["notes"].append("The TV lists the standard profile.")
        else:
            have = {_pn_audio(x) for x in ts_pns}
            target = next((a for a in ("aac", "ac3", "mp3") if a in have), "aac")
            best = max((x for x in ts_pns if _pn_audio(x) == target), key=_pn_rank)
            p.update(pn=best, audio_target=target, audio_copy=[target])
            p["notes"].append(f"Profile {best} chosen from the TV's list.")
            if target != "aac":
                p["notes"].append(f"The TV lists only {target.upper()} audio for MPEG-TS: audio is converted to {target.upper()}.")
        if "video/mpeg" in caps["mimes"]:
            p["mime"] = "video/mpeg"                                # the usual type for plain 188-byte TS
        elif "video/mp2t" in caps["mimes"]:
            p["mime"] = "video/mp2t"
    else:
        p["notes"].append("The TV lists no H.264 MPEG-TS profile - trying the standard one anyway.")
    if caps["avc_sd"] and not caps["avc_hd"]:
        p["max_height"] = 576
        p["h264_max_level"] = 30
        p["notes"].append("The TV lists only standard-definition H.264: picture limited to 576p.")
    p["hevc"] = "hevc" in caps["video"]
    if caps["pns"] and "h264" not in caps["video"]:
        p["notes"].append("The TV does not list H.264. If playback fails, tick 'Convert everything' below.")
    p["name"] = "detected: H.264 / MPEG-TS / %s / %s" % (p["audio_target"].upper(), "HD" if p["max_height"] > 576 else "SD")
    return p


def apply_overrides(p):
    o = TV.get("overrides") or {}
    if o.get("max_height"):
        p["max_height"] = int(o["max_height"])
    if o.get("audio_target") in ("aac", "ac3", "mp3"):
        p["audio_target"], p["audio_copy"] = o["audio_target"], [o["audio_target"]]
    if o.get("pn"):
        p["pn"] = o["pn"]
    if o.get("mime"):
        p["mime"] = o["mime"]
    if o.get("force_transcode"):
        p["force_transcode"] = True
    if o:
        p["source"] = "manual settings on top of " + p["source"]
    return p


def refresh_profile():
    """(Re)read the TV's format list and rebuild the streaming profile."""
    sink, caps = [], None
    if TV["cm"]:
        try:
            sink = get_sink(TV["cm"])
            caps = parse_sink(sink)
        except Exception as e:
            log(f"GetProtocolInfo failed: {e}")
    p = derive_profile({"model": TV["model"], "manufacturer": TV["manufacturer"]}, caps or parse_sink([]))
    TV["profile"] = apply_overrides(p)
    TV["sink_count"] = len(sink)
    log(f"TV {TV['name']!r} model {TV['model']!r} at {TV['ip']}: profile {p['name']}, PN {p['pn']}, "
        f"mime {p['mime']}, audio {p['audio_target']}, max {p['max_height']}p, {len(sink)} formats listed")


def apply_tv(dev):
    global AV_CTRL, RC_CTRL
    with TV_LOCK:
        TV.update(ip=dev["ip"], name=dev["name"], model=dev["model"], manufacturer=dev["manufacturer"],
                  udn=dev["udn"], location=dev["location"], av=dev["av"], rc=dev["rc"], cm=dev["cm"])
        AV_CTRL, RC_CTRL = dev["av"], dev["rc"]
    refresh_profile()


def scan_devices(timeout=3.0, group=("239.255.255.250", 1900), bind_ips=None):
    global LAST_SCAN
    devs = []
    for hit in ssdp_discover(timeout, group, bind_ips):
        try:
            d = describe(hit["location"], hit["ip"])
        except Exception:
            continue
        if d and not any(x["udn"] == d["udn"] and x["ip"] == d["ip"] for x in devs):
            devs.append(d)
    LAST_SCAN = devs
    return devs


def tv_summary(p):
    parts = ["H.264", "MPEG-TS", p["audio_target"].upper(), f"up to {height_cap()}p"]
    return " \u00b7 ".join(parts)


def tv_info():
    p = prof()
    year, size = samsung_year(TV["model"]) if "samsung" in (TV["manufacturer"] + TV["name"]).lower() else (None, None)
    return {"ok": True, "name": TV["name"] or "(not detected)", "model": TV["model"], "manufacturer": TV["manufacturer"],
            "ip": TV["ip"], "udn": TV["udn"], "year": year, "inches": size, "summary": tv_summary(p),
            "profile": {k: p[k] for k in ("name", "mime", "pn", "audio_target", "max_height", "force_transcode", "hevc", "source")},
            "notes": p["notes"], "overrides": TV["overrides"], "formats_listed": TV["sink_count"],
            "quality_cap": QUALITY_CAP}


def tv_scan_reply():
    devs = scan_devices()
    out = []
    for d in devs:
        caps = None
        try:
            caps = parse_sink(get_sink(d["cm"])) if d["cm"] else None
        except Exception:
            pass
        p = derive_profile(d, caps) if caps else dict(DEFAULT_PROFILE, notes=[])
        out.append({"udn": d["udn"], "ip": d["ip"], "name": d["name"], "model": d["model"],
                    "manufacturer": d["manufacturer"], "summary": tv_summary(p),
                    "selected": d["udn"] == TV["udn"] and d["ip"] == TV["ip"]})
    return {"ok": True, "tvs": out}


def tv_select(udn="", ip=""):
    dev = next((d for d in LAST_SCAN if (udn and d["udn"] == udn) and (not ip or d["ip"] == ip)), None) \
        or next((d for d in LAST_SCAN if ip and d["ip"] == ip), None)
    if not dev:
        raise RuntimeError("That TV was not found - scan again.")
    if P["state"] in ("loading", "playing", "paused"):
        stop_stream(stop_tv=True)                                # stop on the old TV first
    apply_tv(dev)
    save_config(tv={"udn": dev["udn"], "ip": dev["ip"], "location": dev["location"],
                    "name": dev["name"], "model": dev["model"]})
    return tv_info()


def tv_set_ip(ip):
    """Manual fallback when discovery finds nothing: ask that address directly."""
    if not re.fullmatch(r"\d{1,3}(\.\d{1,3}){3}", ip or ""):
        raise RuntimeError("Type an IPv4 address like 192.168.1.138")
    devs = scan_devices(2.5, group=(ip, 1900), bind_ips=[""])          # unicast search to the TV
    if not devs:                                                       # Samsung publishes its description here
        for n in (25, 15, 7, 26, 16, 17, 18, 19, 20):
            try:
                d = describe(f"http://{ip}:7676/smp_{n}_", ip)
            except Exception:
                continue
            if d:
                devs = [d]
                break
    if not devs:
        raise RuntimeError(f"No TV answered at {ip}. Is it on, and is DLNA / media sharing enabled?")
    global LAST_SCAN
    LAST_SCAN = devs
    return tv_select(devs[0]["udn"], devs[0]["ip"])


def tv_override(values):
    o = dict(TV.get("overrides") or {})
    for k, v in (values or {}).items():
        if k == "max_height":
            if v in (0, "", None):
                o.pop(k, None)
            elif int(v) in (480, 576, 720, 1080):
                o[k] = int(v)
        elif k == "audio_target":
            if v in ("aac", "ac3", "mp3"):
                o[k] = v
            else:
                o.pop(k, None)
        elif k == "force_transcode":
            if v:
                o[k] = True
            else:
                o.pop(k, None)
        elif k in ("pn", "mime"):
            if v and re.fullmatch(r"[\w./+-]{1,80}", str(v)):
                o[k] = str(v)
            else:
                o.pop(k, None)
    TV["overrides"] = o
    save_config(overrides=o)
    refresh_profile()
    return tv_info()


def init_tv():
    """At start: use the saved TV, else search the network and pick the right one."""
    global QUALITY_CAP
    cfg = load_config()
    TV["overrides"] = cfg.get("overrides") or {}
    QUALITY_CAP = int(cfg.get("quality_cap") or QUALITY_CAP)
    saved = cfg.get("tv") or {}
    if saved.get("location"):
        try:
            d = describe(saved["location"], saved.get("ip", ""))
            if d:
                apply_tv(d)
                return
        except Exception:
            log("the saved TV did not answer - searching the network")
    devs = scan_devices()
    pick = next((d for d in devs if d["ip"] == TV["ip"]), None) or (devs[0] if len(devs) == 1 else None)
    if pick:
        apply_tv(pick)
        save_config(tv={"udn": pick["udn"], "ip": pick["ip"], "location": pick["location"],
                        "name": pick["name"], "model": pick["model"]})
    else:
        log(f"{len(devs)} TVs found, none chosen automatically - using {TV['ip']}")
        try:
            find_tv()                                              # old method for Samsung TVs
        except Exception:
            pass
        refresh_profile()


def trigger_tv_play(gen):
    global STARTED
    try:
        set_stage("Telling the TV to play")
        ctrl = find_tv()
        s_url = f"http://{lan_ip()}:{TV_HTTP_PORT}/stream.ts?t={int(time.time())}"
        pr = prof()
        pn_part = f"DLNA.ORG_PN={pr['pn']};" if pr.get("pn") else ""
        didl = escape(
            '<DIDL-Lite xmlns="urn:schemas-upnp-org:metadata-1-0/DIDL-Lite/" '
            'xmlns:dc="http://purl.org/dc/elements/1.1/" '
            'xmlns:upnp="urn:schemas-upnp-org:metadata-1-0/upnp/">'
            '<item id="0" parentID="-1" restricted="1">'
            '<dc:title>YouTube</dc:title>'
            '<upnp:class>object.item.videoItem</upnp:class>'
            f'<res protocolInfo="http-get:*:{pr["mime"]}:{pn_part}DLNA.ORG_OP=00;DLNA.ORG_CI=1;'
            f'DLNA.ORG_FLAGS=01700000000000000000000000000000">{s_url}</res>'
            '</item></DIDL-Lite>'
        )
        try:
            soap(ctrl, "Stop", "<InstanceID>0</InstanceID>")
        except Exception:
            pass
        time.sleep(0.1)
        soap(ctrl, "SetAVTransportURI",
             f"<InstanceID>0</InstanceID>"
             f"<CurrentURI>{s_url}</CurrentURI>"
             f"<CurrentURIMetaData>{didl}</CurrentURIMetaData>")
        soap(ctrl, "Play", "<InstanceID>0</InstanceID><Speed>1</Speed>")
        if gen == GEN:
            P.update(play_t0=time.time(), paused_total=0.0, paused_at=0.0, state="playing")
            set_stage("")
        log("TV play triggered: " + s_url)
    except Exception:
        log(traceback.format_exc())
        STARTED = False
        if gen == GEN:
            P.update(state="error", error="Cannot reach TV: " + tail(LOG_FILE))


# ---------- stream pipeline ----------
def scan_pcr(data):
    """Return the last PCR (seconds) found in a block of 188-byte TS packets, or None."""
    last = None
    for i in range(0, len(data) - 187, 188):
        if data[i] != 0x47:
            continue
        if (data[i + 3] >> 4) & 2 and data[i + 4] >= 7 and data[i + 5] & 0x10:
            b = data[i + 6:i + 12]
            base = (b[0] << 25) | (b[1] << 17) | (b[2] << 9) | (b[3] << 1) | (b[4] >> 7)
            ext = ((b[4] & 1) << 8) | b[5]
            last = base / 90000.0 + ext / 27000000.0
    return last


def pump(ff, gen):
    """Read ffmpeg's MPEG-TS output into the ring buffer (with back-pressure)."""
    global RING_BYTES, SEQ, UNREAD, STARTED, FINISHED, LAST_PCR, GEN_PCR0
    try:
        while True:
            data = ff.stdout.read(TS_BLOCK)
            if not data:
                break
            pcr = scan_pcr(data)
            start_tv = False
            with COND:
                while UNREAD > MAX_UNREAD and gen == GEN:
                    COND.wait(timeout=0.5)      # TV is behind -> pause ffmpeg
                if gen != GEN:
                    return
                SEQ += 1
                RING.append((SEQ, data, pcr))
                RING_BYTES += len(data)
                UNREAD += len(data)
                if pcr is not None:
                    LAST_PCR = pcr
                    if GEN_PCR0 is None:
                        GEN_PCR0 = pcr
                while RING_BYTES > MAX_BUFFER and len(RING) > 1:
                    RING_BYTES -= len(RING.popleft()[1])
                if not STARTED and RING_BYTES >= MIN_BUFFER:
                    STARTED = True
                    start_tv = True
                if P["seek_gen"] == gen:                # first data after a seamless seek
                    # the TV still plays what it had buffered; the new picture shows after seek_lead
                    P.update(seek_gen=None, play_t0=time.time() + P["seek_lead"],
                             paused_total=0.0, paused_at=0.0, state="playing")
                    log(f"seek: new data flowing (TV shows it in ~{P['seek_lead']:.1f}s)")
                COND.notify_all()
            if start_tv:
                threading.Thread(target=trigger_tv_play, args=(gen,), daemon=True).start()
    finally:
        global ADVANCING
        start_tv = False
        advance = False
        with COND:
            if gen == GEN:
                FINISHED = True
                if not STARTED and RING_BYTES > 0:      # very short video
                    STARTED = True
                    start_tv = True
                elif RING_BYTES == 0:
                    P.update(state="error",
                             error="No video data: " + (tail(FFMPEG_LOG) or tail(YTDLP_LOG)))
                elif want_advance():
                    advance = ADVANCING = True          # keep the TV connection open
            COND.notify_all()
        if start_tv:
            threading.Thread(target=trigger_tv_play, args=(gen,), daemon=True).start()
        if advance:
            threading.Thread(target=advance_to_next, args=(gen,), daemon=True).start()


def kill_procs():
    """Stops the playback ffmpeg (the background download keeps running)."""
    global FF_PROC
    p = FF_PROC
    FF_PROC = None
    if p and p.poll() is None:
        try:
            p.kill()
        except Exception:
            pass


def new_generation(seek=False):
    """seek=True keeps the TV connection (SESSION/STARTED) and only swaps the media source."""
    global GEN, RING_BYTES, UNREAD, READ_SEQ, STARTED, FINISHED, SESSION, FLUSH_SEQ, LAST_PCR
    global SENT_PCR, GEN_PCR0
    kill_procs()
    with COND:
        GEN += 1
        RING.clear()
        RING_BYTES = 0
        UNREAD = 0
        READ_SEQ = SEQ
        FLUSH_SEQ = SEQ
        FINISHED = False
        GEN_PCR0 = None
        if not seek:
            STARTED = False
            SESSION += 1
            LAST_PCR = 0.0
            SENT_PCR = 0.0
        COND.notify_all()
        return GEN


# ---------- yt-dlp: metadata + background download into a local file ----------
def height_cap():
    o = (TV.get("overrides") or {}).get("max_height")          # a manual choice wins (can go above the default 720)
    if o:
        return int(o)
    return min(int(prof().get("max_height") or 1080), QUALITY_CAP)


def fmt():
    h = height_cap()
    if COPY_MODE:
        return f"best[height<={h}][ext=mp4][vcodec^=avc1]/best[height<={h}][ext=mp4]/best[height<={h}]"
    return f"best[height<={h}][ext=mp4]/best[height<={h}]"


def yt_base(fmt_id=None):
    return ytdlp_cmd() + ["--proxy", "", "--no-cache-dir", "--no-playlist",
                          "--no-warnings", "-f", fmt_id or fmt()] + cookie_args()


def info_path(vid):
    return os.path.join(CACHE_DIR, vid + ".info.json")


def resolve(url, log_path=None):
    """One yt-dlp call: title, duration, format info. Saved as <id>.info.json for the download."""
    os.makedirs(CACHE_DIR, exist_ok=True)
    log_path = log_path or YTDLP_LOG
    with open(log_path, "wb") as lf:
        out = subprocess.run(yt_base() + ["--ignore-no-formats-error", "-j", url], stdin=subprocess.DEVNULL,
                             stdout=subprocess.PIPE, stderr=lf, timeout=90,
                             creationflags=NOWIN)
    text = out.stdout.decode("utf-8", "replace").strip()
    if out.returncode != 0 or not text:
        raise RuntimeError("yt-dlp: " + (tail(log_path) or "failed"))
    line = text.splitlines()[-1]
    info = json.loads(line)
    with open(info_path(info.get("id") or video_id(url)), "w", encoding="utf-8") as f:
        f.write(line)
    return info


def fmt_size(f, dur):
    est = f.get("filesize") or f.get("filesize_approx") or 0
    if not est and f.get("tbr") and dur:
        est = float(f["tbr"]) * 125.0 * dur               # kbit/s -> bytes
    return float(est or 0)


def video_safe(f):
    """H.264 within what this TV accepts: it can then be copied without re-encoding."""
    pr = prof()
    v = str(f.get("vcodec") or "")
    if pr.get("force_transcode") or not v.startswith("avc1"):
        return False
    try:
        return int(v[5:7], 16) in pr["h264_profiles"] and int(v[9:11], 16) <= pr["h264_max_level"]
    except ValueError:
        return True


def audio_safe(f):
    """Audio the TV can play inside MPEG-TS as it is (AAC-LC, or AC3 / MP3 if that is what the TV lists)."""
    pr = prof()
    a = str(f.get("acodec") or "").lower()
    name = "aac" if a.startswith("mp4a.40.2") else "ac3" if a.startswith("ac-3") else \
           "mp3" if a in ("mp3", "mp4a.6b", "mp4a.69") else ""
    return (not pr.get("force_transcode")) and name != "" and name in pr["audio_copy"]


def pick_format(info, cap=None):
    """Best format (max 720p) that the TV can play and that fits the cache limit -> (fmt dict, est bytes)."""
    dur = float(info.get("duration") or 0)
    if cap is None:
        cap = CACHE_MAX_MB * 1024 * 1024 * 0.95
    cands = []
    for f in info.get("formats") or []:
        if not f.get("url") or f.get("vcodec") in (None, "none") or f.get("acodec") in (None, "none"):
            continue
        if (f.get("height") or 0) > height_cap() or f.get("protocol") not in ("https", "http", "m3u8", "m3u8_native"):
            continue
        cands.append((f, fmt_size(f, dur)))
    # prefer: video copy-safe, audio copy-safe, then resolution, then bitrate
    cands.sort(key=lambda c: (video_safe(c[0]), audio_safe(c[0]), c[0].get("height") or 0, c[0].get("tbr") or 0),
               reverse=True)
    for f, est in cands:
        if est == 0 or est <= cap:
            return f, est
    if cands:                                             # nothing fits: take the smallest one
        f, est = min(cands, key=lambda c: c[1])
        log(f"video is larger than the {CACHE_MAX_MB} MB cache limit even at {f.get('height')}p "
            f"(~{est / 1048576:.0f} MB)")
        return f, est
    return None, fmt_size(info, dur)


def pick_storyboard(info):
    """YouTube's hover-preview frames: sprite sheets (cols x rows tiles each). Pick the ~160 px wide ones."""
    best = None
    for f in info.get("formats") or []:
        frags = f.get("fragments") or []
        cols, rows, w, h = f.get("columns"), f.get("rows"), f.get("width"), f.get("height")
        if not (frags and cols and rows and w and h):
            continue
        if f.get("format_note") != "storyboard" and not str(f.get("format_id", "")).startswith("sb"):
            continue
        if best is None or abs(w - 160) < abs(best["width"] - 160):
            best = f
    if not best:
        return None
    n = int(best["columns"]) * int(best["rows"])
    fps = float(best.get("fps") or 0)                           # frames per second of video
    sheet = float(best["fragments"][0].get("duration") or 0)    # seconds on one sheet (shorter for tiny videos)
    tile = (1.0 / fps) if fps > 0 else (sheet / n if sheet > 0 else 0)
    if tile <= 0:
        return None
    return {"w": int(best["width"]), "h": int(best["height"]), "cols": int(best["columns"]),
            "rows": int(best["rows"]), "tile": tile,
            "urls": [fr["url"] for fr in best["fragments"] if fr.get("url")]}


def meta_from_info(info, cap=None):
    """Everything the player needs to know about a video (choice of format, codecs, preview frames)."""
    dur = float(info.get("duration") or 0)
    f, est = pick_format(info, cap)
    v_ok = bool(COPY_MODE and f and video_safe(f))
    a_ok = bool(COPY_MODE and f and audio_safe(f))
    codecs = f"{f.get('vcodec')} + {f.get('acodec')} {f.get('height')}p" if f else "unknown"
    log(f"format {(f or {}).get('format_id') or fmt()} chosen for {info.get('id')}: {codecs}, "
        f"~{est / 1048576:.0f} MB for {dur:.0f}s -> video {'copy' if v_ok else 'RE-ENCODE (x264)'}, "
        f"audio {'copy' if a_ok else 'RE-ENCODE (aac)'}")
    return {"title": info.get("title") or "", "duration": dur, "fmt_id": (f or {}).get("format_id") or "",
            "id": info.get("id") or "", "size_est": float(est or 0), "v_ok": v_ok, "a_ok": a_ok,
            "codecs": codecs, "sb": pick_storyboard(info)}


def apply_info(info):
    meta = meta_from_info(info)
    meta["title"] = meta["title"] or P["title"]
    meta["id"] = meta["id"] or P["id"]
    P.update(meta)


def cache_path(vid):
    return os.path.join(CACHE_DIR, vid + ".media")


def is_done(vid):
    return bool(vid) and os.path.exists(cache_path(vid) + ".done") and os.path.exists(cache_path(vid))


def file_size(vid):
    try:
        return os.path.getsize(cache_path(vid))
    except OSError:
        return 0


def kill_dl():
    global DL_PROC
    p = DL_PROC
    DL_PROC = None
    if p and p.poll() is None:
        try:
            p.kill()
        except Exception:
            pass


def start_download(vid, fmt_id=None):
    """Downloads the whole video (as MPEG-TS for HLS) while ffmpeg already plays the start of it."""
    global DL_PROC, DL_VID, DL_STATE
    if is_done(vid):
        DL_VID, DL_STATE = vid, "ok"
        return
    if DL_PROC and DL_PROC.poll() is None and DL_VID == vid:
        return
    kill_dl()
    try:
        os.makedirs(CACHE_DIR, exist_ok=True)
        if os.path.exists(cache_path(vid)):
            os.remove(cache_path(vid))
    except OSError:
        pass
    enforce_cache_limit(keep={vid})
    cmd = yt_base(fmt_id or P["fmt_id"] or None) + ["--load-info-json", info_path(vid), "--no-part",
                       "--force-overwrites", "--hls-use-mpegts", "--no-mtime", "-o", cache_path(vid)]
    DL_VID, DL_STATE = vid, "running"
    proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                            stderr=open(YTDLP_LOG, "wb"), creationflags=NOWIN)
    DL_PROC = proc

    def waiter():
        global DL_STATE
        rc = proc.wait()
        if DL_PROC is proc:                      # not killed / replaced meanwhile
            if rc == 0 and os.path.exists(cache_path(vid)):
                open(cache_path(vid) + ".done", "w").close()
                DL_STATE = "ok"
                enforce_cache_limit(keep={vid})
            else:
                DL_STATE = "failed"
                log(f"download failed rc={rc}: {tail(YTDLP_LOG)}")
    threading.Thread(target=waiter, daemon=True).start()


def avail_seconds():
    """How much of the video (seconds) is already in the cache file (conservative estimate)."""
    vid = P["id"]
    if is_done(vid):
        return 1e9
    est, dur = P["size_est"], P["duration"]
    if est <= 0 or dur <= 0:
        return 0.0
    return min(dur, file_size(vid) / est * dur) * 0.9


def dl_fraction():
    vid = P["id"]
    if not vid:
        return 0.0
    if is_done(vid):
        return 1.0
    est = P["size_est"]
    return min(0.99, file_size(vid) / est) if est > 0 else 0.0


def _cache_files():
    """[(video_id, size_bytes, mtime)] of cached videos."""
    out = []
    try:
        for f in os.listdir(CACHE_DIR):
            if f.endswith(".media"):
                fp = os.path.join(CACHE_DIR, f)
                out.append((f[:-6], os.path.getsize(fp), os.path.getmtime(fp)))
    except OSError:
        pass
    return out


def cache_mb():
    return sum(f[1] for f in _cache_files()) / 1048576.0


def try_remove(vid):
    """Delete the cached files of one video. Returns an error text, or "" when nothing is left."""
    err = ""
    for ext in (".media", ".media.done", ".info.json"):
        try:
            os.remove(os.path.join(CACHE_DIR, vid + ext))
        except FileNotFoundError:
            pass
        except OSError as e:                  # Windows: the file is still open in ffmpeg / yt-dlp
            err = str(e)
    return err


def remove_cached(vid):                       # used by the cache-size limit
    if vid == DL_VID:
        kill_dl()                             # stop yt-dlp so it releases the file
    try_remove(vid)


def enforce_cache_limit(keep=()):
    """Delete the oldest cached videos until the cache fits into CACHE_MAX_MB."""
    cap = CACHE_MAX_MB * 1024 * 1024
    keep = set(keep) | ({NEXT["vid"]} if NEXT["vid"] else set())      # never the prepared next video
    files = sorted(_cache_files(), key=lambda x: x[2])               # oldest first
    total = sum(f[1] for f in files)
    for vid, size, _ in files:
        if total <= cap:
            break
        if vid in keep or vid == P["id"]:
            continue
        remove_cached(vid)
        total -= size
        log(f"cache limit: deleted {vid} ({size // 1048576} MB)")


def _playing(vid):
    return vid == P["id"] and P["state"] in ("loading", "playing", "paused")


def purge(ids):
    """Delete cached videos that were removed from the queue.
    A video that is playing, or whose file is still locked, is retried by flush_purge()."""
    deleted, pending = [], []
    for vid in ids or []:
        if not isinstance(vid, str) or not re.fullmatch(r"[\w-]{11}", vid):
            continue
        if _playing(vid):
            PURGE_LATER.setdefault(vid, 0)
            pending.append(vid)
            log(f"cache: {vid} removed from the queue while playing - will be deleted afterwards")
            continue
        if vid == DL_VID:
            kill_dl()
        err = try_remove(vid)
        if err:
            PURGE_LATER.setdefault(vid, 0)
            pending.append(vid)
            log(f"cache: cannot delete {vid} yet ({err}) - will retry")
        else:
            deleted.append(vid)
            log(f"cache: deleted {vid} (removed from the queue)")
    return deleted, pending


def flush_purge():
    """Retry pending deletions (called every second by the monitor, and on stop / new cast)."""
    for vid, tries in list(PURGE_LATER.items()):
        if _playing(vid):
            continue
        if vid == DL_VID:
            kill_dl()
        err = try_remove(vid)
        if not err:
            PURGE_LATER.pop(vid, None)
            log(f"cache: deleted {vid} (removed from the queue earlier)")
        elif tries >= 60:                     # give up after ~1 minute; the cache limit cleans up later
            PURGE_LATER.pop(vid, None)
            log(f"cache: gave up deleting {vid}: {err}")
        else:
            PURGE_LATER[vid] = tries + 1


def cleanup_cache():
    try:
        os.makedirs(CACHE_DIR, exist_ok=True)
        now = time.time()
        for f in os.listdir(CACHE_DIR):
            fp = os.path.join(CACHE_DIR, f)
            if now - os.path.getmtime(fp) > CACHE_HOURS * 3600:
                os.remove(fp)
    except Exception:
        pass
    enforce_cache_limit()


def expand_playlist(url, limit=150):
    """List the videos of a YouTube playlist (no download)."""
    cmd = ytdlp_cmd() + ["--proxy", "", "--no-cache-dir", "--no-warnings", "--flat-playlist",
                         "-J", "--playlist-end", str(limit)] + cookie_args() + [url]
    out = subprocess.run(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                         stderr=subprocess.DEVNULL, timeout=120, creationflags=NOWIN)
    data = json.loads(out.stdout.decode("utf-8", "replace") or "{}")
    entries = []
    for e in data.get("entries") or []:
        if e and e.get("id") and len(e["id"]) == 11:
            entries.append({"id": e["id"], "title": e.get("title") or "",
                            "url": "https://www.youtube.com/watch?v=" + e["id"]})
    return {"title": data.get("title") or "", "entries": entries}


# ---------- playback ffmpeg ----------
_BURST = None


def pace(burst_sec):
    """Send media in real time, with the first burst_sec seconds at full speed."""
    global _BURST
    if _BURST is None:
        try:
            out = subprocess.run(["ffmpeg", "-hide_banner", "-h", "full"],
                                 stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                 stdin=subprocess.DEVNULL, timeout=20,
                                 creationflags=NOWIN).stdout
            _BURST = b"readrate_initial_burst" in out
        except Exception:
            _BURST = False
        log("ffmpeg readrate_initial_burst: " + str(_BURST))
    if _BURST:
        return ["-readrate", "1", "-readrate_initial_burst", str(int(burst_sec))]
    return ["-re"]


def mux_args():
    return ["-muxdelay", "0", "-muxpreload", "0", "-flush_packets", "1",
            "-mpegts_flags", "+resend_headers", "-f", "mpegts", "pipe:1"]


AUDIO_ENC = {"aac": ["-c:a", "aac", "-b:a", "128k", "-ar", "44100", "-ac", "2"],
             "ac3": ["-c:a", "ac3", "-b:a", "192k", "-ar", "48000", "-ac", "2"],
             "mp3": ["-c:a", "libmp3lame", "-b:a", "160k", "-ar", "44100", "-ac", "2"]}


def codec_args():
    """Copy what the TV can play, re-encode only what it cannot (decided per video in apply_info)."""
    pr = prof()
    if P["v_ok"]:
        args = ["-c:v", "copy"]
    else:
        args = []
        if height_cap() < 720:
            args += ["-vf", f"scale=-2:min({height_cap()}\\,ih)"]
        args += ["-c:v", "libx264", "-profile:v", "main", "-level:v", "3.1", "-preset", "ultrafast",
                 "-crf", "24", "-maxrate", "3000k", "-bufsize", "6000k", "-g", "50", "-pix_fmt", "yuv420p"]
    args += ["-c:a", "copy"] if P["a_ok"] else AUDIO_ENC.get(pr["audio_target"], AUDIO_ENC["aac"])
    return args


FF_HEAD = ["ffmpeg", "-hide_banner", "-loglevel", "error",
           "-probesize", "1000000", "-analyzeduration", "1000000"]


def feed(path, proc, vid, gen):
    """Pipe the (still growing) cache file into ffmpeg: no -follow, so ffmpeg never waits at 'end of file'."""
    try:
        with open(path, "rb") as f:
            while gen == GEN:
                chunk = f.read(262144)
                if chunk:
                    proc.stdin.write(chunk)
                    continue
                if is_done(vid) or DL_STATE == "failed":
                    chunk = f.read(262144)           # last bytes written just before the marker
                    if chunk:
                        proc.stdin.write(chunk)
                        continue
                    break
                time.sleep(0.15)                     # download still running: wait for more data
    except (OSError, ValueError):
        pass
    finally:
        try:
            proc.stdin.close()
        except Exception:
            pass


def spawn_play(vid, start, gen, ts_offset=0.0):
    """Normal play: the cache file is piped in while it downloads.
    Jump (start > 0): the finished file is opened directly and ffmpeg skips to `start` itself
    (output seeking: works with any container and is instant, unlike seeking with -follow)."""
    global FF_PROC
    path = cache_path(vid)
    use_pipe = start <= 0 and not is_done(vid)
    burst = BURST_SEC + max(0, int(start))           # the skipped part must not be paced in real time
    cmd = list(FF_HEAD) + pace(burst)
    cmd += ["-i", "pipe:0" if use_pipe else "file:" + path.replace("\\", "/")]
    if start > 0:
        cmd += ["-ss", str(int(start))]
    cmd += codec_args()
    if ts_offset > 0:                      # keep the TV's clock running forward after a seek
        cmd += ["-output_ts_offset", f"{ts_offset:.3f}"]
    cmd += mux_args()
    FF_PROC = subprocess.Popen(cmd, stdin=subprocess.PIPE if use_pipe else subprocess.DEVNULL,
                               stdout=subprocess.PIPE, stderr=open(FFMPEG_LOG, "wb"),
                               creationflags=NOWIN)
    if use_pipe:
        threading.Thread(target=feed, args=(path, FF_PROC, vid, gen), daemon=True).start()
    threading.Thread(target=pump, args=(FF_PROC, gen), daemon=True).start()


def launch(url, start, gen, continuous=False):
    try:
        need_info = not (P["info_url"] == url and os.path.exists(info_path(P["id"]))
                         and time.time() - P["info_time"] < 3000)
        t_lookup = time.time()
        if need_info:
            set_stage("Looking up the video with yt-dlp")
            info = resolve(url)                    # one extraction per video, reused by seeks
            if gen != GEN:
                return
            apply_info(info)
            P.update(info_url=url, info_time=time.time())
            log(f"lookup of {url} took {time.time() - t_lookup:.1f}s")
        vid = P["id"]
        set_stage("Downloading the first part")
        t_dl = time.time()
        start_download(vid)
        while gen == GEN:                          # a jump needs the finished file, a start only the first MB
            done = is_done(vid)
            if (done and file_size(vid) > 0) or (start <= 0 and file_size(vid) >= MIN_FILE):
                break
            if DL_STATE == "failed" and not done:
                raise RuntimeError("Download failed: " + (tail(YTDLP_LOG) or "see ytdlp.log"))
            time.sleep(0.4)
        if gen != GEN:
            return
        set_stage("Starting the stream")
        log(f"first part cached after {time.time() - t_dl:.1f}s")
        log(f"play: start={start}s continuous={continuous} sent_clock={SENT_PCR:.1f}s")
        spawn_play(vid, start, gen, (SENT_PCR + 0.25) if continuous else 0.0)
    except Exception as e:
        log(traceback.format_exc())
        if gen == GEN:
            P.update(state="error", error=str(e))


# ---------- next video: prepared in advance, then appended to the same TV stream ----------
def set_next(url):
    """The browser says which queue item follows: resolve + download it while the current one plays."""
    vid = video_id(url) if url else ""
    with NEXT_LOCK:
        if NEXT["url"] == url:
            return
        NEXT.update(url=url, vid=vid, meta=None, state="idle" if url else "idle")
    if url:
        threading.Thread(target=prefetch, args=(url,), daemon=True).start()
    elif DL_VID and DL_VID != P["id"] and DL_STATE == "running":
        kill_dl()                                    # an unneeded prefetch download
        remove_cached(DL_VID)


def prefetch(url):
    cur = P["id"]
    vid = video_id(url)

    def stale():
        return NEXT["url"] != url or P["id"] != cur

    def give_up(msg=""):
        if msg:
            log(msg)
        with NEXT_LOCK:
            if NEXT["url"] == url:
                NEXT.update(url="", vid="", meta=None, state="idle")    # lets set_next() retry later
    try:
        t0 = time.time()
        while DL_STATE == "running" and time.time() - t0 < 1800:        # one download at a time
            if stale():
                return give_up()
            time.sleep(0.5)
        if stale():
            return give_up()
        if vid == cur:                                                   # single item with Repeat
            with NEXT_LOCK:
                NEXT.update(vid=vid, state="ready", meta={k: P[k] for k in
                            ("title", "duration", "fmt_id", "id", "size_est", "v_ok", "a_ok", "codecs", "sb")})
            return
        info = resolve(url, NEXT_LOG)
        vid = info.get("id") or vid
        used = max(file_size(cur), P["size_est"]) if cur else 0           # what the current video occupies
        budget = max(12 * 1048576, CACHE_MAX_MB * 1048576 * 0.95 - used)
        meta = meta_from_info(info, cap=budget)
        with NEXT_LOCK:
            if NEXT["url"] != url or P["id"] != cur:
                return give_up()
            NEXT.update(vid=vid, meta=meta, state="downloading")
        while DL_STATE == "running" and DL_VID != vid:                    # the user started something else
            if stale():
                return give_up()
            time.sleep(0.5)
        if stale():
            return give_up()
        start_download(vid, meta["fmt_id"] or None)
        while not stale():
            if is_done(vid) or file_size(vid) >= MIN_FILE:
                with NEXT_LOCK:
                    if NEXT["url"] == url:
                        NEXT["state"] = "ready"
                log(f"next video ready: {meta['title']!r} ({file_size(vid) // 1024} KB cached)")
                return
            if DL_STATE == "failed":
                return give_up(f"next video download failed: {tail(YTDLP_LOG)}")
            time.sleep(0.4)
        give_up()
    except Exception:
        log(traceback.format_exc())
        give_up()


def want_advance():
    """True when ffmpeg delivered the whole video (not an early stop) and a next one is waiting."""
    if not NEXT["url"] or GEN_PCR0 is None or P["duration"] <= 0 or P["state"] != "playing":
        return False
    return P["start"] + (LAST_PCR - GEN_PCR0) >= P["duration"] - 8


def advance_to_next(gen):
    """The current video is fully delivered to the TV's buffer: continue the SAME stream with the next
    video (clock continues, connection stays open) - no stop/start on the TV, no gap."""
    global GEN, FINISHED, GEN_PCR0, ADVANCING
    try:
        url, vid = NEXT["url"], NEXT["vid"]
        t0 = time.time()
        while gen == GEN and time.time() - t0 < 6:                        # TV still has ~BURST_SEC buffered
            if NEXT["url"] == url and NEXT["meta"] and (is_done(vid) or file_size(vid) >= MIN_FILE):
                break
            time.sleep(0.2)
        with COND:
            if gen != GEN or NEXT["url"] != url or not NEXT["meta"] or \
                    not (is_done(vid) or file_size(vid) >= MIN_FILE):
                log("next video not ready in time - falling back to a normal start")
                return
            now = time.time()
            played = 0.0
            if P["play_t0"] > 0:
                played = max(0.0, (P["paused_at"] if P["state"] == "paused" else now)
                             - P["play_t0"] - P["paused_total"])
            lead = min(20.0, max(0.0, LAST_PCR - ((GEN_PCR0 or 0.0) + played)))   # old video the TV still plays
            ts_offset = LAST_PCR + 0.1
            meta = NEXT["meta"]
            GEN += 1
            new = GEN
            GEN_PCR0 = None
            FINISHED = False
            upd = dict(meta)
            upd.update(url=url, id=vid, start=0, play_t0=0.0, paused_at=0.0, paused_total=0.0,
                       state="playing", error="", ended_sent=False, end_seen=0.0, seek_gen=new,
                       seek_lead=lead, info_url=url, info_time=now)
            P.update(upd)
            with NEXT_LOCK:
                NEXT.update(url="", vid="", meta=None, state="idle")
            COND.notify_all()
        log(f"gapless switch to {meta['title']!r}: clock continues at {ts_offset:.1f}s, "
            f"TV shows it in ~{lead:.1f}s")
        enforce_cache_limit(keep={vid})
        spawn_play(vid, 0, new, ts_offset)
        send_msg({"event": "advanced", "url": url, "title": meta["title"]})
    except Exception:
        log(traceback.format_exc())
    finally:
        with COND:
            ADVANCING = False
            COND.notify_all()


# ---------- player commands ----------
def do_start(url, start=0):
    gen = new_generation()
    if P["url"] != url:
        P.update(info_url="", info_time=0.0)
    P.update(url=url, id=video_id(url), title="", duration=0.0, size_est=0.0,
             start=int(start), play_t0=0.0, paused_at=0.0, paused_total=0.0,
             state="loading", error="", ended_sent=False, end_seen=0.0, seek_gen=None,
             seek_lead=0.0)
    set_stage("Looking up the video with yt-dlp")
    with NEXT_LOCK:                                  # the user picked the video that was prepared already
        use = NEXT["meta"] if (NEXT["url"] == url and NEXT["meta"]) else None
        if use:
            NEXT.update(url="", vid="", meta=None, state="idle")
    if use:
        P.update(dict(use, info_url=url, info_time=time.time()))
    flush_purge()
    threading.Thread(target=launch, args=(url, int(start), gen), daemon=True).start()


def do_seek(t):
    if not P["url"]:
        return
    t = max(0, int(t))
    if P["duration"] > 0:
        t = min(t, max(0, int(P["duration"]) - 3))
    if t > 0 and not is_done(P["id"]):
        raise RuntimeError(f"Still caching the video ({dl_fraction() * 100:.0f}%) - "
                           f"you can jump when it reaches 100%")
    reconnect = (not SEAMLESS_SEEK) or CLIENTS == 0 or SENT_PCR > 80000   # TV not streaming -> restart
    was_paused = P["state"] == "paused"
    lead = 0.0
    if not reconnect and P["play_t0"] > 0:
        now = P["paused_at"] if was_paused else time.time()
        played = max(0.0, now - P["play_t0"] - P["paused_total"])
        lead = min(20.0, max(0.0, SENT_PCR - ((GEN_PCR0 or 0.0) + played)))   # old data the TV still plays
    gen = new_generation(seek=not reconnect)
    P.update(start=t, play_t0=0.0, paused_at=0.0, paused_total=0.0, state="loading",
             error="", seek_gen=None if reconnect else gen, ended_sent=False, end_seen=0.0,
             seek_lead=lead)
    if was_paused and not reconnect:
        try:
            soap(find_tv(), "Play", "<InstanceID>0</InstanceID><Speed>1</Speed>")
        except Exception:
            pass
    log(f"seek to {t}s: seamless={not reconnect} tv_clients={CLIENTS} cached={avail_seconds():.0f}s "
        f"sent_clock={SENT_PCR:.1f}s lead={lead:.1f}s")
    threading.Thread(target=launch, args=(P["url"], t, gen, not reconnect), daemon=True).start()


def do_pause():
    ctrl = find_tv()
    if P["state"] == "playing":
        soap(ctrl, "Pause", "<InstanceID>0</InstanceID>")
        P.update(paused_at=time.time(), state="paused")
    elif P["state"] == "paused":
        soap(ctrl, "Play", "<InstanceID>0</InstanceID><Speed>1</Speed>")
        P["paused_total"] += time.time() - P["paused_at"]
        P["state"] = "playing"


def rc_call(action, body):
    find_tv()
    if not RC_CTRL:
        raise RuntimeError("TV has no RenderingControl")
    return soap(RC_CTRL, action, "<InstanceID>0</InstanceID><Channel>Master</Channel>" + body,
                service="RenderingControl")


def set_volume(v):
    v = max(0, min(100, int(v)))
    rc_call("SetVolume", f"<DesiredVolume>{v}</DesiredVolume>")
    P["volume"] = v


def toggle_mute():
    m = not P["muted"]
    rc_call("SetMute", f"<DesiredMute>{1 if m else 0}</DesiredMute>")
    P["muted"] = m


def read_volume():
    try:
        root = ET.fromstring(rc_call("GetVolume", ""))
        for el in root.iter():
            if el.tag.endswith("CurrentVolume") and el.text:
                P["volume"] = int(el.text)
    except Exception:
        pass


def tv_transport_state():
    root = ET.fromstring(soap(find_tv(), "GetTransportInfo", "<InstanceID>0</InstanceID>"))
    for el in root.iter():
        if el.tag.endswith("CurrentTransportState"):
            return (el.text or "").upper()
    return ""


def position():
    if P["play_t0"] <= 0:
        return float(P["start"])
    now = P["paused_at"] if P["state"] == "paused" else time.time()
    pos = P["start"] + max(0.0, now - P["play_t0"] - P["paused_total"])
    if P["duration"] > 0:
        pos = min(pos, P["duration"])
    return pos


def keep_open():
    """True while the video has not reached its end on the TV (host must not close the stream)."""
    return (P["duration"] > 0 and P["state"] in ("playing", "paused", "loading")
            and position() < P["duration"] - 1)


def status():
    return {"ok": True, "state": P["state"], "url": P["url"], "id": P["id"],
            "title": P["title"], "duration": P["duration"], "position": position(),
            "volume": P["volume"], "muted": P["muted"], "error": P["error"],
            "dl": dl_fraction(), "cache_mb": round(cache_mb(), 1), "cache_max": CACHE_MAX_MB,
            "tv_name": TV["name"] or TV["ip"], "tv_model": TV["model"], "tv_summary": tv_summary(prof()),
            "stage": P["stage"], "stage_age": round(time.time() - P["stage_t"], 1) if P["stage_t"] else 0,
            "next_state": NEXT["state"] if NEXT["url"] else "none",
            "next_title": (NEXT["meta"] or {}).get("title", "")}


def stop_stream(stop_tv=True):
    global ADVANCING
    with NEXT_LOCK:
        NEXT.update(url="", vid="", meta=None, state="idle")
    new_generation()
    kill_dl()
    with COND:
        ADVANCING = False
    P.update(url="", id="", title="", duration=0.0, size_est=0.0, start=0, play_t0=0.0, sb=None,
             paused_at=0.0, paused_total=0.0, state="idle", error="", ended_sent=False,
             end_seen=0.0, info_url="")
    flush_purge()
    if stop_tv:
        try:
            soap(find_tv(), "Stop", "<InstanceID>0</InstanceID>")
        except Exception:
            pass


def monitor():
    """Tells the browser when the video has really finished on the TV (-> next in the queue)."""
    while True:
        time.sleep(1.0)
        try:
            if PURGE_LATER:
                flush_purge()
            if (P["state"] == "playing" and P["duration"] > 0 and not P["ended_sent"]
                    and position() >= P["duration"] - 1.0):
                if not P["end_seen"]:
                    P["end_seen"] = time.time()
                waited = time.time() - P["end_seen"]
                try:
                    stopped = tv_transport_state() in ("STOPPED", "NO_MEDIA_PRESENT")
                except Exception:
                    stopped = False
                if stopped or waited > 30:
                    P["ended_sent"] = True
                    P["state"] = "ended"
                    send_msg({"event": "ended", "url": P["url"]})
            elif P["state"] != "playing":
                P["end_seen"] = 0.0
        except Exception:
            log(traceback.format_exc())


# ---------- HTTP server for the TV ----------
class ReuseServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True

    def handle_error(self, request, client_address):
        pass


class TVHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    def hdrs(self):
        self.send_response(200)
        pr = prof()
        self.send_header("Content-Type", pr["mime"])
        self.send_header("transferMode.dlna.org", "Streaming")
        self.send_header("contentFeatures.dlna.org",
                         (f"DLNA.ORG_PN={pr['pn']};" if pr.get("pn") else "") +
                         "DLNA.ORG_OP=00;DLNA.ORG_CI=1;DLNA.ORG_FLAGS=01700000000000000000000000000000")
        self.send_header("Connection", "close")
        self.end_headers()

    def do_HEAD(self):
        clog(f"HEAD from {self.client_address[0]} ua={self.headers.get('User-Agent')!r}")
        self.hdrs()

    def do_GET(self):
        global UNREAD, READ_SEQ, CLIENTS, SENT_PCR
        t_start = time.time()
        sent = 0
        why = "ended"
        clog(f"GET  from {self.client_address[0]}:{self.client_address[1]} "
             f"range={self.headers.get('Range')!r} ua={self.headers.get('User-Agent')!r} "
             f"clients_before={CLIENTS} state={P['state']}")
        self.hdrs()
        try:    # keep little data queued in the socket so a seek takes effect quickly
            self.connection.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 128 * 1024)
        except Exception:
            pass
        with COND:
            sess = SESSION
            last = RING[0][0] - 1 if RING else SEQ
            CLIENTS += 1
        try:
            while True:
                with COND:
                    if last < FLUSH_SEQ:
                        last = FLUSH_SEQ            # a seek dropped the old data
                    while SEQ <= last and sess == SESSION and (not FINISHED or keep_open() or ADVANCING):
                        COND.wait(timeout=1.0)
                    if sess != SESSION:
                        why = "session changed (new cast/stop)"
                        break
                    batch = [(s, d, p) for (s, d, p) in RING if s > last]
                    if not batch:
                        if FINISHED and not keep_open() and not ADVANCING:
                            why = "video ended"
                            break
                        continue
                    last = batch[-1][0]
                    UNREAD -= sum(len(d) for s, d, p in batch if s > READ_SEQ)
                    READ_SEQ = max(READ_SEQ, last)
                    COND.notify_all()
                for _, chunk, pcr in batch:
                    self.wfile.write(chunk)
                    sent += len(chunk)
                    if pcr is not None:
                        SENT_PCR = pcr
                self.wfile.flush()
        except Exception as e:
            why = f"TV closed/reset connection: {type(e).__name__}: {e}"
        finally:
            with COND:
                CLIENTS -= 1
                unread = UNREAD
            ff = FF_PROC
            clog(f"END  {self.client_address[0]}:{self.client_address[1]} after "
                 f"{time.time() - t_start:.1f}s, sent {sent // 1024} KB, unread={unread // 1024} KB, "
                 f"ffmpeg={'running' if ff and ff.poll() is None else 'stopped'}, "
                 f"state={P['state']}, reason: {why}")


# ---------- main ----------
def handle(m):
    action = m.get("action")
    rid = m.get("id")
    try:
        if action == "start":
            do_start(m["url"], m.get("start") or 0)
            send_msg({"ok": True, "id": rid})
        elif action == "seek":
            do_seek(m.get("t") or 0)
            send_msg({"ok": True, "id": rid})
        elif action == "pause":
            do_pause()
            send_msg({"ok": True, "id": rid})
        elif action == "volume":
            set_volume(m.get("v") or 0)
            send_msg({"ok": True, "id": rid})
        elif action == "mute":
            toggle_mute()
            send_msg({"ok": True, "id": rid})
        elif action == "uncache":
            deleted, pending = purge(m.get("ids") or [])
            send_msg({"ok": True, "id": rid, "deleted": deleted, "pending": pending})
        elif action == "next":
            set_next(m.get("url") or "")
            send_msg({"ok": True, "id": rid})
        elif action == "tv_info":
            send_msg(dict(tv_info(), id=rid))
        elif action == "tv_scan":
            send_msg(dict(tv_scan_reply(), id=rid, current=tv_info()))
        elif action == "tv_select":
            send_msg(dict(tv_select(m.get("udn") or "", m.get("ip") or ""), id=rid))
        elif action == "tv_set_ip":
            send_msg(dict(tv_set_ip((m.get("ip") or "").strip()), id=rid))
        elif action == "tv_override":
            send_msg(dict(tv_override(m.get("values") or {}), id=rid))
        elif action == "storyboard":
            send_msg({"ok": True, "id": rid, "video_id": P["id"], "sb": P["sb"]})
        elif action == "expand":
            r = expand_playlist(m["url"], int(m.get("limit") or 150))
            send_msg({"ok": True, "id": rid, **r})
        elif action == "save_cookies":
            n = save_cookies(m.get("cookies") or [])
            send_msg({"ok": True, "count": n, "id": rid})
        elif action in ("stop", "stop_stream"):
            stop_stream()
            send_msg({"ok": True, "id": rid})
        elif action in ("ping", "prepare_stream"):
            send_msg({"ok": True, "id": rid})
        else:
            send_msg({"error": "unknown action", "id": rid})
    except Exception as e:
        log(traceback.format_exc())
        send_msg({"error": str(e), "id": rid})


def main():
    kill_old()
    cleanup_cache()

    def warmup():
        try:
            pace(BURST_SEC)
            init_tv()
            find_tv()
            read_volume()
        except Exception:
            log("TV not found at startup: " + traceback.format_exc())
    threading.Thread(target=warmup, daemon=True).start()
    threading.Thread(target=monitor, daemon=True).start()

    server = ReuseServer(("0.0.0.0", TV_HTTP_PORT), TVHandler)
    threading.Thread(target=server.serve_forever, daemon=True).start()

    while True:
        m = get_msg()
        if m is None:                    # browser disconnected
            break
        if m.get("action") == "status":  # answered immediately, never queued
            s = status()
            s["id"] = m.get("id")
            s["video_id"] = P["id"]
            send_msg(s)
        else:
            threading.Thread(target=handle, args=(m,), daemon=True).start()

    stop_stream(stop_tv=False)


if __name__ == "__main__":
    try:
        main()
    except Exception:
        log(traceback.format_exc())
        try:
            send_msg({"error": "host crashed, see error.log"})
        except Exception:
            pass
