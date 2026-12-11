"""The HTTP fetcher must refuse loopback/private/link-local targets (SSRF guard).

A crawl seed or a redirect is attacker-controlled input. Without this guard a
public deployment could be pointed at cloud metadata (169.254.169.254) or at
services listening on localhost, and the dashboard would display the response.
"""

from __future__ import annotations

import pytest

from crawler.config import FetchSettings, Settings
from crawler.fetcher import Fetcher
from tests.support import serve_site

PAGE = {"/": "<html><title>internal</title></html>"}


def _settings(*, allow_private: bool) -> Settings:
    settings = Settings()
    settings.fetch.allow_private_hosts = allow_private
    settings.fetch.retries = 0
    return settings


@pytest.mark.asyncio
async def test_blocks_loopback_ip_literal() -> None:
    async with serve_site(PAGE) as base, Fetcher(_settings(allow_private=False)) as fetcher:
        result = await fetcher.fetch(base + "/")

    assert result.status == 0
    assert result.error is not None and "non-public" in result.error


@pytest.mark.asyncio
async def test_blocks_hostname_that_resolves_to_loopback() -> None:
    async with serve_site(PAGE) as base, Fetcher(_settings(allow_private=False)) as fetcher:
        result = await fetcher.fetch(base.replace("127.0.0.1", "localhost") + "/")

    assert result.status == 0
    assert result.error is not None and "non-public" in result.error


@pytest.mark.asyncio
async def test_blocks_cloud_metadata_address() -> None:
    async with Fetcher(_settings(allow_private=False)) as fetcher:
        result = await fetcher.fetch("http://169.254.169.254/latest/meta-data/")

    assert result.status == 0
    assert result.error is not None and "non-public" in result.error


@pytest.mark.asyncio
async def test_allows_private_hosts_when_explicitly_enabled() -> None:
    async with serve_site(PAGE) as base, Fetcher(_settings(allow_private=True)) as fetcher:
        result = await fetcher.fetch(base + "/")

    assert result.error is None
    assert result.status == 200


def test_private_hosts_are_blocked_by_default() -> None:
    assert FetchSettings().allow_private_hosts is False
