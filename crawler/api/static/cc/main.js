// WebSpider command center — application shell.
//
// Owns routing between views (the Live Explorer is the home page), the crawl
// that the analytics and history pages focus on, API connection status, and
// global search over stored pages. Views are plain modules mounted into <main>.

import { api } from "./api.js";
import { openInspector, closeInspector } from "./inspector.js";
import { openNewCrawl } from "./newcrawl.js";
import {
  $, $$, Emitter, applyMotionPref, confirmDialog, debounce, esc, hydrateIcons, icon,
  shortUrl, toast,
} from "./util.js";

import explorerView from "./views/explorer.js";
import observatoryView from "./views/observatory.js";
import historyView from "./views/history.js";
import settingsView from "./views/settings.js";

const VIEWS = [explorerView, observatoryView, historyView, settingsView];
const NAV = VIEWS.filter((v) => v.id !== "settings");
const DEFAULT_ROUTE = "explorer";

class App extends Emitter {
  constructor() {
    super();
    // The crawl the analytics/history pages focus on. Nothing is simulated or
    // replayed here: the Live Explorer streams its own session over a socket.
    this.session = { mode: "none", crawlId: null, meta: null };
    this.crawls = [];
    this.liveStates = [];
    this.apiOnline = true;
    this.route = { id: DEFAULT_ROUTE, params: {} };
    this._unmount = null;
    this._seq = 0;
  }

  // ---- focused crawl ------------------------------------------------------------
  async selectCrawl(id) {
    const seq = ++this._seq;
    let meta;
    try {
      meta = await api.crawl(id);
    } catch (e) {
      toast("Couldn't open crawl", e.message, "err");
      return;
    }
    if (seq !== this._seq) return;
    closeInspector();
    this.session = { mode: isRunning(meta) ? "live" : "archive", crawlId: id, meta };
    this._renderChrome();
    this.emit("session", this.session);
  }

  async autoAttach() {
    const seq = this._seq;
    await this.refreshCrawls();
    if (seq !== this._seq || this.session.crawlId != null) return;
    const live = this.liveStates[0]?.crawl_id;
    const running = this.crawls.find(isRunning);
    const target = live ?? running?.id ?? this.crawls[0]?.id;
    if (target != null) await this.selectCrawl(target);
    else this._renderChrome();
  }

  // ---- control actions ----------------------------------------------------------
  async control(action, id = this.session.crawlId) {
    if (id == null) return;
    try {
      if (action === "stop") {
        const ok = await confirmDialog({ title: `Stop crawl #${id}?`, message: "In-flight requests are cancelled and the crawl is marked stopped. Stored pages are kept. This can't be resumed.", confirmLabel: "Stop crawl", danger: true });
        if (!ok) return;
        await api.stopCrawl(id);
        toast("Stop requested", `Crawl #${id}`, "warn");
      } else if (action === "pause") {
        await api.pauseCrawl(id);
        toast("Crawl paused", "In-flight requests will finish; no new fetches start.", "warn");
      } else if (action === "resume") {
        await api.resumeCrawl(id);
        toast("Crawl resumed", `Crawl #${id}`, "ok");
      }
      await this.refreshMeta();
      this.refreshCrawls();
    } catch (e) {
      toast(`Couldn't ${action} crawl`, e.message, "err", 6000);
    }
  }

  async refreshMeta() {
    const s = this.session;
    if (s.crawlId == null) return;
    try {
      const meta = await api.crawl(s.crawlId);
      if (this.session !== s) return;
      s.meta = meta;
      s.mode = isRunning(meta) ? "live" : "archive";
      this._renderChrome();
      this.emit("meta", meta);
    } catch {}
  }

  async refreshCrawls() {
    try {
      const [crawls, live] = await Promise.all([api.crawls(100), api.live()]);
      this.crawls = crawls;
      this.liveStates = live;
      if (!this.apiOnline) toast("Reconnected", "Crawler API is reachable again", "ok", 2500);
      this.apiOnline = true;
      // a crawl started elsewhere (CLI, another tab) while we sit on an archive
      const s = this.session;
      const newLive = live.find((l) => l.crawl_id !== s.crawlId);
      if (newLive && s.mode === "archive" && this._lastPrompted !== newLive.crawl_id) {
        this._lastPrompted = newLive.crawl_id;
        this.selectCrawl(newLive.crawl_id);
        toast(`Following crawl #${newLive.crawl_id}`, "A new crawl started — switched to its live stream.", "info");
      }
    } catch {
      if (this.apiOnline) toast("API unreachable", "Retrying in the background…", "err", 3500);
      this.apiOnline = false;
    }
    this._renderSide();
    this._renderConn();
    this.emit("crawls", this.crawls);
  }

  openInspector(target) { openInspector(this, target); }
  newCrawl() { openNewCrawl(this); }

  // ---- routing --------------------------------------------------------------------
  navigate(id, params = {}) {
    const q = new URLSearchParams(params).toString();
    const hash = `#/${id}${q ? "?" + q : ""}`;
    if (location.hash === hash) this._route();
    else location.hash = hash;
  }

  _route() {
    const m = /^#\/([\w-]+)(?:\?(.*))?$/.exec(location.hash || "");
    const id = m && VIEWS.some((v) => v.id === m[1]) ? m[1] : DEFAULT_ROUTE;
    const params = Object.fromEntries(new URLSearchParams(m?.[2] || ""));
    const view = VIEWS.find((v) => v.id === id);
    if (this._unmount) { try { this._unmount(); } catch (e) { console.error(e); } }
    this._unmount = null;
    this.route = { id, params };
    const main = $("#main");
    main.innerHTML = "";
    main.scrollTop = 0;
    const el = document.createElement("div");
    el.className = "view" + (view.fill ? " view-fill" : "");
    main.append(el);
    try {
      this._unmount = view.mount(el, this, params) || null;
    } catch (e) {
      console.error(e);
      el.innerHTML = `<div class="panel"><div class="empty"><span data-icon="alert"></span><h3>This view failed to render</h3><p>${esc(e.message)}</p></div></div>`;
      hydrateIcons(el);
    }
    $("#page-title").textContent = view.title;
    document.title = `${view.title} · WebSpider`;
    for (const b of $$(".nav-item")) b.classList.toggle("is-active", b.dataset.route === id);
    $("#shell").classList.remove("nav-open");
    $("#scrim").hidden = true;
  }

  // ---- chrome -------------------------------------------------------------------------
  _renderChrome() {
    const s = this.session;
    const badge = $("#mode-badge");
    const labels = { live: "Live", archive: "Archive" };
    badge.hidden = !labels[s.mode];
    badge.textContent = labels[s.mode] || "";
    badge.className = `mode-badge m-${s.mode}`;
    const job = $("#active-job");
    const label = $("#active-job-label");
    if (s.crawlId != null) label.textContent = `#${s.crawlId} · ${shortUrl(s.meta?.seeds?.[0] || s.meta?.name || "", 32)}`;
    else label.textContent = "no crawl";
    job.classList.toggle("is-live", s.mode === "live");
    this._renderSide();
    this._renderConn();
  }

  _renderSide() {
    const running = this.liveStates.length;
    $("#side-running").textContent = String(running);
    const st = $("#side-crawler-state");
    const paused = this.liveStates.some((l) => l.paused) && this.liveStates.every((l) => l.paused);
    const state = !this.apiOnline ? "failed" : running ? (paused ? "paused" : "running") : "idle";
    st.textContent = !this.apiOnline ? "offline" : running ? (paused ? "paused" : "crawling") : "idle";
    st.className = `pill s-${state}`;
    const hist = $('.nav-item[data-route="history"] .nav-count');
    if (hist) hist.textContent = this.crawls.length ? String(this.crawls.length) : "";
  }

  _renderConn() {
    let cls = "idle", text = "API connected";
    if (!this.apiOnline) { cls = "error"; text = "API offline"; }
    else if (this.liveStates.length) { cls = "open"; text = "crawler active"; }
    for (const el of [$("#side-conn"), $("#top-conn")]) {
      el.className = `conn ${el.id === "top-conn" ? "conn-top " : ""}c-${cls}`;
      el.querySelector("b").textContent = text;
    }
    $("#top-conn").title = `Crawler API: ${text}`;
  }

  _buildNav() {
    const nav = $("#nav");
    nav.innerHTML = NAV.map((v) => `<button class="nav-item" type="button" data-route="${v.id}"><span class="nav-ico">${icon(v.icon)}</span><span>${esc(v.title)}</span>${v.id === "history" ? '<span class="nav-count"></span>' : ""}</button>`).join("");
    for (const b of $$(".nav-item")) b.addEventListener("click", () => this.navigate(b.dataset.route));
  }

  _bindSearch() {
    const input = $("#search-input");
    const box = $("#search-results");
    let items = [];
    let hl = -1;
    const close = () => { box.hidden = true; hl = -1; };
    const choose = (it) => {
      close();
      input.blur();
      this.openInspector({ url: it.url, docId: it.id });
    };
    const run = debounce(async () => {
      const q = input.value.trim();
      if (!q) return close();
      let docs = [];
      try { docs = (await api.documents({ q, limit: 10 })).items; } catch {}
      if (input.value.trim() !== q) return;
      items = docs.map((d) => ({ id: d.id, url: d.url, title: d.title, group: "Stored pages" }));
      if (!items.length) {
        box.innerHTML = `<div class="search-group eyebrow">No matches for “${esc(q)}”</div>`;
      } else {
        let group = "";
        box.innerHTML = items.map((it, i) => {
          const g = it.group !== group ? `<div class="search-group eyebrow">${esc((group = it.group))}</div>` : "";
          return `${g}<button class="search-item" role="option" data-i="${i}"><span class="u trunc">${esc(shortUrl(it.url, 80))}</span>${it.title ? `<span class="t trunc">${esc(it.title)}</span>` : ""}</button>`;
        }).join("");
      }
      box.hidden = false;
      hl = -1;
      for (const b of $$(".search-item", box)) b.addEventListener("mousedown", (e) => { e.preventDefault(); choose(items[+b.dataset.i]); });
    }, 180);
    input.addEventListener("input", run);
    input.addEventListener("focus", () => { if (input.value.trim()) run(); });
    input.addEventListener("blur", () => setTimeout(close, 120));
    input.addEventListener("keydown", (e) => {
      const btns = $$(".search-item", box);
      if (e.key === "ArrowDown" || e.key === "ArrowUp") {
        e.preventDefault();
        if (!btns.length) return;
        hl = (hl + (e.key === "ArrowDown" ? 1 : -1) + btns.length) % btns.length;
        btns.forEach((b, i) => b.classList.toggle("is-hl", i === hl));
      } else if (e.key === "Enter" && items.length) {
        choose(items[Math.max(0, hl)]);
      } else if (e.key === "Escape") { input.value = ""; close(); input.blur(); }
    });
    document.addEventListener("keydown", (e) => {
      if (e.key === "/" && !/input|textarea|select/i.test(document.activeElement?.tagName || "") && !document.querySelector(".modal-backdrop")) {
        e.preventDefault();
        input.focus();
      }
    });
  }

  start() {
    applyMotionPref();
    this._buildNav();
    hydrateIcons(document);
    this._bindSearch();
    $("#new-crawl-btn").addEventListener("click", () => this.newCrawl());
    $("#active-job").addEventListener("click", () => this.session.crawlId != null && this.navigate("history", { crawl: this.session.crawlId }));
    $(".nav-settings").addEventListener("click", () => this.navigate("settings"));
    $("#menu-btn").addEventListener("click", () => { $("#shell").classList.add("nav-open"); $("#scrim").hidden = false; });
    $("#scrim").addEventListener("click", () => { $("#shell").classList.remove("nav-open"); $("#scrim").hidden = true; });
    window.addEventListener("hashchange", () => this._route());
    this._route();
    this.autoAttach();
    setInterval(() => this.refreshCrawls(), 5000);
    setInterval(() => { if (this.session.mode === "live") this.refreshMeta(); }, 3000);
  }
}

function isRunning(c) {
  return c.status === "running" || c.status === "paused" || c.status === "pending";
}

const app = new App();
window.webspider = app; // handy for debugging from the console
app.start();
