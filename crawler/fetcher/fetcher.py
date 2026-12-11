"""Async HTTP downloader built on aiohttp.

Provides timeouts, a global connection cap, a streaming body-size limit, and
bounded retries with exponential backoff. Politeness (robots + rate limiting) is
layered on top in Phase 2 - the fetcher itself just moves bytes.
"""

from __future__ import annotations

import asyncio
import ipaddress
import ssl
import time
from collections.abc import Sequence
from functools import lru_cache
from types import TracebackType

import aiohttp
import certifi
from aiohttp.abc import ResolveResult
from aiohttp.tracing import Trace

from .. import metrics
from ..browser.guard import non_public_address
from ..config import Settings, get_settings
from ..logging_setup import get_logger
from ..models import FetchResult

log = get_logger(__name__)


class BlockedAddressError(aiohttp.ClientConnectionError):
    """Raised instead of connecting to a non-public address."""


class PublicOnlyConnector(aiohttp.TCPConnector):
    """A connector that refuses loopback, private, link-local and similar targets.

    The check runs on the addresses aiohttp is about to connect to, after DNS
    resolution, so it also covers IP-literal URLs, every redirect hop, and
    hostnames that resolve (or re-resolve) to an internal address.
    """

    async def _resolve_host(
        self, host: str, port: int, traces: Sequence[Trace] | None = None
    ) -> list[ResolveResult]:
        results = await super()._resolve_host(host, port, traces=traces)
        for result in results:
            ip = ipaddress.ip_address(str(result["host"]).split("%", 1)[0])
            if non_public_address(ip):
                raise BlockedAddressError(
                    f"refusing to connect to {host}: non-public address {ip}"
                )
        return results


@lru_cache(maxsize=1)
def build_ssl_context() -> ssl.SSLContext:
    """System trust store plus certifi's Mozilla bundle.

    Some Python builds (notably the python.org macOS installer) ship an OpenSSL
    whose default CA file is missing, which makes every HTTPS fetch fail with
    CERTIFICATE_VERIFY_FAILED. Loading certifi on top keeps verification on
    while still honouring system/corporate CAs (and SSL_CERT_FILE/SSL_CERT_DIR).
    """
    ctx = ssl.create_default_context()
    ctx.load_verify_locations(cafile=certifi.where())
    return ctx


class Fetcher:
    def __init__(
        self,
        settings: Settings | None = None,
        session: aiohttp.ClientSession | None = None,
    ) -> None:
        self.settings = settings or get_settings()
        self._session = session
        self._owns_session = session is None

    async def __aenter__(self) -> Fetcher:
        if self._session is None:
            timeout = aiohttp.ClientTimeout(
                total=self.settings.fetch.timeout_seconds,
                connect=self.settings.fetch.connect_timeout_seconds,
            )
            connector_cls = (
                aiohttp.TCPConnector
                if self.settings.fetch.allow_private_hosts
                else PublicOnlyConnector
            )
            connector = connector_cls(
                limit=self.settings.fetch.concurrency,
                ttl_dns_cache=self.settings.politeness.dns_cache_ttl_seconds,
                ssl=build_ssl_context(),
            )
            self._session = aiohttp.ClientSession(
                timeout=timeout,
                connector=connector,
                headers={"User-Agent": self.settings.fetch.user_agent},
            )
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        await self.close()

    async def close(self) -> None:
        if self._owns_session and self._session is not None:
            await self._session.close()
            self._session = None

    @property
    def session(self) -> aiohttp.ClientSession:
        if self._session is None:
            raise RuntimeError("Fetcher must be used as an async context manager")
        return self._session

    async def fetch(self, url: str, *, headers: dict[str, str] | None = None) -> FetchResult:
        retries = self.settings.fetch.retries
        last_error: str | None = None
        last_elapsed = 0.0
        for attempt in range(retries + 1):
            result = await self._fetch_once(url, headers=headers)
            if result.error is None:
                result.attempts = attempt + 1
                return result
            last_error = result.error
            last_elapsed = result.elapsed
            if attempt < retries:
                await asyncio.sleep(min(2**attempt * 0.25, 5.0))
        return FetchResult(
            url=url,
            final_url=url,
            status=0,
            headers={},
            body=b"",
            content_type=None,
            elapsed=last_elapsed,
            error=last_error,
            attempts=retries + 1,
        )

    async def _fetch_once(self, url: str, *, headers: dict[str, str] | None) -> FetchResult:
        max_bytes = self.settings.fetch.max_page_bytes
        start = time.perf_counter()
        metrics.ACTIVE_FETCHES.inc()
        try:
            async with self.session.get(url, headers=headers, allow_redirects=True) as resp:
                # Stream until EOF or the size cap. (A single ``read(n)`` returns
                # as soon as *some* data is buffered, which silently truncated
                # any page larger than one network chunk.)
                chunks: list[bytes] = []
                received = 0
                async for chunk in resp.content.iter_chunked(64 * 1024):
                    chunks.append(chunk)
                    received += len(chunk)
                    if received > max_bytes:
                        break
                body = b"".join(chunks)
                if len(body) > max_bytes:
                    body = body[:max_bytes]
                elapsed = time.perf_counter() - start
                metrics.FETCH_LATENCY.observe(elapsed)
                metrics.BYTES_DOWNLOADED.inc(len(body))
                metrics.PAGES_FETCHED.labels(
                    status=metrics.status_class(resp.status), outcome="ok"
                ).inc()
                return FetchResult(
                    url=url,
                    final_url=str(resp.url),
                    status=resp.status,
                    headers=dict(resp.headers),
                    body=body,
                    content_type=resp.headers.get("Content-Type"),
                    elapsed=elapsed,
                )
        except (aiohttp.ClientError, TimeoutError) as exc:
            elapsed = time.perf_counter() - start
            metrics.FETCH_LATENCY.observe(elapsed)
            metrics.PAGES_FETCHED.labels(status="error", outcome="error").inc()
            log.warning("fetch_failed", url=url, error=repr(exc))
            return FetchResult(
                url=url,
                final_url=url,
                status=0,
                headers={},
                body=b"",
                content_type=None,
                elapsed=elapsed,
                error=repr(exc),
            )
        finally:
            metrics.ACTIVE_FETCHES.dec()
