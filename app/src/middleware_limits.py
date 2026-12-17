"""Request body size and rate-limit middleware helpers."""

from __future__ import annotations

import time
from collections import defaultdict, deque
from threading import Lock

from fastapi import Request
from fastapi.responses import JSONResponse

from app.src.settings import get_settings


class _SlidingWindowLimiter:
    def __init__(self) -> None:
        self._events: dict[str, deque[float]] = defaultdict(deque)
        self._lock = Lock()

    def allow(self, key: str, *, limit: int, window_seconds: int) -> bool:
        if limit <= 0:
            return True
        now = time.monotonic()
        cutoff = now - window_seconds
        with self._lock:
            bucket = self._events[key]
            while bucket and bucket[0] <= cutoff:
                bucket.popleft()
            if len(bucket) >= limit:
                return False
            bucket.append(now)
            return True


_RATE_LIMITER = _SlidingWindowLimiter()


def _client_key(request: Request) -> str:
    api_key = request.headers.get("x-api-key") or ""
    forwarded = request.headers.get("x-forwarded-for")
    if forwarded:
        client_ip = forwarded.split(",")[0].strip()
    else:
        client_ip = request.client.host if request.client else "unknown"
    return f"{client_ip}:{api_key}"


async def enforce_request_limits(request: Request, call_next):
    settings = get_settings()
    path = request.url.path

    if path not in {"/health"} and request.method not in {"OPTIONS"}:
        content_length = request.headers.get("content-length")
        if content_length is not None:
            try:
                length = int(content_length)
            except ValueError:
                return JSONResponse(
                    status_code=400,
                    content={"detail": "Invalid Content-Length header."},
                )
            if length > settings.max_request_body_bytes:
                return JSONResponse(
                    status_code=413,
                    content={"detail": "Request body too large."},
                )

        if request.method in {"POST", "PUT", "PATCH"}:
            body = await request.body()
            if len(body) > settings.max_request_body_bytes:
                return JSONResponse(
                    status_code=413,
                    content={"detail": "Request body too large."},
                )

        if not _RATE_LIMITER.allow(
            _client_key(request),
            limit=settings.rate_limit_requests,
            window_seconds=settings.rate_limit_window_seconds,
        ):
            return JSONResponse(
                status_code=429,
                content={"detail": "Rate limit exceeded. Try again later."},
                headers={"Retry-After": str(settings.rate_limit_window_seconds)},
            )

    return await call_next(request)


def reset_rate_limiter_for_tests() -> None:
    """Clear in-memory rate-limit state between tests."""
    with _RATE_LIMITER._lock:
        _RATE_LIMITER._events.clear()
