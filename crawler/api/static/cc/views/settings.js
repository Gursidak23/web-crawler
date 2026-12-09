// Settings: interface preferences (stored in this browser) and system info.
// Crawler politeness/limits are server-side and intentionally not editable here.

import { API_BASE } from "../api.js";
import { esc, hydrateIcons, icon, prefs, setPref } from "../util.js";

const seg = (key, options) =>
  `<div class="seg" data-pref="${key}">${options.map(([v, l]) => `<button data-v="${v}" class="${String(prefs[key]) === String(v) ? "is-on" : ""}">${l}</button>`).join("")}</div>`;
const row = (title, desc, control) => `<div class="setting"><div class="st-text"><b>${title}</b><span>${desc}</span></div>${control}</div>`;

export default {
  id: "settings",
  title: "Settings",
  icon: "settings",
  mount(el, app) {
    const version = window.WEBSPIDER?.version || "";
    el.innerHTML = `
      <div class="settings-grid">
        <section class="panel">
          <div class="panel-head"><span data-icon="eye" class="cyan"></span><h2>Visualization</h2></div>
          <div class="panel-body" style="padding-top:2px">
            ${row("Motion", "Animations, spider movement and transitions. “Auto” follows your OS reduced-motion setting.", seg("motion", [["auto", "Auto"], ["full", "Full"], ["reduced", "Reduced"]]))}
            <p class="faint" style="margin:8px 0 0;font-size:11.5px">Spider speed, animation, link highlights and the viewport size are set from the Live Explorer's own dock and remembered in this browser.</p>
          </div>
        </section>
        <section class="panel">
          <div class="panel-head"><span data-icon="cpu" class="cyan"></span><h2>System</h2></div>
          <div class="panel-body">
            <dl class="kv">
              <dt>Version</dt><dd class="mono">${esc(version)}</dd>
              <dt>API base</dt><dd class="mono">${esc(location.origin + API_BASE)}</dd>
              <dt>Live Explorer</dt><dd>WebSocket · <span class="mono">${esc(API_BASE)}/explorer/sessions/{id}/ws</span></dd>
              <dt>Event store</dt><dd><span class="mono">crawl_event</span> table (powers history and analytics)</dd>
              <dt>API status</dt><dd class="${app.apiOnline ? "ok" : "err"}">${app.apiOnline ? "reachable" : "unreachable"}</dd>
            </dl>
          </div>
        </section>
        <section class="panel">
          <div class="panel-head"><span data-icon="link" class="cyan"></span><h2>Tools</h2></div>
          <div class="panel-body" style="display:grid;gap:10px">
            <a class="btn" href="/docs" target="_blank" rel="noopener">${icon("external")}API reference (OpenAPI)</a>
            <a class="btn" href="/metrics" target="_blank" rel="noopener">${icon("external")}Prometheus metrics</a>
            <a class="btn" href="/classic">${icon("external")}Classic dashboard</a>
            <p class="faint" style="margin:0;font-size:11.5px">Crawl politeness (robots.txt, per-host rate limits, timeouts, retries) is configured on the server via <span class="mono">CRAWLER_*</span> environment variables and can't be changed from the browser.</p>
          </div>
        </section>
      </div>`;
    hydrateIcons(el);
    for (const g of el.querySelectorAll("[data-pref]")) {
      for (const b of g.querySelectorAll("button")) {
        b.onclick = () => {
          const key = g.dataset.pref;
          const v = typeof prefs[key] === "number" ? Number(b.dataset.v) : b.dataset.v;
          setPref(key, v);
          g.querySelectorAll("button").forEach((x) => x.classList.toggle("is-on", x === b));
        };
      }
    }
    for (const i of el.querySelectorAll("[data-pref-bool]")) i.onchange = () => setPref(i.dataset.prefBool, i.checked);
  },
};
