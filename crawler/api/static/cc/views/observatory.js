// Live Observatory: crawler performance analytics from recorded events
// (GET /api/v1/analytics). Charts use the vendored Chart.js.

import { api } from "../api.js";
import { emptyState } from "../components.js";
import { esc, fmt, fmtMs, fmtPct, hydrateIcons, icon } from "../util.js";

const WINDOWS = [["15m", "15 min"], ["1h", "1 hour"], ["24h", "24 hours"], ["7d", "7 days"], ["custom", "Custom"]];
const C = {
  cyan: "#3CC8E8", blue: "#5B9CF5", purple: "#A08CF0", green: "#3FCF8E", amber: "#E9A23B", red: "#EF5A6B",
  ink2: "#A0AAB8", ink3: "#78838F", grid: "rgba(30,38,50,0.9)",
};

function statusColor(s) {
  if (s < 300) return C.green;
  if (s < 400) return C.blue;
  if (s < 500) return C.amber;
  return C.red;
}

function tickLabel(t, bucket) {
  const d = new Date(t * 1000);
  if (bucket >= 86400) return d.toLocaleDateString([], { month: "short", day: "numeric" });
  if (bucket >= 3600) return d.toLocaleString([], { month: "short", day: "numeric", hour: "2-digit", hour12: false });
  return d.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit", second: bucket < 60 ? "2-digit" : undefined, hour12: false });
}

const CHARTS = [
  { id: "pages", title: "Pages crawled over time", sub: "successful vs failed per interval", cls: "wide" },
  { id: "outcome", title: "Success vs failure", sub: "all fetch outcomes" },
  { id: "discovered", title: "URLs discovered over time", sub: "new frontier entries", cls: "half" },
  { id: "throughput", title: "Extraction throughput", sub: "records stored per interval", cls: "half" },
  { id: "status", title: "HTTP status distribution", sub: "responses by code" },
  { id: "latency", title: "Response time distribution", sub: "fetch latency (ms)" },
  { id: "depth", title: "Crawl depth distribution", sub: "pages fetched per depth" },
  { id: "domains", title: "Domain distribution", sub: "discovered URLs by domain", cls: "half" },
  { id: "external", title: "Most-linked external domains", sub: "outbound references (not crawled)", cls: "half" },
  { id: "errors", title: "Error categories", sub: "failures, HTTP errors and skips", cls: "wide" },
];

export default {
  id: "observatory",
  title: "Live Observatory",
  icon: "observatory",
  mount(el, app) {
    const charts = {};
    const state = { window: "1h", scope: app.session.crawlId != null ? String(app.session.crawlId) : "all", since: "", until: "" };
    let timer = 0;
    let destroyed = false;

    el.innerHTML = `
      <div class="panel" style="padding:10px 12px;display:flex;flex-wrap:wrap;gap:10px;align-items:center">
        <span class="eyebrow">Time range</span>
        <div class="seg" id="ob-win">${WINDOWS.map(([k, l]) => `<button data-w="${k}">${l}</button>`).join("")}</div>
        <span id="ob-custom" hidden style="display:inline-flex;gap:6px;align-items:center">
          <input class="input select-sm" type="datetime-local" id="ob-since" style="height:28px;width:auto" aria-label="From" />
          <span class="faint">→</span>
          <input class="input select-sm" type="datetime-local" id="ob-until" style="height:28px;width:auto" aria-label="To" />
          <button class="btn btn-sm" id="ob-apply">Apply</button>
        </span>
        <span class="eyebrow" style="margin-left:8px">Crawl</span>
        <select class="select select-sm" id="ob-scope" style="width:auto;max-width:260px" aria-label="Crawl scope"></select>
        <span class="spacer" style="flex:1"></span>
        <span class="faint mono" style="font-size:11px" id="ob-updated"></span>
        <button class="icon-btn" id="ob-refresh" title="Refresh">${icon("reset")}</button>
      </div>
      <div id="ob-body"></div>`;
    hydrateIcons(el);

    const scopeSel = el.querySelector("#ob-scope");
    const renderScope = () => {
      scopeSel.innerHTML = `<option value="all">All crawls</option>` + app.crawls.map((c) => `<option value="${c.id}">#${c.id} · ${esc((c.seeds?.[0] || c.name).replace(/^https?:\/\//, "").slice(0, 36))} · ${esc(c.status)}</option>`).join("");
      scopeSel.value = state.scope;
      if (scopeSel.value !== state.scope) { state.scope = "all"; scopeSel.value = "all"; }
    };
    renderScope();
    scopeSel.onchange = () => { state.scope = scopeSel.value; load(); };
    const winBtns = el.querySelectorAll("[data-w]");
    const syncWin = () => {
      winBtns.forEach((b) => b.classList.toggle("is-on", b.dataset.w === state.window));
      el.querySelector("#ob-custom").hidden = state.window !== "custom";
    };
    winBtns.forEach((b) => (b.onclick = () => {
      state.window = b.dataset.w;
      syncWin();
      if (state.window === "custom") {
        const now = new Date();
        const toLocal = (d) => new Date(d.getTime() - d.getTimezoneOffset() * 60000).toISOString().slice(0, 16);
        el.querySelector("#ob-since").value ||= toLocal(new Date(now - 6 * 3600e3));
        el.querySelector("#ob-until").value ||= toLocal(now);
      } else load();
    }));
    el.querySelector("#ob-apply").onclick = () => load();
    el.querySelector("#ob-refresh").onclick = () => load();
    syncWin();

    const body = el.querySelector("#ob-body");
    const kpi = (label, value, sub = "") => `<div class="panel metric"><div class="m-label">${label}</div><div class="m-value">${value}</div><div class="m-sub">${sub || "&nbsp;"}</div></div>`;

    const baseOpts = (extra = {}) => ({
      responsive: true,
      maintainAspectRatio: false,
      animation: { duration: 400 },
      plugins: {
        legend: { display: false, labels: { color: C.ink2, boxWidth: 8, boxHeight: 8, font: { family: "Inter", size: 11.5 } } },
        tooltip: { backgroundColor: "#1C232E", borderColor: "#2A3340", borderWidth: 1, titleFont: { family: "Inter", size: 11.5, weight: "600" }, bodyFont: { family: "Inter", size: 11.5 }, padding: 8, cornerRadius: 6 },
      },
      scales: {
        x: { grid: { color: C.grid, drawTicks: false }, ticks: { color: C.ink3, font: { family: "JetBrains Mono", size: 10 }, maxRotation: 0, autoSkipPadding: 14 }, border: { display: false } },
        y: { beginAtZero: true, grid: { color: C.grid, drawTicks: false }, ticks: { color: C.ink3, font: { family: "JetBrains Mono", size: 10 }, precision: 0 }, border: { display: false } },
      },
      ...extra,
    });

    const upsert = (id, config, hasData) => {
      const box = body.querySelector(`[data-chart="${id}"]`);
      if (!box) return;
      box.querySelector(".chart-empty").hidden = hasData;
      const canvas = box.querySelector("canvas");
      canvas.style.visibility = hasData ? "visible" : "hidden";
      if (charts[id]) {
        charts[id].data = config.data;
        charts[id].options = config.options;
        charts[id].update();
      } else {
        charts[id] = new window.Chart(canvas, config);
      }
    };

    const draw = (a) => {
      const t = a.totals;
      const labels = a.series.map((p) => tickLabel(p.t, a.bucket_seconds));
      const hasSeries = a.series.some((p) => p.fetched || p.failed || p.discovered || p.stored);
      body.querySelector("#ob-kpis").innerHTML = [
        kpi("Pages fetched", fmt(t.fetched), `${fmt(t.ok)} ok · ${fmt(t.failed)} failed${t.fetch_retries || t.requeued ? ` · ${fmt((t.fetch_retries || 0) + (t.requeued || 0))} retries` : ""}`),
        kpi("Success rate", fmtPct(t.success_rate)),
        kpi("URLs discovered", fmt(t.discovered)),
        kpi("Records stored", fmt(t.stored)),
        kpi("Avg response", fmtMs(t.avg_ms), `p50 ${fmtMs(t.p50_ms)}`),
        kpi("p95 response", fmtMs(t.p95_ms), `${fmt(t.skipped)} skipped${t.dead_lettered ? ` · ${fmt(t.dead_lettered)} gave up` : ""}`),
      ].join("");
      const bucketLabel = a.bucket_seconds >= 3600 ? `${a.bucket_seconds / 3600}h` : a.bucket_seconds >= 60 ? `${a.bucket_seconds / 60}m` : `${a.bucket_seconds}s`;
      body.querySelector('[data-chart="pages"] .eyebrow').textContent = `per ${bucketLabel} interval`;

      upsert("pages", {
        type: "bar",
        data: { labels, datasets: [
          { label: "Successful", data: a.series.map((p) => p.fetched), backgroundColor: C.green + "cc", borderRadius: 2, stack: "s" },
          { label: "Failed", data: a.series.map((p) => p.failed), backgroundColor: C.red + "cc", borderRadius: 2, stack: "s" },
        ] },
        options: baseOpts({ plugins: { ...baseOpts().plugins, legend: { ...baseOpts().plugins.legend, display: true, position: "top", align: "end" } }, scales: { ...baseOpts().scales, x: { ...baseOpts().scales.x, stacked: true }, y: { ...baseOpts().scales.y, stacked: true } } }),
      }, hasSeries);
      upsert("outcome", {
        type: "doughnut",
        data: { labels: ["Successful", "Failed", "Skipped"], datasets: [{ data: [t.ok, t.failed, t.skipped], backgroundColor: [C.green, C.red, C.amber], borderColor: "#0F141B", borderWidth: 2 }] },
        options: { ...baseOpts(), scales: {}, cutout: "68%", plugins: { ...baseOpts().plugins, legend: { ...baseOpts().plugins.legend, display: true, position: "bottom" } } },
      }, t.ok + t.failed + t.skipped > 0);
      upsert("discovered", {
        type: "line",
        data: { labels, datasets: [{ label: "Discovered", data: a.series.map((p) => p.discovered), borderColor: C.blue, backgroundColor: C.blue + "22", fill: true, tension: 0.3, pointRadius: 0, borderWidth: 1.6 }] },
        options: baseOpts(),
      }, hasSeries);
      upsert("throughput", {
        type: "line",
        data: { labels, datasets: [{ label: "Records stored", data: a.series.map((p) => p.stored), borderColor: C.purple, backgroundColor: C.purple + "22", fill: true, tension: 0.3, pointRadius: 0, borderWidth: 1.6 }] },
        options: baseOpts(),
      }, hasSeries);
      upsert("status", {
        type: "bar",
        data: { labels: a.status_codes.map((s) => String(s.status)), datasets: [{ label: "Responses", data: a.status_codes.map((s) => s.count), backgroundColor: a.status_codes.map((s) => statusColor(s.status) + "cc"), borderRadius: 3 }] },
        options: baseOpts(),
      }, a.status_codes.length > 0);
      upsert("latency", {
        type: "bar",
        data: { labels: a.latency_histogram.map((b) => b.bucket), datasets: [{ label: "Responses", data: a.latency_histogram.map((b) => b.count), backgroundColor: C.cyan + "aa", borderRadius: 3 }] },
        options: baseOpts(),
      }, a.latency_histogram.some((b) => b.count));
      upsert("depth", {
        type: "bar",
        data: { labels: a.depths.map((d) => `d${d.depth}`), datasets: [{ label: "Pages", data: a.depths.map((d) => d.count), backgroundColor: C.blue + "bb", borderRadius: 3 }] },
        options: baseOpts(),
      }, a.depths.length > 0);
      const hbar = (rows, color, labelKey) => ({
        type: "bar",
        data: { labels: rows.map((r) => r[labelKey]), datasets: [{ data: rows.map((r) => r.count), backgroundColor: color + "bb", borderRadius: 3 }] },
        options: baseOpts({ indexAxis: "y", scales: { x: { ...baseOpts().scales.y }, y: { ...baseOpts().scales.x, ticks: { ...baseOpts().scales.x.ticks, autoSkip: false } } } }),
      });
      upsert("domains", hbar(a.discovered_domains.slice(0, 10), C.cyan, "domain"), a.discovered_domains.length > 0);
      upsert("external", hbar(a.external_domains.slice(0, 10), C.purple, "domain"), a.external_domains.length > 0);
      upsert("errors", hbar(a.errors.slice(0, 10), C.red, "category"), a.errors.length > 0);
      el.querySelector("#ob-updated").textContent = `updated ${new Date().toLocaleTimeString([], { hour12: false })}${a.truncated ? " · truncated" : ""}`;
    };

    const shell = () => {
      body.innerHTML = `
        <div class="obs-kpis" id="ob-kpis" style="margin-bottom:14px"></div>
        <div class="chart-grid">${CHARTS.map((c) => `
          <section class="panel chart-card ${c.cls || ""}" data-chart="${c.id}">
            <div class="panel-head"><h2>${c.title}</h2><span class="eyebrow">${c.sub}</span></div>
            <div class="chart-box"><canvas aria-label="${esc(c.title)}"></canvas><div class="chart-empty">No data in this range</div></div>
          </section>`).join("")}
        </div>`;
      for (const k of Object.keys(charts)) { charts[k].destroy(); delete charts[k]; }
    };

    const load = async () => {
      clearTimeout(timer);
      if (destroyed) return;
      if (!window.Chart) {
        body.innerHTML = `<div class="panel">${emptyState({ icon: "alert", title: "Chart library unavailable", body: "static/vendor/chart.umd.min.js failed to load." })}</div>`;
        hydrateIcons(body);
        return;
      }
      const params = { crawl_id: state.scope === "all" ? undefined : state.scope };
      if (state.window === "custom") {
        const s = Date.parse(el.querySelector("#ob-since").value), u = Date.parse(el.querySelector("#ob-until").value);
        if (Number.isNaN(s) || Number.isNaN(u) || s >= u) {
          el.querySelector("#ob-updated").textContent = "invalid range";
          return;
        }
        params.since = s / 1000;
        params.until = u / 1000;
      } else params.window = state.window;
      if (!body.querySelector("#ob-kpis")) shell();
      try {
        const a = await api.analytics(params);
        if (destroyed) return;
        draw(a);
      } catch (e) {
        el.querySelector("#ob-updated").textContent = `error: ${e.message}`;
      }
      const live = app.liveStates.length > 0 || app.session.mode === "live";
      if (live) timer = setTimeout(load, 8000);
    };

    const offCrawls = app.on("crawls", renderScope);
    const offSession = app.on("session", () => {
      if (app.session.crawlId != null) state.scope = String(app.session.crawlId);
      renderScope();
      if (!body.querySelector("#ob-kpis")) body.innerHTML = "";
      load();
    });
    const waitChart = setInterval(() => { if (window.Chart) { clearInterval(waitChart); load(); } }, 100);
    return () => {
      destroyed = true;
      clearTimeout(timer);
      clearInterval(waitChart);
      offCrawls(); offSession();
      for (const c of Object.values(charts)) c.destroy();
    };
  },
};
