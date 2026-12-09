"""Pure aggregation over crawl events and the stored link graph.

Kept free of database and HTTP code so the analytics ("Live Observatory") and
site-structure ("Website DNA") computations can be unit-tested with plain
lists of rows. The service layer fetches rows and hands them here.
"""

from __future__ import annotations

import math
import re
from collections import Counter, defaultdict, deque
from collections.abc import Iterable, Sequence
from typing import Any

from ..url_utils import normalize_url, registered_domain

# Response-time histogram bucket upper bounds (ms); the last bucket is open.
LATENCY_BUCKETS_MS: tuple[int, ...] = (100, 250, 500, 1000, 2000, 5000)

_BUCKET_STEPS = (5, 10, 15, 30, 60, 120, 300, 600, 900, 1800, 3600, 7200, 21600, 43200, 86400)


def pick_bucket_seconds(span_seconds: float, target_points: int = 60) -> int:
    """Smallest "nice" bucket width that keeps the series near ``target_points``."""
    for step in _BUCKET_STEPS:
        if span_seconds / step <= target_points:
            return step
    return _BUCKET_STEPS[-1]


def _percentile(sorted_values: Sequence[float], pct: float) -> float | None:
    if not sorted_values:
        return None
    k = (len(sorted_values) - 1) * pct
    lo, hi = math.floor(k), math.ceil(k)
    if lo == hi:
        return round(sorted_values[int(k)], 1)
    return round(sorted_values[lo] + (sorted_values[hi] - sorted_values[lo]) * (k - lo), 1)


_ERR_NAME = re.compile(r"^([A-Za-z_][A-Za-z0-9_.]*)\(")


def error_category(event: dict[str, Any]) -> str | None:
    """Classify a failure/skip event into a short, human-readable category."""
    etype = event.get("type")
    if etype == "page_fetch_failed":
        err = ((event.get("data") or {}).get("error") or "").strip()
        match = _ERR_NAME.match(err)
        name = match.group(1).rsplit(".", 1)[-1] if match else (err.split(":")[0] or "error")
        return name[:60]
    if etype == "page_skipped":
        return f"skipped: {event.get('status') or 'unknown'}"
    if etype == "page_fetch_completed":
        status = event.get("http_status")
        if status is not None and status >= 400:
            return f"HTTP {status}"
    return None


def compute_analytics(rows: Iterable[dict[str, Any]], since: float, until: float) -> dict[str, Any]:
    """Time series and distributions over a window of crawl events."""
    span = max(until - since, 1.0)
    bucket = pick_bucket_seconds(span)
    start = math.floor(since / bucket) * bucket
    n_buckets = int(math.ceil((until - start) / bucket)) or 1
    series = [
        {"t": start + i * bucket, "fetched": 0, "failed": 0, "discovered": 0, "stored": 0}
        for i in range(n_buckets)
    ]

    statuses: Counter[int] = Counter()
    latency_hist = [0] * (len(LATENCY_BUCKETS_MS) + 1)
    latencies: list[float] = []
    depths: Counter[int] = Counter()
    discovered_domains: Counter[str] = Counter()
    external_domains: Counter[str] = Counter()
    errors: Counter[str] = Counter()
    totals = {
        "fetched": 0,
        "ok": 0,
        "failed": 0,
        "discovered": 0,
        "stored": 0,
        "skipped": 0,
        # requests repeated inside the fetcher after transport errors
        "fetch_retries": 0,
        # pages the distributed worker re-queued, and ones it gave up on
        "requeued": 0,
        "dead_lettered": 0,
    }
    crawls: set[int] = set()

    for ev in rows:
        etype = ev["type"]
        ts = float(ev["ts"])
        idx = int((ts - start) // bucket)
        point = series[idx] if 0 <= idx < n_buckets else None
        if ev.get("crawl_id") is not None:
            crawls.add(int(ev["crawl_id"]))
        category = error_category(ev)
        if category:
            errors[category] += 1
        attempts = (ev.get("data") or {}).get("attempts")
        if attempts:
            totals["fetch_retries"] += max(0, int(attempts) - 1)

        if etype == "url_discovered":
            totals["discovered"] += 1
            if point:
                point["discovered"] += 1
            if ev.get("domain"):
                discovered_domains[ev["domain"]] += 1
        elif etype == "page_fetch_completed":
            totals["fetched"] += 1
            status = ev.get("http_status")
            failed = status is not None and status >= 400
            if status is not None:
                statuses[int(status)] += 1
            data = ev.get("data") or {}
            if failed:
                totals["failed"] += 1
            else:
                totals["ok"] += 1
            if data.get("stored"):
                totals["stored"] += 1
            if point:
                point["failed" if failed else "fetched"] += 1
                if data.get("stored"):
                    point["stored"] += 1
            ms = ev.get("duration_ms")
            if ms is not None:
                latencies.append(float(ms))
                for i, bound in enumerate(LATENCY_BUCKETS_MS):
                    if ms < bound:
                        latency_hist[i] += 1
                        break
                else:
                    latency_hist[-1] += 1
            if ev.get("depth") is not None:
                depths[int(ev["depth"])] += 1
            for dom, cnt in (data.get("ext_domains") or {}).items():
                external_domains[dom] += int(cnt)
        elif etype == "page_fetch_failed":
            totals["failed"] += 1
            if point:
                point["failed"] += 1
        elif etype == "page_skipped":
            totals["skipped"] += 1
        elif etype == "page_retry_scheduled":
            # The failure just before this wasn't final: the page goes back in
            # the queue, so it's counted when its last attempt finishes.
            totals["requeued"] += 1
            totals["failed"] = max(0, totals["failed"] - 1)
            if point:
                point["failed"] = max(0, point["failed"] - 1)
        elif etype == "page_dead_lettered":
            totals["dead_lettered"] += 1

    latencies.sort()
    labels = [f"<{b}" for b in LATENCY_BUCKETS_MS] + [f"≥{LATENCY_BUCKETS_MS[-1]}"]
    attempted = totals["ok"] + totals["failed"]
    return {
        "since": since,
        "until": until,
        "bucket_seconds": bucket,
        "crawls": sorted(crawls),
        "totals": {
            **totals,
            "success_rate": round(totals["ok"] / attempted, 4) if attempted else None,
            "avg_ms": round(sum(latencies) / len(latencies), 1) if latencies else None,
            "p50_ms": _percentile(latencies, 0.5),
            "p95_ms": _percentile(latencies, 0.95),
        },
        "series": series,
        "status_codes": [{"status": s, "count": c} for s, c in sorted(statuses.items())],
        "latency_histogram": [
            {"bucket": label, "count": c} for label, c in zip(labels, latency_hist, strict=True)
        ],
        "depths": [{"depth": d, "count": c} for d, c in sorted(depths.items())],
        "discovered_domains": [
            {"domain": d, "count": c} for d, c in discovered_domains.most_common(15)
        ],
        "external_domains": [
            {"domain": d, "count": c} for d, c in external_domains.most_common(15)
        ],
        "errors": [{"category": k, "count": c} for k, c in errors.most_common(12)],
    }


def compute_structure(
    seeds: Sequence[str],
    docs: Sequence[dict[str, Any]],
    edges: Sequence[tuple[int, str]],
    *,
    hubs: int = 15,
) -> dict[str, Any]:
    """Site structure of one crawl from its stored documents and link edges.

    The tree is a breadth-first shortest-link tree from the seeds over the
    *actual* stored links (not URL paths), so each page's parent is a page that
    really links to it. Pages not reachable that way (e.g. reached through a
    redirect) are reported as orphans.
    """
    by_url = {d["url"]: d for d in docs}
    by_id = {d["id"]: d for d in docs}
    crawl_domains = {d["registered_domain"] for d in docs}

    adjacency: dict[int, list[int]] = defaultdict(list)
    in_links: Counter[int] = Counter()
    internal = uncrawled = external = 0
    external_domains: Counter[str] = Counter()
    for src_id, dst_url in edges:
        target = by_url.get(dst_url)
        if target is not None:
            internal += 1
            if target["id"] != src_id:
                adjacency[src_id].append(target["id"])
                in_links[target["id"]] += 1
            continue
        dom = registered_domain(dst_url)
        if dom in crawl_domains:
            uncrawled += 1
        else:
            external += 1
            if dom:
                external_domains[dom] += 1
    out_links = Counter(src for src, _ in edges)

    parent: dict[int, int | None] = {}
    queue: deque[int] = deque()
    for seed in seeds:
        norm = normalize_url(seed) or seed
        doc = by_url.get(norm) or by_url.get(seed)
        if doc is not None and doc["id"] not in parent:
            parent[doc["id"]] = None
            queue.append(doc["id"])
    if not queue and docs:
        # Seed not stored (e.g. it redirected): root the tree at the shallowest page.
        root = min(docs, key=lambda d: (d["depth"], d["id"]))
        parent[root["id"]] = None
        queue.append(root["id"])
    while queue:
        node = queue.popleft()
        for child in adjacency.get(node, ()):
            if child not in parent:
                parent[child] = node
                queue.append(child)

    dup_groups: dict[str, list[int]] = defaultdict(list)
    for d in docs:
        if d.get("content_hash"):
            dup_groups[d["content_hash"]].append(d["id"])
    duplicates = [
        {"content_hash": h[:12], "urls": [by_id[i]["url"] for i in ids]}
        for h, ids in dup_groups.items()
        if len(ids) > 1
    ]
    dup_of = {i: h[:12] for h, ids in dup_groups.items() if len(ids) > 1 for i in ids}

    nodes = [
        {
            "id": d["id"],
            "url": d["url"],
            "title": d.get("title"),
            "http_status": d.get("http_status"),
            "depth": d.get("depth", 0),
            "domain": d["registered_domain"],
            "parent": parent.get(d["id"]),
            "reachable": d["id"] in parent,
            "in_links": in_links.get(d["id"], 0),
            "out_links": out_links.get(d["id"], 0),
            "duplicate_group": dup_of.get(d["id"]),
        }
        for d in docs
    ]
    depth_hist = Counter(n["depth"] for n in nodes)
    top = sorted(nodes, key=lambda n: n["in_links"], reverse=True)[:hubs]
    return {
        "nodes": nodes,
        "stats": {
            "pages": len(nodes),
            "internal_links": internal,
            "uncrawled_internal_links": uncrawled,
            "external_links": external,
            "orphans": sum(1 for n in nodes if not n["reachable"]),
            "duplicate_groups": len(duplicates),
            "max_depth": max(depth_hist) if depth_hist else 0,
        },
        "depths": [{"depth": d, "count": c} for d, c in sorted(depth_hist.items())],
        "hubs": [
            {"id": n["id"], "url": n["url"], "in_links": n["in_links"]}
            for n in top
            if n["in_links"] > 0
        ],
        "duplicates": duplicates[:50],
        "external_domains": [
            {"domain": d, "count": c} for d, c in external_domains.most_common(20)
        ],
    }
