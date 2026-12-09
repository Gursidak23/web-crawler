"""Service layer behind the control-plane API.

Keeps the route handlers thin: they call a :class:`CrawlService`, which owns the
database access (via repositories) and frontier seeding. A Protocol lets tests
swap in an in-memory fake with no Postgres/Kafka.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncIterator, Callable
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, Protocol

from ..config import Settings, get_settings
from ..logging_setup import get_logger
from ..storage.db import session_scope
from ..storage.orm import Crawl, Document
from ..storage.repositories import (
    AnalyticsRepository,
    EventRepository,
    GraphRepository,
    StructureRepository,
)
from ..url_utils import normalize_url
from .insights import compute_analytics, compute_structure
from .schemas import (
    CrawlActionOut,
    CrawlCreate,
    CrawlDetail,
    CrawlOut,
    CrawlSummary,
    DocumentOut,
    DocumentPage,
    DocumentSummary,
    DomainOut,
    EventOut,
    EventPage,
    GraphNode,
    GraphOut,
    LinkOut,
    LiveState,
    StatsOut,
    StatusCount,
)

if TYPE_CHECKING:
    from ..pipeline.engine import StepHook

log = get_logger(__name__)

# In-process single-node crawls launched from the dashboard, keyed by crawl id so
# they can be cancelled ("stopped") on request. Holding the reference also keeps
# the task from being garbage-collected while it runs.
_RUNNING_CRAWLS: dict[int, asyncio.Task[None]] = {}


def _iso_utc(dt: datetime | None) -> str | None:
    """Serialize a datetime as an unambiguous UTC ISO-8601 string.

    Timestamps come back naive from SQLite (which stores UTC) — tag them as UTC
    so the browser can convert to the viewer's local zone correctly.
    """
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.isoformat()


class CrawlControlError(Exception):
    """A control action (pause/resume) can't be applied to this crawl."""


def _active_engines() -> dict[int, Any]:
    from ..local_crawl import ACTIVE_ENGINES

    return ACTIVE_ENGINES


def live_state(crawl_id: int) -> LiveState | None:
    engine = _active_engines().get(crawl_id)
    if engine is None:
        return None
    return LiveState(crawl_id=crawl_id, **engine.snapshot())


def all_live_states() -> list[LiveState]:
    return [LiveState(crawl_id=cid, **eng.snapshot()) for cid, eng in _active_engines().items()]


def _summary_from(crawl: Crawl, documents: int, agg: dict[str, Any] | None) -> dict[str, Any]:
    agg = agg or {}
    counts: dict[str, int] = agg.get("counts", {})
    completed = counts.get("page_fetch_completed", 0)
    http_errors = int(agg.get("http_errors", 0))
    return {
        "id": crawl.id,
        "name": crawl.name,
        "status": crawl.status,
        "max_depth": crawl.max_depth,
        "max_pages": crawl.max_pages,
        "documents": documents,
        "created_at": _iso_utc(crawl.created_at),
        "updated_at": _iso_utc(crawl.updated_at),
        "seeds": list(crawl.seeds or []),
        "allowed_domains": crawl.allowed_domains,
        "events": sum(counts.values()),
        "urls_discovered": counts.get("url_discovered", 0),
        "pages_fetched": completed - http_errors,
        # A failure the distributed worker retried wasn't final.
        "pages_failed": max(
            0,
            counts.get("page_fetch_failed", 0)
            + http_errors
            - counts.get("page_retry_scheduled", 0),
        ),
        "pages_skipped": counts.get("page_skipped", 0),
        "retries": counts.get("page_retry_scheduled", 0),
        "avg_fetch_ms": agg.get("avg_fetch_ms"),
        "started_ts": agg.get("first_ts"),
        "last_event_ts": agg.get("last_ts"),
    }


class CrawlService(Protocol):
    async def create_crawl(self, req: CrawlCreate) -> CrawlOut: ...

    async def create_observed_crawl(
        self,
        req: CrawlCreate,
        *,
        step_hook: StepHook | None = None,
        event_tap: Callable[[str, dict[str, Any]], None] | None = None,
    ) -> CrawlOut: ...

    async def stop_crawl(self, crawl_id: int) -> CrawlActionOut | None: ...

    async def stats(self) -> StatsOut: ...

    async def list_domains(self, limit: int) -> list[DomainOut]: ...

    async def get_document(self, doc_id: int) -> DocumentOut | None: ...

    async def graph(self, limit: int) -> GraphOut: ...

    async def list_crawls(self, limit: int) -> list[CrawlSummary]: ...

    async def list_documents(
        self,
        limit: int,
        offset: int,
        domain: str | None,
        q: str | None,
        crawl_id: int | None = None,
        sort: str = "id",
        descending: bool = True,
    ) -> DocumentPage: ...

    async def pause_crawl(self, crawl_id: int) -> CrawlActionOut | None: ...

    async def resume_crawl(self, crawl_id: int) -> CrawlActionOut | None: ...

    async def get_crawl(self, crawl_id: int) -> CrawlDetail | None: ...

    async def list_events(self, crawl_id: int | None, after_id: int, limit: int) -> EventPage: ...

    async def latest_event_id(self) -> int: ...

    def stream_events(
        self,
        crawl_id: int | None,
        after_id: int,
        *,
        follow: bool = True,
        poll_seconds: float = 0.4,
        heartbeat_seconds: float = 15.0,
        is_disconnected: Any = None,
    ) -> AsyncIterator[str]: ...

    async def structure(self, crawl_id: int) -> dict[str, Any] | None: ...

    async def analytics(
        self, since: float, until: float, crawl_id: int | None
    ) -> dict[str, Any]: ...

    async def document_by_url(self, url: str) -> DocumentOut | None: ...

    async def export_documents(
        self, domain: str | None, q: str | None, crawl_id: int | None, max_rows: int
    ) -> list[Document]: ...


class SqlCrawlService:
    def __init__(self, settings: Settings | None = None) -> None:
        self.settings = settings or get_settings()

    async def create_crawl(self, req: CrawlCreate) -> CrawlOut:
        normalized = [n for s in req.seeds if (n := normalize_url(s)) is not None]
        status = "running" if normalized else "failed"
        async with session_scope(self.settings) as session:
            crawl = Crawl(
                name=req.name,
                seeds=normalized,
                status=status,
                max_depth=req.max_depth,
                max_pages=req.max_pages,
                allowed_domains=req.allowed_domains,
            )
            session.add(crawl)
            await session.flush()
            crawl_id = crawl.id

        seeded = 0
        if normalized:
            if self.settings.frontier.backend == "kafka":
                # Distributed mode: publish onto Kafka for the worker fleet.
                seeded = await self._seed(normalized, crawl_id, req.max_depth)
                if seeded:
                    await self._record_distributed_start(crawl_id, normalized, req)
            else:
                # Single-node mode: crawl in-process so the dashboard's
                # "Start a crawl" button actually fetches pages (no Kafka or
                # separate worker fleet needed).
                seeded = self._launch_local(normalized, crawl_id, req)

        return CrawlOut(
            id=crawl_id,
            name=req.name,
            status=status,
            seeds=normalized,
            max_depth=req.max_depth,
            max_pages=req.max_pages,
            seeded=seeded,
        )

    async def create_observed_crawl(
        self,
        req: CrawlCreate,
        *,
        step_hook: StepHook | None = None,
        event_tap: Callable[[str, dict[str, Any]], None] | None = None,
    ) -> CrawlOut:
        """Create a crawl that always runs in this process, with an observer.

        Used by the Live Spider Explorer: the crawl is a normal crawl (same
        frontier, pipeline, storage and event log) whose engine also reports to
        ``event_tap`` and, with ``step_hook``, waits for the browser before each
        fetch. Runs in-process even when the default frontier is Kafka.
        """
        normalized = [n for s in req.seeds if (n := normalize_url(s)) is not None]
        if not normalized:
            raise ValueError("no valid seed URL")
        async with session_scope(self.settings) as session:
            crawl = Crawl(
                name=req.name,
                seeds=normalized,
                status="running",
                max_depth=req.max_depth,
                max_pages=req.max_pages,
                allowed_domains=req.allowed_domains,
            )
            session.add(crawl)
            await session.flush()
            crawl_id = crawl.id
        seeded = self._launch_local(
            normalized, crawl_id, req, step_hook=step_hook, event_tap=event_tap
        )
        return CrawlOut(
            id=crawl_id,
            name=req.name,
            status="running",
            seeds=normalized,
            max_depth=req.max_depth,
            max_pages=req.max_pages,
            seeded=seeded,
        )

    def _launch_local(
        self,
        seeds: list[str],
        crawl_id: int,
        req: CrawlCreate,
        *,
        step_hook: StepHook | None = None,
        event_tap: Callable[[str, dict[str, Any]], None] | None = None,
    ) -> int:
        """Start an in-process crawl as a background task; return the seed count."""
        from ..local_crawl import execute_crawl

        task = asyncio.create_task(
            execute_crawl(
                self.settings,
                crawl_id=crawl_id,
                seeds=seeds,
                max_depth=req.max_depth,
                max_pages=req.max_pages,
                allowed_domains=req.allowed_domains,
                concurrency=req.concurrency,
                # An explicit allow-list drives child filtering; otherwise the
                # crawl stays on the seed domains.
                same_domain_only=not req.allowed_domains,
                step_hook=step_hook,
                event_tap=event_tap,
            ),
            name=f"crawl-{crawl_id}",
        )
        _RUNNING_CRAWLS[crawl_id] = task

        def _clear_running(_t: asyncio.Task[None], cid: int = crawl_id) -> None:
            _RUNNING_CRAWLS.pop(cid, None)

        task.add_done_callback(_clear_running)
        return len(seeds)

    async def stop_crawl(self, crawl_id: int) -> CrawlActionOut | None:
        """Cancel a running in-process crawl and mark it ``stopped``.

        Returns ``None`` if the crawl doesn't exist. Idempotent: stopping an
        already-finished crawl just reports its current status.
        """
        task = _RUNNING_CRAWLS.get(crawl_id)
        if task is not None and not task.done():
            task.cancel()

        async with session_scope(self.settings) as session:
            row = await session.get(Crawl, crawl_id)
            if row is None:
                return None
            if row.status in ("running", "pending"):
                row.status = "stopped"
            status = row.status

        log.info("crawl_stop_requested", crawl_id=crawl_id, status=status)
        return CrawlActionOut(id=crawl_id, status=status)

    async def _set_control(self, crawl_id: int, action: str) -> CrawlActionOut | None:
        async with session_scope(self.settings) as session:
            row = await session.get(Crawl, crawl_id)
            if row is None:
                return None
            engine = _active_engines().get(crawl_id)
            if engine is None:
                raise CrawlControlError(
                    f"crawl {crawl_id} is not running in this process "
                    f"(status: {row.status}); pause/resume needs an in-process crawl"
                )
            if action == "pause":
                engine.pause()
                row.status = "paused"
            else:
                engine.resume()
                row.status = "running"
            status = row.status
        log.info("crawl_control", crawl_id=crawl_id, action=action)
        return CrawlActionOut(id=crawl_id, status=status)

    async def pause_crawl(self, crawl_id: int) -> CrawlActionOut | None:
        return await self._set_control(crawl_id, "pause")

    async def resume_crawl(self, crawl_id: int) -> CrawlActionOut | None:
        return await self._set_control(crawl_id, "resume")

    async def get_crawl(self, crawl_id: int) -> CrawlDetail | None:
        async with session_scope(self.settings) as session:
            crawl = await session.get(Crawl, crawl_id)
            if crawl is None:
                return None
            documents = await AnalyticsRepository(session).crawl_document_count(crawl_id)
            aggs = await EventRepository(session).crawl_aggregates([crawl_id])
        agg = aggs.get(crawl_id)
        live = live_state(crawl_id)
        task = _RUNNING_CRAWLS.get(crawl_id)
        return CrawlDetail(
            **_summary_from(crawl, documents, agg),
            counts=(agg or {}).get("counts", {}),
            live=live,
            controllable=live is not None or (task is not None and not task.done()),
        )

    async def list_events(self, crawl_id: int | None, after_id: int, limit: int) -> EventPage:
        async with session_scope(self.settings) as session:
            rows = await EventRepository(session).after(
                after_id, crawl_id=crawl_id, limit=limit + 1
            )
        has_more = len(rows) > limit
        rows = rows[:limit]
        return EventPage(
            items=[EventOut(**r) for r in rows],
            next_after_id=rows[-1]["id"] if rows else after_id,
            has_more=has_more,
        )

    async def latest_event_id(self) -> int:
        async with session_scope(self.settings) as session:
            return await EventRepository(session).max_id()

    async def stream_events(
        self,
        crawl_id: int | None,
        after_id: int,
        *,
        follow: bool = True,
        poll_seconds: float = 0.4,
        heartbeat_seconds: float = 15.0,
        is_disconnected: Any = None,
    ) -> AsyncIterator[str]:
        """Yield Server-Sent Events: batches of new ``crawl_event`` rows.

        Each ``batch`` message carries ``id: <last row id>`` so a reconnecting
        EventSource resumes exactly where it left off (``Last-Event-ID``). While
        following, a ``live`` message with in-process engine snapshots is sent
        about once a second, plus a comment heartbeat to keep proxies open.
        """
        import json

        cursor = after_id
        last_live = 0.0
        last_beat = time.monotonic()
        yield "retry: 2000\n\n"
        while True:
            page = await self.list_events(crawl_id, cursor, 2000)
            if page.items:
                cursor = page.next_after_id
                payload = json.dumps([e.model_dump(exclude_none=True) for e in page.items])
                yield f"id: {cursor}\nevent: batch\ndata: {payload}\n\n"
                last_beat = time.monotonic()
                if page.has_more:
                    continue
            if not follow:
                return
            now = time.monotonic()
            if now - last_live >= 1.0:
                last_live = now
                states = [st.model_dump() for st in all_live_states()]
                yield f"event: live\ndata: {json.dumps(states)}\n\n"
            if now - last_beat >= heartbeat_seconds:
                last_beat = now
                yield ": keep-alive\n\n"
            if is_disconnected is not None and await is_disconnected():
                return
            await asyncio.sleep(poll_seconds)

    async def structure(self, crawl_id: int) -> dict[str, Any] | None:
        async with session_scope(self.settings) as session:
            crawl = await session.get(Crawl, crawl_id)
            if crawl is None:
                return None
            repo = StructureRepository(session)
            docs = await repo.crawl_documents(crawl_id)
            edges = await repo.edges_from([d["id"] for d in docs])
            seeds = list(crawl.seeds or [])
        result = compute_structure(seeds, docs, edges)
        result["crawl_id"] = crawl_id
        result["seeds"] = seeds
        result["truncated"] = len(docs) >= 5000
        return result

    async def analytics(self, since: float, until: float, crawl_id: int | None) -> dict[str, Any]:
        async with session_scope(self.settings) as session:
            rows = await EventRepository(session).window(
                since,
                until,
                crawl_id=crawl_id,
                types=(
                    "url_discovered",
                    "page_fetch_completed",
                    "page_fetch_failed",
                    "page_skipped",
                    "page_retry_scheduled",
                    "page_dead_lettered",
                ),
            )
        result = compute_analytics(rows, since, until)
        result["truncated"] = len(rows) >= 250_000
        return result

    async def document_by_url(self, url: str) -> DocumentOut | None:
        async with session_scope(self.settings) as session:
            doc = await AnalyticsRepository(session).get_document_by_url(url)
            if doc is None and (norm := normalize_url(url)) and norm != url:
                doc = await AnalyticsRepository(session).get_document_by_url(norm)
            doc_id = doc.id if doc is not None else None
        if doc_id is None:
            return None
        return await self.get_document(doc_id)

    async def export_documents(
        self, domain: str | None, q: str | None, crawl_id: int | None, max_rows: int
    ) -> list[Document]:
        async with session_scope(self.settings) as session:
            docs, _ = await AnalyticsRepository(session).list_documents(
                limit=max_rows, offset=0, domain=domain, q=q, crawl_id=crawl_id
            )
        return docs

    async def _record_distributed_start(
        self, crawl_id: int, seeds: list[str], req: CrawlCreate
    ) -> None:
        """Record the start of a Kafka crawl; the workers record the rest.

        There is no single process that sees a distributed crawl finish, so no
        terminal event is written: the crawl stays ``running`` until stopped.
        """
        from sqlalchemy import insert

        from ..events import ListEventSink
        from ..storage.orm import CrawlEvent

        sink = ListEventSink(crawl_id)
        sink.emit(
            "crawl_started",
            seeds=seeds,
            max_depth=req.max_depth,
            max_pages=req.max_pages,
            allowed_domains=req.allowed_domains,
            distributed=True,
        )
        for url in seeds:
            sink.emit("url_discovered", url=url, depth=0, seed=True)
        try:
            async with session_scope(self.settings) as session:
                await session.execute(insert(CrawlEvent), sink.events)
        except Exception:  # noqa: BLE001 - the crawl is already running; don't fail it
            log.warning("distributed_start_event_failed", crawl_id=crawl_id, exc_info=True)

    async def _seed(self, seeds: list[str], crawl_id: int, max_depth: int) -> int:
        """Publish seeds onto the Kafka frontier (no-op for the memory backend)."""
        if self.settings.frontier.backend != "kafka" or not seeds:
            return 0
        from ..frontier import FrontierMessage, KafkaFrontier, ensure_topics

        await ensure_topics(self.settings)
        frontier = KafkaFrontier(self.settings)
        await frontier.start()
        count = 0
        try:
            for url in seeds:
                await frontier.add_message(FrontierMessage(url=url, depth=0, crawl_id=crawl_id))
                count += 1
        finally:
            await frontier.stop()
        return count

    async def stats(self) -> StatsOut:
        async with session_scope(self.settings) as session:
            repo = AnalyticsRepository(session)
            documents = await repo.document_count()
            edges = await repo.edge_count()
            domains = await repo.domain_count()
            near_dupes = await repo.near_duplicate_count()
            histogram = await repo.status_histogram()
        return StatsOut(
            documents=documents,
            edges=edges,
            domains=domains,
            near_duplicates=near_dupes,
            by_status=[StatusCount(status=s, count=c) for s, c in histogram],
        )

    async def list_domains(self, limit: int) -> list[DomainOut]:
        async with session_scope(self.settings) as session:
            rows = await AnalyticsRepository(session).domain_summary(limit)
        return [DomainOut(registered_domain=d, documents=c) for d, c in rows]

    async def get_document(self, doc_id: int) -> DocumentOut | None:
        async with session_scope(self.settings) as session:
            repo = AnalyticsRepository(session)
            doc = await repo.get_document(doc_id)
            if doc is None:
                return None
            links = await repo.document_links(doc_id)
            return DocumentOut(
                id=doc.id,
                url=doc.url,
                registered_domain=doc.registered_domain,
                http_status=doc.http_status,
                content_type=doc.content_type,
                title=doc.title,
                content_hash=doc.content_hash,
                simhash=doc.simhash,
                depth=doc.depth,
                in_degree=doc.in_degree,
                out_degree=doc.out_degree,
                storage_key=doc.storage_key,
                links=[LinkOut(url=u, anchor=a) for u, a in links],
                content_length=doc.content_length,
                crawl_id=doc.crawl_id,
                first_seen=_iso_utc(doc.first_seen),
                last_crawled=_iso_utc(doc.last_crawled),
            )

    async def graph(self, limit: int) -> GraphOut:
        async with session_scope(self.settings) as session:
            rows = await GraphRepository(session).top_by_in_degree(limit)
        return GraphOut(top_pages=[GraphNode(url=u, in_degree=d) for u, d in rows])

    async def list_crawls(self, limit: int) -> list[CrawlSummary]:
        async with session_scope(self.settings) as session:
            rows = await AnalyticsRepository(session).list_crawls(limit)
            aggs = await EventRepository(session).crawl_aggregates([c.id for c, _ in rows])
        return [
            CrawlSummary(**_summary_from(crawl, count, aggs.get(crawl.id))) for crawl, count in rows
        ]

    async def list_documents(
        self,
        limit: int,
        offset: int,
        domain: str | None,
        q: str | None,
        crawl_id: int | None = None,
        sort: str = "id",
        descending: bool = True,
    ) -> DocumentPage:
        async with session_scope(self.settings) as session:
            docs, total = await AnalyticsRepository(session).list_documents(
                limit=limit,
                offset=offset,
                domain=domain,
                q=q,
                crawl_id=crawl_id,
                sort=sort,
                descending=descending,
            )
        return DocumentPage(
            total=total,
            limit=limit,
            offset=offset,
            items=[
                DocumentSummary(
                    id=d.id,
                    url=d.url,
                    registered_domain=d.registered_domain,
                    http_status=d.http_status,
                    title=d.title,
                    depth=d.depth,
                    in_degree=d.in_degree,
                    out_degree=d.out_degree,
                    content_type=d.content_type,
                    content_length=d.content_length,
                    crawl_id=d.crawl_id,
                    last_crawled=_iso_utc(d.last_crawled),
                )
                for d in docs
            ],
        )
