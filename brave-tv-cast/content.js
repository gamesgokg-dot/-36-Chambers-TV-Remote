// Adds a small "+TV" button to every video thumbnail on YouTube (home, search, subscriptions,
// channel pages, recommendations) so videos can be queued for the Samsung TV without opening them.
(() => {
  if (window.__tvqLoaded) return;
  window.__tvqLoaded = true;

  const style = document.createElement("style");
  style.textContent = `
    .tvq-rel { position: relative !important; }
    .tvq-btn { position: absolute; top: 6px; left: 6px; z-index: 2147483000; padding: 3px 9px;
      font: 600 12px/1.3 system-ui, sans-serif; color: #fff; background: rgba(20,40,160,.95);
      border: 1px solid rgba(255,255,255,.55); border-radius: 12px; cursor: pointer;
      opacity: 0; transition: opacity .15s; }
    .tvq-host:hover > .tvq-btn, .tvq-btn:focus-visible, .tvq-btn.tvq-done { opacity: 1; }
    .tvq-btn.tvq-done { background: rgba(31,143,74,.95); }
    #tvq-toast { position: fixed; left: 16px; bottom: 16px; z-index: 2147483647; padding: 10px 14px;
      background: #1428a0; color: #fff; font: 600 13px system-ui, sans-serif; border-radius: 8px;
      box-shadow: 0 4px 16px rgba(0,0,0,.4); display: none; }`;
  document.documentElement.appendChild(style);

  let toastTimer = null;
  function toast(text) {
    let t = document.getElementById("tvq-toast");
    if (!t) { t = document.createElement("div"); t.id = "tvq-toast"; document.body.appendChild(t); }
    t.textContent = text; t.style.display = "block";
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => (t.style.display = "none"), 2500);
  }

  const ROOTS = "ytd-rich-item-renderer,ytd-video-renderer,ytd-compact-video-renderer,ytd-grid-video-renderer," +
    "ytd-playlist-video-renderer,ytd-playlist-panel-video-renderer,ytd-reel-item-renderer," +
    "yt-lockup-view-model,ytm-video-with-context-renderer,ytm-compact-video-renderer";

  function titleOf(a) {
    const root = a.closest(ROOTS) || a.parentElement;
    if (!root) return "";
    // only the real title elements - never generic [title] elements (the hover "Play" button has one)
    const t = root.querySelector("#video-title, a#video-title-link, .yt-lockup-metadata-view-model-wiz__title, h3 a[title], h3 span");
    const s = ((t && (t.getAttribute("title") || t.textContent)) || "").replace(/\s+/g, " ").trim();
    return s.length < 4 || /^(play|watch later|add to queue|save|share|more|menu)\b/i.test(s) ? "" : s.slice(0, 200);
  }

  function attach(a) {
    const host = a.closest("ytd-thumbnail, yt-thumbnail-view-model") || a.parentElement;
    if (!host || host.dataset.tvq) return;
    host.dataset.tvq = "1";
    if (getComputedStyle(host).position === "static") host.classList.add("tvq-rel");
    host.classList.add("tvq-host");

    const btn = document.createElement("button");
    btn.className = "tvq-btn";
    btn.type = "button";
    btn.textContent = "+TV";
    btn.title = "Add to Samsung TV queue";
    const stop = (e) => { e.preventDefault(); e.stopPropagation(); e.stopImmediatePropagation(); };
    btn.addEventListener("mousedown", stop, true);
    btn.addEventListener("click", async (e) => {
      stop(e);
      try {
        const r = await chrome.runtime.sendMessage({ action: "queue_add", items: [{ url: a.href, title: titleOf(a) }] });
        if (r && r.added) { btn.textContent = "\u2713 Queued"; btn.classList.add("tvq-done"); toast(`Added to TV queue (${r.total})`); }
        else if (r && !r.error) { btn.textContent = "In queue"; btn.classList.add("tvq-done"); toast("Already in the TV queue"); }
        else toast("Could not add: " + (r && r.error || "unknown error"));
      } catch (err) {
        toast("Reload this YouTube tab (the extension was updated)");
      }
    }, true);
    host.appendChild(btn);
  }

  function scan() {
    document.querySelectorAll('a[href*="/watch?v="], a[href^="/shorts/"]').forEach((a) => {
      if (a.closest(".ytp-endscreen-content, .html5-video-player")) return;          // player overlays
      const hasThumb = a.id === "thumbnail" || a.closest("ytd-thumbnail, yt-thumbnail-view-model") ||
                       a.querySelector("img, yt-image, yt-thumbnail-view-model, ytd-thumbnail");
      if (hasThumb) attach(a);
    });
  }

  let timer = null;
  const later = () => { clearTimeout(timer); timer = setTimeout(scan, 500); };
  new MutationObserver(later).observe(document.body, { childList: true, subtree: true });
  window.addEventListener("yt-navigate-finish", later);
  scan();
})();
