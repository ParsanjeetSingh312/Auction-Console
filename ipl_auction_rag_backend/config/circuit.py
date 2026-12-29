"""
circuit.py
Stop asking an outside service that keeps failing, for a little while.

A vendor that is down costs every question its whole timeout before the next
one is tried. After FAILURES failures in a row the breaker opens and calls are
refused at once; after COOL_SECONDS one call is let through to see, and its
answer closes the breaker or opens it again.
"""
from __future__ import annotations

import logging
import threading
import time

logger = logging.getLogger("circuit")

FAILURES = 4
COOL_SECONDS = 45.0


class Breaker:
    def __init__(self, name: str) -> None:
        self.name = name
        self._lock = threading.Lock()
        self._failed = 0
        self._open_until = 0.0

    def allow(self) -> bool:
        with self._lock:
            if self._failed < FAILURES:
                return True
            now = time.monotonic()
            if now < self._open_until:
                return False
            # One caller tries it; the rest wait for that answer.
            self._open_until = now + COOL_SECONDS
            return True

    def succeeded(self) -> None:
        with self._lock:
            if self._failed >= FAILURES:
                logger.info("%s is answering again", self.name)
            self._failed = 0

    def failed(self) -> None:
        with self._lock:
            self._failed += 1
            if self._failed >= FAILURES:
                self._open_until = time.monotonic() + COOL_SECONDS
                if self._failed == FAILURES:
                    logger.warning("%s failed %d times in a row; resting it for %.0fs", self.name, FAILURES, COOL_SECONDS)


_breakers: dict[str, Breaker] = {}


def breaker(name: str) -> Breaker:
    return _breakers.setdefault(name, Breaker(name))


def reset() -> None:
    """Forget every failure (tests)."""
    _breakers.clear()
