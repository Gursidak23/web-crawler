"""Turn whatever a person types into the URL an explorer crawl should start from.

People type ``example.com``, ``http://github.com`` or a short link. The crawl's
domain scope comes from its seed, so a seed that redirects elsewhere
(``twitter.com`` -> ``x.com``, ``example.com`` -> ``www.example.com``) would
otherwise strand the crawl on one page and re-discover the redirect target as a
"new" URL. :func:`resolve_seed` follows the redirects itself, one hop at a time,
checking every hop with the :class:`HostGuard`, and only issues ``HEAD``
requests (falling back to a ``GET`` whose body is never read) so no page
content is retrieved before the crawler has checked robots.txt.
"""

from __future__ import annotations

import contextlib
from dataclasses import dataclass
from urllib.parse import urljoin, urlsplit

import aiohttp

from ..config import Settings
from ..fetcher.fetcher import build_ssl_context
from ..url_utils import normalize_url
from .guard import HostGuard

MAX_HOPS = 6
_REDIRECTS = {301, 302, 303, 307, 308}


class SeedError(ValueError):
    """The input can't be used as a start URL; the message says why."""


@dataclass
class Seed:
    url: str
    requested: str
    redirected: bool = False
    status: int | None = None
    content_type: str | None = None


def coerce_url(raw: str) -> str:
    """Accept ``example.com/path`` as well as full URLs; refuse other schemes."""
    text = (raw or "").strip()
    if not text:
        raise SeedError("Enter a URL to explore.")
    if text.startswith("//"):
        text = "https:" + text
    scheme = urlsplit(text).scheme.lower() if "://" in text else ""
    if not scheme:
        text = "https://" + text
    elif scheme not in ("http", "https"):
        raise SeedError(f"Only http(s) pages can be explored, not {scheme}: URLs.")
    url = normalize_url(text)
    host = (urlsplit(url).hostname or "") if url else ""
    single_label = "." not in host.strip(".") and ":" not in host
    if url is None or not host or (single_label and host != "localhost"):
        raise SeedError(
            f"“{raw.strip()[:80]}” is not a web address, e.g. en.wikipedia.org/wiki/Spider"
        )
    return url


async def resolve_seed(
    url: str,
    guard: HostGuard,
    settings: Settings,
    *,
    budget_seconds: float = 8.0,
) -> Seed:
    """Follow ``url``'s redirects (guarded, header-only). Never raises on
    network trouble: the crawler and browser report that properly later."""
    seed = Seed(url=url, requested=url)
    headers = {"User-Agent": settings.fetch.user_agent, "Accept": "text/html,*/*;q=0.8"}
    client_timeout = aiohttp.ClientTimeout(total=budget_seconds, sock_connect=budget_seconds / 2)
    connector = aiohttp.TCPConnector(ssl=build_ssl_context(), limit=2)
    current = url
    try:
        async with aiohttp.ClientSession(
            headers=headers, timeout=client_timeout, connector=connector
        ) as session:
            for _hop in range(MAX_HOPS):
                reason = await guard.check(current)
                if reason:
                    if current == url:
                        raise SeedError(f"The explorer will not open this URL: {reason}.")
                    raise SeedError(
                        f"{url} redirects to {current}, which the explorer will not open: {reason}."
                    )
                status, location, ctype = await _probe(session, current)
                seed.status, seed.content_type = status, ctype
                if status in _REDIRECTS and location:
                    nxt = normalize_url(urljoin(current, location))
                    if nxt is None or nxt == current:
                        break
                    current = nxt
                    continue
                break
    except SeedError:
        raise
    except (TimeoutError, aiohttp.ClientError, OSError, ValueError):
        pass  # unreachable or odd server: start from what was typed
    if current != url and urlsplit(current).scheme in ("http", "https"):
        seed.url = current
        seed.redirected = True
    return seed


async def _probe(session: aiohttp.ClientSession, url: str) -> tuple[int, str | None, str | None]:
    async with session.head(url, allow_redirects=False) as resp:
        status = resp.status
        location = resp.headers.get("Location")
        ctype = resp.headers.get("Content-Type")
    if status in (400, 403, 405, 501) or (status >= 500 and status != 503):
        # Some servers refuse HEAD; ask with GET but never read the body.
        with contextlib.suppress(aiohttp.ClientPayloadError):
            async with session.get(url, allow_redirects=False) as resp:
                status = resp.status
                location = resp.headers.get("Location")
                ctype = resp.headers.get("Content-Type")
                resp.release()
    return status, location, ctype
