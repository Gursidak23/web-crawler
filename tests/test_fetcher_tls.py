"""TLS trust: HTTPS must not depend on the interpreter having a CA store.

The python.org macOS installer ships an OpenSSL whose default CA file does not
exist until "Install Certificates.command" is run, so a plain
``ssl.create_default_context()`` trusts nothing and every HTTPS fetch fails
with CERTIFICATE_VERIFY_FAILED. The fetcher adds certifi's bundle on top of the
system store so crawling works on any install.
"""

from __future__ import annotations

import ssl

import certifi

from crawler.fetcher.fetcher import Fetcher, build_ssl_context


def _subjects(ctx: ssl.SSLContext) -> set[str]:
    return {repr(cert.get("subject")) for cert in ctx.get_ca_certs()}


def test_ssl_context_trusts_certifi_roots() -> None:
    reference = ssl.create_default_context(cafile=certifi.where())
    ctx = build_ssl_context()
    assert ctx.verify_mode == ssl.CERT_REQUIRED
    assert ctx.check_hostname
    assert _subjects(reference) <= _subjects(ctx)


async def test_fetcher_session_uses_the_ssl_context() -> None:
    async with Fetcher() as fetcher:
        connector = fetcher._session.connector  # type: ignore[union-attr]
        ctx = connector._ssl  # type: ignore[union-attr]
        assert isinstance(ctx, ssl.SSLContext)
        assert len(ctx.get_ca_certs()) > 0


async def test_fetcher_reads_the_whole_body_not_just_the_first_chunk() -> None:
    from crawler.config import Settings
    from tests.support import serve_site

    big = "<html><body>" + ("<p>" + "x" * 200 + "</p>") * 2000 + "</body></html>"
    async with serve_site({"/": big}) as base:
        async with Fetcher() as fetcher:
            result = await fetcher.fetch(base + "/")
        assert result.body is not None
        assert len(result.body) == len(big.encode())
        assert result.body.endswith(b"</html>")

        capped = Settings()
        capped.fetch.max_page_bytes = 100_000
        async with Fetcher(capped) as fetcher:
            result = await fetcher.fetch(base + "/")
        assert result.body is not None and len(result.body) == 100_000
