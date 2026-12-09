// Crawl History: every recorded crawl job, its outcome, and entry points to
// analyse it in the Observatory or explore its site live in the browser.

import { api } from "../api.js";
import { emptyState } from "../components.js";
import {
  esc, fmt, fmtAgo, fmtDate, fmtDuration, fmtMs, fmtPct, hydrateIcons, icon, isoToTs, shortUrl,
} from "../util.js";

function duration(c) {
  if (c.started_ts && c.last_event_ts) return c.last_event_ts - c.started_ts;
  const a = isoToTs(c.created_at), b = isoToTs(c.updated_at);
  return a && b && b > a ? b - a : null;
}

export default {
  id: "history",
  title: "Crawl History",
  icon: "history",
  mount(el, app, params) {
    let selected = params.crawl ? Number(params.crawl) : app.session.crawlId;
    let filter = "";
    el.innerHTML = `
      <div class="hist-layout">
        <section class="panel" style="min-width:0">
          <div class="toolbar">
            <span data-icon="history" class="cyan"></span><h2 style="font-size:12.5px">Crawl sessions</h2>
            <span class="faint mono" style="font-size:11px" id="hs-count"></span>
            <span style="flex:1"></span>
            <input class="input grow" id="hs-q" type="search" placeholder="Filter by URL, name or status…" aria-label="Filter crawls" />
            <button class="btn btn-primary btn-sm" id="hs-new">${icon("plus")}New crawl</button>
          </div>
          <div class="table-wrap"><table class="data"><thead><tr>
            <th>#</th><th>Target</th><th>Status</th><th>Started</th><th style="text-align:right">Duration</th><th style="text-align:right">Discovered</th><th style="text-align:right">Crawled</th><th style="text-align:right">Failed</th><th style="text-align:right">Records</th>
          </tr></thead><tbody id="hs-body"></tbody></table></div>
        </section>
        <aside class="panel" id="hs-detail" style="position:sticky;top:0"></aside>
      </div>`;
    hydrateIcons(el);
    el.querySelector("#hs-new").onclick = () => app.newCrawl();
    el.querySelector("#hs-q").addEventListener("input", (e) => { filter = e.target.value.trim().toLowerCase(); renderList(); });

    const renderList = () => {
      const tb = el.querySelector("#hs-body");
      const rows = app.crawls.filter((c) => !filter || `${c.id} ${c.name} ${c.status} ${(c.seeds || []).join(" ")}`.toLowerCase().includes(filter));
      el.querySelector("#hs-count").textContent = `${fmt(app.crawls.length)} total`;
      if (!app.crawls.length) {
        tb.innerHTML = `<tr><td colspan="9">${emptyState({ icon: "history", title: "No crawls yet", body: "Crawl jobs you launch (from the Live Explorer, the New crawl button or the API) appear here with their outcome." })}</td></tr>`;
        hydrateIcons(tb);
        return;
      }
      tb.innerHTML = rows.map((c) => `
        <tr class="row-click" data-id="${c.id}" style="${c.id === selected ? "background:rgba(41,217,255,0.06)" : ""}">
          <td class="mono">${c.id}</td>
          <td><div class="trunc mono" style="max-width:280px;font-size:11.5px" title="${esc((c.seeds || []).join("\n"))}">${esc(shortUrl(c.seeds?.[0] || "", 48) || c.name)}</div><div class="faint" style="font-size:11px">${esc(c.name)}</div></td>
          <td><span class="pill s-${esc(c.status)}">${esc(c.status)}</span></td>
          <td class="mono" style="font-size:11.5px" title="${esc(fmtDate(c.created_at))}">${esc(fmtAgo(isoToTs(c.created_at)))}</td>
          <td class="num">${fmtDuration(duration(c))}</td>
          <td class="num">${c.events ? fmt(c.urls_discovered) : "–"}</td>
          <td class="num">${c.events ? fmt(c.pages_fetched) : fmt(c.documents)}</td>
          <td class="num ${c.pages_failed ? "err" : ""}">${c.events ? fmt(c.pages_failed) : "–"}</td>
          <td class="num">${fmt(c.documents)}</td>
        </tr>`).join("") || `<tr><td colspan="9" class="faint" style="padding:16px">No crawls match “${esc(filter)}”.</td></tr>`;
      hydrateIcons(tb);
    };

    el.querySelector("#hs-body").addEventListener("click", (e) => {
      const tr = e.target.closest("tr[data-id]");
      if (!tr) return;
      selected = Number(tr.dataset.id);
      renderList();
      renderDetail();
    });

    const renderDetail = async () => {
      const box = el.querySelector("#hs-detail");
      if (selected == null || Number.isNaN(selected)) {
        box.innerHTML = emptyState({ icon: "info", title: "Select a crawl", body: "Pick a session to see its configuration and outcome." });
        hydrateIcons(box);
        return;
      }
      box.innerHTML = `<div class="panel-body"><div class="skeleton" style="height:240px"></div></div>`;
      let c;
      try { c = await api.crawl(selected); } catch (e) {
        box.innerHTML = emptyState({ icon: "alert", title: "Couldn't load crawl", body: esc(e.message) });
        hydrateIcons(box);
        return;
      }
      const counts = c.counts || {};
      const attempted = c.pages_fetched + c.pages_failed;
      const running = c.status === "running" || c.status === "paused";
      const viewing = app.session.crawlId === c.id;
      box.innerHTML = `
        <div class="panel-head"><h2>Crawl #${c.id}</h2><span class="eyebrow">${esc(c.name)}</span><span class="spacer"></span><span class="pill s-${esc(c.status)}">${esc(c.status)}</span></div>
        <div class="panel-body" style="display:grid;gap:14px">
          <div><span class="eyebrow">Targets</span><div class="mono" style="font-size:12px;margin-top:4px;overflow-wrap:anywhere">${(c.seeds || []).map(esc).join("<br>") || "—"}</div></div>
          <dl class="kv">
            <dt>Created</dt><dd class="mono">${fmtDate(c.created_at)}</dd>
            <dt>Last activity</dt><dd class="mono">${fmtDate(c.last_event_ts ?? c.updated_at)}</dd>
            <dt>Duration</dt><dd class="mono">${fmtDuration(duration(c))}</dd>
            <dt>Scope</dt><dd>${c.allowed_domains ? `<span class="mono">${c.allowed_domains.map(esc).join(", ")}</span>` : "seed domains"}</dd>
            <dt>Limits</dt><dd class="mono">depth ≤ ${c.max_depth} · ≤ ${fmt(c.max_pages)} pages</dd>
            <dt>URLs discovered</dt><dd class="mono">${c.events ? fmt(c.urls_discovered) : "–"}</dd>
            <dt>Pages crawled</dt><dd class="mono">${c.events ? fmt(c.pages_fetched) : "–"}</dd>
            <dt>Failed</dt><dd class="mono ${c.pages_failed ? "err" : ""}">${c.events ? fmt(c.pages_failed) : "–"}</dd>
            <dt>Skipped / blocked</dt><dd class="mono">${c.events ? fmt(c.pages_skipped) : "–"}</dd>
            ${c.retries ? `<dt>Re-queued by workers</dt><dd class="mono">${fmt(c.retries)}</dd>` : ""}
            <dt>Success rate</dt><dd class="mono">${attempted ? fmtPct(c.pages_fetched / attempted) : "–"}</dd>
            <dt>Avg response</dt><dd class="mono">${fmtMs(c.avg_fetch_ms)}</dd>
            <dt>Stored records</dt><dd class="mono">${fmt(c.documents)}</dd>
            <dt>Recorded events</dt><dd class="mono">${fmt(c.events)}</dd>
          </dl>
          ${c.events ? `<div style="display:flex;flex-wrap:wrap;gap:4px">${Object.entries(counts).sort((a, b) => b[1] - a[1]).map(([k, v]) => `<span class="chip">${esc(k.replace(/_/g, " "))} <b style="color:var(--ink)">${fmt(v)}</b></span>`).join("")}</div>` : `<div class="notice"><span data-icon="info"></span><div><b>No event timeline.</b> This crawl ran before event recording was added, so only its stored pages and links are available.</div></div>`}
          <div class="mission-actions">
            ${/^https?:\/\//.test(c.seeds?.[0] || "") ? `<button class="btn btn-primary" data-act="explore">${icon("browser")}Explore in browser</button>` : ""}
            <button class="btn" data-act="open">${icon("observatory")}${running ? "Live analytics" : "Analytics"}</button>
            ${c.controllable && c.status === "running" ? `<button class="btn btn-warn" data-act="pause">${icon("pause")}Pause</button>` : ""}
            ${c.controllable && c.status === "paused" ? `<button class="btn btn-ok" data-act="resume">${icon("play")}Resume</button>` : ""}
            ${running ? `<button class="btn btn-danger" data-act="stop">${icon("stop")}Stop</button>` : ""}
            <a class="btn btn-ghost" href="${api.exportUrl({ crawl_id: c.id, format: "csv" })}" download>${icon("download")}Export CSV</a>
          </div>
        </div>`;
      hydrateIcons(box);
      const on = (a, fn) => box.querySelector(`[data-act="${a}"]`)?.addEventListener("click", fn);
      on("open", async () => { if (!viewing) await app.selectCrawl(c.id); app.navigate("observatory"); });
      on("explore", () => app.navigate("explorer", { url: c.seeds[0] }));
      on("pause", async () => { await app.control("pause", c.id); renderDetail(); });
      on("resume", async () => { await app.control("resume", c.id); renderDetail(); });
      on("stop", async () => { await app.control("stop", c.id); renderDetail(); });
    };

    renderList();
    renderDetail();
    app.refreshCrawls();
    const offCrawls = app.on("crawls", renderList);
    return () => offCrawls();
  },
};
