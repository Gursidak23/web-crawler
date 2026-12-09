// Shared helpers: DOM, formatting, icons, toasts, modals, preferences.

export const $ = (sel, root = document) => root.querySelector(sel);
export const $$ = (sel, root = document) => Array.from(root.querySelectorAll(sel));

export const esc = (s) =>
  String(s == null ? "" : s).replace(/[&<>"']/g, (c) => ({
    "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
  })[c]);

/** Tagged template that escapes interpolations unless wrapped with raw(). */
export function html(strings, ...values) {
  let out = "";
  strings.forEach((s, i) => {
    out += s;
    if (i < values.length) {
      const v = values[i];
      if (v == null || v === false) return;
      if (Array.isArray(v)) out += v.map((x) => (x && x.__raw ? x.s : esc(x))).join("");
      else out += v && v.__raw ? v.s : esc(v);
    }
  });
  return { __raw: true, s: out };
}
export const raw = (s) => ({ __raw: true, s: String(s) });
export function render(el, tpl) {
  el.innerHTML = tpl && tpl.__raw ? tpl.s : String(tpl ?? "");
  hydrateIcons(el);
  return el;
}
export function h(tag, attrs = {}, children = []) {
  const el = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs)) {
    if (v == null || v === false) continue;
    if (k === "class") el.className = v;
    else if (k === "text") el.textContent = v;
    else if (k.startsWith("on")) el.addEventListener(k.slice(2), v);
    else el.setAttribute(k, v === true ? "" : v);
  }
  for (const c of [].concat(children)) if (c != null) el.append(c);
  return el;
}

// ---- formatting ------------------------------------------------------------
export const fmt = (n) => (n == null || Number.isNaN(n) ? "–" : Math.round(n).toLocaleString());
export function fmtCompact(n) {
  if (n == null) return "–";
  const a = Math.abs(n);
  if (a >= 1e6) return (n / 1e6).toFixed(a >= 1e7 ? 0 : 1) + "M";
  if (a >= 1e4) return (n / 1e3).toFixed(a >= 1e5 ? 0 : 1) + "k";
  return Math.round(n).toLocaleString();
}
export const fmtMs = (ms) =>
  ms == null ? "–" : ms >= 1000 ? (ms / 1000).toFixed(ms >= 10000 ? 0 : 2) + "s" : Math.round(ms) + "ms";
export const fmtPct = (r) => (r == null ? "–" : (r * 100).toFixed(r >= 0.995 || r === 0 ? 0 : 1) + "%");
export function fmtBytes(b) {
  if (b == null) return "–";
  if (b < 1024) return b + " B";
  if (b < 1024 * 1024) return (b / 1024).toFixed(1) + " KB";
  return (b / 1024 / 1024).toFixed(1) + " MB";
}
export function fmtDuration(sec) {
  if (sec == null || sec < 0) return "–";
  sec = Math.floor(sec);
  const h = Math.floor(sec / 3600), m = Math.floor((sec % 3600) / 60), s = sec % 60;
  if (h) return `${h}h ${String(m).padStart(2, "0")}m`;
  if (m) return `${m}m ${String(s).padStart(2, "0")}s`;
  return `${s}s`;
}
export function fmtClock(ts) {
  if (ts == null) return "–";
  const d = new Date(ts * 1000);
  return d.toLocaleTimeString([], { hour12: false }) + "." + String(d.getMilliseconds()).padStart(3, "0").slice(0, 1);
}
export function fmtDate(ts) {
  if (ts == null) return "–";
  const d = typeof ts === "number" ? new Date(ts * 1000) : new Date(ts);
  if (Number.isNaN(d.getTime())) return "–";
  return d.toLocaleString([], { month: "short", day: "numeric", hour: "2-digit", minute: "2-digit", second: "2-digit", hour12: false });
}
export function fmtAgo(ts) {
  if (ts == null) return "–";
  const d = Date.now() / 1000 - ts;
  if (d < 5) return "just now";
  if (d < 60) return Math.floor(d) + "s ago";
  if (d < 3600) return Math.floor(d / 60) + "m ago";
  if (d < 86400) return Math.floor(d / 3600) + "h ago";
  return Math.floor(d / 86400) + "d ago";
}
export const isoToTs = (iso) => (iso ? Date.parse(iso) / 1000 : null);

export function shortUrl(url, max = 64) {
  if (!url) return "";
  let s = url.replace(/^https?:\/\//, "");
  if (s.length > max) s = s.slice(0, max - 20) + "…" + s.slice(-19);
  return s;
}
export function urlPath(url) {
  try {
    const u = new URL(url);
    return (u.pathname + u.search) || "/";
  } catch {
    return url;
  }
}
export function hostOf(url) {
  try { return new URL(url).host; } catch { return ""; }
}
export function statusClass(s) {
  if (s == null) return "";
  return "c" + String(s)[0];
}
export function statusCode(s) {
  if (s == null) return '<span class="faint mono">–</span>';
  return `<span class="status-code ${statusClass(s)}">${esc(s)}</span>`;
}

export const STATE_META = {
  queued: { label: "Queued", color: "#398BFF" },
  discovered: { label: "Discovered", color: "#5b6f8c" },
  fetching: { label: "Fetching", color: "#29D9FF" },
  ok: { label: "Crawled", color: "#28DFA0" },
  failed: { label: "Failed", color: "#FF5268" },
  skipped: { label: "Skipped", color: "#62748B" },
  blocked: { label: "Blocked", color: "#FFB547" },
  unvisited: { label: "Unvisited", color: "#3a4a63" },
  external: { label: "External", color: "#9B72FF" },
};
export function stateTag(state) {
  const m = STATE_META[state] || { label: state, color: "#9aaac0" };
  return `<span class="state-tag" style="color:${m.color};background:${m.color}1a;border:1px solid ${m.color}55">${esc(m.label)}</span>`;
}

// ---- icons (1.5px stroke, 24 grid) -----------------------------------------
const P = {
  command: '<path d="M3 3h7v9H3zM14 3h7v5h-7zM14 12h7v9h-7zM3 16h7v5H3z"/>',
  network: '<circle cx="12" cy="5" r="2"/><circle cx="5" cy="18" r="2"/><circle cx="19" cy="18" r="2"/><circle cx="12" cy="12" r="1.6"/><path d="M12 7v3.4M10.7 13.2l-4.3 3.4M13.3 13.2l4.3 3.4M7 18h10"/>',
  factory: '<path d="M2 20h20M4 20V10l5 3V10l5 3V6h3v14M17 6V3h2v3"/><path d="M7 17h2M12 17h2"/>',
  dna: '<path d="M7 3c0 6 10 6 10 12s-10 6-10 6M17 3c0 6-10 6-10 12s10 6 10 6"/><path d="M8.5 6h7M8.5 18h7M10 9.5h4M10 14.5h4"/>',
  observatory: '<path d="M3 20h18M5 20V12M10 20V6M15 20v-9M20 20V9"/>',
  history: '<path d="M3 12a9 9 0 1 0 3-6.7L3 8"/><path d="M3 3v5h5M12 7v5l3 2"/>',
  settings: '<circle cx="12" cy="12" r="3"/><path d="M19.4 15a1.7 1.7 0 0 0 .3 1.8l.1.1a2 2 0 1 1-2.8 2.8l-.1-.1a1.7 1.7 0 0 0-1.8-.3 1.7 1.7 0 0 0-1 1.5V21a2 2 0 1 1-4 0v-.1a1.7 1.7 0 0 0-1.1-1.5 1.7 1.7 0 0 0-1.8.3l-.1.1a2 2 0 1 1-2.8-2.8l.1-.1a1.7 1.7 0 0 0 .3-1.8 1.7 1.7 0 0 0-1.5-1H3a2 2 0 1 1 0-4h.1a1.7 1.7 0 0 0 1.5-1.1 1.7 1.7 0 0 0-.3-1.8l-.1-.1a2 2 0 1 1 2.8-2.8l.1.1a1.7 1.7 0 0 0 1.8.3H9a1.7 1.7 0 0 0 1-1.5V3a2 2 0 1 1 4 0v.1a1.7 1.7 0 0 0 1 1.5 1.7 1.7 0 0 0 1.8-.3l.1-.1a2 2 0 1 1 2.8 2.8l-.1.1a1.7 1.7 0 0 0-.3 1.8V9a1.7 1.7 0 0 0 1.5 1H21a2 2 0 1 1 0 4h-.1a1.7 1.7 0 0 0-1.5 1z"/>',
  search: '<circle cx="11" cy="11" r="7"/><path d="m20 20-3.5-3.5"/>',
  plus: '<path d="M12 5v14M5 12h14"/>',
  menu: '<path d="M4 6h16M4 12h16M4 18h16"/>',
  close: '<path d="M6 6l12 12M18 6 6 18"/>',
  play: '<path d="M7 4.5v15l12-7.5z"/>',
  pause: '<path d="M8 5v14M16 5v14"/>',
  stop: '<rect x="6" y="6" width="12" height="12" rx="1"/>',
  reset: '<path d="M3 12a9 9 0 1 0 3-6.7L3 8"/><path d="M3 3v5h5"/>',
  zoomin: '<circle cx="11" cy="11" r="7"/><path d="m20 20-3.5-3.5M11 8v6M8 11h6"/>',
  zoomout: '<circle cx="11" cy="11" r="7"/><path d="m20 20-3.5-3.5M8 11h6"/>',
  fit: '<path d="M4 9V4h5M20 9V4h-5M4 15v5h5M20 15v5h-5"/>',
  target: '<circle cx="12" cy="12" r="8"/><circle cx="12" cy="12" r="3"/><path d="M12 2v3M12 19v3M2 12h3M19 12h3"/>',
  external: '<path d="M14 4h6v6M20 4l-9 9M18 14v5a1 1 0 0 1-1 1H5a1 1 0 0 1-1-1V7a1 1 0 0 1 1-1h5"/>',
  copy: '<rect x="9" y="9" width="11" height="11" rx="2"/><path d="M5 15V5a1 1 0 0 1 1-1h9"/>',
  download: '<path d="M12 4v11M7 10l5 5 5-5M4 20h16"/>',
  globe: '<circle cx="12" cy="12" r="9"/><path d="M3 12h18M12 3c3 3.5 3 14.5 0 18M12 3c-3 3.5-3 14.5 0 18"/>',
  check: '<path d="m5 12 5 5 9-10"/>',
  alert: '<path d="M12 3 2 20h20z"/><path d="M12 10v4M12 17v.5"/>',
  info: '<circle cx="12" cy="12" r="9"/><path d="M12 11v6M12 7.5v.5"/>',
  file: '<path d="M6 3h8l4 4v14H6z"/><path d="M14 3v4h4M9 12h6M9 16h6"/>',
  link: '<path d="M10 14a4 4 0 0 0 5.7 0l3-3a4 4 0 0 0-5.7-5.7l-1 1"/><path d="M14 10a4 4 0 0 0-5.7 0l-3 3a4 4 0 0 0 5.7 5.7l1-1"/>',
  clock: '<circle cx="12" cy="12" r="9"/><path d="M12 7v5l3 2"/>',
  cpu: '<rect x="6" y="6" width="12" height="12" rx="1"/><path d="M9 2v4M15 2v4M9 18v4M15 18v4M2 9h4M2 15h4M18 9h4M18 15h4"/>',
  db: '<ellipse cx="12" cy="5" rx="8" ry="3"/><path d="M4 5v14c0 1.7 3.6 3 8 3s8-1.3 8-3V5M4 12c0 1.7 3.6 3 8 3s8-1.3 8-3"/>',
  layers: '<path d="m12 3 9 5-9 5-9-5z"/><path d="m3 13 9 5 9-5"/>',
  activity: '<path d="M3 12h4l3-8 4 16 3-8h4"/>',
  x: '<path d="M6 6l12 12M18 6 6 18"/>',
  flask: '<path d="M9 3h6M10 3v6L4.5 18.5A1.7 1.7 0 0 0 6 21h12a1.7 1.7 0 0 0 1.5-2.5L14 9V3"/><path d="M7 15h10"/>',
  eye: '<path d="M2 12s3.5-7 10-7 10 7 10 7-3.5 7-10 7S2 12 2 12z"/><circle cx="12" cy="12" r="3"/>',
  spider: '<circle cx="12" cy="13" r="3"/><circle cx="12" cy="8.5" r="1.8"/><path d="M9.2 12 4 9l-1-4M9.2 14 4 15l-1 4M14.8 12 20 9l1-4M14.8 14 20 15l1 4M10 10.5 6 6 5 3M14 10.5 18 6l1-3"/>',
  filter: '<path d="M3 5h18l-7 8v6l-4 2v-8z"/>',
  browser: '<rect x="3" y="4" width="18" height="16" rx="2"/><path d="M3 9h18M6.5 6.5h.01M9.5 6.5h.01"/>',
  lock: '<rect x="5" y="11" width="14" height="10" rx="2"/><path d="M8 11V8a4 4 0 0 1 8 0v3"/>',
  back: '<path d="M15 5l-7 7 7 7"/>',
  forward: '<path d="M9 5l7 7-7 7"/>',
  bolt: '<path d="M13 2 4 14h7l-1 8 9-12h-7z"/>',
  sun: '<circle cx="12" cy="12" r="4"/>',
};
export function icon(name) {
  const p = P[name] || P.info;
  const fill = name === "play" ? "currentColor" : "none";
  return `<svg viewBox="0 0 24 24" fill="${fill}" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">${p}</svg>`;
}
export function hydrateIcons(root = document) {
  for (const el of root.querySelectorAll("[data-icon]")) {
    if (!el.firstElementChild) el.innerHTML = icon(el.dataset.icon);
  }
}

// ---- event emitter ---------------------------------------------------------
export class Emitter {
  constructor() { this._h = new Map(); }
  on(type, fn) {
    if (!this._h.has(type)) this._h.set(type, new Set());
    this._h.get(type).add(fn);
    return () => this._h.get(type)?.delete(fn);
  }
  emit(type, payload) {
    for (const fn of this._h.get(type) || []) {
      try { fn(payload); } catch (e) { console.error("[webspider]", e); }
    }
  }
}

// ---- preferences -----------------------------------------------------------
const PREF_KEY = "webspider.prefs.v1";
const DEFAULT_PREFS = {
  motion: "auto", // auto | reduced | full
  quality: "auto", // auto | high | low
  labels: true,
  pacing: "smooth", // smooth | instant
  followSpider: false,
  feedLimit: 400,
  showExternal: true,
};
export const prefs = {
  ...DEFAULT_PREFS,
  ...(() => { try { return JSON.parse(localStorage.getItem(PREF_KEY) || "{}"); } catch { return {}; } })(),
};
export const prefsBus = new Emitter();
export function setPref(key, value) {
  prefs[key] = value;
  try { localStorage.setItem(PREF_KEY, JSON.stringify(prefs)); } catch {}
  applyMotionPref();
  prefsBus.emit("change", { key, value });
}
const mql = window.matchMedia("(prefers-reduced-motion: reduce)");
export function reducedMotion() {
  if (prefs.motion === "reduced") return true;
  if (prefs.motion === "full") return false;
  return mql.matches;
}
export function applyMotionPref() {
  document.body.classList.toggle("reduce-motion", prefs.motion === "reduced");
}

// ---- animated numbers ------------------------------------------------------
export function animateNumber(el, to, format = fmt) {
  const from = Number(el.dataset.v ?? NaN);
  el.dataset.v = String(to);
  if (to == null || Number.isNaN(to)) { el.textContent = format(to); return; }
  if (Number.isNaN(from) || from === to || reducedMotion()) { el.textContent = format(to); return; }
  const start = performance.now();
  const dur = 450;
  const tick = (now) => {
    if (el.dataset.v !== String(to)) return; // superseded
    const t = Math.min(1, (now - start) / dur);
    const e = 1 - Math.pow(1 - t, 3);
    el.textContent = format(from + (to - from) * e);
    if (t < 1) requestAnimationFrame(tick);
  };
  requestAnimationFrame(tick);
}

// ---- toasts -----------------------------------------------------------------
export function toast(title, body = "", kind = "info", ms = 4200) {
  const root = document.getElementById("toasts");
  if (!root) return;
  const ico = { ok: "check", warn: "alert", err: "alert", info: "info" }[kind] || "info";
  const el = h("div", { class: `toast t-${kind}`, role: "status" });
  el.innerHTML = `<span data-icon="${ico}" class="${kind === "ok" ? "ok" : kind === "err" ? "err" : kind === "warn" ? "warn" : "cyan"}"></span><div><b>${esc(title)}</b>${body ? `<span>${esc(body)}</span>` : ""}</div>`;
  hydrateIcons(el);
  root.append(el);
  while (root.children.length > 4) root.firstElementChild.remove();
  setTimeout(() => { el.classList.add("is-out"); setTimeout(() => el.remove(), 260); }, ms);
}

// ---- modal ------------------------------------------------------------------
export function openModal({ title, body, actions = [], size = "", onClose }) {
  const root = document.getElementById("modal-root");
  const backdrop = h("div", { class: "modal-backdrop" });
  const modal = h("div", { class: `modal ${size}`, role: "dialog", "aria-modal": "true", "aria-label": title });
  modal.innerHTML = `<div class="modal-head"><h3>${esc(title)}</h3><button class="icon-btn" data-close aria-label="Close"><span data-icon="close"></span></button></div><div class="modal-body"></div><div class="modal-foot"></div>`;
  const bodyEl = modal.querySelector(".modal-body");
  if (typeof body === "string") bodyEl.innerHTML = body; else if (body) bodyEl.append(body);
  const foot = modal.querySelector(".modal-foot");
  const prevFocus = document.activeElement;
  const close = (result) => {
    backdrop.remove();
    document.removeEventListener("keydown", onKey, true);
    if (prevFocus && prevFocus.focus) prevFocus.focus();
    onClose && onClose(result);
  };
  for (const a of actions) {
    const b = h("button", { class: `btn ${a.kind || ""}`, type: "button", text: a.label });
    b.addEventListener("click", () => a.onClick ? a.onClick(close, b) : close(a.value));
    foot.append(b);
  }
  if (!actions.length) foot.remove();
  const onKey = (e) => {
    if (e.key === "Escape") { e.stopPropagation(); close(undefined); }
    if (e.key === "Tab") {
      const f = modal.querySelectorAll("button, input, select, textarea, [tabindex]:not([tabindex='-1'])");
      if (!f.length) return;
      const first = f[0], last = f[f.length - 1];
      if (e.shiftKey && document.activeElement === first) { e.preventDefault(); last.focus(); }
      else if (!e.shiftKey && document.activeElement === last) { e.preventDefault(); first.focus(); }
    }
  };
  document.addEventListener("keydown", onKey, true);
  modal.querySelector("[data-close]").addEventListener("click", () => close(undefined));
  backdrop.addEventListener("mousedown", (e) => { if (e.target === backdrop) close(undefined); });
  backdrop.append(modal);
  root.append(backdrop);
  hydrateIcons(modal);
  setTimeout(() => (modal.querySelector("[autofocus]") || modal.querySelector(".modal-foot .btn:last-child") || modal).focus?.(), 30);
  return { close, modal, body: bodyEl };
}

export function confirmDialog({ title, message, confirmLabel = "Confirm", danger = false }) {
  return new Promise((resolve) => {
    openModal({
      title,
      size: "sm",
      body: `<p style="margin:0;color:var(--ink-2)">${esc(message)}</p>`,
      actions: [
        { label: "Cancel", kind: "btn-ghost", value: false },
        { label: confirmLabel, kind: danger ? "btn-danger" : "btn-primary", value: true },
      ],
      onClose: (v) => resolve(!!v),
    });
  });
}

// ---- tooltip ----------------------------------------------------------------
export function showTooltip(x, y, content) {
  const tip = document.getElementById("tooltip");
  if (!tip) return;
  tip.innerHTML = content;
  tip.hidden = false;
  const r = tip.getBoundingClientRect();
  const px = Math.min(x + 14, window.innerWidth - r.width - 8);
  const py = y + 14 + r.height > window.innerHeight ? y - r.height - 10 : y + 14;
  tip.style.left = px + "px";
  tip.style.top = py + "px";
}
export function hideTooltip() {
  const tip = document.getElementById("tooltip");
  if (tip) tip.hidden = true;
}

export async function copyText(text) {
  try {
    await navigator.clipboard.writeText(text);
    toast("Copied", shortUrl(text, 56), "ok", 1800);
  } catch {
    toast("Copy failed", "Clipboard is not available in this context", "warn");
  }
}

export function debounce(fn, ms) {
  let t;
  return (...a) => { clearTimeout(t); t = setTimeout(() => fn(...a), ms); };
}
export function throttle(fn, ms) {
  let last = 0, t;
  return (...a) => {
    const now = Date.now();
    clearTimeout(t);
    if (now - last >= ms) { last = now; fn(...a); }
    else t = setTimeout(() => { last = Date.now(); fn(...a); }, ms - (now - last));
  };
}
