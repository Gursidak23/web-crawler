"""HTTP Basic authentication for public deployments.

When ``auth.password`` is set, every HTTP request and WebSocket handshake must
carry matching Basic credentials, except ``/health`` (used by hosting platforms
for liveness checks). Browsers prompt for the credentials once and then send
them automatically, including on the dashboard's fetch and WebSocket calls.
Always serve over HTTPS when enabled: Basic credentials are only encoded.
"""

from __future__ import annotations

import base64
import binascii
import ipaddress
import secrets

from starlette.types import ASGIApp, Receive, Scope, Send

from ..config import Settings

OPEN_PATHS = frozenset({"/health"})


class BasicAuthMiddleware:
    def __init__(self, app: ASGIApp, *, username: str, password: str) -> None:
        self.app = app
        self._username = username.encode()
        self._password = password.encode()

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] not in ("http", "websocket") or scope["path"] in OPEN_PATHS:
            await self.app(scope, receive, send)
            return
        if self._authorized(scope):
            await self.app(scope, receive, send)
            return
        if scope["type"] == "websocket":
            # Refuse the handshake before the endpoint ever runs.
            await send({"type": "websocket.close", "code": 1008})
            return
        await send(
            {
                "type": "http.response.start",
                "status": 401,
                "headers": [
                    (b"www-authenticate", b'Basic realm="crawler", charset="UTF-8"'),
                    (b"content-type", b"text/plain; charset=utf-8"),
                ],
            }
        )
        await send({"type": "http.response.body", "body": b"Authentication required"})

    def _authorized(self, scope: Scope) -> bool:
        header = dict(scope.get("headers") or []).get(b"authorization", b"")
        scheme, _, encoded = header.partition(b" ")
        if scheme.lower() != b"basic":
            return False
        try:
            user, sep, password = base64.b64decode(encoded, validate=True).partition(b":")
        except (binascii.Error, ValueError):
            return False
        # Evaluate both comparisons so timing doesn't reveal which part was wrong.
        user_ok = secrets.compare_digest(user, self._username)
        password_ok = secrets.compare_digest(password, self._password)
        return bool(sep) and user_ok and password_ok


def _is_loopback(host: str) -> bool:
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def ensure_safe_bind(host: str, settings: Settings) -> None:
    """Refuse to listen beyond loopback with authentication switched off."""
    if _is_loopback(host) or settings.auth.password:
        return
    raise SystemExit(
        f"Refusing to listen on {host} without authentication. Set "
        "CRAWLER_AUTH__PASSWORD (and optionally CRAWLER_AUTH__USERNAME), "
        "or bind to 127.0.0.1 for local use."
    )
