"""Crawler event recording.

The crawl engine reports what it is doing (URL discovered, fetch started,
fetch finished, page skipped, crawl paused, ...) through an :class:`EventSink`.
``emit`` is synchronous and cheap so it can sit on the hot path; the production
sink, :class:`EventRecorder`, buffers events in memory and bulk-inserts them
into the ``crawl_event`` table on a short interval.

That table is the single source of truth for the dashboard's live stream (the
API tails it over Server-Sent Events, using the row id as a resumable cursor),
its analytics, and session replay. The default :class:`NullEventSink` keeps the
engine free of any storage dependency when events aren't wanted (tests, CLI).

Event types
-----------
``crawl_started`` ``crawl_paused`` ``crawl_resumed`` ``crawl_completed``
``crawl_stopped`` ``crawl_failed`` ``url_discovered`` ``page_fetch_started``
``page_fetch_completed`` ``page_fetch_failed`` ``page_skipped``
``page_retry_scheduled`` ``page_dead_lettered`` (distributed workers only)

Both the in-process engine and the distributed Kafka worker report a page's
outcome through :func:`emit_page_outcome`, so the dashboard sees the same
events whichever runs the crawl.
"""

from __future__ import annotations

import asyncio
import contextlib
import time
from collections import Counter
from collections.abc import Callable
from typing import TYPE_CHECKING, Any, Protocol

from .config import Settings
from .logging_setup import get_logger
from .url_utils import registered_domain

if TYPE_CHECKING:
    from .models import FrontierItem, ProcessResult

log = get_logger(__name__)

EVENT_TYPES = frozenset(
    {
        "crawl_started",
        "crawl_paused",
        "crawl_resumed",
        "crawl_completed",
        "crawl_stopped",
        "crawl_failed",
        "url_discovered",
        "page_fetch_started",
        "page_fetch_completed",
        "page_fetch_failed",
        "page_skipped",
        "page_retry_scheduled",
        "page_dead_lettered",
    }
)

# Columns stored natively on crawl_event; anything else goes into ``data``.
_COLUMNS = ("url", "parent_url", "depth", "http_status", "duration_ms", "worker", "status")


class EventSink(Protocol):
    def emit(self, type: str, **fields: Any) -> None: ...


class NullEventSink:
    """Discards events. The engine's default, so recording is strictly opt-in."""

    def emit(self, type: str, **fields: Any) -> None:
        return None


def build_event_row(crawl_id: int | None, type: str, fields: dict[str, Any]) -> dict[str, Any]:
    """Shape one event into a ``crawl_event`` row (columns + JSON ``data``)."""
    row: dict[str, Any] = {"crawl_id": crawl_id, "type": type, "ts": time.time()}
    extra: dict[str, Any] = {}
    for key, value in fields.items():
        if key in _COLUMNS:
            row[key] = value
        elif value is not None:
            extra[key] = value
    for key in _COLUMNS:
        row.setdefault(key, None)
    url = row.get("url")
    row["domain"] = registered_domain(url) if url else None
    row["data"] = extra or None
    return row


def _pop_crawl_id(default: int | None, fields: dict[str, Any]) -> int | None:
    # A sink serving several crawls (the distributed worker) passes crawl_id per
    # event; a per-crawl sink uses its own.
    value = fields.pop("crawl_id", None)
    return default if value is None else value


class BoundEventSink:
    """Adds a fixed ``crawl_id`` to every event emitted through another sink."""

    def __init__(self, sink: EventSink, crawl_id: int | None) -> None:
        self.sink = sink
        self.crawl_id = crawl_id

    def emit(self, type: str, **fields: Any) -> None:
        self.sink.emit(type, crawl_id=self.crawl_id, **fields)


def emit_page_outcome(
    events: EventSink,
    item: FrontierItem,
    result: ProcessResult,
    *,
    worker: int | None,
    total_ms: float,
    out_of_scope: Counter[str],
) -> None:
    """Report how one page ended: fetched, failed, or skipped without a request."""
    common: dict[str, Any] = {
        "url": item.url,
        "depth": item.depth,
        "worker": worker,
        "http_status": result.http_status,
        "duration_ms": result.fetch_ms,
        "total_ms": total_ms,
        "attempts": result.attempts if result.attempts > 1 else None,
    }
    if result.skipped == "fetch_error":
        events.emit("page_fetch_failed", status="error", error=(result.error or "")[:500], **common)
        return
    if not result.fetched:
        # robots / circuit_open / budget_exhausted: no request was made.
        events.emit("page_skipped", status=result.skipped, **common)
        return
    record = result.record
    status = (
        "not_modified"
        if result.skipped == "not_modified"
        else ("duplicate" if result.duplicate else "ok")
    )
    events.emit(
        "page_fetch_completed",
        status=status,
        title=(record.title or "")[:300] if record and record.title else None,
        content_type=record.content_type if record else None,
        bytes=record.content_length if record else None,
        final_url=record.url if record and record.url != item.url else None,
        links_total=len(result.links),
        links_external=sum(out_of_scope.values()),
        ext_domains=dict(out_of_scope.most_common(20)) or None,
        stored=result.stored,
        **common,
    )


class TapEventSink:
    """Forward every event to ``sink`` and hand a copy to an in-process ``tap``.

    The tap must be cheap and non-blocking; its errors never reach the crawler.
    """

    def __init__(self, sink: EventSink, tap: Callable[[str, dict[str, Any]], None]) -> None:
        self.sink = sink
        self.tap = tap

    def emit(self, type: str, **fields: Any) -> None:
        self.sink.emit(type, **fields)
        try:
            self.tap(type, dict(fields))
        except Exception:  # noqa: BLE001 - an observer must not break the crawl
            log.exception("event_tap_failed", type=type)


class ListEventSink:
    """Keeps events in a list - for tests and in-memory introspection."""

    def __init__(self, crawl_id: int | None = None) -> None:
        self.crawl_id = crawl_id
        self.events: list[dict[str, Any]] = []

    def emit(self, type: str, **fields: Any) -> None:
        crawl_id = _pop_crawl_id(self.crawl_id, fields)
        self.events.append(build_event_row(crawl_id, type, fields))

    def types(self) -> list[str]:
        return [e["type"] for e in self.events]


class EventRecorder:
    """Buffers events and bulk-writes them to ``crawl_event`` in the background.

    Use as an async context manager around the crawl::

        async with EventRecorder(settings, crawl_id) as events:
            engine = CrawlEngine(..., events=events)

    Leaving the context performs a final flush, so terminal events emitted just
    before exit (``crawl_completed`` etc.) are persisted.
    """

    # Upper bound on buffered rows if the database falls behind; beyond this the
    # oldest events are dropped (and logged) rather than growing without limit.
    MAX_BUFFER = 200_000

    def __init__(
        self,
        settings: Settings | None,
        crawl_id: int | None,
        *,
        flush_interval: float = 0.25,
        batch_size: int = 1000,
    ) -> None:
        self.settings = settings
        self.crawl_id = crawl_id
        self.flush_interval = flush_interval
        self.batch_size = batch_size
        self._buffer: list[dict[str, Any]] = []
        self._task: asyncio.Task[None] | None = None
        self._lock = asyncio.Lock()
        self.dropped = 0
        self.written = 0

    def emit(self, type: str, **fields: Any) -> None:
        crawl_id = _pop_crawl_id(self.crawl_id, fields)
        self._buffer.append(build_event_row(crawl_id, type, fields))
        overflow = len(self._buffer) - self.MAX_BUFFER
        if overflow > 0:
            del self._buffer[:overflow]
            self.dropped += overflow

    async def __aenter__(self) -> EventRecorder:
        self.start()
        return self

    async def __aexit__(self, *_exc: object) -> None:
        await self.close()

    def start(self) -> None:
        if self._task is None:
            self._task = asyncio.create_task(self._run(), name=f"events-{self.crawl_id}")

    async def close(self) -> None:
        if self._task is not None:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
            self._task = None
        await self.flush()
        if self.dropped:
            log.warning("events_dropped", crawl_id=self.crawl_id, dropped=self.dropped)

    async def _run(self) -> None:
        while True:
            await asyncio.sleep(self.flush_interval)
            try:
                # Shielded so cancelling the loop (on close) never interrupts a
                # half-committed batch; close() then waits on the lock.
                await asyncio.shield(self.flush())
            except asyncio.CancelledError:
                raise
            except Exception:
                # Keep the buffer and retry on the next tick; a transient DB
                # error must never take the crawl down.
                log.warning("events_flush_failed", crawl_id=self.crawl_id, exc_info=True)

    async def flush(self) -> None:
        from sqlalchemy import insert

        from .storage.db import session_scope
        from .storage.orm import CrawlEvent

        async with self._lock:
            while self._buffer:
                batch = self._buffer[: self.batch_size]
                async with session_scope(self.settings) as session:
                    await session.execute(insert(CrawlEvent), batch)
                # Only drop rows once they're committed.
                del self._buffer[: len(batch)]
                self.written += len(batch)
