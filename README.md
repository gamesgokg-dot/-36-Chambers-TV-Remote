# 🎬 36 Chambers TV Remote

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
git clone https://github.com/<you>/36-chambers-tv-remote.git
cd 36-chambers-tv-remote
pip install -r requirements.txt   # (none beyond stdlib; yt-dlp/ffmpeg are external)

python cast_tv.py
# → Remote Control ready at http://localhost:8090
