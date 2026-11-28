"""Shared async HTTP client: one pool, split timeouts, HTTP/2 when the package is installed."""

from __future__ import annotations

import httpx

from fast_parser.config import AppSettings


def request_timeout(settings: AppSettings, *, read: float | None = None) -> httpx.Timeout:
    return httpx.Timeout(
        connect=settings.http.connect_timeout_seconds,
        read=settings.http.read_timeout_seconds if read is None else read,
        write=settings.http.read_timeout_seconds,
        pool=settings.http.pool_timeout_seconds,
    )


def open_client(settings: AppSettings) -> httpx.AsyncClient:
    http2 = bool(settings.http.http2)
    if http2:
        try:
            import h2  # noqa: F401
        except ImportError:
            http2 = False
    limits = httpx.Limits(
        max_connections=max(settings.http.max_connections, 1),
        max_keepalive_connections=max(settings.http.max_connections, 1),
    )
    return httpx.AsyncClient(
        timeout=request_timeout(settings),
        limits=limits,
        http2=http2,
        follow_redirects=True,
        trust_env=settings.http.trust_env,
        headers={
            "User-Agent": settings.http.user_agent,
            "Accept-Language": settings.http.accept_language,
        },
    )
