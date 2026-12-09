"""A headless Chromium page that the Live Spider Explorer drives and streams.

* One Chromium process is shared (``BrowserPool``); each explorer session gets
  its own isolated browser context and page (``BrowserSession``).
* Frames come from the Chrome DevTools screencast, which pushes a JPEG only
  when the page repaints. Each frame carries the scroll offset it was painted
  at, so the dashboard can place the spider in page coordinates exactly.
* Every request the page makes goes through :class:`~.guard.HostGuard`.
* The page is only ever read: the inspection script measures links and reads
  metadata; the only interaction is scrolling and navigating, as a reader would.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from ..config import Settings
from ..logging_setup import get_logger
from .guard import HostGuard

if TYPE_CHECKING:
    from playwright.async_api import Browser, BrowserContext, CDPSession, Page, Playwright, Route

log = get_logger(__name__)

FrameHandler = Callable[[bytes, dict[str, Any]], None]


class BrowserUnavailable(RuntimeError):
    """Playwright or a Chromium build is missing / failed to start."""


# Runs inside the target page. Read-only: it measures and reads, never writes.
INSPECT_JS = r"""
({ extract, max }) => {
  const vw = window.innerWidth, vh = window.innerHeight;
  const sx = window.scrollX, sy = window.scrollY;
  const pinMemo = new Map();
  const pinnedOf = (el) => {
    const chain = [];
    let found = false;
    for (let n = el; n && n.nodeType === 1 && n !== document.body; n = n.parentElement) {
      if (pinMemo.has(n)) { found = pinMemo.get(n); break; }
      chain.push(n);
      const p = getComputedStyle(n).position;
      if (p === "fixed" || p === "sticky") { found = true; break; }
    }
    for (const n of chain) pinMemo.set(n, found);
    return found;
  };
  const links = [];
  let anchors = 0;
  for (const a of document.querySelectorAll("a[href]")) {
    if (links.length >= max) break;
    const href = a.href;
    if (!href || !/^https?:/i.test(href)) continue;
    anchors++;
    const rects = a.getClientRects();
    if (!rects.length) continue;
    let r = rects[0];
    for (const q of rects) if (q.width * q.height > r.width * r.height) r = q;
    if (r.width < 3 || r.height < 3) continue;
    const st = getComputedStyle(a);
    if (st.visibility === "hidden" || st.opacity === "0") continue;
    const pinned = pinnedOf(a);
    let onTop = null;
    if (r.bottom > 0 && r.top < vh && r.right > 0 && r.left < vw) {
      const cx = Math.min(Math.max(r.left + r.width / 2, 1), vw - 1);
      const cy = Math.min(Math.max(r.top + r.height / 2, 1), vh - 1);
      const hit = document.elementFromPoint(cx, cy);
      onTop = !!hit && (hit === a || a.contains(hit));
    }
    links.push({
      href,
      text: (a.innerText || a.getAttribute("aria-label") || a.title || "")
        .replace(/\s+/g, " ").trim().slice(0, 80),
      x: Math.round(r.left + (pinned ? 0 : sx)),
      y: Math.round(r.top + (pinned ? 0 : sy)),
      w: Math.round(r.width),
      h: Math.round(r.height),
      pinned,
      on_top: onTop,
    });
  }
  const out = {
    url: location.href, title: document.title, sx, sy, vw, vh,
    dh: Math.max(
      document.documentElement.scrollHeight,
      document.body ? document.body.scrollHeight : 0,
    ),
    links, anchors,
  };
  if (extract) {
    const meta = (sel) => {
      const v = document.querySelector(sel)?.getAttribute("content");
      return v ? v.trim().slice(0, 400) : null;
    };
    const clean = (s, n) => (s || "").replace(/\s+/g, " ").trim().slice(0, n);
    const headings = [];
    for (const h of document.querySelectorAll("h1, h2, h3")) {
      const text = clean(h.innerText, 120);
      if (text) headings.push({ level: Number(h.tagName[1]), text });
      if (headings.length >= 14) break;
    }
    const structured = new Set();
    for (const s of document.querySelectorAll('script[type="application/ld+json"]')) {
      try {
        const j = JSON.parse(s.textContent);
        const items = Array.isArray(j) ? j : (j["@graph"] || [j]);
        for (const it of items) {
          if (it && it["@type"]) structured.add([].concat(it["@type"]).join("/"));
        }
      } catch (e) { /* malformed JSON-LD: ignore */ }
    }
    const images = [...document.images].filter((i) => i.naturalWidth > 1 && i.naturalHeight > 1);
    const body = document.body ? document.body.innerText : "";
    let excerpt = null;
    for (const p of document.querySelectorAll("main p, article p, #content p, p")) {
      const t = clean(p.innerText, 320);
      if (t.length > 60) { excerpt = t; break; }
    }
    out.extract = {
      description: meta('meta[name="description"]') || meta('meta[property="og:description"]'),
      og_title: meta('meta[property="og:title"]'),
      og_type: meta('meta[property="og:type"]'),
      canonical: document.querySelector('link[rel="canonical"]')?.href || null,
      lang: document.documentElement.lang || null,
      headings,
      images: images.length,
      image_alts: images.map((i) => clean(i.alt, 80)).filter(Boolean).slice(0, 5),
      structured: [...structured].slice(0, 10),
      words: body.split(/\s+/).filter(Boolean).length,
      excerpt,
    };
  }
  return out;
}
"""


class BrowserPool:
    """Lazily launched Chromium shared by all explorer sessions."""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self._pw: Playwright | None = None
        self._browser: Browser | None = None
        self._lock = asyncio.Lock()
        self.user_agent: str | None = None

    async def browser(self) -> Browser:
        async with self._lock:
            if self._browser is not None and self._browser.is_connected():
                return self._browser
            try:
                from playwright.async_api import async_playwright
            except ImportError as exc:
                raise BrowserUnavailable(
                    "Playwright is not installed. Install the browser extra "
                    "(pip install -e '.[browser]') and run `playwright install chromium`."
                ) from exc
            self._pw = await async_playwright().start()
            try:
                self._browser = await self._pw.chromium.launch(
                    headless=True,
                    executable_path=self.settings.browser.executable_path or None,
                    args=["--mute-audio", "--disable-dev-shm-usage"],
                )
            except Exception as exc:
                await self._pw.stop()
                self._pw = None
                first = str(exc).strip().splitlines()[0] if str(exc).strip() else repr(exc)
                raise BrowserUnavailable(
                    f"Could not start Chromium ({first}). Run `playwright install chromium` "
                    "or set CRAWLER_BROWSER__EXECUTABLE_PATH to a Chromium-based browser."
                ) from exc
            # Identify honestly: the stock browser UA plus the crawler's token.
            probe = await self._browser.new_page()
            base_ua = await probe.evaluate("navigator.userAgent")
            await probe.close()
            self.user_agent = f"{base_ua} {self.settings.fetch.user_agent}"
            log.info("explorer_browser_started", version=self._browser.version)
            return self._browser

    async def close(self) -> None:
        async with self._lock:
            if self._browser is not None:
                with contextlib.suppress(Exception):
                    await self._browser.close()
            if self._pw is not None:
                with contextlib.suppress(Exception):
                    await self._pw.stop()
            self._browser = None
            self._pw = None


class BrowserSession:
    def __init__(
        self,
        settings: Settings,
        guard: HostGuard,
        on_frame: FrameHandler,
        on_blocked: Callable[[str, str], None] | None = None,
    ) -> None:
        self.settings = settings
        self.guard = guard
        self.on_frame = on_frame
        self.on_blocked = on_blocked
        self.context: BrowserContext | None = None
        self.page: Page | None = None
        self.cdp: CDPSession | None = None
        self.width = settings.browser.viewport_width
        self.height = settings.browser.viewport_height
        self._tasks: set[asyncio.Task[Any]] = set()
        self._closed = False

    # -- lifecycle -------------------------------------------------------------
    async def open(
        self, pool: BrowserPool, width: int | None = None, height: int | None = None
    ) -> None:
        browser = await pool.browser()
        self.width = width or self.width
        self.height = height or self.height
        self.context = await browser.new_context(
            viewport={"width": self.width, "height": self.height},
            device_scale_factor=1,
            user_agent=pool.user_agent,
            service_workers="block",
            accept_downloads=False,
            locale="en-US",
        )
        await self.context.route("**/*", self._route)
        self.page = await self.context.new_page()
        self.page.set_default_navigation_timeout(
            self.settings.browser.navigation_timeout_seconds * 1000
        )
        self.page.set_default_timeout(10_000)
        # No pop-ups, no blocking dialogs: close/dismiss them immediately.
        self.page.on("popup", lambda p: self._spawn(p.close()))
        self.page.on("dialog", lambda d: self._spawn(d.dismiss()))
        self.cdp = await self.context.new_cdp_session(self.page)
        self.cdp.on("Page.screencastFrame", self._on_screencast_frame)
        await self._start_screencast()

    async def close(self) -> None:
        self._closed = True
        if self.cdp is not None:
            with contextlib.suppress(Exception):
                await self.cdp.send("Page.stopScreencast")
        if self.context is not None:
            with contextlib.suppress(Exception):
                await self.context.close()
        for task in list(self._tasks):
            task.cancel()

    def _spawn(self, coro: Any) -> None:
        task = asyncio.ensure_future(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    # -- network guard ---------------------------------------------------------
    async def _route(self, route: Route) -> None:
        request = route.request
        try:
            reason = await self.guard.check(request.url)
            if reason:
                if self.on_blocked is not None and request.is_navigation_request():
                    self.on_blocked(request.url, reason)
                await route.abort("blockedbyclient")
            else:
                await route.continue_()
        except Exception:  # noqa: BLE001 - page/context closed mid-request
            pass

    # -- screencast ------------------------------------------------------------
    async def _start_screencast(self) -> None:
        assert self.cdp is not None
        await self.cdp.send(
            "Page.startScreencast",
            {
                "format": "jpeg",
                "quality": self.settings.browser.jpeg_quality,
                "maxWidth": self.width,
                "maxHeight": self.height,
                "everyNthFrame": 1,
            },
        )

    def _on_screencast_frame(self, params: dict[str, Any]) -> None:
        if self._closed or self.cdp is None:
            return
        self._spawn(self.cdp.send("Page.screencastFrameAck", {"sessionId": params["sessionId"]}))
        md = params.get("metadata") or {}
        try:
            data = base64.b64decode(params["data"])
        except Exception:  # noqa: BLE001
            return
        self.on_frame(
            data,
            {
                "sx": md.get("scrollOffsetX", 0.0),
                "sy": md.get("scrollOffsetY", 0.0),
                "w": md.get("deviceWidth", self.width),
                "h": md.get("deviceHeight", self.height),
                "top": md.get("offsetTop", 0.0),
                "ts": md.get("timestamp"),
            },
        )

    # -- actions ---------------------------------------------------------------
    async def navigate(self, url: str) -> dict[str, Any]:
        """Load ``url``; returns status/final URL/title, or an ``error``."""
        assert self.page is not None
        from playwright.async_api import Error as PlaywrightError

        try:
            response = await self.page.goto(url, wait_until="domcontentloaded")
        except PlaywrightError as exc:
            kind, message = describe_navigation_error(_first_line(exc))
            return {"url": url, "status": None, "title": None, "error": message, "kind": kind}
        with contextlib.suppress(PlaywrightError):
            await self.page.wait_for_load_state("load", timeout=6_000)
        await self._settle()
        return {
            "url": self.page.url,
            "status": response.status if response is not None else None,
            "title": await self._title(),
            "error": None,
        }

    async def back(self) -> dict[str, Any] | None:
        assert self.page is not None
        from playwright.async_api import Error as PlaywrightError

        try:
            response = await self.page.go_back(wait_until="domcontentloaded")
        except PlaywrightError as exc:
            return {"url": self.page.url, "status": None, "title": None, "error": _first_line(exc)}
        if response is None and self.page.url == "about:blank":
            return None
        await self._settle()
        return {
            "url": self.page.url,
            "status": response.status if response is not None else None,
            "title": await self._title(),
            "error": None,
        }

    async def _title(self) -> str | None:
        assert self.page is not None
        try:
            return await self.page.title()
        except Exception:  # noqa: BLE001
            return None

    async def _settle(self) -> None:
        """Give web fonts and late layout a moment so measured boxes stay put."""
        assert self.page is not None
        with contextlib.suppress(Exception):
            await asyncio.wait_for(
                self.page.evaluate("document.fonts ? document.fonts.ready.then(() => 1) : 1"),
                timeout=2.0,
            )
        await asyncio.sleep(0.15)

    async def inspect(self, *, extract: bool = False, max_links: int = 3000) -> dict[str, Any]:
        assert self.page is not None
        result: dict[str, Any] = await self.page.evaluate(
            INSPECT_JS, {"extract": extract, "max": max_links}
        )
        return result

    async def scroll_to(self, y: float) -> float:
        """Smooth-scroll like a reader would, and wait until the page is still."""
        assert self.page is not None
        await self.page.evaluate(
            "(y) => window.scrollTo({ top: y, behavior: 'smooth' })", max(0.0, y)
        )
        last, stable = -1.0, 0
        for _ in range(30):
            await asyncio.sleep(0.1)
            now = float(await self.page.evaluate("window.scrollY"))
            stable = stable + 1 if abs(now - last) < 0.5 else 0
            last = now
            if stable >= 2:
                break
        return last

    async def set_viewport(self, width: int, height: int) -> None:
        assert self.page is not None and self.cdp is not None
        self.width, self.height = width, height
        await self.page.set_viewport_size({"width": width, "height": height})
        with contextlib.suppress(Exception):
            await self.cdp.send("Page.stopScreencast")
        await self._start_screencast()
        await self._settle()

    @property
    def url(self) -> str | None:
        return self.page.url if self.page is not None else None


# Chromium network error codes a reader can act on, in plain words.
_NET_ERRORS = {
    "ERR_NAME_NOT_RESOLVED": "The site's domain name could not be found (DNS lookup failed).",
    "ERR_NAME_RESOLUTION_FAILED": "The site's domain name could not be found (DNS lookup failed).",
    "ERR_CONNECTION_REFUSED": "The server refused the connection.",
    "ERR_CONNECTION_RESET": "The server reset the connection.",
    "ERR_CONNECTION_CLOSED": "The server closed the connection without a response.",
    "ERR_CONNECTION_TIMED_OUT": "The server did not answer in time.",
    "ERR_TIMED_OUT": "The server did not answer in time.",
    "ERR_ADDRESS_UNREACHABLE": "The server's address is unreachable.",
    "ERR_INTERNET_DISCONNECTED": "The server has no internet connection.",
    "ERR_CERT_": "The site's TLS certificate is not trusted.",
    "ERR_SSL_": "A secure (TLS) connection to the site could not be made.",
    "ERR_TOO_MANY_REDIRECTS": "The site redirects in a loop.",
    "ERR_BLOCKED_BY_CLIENT": "The explorer's address guard refused this request.",
    "ERR_ABORTED": "The page load was aborted.",
    "ERR_INVALID_RESPONSE": "The server sent a response the browser could not read.",
    "ERR_EMPTY_RESPONSE": "The server sent an empty response.",
    "ERR_HTTP2_PROTOCOL_ERROR": "The server broke the HTTP/2 protocol.",
}


def describe_navigation_error(raw: str) -> tuple[str, str]:
    """Classify a Playwright navigation error: ``(kind, readable message)``.

    ``kind`` is ``download`` when the URL is a file the browser saves instead of
    displaying (PDF, archive, binary), ``timeout``, ``network`` or ``error``.
    """
    if "Download is starting" in raw:
        return (
            "download",
            "This URL is a file (for example a PDF or an archive) that a browser "
            "downloads instead of displaying, so there is no page to walk on.",
        )
    if "Timeout" in raw and "exceeded" in raw:
        return "timeout", "The page took too long to load."
    for code, text in _NET_ERRORS.items():
        if f"net::{code}" in raw:
            name = raw.split("net::", 1)[1].split()[0]
            return "network", f"{text} ({name})"
    return "error", raw


def _first_line(exc: BaseException) -> str:
    text = str(exc).strip()
    return (text.splitlines()[0] if text else repr(exc))[:300]
