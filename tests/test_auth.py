"""HTTP Basic auth for the API, dashboard and WebSockets of a public deployment."""

from __future__ import annotations

import base64

import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from crawler.api.app import create_app
from crawler.api.auth import ensure_safe_bind
from crawler.config import get_settings

PASSWORD = "s3cret-pass"


def _basic(user: str, password: str) -> dict[str, str]:
    token = base64.b64encode(f"{user}:{password}".encode()).decode()
    return {"Authorization": f"Basic {token}"}


@pytest.fixture
def protected_client(monkeypatch: pytest.MonkeyPatch) -> TestClient:
    monkeypatch.setenv("CRAWLER_AUTH__PASSWORD", PASSWORD)
    get_settings.cache_clear()
    return TestClient(create_app())


def test_no_password_configured_keeps_local_dev_open() -> None:
    client = TestClient(create_app())
    assert client.get("/metrics").status_code == 200


def test_rejects_requests_without_credentials(protected_client: TestClient) -> None:
    resp = protected_client.get("/metrics")
    assert resp.status_code == 401
    assert resp.headers["WWW-Authenticate"].startswith("Basic")


def test_rejects_starting_a_crawl_without_credentials(protected_client: TestClient) -> None:
    resp = protected_client.post("/api/v1/crawls", json={"seeds": ["https://example.com"]})
    assert resp.status_code == 401


def test_rejects_wrong_password(protected_client: TestClient) -> None:
    assert protected_client.get("/metrics", headers=_basic("admin", "nope")).status_code == 401


def test_accepts_correct_credentials(protected_client: TestClient) -> None:
    assert protected_client.get("/metrics", headers=_basic("admin", PASSWORD)).status_code == 200


def test_dashboard_requires_credentials(protected_client: TestClient) -> None:
    assert protected_client.get("/").status_code == 401


def test_health_stays_open_for_platform_checks(protected_client: TestClient) -> None:
    assert protected_client.get("/health").status_code == 200


def test_websocket_rejected_without_credentials(protected_client: TestClient) -> None:
    with (
        pytest.raises(WebSocketDisconnect) as excinfo,
        protected_client.websocket_connect("/api/v1/explorer/sessions/x/ws"),
    ):
        pass
    # 4404 would mean the handler ran ("session not found"): it must not.
    assert excinfo.value.code == 1008


def test_refuses_public_bind_without_password() -> None:
    settings = get_settings()
    with pytest.raises(SystemExit):
        ensure_safe_bind("0.0.0.0", settings)


def test_allows_public_bind_with_password(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CRAWLER_AUTH__PASSWORD", PASSWORD)
    get_settings.cache_clear()
    ensure_safe_bind("0.0.0.0", get_settings())


def test_allows_loopback_bind_without_password() -> None:
    ensure_safe_bind("127.0.0.1", get_settings())
