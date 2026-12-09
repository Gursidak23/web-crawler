// Centralized REST client for the crawler control plane (/api/v1).

export const API_BASE = (window.WEBSPIDER && window.WEBSPIDER.apiPrefix) || "/api/v1";

export class ApiError extends Error {
  constructor(status, detail) {
    super(detail || `HTTP ${status}`);
    this.status = status;
  }
}

async function request(path, { method = "GET", body, signal } = {}) {
  let res;
  try {
    res = await fetch(API_BASE + path, {
      method,
      signal,
      headers: body ? { "Content-Type": "application/json" } : undefined,
      body: body ? JSON.stringify(body) : undefined,
    });
  } catch (e) {
    if (e.name === "AbortError") throw e;
    throw new ApiError(0, "Network error — is the crawler API running?");
  }
  if (!res.ok) {
    let detail = res.statusText;
    try {
      const j = await res.json();
      detail = typeof j.detail === "string" ? j.detail : Array.isArray(j.detail)
        ? j.detail.map((d) => `${(d.loc || []).slice(-1)[0]}: ${d.msg}`).join("; ")
        : JSON.stringify(j);
    } catch {}
    throw new ApiError(res.status, detail);
  }
  return res.status === 204 ? null : res.json();
}

const qs = (params) => {
  const p = new URLSearchParams();
  for (const [k, v] of Object.entries(params)) if (v != null && v !== "") p.set(k, v);
  const s = p.toString();
  return s ? "?" + s : "";
};

export const api = {
  stats: () => request("/stats"),
  crawls: (limit = 100) => request(`/crawls${qs({ limit })}`),
  crawl: (id) => request(`/crawls/${id}`),
  createCrawl: (body) => request("/crawls", { method: "POST", body }),
  stopCrawl: (id) => request(`/crawls/${id}/stop`, { method: "POST" }),
  pauseCrawl: (id) => request(`/crawls/${id}/pause`, { method: "POST" }),
  resumeCrawl: (id) => request(`/crawls/${id}/resume`, { method: "POST" }),
  events: (id, afterId = 0, limit = 10000, signal) =>
    request(`/crawls/${id}/events${qs({ after_id: afterId, limit })}`, { signal }),
  structure: (id) => request(`/crawls/${id}/structure`),
  live: () => request("/live"),
  analytics: (params) => request(`/analytics${qs(params)}`),
  documents: (params) => request(`/documents${qs(params)}`),
  document: (id) => request(`/documents/${id}`),
  documentByUrl: (url) => request(`/documents/lookup${qs({ url })}`),
  domains: (limit = 50) => request(`/domains${qs({ limit })}`),
  exportUrl: (params) => `${API_BASE}/documents/export${qs(params)}`,
  streamUrl: (params) => `${API_BASE}/events/stream${qs(params)}`,
  explorerSessions: () => request("/explorer/sessions"),
  createExplorer: (body) => request("/explorer/sessions", { method: "POST", body }),
  closeExplorer: (id) => request(`/explorer/sessions/${id}`, { method: "DELETE" }),
  explorerSocketUrl: (id) => {
    const proto = location.protocol === "https:" ? "wss:" : "ws:";
    return `${proto}//${location.host}${API_BASE}/explorer/sessions/${id}/ws`;
  },
};

/** Load every recorded event of a crawl (cursor-paged). */
export async function loadAllEvents(crawlId, { signal, onProgress } = {}) {
  const all = [];
  let after = 0;
  for (;;) {
    const page = await api.events(crawlId, after, 10000, signal);
    all.push(...page.items);
    after = page.next_after_id;
    onProgress && onProgress(all.length);
    if (!page.has_more) break;
  }
  return { events: all, lastId: after };
}
