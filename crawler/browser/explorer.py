"""Live Spider Explorer sessions: a real browser kept in step with a real crawl.

Responsibilities are split so nothing is invented on the visual side:

* **The crawler** (``CrawlEngine`` + ``Pipeline``) is the only thing that
  discovers, queues, fetches, parses, de-duplicates and stores pages. It runs as
  an ordinary crawl with its usual event log.
* **The browser** (:class:`~.session.BrowserSession`) renders pages and measures
  where links actually are. It never picks a URL the crawler didn't pick.
* **This orchestrator** watches the crawl through an event tap and turns it
  into spider actions with real coordinates, which the dashboard animates.

Two modes:

``interactive``
    The crawl runs with one worker and a step hook: before the crawler fetches
    a URL, the browser goes back to the page that linked to it, scrolls to the
    real anchor, the spider walks over and inspects it, and the browser follows
    it. Then the crawler fetches and extracts that same URL. Browser and crawler
    are in lock-step.

``standard``
    The crawl runs at normal concurrency. The browser follows behind, showing
    pages the crawler has already fetched; it prefers links on the current page
    (so the spider can walk to them) and otherwise jumps. It lags the crawler
    and says so.

Spider movement is acknowledged by the dashboard: after announcing a target the
orchestrator waits (bounded) until a viewer's spider has arrived before it
clicks through, so the animation and the browser never drift apart. With no
viewer, or with animation off, it proceeds at once.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import struct
import time
import uuid
from collections import deque
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING, Any, Literal

from ..config import Settings
from ..logging_setup import get_logger
from ..pipeline.engine import DEFER
from ..url_utils import host_of, normalize_url, registered_domain
from .guard import HostGuard
from .session import BrowserPool, BrowserSession

if TYPE_CHECKING:
    from ..models import FrontierItem

log = get_logger(__name__)

Mode = Literal["interactive", "standard"]
SendText = Callable[[str], Awaitable[None]]
SendBytes = Callable[[bytes], Awaitable[None]]

WALK_PX_PER_S = 230.0  # must match the dashboard's spider base speed
LINKS_PER_WINDOW = 450
TIMELINE_KEEP = 400
# Event types worth keeping in a late-joining viewer's timeline.
_TIMELINE_SKIP = {"dom_analyzed", "links_window", "workers", "stats"}


class ExplorerClient:
    """One connected dashboard: ordered events plus only the newest frame."""

    def __init__(self, send_text: SendText, send_bytes: SendBytes) -> None:
        self._send_text = send_text
        self._send_bytes = send_bytes
        self._events: deque[dict[str, Any]] = deque()
        self._frame: bytes | None = None
        self._wake = asyncio.Event()
        self.animate = True

    def push(self, event: dict[str, Any]) -> None:
        self._events.append(event)
        if len(self._events) > 5000:  # a stalled viewer: drop the oldest
            self._events.popleft()
        self._wake.set()

    def push_frame(self, packed: bytes) -> None:
        self._frame = packed  # older unsent frames are simply superseded
        self._wake.set()

    async def run(self) -> None:
        while True:
            await self._wake.wait()
            self._wake.clear()
            if self._events:
                batch = list(self._events)
                self._events.clear()
                await self._send_text(json.dumps({"t": "batch", "events": batch}, default=str))
            if self._frame is not None:
                frame, self._frame = self._frame, None
                await self._send_bytes(frame)


def pack_frame(jpeg: bytes, meta: dict[str, Any]) -> bytes:
    header = json.dumps(meta).encode()
    return struct.pack(">I", len(header)) + header + jpeg


class ExplorerSession:
    def __init__(
        self,
        *,
        settings: Settings,
        pool: BrowserPool,
        mode: Mode,
        seed: str,
        max_pages: int,
        max_depth: int,
        width: int | None = None,
        height: int | None = None,
        engine_lookup: Callable[[int], Any] | None = None,
    ) -> None:
        self.id = uuid.uuid4().hex[:12]
        self.settings = settings
        self.pool = pool
        self.mode: Mode = mode
        self.seed = seed
        self.max_pages = max_pages
        self.max_depth = max_depth
        self.created = time.time()
        self.crawl_id: int | None = None
        self.guard = HostGuard(allow_private=settings.browser.allow_private_hosts)
        self.browser = BrowserSession(settings, self.guard, self._on_frame, self._on_blocked)
        self._width, self._height = width, height
        self._engine_lookup = engine_lookup

        self.clients: set[ExplorerClient] = set()
        self.timeline: deque[dict[str, Any]] = deque(maxlen=TIMELINE_KEEP)
        self.latest_frame: bytes | None = None
        self.speed = 1.0

        # Crawler knowledge (from the event tap only).
        self.scope: set[str] = {registered_domain(seed)}
        self.parents: dict[str, str] = {}
        self.depths: dict[str, int] = {seed: 0}
        self.children: dict[str, list[str]] = {}
        self.page_state: dict[str, str] = {}
        self.crawler_pages: dict[str, dict[str, Any]] = {}
        self.fetch_order: list[str] = []
        self.workers: dict[int, str] = {}
        self.stats = {
            "discovered": 0,
            "fetched": 0,
            "failed": 0,
            "skipped": 0,
            "extracted": 0,
            "shown": 0,
        }
        self.crawl_status = "starting"

        # Browser knowledge.
        self.current: str | None = None  # crawler URL the browser is showing
        self.current_final: str | None = None
        self.loaded_ok: set[str] = set()
        self.shown: set[str] = set()
        self.history: list[str] = []
        self.links: list[dict[str, Any]] = []
        # Links each loaded page actually renders (have a box), for deferral.
        self.rendered: dict[str, set[str]] = {}
        self._deferred: set[str] = set()
        self._deferred_pending = 0
        self.view: dict[str, Any] = {}
        self.page: dict[str, Any] = {}
        self.extract: dict[str, Any] | None = None
        self.spider: dict[str, Any] = {"action": "idle"}

        self._acks: dict[str, asyncio.Future[None]] = {}
        self._pending_complete: str | None = None
        self._pending_discovered: list[str] = []
        self._pending_crawler: list[dict[str, Any]] = []
        self._flush_handle: asyncio.TimerHandle | None = None
        self._resume = asyncio.Event()
        self._resume.set()
        self._new_fetch = asyncio.Event()
        self._tasks: set[asyncio.Task[Any]] = set()
        self.finished = asyncio.Event()
        self.closed = False
        self.last_client_seen = time.time()

    # ------------------------------------------------------------------ setup
    async def open(self) -> None:
        await self.browser.open(self.pool, self._width, self._height)
        self.view = {"vw": self.browser.width, "vh": self.browser.height, "sx": 0, "sy": 0, "dh": 0}

    def start_follower(self) -> None:
        if self.mode == "standard":
            self._spawn(self._follow_loop())

    async def close(self) -> None:
        if self.closed:
            return
        self.closed = True
        self._resume.set()
        for fut in self._acks.values():
            if not fut.done():
                fut.set_result(None)
        for task in list(self._tasks):
            task.cancel()
        await self.browser.close()

    def _spawn(self, coro: Awaitable[Any]) -> None:
        task = asyncio.ensure_future(coro)
        self._tasks.add(task)
        task.add_done_callback(self._task_done)

    def _task_done(self, task: asyncio.Task[Any]) -> None:
        self._tasks.discard(task)
        if not task.cancelled() and task.exception() is not None:
            log.error("explorer_task_failed", session=self.id, error=repr(task.exception()))

    def describe(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "mode": self.mode,
            "seed": self.seed,
            "crawl_id": self.crawl_id,
            "status": self.crawl_status,
            "created": self.created,
            "viewers": len(self.clients),
            "shown": self.stats["shown"],
            "current": self.current_final or self.current,
            "max_pages": self.max_pages,
            "max_depth": self.max_depth,
        }

    # ---------------------------------------------------------------- viewers
    def attach(self, client: ExplorerClient) -> None:
        self.clients.add(client)
        self.last_client_seen = time.time()
        client.push({"type": "hello", "ts": time.time(), **self.snapshot()})
        if self.latest_frame is not None:
            client.push_frame(self.latest_frame)

    def detach(self, client: ExplorerClient) -> None:
        self.clients.discard(client)
        self.last_client_seen = time.time()
        if not self._animating():
            for fut in self._acks.values():
                if not fut.done():
                    fut.set_result(None)

    def snapshot(self) -> dict[str, Any]:
        return {
            "session": self.describe(),
            "page": self.page,
            "view": self.view,
            "links": self._links_window(),
            "extract": self.extract,
            "crawler_page": self.crawler_pages.get(self.current or ""),
            "children": self._children_payload(self.current),
            "spider": self.spider,
            "stats": self.stats,
            "workers": self._workers_payload(),
            "timeline": list(self.timeline)[-150:],
            "speed": self.speed,
        }

    async def handle_message(self, client: ExplorerClient, msg: dict[str, Any]) -> None:
        kind = msg.get("t")
        if kind == "ack":
            fut = self._acks.get(str(msg.get("token")))
            if fut is not None and not fut.done():
                fut.set_result(None)
        elif kind == "anim":
            client.animate = bool(msg.get("on", True))
            if not self._animating():
                for fut in self._acks.values():
                    if not fut.done():
                        fut.set_result(None)
        elif kind == "speed":
            with contextlib.suppress(TypeError, ValueError):
                self.speed = min(4.0, max(0.25, float(msg.get("v", 1.0))))
                self.emit("speed", value=self.speed)
        elif kind == "viewport":
            with contextlib.suppress(TypeError, ValueError):
                w = min(1920, max(360, int(msg.get("w", 1280))))
                h = min(1200, max(480, int(msg.get("h", 800))))
                await self.browser.set_viewport(w, h)
                await self._inspect(extract=False)
                self.emit("viewport", vw=w, vh=h)

    def _animating(self) -> bool:
        return any(c.animate for c in self.clients)

    # ----------------------------------------------------------------- output
    def emit(self, type: str, **fields: Any) -> None:
        event = {"type": type, "ts": time.time(), **fields}
        if type not in _TIMELINE_SKIP:
            self.timeline.append(event)
        for client in self.clients:
            client.push(event)

    def _on_frame(self, jpeg: bytes, meta: dict[str, Any]) -> None:
        packed = pack_frame(jpeg, meta)
        self.latest_frame = packed
        for client in self.clients:
            client.push_frame(packed)

    def _on_blocked(self, url: str, reason: str) -> None:
        self.emit("navigation_blocked", url=url, reason=reason)

    def _set_spider(self, action: str, **fields: Any) -> None:
        self.spider = {"action": action, **fields}

    async def _play(self, type: str, *, budget: float, **fields: Any) -> None:
        """Announce a spider action and wait until a viewer has animated it."""
        token = uuid.uuid4().hex[:10]
        self.emit(type, token=token, **fields)
        if not self._animating():
            await asyncio.sleep(0.05)
            return
        fut: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        self._acks[token] = fut
        try:
            await asyncio.wait_for(fut, timeout=max(0.5, budget))
        except TimeoutError:
            pass
        finally:
            self._acks.pop(token, None)

    # ------------------------------------------------------------ crawler tap
    def on_crawler_event(self, type: str, fields: dict[str, Any]) -> None:
        """Synchronous tap called by the crawl engine for every event it emits."""
        url = fields.get("url")
        if type == "crawl_started":
            self.crawl_status = "running"
            domains = fields.get("allowed_domains")
            if domains:
                self.scope = set(domains)
        elif type == "url_discovered" and url:
            self.stats["discovered"] += 1
            self.page_state.setdefault(url, "queued")
            self.depths.setdefault(url, int(fields.get("depth") or 0))
            parent = fields.get("parent_url")
            if parent:
                self.parents.setdefault(url, parent)
                self.children.setdefault(parent, []).append(url)
                if parent == self.current:
                    self._pending_discovered.append(url)
        elif type == "page_fetch_started" and url:
            self.page_state[url] = "fetching"
            if fields.get("worker") is not None:
                self.workers[int(fields["worker"])] = url
        elif type in ("page_fetch_completed", "page_fetch_failed", "page_skipped") and url:
            if fields.get("worker") is not None:
                self.workers.pop(int(fields["worker"]), None)
            self._on_page_outcome(type, url, fields)
        elif type in ("crawl_paused", "crawl_resumed"):
            paused = type == "crawl_paused"
            self.crawl_status = "paused" if paused else "running"
            if paused:
                self._resume.clear()
            else:
                self._resume.set()
        elif type in ("crawl_completed", "crawl_stopped", "crawl_failed"):
            self.crawl_status = type.removeprefix("crawl_")
            self._resume.set()
            self._spawn(self._on_crawl_finished())
        self._pending_crawler.append({"type": type, "ts": time.time(), **_lite(fields)})
        self._schedule_flush()

    def _on_page_outcome(self, type: str, url: str, fields: dict[str, Any]) -> None:
        if type == "page_fetch_completed":
            http = fields.get("http_status")
            failed = isinstance(http, int) and http >= 400
            self.page_state[url] = "failed" if failed else "fetched"
            self.stats["failed" if failed else "fetched"] += 1
            if not failed and fields.get("stored", fields.get("status") == "ok"):
                self.stats["extracted"] += 1
            self.crawler_pages[url] = _lite(fields)
            self.fetch_order.append(url)
            self._new_fetch.set()
        elif type == "page_fetch_failed":
            self.page_state[url] = "failed"
            self.stats["failed"] += 1
            self.crawler_pages[url] = _lite(fields)
        else:
            self.page_state[url] = "skipped"
            self.stats["skipped"] += 1
            self.crawler_pages[url] = _lite(fields)
        self.emit("page_state", url=url, state=self.page_state[url])
        if url == self.current:
            self.emit(
                "extraction_completed",
                url=url,
                outcome=type,
                crawler=self.crawler_pages[url],
            )
            self._pending_complete = url

    def _schedule_flush(self) -> None:
        if self._flush_handle is None:
            loop = asyncio.get_running_loop()
            self._flush_handle = loop.call_later(0.25, self._flush)

    def _flush(self) -> None:
        self._flush_handle = None
        if self._pending_crawler:
            events, self._pending_crawler = self._pending_crawler, []
            for client in self.clients:
                client.push(
                    {
                        "type": "crawler",
                        "ts": time.time(),
                        "events": events[-400:],
                        "dropped": max(0, len(events) - 400),
                    }
                )
        if self._pending_discovered:
            urls, self._pending_discovered = self._pending_discovered, []
            self.emit("links_discovered", page=self.current, urls=urls)
        if self._deferred_pending:
            count, self._deferred_pending = self._deferred_pending, 0
            self.emit("links_deferred", count=count, total=len(self._deferred))
        self.emit("stats", stats=self.stats, crawl_status=self.crawl_status)
        self.emit("workers", workers=self._workers_payload())

    def _workers_payload(self) -> list[dict[str, Any]]:
        return [{"worker": w, "url": u} for w, u in sorted(self.workers.items())]

    async def _on_crawl_finished(self) -> None:
        if self.mode == "interactive":
            await self._complete_pending()
            self._set_spider("resting")
            self.emit("crawl_finished", status=self.crawl_status, stats=self.stats)
            self.finished.set()

    # --------------------------------------------------- interactive step hook
    async def before_fetch(self, item: FrontierItem) -> str | None:
        """Engine step hook: bring the browser to ``item.url`` the honest way."""
        if self.closed:
            return None
        url = item.url
        parent = self.parents.get(url)
        if (
            parent is not None
            and url not in self._deferred
            and parent in self.rendered
            and url not in self.rendered[parent]
        ):
            # The anchor isn't rendered on its page (collapsed menu, language
            # dropdown...): ask the crawler to try the visible links first.
            self._deferred.add(url)
            self._deferred_pending += 1
            self._schedule_flush()
            return DEFER
        await self._complete_pending()
        reason = await self.guard.check(url)
        if reason:
            self.emit("link_blocked", url=url, reason=reason)
            return "explorer_blocked"
        if not await self._robots_allowed(url):
            self.emit(
                "link_blocked",
                url=url,
                reason="robots.txt disallows this URL; the crawler records the skip "
                "and the browser does not open it",
            )
            return None
        if parent and parent != self.current and parent in self.loaded_ok:
            await self._return_to(parent)
        via = await self._approach(url) if parent and parent == self.current else None
        await self._open(url, depth=item.depth, via=via)
        await self._announce_crawl_delay(url)
        return None

    async def _announce_crawl_delay(self, url: str) -> None:
        """Say so when robots.txt makes the crawler wait between requests, so
        a long pause doesn't look like a hang."""
        if self.crawl_id is None or self._engine_lookup is None:
            return
        engine = self._engine_lookup(self.crawl_id)
        politeness = getattr(getattr(engine, "pipeline", None), "politeness", None)
        robots = getattr(politeness, "robots", None)
        if robots is None or not self.settings.politeness.respect_robots:
            return
        try:
            delay = await robots.crawl_delay(url)
        except Exception:  # noqa: BLE001 - informational only
            return
        if delay is not None and delay >= 2:
            self.emit("crawl_delay", url=url, host=host_of(url), seconds=float(delay))

    async def _robots_allowed(self, url: str) -> bool:
        if self.crawl_id is None or self._engine_lookup is None:
            return True
        engine = self._engine_lookup(self.crawl_id)
        politeness = getattr(getattr(engine, "pipeline", None), "politeness", None)
        if politeness is None:
            return True
        try:
            return bool(await politeness.allowed(url))
        except Exception:  # noqa: BLE001 - the crawler fails open too
            return True

    async def _complete_pending(self) -> None:
        url, self._pending_complete = self._pending_complete, None
        if url is None:
            return
        self._flush()
        self._set_spider("collecting", url=url)
        await self._play(
            "page_completed",
            budget=2.5 / self.speed,
            url=url,
            discovered=len(self.children.get(url, [])),
        )

    # ------------------------------------------------------- standard follower
    async def _follow_loop(self) -> None:
        cursor = 0
        while not self.closed:
            await self._resume.wait()
            target = self._next_follow_target(cursor)
            if target is None:
                if self.crawl_status in ("completed", "stopped", "failed"):
                    break
                self._new_fetch.clear()
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(self._new_fetch.wait(), timeout=1.0)
                continue
            url, cursor = target
            parent = self.parents.get(url)
            via = await self._approach(url) if parent and parent == self.current else None
            await self._open(url, depth=self.depths.get(url, 0), via=via)
            data = self.crawler_pages.get(url)
            if data is not None:
                self.emit(
                    "extraction_completed",
                    url=url,
                    outcome="page_fetch_completed",
                    crawler=data,
                    lag=self._lag(),
                )
                self._pending_complete = url
            await self._complete_pending()
            if self.stats["shown"] >= self.max_pages:
                break
        self._set_spider("resting")
        self.emit(
            "crawl_finished",
            status=self.crawl_status,
            stats=self.stats,
            note="The browser stopped following; the crawl's own results are complete.",
        )
        self.finished.set()

    def _next_follow_target(self, cursor: int) -> tuple[str, int] | None:
        fetched = [
            u
            for u in self.fetch_order
            if u not in self.shown and self.page_state.get(u) == "fetched"
        ]
        if not fetched:
            return None
        if self.current is not None:
            for child in self.children.get(self.current, []):
                if child in fetched:
                    return child, cursor
        # Otherwise jump to the most recent fetch to stay close to the crawler.
        return fetched[-1], cursor + 1

    def _lag(self) -> int:
        return sum(
            1
            for u in self.fetch_order
            if u not in self.shown and self.page_state.get(u) == "fetched"
        )

    # ------------------------------------------------------------ browser ops
    async def _inspect(self, *, extract: bool) -> dict[str, Any]:
        snap = await self.browser.inspect(extract=extract)
        self.view = {k: snap[k] for k in ("vw", "vh", "sx", "sy", "dh")}
        links = []
        for link in snap["links"]:
            u = normalize_url(link["href"])
            if u is None:
                continue
            link["u"] = u
            links.append(link)
        self.links = links
        if self.current is not None:
            self.rendered.setdefault(self.current, set()).update(link["u"] for link in links)
        if extract:
            self.extract = snap.get("extract")
        self.emit(
            "dom_analyzed",
            view=self.view,
            anchors=snap.get("anchors", 0),
            measured=len(links),
            links=self._links_window(),
            extract=self.extract if extract else None,
        )
        return snap

    def _link_state(self, u: str) -> str:
        state = self.page_state.get(u)
        if state:
            return state
        return "in" if registered_domain(u) in self.scope else "out"

    def _links_window(self, extra: dict[str, Any] | None = None) -> list[dict[str, Any]]:
        if not self.links:
            return []
        sy, vh = float(self.view.get("sy", 0)), float(self.view.get("vh", 800))
        lo, hi = sy - vh * 0.6, sy + vh * 1.6
        out = []
        for link in self.links:
            if link["pinned"] or lo <= link["y"] <= hi or link is extra:
                out.append(_wire_link(link, self._link_state(link["u"])))
                if len(out) >= LINKS_PER_WINDOW:
                    break
        return out

    def _find_link(self, url: str, near: dict[str, Any] | None = None) -> dict[str, Any] | None:
        matches = [link for link in self.links if link["u"] == url]
        if not matches:
            return None
        sy, vh = float(self.view.get("sy", 0)), float(self.view.get("vh", 800))

        def score(link: dict[str, Any]) -> float:
            if near is not None:
                return abs(link["y"] - near["y"]) + abs(link["x"] - near["x"])
            visible_bonus = 0 if link["on_top"] else 5000
            centre = sy + vh * 0.45 if not link["pinned"] else vh * 0.45
            return visible_bonus + abs(link["y"] - centre)

        return min(matches, key=score)

    def _in_view(self, link: dict[str, Any]) -> bool:
        if link["pinned"]:
            return True
        sy, vh = float(self.view.get("sy", 0)), float(self.view.get("vh", 800))
        return sy + 60 <= link["y"] and link["y"] + link["h"] <= sy + vh - 40

    async def _approach(self, url: str) -> dict[str, Any] | None:
        """Walk the spider to the real anchor for ``url`` on the current page."""
        link = self._find_link(url)
        if link is None:
            self.emit(
                "link_not_rendered",
                url=url,
                note="The crawler found this link in the HTML, but it isn't visible "
                "in the rendered page, so the spider jumps instead of walking.",
            )
            return None
        if not self._in_view(link):
            sy = max(
                0.0,
                min(
                    link["y"] - self.view.get("vh", 800) * 0.42,
                    self.view.get("dh", 0) - self.view.get("vh", 800),
                ),
            )
            self._set_spider("scrolling", target=url)
            self.emit("spider_scrolling", url=url, to_y=sy)
            await self.browser.scroll_to(sy)
            await self._inspect(extract=False)
            link = self._find_link(url, near=link) or self._find_link(url)
            if link is None:
                self.emit(
                    "link_not_rendered",
                    url=url,
                    note="The link moved out of the page while scrolling; jumping instead.",
                )
                return None
        if link["on_top"] is False:
            # In view, but something else is drawn over it (a collapsed or
            # clipped section, an overlay): a reader couldn't click it either.
            self.emit(
                "link_not_rendered",
                url=url,
                note="The link is covered or clipped on the rendered page, so the "
                "spider jumps instead of walking.",
            )
            return None
        for _attempt in range(2):
            box = _box(link)
            dist = float(self.view.get("vw", 1280)) * 0.5
            self._set_spider("walking", target=url, text=link["text"], box=box)
            await self._play(
                "spider_target_selected",
                budget=2.0 + dist / (WALK_PX_PER_S * self.speed) * 2,
                target_url=url,
                target_text=link["text"],
                box=box,
                page_url=self.current,
            )
            # Re-measure: lazy content or banners may have moved the anchor.
            await self._inspect(extract=False)
            moved = self._find_link(url, near=link)
            if moved is None:
                break
            if abs(moved["x"] - link["x"]) + abs(moved["y"] - link["y"]) < 24:
                link = moved
                break
            link = moved
        self.emit("spider_reached_link", url=url, box=_box(link))
        self._set_spider("inspecting", target=url, text=link["text"], box=_box(link))
        await self._play(
            "link_inspected",
            budget=3.0 / self.speed,
            url=url,
            text=link["text"],
            box=_box(link),
            state=self._link_state(url),
            on_top=link["on_top"],
        )
        return link

    async def _return_to(self, parent: str) -> None:
        self._set_spider("returning", target=parent)
        await self._play("spider_returning", budget=2.0 / self.speed, url=parent)
        result = None
        if len(self.history) >= 2 and self.history[-2] == parent:
            result = await self.browser.back()
            if result is not None and not result.get("error"):
                self.history.pop()
        if result is None or result.get("error"):
            result = await self.browser.navigate(parent)
            self.history.append(parent)
        self.current = parent
        self.current_final = result.get("url")
        self._page_from(result, parent, revisit=True)
        await self._inspect(extract=False)
        await self._land()

    async def _open(self, url: str, *, depth: int, via: dict[str, Any] | None) -> None:
        kind = "follow" if via is not None else ("seed" if not self.history else "jump")
        self._set_spider("transitioning", target=url, kind=kind)
        await self._play(
            "navigation_started",
            budget=1.6 / self.speed,
            url=url,
            kind=kind,
            via_text=via["text"] if via else None,
            depth=depth,
            from_url=self.current,
        )
        self.page = {
            "url": url,
            "requested": url,
            "depth": depth,
            "load": "loading",
            "title": None,
            "status": None,
        }
        self.extract = None
        self.links = []
        self.emit("page_loading", url=url, depth=depth)
        started = time.perf_counter()
        result = await self.browser.navigate(url)
        self.current = url
        self.current_final = result.get("url")
        self.history.append(url)
        self.shown.add(url)
        self.stats["shown"] += 1
        self._page_from(
            result,
            url,
            revisit=False,
            depth=depth,
            load_ms=round((time.perf_counter() - started) * 1000),
        )
        if result.get("error"):
            self._set_spider("confused", target=url)
            self.emit(
                "crawl_error",
                source="browser",
                url=url,
                error=result["error"],
                kind=result.get("kind"),
            )
            return
        self.loaded_ok.add(url)
        await self._inspect(extract=True)
        await self._land()
        self._set_spider("scanning", url=url)
        await self._play(
            "spider_scanning", budget=2.0 / self.speed, url=url, anchors=len(self.links)
        )

    def _page_from(
        self,
        result: dict[str, Any],
        url: str,
        *,
        revisit: bool,
        depth: int | None = None,
        load_ms: int | None = None,
    ) -> None:
        self.page = {
            "url": result.get("url") or url,
            "requested": url,
            "title": result.get("title"),
            "status": result.get("status"),
            "depth": depth if depth is not None else self.depths.get(url, 0),
            "load": "failed" if result.get("error") else "loaded",
            "error": result.get("error"),
            "error_kind": result.get("kind"),
            "load_ms": load_ms,
            "revisit": revisit,
        }
        self.emit(
            "navigation_completed" if not result.get("error") else "page_failed",
            page=self.page,
            crawler=self.crawler_pages.get(url),
            children=self._children_payload(url),
        )

    async def _land(self) -> None:
        spot = self._landing_spot()
        self._set_spider("landing", at=spot)
        await self._play("spider_landing", budget=2.4 / self.speed, at=spot, view=self.view)

    def _landing_spot(self) -> dict[str, float]:
        sy, vw, vh = (float(self.view.get(k, d)) for k, d in (("sy", 0), ("vw", 1280), ("vh", 800)))
        # Land beside a real, visible link near the middle of the content.
        visible = [
            link
            for link in self.links
            if link["on_top"]
            and not link["pinned"]
            and sy + vh * 0.2 < link["y"] < sy + vh * 0.65
            and vw * 0.15 < link["x"] < vw * 0.8
        ]
        if visible:
            spot = min(
                visible,
                key=lambda link: abs(link["x"] - vw * 0.4) + abs(link["y"] - (sy + vh * 0.38)),
            )
            return {"x": float(spot["x"]) - 30.0, "y": float(spot["y"]) + spot["h"] / 2}
        return {"x": vw * 0.42, "y": sy + vh * 0.38}

    def _children_payload(self, url: str | None) -> list[dict[str, Any]]:
        if not url:
            return []
        return [
            {"url": u, "state": self.page_state.get(u, "queued")}
            for u in self.children.get(url, [])[:300]
        ]


def _box(link: dict[str, Any]) -> dict[str, Any]:
    return {
        "x": link["x"],
        "y": link["y"],
        "w": link["w"],
        "h": link["h"],
        "pinned": link["pinned"],
    }


def _wire_link(link: dict[str, Any], state: str) -> dict[str, Any]:
    return {
        "u": link["u"],
        "t": link["text"],
        "x": link["x"],
        "y": link["y"],
        "w": link["w"],
        "h": link["h"],
        "p": link["pinned"],
        "o": link["on_top"],
        "s": state,
    }


def _lite(fields: dict[str, Any]) -> dict[str, Any]:
    """Crawler event fields minus bulky ones, for the viewer."""
    return {k: v for k, v in fields.items() if k not in ("ext_domains",)}


class ExplorerManager:
    """Owns the browser pool and the live explorer sessions of this process."""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.pool = BrowserPool(settings)
        self.sessions: dict[str, ExplorerSession] = {}
        self._reaper: asyncio.Task[None] | None = None

    def get(self, sid: str) -> ExplorerSession | None:
        return self.sessions.get(sid)

    def active(self) -> list[ExplorerSession]:
        return sorted(self.sessions.values(), key=lambda s: s.created, reverse=True)

    def register(self, session: ExplorerSession) -> None:
        self.sessions[session.id] = session
        if self._reaper is None or self._reaper.done():
            self._reaper = asyncio.ensure_future(self._reap())

    async def remove(self, sid: str) -> None:
        session = self.sessions.pop(sid, None)
        if session is not None:
            await session.close()

    async def _reap(self) -> None:
        """Close finished sessions nobody is watching, to free browser memory."""
        while self.sessions:
            await asyncio.sleep(15)
            now = time.time()
            for sid, s in list(self.sessions.items()):
                idle = not s.clients and now - s.last_client_seen > 300
                if s.finished.is_set() and idle:
                    await self.remove(sid)

    async def shutdown(self) -> None:
        for sid in list(self.sessions):
            await self.remove(sid)
        if self._reaper is not None:
            self._reaper.cancel()
        await self.pool.close()


_MANAGER: ExplorerManager | None = None


def get_manager(settings: Settings) -> ExplorerManager:
    global _MANAGER
    if _MANAGER is None:
        _MANAGER = ExplorerManager(settings)
    return _MANAGER


async def shutdown_manager() -> None:
    global _MANAGER
    if _MANAGER is not None:
        await _MANAGER.shutdown()
        _MANAGER = None
