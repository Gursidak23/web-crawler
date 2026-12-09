"""Tests for the worker's per-message processing step (no Kafka required).

We drive ``process_message`` with a fake ``enqueue`` and an in-memory seen-set,
fetching from a local fixture server.
"""

from urllib.parse import urlsplit

from crawler.config import get_settings
from crawler.dedup.seen import InMemoryUrlSeen
from crawler.fetcher import Fetcher
from crawler.models import FrontierItem
from crawler.pipeline import Pipeline, process_message
from crawler.storage.sinks import InMemoryDocumentSink

from .support import serve_site

SITE = {
    "/": (
        "<html><title>A</title><body>"
        '<a href="/b">b</a><a href="/c">c</a><a href="/b">dup-b</a>'
        "</body></html>"
    ),
    "/b": "<html><title>B</title><body>leaf</body></html>",
    "/c": "<html><title>C</title><body>leaf</body></html>",
}


async def test_process_message_enqueues_deduped_children():
    enqueued: list[FrontierItem] = []

    async def enqueue(item: FrontierItem) -> None:
        enqueued.append(item)

    seen = InMemoryUrlSeen()
    sink = InMemoryDocumentSink()
    settings = get_settings()

    async with serve_site(SITE) as base, Fetcher(settings) as fetcher:
        pipeline = Pipeline(fetcher, sink, settings)
        result = await process_message(
            pipeline, enqueue, seen, FrontierItem(url=base, depth=0), max_depth=2
        )

    assert result.fetched is True
    child_paths = sorted(urlsplit(i.url).path for i in enqueued)
    # /b appears twice on the page but must be enqueued once (seen-set dedup).
    assert child_paths == ["/b", "/c"]
    assert all(i.depth == 1 for i in enqueued)


async def test_process_message_stops_at_max_depth():
    enqueued: list[FrontierItem] = []

    async def enqueue(item: FrontierItem) -> None:
        enqueued.append(item)

    seen = InMemoryUrlSeen()
    sink = InMemoryDocumentSink()
    settings = get_settings()

    async with serve_site(SITE) as base, Fetcher(settings) as fetcher:
        pipeline = Pipeline(fetcher, sink, settings)
        await process_message(pipeline, enqueue, seen, FrontierItem(url=base, depth=2), max_depth=2)

    # At max depth we still fetch/store the page but do not enqueue children.
    assert enqueued == []
    assert len(sink.pages) == 1


async def test_process_message_records_the_same_events_as_the_engine():
    from crawler.events import ListEventSink

    async def enqueue(item: FrontierItem) -> None:
        return None

    events = ListEventSink()
    settings = get_settings()
    async with serve_site(SITE) as base, Fetcher(settings) as fetcher:
        pipeline = Pipeline(fetcher, InMemoryDocumentSink(), settings)
        await process_message(
            pipeline,
            enqueue,
            InMemoryUrlSeen(),
            FrontierItem(url=base, depth=0, crawl_id=5),
            max_depth=2,
            events=events,
            worker=301,
        )

    assert events.types()[:2] == ["page_fetch_started", "page_fetch_completed"]
    assert all(e["crawl_id"] == 5 for e in events.events)
    done = events.events[1]
    assert done["http_status"] == 200 and done["worker"] == 301
    assert done["data"]["links_total"] == 2  # the parser dedupes the repeated /b link
    discovered = [e for e in events.events if e["type"] == "url_discovered"]
    assert sorted(urlsplit(e["url"]).path for e in discovered) == ["/b", "/c"]
    assert {e["parent_url"] for e in discovered} == {base}
    assert {e["depth"] for e in discovered} == {1}


async def test_process_message_does_not_record_items_without_a_crawl():
    from crawler.events import ListEventSink

    async def enqueue(item: FrontierItem) -> None:
        return None

    events = ListEventSink()
    settings = get_settings()
    async with serve_site(SITE) as base, Fetcher(settings) as fetcher:
        pipeline = Pipeline(fetcher, InMemoryDocumentSink(), settings)
        await process_message(
            pipeline,
            enqueue,
            InMemoryUrlSeen(),
            FrontierItem(url=base, depth=0),
            max_depth=2,
            events=events,
        )
    assert events.events == []


async def test_worker_records_retries_and_dead_letters():
    from crawler.config import Settings
    from crawler.events import ListEventSink
    from crawler.frontier.messages import FrontierMessage
    from crawler.worker import CrawlWorker

    class FakeFrontier:
        def __init__(self) -> None:
            self.retry: list[FrontierMessage] = []
            self.dlq: list[FrontierMessage] = []

        async def send_retry(self, message: FrontierMessage) -> None:
            self.retry.append(message)

        async def send_dlq(self, message: FrontierMessage) -> None:
            self.dlq.append(message)

    settings = Settings()
    worker = CrawlWorker(settings, worker_index=3, record_events=False)
    assert worker.worker_base == 300
    events = ListEventSink()
    worker.events = events
    frontier = FakeFrontier()

    msg = FrontierMessage(url="https://s.com/x", depth=1, crawl_id=9)
    await worker._schedule_retry(msg, frontier, "ClientConnectorError(...)")  # type: ignore[arg-type]
    assert len(frontier.retry) == 1
    retry = events.events[-1]
    assert retry["type"] == "page_retry_scheduled" and retry["crawl_id"] == 9
    assert retry["data"]["retry"] == 1
    assert retry["data"]["max_retries"] == settings.kafka.max_retries

    msg.attempts = settings.kafka.max_retries
    await worker._schedule_retry(msg, frontier, "timeout")  # type: ignore[arg-type]
    assert len(frontier.dlq) == 1
    dead = events.events[-1]
    assert dead["type"] == "page_dead_lettered" and dead["url"] == "https://s.com/x"

    # Recrawl messages (no crawl) still retry, but aren't recorded.
    before = len(events.events)
    await worker._schedule_retry(FrontierMessage(url="https://s.com/y", depth=0), frontier)  # type: ignore[arg-type]
    assert len(events.events) == before
