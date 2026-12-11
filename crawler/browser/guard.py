"""SSRF guard for the controlled browser.

The Live Spider Explorer opens user-supplied URLs in a real browser running on
the server, so every request that browser makes (navigations *and* sub-resources
such as images or XHR) is checked here first. Anything that resolves to a
loopback, private, link-local, multicast or otherwise non-public address is
refused unless ``browser.allow_private_hosts`` is switched on for a trusted
local test site.

DNS answers are cached briefly. A hostname could in principle re-resolve
differently between this check and the browser's own lookup (DNS rebinding);
the short TTL keeps that window small, and the guard is one layer, not the
only one: run the API somewhere without sensitive internal services in reach.
"""

from __future__ import annotations

import asyncio
import ipaddress
import socket
import time
from urllib.parse import urlsplit

# Schemes that never touch the network from the browser's point of view.
_LOCAL_SCHEMES = {"data", "blob", "about"}
_NETWORK_SCHEMES = {"http", "https", "ws", "wss"}


def non_public_address(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return not ip.is_global or ip.is_multicast


class HostGuard:
    def __init__(self, *, allow_private: bool = False, ttl_seconds: float = 60.0) -> None:
        self.allow_private = allow_private
        self.ttl = ttl_seconds
        self._cache: dict[str, tuple[float, str | None]] = {}

    async def check(self, url: str) -> str | None:
        """Return why ``url`` must not be loaded, or ``None`` if it may."""
        parts = urlsplit(url)
        scheme = parts.scheme.lower()
        if scheme in _LOCAL_SCHEMES:
            return None
        if scheme not in _NETWORK_SCHEMES:
            return f"the {scheme or 'empty'} scheme is not allowed"
        host = (parts.hostname or "").lower().rstrip(".")
        if not host:
            return "the URL has no host"
        if self.allow_private:
            return None
        now = time.monotonic()
        cached = self._cache.get(host)
        if cached is not None and cached[0] > now:
            return cached[1]
        reason = await self._classify(host)
        if len(self._cache) > 4096:
            self._cache.clear()
        self._cache[host] = (now + self.ttl, reason)
        return reason

    async def _classify(self, host: str) -> str | None:
        if host == "localhost" or host.endswith(".localhost"):
            return f"{host} is a local address"
        try:
            ips = {ipaddress.ip_address(host)}
        except ValueError:
            try:
                infos = await asyncio.get_running_loop().getaddrinfo(
                    host, None, type=socket.SOCK_STREAM
                )
            except (socket.gaierror, UnicodeError):
                # Unresolvable: the browser's own lookup fails the same way.
                return None
            ips = {ipaddress.ip_address(str(info[4][0]).split("%", 1)[0]) for info in infos}
        for ip in ips:
            if non_public_address(ip):
                return f"{host} resolves to a non-public address ({ip})"
        return None
