const HOST = "com.samsung.tv_caster";
let port = null;
let nextId = 1;
const pending = new Map();

// ---------- native host connection ----------
function callHost(msg, timeoutMs = 130000) {
  return new Promise((resolve) => {
    let timer;
    const finish = (r) => { clearTimeout(timer); resolve(r); };
    try {
      if (!port) {
        port = chrome.runtime.connectNative(HOST);
        port.onMessage.addListener((r) => {
          if (r.event) { onHostEvent(r); return; }
          const done = pending.get(r.id);
          if (done) { pending.delete(r.id); done(r); }
        });
        port.onDisconnect.addListener(() => {
          const err = chrome.runtime.lastError?.message || "Host disconnected";
          port = null;
          for (const done of pending.values()) done({ error: err });
          pending.clear();
        });
      }
      const id = nextId++;
      pending.set(id, finish);
      timer = setTimeout(() => { pending.delete(id); resolve({ error: "Host timeout" }); }, timeoutMs);
      port.postMessage({ ...msg, id });
    } catch (e) {
      finish({ error: String(e) });
    }
  });
}

// ---------- cookies: Brave -> host (cookies.txt) ----------
async function collectCookies() {
  const [yt, g] = await Promise.all([
    chrome.cookies.getAll({ domain: "youtube.com" }),
    chrome.cookies.getAll({ domain: "google.com" })
  ]);
  return [...yt, ...g].map((c) => ({
    domain: c.domain, name: c.name, value: c.value, path: c.path,
    secure: c.secure, httpOnly: c.httpOnly, session: c.session,
    expirationDate: c.expirationDate
  }));
}

let lastSync = 0;
async function syncCookies() {
  const cookies = await collectCookies();
  if (!cookies.length) return { error: "No YouTube cookies in Brave - log in to YouTube first." };
  const r = await callHost({ action: "save_cookies", cookies });
  if (!r.error) lastSync = Date.now();
  return r;
}

let cookieTimer = null;
chrome.cookies.onChanged.addListener(({ cookie }) => {
  const d = cookie.domain.replace(/^\./, "");
  if (!/(^|\.)(youtube|google)\.com$/.test(d)) return;
  clearTimeout(cookieTimer);
  cookieTimer = setTimeout(syncCookies, 3000);
});
chrome.tabs.onUpdated.addListener((tabId, info, tab) => {
  if (info.status !== "complete") return;
  if (/^https:\/\/(www\.|m\.)?youtube\.com\//.test(tab.url || "")) chrome.storage.local.set({ lastYt: Date.now() });
  if (/^https:\/\/(www\.|m\.)?youtube\.com\/watch/.test(tab.url || "")) syncCookies();
});
chrome.alarms.onAlarm.addListener((a) => {
  if (a.name === "cookie-sync") syncCookies();
  if (a.name === "hidden-close") closeHidden();
});

// ---------- queue (stored in chrome.storage.local) ----------
const DEFAULT_Q = { queue: [], index: -1, repeat: false };
const getQ = () => chrome.storage.local.get(DEFAULT_Q);
const setQ = (p) => chrome.storage.local.set(p);

let lastTitleFix = 0;
let chain = Promise.resolve();
function locked(fn) {                       // serialise queue changes
  const p = chain.then(fn);
  chain = p.catch(() => {});
  return p;
}

function parseVideo(url) {
  try {
    const u = new URL(url, "https://www.youtube.com");
    const h = u.hostname.replace(/^www\.|^m\.|^music\./, "");
    let id = "";
    if (h === "youtu.be") id = u.pathname.slice(1).split("/")[0];
    else if (h === "youtube.com") {
      if (u.pathname === "/watch") id = u.searchParams.get("v") || "";
      else {
        const m = u.pathname.match(/^\/(shorts|live|embed)\/([\w-]{11})/);
        if (m) id = m[2];
      }
    }
    if (!/^[\w-]{11}$/.test(id)) return null;
    return { id, url: "https://www.youtube.com/watch?v=" + id };
  } catch { return null; }
}

function isWeakTitle(t) {                      // button labels etc. that are not a video title
  t = (t || "").trim();
  return t.length < 4 || /^(play|watch later|add to queue|save|share|more|menu|loading\.\.\.|youtube)\b/i.test(t);
}

async function fetchTitle(id) {
  try {
    const r = await fetch("https://www.youtube.com/oembed?format=json&url=" +
      encodeURIComponent("https://www.youtube.com/watch?v=" + id));
    return r.ok ? ((await r.json()).title || "") : "";
  } catch { return ""; }
}

async function fillTitles() {
  const { queue } = await getQ();
  for (const it of queue.filter((i) => !i.title || isWeakTitle(i.title))) {
    const t = await fetchTitle(it.id);
    if (!t) continue;
    await locked(async () => {
      const s = await getQ();
      const x = s.queue.find((q) => q.id === it.id);
      if (x) { x.title = t; await setQ({ queue: s.queue }); }
    });
  }
}

async function syncNext() {                 // host prepares the next queue item while this one plays
  try {
    const s = await getQ();
    let n = s.index + 1;
    if (s.index < 0 || !s.queue.length) n = -1;
    else if (n >= s.queue.length) n = s.repeat ? 0 : -1;
    callHost({ action: "next", url: n >= 0 && s.queue[n] ? s.queue[n].url : "" }, 20000);
  } catch (e) { /* host not running */ }
}

function flashBadge(text) {
  chrome.action.setBadgeBackgroundColor({ color: "#1f8f4a" });
  chrome.action.setBadgeText({ text });
  setTimeout(() => chrome.action.setBadgeText({ text: "" }), 2500);
}

function queueAdd(items) {
  return locked(async () => {
    const s = await getQ();
    let added = 0;
    for (const it of items || []) {
      const v = parseVideo(it.url);
      if (!v || s.queue.some((q) => q.id === v.id)) continue;
      const raw = (it.title || "").trim().slice(0, 200);
      s.queue.push({ id: v.id, url: v.url, title: isWeakTitle(raw) ? "" : raw });   // "" -> looked up via oEmbed
      added++;
    }
    await setQ({ queue: s.queue });
    return { added, total: s.queue.length };
  }).then((r) => { if (r.added) flashBadge("+" + r.added); fillTitles(); syncNext(); return r; });
}

async function startPlayback(url, start = 0) {
  await ensureFreshCookies();                       // only does something when no YouTube tab is open for hours
  if (Date.now() - lastSync > 5 * 60 * 1000) await syncCookies(); else syncCookies();
  const r = await callHost({ action: "start", url, start });
  chrome.alarms.create("cookie-sync", { periodInMinutes: 5 });
  if (!r.error) syncNext();
  return r.error ? { error: r.error } : { ok: true };
}

function playIndex(i, start = 0) {
  return locked(async () => {
    const s = await getQ();
    const it = s.queue[i];
    if (!it) return { error: "No such item in the queue" };
    await setQ({ index: i });
    return startPlayback(it.url, start);
  });
}

function playNow(url, start, title) {
  return locked(async () => {
    const v = parseVideo(url);
    if (!v) return { error: "Not a YouTube video link" };
    const s = await getQ();
    let j = s.queue.findIndex((q) => q.id === v.id);
    if (j < 0) {
      j = s.index >= 0 ? s.index + 1 : 0;
      s.queue.splice(j, 0, { id: v.id, url: v.url, title: (title || "").trim().slice(0, 200) });
    }
    await setQ({ queue: s.queue, index: j });
    fillTitles();
    return startPlayback(v.url, start || 0);
  });
}

async function step(dir) {
  const s = await getQ();
  if (!s.queue.length) return { error: "Queue is empty" };
  let n = s.index + dir;
  if (dir > 0 && n >= s.queue.length) { if (s.repeat) n = 0; else return { error: "End of queue" }; }
  if (n < 0) n = Math.max(0, s.index);               // "previous" on the first item restarts it
  return playIndex(n);
}

async function advance(ev) {                          // video finished on the TV
  const s = await getQ();
  if (s.index < 0 || !s.queue[s.index] || (ev.url && s.queue[s.index].url !== ev.url)) return;
  let n = s.index + 1;
  if (n >= s.queue.length) { if (s.repeat && s.queue.length) n = 0; else return; }
  playIndex(n);
}

async function adopt(ev) {                    // the host already switched to the next video without a gap
  await locked(async () => {
    const s = await getQ();
    let j = s.queue.findIndex((q, i) => q.url === ev.url && i > s.index);
    if (j < 0) j = s.queue.findIndex((q) => q.url === ev.url);
    if (j >= 0) await setQ({ index: j });
  });
  syncNext();
}

function onHostEvent(ev) {
  if (ev.event === "ended") advance(ev);
  else if (ev.event === "advanced") adopt(ev);
}

async function addPlaylist(url) {
  const r = await callHost({ action: "expand", url, limit: 150 });
  if (r.error) return { error: r.error };
  const res = await queueAdd((r.entries || []).map((e) => ({ url: e.url, title: e.title })));
  return { ...res, playlist: r.title, found: (r.entries || []).length };
}

function queueRemove(i) {
  return locked(async () => {
    const s = await getQ();
    if (i < 0 || i >= s.queue.length) return { ok: true };
    const [removed] = s.queue.splice(i, 1);
    let idx = s.index;
    if (i < idx) idx--; else if (i === idx) idx = i - 1;   // current keeps playing; "next" continues after it
    await setQ({ queue: s.queue, index: idx });
    uncache([removed.id]);                                  // free the disk space of this video
    return { ok: true };
  }).then((r) => { syncNext(); return r; });
}

function uncache(ids) {                                     // tell the host to delete cached videos
  if (ids && ids.length) callHost({ action: "uncache", ids }, 20000);
}

function queueClear() {
  return locked(async () => {
    const s = await getQ();
    await setQ({ queue: [], index: -1 });
    uncache(s.queue.map((q) => q.id));
    return { ok: true };
  }).then((r) => { syncNext(); return r; });
}

function queueMove(i, dir) {
  return locked(async () => {
    const s = await getQ();
    const j = i + dir;
    if (i < 0 || j < 0 || i >= s.queue.length || j >= s.queue.length) return { ok: true };
    [s.queue[i], s.queue[j]] = [s.queue[j], s.queue[i]];
    let idx = s.index;
    if (idx === i) idx = j; else if (idx === j) idx = i;
    await setQ({ queue: s.queue, index: idx });
    return { ok: true };
  }).then((r) => { syncNext(); return r; });
}

// ---------- YouTube account: like + playlists (uses your signed-in YouTube tab) ----------
// Runs inside a youtube.com tab, exactly like the site's own scripts: same cookies, same headers.
async function pageApi(endpoint, body) {
  try {
    const cfg = window.ytcfg;
    if (!cfg || !cfg.get) return { error: "This YouTube tab is not ready - reload it and try again." };
    const origin = location.origin;
    const ck = {};
    for (const part of document.cookie.split(/;\s*/)) {
      const i = part.indexOf("=");
      if (i > 0) ck[part.slice(0, i)] = part.slice(i + 1);
    }
    const sha1 = async (s) => [...new Uint8Array(await crypto.subtle.digest("SHA-1", new TextEncoder().encode(s)))]
      .map((b) => b.toString(16).padStart(2, "0")).join("");
    const ts = Math.floor(Date.now() / 1000);
    const auth = [];                                    // one hash per login cookie, like the site does
    for (const [name, label] of [["SAPISID", "SAPISIDHASH"], ["__Secure-1PAPISID", "SAPISID1PHASH"], ["__Secure-3PAPISID", "SAPISID3PHASH"]]) {
      if (ck[name]) auth.push(`${label} ${ts}_${await sha1(`${ts} ${ck[name]} ${origin}`)}`);
    }
    if (!auth.length) return { error: "No YouTube login cookie is visible in this tab (SAPISID). Are you logged in?" };
    const headers = {
      "Content-Type": "application/json", Authorization: auth.join(" "), "X-Origin": origin,
      "X-Goog-AuthUser": String(cfg.get("SESSION_INDEX") ?? 0), "X-Youtube-Bootstrap-Logged-In": "true",
      "X-Youtube-Client-Name": String(cfg.get("INNERTUBE_CONTEXT_CLIENT_NAME") ?? 1),
      "X-Youtube-Client-Version": String(cfg.get("INNERTUBE_CONTEXT_CLIENT_VERSION") ?? "")
    };
    if (cfg.get("VISITOR_DATA")) headers["X-Goog-Visitor-Id"] = cfg.get("VISITOR_DATA");
    if (cfg.get("DELEGATED_SESSION_ID")) headers["X-Goog-PageId"] = cfg.get("DELEGATED_SESSION_ID");
    const key = cfg.get("INNERTUBE_API_KEY");
    const ac = new AbortController();
    const timer = setTimeout(() => ac.abort(), 20000);
    let r;
    try {
      r = await fetch(`/youtubei/v1/${endpoint}?prettyPrint=false` + (key ? `&key=${key}` : ""), {
        method: "POST", credentials: "include", headers, signal: ac.signal,
        body: JSON.stringify({ context: cfg.get("INNERTUBE_CONTEXT"), ...body })
      });
    } finally { clearTimeout(timer); }
    const text = await r.text();
    let json = null;
    try { json = JSON.parse(text); } catch (e) { /* not JSON */ }
    return { status: r.status, json, text: json ? "" : text.slice(0, 300) };
  } catch (e) {
    return { error: e && e.name === "AbortError" ? "YouTube did not answer within 20 s." : String(e) };
  }
}

function pageDebug() {                                 // runs in the YouTube tab: names only, no secrets
  const cfg = window.ytcfg;
  const names = document.cookie.split(/;\s*/).map((c) => c.split("=")[0]);
  const has = !!(cfg && cfg.get);
  return {
    url: location.href, ytcfg: has, loggedIn: has ? cfg.get("LOGGED_IN") : null,
    clientVersion: has ? cfg.get("INNERTUBE_CONTEXT_CLIENT_VERSION") : null,
    sessionIndex: has ? cfg.get("SESSION_INDEX") : null, brandAccount: has ? !!cfg.get("DELEGATED_SESSION_ID") : null,
    cookiesSeen: ["SAPISID", "__Secure-1PAPISID", "__Secure-3PAPISID", "LOGIN_INFO", "SID"].filter((n) => names.includes(n))
  };
}

let YT_TIMEOUT_MS = 30000;

// ---------- a hidden YouTube page when no YouTube tab is open ----------
// Like/playlist calls and cookie refreshing need a real youtube.com page. When none is open the extension
// opens one in a MINIMIZED window (not focused), uses it, and closes it again a few seconds later.
let HIDDEN_CLOSE_MS = 40000;
let HIDDEN_SETTLE_MS = 7000;                 // time the page needs to refresh YouTube's login cookies
let HIDDEN_READY_TRIES = 60;                // x 0.5 s: how long to wait for the page to become usable
const COOKIE_REFRESH_HOURS = 3;              // refresh cookies this often when no YouTube tab is open
let hidden = null;                           // { tabId, windowId, ownWindow }
let hiddenTimer = null;

const sleep = (ms) => new Promise((res) => setTimeout(res, ms));

async function ytReady(tabId) {
  try {
    const [r] = await chrome.scripting.executeScript({ target: { tabId }, world: "MAIN",
      func: () => !!(window.ytcfg && window.ytcfg.get && window.ytcfg.get("INNERTUBE_CONTEXT")) });
    return !!(r && r.result);
  } catch (e) { return false; }
}

async function openHidden() {
  if (hidden) {                                              // reuse the one we opened a moment ago
    try { await chrome.tabs.get(hidden.tabId); clearTimeout(hiddenTimer); return hidden.tabId; } catch (e) { hidden = null; }
  }
  let tabId, windowId, ownWindow = false;
  try {
    const w = await chrome.windows.create({ url: "https://www.youtube.com/", state: "minimized", focused: false });
    if (w && w.tabs && w.tabs[0]) { tabId = w.tabs[0].id; windowId = w.id; ownWindow = true; }
  } catch (e) { /* fall back to a background tab */ }
  if (tabId === undefined) {
    const t = await chrome.tabs.create({ url: "https://www.youtube.com/", active: false });
    tabId = t.id; windowId = t.windowId;
  }
  hidden = { tabId, windowId, ownWindow };
  for (let i = 0; i < HIDDEN_READY_TRIES; i++) {             // wait (max ~30 s) until the page is usable
    if (await ytReady(tabId)) return tabId;
    await sleep(500);
  }
  closeHidden();
  return null;
}

async function closeHidden() {
  const h = hidden;
  hidden = null;
  clearTimeout(hiddenTimer);
  if (!h) return;
  try {
    if (h.ownWindow) await chrome.windows.remove(h.windowId); else await chrome.tabs.remove(h.tabId);
  } catch (e) { /* already closed */ }
}

function scheduleCloseHidden(ms = HIDDEN_CLOSE_MS) {
  clearTimeout(hiddenTimer);
  hiddenTimer = setTimeout(closeHidden, ms);
  chrome.alarms.create("hidden-close", { delayInMinutes: 1.5 });   // in case the worker is stopped before the timer fires
}

async function ensureFreshCookies() {
  // YouTube renews its login cookies only while one of its pages is open. With none open for hours,
  // yt-dlp can hit "Sign in to confirm you're not a bot" - so visit YouTube in the background first.
  const open = await chrome.tabs.query({ url: ["https://www.youtube.com/*"] });
  if (open.length) return;
  const s = await chrome.storage.local.get({ lastYt: 0 });
  if (Date.now() - s.lastYt < COOKIE_REFRESH_HOURS * 3600 * 1000) return;
  const tabId = await openHidden();
  if (tabId === null) return;
  await sleep(HIDDEN_SETTLE_MS);
  await syncCookies();
  await chrome.storage.local.set({ lastYt: Date.now() });
  scheduleCloseHidden(1500);
}

async function findYtTab(open = true) {
  const act = await chrome.tabs.query({ active: true, currentWindow: true });
  if (act[0] && /^https:\/\/www\.youtube\.com\//.test(act[0].url || "")) return act[0].id;
  const tabs = await chrome.tabs.query({ url: ["https://www.youtube.com/*"] });
  if (tabs.length) return tabs[0].id;
  return open ? await openHidden() : null;
}

async function runInTab(func, args) {
  const tabId = await findYtTab();
  if (!tabId) return { error: "Could not open YouTube in the background - open any YouTube page and try again." };
  let timer;
  try {
    const timeout = new Promise((res) => { timer = setTimeout(() => res({ timedOut: true }), YT_TIMEOUT_MS); });
    const res = await Promise.race([chrome.scripting.executeScript({ target: { tabId }, world: "MAIN", func, args }), timeout]);
    if (res && res.timedOut) return { error: "The YouTube tab did not answer in time - reload it and try again." };
    const r = res && res[0] && res[0].result;
    if (hidden && hidden.tabId === tabId) scheduleCloseHidden();
    if (r === undefined || r === null) return { error: "No answer from the YouTube tab - reload it and try again." };
    return { ok: true, result: r, tabId };
  } catch (e) {
    return { error: "Cannot reach the YouTube tab: " + (e.message || e) };
  } finally { clearTimeout(timer); }
}

async function yt(endpoint, body) {
  const t = await runInTab(pageApi, [endpoint, body]);
  if (t.error) return t;
  const r = t.result;
  if (r.error) return { error: r.error };
  if (r.status !== 200) {
    const m = r.json && r.json.error && r.json.error.message;
    return { error: `YouTube answered ${r.status}` + (m ? ": " + m : r.text ? ": " + r.text : "") };
  }
  return { ok: true, json: r.json };
}

function shape(v, d = 0) {                              // short outline of a reply, for diagnostics
  if (v === null || typeof v !== "object") return typeof v === "string" ? JSON.stringify(v.slice(0, 24)) : String(v);
  if (Array.isArray(v)) return d > 5 ? "[...]" : `[${v.length}x ` + (v.length ? shape(v[0], d + 1) : "") + "]";
  if (d > 5) return "{...}";
  return "{" + Object.keys(v).slice(0, 14).map((k) => k + ":" + shape(v[k], d + 1)).join(", ") + "}";
}

// ----- like -----
function findLikeStatus(node, depth = 0) {
  if (!node || typeof node !== "object" || depth > 40) return null;
  if (typeof node.likeStatus === "string") return node.likeStatus;
  for (const k of Object.keys(node)) {
    const r = findLikeStatus(node[k], depth + 1);
    if (r) return r;
  }
  return null;
}

function findLikeToggle(node, depth = 0, inLike = false) {   // weaker signal: the like button's on/off state
  if (!node || typeof node !== "object" || depth > 40) return null;
  if (inLike && typeof node.isToggled === "boolean") return node.isToggled ? "LIKE" : "INDIFFERENT";
  for (const k of Object.keys(node)) {
    const r = findLikeToggle(node[k], depth + 1, inLike || /^likeButton/i.test(k));
    if (r) return r;
  }
  return null;
}

function likeKeys(node, out = new Set(), depth = 0) {     // names of reply fields mentioning "like" (diagnostics)
  if (!node || typeof node !== "object" || depth > 30 || out.size > 24) return out;
  for (const k of Object.keys(node)) {
    if (/like/i.test(k)) out.add(k + (typeof node[k] === "object" ? "{}" : "=" + String(node[k]).slice(0, 12)));
    likeKeys(node[k], out, depth + 1);
  }
  return out;
}

async function ytLikeStatus(id) {                       // what YouTube itself says: LIKE / INDIFFERENT / DISLIKE
  const r = await yt("next", { videoId: id, racyCheckOk: true, contentCheckOk: true });
  if (r.error) return { error: r.error };
  const strong = findLikeStatus(r.json);
  if (strong) return { status: strong, strong: true };
  return { status: findLikeToggle(r.json), strong: false, json: r.json };
}

async function ytLiked(id) {
  const local = !!(await chrome.storage.local.get({ liked: {} })).liked[id];
  const r = await ytLikeStatus(id);
  if (r.error || !r.status) return { liked: local, source: "local" };
  return { liked: r.status === "LIKE", source: "youtube" };
}

async function ytLike(id, like) {
  if (!/^[\w-]{11}$/.test(id || "")) return { error: "Not a video id" };
  const r = await yt(like ? "like/like" : "like/removelike", { target: { videoId: id } });
  if (r.error) return r;
  await new Promise((res) => setTimeout(res, 700));
  const v = await ytLikeStatus(id);                     // check that YouTube really changed it
  const want = like ? "LIKE" : "INDIFFERENT";
  if (!v.error && v.strong && v.status !== want && !(like === false && v.status === "DISLIKE")) {
    return { error: `YouTube did not confirm the change (it still reports "${v.status}"). Try again, or press the button on youtube.com once.` };
  }
  const s = await chrome.storage.local.get({ liked: {} });
  if (like) s.liked[id] = 1; else delete s.liked[id];
  const keys = Object.keys(s.liked);
  if (keys.length > 3000) keys.slice(0, keys.length - 3000).forEach((k) => delete s.liked[k]);
  await chrome.storage.local.set({ liked: s.liked });
  const confirmed = !v.error && !!v.status && v.status === want;
  const note = confirmed ? "" : v.error ? "check failed: " + v.error
    : v.status ? "YouTube's answer was not clear" : "the reply has no like information";
  return { ok: true, liked: !!like, confirmed, note };
}

// ----- playlists -----
function titleText(t) {
  if (!t) return "";
  if (typeof t === "string") return t;
  return t.simpleText || t.content || (t.runs || []).map((r) => r.text).join("") || "";
}

function collectPlaylists(node, out) {                  // classic layout of the "save to playlist" reply
  if (!node || typeof node !== "object") return;
  if (Array.isArray(node)) { node.forEach((n) => collectPlaylists(n, out)); return; }
  const o = node.playlistAddToOptionRenderer || node;
  if (o.playlistId && o.title && o.containsSelectedVideos !== undefined) {
    if (!out.some((p) => p.id === o.playlistId)) {
      out.push({ id: o.playlistId, title: titleText(o.title), has: o.containsSelectedVideos === "ALL",
                 some: o.containsSelectedVideos === "SOME", privacy: String(o.privacy || "") });
    }
    return;
  }
  for (const k of Object.keys(node)) collectPlaylists(node[k], out);
}

function findDeep(node, pred, depth = 0) {              // first {key, value} anywhere below `node`
  if (!node || typeof node !== "object" || depth > 12) return null;
  for (const k of Object.keys(node)) {
    if (pred(k, node[k])) return { key: k, value: node[k] };
    const r = findDeep(node[k], pred, depth + 1);
    if (r) return r;
  }
  return null;
}

function collectGeneric(node, out, depth = 0) {         // newer layouts: any titled item that contains a playlistId
  if (!node || typeof node !== "object" || depth > 16) return false;
  let found = false;
  if (Array.isArray(node)) { for (const n of node) found = collectGeneric(n, out, depth + 1) || found; return found; }
  for (const k of Object.keys(node)) found = collectGeneric(node[k], out, depth + 1) || found;
  if (found) return true;                               // a deeper item already described it
  if (node.contentType === "LOCKUP_CONTENT_TYPE_PLAYLIST" && typeof node.contentId === "string") {
    const t = titleText(node.metadata && node.metadata.lockupMetadataViewModel && node.metadata.lockupMetadataViewModel.title);
    if (t && !out.some((p) => p.id === node.contentId)) { out.push({ id: node.contentId, title: t, has: false, some: false, privacy: "" }); return true; }
  }
  const title = titleText(node.title) || titleText(node.text);
  if (!title) return false;
  const pid = findDeep(node, (k, v) => k === "playlistId" && typeof v === "string" && v.length > 1);
  if (!pid) return false;
  const flag = findDeep(node, (k, v) => ["containsSelectedVideos", "isToggled", "isSelected", "selected", "checked"].includes(k)
                                         && (typeof v === "boolean" || typeof v === "string"));
  const has = !!flag && (flag.value === true || flag.value === "ALL" || flag.value === "true");
  if (!out.some((p) => p.id === pid.value)) { out.push({ id: pid.value, title, has, some: !!flag && flag.value === "SOME", privacy: "" }); }
  return true;
}

async function ytPlaylists(id) {
  const out = [];
  let why = "";
  const r = await yt("playlist/get_add_to_playlist", { videoIds: [id], excludeWatchLater: false });
  if (r.error) why = r.error;
  else {
    collectPlaylists(r.json, out);
    if (!out.length) collectGeneric(r.json, out);
    if (!out.length) why = "reply not understood: " + shape(r.json).slice(0, 500);
  }
  if (out.length) return { ok: true, playlists: out };
  if (why && /not logged in|login cookie|Open any YouTube page|did not answer|Cannot reach/i.test(why)) return { error: why };
  // fallback: the playlists of your library (tick state unknown)
  const b = await yt("browse", { browseId: "FEplaylist_aggregation" });
  if (!b.error) {
    collectGeneric(b.json, out);
    if (out.length) {
      if (!out.some((p) => p.id === "WL")) out.unshift({ id: "WL", title: "Watch later", has: false, some: false, privacy: "PRIVATE" });
      return { ok: true, playlists: out, note: "Showing your library playlists; ticks may not show what is already inside." };
    }
  }
  return { error: "Could not read your playlists. " + why + (b.error ? " | library: " + b.error : "") };
}

async function ytPlaylistToggle(playlistId, id, add) {
  const action = add ? { action: "ACTION_ADD_VIDEO", addedVideoId: id }
                     : { action: "ACTION_REMOVE_VIDEO_BY_VIDEO_ID", removedVideoId: id };
  const r = await yt("browse/edit_playlist", { playlistId, actions: [action] });
  if (r.error) return r;
  if (r.json && r.json.status && r.json.status !== "STATUS_SUCCEEDED") return { error: "YouTube: " + r.json.status };
  return { ok: true };
}

async function ytPlaylistCreate(title, scope, id) {
  title = (title || "").trim().slice(0, 150);
  if (!title) return { error: "Type a name for the playlist first." };
  let ids = [id];
  if (scope === "queue") ids = (await getQ()).queue.map((q) => q.id).slice(0, 200);
  ids = ids.filter((x) => /^[\w-]{11}$/.test(x || ""));
  if (!ids.length) return { error: "Nothing to add." };
  const r = await yt("playlist/create", { title, privacyStatus: "PRIVATE", videoIds: ids });
  if (r.error) return r;
  if (!r.json || !r.json.playlistId) return { error: "YouTube did not return a playlist id." };
  return { ok: true, playlistId: r.json.playlistId, count: ids.length };
}

async function ytDebug(id) {                            // a report you can paste back: no cookies, no secrets
  id = /^[\w-]{11}$/.test(id || "") ? id : "dQw4w9WgXcQ";
  const lines = ["extension " + chrome.runtime.getManifest().version];
  const tabId = await findYtTab();
  lines.push("YouTube tab: " + (tabId ? (hidden && hidden.tabId === tabId ? "opened in the background" : "found") : "NOT available"));
  if (!tabId) return { report: lines.join("\n") };
  const d = await runInTab(pageDebug, []);
  lines.push("page: " + (d.error ? d.error : JSON.stringify(d.result)));
  const r = await yt("playlist/get_add_to_playlist", { videoIds: [id], excludeWatchLater: false });
  if (r.error) lines.push("get_add_to_playlist: " + r.error);
  else {
    const out = [];
    collectPlaylists(r.json, out);
    if (!out.length) collectGeneric(r.json, out);
    lines.push(`get_add_to_playlist: HTTP 200, ${out.length} playlists understood`);
    if (!out.length) lines.push("reply shape: " + shape(r.json).slice(0, 700));
  }
  const l = await ytLikeStatus(id);
  lines.push("like status: " + (l.error || (l.status ? l.status + (l.strong ? "" : " (from button state)") : "not found in reply")));
  if (!l.error && !l.status) {
    const n = await yt("next", { videoId: id, racyCheckOk: true, contentCheckOk: true });
    lines.push("like fields in the reply: " + (n.error ? n.error : [...likeKeys(n.json)].join(", ") || "none"));
  }
  return { report: lines.join("\n") };
}

// ---------- right-click menu (works on any video link) ----------
chrome.runtime.onInstalled.addListener(() => {
  chrome.contextMenus.removeAll(() => {
    chrome.contextMenus.create({
      id: "tvq-link", title: "Add to Samsung TV queue", contexts: ["link"],
      targetUrlPatterns: ["https://www.youtube.com/watch*", "https://m.youtube.com/watch*",
                          "https://youtu.be/*", "https://www.youtube.com/shorts/*"]
    });
    chrome.contextMenus.create({
      id: "tvq-page", title: "Add this video to Samsung TV queue", contexts: ["page"],
      documentUrlPatterns: ["https://www.youtube.com/watch*", "https://m.youtube.com/watch*"]
    });
  });
});
chrome.contextMenus.onClicked.addListener((info) => {
  const url = info.menuItemId === "tvq-link" ? info.linkUrl : info.pageUrl;
  queueAdd([{ url }]);
});

// ---------- messages from popup / page buttons ----------
const HOST_OK = ["status", "pause", "seek", "volume", "mute", "storyboard", "tv_info", "tv_scan", "tv_select", "tv_set_ip", "tv_override"];
chrome.runtime.onMessage.addListener((msg, sender, sendResponse) => {
  const reply = (p) => { p.then(sendResponse).catch((e) => sendResponse({ error: String(e) })); return true; };
  switch (msg.action) {
    case "host":
      if (!msg.payload || !HOST_OK.includes(msg.payload.action)) { sendResponse({ error: "not allowed" }); return; }
      return reply(callHost(msg.payload));
    case "stop_cast":
      chrome.alarms.clear("cookie-sync");
      return reply(callHost({ action: "stop" }).then((r) => ({ ok: !r.error })));
    case "yt_like":            return reply(ytLike(msg.id, msg.like));
    case "yt_liked_get":       return reply(ytLiked(msg.id));
    case "yt_debug":           return reply(ytDebug(msg.id));
    case "yt_playlists":       return reply(ytPlaylists(msg.id));
    case "yt_playlist_toggle": return reply(ytPlaylistToggle(msg.playlistId, msg.id, !!msg.add));
    case "yt_playlist_create": return reply(ytPlaylistCreate(msg.title, msg.scope, msg.id));
    case "queue_get":
      if (Date.now() - lastTitleFix > 60000) { lastTitleFix = Date.now(); fillTitles(); }
      return reply(getQ());
    case "queue_set_title": return reply(locked(async () => {
      const s = await getQ();
      const x = s.queue.find((q) => q.id === msg.id);
      if (x && msg.title && (!x.title || isWeakTitle(x.title))) { x.title = String(msg.title).slice(0, 200); await setQ({ queue: s.queue }); }
      return { ok: true };
    }));
    case "queue_add":      return reply(queueAdd(msg.items));
    case "queue_add_playlist": return reply(addPlaylist(msg.url));
    case "queue_playnow":  return reply(playNow(msg.url, msg.start, msg.title));
    case "queue_play":     return reply(playIndex(msg.index));
    case "queue_next":     return reply(step(1));
    case "queue_prev":     return reply(step(-1));
    case "queue_remove":   return reply(queueRemove(msg.index));
    case "queue_move":     return reply(queueMove(msg.index, msg.dir));
    case "queue_clear":    return reply(queueClear());
    case "queue_repeat":   return reply(setQ({ repeat: !!msg.value }).then(() => { syncNext(); return { ok: true }; }));
  }
});
