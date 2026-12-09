"""Live Spider Explorer API: start a browser-backed crawl and stream it.

``POST /api/v1/explorer/sessions`` opens a controlled browser and starts an
ordinary in-process crawl wired to it; ``/ws`` streams screencast frames
(binary) and spider/crawler events (JSON). Pause/resume/stop use the normal
crawl endpoints with the session's ``crawl_id``.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException, WebSocket, WebSocketDisconnect
from pydantic import BaseModel, Field

from ..browser.explorer import ExplorerClient, ExplorerSession, get_manager
from ..browser.guard import HostGuard
from ..browser.seed import SeedError, coerce_url, resolve_seed
from ..browser.session import BrowserUnavailable
from ..config import get_settings
from ..logging_setup import get_logger
from ..url_utils import host_of
from .routes import get_service
from .schemas import CrawlCreate
from .service import CrawlService

log = get_logger(__name__)

router = APIRouter(prefix="/api/v1/explorer", tags=["explorer"])


class ExplorerCreate(BaseModel):
    url: str = Field(
        ...,
        description="Page to start exploring. A bare host such as example.com gets "
        "https:// prepended; redirects are followed to pick the crawl's seed.",
    )
    mode: Literal["interactive", "standard"] = "interactive"
    max_pages: int = Field(12, ge=1, le=500)
    max_depth: int = Field(1, ge=0, le=5)
    concurrency: int = Field(4, ge=1, le=16, description="Workers (standard mode only)")
    viewport_width: int | None = Field(None, ge=360, le=1920)
    viewport_height: int | None = Field(None, ge=480, le=1200)


def _engine(crawl_id: int) -> Any:
    from ..local_crawl import ACTIVE_ENGINES

    return ACTIVE_ENGINES.get(crawl_id)


@router.post("/sessions", status_code=201)
async def create_session(
    body: ExplorerCreate, service: CrawlService = Depends(get_service)
) -> dict[str, Any]:
    settings = get_settings()
    try:
        url = coerce_url(body.url)
    except SeedError as exc:
        raise HTTPException(422, str(exc)) from exc
    manager = get_manager(settings)
    running = [s for s in manager.sessions.values() if not s.finished.is_set()]
    if len(running) >= settings.browser.max_sessions:
        raise HTTPException(
            429,
            f"{len(running)} explorer session(s) already running (limit "
            f"{settings.browser.max_sessions}); stop one first.",
        )
    guard = HostGuard(allow_private=settings.browser.allow_private_hosts)
    try:
        seed = await resolve_seed(url, guard, settings)
    except SeedError as exc:
        raise HTTPException(400, str(exc)) from exc
    url = seed.url
    session = ExplorerSession(
        settings=settings,
        pool=manager.pool,
        mode=body.mode,
        seed=url,
        max_pages=min(body.max_pages, settings.browser.max_pages),
        max_depth=body.max_depth,
        width=body.viewport_width,
        height=body.viewport_height,
        engine_lookup=_engine,
    )
    reason = await session.guard.check(url)
    if reason:
        raise HTTPException(400, f"The explorer will not open this URL: {reason}.")
    try:
        await session.open()
    except BrowserUnavailable as exc:
        await session.close()
        raise HTTPException(503, str(exc)) from exc
    manager.register(session)
    if seed.redirected:
        session.emit("seed_redirected", requested=seed.requested, url=url)
    req = CrawlCreate(
        seeds=[url],
        name=f"explorer · {host_of(url)}",
        max_depth=body.max_depth,
        max_pages=session.max_pages,
        concurrency=1 if body.mode == "interactive" else body.concurrency,
    )
    try:
        crawl = await service.create_observed_crawl(
            req,
            step_hook=session.before_fetch if body.mode == "interactive" else None,
            event_tap=session.on_crawler_event,
        )
    except Exception:
        await manager.remove(session.id)
        raise
    session.crawl_id = crawl.id
    session.start_follower()
    log.info("explorer_started", session=session.id, crawl_id=crawl.id, mode=body.mode)
    return session.describe()


@router.get("/sessions")
async def list_sessions() -> list[dict[str, Any]]:
    return [s.describe() for s in get_manager(get_settings()).active()]


@router.delete("/sessions/{sid}")
async def close_session(sid: str, service: CrawlService = Depends(get_service)) -> dict[str, Any]:
    manager = get_manager(get_settings())
    session = manager.get(sid)
    if session is None:
        raise HTTPException(404, "explorer session not found")
    if session.crawl_id is not None and not session.finished.is_set():
        await service.stop_crawl(session.crawl_id)
    await manager.remove(sid)
    return {"id": sid, "closed": True}


@router.websocket("/sessions/{sid}/ws")
async def session_socket(websocket: WebSocket, sid: str) -> None:
    session = get_manager(get_settings()).get(sid)
    await websocket.accept()
    if session is None:
        await websocket.close(code=4404, reason="explorer session not found")
        return
    client = ExplorerClient(websocket.send_text, websocket.send_bytes)
    session.attach(client)
    sender = asyncio.create_task(client.run())
    try:
        while True:
            raw = await websocket.receive_text()
            with contextlib.suppress(ValueError):
                msg = json.loads(raw)
                if isinstance(msg, dict):
                    await session.handle_message(client, msg)
    except WebSocketDisconnect:
        pass
    except Exception:  # noqa: BLE001 - a broken socket ends this viewer only
        log.debug("explorer_socket_closed", session=sid)
    finally:
        session.detach(client)
        sender.cancel()
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await sender
