# Distributed Web Crawler (Python)

A horizontally-scalable web crawler built to demonstrate real systems-design
depth: a Kafka-backed URL frontier, per-domain politeness, deliberate
data-structure choices (Bloom filter, SimHash, consistent hashing), and
operational maturity (tests, metrics, dashboards, CI).

It is built in independent phases, so every layer can be run and demoed on its
own. See [`DESIGN.md`](DESIGN.md) for the engineering trade-offs behind each
decision.

## Highlights

- **Async fetch pipeline** built on `asyncio` + `aiohttp` with bounded global and
  per-host concurrency, retries, timeouts and streaming size caps.
- **URL frontier** that is pluggable: an in-memory BFS frontier for single-node
  runs, or a **Kafka**-backed distributed frontier **partitioned by registered
  domain** (via a consistent-hash ring) so one worker owns a domain at a time -
  natural politeness and cache locality.
- **Politeness**: `robots.txt` parsing (with `crawl-delay`/wildcards) cached in an
  LRU + Redis, and a per-host **token-bucket rate limiter** implemented as an
  atomic **Redis + Lua** script.
- **Deduplication** as a data-structure showcase: a hand-rolled, Redis-backed
  **scalable Bloom filter** for the URL seen-set, and **64-bit SimHash** +
  Hamming distance with **LSH banding** for near-duplicate page detection.
- **Sharding**: a `ConsistentHashRing` (virtual nodes) maps domains to workers
  with minimal key movement when the worker set changes.
- **Storage**: pluggable SQL backend — an embedded **SQLite** file by default
  (zero external services) or **Postgres** for the distributed fleet — holding
  document metadata + the link graph; raw page bodies go inline or to MinIO.
- **WebSpider UI**: a built-in app at `/` (vanilla ES modules + Canvas +
  Chart.js, no build step). Its home page is the **Live Spider Explorer**: type
  any URL, and a robotic spider walks across the real rendered page to the links
  the crawler follows (see below). Crawl History lists every crawl with its
  outcome and pause/resume/stop; the Live Observatory charts recorded crawler
  events. Search covers stored pages. The previous dashboard stays available
  at `/classic`.
- **Observability**: Prometheus metrics on `/metrics` (optionally scraped by a
  natively-run Prometheus/Grafana) — fetch rate, latency p50/p95/p99, frontier
  depth, dedup hit ratio.
- **Tests**: `pytest` unit tests (no services needed) + optional Testcontainers
  integration tests; GitHub Actions CI runs lint + type-check + tests.

## Architecture

```mermaid
flowchart LR
    Seeds["Seed URLs / Control API"]
    subgraph workers [Crawler workers - scalable, stateless]
        Frontier["Frontier consumer"]
        Robots["Robots + politeness (token bucket)"]
        Fetcher["Async fetcher (aiohttp)"]
        Parser["Parser + URL normalizer"]
        Dedup["Dedup: Bloom (URL) + SimHash (content)"]
    end
    Kafka[["Kafka: frontier / parsed / retry / dlq"]]
    Redis[("Redis: Bloom, token buckets, robots+DNS cache, LSH bands")]
    Postgres[("Postgres: documents + link graph + domains")]
    Object[("MinIO: raw page bodies")]
    Prom["Prometheus + Grafana"]

    Seeds --> Kafka
    Kafka --> Frontier
    Frontier --> Robots
    Robots -->|"allowed + within rate"| Fetcher
    Robots -->|"rate/robots state"| Redis
    Fetcher -->|"raw body"| Object
    Fetcher --> Parser
    Parser --> Dedup
    Dedup -->|"seen?"| Redis
    Dedup -->|"new links, partitioned by domain"| Kafka
    Parser -->|"metadata + link edges"| Postgres
    workers --> Prom
```

## Tech stack

Python 3.11+, asyncio, aiohttp, selectolax, tldextract/w3lib, protego (robots),
aiokafka, redis, SQLAlchemy 2.0 (async) with SQLite (aiosqlite) or Postgres
(asyncpg) + Alembic, MinIO, FastAPI + Jinja2 dashboard, Prometheus, structlog,
pydantic-settings, pytest + Testcontainers, ruff + mypy. Managed with
[`uv`](https://docs.astral.sh/uv/).

## Getting started

No Docker required. Out of the box the crawler runs on an **embedded SQLite
database** with an in-memory frontier and in-process rate limiting / dedup, so a
single machine needs nothing but Python.

### Prerequisites

- Python 3.11+ (3.11 or 3.12)
- Optionally [`uv`](https://docs.astral.sh/uv/) (`pip install uv`) for the manual path below

### Quick start (recommended)

```bash
bash run.sh            # creates an isolated venv, installs, and serves the dashboard
bash run.sh --seeds https://example.com --max-pages 100
```

`run.sh` is self-contained: it builds a local `.venv` (so nothing conflicts with
your system Python), installs the project, and starts everything. Re-running is
cheap — the venv and install happen only once. Pass `PYTHON=python3.12 bash run.sh`
to pick a specific interpreter.

### 1) Manual install (alternative)

```bash
uv venv --python 3.11
uv pip install -e ".[dev]"
# ...or with plain tooling:
#   python3.11 -m venv .venv && . .venv/bin/activate && pip install -e ".[dev]"
```

The SQLite schema is created automatically on first use (crawl / API startup),
so there is no migration step for the default setup.

### 2) Run everything at once

```bash
# Serve the API + dashboard at http://localhost:8010/
bash run.sh                 # (or: uv run python run.py)

# ...or also launch a single-node crawl that streams into the dashboard live
bash run.sh --seeds https://example.com --max-pages 100
```

Then open **http://localhost:8010/** for the dashboard (submit crawls, watch
live stats, browse domains, the link graph, and stored documents); API docs are
at `/docs`. Run `python run.py --help` for all options (host/port, crawl
depth/pages/concurrency, and `--distributed` to launch the API + Kafka workers).

### 3) Or drive it directly

```bash
uv run crawler crawl https://example.com --max-depth 2 --max-pages 50   # one-off CLI crawl
uv run uvicorn crawler.api.app:app --port 8010                          # API + dashboard only
```

Pages, metadata and the link graph are written to `./crawler.db` (add
`--dry-run` to the CLI crawl to print results without touching the database).

### 4) (Optional) Scale out to the distributed fleet

The distributed frontier/worker path uses Postgres + Redis + Kafka. Install
them natively (or use managed services) and point the crawler at them:

```bash
export CRAWLER_POSTGRES__DSN=postgresql+asyncpg://crawler:crawler@localhost:5432/crawler
export CRAWLER_REDIS__URL=redis://localhost:6379/0
export CRAWLER_KAFKA__BOOTSTRAP_SERVERS=localhost:9092
export CRAWLER_FRONTIER__BACKEND=kafka

uv run alembic upgrade head                                   # Postgres schema
uv run uvicorn crawler.api.app:app --port 8010                # control plane
uv run python -m crawler.worker --metrics-port 8001 --worker-index 0   # one per worker, distinct index
```

## CLI

The `crawler` entry point bundles operational helpers (run `crawler --help`):

| Command             | What it does                                                            |
| ------------------- | ----------------------------------------------------------------------- |
| `crawl <seeds...>`  | Single-node BFS crawl (flags: `--polite`, `--dedup`, `--conditional`, `--store-bodies`, `--dry-run`) |
| `seed <seeds...>`   | Publish seed URLs to the Kafka frontier                                 |
| `worker`            | Run a distributed worker consuming the Kafka frontier                   |
| `recrawl`           | Re-enqueue the stalest stored pages (freshness scheduler)               |
| `graph`             | Recompute link-graph in/out-degree and print the most-linked pages      |
| `ring-demo`         | Show consistent-hash load balance + rebalance churn vs naive `hash % N` |
| `bench`             | Throughput benchmark against a generated fixture site                   |

## Control-plane API

Mounted under `/api/v1`, with interactive OpenAPI docs at `/docs`:

| Method & path             | Purpose                                            |
| ------------------------- | -------------------------------------------------- |
| `POST /api/v1/crawls`     | Create a crawl and seed the frontier               |
| `GET /api/v1/crawls`      | List recent crawls + their document counts         |
| `GET /api/v1/stats`       | Document/edge/domain counts + per-status histogram |
| `GET /api/v1/domains`     | Top registered domains by document count           |
| `GET /api/v1/documents`   | Browse/search stored documents (paginated)         |
| `GET /api/v1/documents/{id}` | A document's metadata + its outbound links      |
| `GET /api/v1/graph`       | Most linked-to pages (by in-degree)                |
| `GET /api/v1/crawls/{id}` | Crawl detail: event counts, live engine state      |
| `POST /api/v1/crawls/{id}/pause` · `/resume` | Pause/resume an in-process crawl (409 otherwise) |
| `GET /api/v1/crawls/{id}/events` | Recorded crawl events (cursor-paged by id)  |
| `GET /api/v1/crawls/{id}/structure` | Link-tree structure: depths, hubs, orphans, duplicates |
| `GET /api/v1/events/stream` | Server-Sent Events: live event batches (`Last-Event-ID` resumable) |
| `GET /api/v1/live`        | Snapshot of in-process engines (workers, in-flight URLs) |
| `GET /api/v1/analytics`   | Time-series + distributions (`window=15m\|1h\|24h\|7d` or `since`/`until`) |
| `GET /api/v1/documents/export` | Export documents as CSV or JSON             |
| `GET /api/v1/documents/lookup?url=` | A stored document by URL                |

Crawl events are persisted in the `crawl_event` table (migration
`0003_crawl_event`; on SQLite the schema is created automatically). They power
the history, analytics and the live event stream. Both execution modes record the same
page events: crawls submitted from the API/UI run in-process, and with the Kafka
frontier the API records the crawl start and seeds while each worker records
fetches, discovered links, re-queues (`page_retry_scheduled`) and give-ups
(`page_dead_lettered`). Run workers with distinct `--worker-index N` values so
their spiders get stable, non-overlapping IDs (`N*100 + slot`; `run.py` does
this), or `--no-events` to turn recording off. A distributed crawl has no single
end point, so it stays `running` in the UI until you stop the workers.

Retries are counted separately from failures: a fetch that succeeded on a later
attempt reports `attempts`, and a page a worker re-queued is not counted as
failed unless it is finally dead-lettered. `GET /api/v1/crawls/{id}` includes
`retries`, and analytics totals include `fetch_retries`, `requeued` and
`dead_lettered`.

## Live Spider Explorer

The dashboard's home page (`/`, also `#/explorer?url=…`) opens a real page in
a server-side headless Chromium. A robotic spider then walks across that rendered page to the links
the crawler follows. The browser is optional:

```bash
pip install -e '.[browser]'      # Playwright
playwright install chromium      # or: CRAWLER_BROWSER__EXECUTABLE_PATH=/path/to/chromium
```

How it fits together:

- **The crawler does the crawling.** It discovers, queues, fetches, parses,
  de-duplicates and stores every page, and records its usual events. The
  Explorer creates an ordinary in-process crawl and watches it through an event
  tap.
- **The browser renders and measures.** Frames stream from the Chrome DevTools
  screencast over a WebSocket. Each frame carries its scroll offset, so the
  spider stays aligned with the page while it scrolls. A read-only script
  measures link boxes, visibility and sticky/fixed placement. It also reads
  fields the crawler doesn't extract (meta description, headings, images,
  JSON-LD types); the UI labels these "rendered DOM" and doesn't store them.
- **The spider moves in step with the browser.** The server announces each move
  with real coordinates and waits, with a time limit, for a viewer's spider to
  arrive before it clicks through.

There are two modes:

| Mode | Crawler | Browser |
| ---- | ------- | ------- |
| Interactive (default) | One worker. A step hook runs before each fetch. | Returns to the page that links to the URL, scrolls to the real anchor, walks to it, inspects it and follows it. The crawler then fetches and extracts that same URL. |
| Standard | Normal concurrency. | Follows behind, showing pages the crawler has already fetched. It reports how many fetched pages it hasn't shown yet. |

Any address works as a start URL:

- `example.com` or `//host/path` get `https://` added; other schemes are refused.
- The start URL's redirects are followed first (`HEAD`, each hop SSRF-checked,
  no page body read), so `http://github.com` or a domain that moved starts the
  crawl, and its domain scope, from where the site really is.
- Files the browser would download (PDF, archives) show a "file, not a page"
  card while the crawler still fetches and records them. JSON and plain text
  render as text.
- The Extracted data panel explains short results: near-duplicate pages,
  non-HTML content, and sites that build their links with JavaScript (links in
  the rendered page but none in the HTML the crawler downloaded).
- A long robots.txt `Crawl-delay` is announced, so the wait doesn't look like a
  hang. Browser network errors are shown in plain words.

In interactive mode, a link that isn't rendered on its page (a collapsed menu
or language list, for example) is moved to the back of the crawler's own queue
once, so visible links are visited first. Nothing is dropped, and there is no
second queue.

Safety:

- robots.txt and the crawl's domain scope apply.
- The browser refuses every request, including sub-resources, to loopback,
  private, link-local or other non-public addresses.
  `CRAWLER_BROWSER__ALLOW_PRIVATE_HOSTS=true` turns this off for trusted local
  test sites.
- Pop-ups, dialogs, downloads and service workers are blocked, and no
  user-supplied script ever runs in the page.

Limits: `CRAWLER_BROWSER__MAX_SESSIONS` (default 2) and
`CRAWLER_BROWSER__MAX_PAGES` (default 60).

API: `POST /api/v1/explorer/sessions` · `GET /api/v1/explorer/sessions` ·
`DELETE /api/v1/explorer/sessions/{id}` · WebSocket
`/api/v1/explorer/sessions/{id}/ws`. Pause, resume and stop use the normal
crawl endpoints with the session's `crawl_id`.

## Configuration

All settings use the `CRAWLER_` prefix with `__` for nesting (see
[`crawler/config.py`](crawler/config.py) and [`.env.example`](.env.example)),
e.g. `CRAWLER_FETCH__CONCURRENCY=200`, `CRAWLER_FRONTIER__BACKEND=kafka`.

## Security (public deployments)

- **Authentication.** Set `CRAWLER_AUTH__PASSWORD` (and optionally
  `CRAWLER_AUTH__USERNAME`, default `admin`) to require HTTP Basic auth on the
  dashboard, every API route and the explorer WebSocket. `/health` stays open for
  platform health checks. `run.py` refuses to listen on anything but loopback
  while no password is set. Serve over HTTPS: Basic credentials are only encoded.
- **SSRF guard.** The fetcher refuses to connect to loopback, private, link-local
  (including cloud metadata at `169.254.169.254`) and other non-public addresses.
  The check runs on the resolved address of every connection, so it also covers
  redirects and DNS rebinding. To crawl a trusted local test site such as
  `python -m http.server`, set `CRAWLER_FETCH__ALLOW_PRIVATE_HOSTS=true`.
  The browser explorer has the same guard (`CRAWLER_BROWSER__ALLOW_PRIVATE_HOSTS`).

## Testing

```bash
uv run pytest -q             # unit tests (no Docker required)
uv run pytest -m integration # Testcontainers integration tests (requires Docker)
```

Integration tests are marked `integration` and skip automatically when Docker is
unavailable, so the default `pytest` run works everywhere.

## Benchmarks

A reproducible throughput benchmark ships in the box: it generates an
interlinked fixture site in-process and crawls it through the real pipeline
(fetch -> parse -> SimHash dedup), no infrastructure required.

```bash
uv run crawler bench --pages 1000 --concurrency 50
```

Representative single-node run (Apple-class laptop, fixture server sharing the
crawler's event loop, so tail latency is pessimistic; **throughput** is the
meaningful figure):

| Scenario                         | Pages/s | p50    | p95    | p99     | Dedup hit ratio |
| -------------------------------- | ------- | ------ | ------ | ------- | --------------- |
| Single-node, in-memory frontier  | ~960    | ~47 ms | ~61 ms | ~221 ms | 10.0%           |
| 3 workers, Kafka frontier        | scales ~linearly with workers; run a Postgres/Redis/Kafka stack to measure on your hardware |

The 10% dedup hit ratio matches the benchmark's 1-in-10 near-duplicate cluster,
confirming SimHash + LSH detection end-to-end.

## Observability

- Dashboard: the API serves the WebSpider UI (Live Spider Explorer first) at http://localhost:8010/
  (classic dashboard at `/classic`).
- Metrics: every process serves `/metrics` (worker on `--metrics-port`, API on
  `:8010/metrics`) in Prometheus format; point a natively-run Prometheus at
  those targets (see `monitoring/prometheus.yml`) to feed Grafana if desired.

## Project layout

- `fetcher/` - async HTTP downloader + DNS cache
- `robots/` - robots.txt cache + per-host politeness
- `parser/` - HTML parsing, link extraction, URL normalization
- `frontier/` - in-memory + Kafka frontier backends (Mercator front/back queues)
- `dedup/` - Bloom filter, SimHash, LSH
- `ratelimit/` - Redis + Lua token bucket
- `sharding/` - consistent-hash ring
- `storage/` - SQLAlchemy models, repositories, object store
- `pipeline/` - fetch -> parse -> dedup -> store -> enqueue orchestration
- `api/` - FastAPI control plane + metrics
