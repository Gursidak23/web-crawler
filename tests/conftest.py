"""Pytest configuration: auto-skip ``integration`` tests when Docker is absent."""

from __future__ import annotations

from collections.abc import Iterator

import pytest


def _docker_available() -> bool:
    try:
        import docker
    except Exception:
        return False
    try:
        client = docker.from_env()
        client.ping()
        return True
    except Exception:
        return False


DOCKER_AVAILABLE = _docker_available()


def pytest_collection_modifyitems(
    config: pytest.Config, items: list[pytest.Item]
) -> None:
    if DOCKER_AVAILABLE:
        return
    skip_marker = pytest.mark.skip(reason="Docker not available; skipping integration tests")
    for item in items:
        if "integration" in item.keywords:
            item.add_marker(skip_marker)


@pytest.fixture(autouse=True)
def _allow_local_fixture_sites(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Tests crawl in-process sites on 127.0.0.1, which the SSRF guard blocks by
    default. Allow private hosts here; test_fetcher_ssrf.py turns it back off."""
    from crawler.config import get_settings

    monkeypatch.setenv("CRAWLER_FETCH__ALLOW_PRIVATE_HOSTS", "true")
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()
