// Stored-page inspector drawer. Shows the document record the crawler persisted
// for a URL (title, status, degrees, stored outbound links), opened from the
// global search. "Explore in browser" hands the URL to the Live Explorer.

import { api } from "./api.js";
import {
  $, copyText, esc, fmt, fmtBytes, fmtDate, hydrateIcons, shortUrl, statusCode,
} from "./util.js";

let current = null;

export function closeInspector() {
  const el = $("#inspector");
  if (el) el.hidden = true;
  current = null;
  document.removeEventListener("keydown", onKey);
}

function onKey(e) {
  if (e.key === "Escape" && !document.querySelector(".modal-backdrop")) closeInspector();
}

function row(label, value) {
  return value == null || value === "" ? "" : `<dt>${esc(label)}</dt><dd>${value}</dd>`;
}

/** target: { url } and/or { docId } */
export async function openInspector(app, target) {
  const el = $("#inspector");
  const url = target?.url || "";
  const token = {};
  current = token;
  const linkable = /^https?:\/\//.test(url);
  el.innerHTML = `
    <div class="drawer-head">
      <div class="grow">
        <span class="eyebrow">Stored page</span>
        <h3>${esc(url ? shortUrl(url, 60) : "Page")}</h3>
        ${url ? `<div class="drawer-url">${esc(url)}</div>` : ""}
      </div>
      <button class="icon-btn" data-act="close" aria-label="Close inspector"><span data-icon="close"></span></button>
    </div>
    <div class="drawer-body">
      <div class="drawer-actions">
        ${linkable ? `<button class="btn btn-sm btn-primary" data-act="explore"><span data-icon="browser"></span>Explore in browser</button>` : ""}
        ${linkable ? `<a class="btn btn-sm" href="${esc(url)}" target="_blank" rel="noopener noreferrer"><span data-icon="external"></span>Open website</a>` : ""}
        ${url ? `<button class="btn btn-sm" data-act="copy"><span data-icon="copy"></span>Copy URL</button>` : ""}
      </div>
      <section class="drawer-section" id="insp-doc"></section>
    </div>`;
  el.hidden = false;
  hydrateIcons(el);
  document.addEventListener("keydown", onKey);
  el.querySelector('[data-act="close"]').onclick = closeInspector;
  const copy = el.querySelector('[data-act="copy"]');
  if (copy) copy.onclick = () => copyText(url);
  const explore = el.querySelector('[data-act="explore"]');
  if (explore) explore.onclick = () => { closeInspector(); app.navigate("explorer", { url }); };

  const docEl = el.querySelector("#insp-doc");
  docEl.innerHTML = `<span class="eyebrow">Stored record</span><div class="skeleton" style="height:70px"></div>`;
  try {
    const doc = target?.docId ? await api.document(target.docId) : await api.documentByUrl(url);
    if (current !== token) return;
    const h3 = el.querySelector(".drawer-head h3");
    if (doc.title) h3.textContent = doc.title;
    docEl.innerHTML = `
      <span class="eyebrow">Stored record · document #${doc.id}</span>
      <dl class="kv">
        ${row("Title", doc.title ? esc(doc.title) : '<span class="faint">none</span>')}
        ${row("HTTP status", statusCode(doc.http_status))}
        ${row("Content type", doc.content_type ? `<span class="mono">${esc(doc.content_type)}</span>` : null)}
        ${row("Size", doc.content_length != null ? fmtBytes(doc.content_length) : null)}
        ${row("Domain", `<span class="mono">${esc(doc.registered_domain)}</span>`)}
        ${row("Incoming links", fmt(doc.in_degree))}
        ${row("Outgoing links", fmt(doc.out_degree))}
        ${row("Content hash", doc.content_hash ? `<span class="mono">${esc(doc.content_hash.slice(0, 16))}…</span>` : null)}
        ${row("First seen", fmtDate(doc.first_seen))}
        ${row("Last crawled", fmtDate(doc.last_crawled))}
        ${row("Crawl", doc.crawl_id != null ? `#${doc.crawl_id}` : null)}
      </dl>
      ${doc.links.length ? `<span class="eyebrow">Stored outbound links · ${doc.links.length}${doc.links.length >= 200 ? "+" : ""}</span>
      <div class="link-list">${doc.links.map((l) => `<button data-url="${esc(l.url)}" title="${esc(l.anchor || "")}">${esc(shortUrl(l.url, 70))}</button>`).join("")}</div>` : ""}`;
  } catch (e) {
    if (current !== token) return;
    docEl.innerHTML = `<span class="eyebrow">Stored record</span><p class="faint" style="margin:0;font-size:12px">${e.status === 404 ? "Not stored — the page was not fetched successfully (or not reached yet)." : esc(e.message)}</p>`;
  }

  el.onclick = (e) => {
    const b = e.target.closest("[data-url]");
    if (!b || !el.contains(b)) return;
    openInspector(app, { url: b.dataset.url });
  };
}
