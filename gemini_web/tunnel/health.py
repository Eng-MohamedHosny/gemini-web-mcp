"""Async health-check helpers for local and public tunnel endpoints."""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

import httpx


@dataclass
class HealthCheckResult:
    ok: bool
    url: str
    status_code: int | None
    latency_ms: int
    payload: dict[str, Any] | None
    error: str | None


async def check_health(url: str, *, timeout: float = 10.0) -> HealthCheckResult:
    """GET `<url.rstrip('/')>/health` and verify HTTP 200 with JSON `{"ok": true}`."""
    base = url.strip().rstrip("/")
    parsed = urlsplit(base)
    health_url = f"{base}/health" if base else "/health"
    if parsed.scheme.lower() not in {"http", "https"} or not parsed.netloc:
        return HealthCheckResult(
            ok=False,
            url=health_url,
            status_code=None,
            latency_ms=0,
            payload=None,
            error=f"Invalid health check URL: {url!r}",
        )

    started = time.monotonic()
    try:
        async with httpx.AsyncClient(timeout=timeout, follow_redirects=False) as client:
            response = await client.get(health_url)
    except (httpx.HTTPError, OSError) as exc:
        latency_ms = int((time.monotonic() - started) * 1000)
        return HealthCheckResult(
            ok=False,
            url=health_url,
            status_code=None,
            latency_ms=latency_ms,
            payload=None,
            error=f"{type(exc).__name__}: {exc}",
        )

    latency_ms = int((time.monotonic() - started) * 1000)
    status_code = response.status_code

    payload: dict[str, Any] | None = None
    json_error: str | None = None
    try:
        decoded = response.json()
        if isinstance(decoded, dict):
            payload = decoded
        else:
            json_error = f"Expected JSON object, got {type(decoded).__name__}"
    except ValueError as exc:
        json_error = f"Invalid JSON response: {exc}"

    if status_code != 200:
        return HealthCheckResult(
            ok=False,
            url=health_url,
            status_code=status_code,
            latency_ms=latency_ms,
            payload=payload,
            error=f"Unexpected HTTP status {status_code}",
        )

    if json_error is not None:
        return HealthCheckResult(
            ok=False,
            url=health_url,
            status_code=status_code,
            latency_ms=latency_ms,
            payload=None,
            error=json_error,
        )

    if payload is None or payload.get("ok") is not True:
        return HealthCheckResult(
            ok=False,
            url=health_url,
            status_code=status_code,
            latency_ms=latency_ms,
            payload=payload,
            error="Health payload did not contain ok=true",
        )

    return HealthCheckResult(
        ok=True,
        url=health_url,
        status_code=status_code,
        latency_ms=latency_ms,
        payload=payload,
        error=None,
    )


async def check_local_health(port: int, *, timeout: float = 5.0) -> HealthCheckResult:
    """Check health of a local server bound to `127.0.0.1:<port>`."""
    if isinstance(port, bool) or not isinstance(port, int) or not (1 <= port <= 65535):
        raise ValueError(f"Invalid TCP port: {port!r}")
    return await check_health(f"http://127.0.0.1:{port}", timeout=timeout)


async def check_public_health(
    public_url: str, *, timeout: float = 10.0
) -> HealthCheckResult:
    """Check health of a public tunnel endpoint, strictly requiring `https://`."""
    cleaned = public_url.strip()
    parsed = urlsplit(cleaned)
    if parsed.scheme.lower() != "https" or not parsed.netloc:
        base = cleaned.rstrip("/")
        health_url = f"{base}/health" if base else "/health"
        return HealthCheckResult(
            ok=False,
            url=health_url,
            status_code=None,
            latency_ms=0,
            payload=None,
            error="public_url must use https:// scheme",
        )
    return await check_health(cleaned, timeout=timeout)
