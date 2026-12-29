"""
operations.py
Running the service: who is calling, how fast it answers, and when to say no.

    configure_logging   one JSON object per line on a host, readable text locally
    RequestMonitor      times every API request, logs it, and feeds LATENCY
    RateLimit           a general per-visitor ceiling on the API
    LATENCY             p50, p95 and p99 per route, for administrators

The two middlewares are plain ASGI rather than `@app.middleware("http")`: they
wrap every request, and that decorator re-streams each response body to do it.
Neither touches a WebSocket, so nothing here is on the path of a bid.

Everything is in memory and belongs to this process, like the auction rooms. A
restart starts the counts again.
"""
from __future__ import annotations

import json
import logging
import math
import os
import time
import uuid
from collections import deque
from datetime import datetime, timezone
from typing import Any

from config.settings import get_settings

API = "/api/"
PING = "/api/v1/ping"

access = logging.getLogger("api.access")


def hosted() -> bool:
    """Whether this is a deployment rather than a developer's machine."""
    return bool(os.getenv("RAILWAY_ENVIRONMENT_NAME") or os.getenv("RAILWAY_ENVIRONMENT") or os.getenv("RENDER"))


def client_ip(scope: dict[str, Any]) -> str:
    """
    The visitor's address.

    Railway's edge sets X-Real-IP itself. X-Forwarded-For is a list whose first
    entry the visitor can write, so a limit keyed on it is one anybody could
    step around; it is only what is left where there is no such header.
    """
    if os.getenv("RAILWAY_ENVIRONMENT_NAME") or os.getenv("RAILWAY_ENVIRONMENT"):
        for name, value in scope.get("headers") or ():
            if name == b"x-real-ip" and value:
                return value.decode("latin-1").strip()
    client = scope.get("client")
    return client[0] if client else "unknown"


# --------------------------------------------------------------- logging --


class JsonFormatter(logging.Formatter):
    """One line, one object: what a log viewer can filter and count."""

    def format(self, record: logging.LogRecord) -> str:
        entry: dict[str, Any] = {
            "time": datetime.fromtimestamp(record.created, timezone.utc).isoformat(timespec="milliseconds"),
            "level": record.levelname.lower(),
            "logger": record.name,
            "message": record.getMessage(),
        }
        entry.update(getattr(record, "fields", None) or {})
        if record.exc_info:
            entry["exception"] = self.formatException(record.exc_info)
        return json.dumps(entry, ensure_ascii=False, default=str)


def configure_logging() -> None:
    """JSON where a platform collects the logs; the usual readable lines elsewhere."""
    if not hosted():
        logging.basicConfig(
            level=logging.INFO,
            format="%(asctime)s | %(name)-30s | %(levelname)-7s | %(message)s",
            datefmt="%H:%M:%S",
        )
        return
    handler = logging.StreamHandler()
    handler.setFormatter(JsonFormatter())
    logging.basicConfig(level=logging.INFO, handlers=[handler], force=True)


def uvicorn_options() -> dict[str, Any]:
    """On a host uvicorn logs through the same formatter, and RequestMonitor does the access log."""
    return {"log_config": None, "access_log": False} if hosted() else {}


# --------------------------------------------------------------- latency --


class Latency:
    """The last few hundred timings of each route."""

    KEEP = 500

    def __init__(self) -> None:
        self._routes: dict[str, deque[float]] = {}
        self._count: dict[str, int] = {}
        self._errors: dict[str, int] = {}
        self.since = time.time()

    def add(self, route: str, ms: float, status: int) -> None:
        self._routes.setdefault(route, deque(maxlen=self.KEEP)).append(ms)
        self._count[route] = self._count.get(route, 0) + 1
        if status >= 500:
            self._errors[route] = self._errors.get(route, 0) + 1

    @staticmethod
    def _percentile(ordered: list[float], share: float) -> float:
        # Nearest rank: always a time that really happened.
        return round(ordered[max(0, math.ceil(len(ordered) * share / 100) - 1)], 1)

    def report(self) -> dict[str, Any]:
        rows = []
        everything: list[float] = []
        for route, times in list(self._routes.items()):
            ordered = sorted(times)
            everything.extend(ordered)
            rows.append({
                "route": route,
                "requests": self._count[route],
                "errors": self._errors.get(route, 0),
                "p50_ms": self._percentile(ordered, 50),
                "p95_ms": self._percentile(ordered, 95),
                "p99_ms": self._percentile(ordered, 99),
            })
        rows.sort(key=lambda row: row["p95_ms"], reverse=True)
        everything.sort()
        return {
            "since": self.since,
            "requests": sum(self._count.values()),
            "errors": sum(self._errors.values()),
            "p95_ms": self._percentile(everything, 95) if everything else None,
            "routes": rows,
        }


LATENCY = Latency()


class RequestMonitor:
    """
    Time each API request to the start of its answer, and log it.

    To the start, because SCOUT streams: its answer is meant to take a while
    to finish, and what a person waits for is the first of it. The log names the
    route's pattern and never the address or the query: those can carry a
    calendar link's token or what somebody searched for.
    """

    def __init__(self, app: Any) -> None:
        self.app = app

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope["type"] != "http" or not scope["path"].startswith(API) or scope["path"] == PING:
            await self.app(scope, receive, send)
            return

        request_id = uuid.uuid4().hex[:12]
        started = time.perf_counter()
        status = 0

        def finish(code: int) -> None:
            ms = (time.perf_counter() - started) * 1000
            pattern = getattr(scope.get("route"), "path", None) or "(no such route)"
            # The console's catch-all route answers unknown addresses.
            route = f"{scope['method']} {pattern if pattern.startswith(API) else '(no such route)'}"
            LATENCY.add(route, ms, code)
            slow = ms >= get_settings().SLOW_REQUEST_MS
            level = logging.ERROR if code >= 500 else logging.WARNING if slow else logging.INFO
            access.log(level, "%s -> %d in %.0f ms%s", route, code, ms, " (slow)" if slow else "", extra={
                "fields": {"route": route, "status": code, "duration_ms": round(ms, 1), "request_id": request_id}
            })

        async def timed_send(message: dict[str, Any]) -> None:
            nonlocal status
            if message["type"] == "http.response.start":
                status = message["status"]
                message = {**message, "headers": [*message.get("headers", ()), (b"x-request-id", request_id.encode())]}
                finish(status)
            await send(message)

        try:
            await self.app(scope, receive, timed_send)
        except Exception:
            if not status:
                finish(500)
            raise


# ------------------------------------------------------------ rate limit --

#: Asking a language model, searching the vector store, or hashing a password.
COSTLY = frozenset({
    "/api/v1/search",
    "/api/v1/chat",
    "/api/v1/scout/advise",
    "/api/v1/scout/advise/stream",
    "/api/v1/aucteam/report",
    "/api/v1/accounts/register",
})


class Buckets:
    """A token bucket per visitor: a minute's allowance, refilled steadily."""

    MOST = 10_000

    def __init__(self) -> None:
        self._level: dict[str, tuple[float, float]] = {}

    def take(self, key: str, per_minute: int, now: float) -> float:
        """0 if this request may go ahead, else the seconds until one may."""
        rate = per_minute / 60
        level, at = self._level.get(key, (float(per_minute), now))
        level = min(float(per_minute), level + (now - at) * rate)
        if level < 1:
            self._level[key] = (level, now)
            return (1 - level) / rate
        if key not in self._level and len(self._level) >= self.MOST:
            # A minute untouched is a full bucket, the same as no entry at all.
            self._level = {k: v for k, v in self._level.items() if now - v[1] < 60}
        self._level[key] = (level - 1, now)
        return 0


class RateLimit:
    """
    A ceiling per address on the API, and a lower one on its costly routes.

    Set well above what a room full of people behind one connection uses: it is
    there for a script in a loop, not for a busy auction. Live bids travel on
    the WebSocket, which has its own limits (auction/ws.py) and is not counted.
    """

    def __init__(self, app: Any) -> None:
        self.app = app
        self.buckets = Buckets()

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        path = scope.get("path", "")
        if scope["type"] != "http" or not path.startswith(API) or path == PING or scope["method"] == "OPTIONS":
            await self.app(scope, receive, send)
            return

        settings = get_settings()
        who, now, wait = client_ip(scope), time.monotonic(), 0.0
        if settings.RATE_LIMIT_PER_MINUTE > 0:
            wait = self.buckets.take(who, settings.RATE_LIMIT_PER_MINUTE, now)
        if not wait and path in COSTLY and settings.RATE_LIMIT_COSTLY_PER_MINUTE > 0:
            wait = self.buckets.take(f"costly:{who}", settings.RATE_LIMIT_COSTLY_PER_MINUTE, now)
        if not wait:
            await self.app(scope, receive, send)
            return

        seconds = max(1, int(wait + 0.999))
        body = json.dumps({"detail": f"Too many requests. Try again in {seconds} second{'s' if seconds > 1 else ''}."}).encode()
        await send({"type": "http.response.start", "status": 429, "headers": [
            (b"content-type", b"application/json"),
            (b"content-length", str(len(body)).encode()),
            (b"retry-after", str(seconds).encode()),
        ]})
        await send({"type": "http.response.body", "body": body})
