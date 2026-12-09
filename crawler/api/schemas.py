"""Pydantic request/response models for the control-plane API."""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, Field


class CrawlCreate(BaseModel):
    seeds: list[str] = Field(..., min_length=1, description="Seed URLs to start from")
    name: str = Field("crawl", description="Human-friendly crawl name")
    max_depth: int = Field(3, ge=0, le=20)
    max_pages: int = Field(1000, ge=1)
    allowed_domains: list[str] | None = Field(
        None, description="If set, restrict the crawl to these registered domains"
    )
    concurrency: int = Field(
        10, ge=1, le=32, description="Parallel workers for an in-process crawl"
    )


class CrawlOut(BaseModel):
    id: int
    name: str
    status: str
    seeds: list[str]
    max_depth: int
    max_pages: int
    seeded: int = Field(0, description="Number of seed URLs enqueued onto the frontier")


class CrawlActionOut(BaseModel):
    """Result of an action on a crawl (e.g. stop)."""

    id: int
    status: str


class StatusCount(BaseModel):
    status: int | None
    count: int


class StatsOut(BaseModel):
    documents: int
    edges: int
    domains: int
    near_duplicates: int = Field(0, description="Documents flagged as near-duplicates")
    by_status: list[StatusCount]


class DomainOut(BaseModel):
    registered_domain: str
    documents: int


class LinkOut(BaseModel):
    url: str
    anchor: str | None = None


class DocumentOut(BaseModel):
    id: int
    url: str
    registered_domain: str
    http_status: int | None = None
    content_type: str | None = None
    title: str | None = None
    content_hash: str | None = None
    simhash: int | None = None
    depth: int = 0
    in_degree: int = 0
    out_degree: int = 0
    storage_key: str | None = None
    links: list[LinkOut] = Field(default_factory=list)
    content_length: int | None = None
    crawl_id: int | None = None
    first_seen: str | None = None
    last_crawled: str | None = None


class GraphNode(BaseModel):
    url: str
    in_degree: int


class GraphOut(BaseModel):
    top_pages: list[GraphNode]


class CrawlSummary(BaseModel):
    id: int
    name: str
    status: str
    max_depth: int
    max_pages: int
    documents: int = Field(0, description="Documents stored for this crawl")
    created_at: str | None = None
    updated_at: str | None = None
    seeds: list[str] = Field(default_factory=list)
    allowed_domains: list[str] | None = None
    # Aggregates over the crawl's recorded events (zero for crawls that predate
    # event recording; see ``events``).
    events: int = 0
    urls_discovered: int = 0
    pages_fetched: int = 0
    pages_failed: int = 0
    pages_skipped: int = 0
    retries: int = 0
    avg_fetch_ms: float | None = None
    started_ts: float | None = None
    last_event_ts: float | None = None


class LiveWorker(BaseModel):
    worker: int
    url: str


class LiveState(BaseModel):
    """Snapshot of an in-process crawl engine (only present while it runs)."""

    crawl_id: int
    paused: bool
    workers: int
    processed: int
    discovered: int
    queued: int
    in_flight: list[LiveWorker]


class CrawlDetail(CrawlSummary):
    counts: dict[str, int] = Field(default_factory=dict, description="Events by type")
    live: LiveState | None = None
    controllable: bool = Field(
        False, description="Whether pause/resume/stop act on a running in-process engine"
    )


class EventOut(BaseModel):
    id: int
    crawl_id: int | None
    type: str
    ts: float
    url: str | None = None
    parent_url: str | None = None
    domain: str | None = None
    depth: int | None = None
    http_status: int | None = None
    duration_ms: float | None = None
    worker: int | None = None
    status: str | None = None
    data: dict[str, Any] | None = None


class EventPage(BaseModel):
    items: list[EventOut]
    next_after_id: int
    has_more: bool


class DocumentSummary(BaseModel):
    id: int
    url: str
    registered_domain: str
    http_status: int | None = None
    title: str | None = None
    depth: int = 0
    in_degree: int = 0
    out_degree: int = 0
    content_type: str | None = None
    content_length: int | None = None
    crawl_id: int | None = None
    last_crawled: str | None = None


class DocumentPage(BaseModel):
    total: int
    limit: int
    offset: int
    items: list[DocumentSummary]
