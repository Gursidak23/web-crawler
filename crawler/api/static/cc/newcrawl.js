// New crawl job: configure → validate → confirm → POST /api/v1/crawls.
// Only options the backend actually supports are offered.

import { api } from "./api.js";
import { $, esc, hydrateIcons, openModal, toast } from "./util.js";

const DOMAIN_RE = /^(?=.{1,253}$)(?!-)[a-z0-9-]{1,63}(?<!-)(\.(?!-)[a-z0-9-]{1,63}(?<!-))+$/i;

function parseList(text) {
  return text.split(/[\s,]+/).map((s) => s.trim()).filter(Boolean);
}

function validate(v) {
  const errors = {};
  const seeds = parseList(v.seeds);
  if (!seeds.length) errors.seeds = "Enter at least one start URL.";
  else {
    const bad = seeds.filter((s) => { try { const u = new URL(s); return !/^https?:$/.test(u.protocol); } catch { return true; } });
    if (bad.length) errors.seeds = `Not a valid http(s) URL: ${bad.slice(0, 2).join(", ")}`;
  }
  const depth = Number(v.max_depth);
  if (!Number.isInteger(depth) || depth < 0 || depth > 20) errors.max_depth = "0–20";
  const pages = Number(v.max_pages);
  if (!Number.isInteger(pages) || pages < 1 || pages > 100000) errors.max_pages = "1–100,000";
  const conc = Number(v.concurrency);
  if (!Number.isInteger(conc) || conc < 1 || conc > 32) errors.concurrency = "1–32";
  const domains = parseList(v.allowed_domains).map((d) => d.toLowerCase().replace(/^\*\./, ""));
  const badDom = domains.filter((d) => !DOMAIN_RE.test(d));
  if (badDom.length) errors.allowed_domains = `Use registered domains like example.com (got: ${badDom.slice(0, 2).join(", ")})`;
  if (!v.name.trim()) errors.name = "Required";
  return {
    errors,
    payload: {
      seeds,
      name: v.name.trim(),
      max_depth: depth,
      max_pages: pages,
      concurrency: conc,
      allowed_domains: domains.length ? domains : null,
    },
  };
}

export function openNewCrawl(app) {
  const body = document.createElement("div");
  body.style.display = "grid";
  body.style.gap = "14px";
  body.innerHTML = `
    <div class="steps"><span class="is-on">1. Configure</span><span>›</span><span>2. Confirm</span></div>
    <div class="field">
      <label for="nc-seeds">Start URLs</label>
      <textarea class="textarea" id="nc-seeds" rows="3" placeholder="https://example.com" autofocus></textarea>
      <span class="hint">One per line. The crawl stays on these sites' domains unless you list allowed domains.</span>
      <span class="error-msg" data-err="seeds"></span>
    </div>
    <div class="form-grid">
      <div class="field"><label for="nc-name">Job name</label><input class="input" id="nc-name" value="crawl" /><span class="error-msg" data-err="name"></span></div>
      <div class="field"><label for="nc-depth">Max depth</label><input class="input mono" id="nc-depth" type="number" min="0" max="20" value="2" /><span class="error-msg" data-err="max_depth"></span></div>
      <div class="field"><label for="nc-pages">Max pages</label><input class="input mono" id="nc-pages" type="number" min="1" value="100" /><span class="error-msg" data-err="max_pages"></span></div>
      <div class="field"><label for="nc-conc">Concurrent workers</label><input class="input mono" id="nc-conc" type="number" min="1" max="32" value="6" /><span class="error-msg" data-err="concurrency"></span></div>
      <div class="field" style="grid-column: span 2"><label for="nc-domains">Allowed domains <span class="faint">(optional)</span></label><input class="input mono" id="nc-domains" placeholder="example.com, docs.example.com" /><span class="error-msg" data-err="allowed_domains"></span></div>
    </div>
    <div class="notice info"><span data-icon="info"></span><div><b>Politeness is enforced by the crawler.</b> robots.txt rules and crawl-delay are always respected, requests are rate-limited per host, and failing hosts are circuit-broken. These limits can't be raised from the dashboard.</div></div>`;
  hydrateIcons(body);

  const read = () => ({
    seeds: $("#nc-seeds", body).value,
    name: $("#nc-name", body).value,
    max_depth: $("#nc-depth", body).value,
    max_pages: $("#nc-pages", body).value,
    concurrency: $("#nc-conc", body).value,
    allowed_domains: $("#nc-domains", body).value,
  });
  const showErrors = (errors) => {
    for (const el of body.querySelectorAll("[data-err]")) el.textContent = errors[el.dataset.err] || "";
    const map = { seeds: "#nc-seeds", name: "#nc-name", max_depth: "#nc-depth", max_pages: "#nc-pages", concurrency: "#nc-conc", allowed_domains: "#nc-domains" };
    for (const [k, sel] of Object.entries(map)) $(sel, body).classList.toggle("is-invalid", !!errors[k]);
  };
  for (const el of body.querySelectorAll("input, textarea")) el.addEventListener("input", () => showErrors(validate(read()).errors));

  openModal({
    title: "New crawl job",
    body,
    actions: [
      { label: "Cancel", kind: "btn-ghost" },
      {
        label: "Review",
        kind: "btn-primary",
        onClick: (close) => {
          const { errors, payload } = validate(read());
          showErrors(errors);
          if (Object.keys(errors).length) return;
          close();
          confirmStep(app, payload);
        },
      },
    ],
  });
}

function confirmStep(app, payload) {
  const est = payload.max_pages;
  const body = `
    <div class="steps"><span>1. Configure</span><span>›</span><span class="is-on">2. Confirm</span></div>
    <dl class="kv">
      <dt>Job name</dt><dd>${esc(payload.name)}</dd>
      <dt>Start URLs</dt><dd class="mono">${payload.seeds.map(esc).join("<br>")}</dd>
      <dt>Scope</dt><dd>${payload.allowed_domains ? `only <span class="mono">${payload.allowed_domains.map(esc).join(", ")}</span>` : "same registered domain(s) as the start URLs"}</dd>
      <dt>Max depth</dt><dd class="mono">${payload.max_depth}</dd>
      <dt>Max pages</dt><dd class="mono">${payload.max_pages.toLocaleString()}</dd>
      <dt>Workers</dt><dd class="mono">${payload.concurrency}</dd>
      <dt>robots.txt</dt><dd class="ok">respected</dd>
    </dl>
    <div class="notice"><span data-icon="alert"></span><div>This sends up to <b>${est.toLocaleString()}</b> real HTTP requests to the listed site(s). Only crawl sites you're permitted to crawl.</div></div>`;
  openModal({
    title: "Confirm crawl",
    body,
    actions: [
      { label: "Back", kind: "btn-ghost", onClick: (close) => { close(); openNewCrawl(app); } },
      {
        label: "Launch crawl",
        kind: "btn-primary",
        onClick: async (close, btn) => {
          btn.disabled = true;
          btn.textContent = "Launching…";
          try {
            const res = await api.createCrawl(payload);
            close();
            if (res.status === "failed") {
              toast("Crawl rejected", "No valid seed URLs after normalization.", "err");
              return;
            }
            toast(`Crawl #${res.id} launched`, `${res.seeded} seed(s) enqueued`, "ok");
            await app.selectCrawl(res.id);
            app.refreshCrawls();
            app.navigate("history", { crawl: res.id });
          } catch (e) {
            btn.disabled = false;
            btn.textContent = "Launch crawl";
            toast("Couldn't launch crawl", e.message, "err", 6000);
          }
        },
      },
    ],
  });
}
