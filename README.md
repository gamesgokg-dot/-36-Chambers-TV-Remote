# 🎬 36 Chambers TV Remote
## Screenshots

![Screenshot 1](Untitled1.jpg)
![Screenshot 2](Untitled2.png)
![Screenshot 3](Untitled3.png)

Cast YouTube to a **Samsung DLNA / UPnP TV** (tested on UE40EH5300) from a browser
extension, with a web remote control, seeking, a queue and gapless auto‑advance.

No cloud. No smart‑TV apps. No ads. Just a Python host, a browser extension,
and your TV's built‑in DLNA renderer.

---

## ✨ Features

- **Cast any YouTube URL** (including `?t=120` start offsets) to the TV
- **Native messaging** bridge: browser extension ⇄ Python host (length‑prefixed JSON over stdio)
- **HTTP MPEG‑TS streaming** to the TV on port `8765`, with DLNA `contentFeatures` headers
- **Copy mode** — H.264/AAC copied without re‑encoding (~0% CPU); transcode only if the TV can't play it
- **Seamless seek** — the TV connection stays open, the clock keeps running
- **Gapless auto‑advance** — the next queue item is pre‑downloaded and appended to the *same* stream
- **Web remote** (`cast_tv.py`, port `8090`) — play/pause, seek bar, volume, mute, status polling
- **TV auto‑discovery** — SSDP + Samsung `smp_*_` description fallback, plus manual IP entry
- **Codec profile detection** — reads `ConnectionManager.GetProtocolInfo` and adapts the stream
- **Disk cache** — downloaded videos reused for seeks, auto‑cleaned by age and size
- **Storyboard / hover preview** support (from yt‑dlp metadata)

## 🧩 Architecture
┌──────────────┐ native messaging (stdio, len‑prefixed JSON) ┌──────────────┐
│ Browser │ ◄──────────────────────────────────────────────► │ host.py │
│ extension │ │ (Python) │
└──────────────┘ └──────┬───────┘
│
┌────────────────────────────────────────────────┤
│ │
▼ ▼
┌─────────────┐ yt-dlp ──► ffmpeg ──► MPEG-TS ┌──────────────┐
│ cache/ │ ────────────────────────────────► │ HTTP :8765 │
│ *.media │ ring buffer (16 MB) │ /stream.ts │
└─────────────┘ └──────┬───────┘
│ DLNA SOAP
▼
┌──────────────┐
│ Samsung TV │
│ (DLNA sink) │
└──────────────┘

cast_tv.py ── standalone web remote on :8090 (UDP ingest + HTTP proxy mode)
smoketest.py ── minimal native‑messaging smoke test

## 📁 Files

| File | Purpose |
|------|---------|
| `host.py` | Main native‑messaging host: yt‑dlp/ffmpeg pipeline, ring buffer, DLNA control, HTTP server for the TV, cache |
| `cast_tv.py` | Standalone web remote + UDP→HTTP streamer (alternative to the extension) |
| `smoketest.py` | Sends `prepare_stream` over native messaging and prints the host reply |
| `host.bat` | Windows launcher (unbuffered Python, stderr → `stderr.log`) |
| `config.json` | Saved TV identity (UDN, IP, location, name, model) |
| `info.json` | Sample yt‑dlp metadata dump (formats + storyboards) — **keep as example only** |

## 🚀 Getting Started

### Prerequisites
- Python 3.10+
- [`yt-dlp`](https://github.com/yt-dlp/yt-dlp) on `PATH`
- `ffmpeg` on `PATH`
- A DLNA‑capable TV on the same LAN (Samsung EH/ES/F series tested)

### Install
```bash
git clone https://github.com/gamesgokg/36-chambers-tv-remote.git
cd 36-chambers-tv-remote
pip install -r requirements.txt   # (none beyond stdlib; yt-dlp/ffmpeg are external)

python cast_tv.py
# → Remote Control ready at http://localhost:8090
Run the native host (extension mode)
Edit host.bat / register the native‑messaging manifest with your browser.

Load the extension, cast a video.

Check error.log, conn.log, ytdlp.log, ffmpeg.log in C:\yt-dlp-host.

python smoketest.py
# Host replied: {'ok': True, 'id': None}
⚙️ Configuration
Top of host.py:

Constant	Default	Meaning
TV_IP	192.168.1.138	TV address
TV_HTTP_PORT	8765	Stream server port
MIN_BUFFER	96 KB	Buffer before telling the TV to play
MAX_BUFFER	16 MB	Ring buffer size
BURST_SEC	6	Seconds the TV may buffer ahead
CACHE_MAX_MB	100	Total cache size limit
COPY_MODE	True	No re‑encode (fast) vs. x264
SEAMLESS_SEEK	True	Seek without reconnecting the TV
cast_tv.py: STREAM_PORT (UDP, default 12345), PLAYBACK_DELAY (default 10.0).

🩺 Troubleshooting
Symptom	Fix
No video data	Check ytdlp.log / ffmpeg.log; verify cookies
TV shows "unsupported format"	Set COPY_MODE = False or adjust FMT_*
Seek disabled ("Still caching…")	Wait for dl: 1.0 (or use SEAMLESS_SEEK = True)
Discovery finds nothing	Set TV_IP manually; ensure DLNA/media sharing is on
Cookies needed	Save cookies.txt (Netscape format) via save_cookies action
🗺️ Roadmap
□ Cross‑platform launcher (macOS/Linux)
□ Playlist UI in the web remote
□ Subtitle support
□ Docker image
⚖️ Legal / Disclaimer
This project is for personal use with content you have the right to play.
It uses yt-dlp; respect YouTube's Terms of Service and local copyright law.
Not affiliated with YouTube, Google, or Samsung.

📜 License
MIT — see LICENSE.

🙏 Credits
yt-dlp

FFmpeg

DLNA/UPnP specs (AVTransport, RenderingControl, ConnectionManager)


---

## 2. Architecture Scheme

### ASCII (for README / terminal)

### Mermaid (renders on GitHub — save as `docs/architecture.mmd`)

```mermaid
flowchart LR
    subgraph Browser
        EXT[Extension]
        WEB[Web Remote<br/>:8090]
    end

    subgraph Host["host.py"]
        NM[Native Messaging<br/>stdio JSON]
        API[Action Handler]
        YT[yt-dlp download]
        CACHE[(cache/*.media)]
        FF[ffmpeg → MPEG-TS]
        RING[(Ring Buffer<br/>16 MB)]
        HTTP[HTTP :8765<br/>/stream.ts]
        SOAP[DLNA SOAP<br/>AVTransport/RenderingControl]
        CFG[config.json]
    end

    TV[(Samsung DLNA TV)]

    EXT -- "4-byte len + JSON" --> NM
    NM --> API
    API --> YT
    YT --> CACHE
    CACHE --> FF
    FF --> RING
    RING --> HTTP
    API --> SOAP
    CFG -.-> API
    HTTP -- "MPEG-TS" --> TV
    SOAP -- "UPnP" --> TV
    WEB -. "HTTP proxy" .-> HTTP

