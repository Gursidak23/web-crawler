"""Distributed processing step shared by the Kafka worker.

Kept free of any Kafka import so it can be unit-tested with a fake ``enqueue``
and an in-memory seen-set. ``enqueue`` is any coroutine that accepts a
``FrontierItem`` (the Kafka frontier's ``add`` in production).
"""

from __future__ import annotations

import time
from collections import Counter
from collections.abc import Awaitable, Callable

from ..dedup.seen import UrlSeen
from ..events import BoundEventSink, EventSink, NullEventSink, emit_page_outcome
from ..models import FrontierItem, ProcessResult
from ..url_utils import registered_domain
from .pipeline import Pipeline

Enqueue = Callable[[FrontierItem], Awaitable[None]]


async def process_message(
    pipeline: Pipeline,
    enqueue: Enqueue,
    seen: UrlSeen,
    item: FrontierItem,
    max_depth: int,
    *,
    events: EventSink | None = None,
    worker: int | None = None,
) -> ProcessResult:
    """Fetch/parse/store one URL and enqueue its newly-seen child links.

    Child links are gated by the shared seen-set (Bloom filter) so the same URL
    is enqueued at most once across the whole fleet.

    With ``events``, the step reports the same page events as the in-process
    engine (tagged with the item's ``crawl_id``), so the dashboard can follow a
    distributed crawl live. Items without a ``crawl_id`` (scheduled recrawls)
    are not recorded.
    """
    sink: EventSink = (
        BoundEventSink(events, item.crawl_id)
        if events is not None and item.crawl_id is not None
        else NullEventSink()
    )
    sink.emit("page_fetch_started", url=item.url, depth=item.depth, worker=worker)
    started = time.perf_counter()
    try:
        result = await pipeline.process(item)
    except Exception as exc:
        sink.emit(
            "page_fetch_failed",
            url=item.url,
            depth=item.depth,
            worker=worker,
            status="error",
            error=repr(exc)[:500],
        )
        raise

    # Without the crawl's scope at hand, "external" means another registered
    # domain than the page's own.
    own = registered_domain(item.url)
    external: Counter[str] = Counter()
    for link in result.links:
        domain = registered_domain(link.url)
        if domain != own:
            external[domain] += 1
    emit_page_outcome(
        sink,
        item,
        result,
        worker=worker,
        total_ms=round((time.perf_counter() - started) * 1000, 1),
        out_of_scope=external,
    )

    if result.fetched and not result.duplicate and item.depth < max_depth:
        for link in result.links:
            if await seen.check_and_add(link.url):
                await enqueue(
                    FrontierItem(url=link.url, depth=item.depth + 1, crawl_id=item.crawl_id)
                )
                sink.emit(
                    "url_discovered",
                    url=link.url,
                    parent_url=item.url,
                    depth=item.depth + 1,
                )
    return result
