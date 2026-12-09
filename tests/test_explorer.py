"""Live Spider Explorer: SSRF guard, engine step hook, and a real-browser run."""

from __future__ import annotations

import contextlib
import json
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest

from crawler.browser.guard import HostGuard
from crawler.config import Settings
from crawler.events import ListEventSink, TapEventSink
from crawler.local_crawl import ACTIVE_ENGINES, execute_crawl
from crawler.models import FrontierItem
from crawler.storage.db import dispose_engine, ensure_schema, session_scope
from crawler.storage.orm import Crawl
from tests.support import serve_site


@contextlib.asynccontextmanager
async def _sqlite(tmp_path: Path) -> AsyncIterator[Settings]:
    await dispose_engine()
    settings = Settings()
    settings.postgres.dsn = f"sqlite+aiosqlite:///{tmp_path / 'explorer.db'}"
    settings.politeness.default_crawl_delay_ms = 0
    await ensure_schema(settings)
    try:
        yield settings
    finally:
        await dispose_engine()


async def _crawl_row(settings: Settings, seed: str) -> int:
    async with session_scope(settings) as session:
        crawl = Crawl(name="x", seeds=[seed], status="running", max_depth=1, max_pages=20)
        session.add(crawl)
        await session.flush()
        return crawl.id


async def test_host_guard_blocks_non_public_targets() -> None:
    guard = HostGuard()
    for url in (
        "http://127.0.0.1:8010/",
        "http://localhost/admin",
        "http://169.254.169.254/latest/meta-data",
        "http://10.0.0.5/",
        "http://[::1]/",
        "http://[::ffff:127.0.0.1]/",
    ):
        assert await guard.check(url), url
    assert "scheme" in (await guard.check("file:///etc/passwd") or "")
    assert await guard.check("http://8.8.8.8/") is None
    assert await guard.check("data:text/plain,hi") is None
    assert await HostGuard(allow_private=True).check("http://127.0.0.1/") is None


def test_tap_sink_forwards_and_isolates_observer_errors() -> None:
    inner = ListEventSink(crawl_id=1)
    seen: list[str] = []

    def tap(type: str, fields: dict[str, Any]) -> None:
        seen.append(type)
        raise RuntimeError("observer bug")

    sink = TapEventSink(inner, tap)
    sink.emit("url_discovered", url="https://a.com/")
    assert seen == ["url_discovered"]
    assert inner.events[0]["type"] == "url_discovered"


SITE = {
    "/": '<title>Home</title><a href="/a">Alpha</a> <a href="/b">Beta</a>',
    "/a": "<title>A</title>",
    "/b": "<title>B</title>",
}


async def test_step_hook_runs_before_each_fetch_and_can_veto_or_defer(tmp_path: Path) -> None:
    from crawler.pipeline.engine import DEFER

    order: list[tuple[str, str | None]] = []
    deferred: set[str] = set()

    async def hook(item: FrontierItem) -> str | None:
        order.append(("hook", item.url))
        if item.url.endswith("/a") and item.url not in deferred:
            deferred.add(item.url)
            return DEFER
        return "vetoed" if item.url.endswith("/b") else None

    def tap(type: str, fields: dict[str, Any]) -> None:
        if type in ("page_fetch_started", "page_skipped"):
            order.append((type, fields.get("url")))
        if type == "page_skipped":
            order.append(("status", fields.get("status")))

    async with _sqlite(tmp_path) as settings, serve_site(SITE) as base:
        crawl_id = await _crawl_row(settings, base + "/")
        await execute_crawl(
            settings,
            crawl_id=crawl_id,
            seeds=[base + "/"],
            max_depth=1,
            max_pages=10,
            concurrency=1,
            polite=False,
            dedup=False,
            step_hook=hook,
            event_tap=tap,
        )
    assert order == [
        ("hook", base + "/"),
        ("page_fetch_started", base + "/"),
        ("hook", base + "/a"),  # deferred: back of the same queue, not dropped
        ("hook", base + "/b"),
        ("page_skipped", base + "/b"),
        ("status", "vetoed"),
        ("hook", base + "/a"),
        ("page_fetch_started", base + "/a"),
    ]


# -- real browser ---------------------------------------------------------------

LONG_SITE = {
    "/": (
        "<html><head><title>Spider home</title>"
        '<meta name="description" content="A test page for the spider">'
        "</head><body style='margin:0;font:16px sans-serif'>"
        '<h1>Home</h1><p><a href="/near">Near link</a></p>'
        '<div style="display:none"><a href="/hidden">Hidden menu item</a></div>'
        '<div style="height:2600px"></div>'
        '<p><a href="/far">Far link</a> <a href="/secret">Secret</a></p></body></html>'
    ),
    "/near": "<title>Near</title><p>near page</p>",
    "/far": "<title>Far</title><p>far page</p>",
    "/hidden": "<title>Hidden</title>",
    "/secret": "<title>Secret</title>",
    "/robots.txt": "User-agent: *\nDisallow: /secret\n",
}


async def _browser_or_skip(settings: Settings) -> Any:
    pytest.importorskip("playwright.async_api")
    from crawler.browser.session import BrowserPool, BrowserUnavailable

    pool = BrowserPool(settings)
    try:
        await pool.browser()
    except BrowserUnavailable as exc:
        pytest.skip(f"no Chromium available: {exc}")
    return pool


async def test_interactive_explorer_walks_real_links_in_step_with_crawler(tmp_path: Path) -> None:
    from crawler.browser.explorer import ExplorerClient, ExplorerSession

    async with _sqlite(tmp_path) as settings, serve_site(LONG_SITE) as base:
        settings.browser.allow_private_hosts = True  # local fixture site
        pool = await _browser_or_skip(settings)
        session = ExplorerSession(
            settings=settings,
            pool=pool,
            mode="interactive",
            seed=base + "/",
            max_pages=10,
            max_depth=1,
            width=1024,
            height=700,
            engine_lookup=ACTIVE_ENGINES.get,
        )
        order: list[tuple[str, Any]] = []
        emit = session.emit

        def recording_emit(type: str, **fields: Any) -> None:
            order.append((type, fields.get("url") or fields.get("target_url")))
            emit(type, **fields)

        session.emit = recording_emit  # type: ignore[method-assign]

        def tap(type: str, fields: dict[str, Any]) -> None:
            order.append(("crawler:" + type, fields.get("url")))
            session.on_crawler_event(type, fields)

        received: list[dict[str, Any]] = []
        frames: list[bytes] = []

        async def send_text(text: str) -> None:
            for event in json.loads(text)["events"]:
                received.append(event)
                if event.get("token"):  # a viewer whose spider arrives instantly
                    await session.handle_message(client, {"t": "ack", "token": event["token"]})

        async def send_bytes(data: bytes) -> None:
            frames.append(data)

        client = ExplorerClient(send_text, send_bytes)
        import asyncio

        try:
            await session.open()
            session.attach(client)
            sender = asyncio.create_task(client.run())
            crawl_id = await _crawl_row(settings, base + "/")
            session.crawl_id = crawl_id
            await execute_crawl(
                settings,
                crawl_id=crawl_id,
                seeds=[base + "/"],
                max_depth=1,
                max_pages=10,
                concurrency=1,
                polite=True,
                dedup=False,
                step_hook=session.before_fetch,
                event_tap=tap,
            )
            await asyncio.wait_for(session.finished.wait(), 10)
            await asyncio.sleep(0.4)
            sender.cancel()
        finally:
            await session.close()
            await pool.close()

    def first(kind: str, url: str) -> int:
        return order.index((kind, url))

    # The browser opens each page before the crawler fetches it.
    for path in ("/", "/near", "/far"):
        assert first("navigation_started", base + path) < first(
            "crawler:page_fetch_started", base + path
        )
    # Children are reached by walking to their real anchors; the far one needs a scroll.
    assert ("spider_target_selected", base + "/near") in order
    assert ("spider_scrolling", base + "/far") in order
    targets = {e["target_url"]: e["box"] for e in received if e["type"] == "spider_target_selected"}
    assert targets[base + "/near"]["y"] < 200 < 2600 < targets[base + "/far"]["y"]
    kinds = {e["url"]: e["kind"] for e in received if e["type"] == "navigation_started"}
    assert kinds[base + "/"] == "seed" and kinds[base + "/near"] == "follow"
    assert kinds[base + "/far"] == "follow"
    # A link that isn't rendered waits until the visible ones are done, then is jumped to.
    assert first("links_deferred", None) < first("navigation_started", base + "/far")
    far, hidden = base + "/far", base + "/hidden"
    assert first("navigation_started", far) < first("navigation_started", hidden)
    assert kinds[base + "/hidden"] == "jump"
    # robots.txt: the browser never opens /secret; the crawler records the skip.
    assert ("link_blocked", base + "/secret") in order
    assert ("navigation_started", base + "/secret") not in order
    assert ("crawler:page_skipped", base + "/secret") in order
    # Extraction shown is the crawler's, plus what the rendered DOM adds.
    extracted = {e["url"]: e for e in received if e["type"] == "extraction_completed"}
    assert extracted[base + "/near"]["crawler"]["title"] == "Near"
    dom = [e for e in received if e["type"] == "dom_analyzed" and e.get("extract")]
    assert dom[0]["extract"]["description"] == "A test page for the spider"
    assert frames and frames[-1][:4] != b""
    assert session.stats["fetched"] == 4 and session.stats["shown"] == 4


def test_start_urls_accept_bare_hosts_and_refuse_other_schemes() -> None:
    from crawler.browser.seed import SeedError, coerce_url

    assert coerce_url("example.com") == "https://example.com/"
    assert coerce_url("  en.wikipedia.org/wiki/Spider ") == "https://en.wikipedia.org/wiki/Spider"
    assert coerce_url("//news.ycombinator.com") == "https://news.ycombinator.com/"
    assert coerce_url("http://github.com") == "http://github.com/"
    for bad in ("", "ftp://example.com/x", "javascript:alert(1)", "file:///etc/passwd", "hello"):
        with pytest.raises(SeedError):
            coerce_url(bad)


def test_navigation_errors_are_classified_in_plain_words() -> None:
    from crawler.browser.session import describe_navigation_error

    kind, text = describe_navigation_error("Page.goto: Download is starting")
    assert kind == "download" and "file" in text
    kind, text = describe_navigation_error(
        "Page.goto: net::ERR_NAME_NOT_RESOLVED at https://nope.example/"
    )
    assert kind == "network" and "DNS" in text and "ERR_NAME_NOT_RESOLVED" in text
    assert describe_navigation_error("something odd") == ("error", "something odd")


class _BlockTenNet(HostGuard):
    """Lets the localhost fixture through but refuses one private address."""

    async def check(self, url: str) -> str | None:
        return "10.0.0.1 is private" if "10.0.0.1" in url else None


async def test_seed_redirects_are_followed_hop_by_hop_through_the_guard() -> None:
    from aiohttp import web
    from aiohttp.test_utils import TestServer

    from crawler.browser.seed import SeedError, resolve_seed

    app = web.Application()
    seen: list[str] = []

    async def handler(request: web.Request) -> web.StreamResponse:
        seen.append(f"{request.method} {request.path}")
        if request.path == "/old":
            raise web.HTTPMovedPermanently("/middle")
        if request.path == "/middle":
            raise web.HTTPFound("/new")
        if request.path == "/loop":
            raise web.HTTPFound("/loop")
        if request.path == "/inside":
            raise web.HTTPFound("http://10.0.0.1/admin")
        if request.path == "/nohead" and request.method == "HEAD":
            raise web.HTTPMethodNotAllowed("HEAD", ["GET"])
        if request.path == "/nohead":
            raise web.HTTPFound("/new")
        return web.Response(text="<a href='/x'>x</a>", content_type="text/html")

    app.router.add_route("*", "/{tail:.*}", handler)
    server = TestServer(app)
    await server.start_server()
    base = f"http://127.0.0.1:{server.port}"
    settings, guard = Settings(), _BlockTenNet()
    try:
        seed = await resolve_seed(f"{base}/old", guard, settings)
        assert (seed.url, seed.redirected) == (f"{base}/new", True)
        assert seed.content_type and "text/html" in seed.content_type
        assert "GET /new" not in seen  # header-only: no page body before robots

        same = await resolve_seed(f"{base}/new", guard, settings)
        assert (same.url, same.redirected) == (f"{base}/new", False)

        assert (await resolve_seed(f"{base}/loop", guard, settings)).url == f"{base}/loop"
        assert (await resolve_seed(f"{base}/nohead", guard, settings)).url == f"{base}/new"

        with pytest.raises(SeedError, match="will not open"):
            await resolve_seed(f"{base}/inside", guard, settings)
        # unreachable hosts fall back to the typed URL instead of failing
        dead = await resolve_seed("http://127.0.0.1:9/", guard, settings, budget_seconds=2)
        assert dead.url == "http://127.0.0.1:9/" and not dead.redirected
    finally:
        await server.close()
