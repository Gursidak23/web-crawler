"""Control-plane HTTP routes (mounted under ``/api/v1``).

Submit crawls, inspect aggregate stats, browse domains and documents, and read
the top of the link graph. Handlers stay thin by delegating to a
:class:`CrawlService`; the dependency is overridable for tests.
"""

from __future__ import annotations

import csv
import io
import json
import time
from typing import Any, Literal

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request
from fastapi.responses import StreamingResponse

from .schemas import (
    CrawlActionOut,
    CrawlCreate,
    CrawlDetail,
    CrawlOut,
    CrawlSummary,
    DocumentOut,
    DocumentPage,
    DomainOut,
    EventPage,
    GraphOut,
    LiveState,
    StatsOut,
)
from .service import CrawlControlError, CrawlService, SqlCrawlService, all_live_states

router = APIRouter(prefix="/api/v1", tags=["crawl"])


def get_service() -> CrawlService:
    """Provide the crawl service. Overridden in tests via ``dependency_overrides``."""
    return SqlCrawlService()


@router.post("/crawls", response_model=CrawlOut, status_code=201)
async def create_crawl(req: CrawlCreate, service: CrawlService = Depends(get_service)) -> CrawlOut:
    return await service.create_crawl(req)


@router.get("/crawls", response_model=list[CrawlSummary])
async def list_crawls(
    limit: int = Query(50, ge=1, le=200),
    service: CrawlService = Depends(get_service),
) -> list[CrawlSummary]:
    return await service.list_crawls(limit)


@router.post("/crawls/{crawl_id}/stop", response_model=CrawlActionOut)
async def stop_crawl(crawl_id: int, service: CrawlService = Depends(get_service)) -> CrawlActionOut:
    result = await service.stop_crawl(crawl_id)
    if result is None:
        raise HTTPException(status_code=404, detail="crawl not found")
    return result


@router.post("/crawls/{crawl_id}/pause", response_model=CrawlActionOut)
async def pause_crawl(
    crawl_id: int, service: CrawlService = Depends(get_service)
) -> CrawlActionOut:
    """Hold an in-process crawl: in-flight requests finish, no new ones start."""
    try:
        result = await service.pause_crawl(crawl_id)
    except CrawlControlError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    if result is None:
        raise HTTPException(status_code=404, detail="crawl not found")
    return result


@router.post("/crawls/{crawl_id}/resume", response_model=CrawlActionOut)
async def resume_crawl(
    crawl_id: int, service: CrawlService = Depends(get_service)
) -> CrawlActionOut:
    try:
        result = await service.resume_crawl(crawl_id)
    except CrawlControlError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    if result is None:
        raise HTTPException(status_code=404, detail="crawl not found")
    return result


@router.get("/crawls/{crawl_id}", response_model=CrawlDetail)
async def get_crawl(crawl_id: int, service: CrawlService = Depends(get_service)) -> CrawlDetail:
    """One crawl with event aggregates and, while running in-process, live state."""
    crawl = await service.get_crawl(crawl_id)
    if crawl is None:
        raise HTTPException(status_code=404, detail="crawl not found")
    return crawl


@router.get("/crawls/{crawl_id}/events", response_model=EventPage)
async def list_crawl_events(
    crawl_id: int,
    after_id: int = Query(0, ge=0, description="Return events with id > after_id"),
    limit: int = Query(5000, ge=1, le=20000),
    service: CrawlService = Depends(get_service),
) -> EventPage:
    """Recorded events for one crawl, oldest first (page with ``after_id``)."""
    return await service.list_events(crawl_id, after_id, limit)


@router.get("/crawls/{crawl_id}/structure")
async def crawl_structure(
    crawl_id: int, service: CrawlService = Depends(get_service)
) -> dict[str, Any]:
    """Site structure from stored pages + links: link tree, hubs, orphans, dupes."""
    result = await service.structure(crawl_id)
    if result is None:
        raise HTTPException(status_code=404, detail="crawl not found")
    return result


@router.get("/live", response_model=list[LiveState])
async def live_engines() -> list[LiveState]:
    """Snapshots of crawls currently running in this process."""
    return all_live_states()


@router.get("/events/stream")
async def stream_events(
    request: Request,
    crawl_id: int | None = Query(None, description="Only this crawl's events"),
    after_id: int | None = Query(
        None, ge=0, description="Resume after this event id (default: only new events)"
    ),
    follow: bool = Query(True, description="Keep the stream open for new events"),
    last_event_id: str | None = Header(None),
    service: CrawlService = Depends(get_service),
) -> StreamingResponse:
    """Server-Sent Events stream of crawler events (``batch`` + ``live`` messages).

    Reconnects resume from the ``Last-Event-ID`` header, so no event is lost or
    repeated across a dropped connection.
    """
    cursor = after_id
    if last_event_id is not None and last_event_id.isdigit():
        cursor = int(last_event_id)
    if cursor is None:
        cursor = await service.latest_event_id()
    return StreamingResponse(
        service.stream_events(
            crawl_id, cursor, follow=follow, is_disconnected=request.is_disconnected
        ),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


_WINDOWS = {"15m": 900, "1h": 3600, "24h": 86400, "7d": 604800}


@router.get("/analytics")
async def analytics(
    window: Literal["15m", "1h", "24h", "7d"] | None = Query("1h"),
    since: float | None = Query(None, description="Custom range start (epoch seconds)"),
    until: float | None = Query(None, description="Custom range end (epoch seconds)"),
    crawl_id: int | None = Query(None),
    service: CrawlService = Depends(get_service),
) -> dict[str, Any]:
    """Time series and distributions computed from recorded crawl events."""
    now = time.time()
    end = until if until is not None else now
    start = since if since is not None else end - _WINDOWS[window or "1h"]
    if start >= end:
        raise HTTPException(status_code=422, detail="since must be before until")
    return await service.analytics(start, end, crawl_id)


@router.get("/stats", response_model=StatsOut)
async def get_stats(service: CrawlService = Depends(get_service)) -> StatsOut:
    return await service.stats()


@router.get("/documents", response_model=DocumentPage)
async def list_documents(
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
    domain: str | None = Query(None, description="Filter by registered domain"),
    q: str | None = Query(None, description="Case-insensitive URL/title search"),
    crawl_id: int | None = Query(None, description="Only documents from this crawl"),
    sort: Literal[
        "id",
        "url",
        "title",
        "http_status",
        "depth",
        "in_degree",
        "out_degree",
        "content_length",
    ] = Query("id"),
    order: Literal["asc", "desc"] = Query("desc"),
    service: CrawlService = Depends(get_service),
) -> DocumentPage:
    extra: dict[str, Any] = {}
    if crawl_id is not None:
        extra["crawl_id"] = crawl_id
    if sort != "id" or order != "desc":
        extra.update(sort=sort, descending=order == "desc")
    return await service.list_documents(limit, offset, domain, q, **extra)


_EXPORT_FIELDS = (
    "id",
    "url",
    "registered_domain",
    "title",
    "http_status",
    "content_type",
    "content_length",
    "depth",
    "in_degree",
    "out_degree",
    "crawl_id",
    "content_hash",
)


@router.get("/documents/export")
async def export_documents(
    format: Literal["csv", "json"] = Query("csv"),
    domain: str | None = Query(None),
    q: str | None = Query(None),
    crawl_id: int | None = Query(None),
    max_rows: int = Query(50_000, ge=1, le=200_000),
    service: CrawlService = Depends(get_service),
) -> StreamingResponse:
    """Download extracted page records (with the same filters as the list)."""
    docs = await service.export_documents(domain, q, crawl_id, max_rows)
    rows = [{f: getattr(d, f, None) for f in _EXPORT_FIELDS} for d in docs]
    stem = f"crawl-{crawl_id}-documents" if crawl_id is not None else "documents"
    if format == "json":
        body = json.dumps(rows, indent=1)
        media = "application/json"
    else:
        buf = io.StringIO()
        writer = csv.DictWriter(buf, fieldnames=list(_EXPORT_FIELDS))
        writer.writeheader()
        writer.writerows(rows)
        body = buf.getvalue()
        media = "text/csv"
    return StreamingResponse(
        iter([body]),
        media_type=media,
        headers={"Content-Disposition": f'attachment; filename="{stem}.{format}"'},
    )


@router.get("/documents/lookup", response_model=DocumentOut)
async def lookup_document(
    url: str = Query(..., description="Exact (or normalizable) page URL"),
    service: CrawlService = Depends(get_service),
) -> DocumentOut:
    doc = await service.document_by_url(url)
    if doc is None:
        raise HTTPException(status_code=404, detail="document not found")
    return doc


@router.get("/domains", response_model=list[DomainOut])
async def list_domains(
    limit: int = Query(50, ge=1, le=500),
    service: CrawlService = Depends(get_service),
) -> list[DomainOut]:
    return await service.list_domains(limit)


@router.get("/documents/{doc_id}", response_model=DocumentOut)
async def get_document(doc_id: int, service: CrawlService = Depends(get_service)) -> DocumentOut:
    doc = await service.get_document(doc_id)
    if doc is None:
        raise HTTPException(status_code=404, detail="document not found")
    return doc


@router.get("/graph", response_model=GraphOut)
async def get_graph(
    limit: int = Query(20, ge=1, le=200),
    service: CrawlService = Depends(get_service),
) -> GraphOut:
    return await service.graph(limit)
