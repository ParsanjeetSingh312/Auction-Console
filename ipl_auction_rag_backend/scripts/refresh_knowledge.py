#!/usr/bin/env python3
"""
refresh_knowledge.py
Keep Scout's knowledge current, on a schedule.

Re-ingests the player pool, runs a SCOUT research pass, collects the IPL's new
media advisories, and then trains SCOUT once on all of it. Written to run as a
weekly scheduled job (e.g. a Railway cron).

It does NOT load the models itself. It triggers the *running* web service's
admin endpoints over HTTP, so it reuses the already-warm process rather than
cold-loading ~2.5 GB of Hugging Face weights on every run. Pure standard library,
so a minimal cron image needs nothing installed.

Environment
-----------
  AUCTONIQ_URL     Base URL of the running service, e.g.
                   https://auctoniq.up.railway.app. Falls back to
                   RENDER_EXTERNAL_URL, then http://localhost:8001.
  ADMIN_API_KEY    Sent as the X-Admin-Key header. Required whenever the service
                   has one set (production should).
  REFRESH_SEASONS  seasons_back passed to research (default 3).
  REFRESH_INGEST   "1" (default) re-ingests before research; "0" skips ingest.

  REFRESH_NEWS     "1" (default) collects news; "0" skips it.

Exit code is 0 on success, 1 if any step fails or SCOUT's training does not
finish, so the scheduler can alert. News that cannot be read is reported and
does not fail the run: the next one picks it up.
"""
from __future__ import annotations

import json
import os
import sys
import time
import urllib.error
import urllib.request

BASE = (
    os.getenv("AUCTONIQ_URL")
    or os.getenv("RENDER_EXTERNAL_URL")
    or "http://localhost:8001"
).rstrip("/")
ADMIN_KEY = os.getenv("ADMIN_API_KEY", "")
SEASONS = int(os.getenv("REFRESH_SEASONS", "3"))
DO_INGEST = os.getenv("REFRESH_INGEST", "1") != "0"
DO_NEWS = os.getenv("REFRESH_NEWS", "1") != "0"

#: How long to wait for each background step, and between looks, in seconds.
NEWS_WAIT = 600.0
TRAIN_WAIT = 1800.0
POLL = 5.0


def _post(path: str, payload: dict, timeout: float) -> tuple[int, str]:
    body = json.dumps(payload).encode("utf-8")
    headers = {"Content-Type": "application/json"}
    if ADMIN_KEY:
        headers["X-Admin-Key"] = ADMIN_KEY
    req = urllib.request.Request(BASE + path, data=body, method="POST", headers=headers)
    with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310 - our own service
        return resp.status, resp.read().decode("utf-8", "replace")


def _call(method: str, path: str, timeout: float = 60) -> dict:
    headers = {"X-Admin-Key": ADMIN_KEY} if ADMIN_KEY else {}
    req = urllib.request.Request(BASE + path, method=method, headers=headers)
    with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310 - our own service
        return json.loads(resp.read().decode("utf-8", "replace"))


def _wait(path: str, limit: float) -> dict:
    """Look at a background step until it is over. Raises when it takes too long."""
    deadline = time.monotonic() + limit
    while True:
        status = _call("GET", path)
        if not status.get("running"):
            return status
        if time.monotonic() > deadline:
            raise TimeoutError(f"{path} was still running after {limit:.0f}s")
        time.sleep(POLL)


def collect_news() -> None:
    _call("POST", "/api/v1/scout/news/collect?retrain=false")
    last = _wait("/api/v1/scout/news/collect", NEWS_WAIT).get("last_run") or {}
    print(f"[refresh] news      -> {last.get('state')} {last.get('error') or ' '.join(last.get('notes') or [])}")


def train() -> bool:
    """Train on everything above, and confirm that a run finished after we asked."""
    before = _call("GET", "/api/v1/scout/knowledge").get("trained_at")
    _call("POST", "/api/v1/scout/train")
    status = _wait("/api/v1/scout/knowledge", TRAIN_WAIT)
    done = not status.get("error") and status.get("trained_at") not in (None, before)
    print(f"[refresh] training  -> {'finished' if done else 'FAILED'}: "
          f"{status.get('documents')} documents, {status.get('news_items')} news records "
          f"{status.get('error') or ''}")
    return done


def main() -> int:
    print(f"[refresh] target: {BASE}")
    try:
        if DO_INGEST:
            status, text = _post("/api/v1/ingest", {}, timeout=600)
            print(f"[refresh] ingest   -> {status} {text[:300]}")
        status, text = _post(
            "/api/v1/scout/research",
            {"seasons_back": SEASONS, "apply_to_players": True, "retrain": False},
            timeout=1800,
        )
        print(f"[refresh] research  -> {status} {text[:600]}")
        if DO_NEWS:
            collect_news()
        if not train():
            print("[refresh] SCOUT's training did not finish", file=sys.stderr)
            return 1
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", "replace")[:300]
        print(f"[refresh] HTTP {exc.code} on {exc.url}: {detail}", file=sys.stderr)
        return 1
    except Exception as exc:  # noqa: BLE001 - a cron wants one clear failure line
        print(f"[refresh] failed: {exc}", file=sys.stderr)
        return 1
    print("[refresh] done")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
