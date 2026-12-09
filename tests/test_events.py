"""Crawler event recording: engine emission, pause/resume, persistence, API reads.

Runs against a localhost fixture site and a temporary SQLite database, so no
Docker/Kafka/Redis is needed.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
from collections.abc import AsyncIterator
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from crawler.api.app import create_app
from crawler.api.insights import compute_analytics, compute_structure, error_category
from crawler.api.routes import get_service
from crawler.api.service import SqlCrawlService
from crawler.config import Settings, get_settings
from crawler.events import ListEventSink
from crawler.fetcher import Fetcher
from crawler.frontier.memory import MemoryFrontier
from crawler.local_crawl import ACTIVE_ENGINES, execute_crawl
from crawler.pipeline import CrawlEngine, Pipeline
from crawler.storage.db import dispose_engine, ensure_schema, session_scope
from crawler.storage.orm import Crawl
from crawler.storage.sinks import InMemoryDocumentSink

from .support import serve_site

SITE = {
    "/": (
        "<html><title>Home</title><body>"
        '<a href="/a">a</a><a href="/missing">gone</a>'
        '<a href="https://external.example.org/x">ext</a>'
        "</body></html>"
    ),
    "/a": '<html><title>A</title><body><a href="/">home</a><a href="/b">b</a></body></html>',
    "/b": "<html><title>B</title><body>leaf</body></html>",
}


def _engine(pipeline: Pipeline, sink: ListEventSink, **kw) -> CrawlEngine:
    return CrawlEngine(
        pipeline,
        MemoryFrontier(),
        get_settings(),
        max_depth=kw.pop("max_depth", 3),
        max_pages=kw.pop("max_pages", 50),
        concurrency=kw.pop("concurrency", 2),
        same_domain_only=True,
        events=sink,
    )


async def test_engine_emits_discovery_tree_and_fetch_outcomes():
    events = ListEventSink(crawl_id=7)
    async with serve_site(SITE) as base, Fetcher(get_settings()) as fetcher:
        engine = _engine(Pipeline(fetcher, InMemoryDocumentSink(), get_settings()), events)
        await engine.run([base + "/"], crawl_id=7)

    by_type: dict[str, list[dict]] = {}
    for ev in events.events:
        by_type.setdefault(ev["type"], []).append(ev)
        assert ev["crawl_id"] == 7

    discovered = {e["url"]: e for e in by_type["url_discovered"]}
    seed = discovered[base + "/"]
    assert seed["parent_url"] is None and seed["depth"] == 0
    assert discovered[base + "/a"]["parent_url"] == base + "/"
    assert discovered[base + "/b"]["parent_url"] == base + "/a"
    assert discovered[base + "/b"]["depth"] == 2

    completed = {e["url"]: e for e in by_type["page_fetch_completed"]}
    home = completed[base + "/"]
    assert home["http_status"] == 200
    assert home["duration_ms"] is not None and home["worker"] in (0, 1)
    assert home["data"]["title"] == "Home"
    assert home["data"]["links_total"] == 3
    assert home["data"]["ext_domains"] == {"example.org": 1}
    assert completed[base + "/missing"]["http_status"] == 404

    started = [e["url"] for e in by_type["page_fetch_started"]]
    assert sorted(started) == sorted(completed)
    # Discovery always precedes the fetch of the same URL.
    order = [(e["type"], e["url"]) for e in events.events]
    for url in started:
        assert order.index(("url_discovered", url)) < order.index(("page_fetch_started", url))


async def test_engine_pause_holds_workers_until_resume():
    events = ListEventSink()
    async with serve_site(SITE) as base, Fetcher(get_settings()) as fetcher:
        engine = _engine(Pipeline(fetcher, InMemoryDocumentSink(), get_settings()), events)
        engine.pause()
        task = asyncio.create_task(engine.run([base + "/"]))
        await asyncio.sleep(0.2)
        assert engine.paused
        assert "page_fetch_started" not in events.types()
        assert engine.snapshot()["queued"] == 0  # seed taken, held at the gate
        engine.resume()
        stats = await asyncio.wait_for(task, 10)

    assert stats.processed == 4
    types = events.types()
    assert types.index("crawl_paused") < types.index("crawl_resumed")
    assert types.index("crawl_resumed") < types.index("page_fetch_started")


def test_error_category_and_analytics_buckets():
    rows = [
        {"type": "url_discovered", "ts": 100.0, "domain": "a.com", "crawl_id": 1},
        {
            "type": "page_fetch_completed",
            "ts": 101.0,
            "http_status": 200,
            "duration_ms": 120.0,
            "depth": 0,
            "crawl_id": 1,
            "data": {"stored": True, "ext_domains": {"x.org": 2}},
        },
        {
            "type": "page_fetch_completed",
            "ts": 102.0,
            "http_status": 404,
            "duration_ms": 80.0,
            "depth": 1,
            "crawl_id": 1,
            "data": {"stored": True},
        },
        {
            "type": "page_fetch_failed",
            "ts": 103.0,
            "crawl_id": 1,
            "data": {"error": "ClientConnectorError(ConnectionKey(...))"},
        },
        {"type": "page_skipped", "ts": 104.0, "status": "robots", "crawl_id": 1},
    ]
    assert error_category(rows[3]) == "ClientConnectorError"
    out = compute_analytics(rows, 90.0, 150.0)
    totals = out["totals"]
    assert totals["ok"] == 1 and totals["failed"] == 2 and totals["discovered"] == 1
    assert totals["success_rate"] == pytest.approx(1 / 3, abs=1e-3)
    assert sum(p["fetched"] for p in out["series"]) == 1
    assert {e["category"] for e in out["errors"]} == {
        "HTTP 404",
        "ClientConnectorError",
        "skipped: robots",
    }
    assert out["external_domains"] == [{"domain": "x.org", "count": 2}]
    assert out["status_codes"] == [{"status": 200, "count": 1}, {"status": 404, "count": 1}]


def test_structure_uses_real_links_not_url_paths():
    docs = [
        {
            "id": 1,
            "url": "https://s.com/",
            "registered_domain": "s.com",
            "depth": 0,
            "content_hash": "h1",
        },
        # Deep URL path, but linked straight from the home page.
        {
            "id": 2,
            "url": "https://s.com/x/y/z",
            "registered_domain": "s.com",
            "depth": 1,
            "content_hash": "h2",
        },
        {
            "id": 3,
            "url": "https://s.com/x",
            "registered_domain": "s.com",
            "depth": 2,
            "content_hash": "h2",
        },
        {
            "id": 4,
            "url": "https://s.com/orphan",
            "registered_domain": "s.com",
            "depth": 1,
            "content_hash": None,
        },
    ]
    edges = [
        (1, "https://s.com/x/y/z"),
        (2, "https://s.com/x"),
        (1, "https://s.com/x"),
        (1, "https://other.net/"),
        (2, "https://s.com/never-crawled"),
    ]
    out = compute_structure(["https://s.com/"], docs, edges)
    nodes = {n["id"]: n for n in out["nodes"]}
    assert nodes[2]["parent"] == 1
    assert nodes[3]["parent"] == 1  # shortest link path, not the URL hierarchy
    assert nodes[4]["reachable"] is False
    assert out["stats"]["orphans"] == 1
    assert out["stats"]["external_links"] == 1
    assert out["stats"]["uncrawled_internal_links"] == 1
    assert out["duplicates"][0]["urls"] == ["https://s.com/x/y/z", "https://s.com/x"]
    assert out["hubs"][0]["url"] == "https://s.com/x"


@contextlib.asynccontextmanager
async def _sqlite(tmp_path: Path) -> AsyncIterator[Settings]:
    await dispose_engine()
    settings = Settings()
    settings.postgres.dsn = f"sqlite+aiosqlite:///{tmp_path / 'events.db'}"
    await ensure_schema(settings)
    try:
        yield settings
    finally:
        await dispose_engine()


async def test_execute_crawl_persists_events_and_service_reads_them(tmp_path: Path):
    async with _sqlite(tmp_path) as settings, serve_site(SITE) as base:
        async with session_scope(settings) as session:
            crawl = Crawl(name="t", seeds=[base + "/"], status="running", max_depth=3, max_pages=50)
            session.add(crawl)
            await session.flush()
            crawl_id = crawl.id

        await execute_crawl(
            settings,
            crawl_id=crawl_id,
            seeds=[base + "/"],
            max_depth=3,
            max_pages=50,
            concurrency=2,
            polite=False,
            dedup=False,
        )
        assert crawl_id not in ACTIVE_ENGINES

        service = SqlCrawlService(settings)
        page = await service.list_events(crawl_id, 0, 1000)
        types = [e.type for e in page.items]
        assert types[0] == "crawl_started" and types[-1] == "crawl_completed"
        assert types.count("page_fetch_started") == 4
        ids = [e.id for e in page.items]
        assert ids == sorted(ids)

        detail = await service.get_crawl(crawl_id)
        assert detail is not None
        assert detail.status == "completed"
        assert detail.urls_discovered == 4
        assert detail.pages_fetched == 3 and detail.pages_failed == 1
        assert detail.live is None and detail.controllable is False

        # Cursor paging resumes exactly after the last seen id.
        tail = await service.list_events(crawl_id, ids[-3], 1000)
        assert [e.id for e in tail.items] == ids[-2:]

        chunks = [c async for c in service.stream_events(crawl_id, 0, follow=False)]
        batches = [c for c in chunks if c.startswith("id: ")]
        assert batches
        payload = json.loads(batches[0].split("data: ", 1)[1])
        assert payload[0]["type"] == "crawl_started"
        assert batches[-1].startswith(f"id: {ids[-1]}\n")

        structure = await service.structure(crawl_id)
        assert structure is not None
        assert structure["stats"]["pages"] == 4
        assert structure["external_domains"][0]["domain"] == "example.org"

        docs = await service.list_documents(50, 0, None, None, crawl_id=crawl_id)
        assert docs.total == 4

        stats = await service.analytics(0, 4e9, crawl_id)
        assert stats["totals"]["discovered"] == 4


def test_new_routes_are_wired(tmp_path: Path):
    class Fake:
        async def pause_crawl(self, crawl_id):
            from crawler.api.service import CrawlControlError

            raise CrawlControlError("not running")

        async def list_events(self, crawl_id, after_id, limit):
            from crawler.api.schemas import EventOut, EventPage

            item = EventOut(id=after_id + 1, crawl_id=crawl_id, type="url_discovered", ts=1.0)
            return EventPage(items=[item], next_after_id=after_id + 1, has_more=False)

        async def latest_event_id(self):
            return 0

        async def stream_events(self, crawl_id, after_id, **_kw):
            yield f"id: {after_id + 1}\nevent: batch\ndata: []\n\n"

    app = create_app()
    app.dependency_overrides[get_service] = lambda: Fake()
    client = TestClient(app)

    assert client.post("/api/v1/crawls/3/pause").status_code == 409
    resp = client.get("/api/v1/crawls/3/events?after_id=5")
    assert resp.json()["items"][0]["id"] == 6
    stream = client.get("/api/v1/events/stream?follow=false", headers={"Last-Event-ID": "41"})
    assert stream.headers["content-type"].startswith("text/event-stream")
    assert stream.text.startswith("id: 42\n")
    assert client.get("/api/v1/live").json() == []
    assert client.get("/api/v1/analytics?since=10&until=5").status_code == 422


async def test_reconcile_marks_orphaned_crawls_interrupted(tmp_path: Path):
    from crawler.local_crawl import reconcile_interrupted

    async with _sqlite(tmp_path) as settings:
        async with session_scope(settings) as session:
            session.add_all(
                [
                    Crawl(name="a", seeds=[], status="running", max_depth=1, max_pages=1),
                    Crawl(name="b", seeds=[], status="completed", max_depth=1, max_pages=1),
                ]
            )
        ids = await reconcile_interrupted(settings)
        assert len(ids) == 1
        service = SqlCrawlService(settings)
        detail = await service.get_crawl(ids[0])
        assert detail is not None and detail.status == "interrupted"
        page = await service.list_events(ids[0], 0, 10)
        assert [e.type for e in page.items] == ["crawl_stopped"]


async def test_fetcher_reports_attempts_and_last_elapsed_on_failure():
    settings = Settings()
    settings.fetch.retries = 1
    async with Fetcher(settings) as fetcher:
        # A closed local port fails fast on every attempt.
        result = await fetcher.fetch("http://127.0.0.1:9/")
    assert result.error is not None
    assert result.attempts == 2


def test_analytics_does_not_count_retried_failures_as_final():
    base = 1_000.0
    rows = [
        {
            "type": "page_fetch_failed",
            "ts": base + 1,
            "url": "u",
            "data": {"error": "TimeoutError()"},
        },
        {"type": "page_retry_scheduled", "ts": base + 1, "url": "u", "data": {"retry": 1}},
        {
            "type": "page_fetch_completed",
            "ts": base + 5,
            "url": "u",
            "http_status": 200,
            "duration_ms": 120.0,
            "data": {"attempts": 3, "stored": True},
        },
        {"type": "page_fetch_failed", "ts": base + 6, "url": "v", "data": {"error": "x"}},
        {"type": "page_dead_lettered", "ts": base + 6, "url": "v", "data": {}},
    ]
    totals = compute_analytics(rows, base, base + 60)["totals"]
    assert totals["ok"] == 1
    assert totals["failed"] == 1  # only v, which was given up on
    assert totals["requeued"] == 1
    assert totals["dead_lettered"] == 1
    assert totals["fetch_retries"] == 2


async def test_distributed_crawl_start_is_recorded(tmp_path: Path):
    from crawler.api.schemas import CrawlCreate

    async with _sqlite(tmp_path) as settings:
        async with session_scope(settings) as session:
            crawl = Crawl(
                name="d", seeds=["https://s.com/"], status="running", max_depth=2, max_pages=10
            )
            session.add(crawl)
            await session.flush()
            crawl_id = crawl.id
        service = SqlCrawlService(settings)
        await service._record_distributed_start(
            crawl_id, ["https://s.com/"], CrawlCreate(seeds=["https://s.com/"], max_depth=2)
        )
        page = await service.list_events(crawl_id, 0, 10)
        assert [e.type for e in page.items] == ["crawl_started", "url_discovered"]
        assert page.items[0].data["distributed"] is True
        assert page.items[1].depth == 0 and page.items[1].data == {"seed": True}
