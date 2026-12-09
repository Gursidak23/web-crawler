"""Run a single-node crawl in-process.

Shared by the ``run.py`` launcher (``--seeds``) and the dashboard's "Start a
crawl" button, so submitting a URL in the web UI runs a real crawl without
Docker, Kafka, or a separate worker fleet. Results stream into the same SQLite
(or Postgres) database the API reads from, so the dashboard updates live.
"""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import Callable, Sequence
from typing import TYPE_CHECKING, Any

from .config import Settings
from .logging_setup import get_logger

if TYPE_CHECKING:
    from .pipeline import CrawlEngine
    from .pipeline.engine import StepHook

log = get_logger(__name__)

# Engines of in-process crawls currently running, keyed by crawl id, so the
# control plane can pause/resume them and report live worker/queue state.
ACTIVE_ENGINES: dict[int, CrawlEngine] = {}


async def execute_crawl(
    settings: Settings,
    *,
    crawl_id: int,
    seeds: Sequence[str],
    max_depth: int,
    max_pages: int,
    allowed_domains: Sequence[str] | None = None,
    same_domain_only: bool = True,
    concurrency: int = 10,
    polite: bool = True,
    dedup: bool = True,
    record_events: bool = True,
    step_hook: StepHook | None = None,
    event_tap: Callable[[str, dict[str, Any]], None] | None = None,
) -> None:
    """Crawl ``seeds`` in-process and mark the crawl row done when finished.

    The caller is responsible for creating the ``Crawl`` record and passing its
    ``crawl_id``; this coroutine only runs the engine and updates the row's
    final status (``completed`` / ``failed`` / ``stopped``).

    With ``record_events`` (the default) every discovery/fetch/skip is written
    to the ``crawl_event`` table, which feeds the dashboard's live stream and
    session replay.

    ``step_hook`` and ``event_tap`` let an in-process observer (the Live Spider
    Explorer) pace the engine and see its events as they happen.
    """
    from .events import EventRecorder, EventSink, NullEventSink, TapEventSink
    from .factory import (
        build_backpressure,
        build_circuit_breaker,
        build_content_dedup,
        build_domain_budget,
        build_politeness,
    )
    from .fetcher import Fetcher
    from .frontier.memory import MemoryFrontier
    from .pipeline import CrawlEngine, Pipeline
    from .storage.db import session_scope
    from .storage.orm import Crawl
    from .storage.repositories import GraphRepository
    from .storage.sinks import SqlDocumentSink

    log.info("crawl_started", crawl_id=crawl_id, seeds=list(seeds))
    sink = SqlDocumentSink(settings, object_store=None)
    frontier = MemoryFrontier()
    status = "completed"
    recorder = EventRecorder(settings, crawl_id) if record_events else None
    events: EventSink = recorder if recorder is not None else NullEventSink()
    if event_tap is not None:
        events = TapEventSink(events, event_tap)
    engine: CrawlEngine | None = None
    if recorder is not None:
        recorder.start()
    events.emit(
        "crawl_started",
        seeds=list(seeds),
        max_depth=max_depth,
        max_pages=max_pages,
        concurrency=concurrency,
        allowed_domains=list(allowed_domains) if allowed_domains else None,
        same_domain_only=same_domain_only,
        polite=polite,
    )
    try:
        async with Fetcher(settings) as fetcher:
            pipeline = Pipeline(
                fetcher,
                sink,
                settings,
                politeness=build_politeness(fetcher, settings) if polite else None,
                content_dedup=build_content_dedup(settings) if dedup else None,
                object_store=None,
                conditional_get=False,
                circuit_breaker=build_circuit_breaker(settings),
                domain_budget=build_domain_budget(settings),
                backpressure=build_backpressure(settings),
            )
            engine = CrawlEngine(
                pipeline,
                frontier,
                settings,
                max_depth=max_depth,
                max_pages=max_pages,
                concurrency=concurrency,
                same_domain_only=same_domain_only,
                allowed_domains=set(allowed_domains) if allowed_domains else None,
                events=events,
                step_hook=step_hook,
            )
            ACTIVE_ENGINES[crawl_id] = engine
            stats = await engine.run(list(seeds), crawl_id=crawl_id)
        log.info(
            "crawl_finished",
            crawl_id=crawl_id,
            processed=stats.processed,
            discovered=stats.discovered,
            elapsed=round(stats.elapsed, 2),
        )
        # Compute link in/out degrees so the graph view is populated right away,
        # without a separate ``crawler graph`` step. Best-effort: a failure here
        # shouldn't flip an otherwise-successful crawl to "failed".
        try:
            async with session_scope(settings) as session:
                await GraphRepository(session).recompute_degrees()
        except Exception:
            log.warning("degree_recompute_failed", crawl_id=crawl_id)
    except asyncio.CancelledError:
        status = "stopped"
        raise
    except Exception as exc:
        status = "failed"
        log.exception("crawl_error", crawl_id=crawl_id)
        events.emit("crawl_failed", error=repr(exc)[:500])
    finally:
        ACTIVE_ENGINES.pop(crawl_id, None)
        if status != "failed":
            events.emit(
                f"crawl_{status}",
                processed=engine.snapshot()["processed"] if engine else 0,
                discovered=engine.frontier.seen_count() if engine else 0,
                unvisited=engine.budget_skipped if engine else 0,
                queued=engine.frontier.qsize() if engine else 0,
            )
        if recorder is not None:
            with contextlib.suppress(Exception):
                await recorder.close()
        with contextlib.suppress(Exception):
            async with session_scope(settings) as session:
                row = await session.get(Crawl, crawl_id)
                if row is not None:
                    row.status = status


async def reconcile_interrupted(settings: Settings) -> list[int]:
    """Mark in-process crawls orphaned by a server restart as ``interrupted``.

    With the in-memory frontier, crawls only ever run inside the API process,
    so any row still ``running``/``paused``/``pending`` at startup has no engine
    behind it. Distributed (Kafka) deployments are left untouched: their
    workers run in other processes. Returns the ids that were reconciled.
    """
    if settings.frontier.backend != "memory":
        return []
    from sqlalchemy import insert, select

    from .events import build_event_row
    from .storage.db import session_scope
    from .storage.orm import Crawl, CrawlEvent

    async with session_scope(settings) as session:
        rows = (
            (
                await session.execute(
                    select(Crawl).where(Crawl.status.in_(("running", "paused", "pending")))
                )
            )
            .scalars()
            .all()
        )
        ids = [row.id for row in rows]
        for row in rows:
            row.status = "interrupted"
        if ids:
            await session.execute(
                insert(CrawlEvent),
                [
                    build_event_row(cid, "crawl_stopped", {"reason": "server_restart"})
                    for cid in ids
                ],
            )
    if ids:
        log.warning("crawls_interrupted", crawl_ids=ids)
    return ids
