const $ = (id) => document.getElementById(id);
const seek = $("seek"), vol = $("vol");
let st = null, seeking = false, volDrag = false, volTimer = null;
let noticeText = "", noticeUntil = 0, lastQ = "";
let activeTab = null;
let queueData = { queue: [], index: -1 };
const titleSent = {};
const weakTitle = (t) => (t || "").trim().length < 4 || /^(play|watch later|add to queue|save|share|more|menu|loading\.\.\.|youtube)\b/i.test((t || "").trim());
let pickId = "";
const likedState = {};
let sb = null, sbFor = "", sbMisses = {};            // storyboard (preview frames) of the current video
const preloaded = new Set();

const send = async (m) => {                               // never hangs, never "succeeds" silently
  try {
    const r = await chrome.runtime.sendMessage(m);
    return r === undefined ? { error: "The extension did not answer - reload the extension (all files must be the same version)." } : r;
  } catch (e) {
    return { error: String((e && e.message) || e) };
  }
};
const host = (payload) => send({ action: "host", payload });
const fmt = (s) => {
  s = Math.max(0, Math.floor(s || 0));
  const h = Math.floor(s / 3600), m = Math.floor((s % 3600) / 60), c = s % 60;
  return (h ? h + ":" + String(m).padStart(2, "0") : m) + ":" + String(c).padStart(2, "0");
};
function notice(text, ms = 4000, err = false) {
  noticeText = text; noticeUntil = Date.now() + ms;
  $("info").textContent = text; $("info").classList.toggle("err", err);
}

// ---------- player ----------
function render(s) {
  st = s;
  const live = s && !s.error_connect && ["loading", "playing", "paused", "error", "ended"].includes(s.state);
  $("player").classList.toggle("idle", !live);
  const info = $("info");
  const showNotice = Date.now() < noticeUntil;

  showCache(s);
  if (s.tv_name) $("tvsum").textContent = `TV: ${s.tv_name}${s.tv_model ? " (" + s.tv_model + ")" : ""} - ${s.tv_summary || ""}`;
  if (live) loadStoryboard(s);
  if (!live) {
    seek.disabled = true; $("play").disabled = true;
    if (!showNotice) {
      info.textContent = s?.error_connect ? "Host error: " + s.error_connect : "Nothing is casting";
      info.classList.toggle("err", !!s?.error_connect);
    }
    return;
  }
  if (s.video_id) $("thumb").style.backgroundImage = `url(https://i.ytimg.com/vi/${s.video_id}/mqdefault.jpg)`;
  const qi = queueData.queue.find((q) => q.id === s.video_id);
  $("title").textContent = s.title || (qi && !weakTitle(qi.title) ? qi.title : "") || "Loading...";
  if (qi && s.title && s.title !== qi.title && (!qi.title || weakTitle(qi.title)) && !titleSent[qi.id]) {
    titleSent[qi.id] = 1;                                   // the host knows the real title: repair the queue entry
    send({ action: "queue_set_title", id: qi.id, title: s.title });
  }
  $("badge").textContent = { loading: "Buffering", playing: "Playing on TV", paused: "Paused",
                             error: "Error", ended: "Finished" }[s.state];

  if (!showNotice) {
    let t = "";
    if (s.state === "error") t = s.error;
    else if (s.state === "loading") t = s.stage ? `${s.stage} (${Math.round(s.stage_age || 0)} s)` : "Preparing stream...";
    else if (s.dl != null && s.dl < 1 && s.state !== "ended") t = `Caching video ${Math.round(s.dl * 100)}% - the timeline unlocks at 100%`;
    else if (s.next_state === "ready") t = `Next is ready: ${s.next_title || "next video"}`;
    else if (s.next_state === "downloading") t = "Preparing the next video...";
    info.textContent = t;
    info.classList.toggle("err", s.state === "error");
  }
  const hasDur = s.duration > 0;
  const cached = s.dl == null || s.dl >= 1;               // jumping needs the finished cache file
  seek.disabled = !hasDur || s.state === "error" || !cached;
  $("back").disabled = $("fwd").disabled = !cached;
  seek.title = cached ? "" : "Available when the video is fully cached";
  showCache(s);
  if (!seeking) {
    seek.max = hasDur ? Math.floor(s.duration) : 100;
    seek.value = Math.floor(s.position);
    $("cur").textContent = fmt(s.position);
  }
  $("dur").textContent = hasDur ? fmt(s.duration) : "--:--";
  $("play").disabled = !(s.state === "playing" || s.state === "paused");
  $("play").innerHTML = s.state === "paused" ? "&#9654;" : "&#10074;&#10074;";
  if (!volDrag && s.volume != null) vol.value = s.volume;
  $("vl").textContent = "Vol " + vol.value;
  $("mute").textContent = s.muted ? "Unmute" : "Mute";
}

// ---------- timeline preview (like YouTube's hover thumbnails) ----------
function tilePos(sb, t) {
  const per = sb.cols * sb.rows;
  const idx = Math.max(0, Math.floor(t / sb.tile));
  const sheet = Math.min(Math.floor(idx / per), sb.urls.length - 1);
  const k = idx % per;
  return { sheet, x: (k % sb.cols) * sb.w, y: Math.floor(k / sb.cols) * sb.h };
}

async function loadStoryboard(s) {
  if (!s.video_id || !(s.duration > 0) || sbFor === s.video_id) return;
  if ((sbMisses[s.video_id] || 0) >= 3) return;          // this video has no preview frames
  sbFor = s.video_id; sb = null;
  const r = await host({ action: "storyboard" });
  if (r && r.sb && r.video_id === s.video_id && r.sb.urls?.length) {
    sb = r.sb;
    preload(sb.urls[0]);
  } else {
    sbMisses[s.video_id] = (sbMisses[s.video_id] || 0) + 1;
    sbFor = "";                                           // try again on the next poll
  }
}

function preload(url) {
  if (url && !preloaded.has(url)) { preloaded.add(url); new Image().src = url; }
}

function showPreview(clientX) {
  const pv = $("pv");
  if (!sb || !st || !(st.duration > 0)) { pv.style.display = "none"; return; }
  const r = $("seekwrap").getBoundingClientRect();
  const frac = Math.min(1, Math.max(0, (clientX - r.left) / r.width));
  const t = frac * st.duration;
  const p = tilePos(sb, t);
  const img = $("pvimg");
  img.style.width = sb.w + "px"; img.style.height = sb.h + "px";
  img.style.backgroundImage = `url("${sb.urls[p.sheet]}")`;
  img.style.backgroundSize = `${sb.cols * sb.w}px ${sb.rows * sb.h}px`;
  img.style.backgroundPosition = `-${p.x}px -${p.y}px`;
  preload(sb.urls[Math.min(p.sheet + 1, sb.urls.length - 1)]);
  $("pvt").textContent = fmt(t);
  pv.style.display = "block";
  const w = sb.w + 4, vw = document.documentElement.clientWidth;
  pv.style.left = Math.max(4, Math.min(vw - w - 4, clientX - w / 2)) + "px";
  const top = r.top - (sb.h + 30);
  pv.style.top = (top >= 4 ? top : r.bottom + 8) + "px";
}
const hidePreview = () => { $("pv").style.display = "none"; };
$("seekwrap").addEventListener("mousemove", (e) => showPreview(e.clientX));
$("seekwrap").addEventListener("mouseleave", () => { if (!seeking) hidePreview(); });

function showCache(s) {
  if (s && s.cache_max) $("cachebar").textContent = `Video cache: ${Math.round(s.cache_mb)} of ${s.cache_max} MB (oldest videos are deleted automatically)`;
}

async function poll() {
  const [r, q] = await Promise.all([host({ action: "status" }), send({ action: "queue_get" })]);
  render(r && !r.error ? r : { error_connect: r?.error || "no response" });
  if (q && !q.error) renderQueue(q);
  refreshLike();
}

// ---------- TV: recognition and codec settings ----------
function showTv(i) {
  if (!i || i.error) { $("tvmsg").textContent = (i && i.error) || "No answer from the host."; return; }
  $("tvline").textContent = `${i.manufacturer || ""} ${i.model || ""} at ${i.ip}` +
    (i.year ? ` (${i.year}${i.inches ? ", " + i.inches + '"' : ""})` : "") +
    ` - ${i.summary}. Profile: ${i.profile.pn || "n/a"} / ${i.profile.mime}` +
    (i.formats_listed ? `; the TV lists ${i.formats_listed} formats.` : "; the TV did not list its formats.");
  $("tvnotes").textContent = (i.notes || []).join(" ");
  $("tvq").value = String((i.overrides && i.overrides.max_height) || 0);
  $("tvaud").value = (i.overrides && i.overrides.audio_target) || "";
  $("tvforce").checked = !!(i.overrides && i.overrides.force_transcode);
}
$("tvbox").addEventListener("toggle", async () => { if ($("tvbox").open) showTv(await host({ action: "tv_info" })); });

function renderTvList(r) {
  const box = $("tvlist");
  box.textContent = "";
  if (!r || r.error) { $("tvscanmsg").textContent = (r && r.error) || "No answer."; return; }
  $("tvscanmsg").textContent = r.tvs.length ? `${r.tvs.length} found` : "none found - try typing the IP below";
  for (const t of r.tvs) {
    const row = document.createElement("div"); row.className = "tvrow";
    const info = document.createElement("span");
    info.textContent = `${t.name || t.model} (${t.model || "?"}) - ${t.ip}`;
    const sm = document.createElement("small"); sm.textContent = `${t.manufacturer} - ${t.summary}`;
    info.appendChild(sm);
    const b = document.createElement("button");
    b.textContent = t.selected ? "In use \u2713" : "Use this TV"; b.disabled = t.selected;
    b.addEventListener("click", async () => {
      b.disabled = true; $("tvmsg").textContent = "";
      const i = await host({ action: "tv_select", udn: t.udn, ip: t.ip });
      showTv(i);
      renderTvList(await host({ action: "tv_scan" }).then((x) => x && !x.error ? x : r));
    });
    row.append(info, b);
    box.appendChild(row);
  }
}
$("tvscan").addEventListener("click", async () => {
  $("tvscan").disabled = true; $("tvscanmsg").textContent = "searching (about 4 s)..."; $("tvmsg").textContent = "";
  const r = await host({ action: "tv_scan" });
  $("tvscan").disabled = false;
  renderTvList(r);
  if (r && r.current) showTv(r.current);
});
$("tvipbtn").addEventListener("click", async () => {
  $("tvmsg").textContent = "connecting...";
  const i = await host({ action: "tv_set_ip", ip: $("tvip").value });
  if (i && !i.error) { $("tvmsg").textContent = ""; showTv(i); } else $("tvmsg").textContent = (i && i.error) || "No answer.";
});
$("tvapply").addEventListener("click", async () => {
  $("tvmsg").textContent = "";
  const i = await host({ action: "tv_override", values: {
    max_height: Number($("tvq").value), audio_target: $("tvaud").value, force_transcode: $("tvforce").checked } });
  if (i && !i.error) { showTv(i); $("tvmsg").style.color = "#9aa"; $("tvmsg").textContent = "Saved. Applies to the next video."; }
  else { $("tvmsg").style.color = ""; $("tvmsg").textContent = (i && i.error) || "No answer."; }
});

// ---------- YouTube account: like + playlists ----------
function tabVideoId() {
  try {
    const u = new URL(activeTab.url);
    if (u.hostname === "youtu.be") return u.pathname.slice(1, 12);
    if (/youtube\.com$/.test(u.hostname)) return u.searchParams.get("v") || (u.pathname.match(/^\/(?:shorts|live)\/([\w-]{11})/) || [])[1] || "";
  } catch (e) { /* no tab url */ }
  return "";
}
function target() {                                       // the video playing on the TV, else the open tab's video
  if (st && st.video_id && ["loading", "playing", "paused", "ended"].includes(st.state)) return { id: st.video_id, title: st.title };
  const id = tabVideoId();
  return { id, title: id ? cleanTitle(activeTab.title) : "" };
}
async function refreshLike() {
  const t = target();
  $("like").disabled = $("plbtn").disabled = !t.id;
  if (t.id && likedState[t.id] === undefined) {
    likedState[t.id] = false;
    const r = await send({ action: "yt_liked_get", id: t.id });
    likedState[t.id] = !!(r && !r.error && r.liked);
  }
  const on = !!(t.id && likedState[t.id]);
  $("like").textContent = on ? "Liked \u2713" : "Like";
  $("like").classList.toggle("on", on);
}
$("like").addEventListener("click", async () => {
  const t = target();
  if (!t.id) return;
  $("like").disabled = true;
  const want = !likedState[t.id];
  $("likemsg").textContent = ""; $("likemsg").className = "";
  const r = await send({ action: "yt_like", id: t.id, like: want });
  if (r?.error) $("likemsg").textContent = r.error;
  else {
    likedState[t.id] = want;
    $("likemsg").className = r.confirmed ? "" : "note";
    $("likemsg").textContent = r.confirmed ? "" : "Sent to YouTube - the extra check is unavailable (" + (r.note || "no reason") + "). Reload the YouTube page to see the thumb change.";
  }
  $("like").disabled = false;
  refreshLike();
});

async function openPicker(id, title) {
  pickId = id;
  $("plp").style.display = "block";
  $("pltitle").textContent = "Add to playlist: " + (title || id);
  $("pllist").textContent = "Loading your playlists...";
  $("plmsg").textContent = "";
  const r = await send({ action: "yt_playlists", id });
  if (pickId !== id) return;
  $("pllist").textContent = "";
  $("plmsg").className = "";
  if (r?.error) { $("plmsg").textContent = r.error; return; }
  if (r.note) { $("plmsg").className = "note"; $("plmsg").textContent = r.note; }
  for (const p of r.playlists) {
    const label = document.createElement("label");
    const cb = document.createElement("input"); cb.type = "checkbox"; cb.checked = p.has;
    cb.indeterminate = !p.has && p.some;
    const name = document.createElement("span"); name.textContent = p.title; name.title = p.title;
    const pv = document.createElement("span"); pv.className = "pv"; pv.textContent = p.privacy.replace("PRIVACY_", "").toLowerCase();
    cb.addEventListener("change", async () => {
      cb.disabled = true; $("plmsg").textContent = "";
      const res = await send({ action: "yt_playlist_toggle", playlistId: p.id, id, add: cb.checked });
      if (res?.error) { cb.checked = !cb.checked; $("plmsg").textContent = res.error; }
      cb.disabled = false;
    });
    label.append(cb, name, pv);
    $("pllist").appendChild(label);
  }
}
$("pltest").addEventListener("click", async () => {
  const box = $("pldebug");
  box.style.display = "block"; box.value = "Testing...";
  const t = target();
  const r = await send({ action: "yt_debug", id: t.id });
  box.value = r?.report || r?.error || "No report.";
  box.select();
});
$("plbtn").addEventListener("click", () => { const t = target(); if (t.id) openPicker(t.id, t.title); });
$("plclose").addEventListener("click", () => { $("plp").style.display = "none"; pickId = ""; });
async function createList(scope) {
  const r = await send({ action: "yt_playlist_create", title: $("plname").value, scope, id: pickId });
  if (r?.error) { $("plmsg").textContent = r.error; return; }
  $("plname").value = "";
  notice(`Playlist created with ${r.count} video${r.count === 1 ? "" : "s"}.`, 5000);
  openPicker(pickId, $("pltitle").textContent.replace("Add to playlist: ", ""));
}
$("plnew1").addEventListener("click", () => createList("one"));
$("plnewq").addEventListener("click", () => createList("queue"));

seek.addEventListener("input", () => {
  seeking = true; $("cur").textContent = fmt(seek.value);
  const r = $("seekwrap").getBoundingClientRect();        // preview follows the handle while dragging
  showPreview(r.left + (Number(seek.value) / Math.max(1, Number(seek.max))) * r.width);
});
seek.addEventListener("change", async () => {
  const r = await host({ action: "seek", t: Number(seek.value) });
  if (r?.error) notice(r.error, 5000, true);
  seeking = false; hidePreview(); poll();
});
const jump = async (d) => {
  if (!st) return;
  const r = await host({ action: "seek", t: Math.max(0, st.position + d) });
  if (r?.error) notice(r.error, 5000, true);
  poll();
};
$("back").addEventListener("click", () => jump(-10));
$("fwd").addEventListener("click", () => jump(10));
$("play").addEventListener("click", async () => { await host({ action: "pause" }); poll(); });
$("stop").addEventListener("click", async () => { await send({ action: "stop_cast" }); poll(); });
vol.addEventListener("input", () => {
  volDrag = true; $("vl").textContent = "Vol " + vol.value;
  clearTimeout(volTimer);
  volTimer = setTimeout(async () => {
    await host({ action: "volume", v: Number(vol.value) });
    setTimeout(() => (volDrag = false), 800);
  }, 150);
});
$("mute").addEventListener("click", async () => { await host({ action: "mute" }); poll(); });

// ---------- queue ----------
function renderQueue(q) {
  queueData = q;
  const key = JSON.stringify(q);
  if (key === lastQ) return;
  lastQ = key;
  $("qcount").textContent = q.queue.length;
  $("repeat").checked = !!q.repeat;
  const list = $("qlist");
  list.textContent = "";
  if (!q.queue.length) {
    const d = document.createElement("div");
    d.className = "empty";
    d.textContent = "The queue is empty. Use the buttons below, right-click any video link, " +
                    "or press the +TV button that appears on YouTube thumbnails.";
    list.appendChild(d);
    return;
  }
  q.queue.forEach((it, i) => {
    const row = document.createElement("div");
    row.className = "q" + (i === q.index ? " cur" : "");
    const n = document.createElement("span"); n.className = "n"; n.textContent = i === q.index ? "\u25B6" : i + 1;
    const tt = document.createElement("span"); tt.className = "tt"; tt.textContent = it.title || it.id; tt.title = it.title || it.id;
    const b = document.createElement("span"); b.className = "b";
    const mk = (label, fn, tip) => {
      const x = document.createElement("button");
      x.textContent = label; x.title = tip;
      x.addEventListener("click", async (e) => { e.stopPropagation(); await fn(); lastQ = ""; poll(); });
      return x;
    };
    b.append(mk("+", () => openPicker(it.id, it.title), "Add to a YouTube playlist"),
             mk("\u25B2", () => send({ action: "queue_move", index: i, dir: -1 }), "Move up"),
             mk("\u25BC", () => send({ action: "queue_move", index: i, dir: 1 }), "Move down"),
             mk("\u00D7", () => send({ action: "queue_remove", index: i }), "Remove"));
    row.append(n, tt, b);
    row.addEventListener("click", async () => {
      notice("Starting: " + (it.title || it.id), 3000);
      const r = await send({ action: "queue_play", index: i });
      if (r?.error) notice(r.error, 5000, true);
      lastQ = ""; poll();
    });
    list.appendChild(row);
  });
  const cur = list.querySelector(".cur");
  if (cur) cur.scrollIntoView({ block: "nearest" });
}

$("prev").addEventListener("click", async () => {
  const r = await send({ action: "queue_prev" }); if (r?.error) notice(r.error, 3000, true); lastQ = ""; poll();
});
$("next").addEventListener("click", async () => {
  const r = await send({ action: "queue_next" }); if (r?.error) notice(r.error, 3000, true); lastQ = ""; poll();
});
$("clear").addEventListener("click", async () => { await send({ action: "queue_clear" }); lastQ = ""; poll(); });
$("repeat").addEventListener("change", () => send({ action: "queue_repeat", value: $("repeat").checked }));

// ---------- actions for the current tab ----------
const isYT = (u) => /^https?:\/\/(www\.|m\.|music\.)?(youtube\.com|youtu\.be)\//.test(u || "");
const cleanTitle = (t) => (t || "").replace(/^\(\d+\)\s*/, "").replace(/ - YouTube( Music)?$/, "");

$("cast").addEventListener("click", async () => {
  if (!isYT(activeTab?.url)) return notice("Open a YouTube video tab first.", 4000, true);
  let start = 0;
  try { start = parseInt(new URL(activeTab.url).searchParams.get("t"), 10) || 0; } catch {}
  $("cast").disabled = true;
  const r = await send({ action: "queue_playnow", url: activeTab.url, start, title: cleanTitle(activeTab.title) });
  $("cast").disabled = false;
  if (r?.error) notice(r.error, 6000, true);
  lastQ = ""; poll();
});

$("add").addEventListener("click", async () => {
  if (!isYT(activeTab?.url)) return notice("Open a YouTube video tab first.", 4000, true);
  const r = await send({ action: "queue_add", items: [{ url: activeTab.url, title: cleanTitle(activeTab.title) }] });
  if (r?.error) notice(r.error, 5000, true);
  else notice(r.added ? `Added. ${r.total} in queue.` : "Already in the queue (or not a video page).");
  lastQ = ""; poll();
});

$("addpl").addEventListener("click", async () => {
  notice("Reading playlist...", 60000);
  $("addpl").disabled = true;
  const r = await send({ action: "queue_add_playlist", url: activeTab.url });
  $("addpl").disabled = false;
  if (r?.error) notice("Playlist error: " + r.error, 7000, true);
  else notice(`Playlist "${r.playlist || ""}": added ${r.added} of ${r.found} videos. ${r.total} in queue.`, 6000);
  lastQ = ""; poll();
});

(async () => {
  [activeTab] = await chrome.tabs.query({ active: true, currentWindow: true });
  try {
    if (isYT(activeTab?.url) && new URL(activeTab.url).searchParams.get("list")) $("addpl").style.display = "block";
  } catch {}
  poll();
  setInterval(poll, 1000);
})();
