"""Single-node crawl engine: a pool of async workers over an in-memory frontier.

Termination is driven by ``Queue.join()``: workers call ``task_done`` for every
item (even ones skipped after the page budget is hit), so ``join`` returns once
the frontier drains. New child URLs are only enqueued while below ``max_depth``.

The engine optionally reports what it does through an :class:`EventSink`
(discoveries with their parent URL, fetch start/finish per worker, skips) and
can be paused/resumed: paused workers finish their in-flight request and then
hold before starting the next one.

An optional ``step_hook`` is awaited before each URL is fetched. The Live Spider
Explorer uses it to walk a real browser to the link first. It can return a skip
reason (recorded as ``page_skipped``) to veto a URL the browser must not open,
or :data:`DEFER` to move the URL to the back of this same frontier (the hook
decides how often; the explorer defers each URL at most once).
"""

from __future__ import annotations

import asyncio
import time
from collections import Counter
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from .. import metrics
from ..config import Settings, get_settings
from ..events import EventSink, NullEventSink, emit_page_outcome
from ..frontier.memory import MemoryFrontier
from ..logging_setup import get_logger
from ..models import FrontierItem
from ..url_utils import normalize_url, registered_domain
from .pipeline import Pipeline

log = get_logger(__name__)

# Awaited before each fetch; returns a skip reason, DEFER, or None to go ahead.
StepHook = Callable[[FrontierItem], Awaitable[str | None]]
DEFER = "defer"


@dataclass(slots=True)
class CrawlStats:
    processed: int
    discovered: int
    elapsed: float


class CrawlEngine:
    def __init__(
        self,
        pipeline: Pipeline,
        frontier: MemoryFrontier,
        settings: Settings | None = None,
        *,
        max_depth: int = 2,
        max_pages: int = 100,
        concurrency: int = 10,
        same_domain_only: bool = True,
        allowed_domains: set[str] | None = None,
        events: EventSink | None = None,
        step_hook: StepHook | None = None,
    ) -> None:
        self.pipeline = pipeline
        self.step_hook = step_hook
        self.frontier = frontier
        self.settings = settings or get_settings()
        self.max_depth = max_depth
        self.max_pages = max_pages
        self.concurrency = concurrency
        self.same_domain_only = same_domain_only
        # When set, children are restricted to these registered domains; takes
        # precedence over ``same_domain_only``. Lets a dashboard-launched crawl
        # pass an explicit allow-list.
        self.allowed_domains = allowed_domains
        self._processed = 0
        self._seed_domains: set[str] = set()
        self.events: EventSink = events or NullEventSink()
        # Cleared while paused; workers wait on it before starting a new URL.
        self._gate = asyncio.Event()
        self._gate.set()
        self._in_flight: dict[int, str] = {}
        self._budget_skipped = 0

    # -- control ------------------------------------------------------------
    @property
    def paused(self) -> bool:
        return not self._gate.is_set()

    def pause(self) -> None:
        if not self.paused:
            self._gate.clear()
            self.events.emit("crawl_paused", in_flight=len(self._in_flight))

    def resume(self) -> None:
        if self.paused:
            self._gate.set()
            self.events.emit("crawl_resumed")

    def snapshot(self) -> dict[str, Any]:
        """Point-in-time view of the running engine for the live dashboard."""
        return {
            "paused": self.paused,
            "workers": self.concurrency,
            "processed": self._processed,
            "discovered": self.frontier.seen_count(),
            "queued": self.frontier.qsize(),
            "in_flight": [{"worker": w, "url": u} for w, u in sorted(self._in_flight.items())],
        }

    async def run(self, seeds: list[str], crawl_id: int | None = None) -> CrawlStats:
        start = time.perf_counter()
        for seed in seeds:
            normalized = normalize_url(seed)
            if normalized is None:
                log.warning("invalid_seed", seed=seed)
                continue
            self._seed_domains.add(registered_domain(normalized))
            added = await self.frontier.add(
                FrontierItem(url=normalized, depth=0, crawl_id=crawl_id)
            )
            if added:
                self.events.emit("url_discovered", url=normalized, depth=0, seed=True)

        workers = [asyncio.create_task(self._worker(i)) for i in range(self.concurrency)]
        await self.frontier.join()
        for worker in workers:
            worker.cancel()
        await asyncio.gather(*workers, return_exceptions=True)

        return CrawlStats(
            processed=self._processed,
            discovered=self.frontier.seen_count(),
            elapsed=time.perf_counter() - start,
        )

    @property
    def budget_skipped(self) -> int:
        """Queued URLs left unvisited because ``max_pages`` was reached."""
        return self._budget_skipped

    async def _worker(self, worker_id: int = 0) -> None:
        while True:
            item = await self.frontier.get()
            try:
                await self._gate.wait()
                if self._processed >= self.max_pages:
                    self._budget_skipped += 1
                    continue
                if self.step_hook is not None:
                    skip = await self.step_hook(item)
                    if skip == DEFER:
                        await self.frontier.requeue(item)
                        continue
                    if skip:
                        self.events.emit(
                            "page_skipped",
                            url=item.url,
                            depth=item.depth,
                            worker=worker_id,
                            status=skip,
                        )
                        continue
                await self._handle(item, worker_id)
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("worker_error", url=item.url)
            finally:
                self.frontier.task_done()

    def _in_scope(self, domain: str) -> bool:
        if self.allowed_domains is not None:
            return domain in self.allowed_domains
        return not self.same_domain_only or domain in self._seed_domains

    async def _handle(self, item: FrontierItem, worker_id: int = 0) -> None:
        self._in_flight[worker_id] = item.url
        self.events.emit("page_fetch_started", url=item.url, depth=item.depth, worker=worker_id)
        started = time.perf_counter()
        try:
            result = await self.pipeline.process(item)
        except Exception as exc:
            self.events.emit(
                "page_fetch_failed",
                url=item.url,
                depth=item.depth,
                worker=worker_id,
                status="error",
                error=repr(exc)[:500],
            )
            raise
        finally:
            self._in_flight.pop(worker_id, None)
        if result.fetched:
            self._processed += 1
            metrics.FRONTIER_DEPTH.set(self.frontier.qsize())

        expand = not result.duplicate and item.depth < self.max_depth
        out_of_scope: Counter[str] = Counter()
        in_scope = []
        for link in result.links:
            domain = registered_domain(link.url)
            if self._in_scope(domain):
                in_scope.append(link.url)
            else:
                out_of_scope[domain] += 1

        self._emit_outcome(item, worker_id, result, started, out_of_scope)

        if not expand:
            return

        for child_url in in_scope:
            if len(child_url) > self.settings.crawl.max_url_length:
                continue
            added = await self.frontier.add(
                FrontierItem(url=child_url, depth=item.depth + 1, crawl_id=item.crawl_id)
            )
            if added:
                metrics.URLS_ENQUEUED.inc()
                self.events.emit(
                    "url_discovered",
                    url=child_url,
                    parent_url=item.url,
                    depth=item.depth + 1,
                )

    def _emit_outcome(
        self,
        item: FrontierItem,
        worker_id: int,
        result: Any,
        started: float,
        out_of_scope: Counter[str],
    ) -> None:
        emit_page_outcome(
            self.events,
            item,
            result,
            worker=worker_id,
            total_ms=round((time.perf_counter() - started) * 1000, 1),
            out_of_scope=out_of_scope,
        )
