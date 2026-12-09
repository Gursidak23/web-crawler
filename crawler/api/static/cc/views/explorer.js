// Live Spider Explorer: the real target page, rendered by a server-side
// Chromium and streamed frame by frame, with a robotic spider walking over the
// actual links the crawler is following.
//
// Nothing here discovers URLs or invents activity. The backend measures link
// boxes in the real page and announces each spider action; this view animates
// it and acknowledges when the spider has arrived, so the browser only clicks
// through once the spider is there.

import { api } from "../api.js";
import { SpiderController, LINK_COLORS, roundRect } from "../spider.js";
import { esc, fmt, fmtBytes, fmtClock, fmtMs, hostOf, hydrateIcons, icon, reducedMotion, shortUrl, toast } from "../util.js";

const VIEWPORTS = [
  { id: "1280x800", label: "Desktop · 1280×800", w: 1280, h: 800 },
  { id: "1440x900", label: "Wide · 1440×900", w: 1440, h: 900 },
  { id: "1024x700", label: "Laptop · 1024×700", w: 1024, h: 700 },
  { id: "768x1024", label: "Tablet · 768×1024", w: 768, h: 1024 },
  { id: "390x844", label: "Mobile · 390×844", w: 390, h: 844 },
];
const STATE_LABEL = { queued: "queued", fetching: "fetching", fetched: "crawled", failed: "failed", skipped: "skipped", in: "in scope", out: "external" };
const PREFS_KEY = "webspider.explorer";

function loadPrefs() {
  try { return { anim: true, highlight: true, details: true, speed: 1, ...JSON.parse(localStorage.getItem(PREFS_KEY) || "{}") }; }
  catch { return { anim: true, highlight: true, details: true, speed: 1 }; }
}

export default {
  id: "explorer",
  title: "Live Explorer",
  icon: "browser",
  fill: true,
  mount(el, app, params) {
    const prefs = loadPrefs();
    const savePrefs = () => localStorage.setItem(PREFS_KEY, JSON.stringify(prefs));
    el.innerHTML = template(prefs);
    hydrateIcons(el);
    const $ = (s) => el.querySelector(s);

    const stage = $("#xp-stage");
    const screen = $("#xp-screen");
    const frameCanvas = $("#xp-frame");
    const fctx = frameCanvas.getContext("2d");
    const overlay = $("#xp-overlay");
    const octx = overlay.getContext("2d");
    const bubble = $("#xp-bubble");
    const ctl = new SpiderController();
    ctl.reduced = reducedMotion();
    ctl.speed = prefs.speed;

    const st = {
      sid: params.s || null,
      ws: null,
      retry: 0,
      closed: false,
      session: null,
      page: {},
      view: { vw: 1280, vh: 800, sx: 0, sy: 0, dh: 0 },
      links: [],
      byU: new Map(),
      extract: null,
      crawler: null,
      children: [],
      stats: {},
      workers: [],
      crawlStatus: "starting",
      frame: { sx: 0, sy: 0, w: 0, h: 0 },
      frameSeq: 0,
      lastBox: null,
      lastLink: null,
      action: "Waiting for the browser…",
      destination: null,
      lag: null,
    };

    // ---------------------------------------------------------------- layout
    let scale = 1;
    const dpr = () => Math.min(window.devicePixelRatio || 1, 2);
    const layout = () => {
      const vw = st.frame.w || st.view.vw || 1280;
      const vh = st.frame.h || st.view.vh || 800;
      const r = stage.getBoundingClientRect();
      scale = Math.max(0.1, Math.min((r.width - 2) / vw, (r.height - 2) / vh));
      const w = Math.floor(vw * scale), h = Math.floor(vh * scale);
      screen.style.width = w + "px";
      screen.style.height = h + "px";
      overlay.width = Math.round(w * dpr());
      overlay.height = Math.round(h * dpr());
      ctl.setScale(1 / scale);
    };
    const ro = new ResizeObserver(layout);
    ro.observe(stage);

    // ---------------------------------------------------------------- frames
    const onFrame = (buf) => {
      const dv = new DataView(buf);
      const len = dv.getUint32(0);
      let meta;
      try { meta = JSON.parse(new TextDecoder().decode(new Uint8Array(buf, 4, len))); } catch { return; }
      const seq = ++st.frameSeq;
      const blob = new Blob([new Uint8Array(buf, 4 + len)], { type: "image/jpeg" });
      createImageBitmap(blob).then((bmp) => {
        if (seq < st.frameSeq - 2 && st.frameSeq !== seq) { bmp.close?.(); return; }
        const resized = meta.w !== st.frame.w || meta.h !== st.frame.h;
        st.frame = meta;
        if (frameCanvas.width !== meta.w || frameCanvas.height !== meta.h) {
          frameCanvas.width = meta.w;
          frameCanvas.height = meta.h;
        }
        fctx.drawImage(bmp, 0, 0, meta.w, meta.h);
        bmp.close?.();
        if (resized) layout();
        $("#xp-blank").hidden = true;
        $("#xp-scroll").textContent = `${meta.w}×${meta.h} · scroll ${Math.round(meta.sy)}`;
      }).catch(() => {});
    };

    // ---------------------------------------------------------------- render loop
    let raf = 0, lastT = performance.now(), idleFrames = 0;
    const loop = (now) => {
      raf = requestAnimationFrame(loop);
      const dt = Math.min(0.05, (now - lastT) / 1000);
      lastT = now;
      if (!ctl.busy && ++idleFrames % 3 !== 0) return; // idle: ~20 fps is plenty
      if (ctl.busy) idleFrames = 0;
      ctl.view = { vw: st.frame.w || st.view.vw, vh: st.frame.h || st.view.vh, sx: st.frame.sx || 0, sy: st.frame.sy ?? st.view.sy };
      ctl.update(dt);
      draw();
    };
    const draw = () => {
      const d = dpr();
      const fsx = st.frame.sx || 0, fsy = st.frame.sy ?? st.view.sy ?? 0;
      octx.setTransform(1, 0, 0, 1, 0, 0);
      octx.clearRect(0, 0, overlay.width, overlay.height);
      octx.setTransform(d * scale, 0, 0, d * scale, -fsx * d * scale, -fsy * d * scale);
      if (prefs.highlight) drawLinks(fsy);
      if (prefs.anim) ctl.draw(octx, fsy);
      const a = prefs.anim && ctl.screenAnchor;
      if (a && ctl.caption) {
        bubble.hidden = false;
        bubble.textContent = ctl.caption;
        const x = (a.x - fsx) * scale, y = (a.y - fsy) * scale;
        const w = bubble.offsetWidth || 120;
        const bx = Math.max(w / 2 + 4, Math.min(screen.clientWidth - w / 2 - 4, x));
        const by = y - 62 < 4 ? y + 40 : y - 62; // flip below the spider near the top edge
        bubble.style.transform = `translate(${Math.round(bx - w / 2)}px, ${Math.round(by)}px)`;
      } else bubble.hidden = true;
    };
    const drawLinks = (fsy) => {
      const k = 1 / scale;
      const top = fsy - 40, bottom = fsy + (st.frame.h || st.view.vh) + 40;
      const self = st.page.requested;
      octx.lineWidth = 1 * k;
      for (const l of st.links) {
        const y = l.p ? l.y + fsy : l.y;
        if (y > bottom || y + l.h < top) continue;
        // Only links the crawler has acted on, only where they're really visible,
        // and never links back to the page itself (table-of-contents anchors).
        const color = l.s !== "in" && l.s !== "out" ? LINK_COLORS[l.s] : null;
        if (!color || l.o === false || l.u === self) continue;
        if (l.s === "queued") {
          octx.strokeStyle = `rgba(${color}, 0.7)`;
          octx.lineWidth = 1.4 * k;
          octx.beginPath();
          octx.moveTo(l.x, y + l.h + 0.5 * k);
          octx.lineTo(l.x + l.w, y + l.h + 0.5 * k);
          octx.stroke();
          continue;
        }
        octx.lineWidth = 1.1 * k;
        octx.strokeStyle = `rgba(${color}, 0.85)`;
        octx.fillStyle = `rgba(${color}, 0.1)`;
        roundRect(octx, l.x - 1.5 * k, y - 1 * k, l.w + 3 * k, l.h + 2 * k, 2 * k);
        octx.fill();
        octx.stroke();
      }
    };
    raf = requestAnimationFrame(loop);

    // ---------------------------------------------------------------- socket
    const send = (msg) => { if (st.ws && st.ws.readyState === 1) st.ws.send(JSON.stringify(msg)); };
    const acker = (token) => () => token && send({ t: "ack", token });
    const connect = () => {
      if (!st.sid || st.closed) return;
      const ws = new WebSocket(api.explorerSocketUrl(st.sid));
      ws.binaryType = "arraybuffer";
      st.ws = ws;
      setConn("connecting");
      ws.onopen = () => {
        st.retry = 0;
        setConn("live");
        send({ t: "anim", on: prefs.anim && !document.hidden });
        send({ t: "speed", v: prefs.speed });
      };
      ws.onmessage = (m) => {
        if (typeof m.data === "string") {
          let msg;
          try { msg = JSON.parse(m.data); } catch { return; }
          if (msg.t === "batch") for (const ev of msg.events) handle(ev);
        } else onFrame(m.data);
      };
      ws.onclose = (e) => {
        if (st.ws !== ws) return;
        st.ws = null;
        if (st.closed) return;
        if (e.code === 4404) {
          setConn("ended");
          showStart("That explorer session has ended. Start a new one below.");
          return;
        }
        setConn("reconnecting");
        st.retry++;
        setTimeout(connect, Math.min(8000, 800 * st.retry));
      };
    };
    const setConn = (s) => {
      const c = $("#xp-conn");
      const cls = { live: "open", connecting: "connecting", reconnecting: "reconnecting", ended: "idle" }[s] || "idle";
      c.className = `conn xp-conn c-${cls}`;
      c.querySelector("b").textContent = s;
    };

    // ---------------------------------------------------------------- events
    const setLinks = (links) => {
      st.links = links || [];
      st.byU = new Map();
      for (const l of st.links) {
        const arr = st.byU.get(l.u);
        if (arr) arr.push(l); else st.byU.set(l.u, [l]);
      }
    };
    const setLinkState = (u, s) => {
      for (const l of st.byU.get(u) || []) l.s = s;
      const c = st.children.find((x) => x.url === u);
      if (c) c.state = s;
    };
    const fsy = () => st.frame.sy ?? st.view.sy ?? 0;

    const handle = (ev) => {
      switch (ev.type) {
        case "hello": return hello(ev);
        case "dom_analyzed":
          st.view = ev.view;
          st.anchors = ev.anchors;
          setLinks(ev.links);
          if (ev.extract) st.extract = ev.extract;
          if (!st.frame.w) layout();
          renderSide();
          if (ev.extract) timeline(ev);
          return;
        case "page_state": setLinkState(ev.url, ev.state); renderChildrenSoon(); return;
        case "links_discovered": {
          for (const u of ev.urls) setLinkState(u, st.byU.has(u) ? "queued" : "queued");
          const seen = new Set(ev.urls);
          if (ev.page === st.page.requested) {
            for (const u of ev.urls) if (!st.children.some((c) => c.url === u)) st.children.push({ url: u, state: "queued" });
          }
          let n = 0;
          for (const l of st.links) {
            if (n > 40) break;
            if (seen.has(l.u) && inView(l)) { ctl.sparkle(l, fsy()); n++; }
          }
          renderSide();
          timeline(ev);
          return;
        }
        case "spider_target_selected":
          st.lastBox = { ...ev.box, text: ev.target_text };
          st.action = "Walking to a link";
          st.destination = { text: ev.target_text, url: ev.target_url };
          animOr(ev, (done) => ctl.walkTo(st.lastBox, fsy(), done));
          break;
        case "spider_scrolling":
          st.action = "Scrolling the page toward the link";
          ctl.idle("Scrolling to the link");
          break;
        case "spider_reached_link":
          st.action = "Reached the link";
          break;
        case "link_inspected":
          st.action = "Inspecting the link";
          st.lastBox = { ...ev.box, text: ev.text };
          animOr(ev, (done) => ctl.inspect(st.lastBox, fsy(), ev.state, done));
          break;
        case "navigation_started":
          st.action = ev.kind === "follow" ? "Following the link" : ev.kind === "seed" ? "Opening the seed page" : "Jumping to a page (no visible link here)";
          st.destination = { text: ev.via_text, url: ev.url };
          if (ev.kind === "follow") st.lastLink = { text: ev.via_text || shortUrl(ev.url, 40), url: ev.url };
          setLoading(true, ev.url);
          animOr(ev, (done) => ctl.transition(ev.kind, ev.kind === "follow" ? st.lastBox : null, fsy(), done));
          break;
        case "page_loading":
          st.page = { url: ev.url, requested: ev.url, depth: ev.depth, load: "loading" };
          st.extract = null;
          st.crawler = null;
          st.children = [];
          st.anchors = null;
          setLinks([]);
          setLoading(true, ev.url);
          stageNotice(null);
          renderSide();
          break;
        case "navigation_completed":
        case "page_failed":
          st.page = ev.page;
          if (ev.crawler) st.crawler = ev.crawler;
          st.children = ev.children || [];
          setLoading(false, ev.page.url);
          if (ev.type === "page_failed") {
            const file = ev.page.error_kind === "download";
            ctl.confused(file ? "This is a file, not a page" : "The browser couldn't load this page");
            stageNotice(ev.page);
          } else stageNotice(null);
          renderSide();
          break;
        case "spider_landing":
          st.action = "Landing on the page";
          animOr(ev, (done) => ctl.land(ev.at, done));
          break;
        case "spider_scanning":
          st.action = "Scanning links";
          animOr(ev, (done) => ctl.scan(done));
          break;
        case "extraction_completed":
          st.crawler = ev.crawler;
          st.lag = ev.lag ?? st.lag;
          st.action = "Crawler extracted the page";
          if (st.page.load === "failed" && ev.url === st.page.requested) stageNotice(st.page);
          renderSide();
          break;
        case "page_completed": {
          st.action = "Collecting the extracted data";
          const sources = [];
          for (const l of st.links) if ((l.s === "queued" || l.s === "fetched") && inView(l)) sources.push({ x: l.x + l.w / 2, y: (l.p ? l.y + fsy() : l.y) + l.h / 2 });
          if (!sources.length) for (let i = 0; i < 10; i++) sources.push({ x: (st.view.vw * (i + 0.5)) / 10, y: fsy() + st.view.vh * 0.25 });
          animOr(ev, (done) => ctl.collect(sources, done));
          break;
        }
        case "spider_returning":
          st.action = "Returning to the page that links here";
          st.destination = { text: null, url: ev.url };
          animOr(ev, (done) => ctl.returnUp(done));
          break;
        case "link_blocked":
        case "navigation_blocked":
          ctl.confused("Not allowed to open this link");
          if (ev.type === "link_blocked" && !st.page.url) {
            stageNotice({ url: ev.url, error: ev.reason, error_kind: "blocked" });
          }
          break;
        case "link_not_rendered":
          st.action = "Link isn't visible on the rendered page";
          break;
        case "links_deferred":
          break;
        case "crawl_error":
          if (ev.kind !== "download") ctl.confused("Browser error");
          break;
        case "seed_redirected":
          break;
        case "crawl_delay":
          st.action = `Waiting: ${ev.host} asks crawlers for ${fmt(ev.seconds)} s between requests (robots.txt)`;
          break;
        case "stats":
          st.stats = ev.stats;
          st.crawlStatus = ev.crawl_status;
          renderDock();
          return;
        case "workers":
          st.workers = ev.workers;
          renderWorkersSoon();
          return;
        case "crawler":
          crawlerBatch(ev);
          return;
        case "crawl_finished":
          st.crawlStatus = ev.status;
          st.action = `Crawl ${ev.status}`;
          ctl.idle(`Crawl ${ev.status}`);
          renderDock();
          break;
        case "speed":
        case "viewport":
          return;
      }
      timeline(ev);
      renderSpiderSoon();
    };

    const animOr = (ev, run) => {
      if (prefs.anim && !document.hidden) run(acker(ev.token));
      else acker(ev.token)();
    };
    const inView = (l) => {
      const y = l.p ? l.y + fsy() : l.y;
      return y > fsy() && y < fsy() + (st.frame.h || st.view.vh);
    };

    const hello = (ev) => {
      st.session = ev.session;
      st.page = ev.page || {};
      st.view = ev.view || st.view;
      setLinks(ev.links);
      st.extract = ev.extract;
      st.crawler = ev.crawler_page;
      st.children = ev.children || [];
      st.stats = ev.stats || {};
      st.workers = ev.workers || [];
      st.crawlStatus = ev.session?.status || "running";
      $("#xp-tl").innerHTML = "";
      for (const t of ev.timeline || []) timeline(t);
      $("#xp-mode").textContent = ev.session?.mode === "standard"
        ? "Standard crawl: the browser follows the crawler"
        : "Interactive: the crawler waits for the browser each step";
      $("#xp-workers-panel").hidden = ev.session?.mode !== "standard";
      hideStart();
      layout();
      setLoading(st.page.load === "loading", st.page.url);
      if (st.page.load === "loaded" && prefs.anim) {
        ctl.land({ x: st.view.vw * 0.45, y: (st.view.sy || 0) + st.view.vh * 0.35 }, () => {});
      }
      renderSide();
      renderDock();
    };

    const crawlerBatch = (ev) => {
      let discovered = 0;
      let firstParent = null;
      for (const e of ev.events) {
        if (e.type === "url_discovered") { discovered++; firstParent = firstParent || e.parent_url; continue; }
        timeline({ ...e, type: "crawler:" + e.type });
      }
      if (discovered) {
        timeline({ type: "crawler:discovered", ts: ev.ts, n: discovered, parent: firstParent });
      }
    };

    // ---------------------------------------------------------------- timeline
    const tl = $("#xp-tl");
    const timeline = (ev) => {
      const row = describe(ev);
      if (!row) return;
      const stick = tl.scrollTop + tl.clientHeight >= tl.scrollHeight - 30;
      const div = document.createElement("div");
      div.className = `xp-tl-row t-${row.cls}`;
      div.innerHTML = `<span class="xp-tl-time mono">${fmtClock(ev.ts)}</span><span class="xp-tl-tag">${row.tag}</span><span class="xp-tl-text">${row.text}</span>`;
      tl.append(div);
      while (tl.childElementCount > 300) tl.firstElementChild.remove();
      if (stick) tl.scrollTop = tl.scrollHeight;
    };

    // ---------------------------------------------------------------- side panel
    let sideTimer = 0, spiderTimer = 0, workersTimer = 0, childTimer = 0;
    const renderSide = () => { cancelAnimationFrame(sideTimer); sideTimer = requestAnimationFrame(() => { renderPage(); renderSpider(); renderChildren(); renderExtract(); renderDock(); }); };
    const renderSpiderSoon = () => { cancelAnimationFrame(spiderTimer); spiderTimer = requestAnimationFrame(renderSpider); };
    const renderWorkersSoon = () => { clearTimeout(workersTimer); workersTimer = setTimeout(renderWorkers, 200); };
    const renderChildrenSoon = () => { clearTimeout(childTimer); childTimer = setTimeout(() => { renderChildren(); renderDock(); }, 250); };

    const renderPage = () => {
      const p = st.page || {};
      const c = st.crawler || {};
      const load = p.load || "idle";
      $("#xp-page").innerHTML = `
        <div class="xp-title">${esc(p.title || (load === "loading" ? "Loading…" : "—"))}</div>
        <div class="xp-url-line mono">${esc(p.url || "")}</div>
        <dl class="kv xp-kv">
          <dt>Domain</dt><dd>${esc(p.url ? hostOf(p.url) : "–")}</dd>
          <dt>Browser HTTP</dt><dd class="mono">${p.status ?? "–"}</dd>
          <dt>Crawler HTTP</dt><dd class="mono">${c.http_status ?? (c.status ? esc(c.status) : "–")}</dd>
          <dt>Crawl depth</dt><dd class="mono">${p.depth ?? "–"}</dd>
          <dt>Page load</dt><dd><span class="pill no-dot xp-load-${esc(load)}">${esc(load)}${p.load_ms ? " · " + fmtMs(p.load_ms) : ""}</span>${p.revisit ? ' <span class="faint">(revisited)</span>' : ""}</dd>
        </dl>
        ${p.error ? `<div class="notice warn" style="margin-top:8px">${esc(p.error)}</div>` : ""}`;
      const open = $("#xp-open");
      if (p.url) { open.href = p.url; open.removeAttribute("aria-disabled"); }
      else { open.removeAttribute("href"); open.setAttribute("aria-disabled", "true"); }
    };

    const renderSpider = () => {
      const d = st.destination;
      $("#xp-spider").innerHTML = `
        <div class="xp-action"><span class="xp-action-dot"></span>${esc(st.action)}</div>
        <dl class="kv xp-kv">
          <dt>Destination</dt><dd>${d ? `${d.text ? `“${esc(d.text)}”<br>` : ""}<span class="mono faint">${esc(shortUrl(d.url || "", 46))}</span>` : "–"}</dd>
          <dt>Movement</dt><dd>${esc(ctl.task ? ctl.task.type : ctl.visible ? "standing" : "off-page")}</dd>
          <dt>Last link followed</dt><dd>${st.lastLink ? `“${esc(st.lastLink.text || "link")}”` : "–"}</dd>
        </dl>`;
    };

    const renderChildren = () => {
      const kids = st.children || [];
      const counts = {};
      for (const k of kids) counts[k.state] = (counts[k.state] || 0) + 1;
      $("#xp-children-count").textContent = kids.length ? `${fmt(kids.length)} from this page` : "";
      $("#xp-children").innerHTML = kids.length
        ? `<div class="xp-chip-row">${Object.entries(counts).map(([s, n]) => `<span class="xp-state s-${esc(s)}">${esc(STATE_LABEL[s] || s)} ${fmt(n)}</span>`).join("")}</div>
           <ul class="xp-links">${kids.slice(0, 80).map((k) => {
             const onPage = st.byU.get(k.url)?.[0];
             return `<li><span class="xp-state s-${esc(k.state)}">${esc(STATE_LABEL[k.state] || k.state)}</span><span class="xp-link-main"><span class="xp-link-text">${esc(onPage?.t || shortUrl(k.url, 40))}</span><span class="mono faint">${esc(shortUrl(k.url, 52))}</span></span>${onPage ? "" : '<span class="faint" title="Not visible in the measured part of the rendered page">·</span>'}</li>`;
           }).join("")}</ul>${kids.length > 80 ? `<div class="faint" style="padding:6px 2px">+${fmt(kids.length - 80)} more</div>` : ""}`
        : `<div class="faint xp-empty">${st.page.url ? "The crawler hasn't reported links from this page yet." : "No page yet."}</div>`;
    };

    const renderExtract = () => {
      const c = st.crawler;
      const x = st.extract;
      const crawlerHtml = c
        ? `<dl class="kv xp-kv">
            <dt>Title</dt><dd>${esc(c.title || "–")}</dd>
            <dt>Status</dt><dd class="mono">${esc(c.status || "–")}${c.http_status ? " · HTTP " + c.http_status : ""}</dd>
            <dt>Content type</dt><dd class="mono">${esc(c.content_type || "–")}</dd>
            <dt>Size</dt><dd class="mono">${c.bytes != null ? fmtBytes(c.bytes) : "–"}</dd>
            <dt>Links found</dt><dd class="mono">${fmt(c.links_total)}${c.links_external != null ? ` · ${fmt(c.links_external)} external` : ""}</dd>
            <dt>Fetch time</dt><dd class="mono">${c.duration_ms != null ? fmtMs(c.duration_ms) : "–"}${c.attempts > 1 ? ` · ${c.attempts} attempts` : ""}</dd>
            <dt>Stored</dt><dd>${c.stored ? '<span class="ok">yes</span>' : c.stored === false ? "no" : "–"}</dd>
            ${c.error ? `<dt>Error</dt><dd class="err">${esc(String(c.error).slice(0, 160))}</dd>` : ""}
          </dl>`
        : `<div class="faint xp-empty">${st.page.url ? "Waiting for the crawler to fetch this page…" : "–"}</div>`;
      const domHtml = x
        ? `<dl class="kv xp-kv">
            <dt>Description</dt><dd>${esc(x.description || "–")}</dd>
            <dt>Language</dt><dd class="mono">${esc(x.lang || "–")}</dd>
            <dt>Words</dt><dd class="mono">${fmt(x.words)}</dd>
            <dt>Images</dt><dd class="mono">${fmt(x.images)}</dd>
            <dt>Structured data</dt><dd>${x.structured?.length ? x.structured.map((s) => `<span class="chip">${esc(s)}</span>`).join(" ") : "–"}</dd>
            ${x.canonical ? `<dt>Canonical</dt><dd class="mono faint">${esc(shortUrl(x.canonical, 48))}</dd>` : ""}
          </dl>
          ${prefs.details ? `
            ${x.headings?.length ? `<div class="xp-sub">Headings</div><ul class="xp-headings">${x.headings.map((h) => `<li class="h${h.level}"><span class="mono faint">H${h.level}</span>${esc(h.text)}</li>`).join("")}</ul>` : ""}
            ${x.excerpt ? `<div class="xp-sub">Text excerpt</div><p class="xp-excerpt">${esc(x.excerpt)}</p>` : ""}
            ${x.image_alts?.length ? `<div class="xp-sub">Image alt text</div><ul class="xp-headings">${x.image_alts.map((a) => `<li>${esc(a)}</li>`).join("")}</ul>` : ""}` : ""}`
        : `<div class="faint xp-empty">${st.page.load === "loading" ? "Rendering…" : "–"}</div>`;
      $("#xp-extract").innerHTML = `
        <div class="xp-src"><span class="xp-src-tag crawler">Crawler</span><span class="faint">aiohttp + selectolax · what the crawler stored</span></div>
        ${crawlerHtml}${extractNote(c, st)}
        <div class="xp-src" style="margin-top:12px"><span class="xp-src-tag dom">Rendered DOM</span><span class="faint">read from the live browser page · not stored</span></div>
        ${domHtml}`;
    };

    const renderWorkers = () => {
      const w = st.workers || [];
      $("#xp-workers").innerHTML = w.length
        ? w.map((x) => `<div class="xp-worker"><span class="mono xp-wid">W${x.worker}</span><span class="mono faint">${esc(shortUrl(x.url, 48))}</span></div>`).join("")
        : `<div class="faint xp-empty">No fetches in flight.</div>`;
    };

    const renderDock = () => {
      const s = st.stats || {};
      const set = (id, v) => { const e = $(id); if (e) e.textContent = v; };
      set("#xp-c-disc", fmt(s.discovered || 0));
      set("#xp-c-fetched", fmt(s.fetched || 0));
      set("#xp-c-extracted", fmt(s.extracted || 0));
      set("#xp-c-shown", fmt(s.shown || 0));
      set("#xp-c-other", `${fmt(s.failed || 0)} / ${fmt(s.skipped || 0)}`);
      const pill = $("#xp-status");
      pill.className = `pill s-${st.crawlStatus === "starting" ? "running" : st.crawlStatus}`;
      pill.textContent = st.crawlStatus;
      const running = st.crawlStatus === "running" || st.crawlStatus === "starting";
      const active = running || st.crawlStatus === "paused";
      $("#xp-pause").disabled = !running || !st.session?.crawl_id;
      $("#xp-resume").disabled = st.crawlStatus !== "paused";
      $("#xp-stop").disabled = !active || !st.session?.crawl_id;
      const lag = $("#xp-lag");
      lag.hidden = st.session?.mode !== "standard";
      lag.textContent = st.lag != null ? `${fmt(st.lag)} fetched pages not yet shown` : "";
      $("#xp-crawl-link").textContent = st.session?.crawl_id ? `crawl #${st.session.crawl_id}` : "";
    };

    const stageNotice = (page) => {
      const box = $("#xp-notice");
      if (!page) { box.hidden = true; box.innerHTML = ""; return; }
      const c = st.crawler || {};
      const file = page.error_kind === "download";
      const blocked = page.error_kind === "blocked";
      if (blocked) {
        box.innerHTML = `
          <div class="xp-notice-card">
            <span class="xp-notice-ico">${icon("lock")}</span>
            <h3>The start page can't be crawled</h3>
            <p>${esc(page.error || "")}</p>
            <p class="faint">Neither the crawler nor the browser opens it. Try another page of the site, or a different site.</p>
            <span class="mono faint xp-notice-url">${esc(shortUrl(page.url || "", 90))}</span>
          </div>`;
        hydrateIcons(box);
        box.hidden = false;
        return;
      }
      box.innerHTML = `
        <div class="xp-notice-card">
          <span class="xp-notice-ico">${icon(file ? "file" : "alert")}</span>
          <h3>${file ? "This URL is a file, not a web page" : "The browser couldn't load this page"}</h3>
          <p>${esc(page.error || "")}</p>
          ${file ? `<p class="faint">The crawler still fetches it over HTTP${c.content_type ? ` (<span class="mono">${esc(c.content_type)}</span>${c.bytes != null ? `, ${fmtBytes(c.bytes)}` : ""})` : ""} and records the result under <b>Extracted data</b>. Files have no links for the spider to follow.</p>` : `<p class="faint">The crawler's own HTTP fetch is reported separately under <b>Extracted data</b>.</p>`}
          <span class="mono faint xp-notice-url">${esc(shortUrl(page.url || "", 90))}</span>
        </div>`;
      hydrateIcons(box);
      box.hidden = false;
    };

    const setLoading = (on, url) => {
      $("#xp-progress").classList.toggle("is-loading", !!on);
      $("#xp-url").textContent = url || "about:blank";
      $("#xp-lock").hidden = !(url || "").startsWith("https:");
    };

    // ---------------------------------------------------------------- controls
    const crawlAction = async (fn, label) => {
      const id = st.session?.crawl_id;
      if (!id) return;
      try { await fn(id); }
      catch (e) { toast(`Couldn't ${label}`, e.message, "err"); }
    };
    $("#xp-pause").onclick = () => crawlAction(api.pauseCrawl, "pause the crawl");
    $("#xp-resume").onclick = () => crawlAction(api.resumeCrawl, "resume the crawl");
    $("#xp-stop").onclick = () => crawlAction(api.stopCrawl, "stop the crawl");
    $("#xp-anim").onchange = (e) => {
      prefs.anim = e.target.checked; savePrefs();
      send({ t: "anim", on: prefs.anim });
      if (!prefs.anim) ctl.idle();
    };
    $("#xp-hl").onchange = (e) => { prefs.highlight = e.target.checked; savePrefs(); };
    $("#xp-details").onchange = (e) => { prefs.details = e.target.checked; savePrefs(); renderExtract(); };
    const speedEl = $("#xp-speed");
    speedEl.oninput = () => {
      prefs.speed = Number(speedEl.value); savePrefs();
      ctl.speed = prefs.speed;
      $("#xp-speed-v").textContent = prefs.speed + "×";
      send({ t: "speed", v: prefs.speed });
    };
    $("#xp-vp").onchange = (e) => {
      const vp = VIEWPORTS.find((v) => v.id === e.target.value);
      if (vp) send({ t: "viewport", w: vp.w, h: vp.h });
    };
    $("#xp-new").onclick = () => showStart();
    $("#xp-end").onclick = async () => {
      if (!st.sid) return;
      try { await api.closeExplorer(st.sid); } catch (e) { toast("Couldn't end the session", e.message, "err"); }
      st.closed = true;
      st.ws?.close();
      app.navigate("explorer");
    };
    const onVis = () => send({ t: "anim", on: prefs.anim && !document.hidden });
    document.addEventListener("visibilitychange", onVis);

    // ---------------------------------------------------------------- start form
    const startEl = $("#xp-start");
    const showStart = async (note) => {
      startEl.hidden = false;
      $("#xp-start-note").hidden = !note;
      $("#xp-start-note").textContent = note || "";
      const list = $("#xp-sessions");
      try {
        const sessions = (await api.explorerSessions()).filter((s) => s.id !== st.sid || !st.ws);
        list.innerHTML = sessions.length
          ? `<div class="xp-sub">Running sessions</div>` + sessions.map((s) => `
              <button class="xp-session" data-sid="${esc(s.id)}" type="button">
                <span class="pill s-${esc(s.status === "starting" ? "running" : s.status)}">${esc(s.status)}</span>
                <span class="xp-link-main"><span>${esc(shortUrl(s.current || s.seed, 56))}</span><span class="faint mono">${esc(s.mode)} · ${fmt(s.shown)} pages shown · crawl #${s.crawl_id ?? "–"}</span></span>
                <span class="btn btn-sm">Watch</span>
              </button>`).join("")
          : "";
        for (const b of list.querySelectorAll("[data-sid]")) b.onclick = () => app.navigate("explorer", { s: b.dataset.sid });
      } catch { list.innerHTML = ""; }
    };
    const hideStart = () => { startEl.hidden = true; };
    $("#xp-form").onsubmit = async (e) => {
      e.preventDefault();
      const f = new FormData(e.target);
      const vp = VIEWPORTS.find((v) => v.id === f.get("viewport")) || VIEWPORTS[0];
      const btn = $("#xp-go");
      btn.disabled = true;
      btn.textContent = "Starting browser…";
      try {
        const s = await api.createExplorer({
          url: String(f.get("url") || "").trim(),
          mode: f.get("mode"),
          max_pages: Number(f.get("pages")),
          max_depth: Number(f.get("depth")),
          viewport_width: vp.w,
          viewport_height: vp.h,
        });
        $("#xp-vp").value = vp.id;
        app.navigate("explorer", { s: s.id });
      } catch (err) {
        toast("Couldn't start the explorer", err.message, "err", 9000);
        $("#xp-start-note").hidden = false;
        $("#xp-start-note").textContent = err.message;
      } finally {
        btn.disabled = false;
        btn.textContent = "Release the spider";
      }
    };

    if (params.url) $('#xp-form [name="url"]').value = params.url;
    if (st.sid) { hideStart(); connect(); } else showStart();
    layout();
    renderSide();

    return () => {
      st.closed = true;
      cancelAnimationFrame(raf);
      ro.disconnect();
      document.removeEventListener("visibilitychange", onVis);
      clearTimeout(workersTimer); clearTimeout(childTimer);
      if (st.ws) st.ws.close();
    };
  },
};

// ------------------------------------------------------------------ extraction notes
/** Explain, in plain words, why a fetched page yields fewer links than expected. */
function extractNote(c, st) {
  if (!c) return "";
  const note = (text) => `<div class="notice xp-note">${icon("info")}<div>${text}</div></div>`;
  const ctype = String(c.content_type || "").split(";")[0].trim().toLowerCase();
  if (c.status === "duplicate") {
    return note("Near-duplicate of a page the crawler already stored (same content under another URL), so its links are not followed again.");
  }
  if (ctype && !/html|xml/.test(ctype)) {
    return note(`Not an HTML page (<span class="mono">${esc(ctype)}</span>). The crawler records it, but there are no links in it to follow.`);
  }
  const crawlerLinks = (c.links_total || 0) + (c.links_external || 0);
  if (c.status === "ok" && crawlerLinks === 0 && st.anchors >= 3 && st.page.load === "loaded") {
    return note(`The HTML the crawler downloaded has no links, but the rendered page has ${fmt(st.anchors)}. This site builds its links with JavaScript, which the HTTP crawler does not run, so the crawl can't go further from this page.`);
  }
  return "";
}

// ------------------------------------------------------------------ timeline text
function describe(ev) {
  const u = (x) => `<span class="mono">${esc(shortUrl(x || "", 60))}</span>`;
  const q = (t) => (t ? `“${esc(t)}”` : "a link");
  switch (ev.type) {
    case "spider_target_selected": return { tag: "SPIDER", cls: "spider", text: `Walking to ${q(ev.target_text)} → ${u(ev.target_url)}` };
    case "link_inspected": return { tag: "SPIDER", cls: "spider", text: `Inspected ${q(ev.text)} · crawler state: ${esc(STATE_LABEL[ev.state] || ev.state)}` };
    case "spider_scrolling": return { tag: "SPIDER", cls: "spider", text: `Scrolling to the link (y ${fmt(ev.to_y)})` };
    case "spider_landing": return { tag: "SPIDER", cls: "spider", text: "Landed on the page" };
    case "spider_scanning": return { tag: "SPIDER", cls: "spider", text: `Scanned ${fmt(ev.anchors)} measured links` };
    case "page_completed": return { tag: "SPIDER", cls: "spider", text: `Collected the crawler's extraction · ${fmt(ev.discovered)} links queued from this page` };
    case "spider_returning": return { tag: "SPIDER", cls: "spider", text: `Returning to ${u(ev.url)} to reach the next link` };
    case "navigation_started": return { tag: "BROWSER", cls: "browser", text: ev.kind === "follow" ? `Following ${q(ev.via_text)} → ${u(ev.url)}` : ev.kind === "seed" ? `Opening seed ${u(ev.url)}` : `Jumping to ${u(ev.url)} (not linked from the visible page)` };
    case "navigation_completed": return { tag: "BROWSER", cls: "browser", text: `${ev.page.revisit ? "Back on" : "Loaded"} ${u(ev.page.url)} · HTTP ${ev.page.status ?? "–"}${ev.page.load_ms ? " · " + fmtMs(ev.page.load_ms) : ""}` };
    case "page_failed": return { tag: "ERROR", cls: "error", text: `Browser couldn't load ${u(ev.page.url)} — ${esc(ev.page.error || "")}` };
    case "dom_analyzed": return { tag: "DOM", cls: "dom", text: `Measured ${fmt(ev.measured)} visible links of ${fmt(ev.anchors)} anchors` };
    case "links_deferred": return { tag: "CRAWLER", cls: "warn", text: `Moved ${fmt(ev.count)} link${ev.count === 1 ? "" : "s"} that aren't visible on the page (menus, language lists…) to the back of the crawler's queue` };
    case "links_discovered": return { tag: "CRAWLER", cls: "crawler", text: `+${fmt(ev.urls.length)} URLs from this page added to the crawl queue` };
    case "extraction_completed": {
      const c = ev.crawler || {};
      if (ev.outcome === "page_skipped") return { tag: "CRAWLER", cls: "warn", text: `Crawler skipped ${u(ev.url)} — ${esc(c.status || "")}` };
      if (ev.outcome === "page_fetch_failed") return { tag: "CRAWLER", cls: "error", text: `Crawler failed ${u(ev.url)} — ${esc(String(c.error || "").slice(0, 120))}` };
      return { tag: "CRAWLER", cls: "crawler", text: `Extracted ${c.title ? q(c.title) : u(ev.url)} · ${c.http_status ?? "–"} · ${c.bytes != null ? fmtBytes(c.bytes) : "–"} · ${fmt(c.links_total)} links` };
    }
    case "seed_redirected": return { tag: "BROWSER", cls: "browser", text: `${u(ev.requested)} redirects to ${u(ev.url)} — crawling from there so the crawl stays on the right site` };
    case "crawl_delay": return { tag: "CRAWLER", cls: "warn", text: `${esc(ev.host)}'s robots.txt asks for ${fmt(ev.seconds)} s between requests — the crawler waits before fetching` };
    case "link_blocked": return { tag: "BLOCKED", cls: "warn", text: `${u(ev.url)} — ${esc(ev.reason)}` };
    case "navigation_blocked": return { tag: "BLOCKED", cls: "warn", text: `Browser request refused: ${u(ev.url)} — ${esc(ev.reason)}` };
    case "link_not_rendered": return { tag: "BROWSER", cls: "warn", text: `${u(ev.url)}: ${esc(ev.note)}` };
    case "crawl_error": return { tag: "ERROR", cls: "error", text: `${esc(ev.source)}: ${esc(ev.error)}` };
    case "crawl_finished": return { tag: "CRAWLER", cls: "crawler", text: `Crawl ${esc(ev.status)} · ${fmt(ev.stats?.fetched)} pages fetched${ev.note ? " · " + esc(ev.note) : ""}` };
    case "crawler:discovered": return { tag: "CRAWLER", cls: "crawler", text: `Discovered ${fmt(ev.n)} URL${ev.n === 1 ? "" : "s"}${ev.parent ? ` on ${u(ev.parent)}` : ""}` };
    case "crawler:page_fetch_started": return { tag: "CRAWLER", cls: "crawler", text: `W${ev.worker ?? "?"} fetching ${u(ev.url)}` };
    case "crawler:page_fetch_completed": return { tag: "CRAWLER", cls: "crawler", text: `Fetched ${u(ev.url)} · ${ev.http_status ?? "–"}` };
    case "crawler:page_fetch_failed": return { tag: "CRAWLER", cls: "error", text: `Fetch failed ${u(ev.url)}` };
    case "crawler:page_skipped": return { tag: "CRAWLER", cls: "warn", text: `Skipped ${u(ev.url)} — ${esc(ev.status || "")}` };
    case "crawler:crawl_started": return { tag: "CRAWLER", cls: "crawler", text: `Crawl started · depth ≤ ${ev.max_depth} · ≤ ${ev.max_pages} pages · ${ev.concurrency} worker${ev.concurrency === 1 ? "" : "s"}` };
    case "crawler:crawl_paused": return { tag: "CRAWLER", cls: "warn", text: "Crawl paused" };
    case "crawler:crawl_resumed": return { tag: "CRAWLER", cls: "crawler", text: "Crawl resumed" };
    case "crawler:crawl_completed":
    case "crawler:crawl_stopped":
    case "crawler:crawl_failed": return { tag: "CRAWLER", cls: ev.type.endsWith("failed") ? "error" : "crawler", text: `Crawl ${ev.type.split("_").pop()} · ${fmt(ev.processed)} processed` };
    default: return null;
  }
}

// ------------------------------------------------------------------ template
function template(prefs) {
  const vpOpts = VIEWPORTS.map((v) => `<option value="${v.id}">${v.label}</option>`).join("");
  return `
  <div class="xp">
    <section class="xp-window panel">
      <div class="xp-chrome">
        <span class="xp-dots" aria-hidden="true"><i></i><i></i><i></i></span>
        <div class="xp-urlbar" title="Current page in the controlled browser">
          <span class="xp-lock" id="xp-lock" hidden>${icon("lock")}</span>
          <span class="xp-url mono" id="xp-url">about:blank</span>
        </div>
        <span class="xp-mode" id="xp-mode">Not connected</span>
        <span class="conn xp-conn" id="xp-conn" data-state="idle"><i></i><b>idle</b></span>
        <a class="icon-btn" id="xp-open" target="_blank" rel="noopener noreferrer" title="Open the current URL in a new tab" aria-disabled="true">${icon("external")}</a>
      </div>
      <div class="xp-progress" id="xp-progress"><i></i></div>
      <div class="xp-stage" id="xp-stage">
        <div class="xp-screen" id="xp-screen">
          <canvas id="xp-frame" class="xp-frame" width="1280" height="800" aria-label="Live view of the target page"></canvas>
          <canvas id="xp-overlay" class="xp-overlay" aria-hidden="true"></canvas>
          <div class="xp-bubble" id="xp-bubble" hidden></div>
          <div class="xp-blank" id="xp-blank"><span>${icon("browser")}</span></div>
          <div class="xp-notice" id="xp-notice" hidden></div>
          <div class="xp-scroll mono" id="xp-scroll"></div>
        </div>
        <div class="xp-start" id="xp-start" hidden>
          <form class="xp-form panel" id="xp-form">
            <div class="xp-form-head">
              <span class="xp-form-ico">${icon("spider")}</span>
              <div><h2>Live Spider Explorer</h2><p class="muted">Open a real page in a server-side browser and watch the spider walk to the links the crawler follows.</p></div>
            </div>
            <label class="field"><span>Start URL</span>
              <input class="input" name="url" type="text" inputmode="url" autocomplete="url" spellcheck="false" required placeholder="example.com, https://en.wikipedia.org/wiki/Spider…" value="https://en.wikipedia.org/wiki/Artificial_intelligence" />
            </label>
            <div class="xp-modes">
              <label class="xp-mode-opt"><input type="radio" name="mode" value="interactive" checked />
                <span><b>Interactive browser crawl</b><small>One crawler worker. Before each fetch the browser walks to the real link and follows it; the crawler then fetches and extracts that page. Links not visible on the page wait at the back of the crawler's queue.</small></span></label>
              <label class="xp-mode-opt"><input type="radio" name="mode" value="standard" />
                <span><b>Standard crawl</b><small>The crawler runs at full speed with parallel workers. The browser follows behind, showing pages the crawler has already fetched.</small></span></label>
            </div>
            <div class="xp-form-row">
              <label class="field"><span>Max pages</span><input class="input" name="pages" type="number" min="1" max="200" value="12" /></label>
              <label class="field"><span>Max depth</span><input class="input" name="depth" type="number" min="0" max="5" value="1" /></label>
              <label class="field"><span>Viewport</span><select class="select" name="viewport">${vpOpts}</select></label>
            </div>
            <p class="faint xp-fine">robots.txt and the crawl's domain scope apply. The browser refuses private and internal network addresses, and never runs scripts you supply.</p>
            <div class="xp-form-actions"><button class="btn btn-primary" id="xp-go" type="submit">Release the spider</button></div>
            <div class="notice warn" id="xp-start-note" hidden></div>
            <div id="xp-sessions"></div>
          </form>
        </div>
      </div>
    </section>

    <aside class="xp-side">
      <section class="panel xp-card"><div class="panel-head"><h2>Current page</h2></div><div class="panel-body" id="xp-page"></div></section>
      <section class="panel xp-card"><div class="panel-head"><h2>Spider activity</h2></div><div class="panel-body" id="xp-spider"></div></section>
      <section class="panel xp-card" id="xp-workers-panel" hidden><div class="panel-head"><h2>Background workers</h2><span class="spacer"></span><span class="faint" style="font-size:11px">fetching in parallel</span></div><div class="panel-body" id="xp-workers"></div></section>
      <section class="panel xp-card"><div class="panel-head"><h2>Discovered links</h2><span class="spacer"></span><span class="faint mono" style="font-size:11px" id="xp-children-count"></span></div><div class="panel-body" id="xp-children"></div></section>
      <section class="panel xp-card"><div class="panel-head"><h2>Extracted data</h2></div><div class="panel-body" id="xp-extract"></div></section>
    </aside>

    <section class="xp-dock panel">
      <div class="xp-controls">
        <div class="xp-group" role="group" aria-label="Crawl job">
          <span class="eyebrow">Crawl job</span>
          <button class="btn btn-sm btn-warn" id="xp-pause" type="button" disabled>${icon("pause")}Pause</button>
          <button class="btn btn-sm btn-ok" id="xp-resume" type="button" disabled>${icon("play")}Resume</button>
          <button class="btn btn-sm btn-danger" id="xp-stop" type="button" disabled>${icon("stop")}Stop</button>
          <span class="pill s-idle" id="xp-status">idle</span>
          <span class="faint mono" id="xp-crawl-link" style="font-size:11px"></span>
        </div>
        <div class="xp-group" role="group" aria-label="Spider animation">
          <span class="eyebrow">Spider view</span>
          <label class="chip xp-toggle"><input type="checkbox" id="xp-anim" ${prefs.anim ? "checked" : ""} />animate</label>
          <label class="xp-speed"><span class="faint">speed</span><input type="range" id="xp-speed" min="0.5" max="3" step="0.25" value="${prefs.speed}" /><b class="mono" id="xp-speed-v">${prefs.speed}×</b></label>
          <label class="chip xp-toggle"><input type="checkbox" id="xp-hl" ${prefs.highlight ? "checked" : ""} />link highlights</label>
          <label class="chip xp-toggle"><input type="checkbox" id="xp-details" ${prefs.details ? "checked" : ""} />extraction details</label>
          <select class="select select-sm" id="xp-vp" aria-label="Browser viewport size" style="width:auto">${vpOpts}</select>
        </div>
        <div class="xp-group xp-group-end">
          <button class="btn btn-sm" id="xp-new" type="button">${icon("plus")}New</button>
          <button class="btn btn-sm btn-ghost" id="xp-end" type="button" title="Stop the crawl and close the browser">${icon("x")}End session</button>
        </div>
      </div>
      <div class="xp-counters">
        <div><span>URLs discovered</span><b id="xp-c-disc">0</b></div>
        <div><span>Pages fetched</span><b id="xp-c-fetched">0</b></div>
        <div><span>Records extracted</span><b id="xp-c-extracted">0</b></div>
        <div><span>Shown in browser</span><b id="xp-c-shown">0</b></div>
        <div><span>Failed / skipped</span><b id="xp-c-other">0 / 0</b></div>
        <div class="xp-lag faint" id="xp-lag" hidden></div>
        <div class="xp-legend">
          <span><i style="--c:var(--green);border-width:0 0 2px;border-radius:0"></i>queued by crawler</span>
          <span><i style="--c:var(--purple)"></i>crawled</span>
          <span><i style="--c:var(--amber)"></i>skipped</span>
          <span><i style="--c:var(--red)"></i>failed</span>
        </div>
      </div>
      <div class="xp-tl" id="xp-tl" role="log" aria-live="off" aria-label="Live crawl timeline"></div>
    </section>
  </div>`;
}
