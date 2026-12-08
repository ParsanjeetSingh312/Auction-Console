#!/usr/bin/env python3
"""
refresh_knowledge.py
Keep Scout's knowledge current, on a schedule.

Re-ingests the player pool and runs a SCOUT research pass, so the vector store,
the players table and the `stat_updates` change log all stay fresh. Written to
run as a weekly scheduled job (e.g. a Railway cron).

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

Exit code is 0 on success, 1 if any step fails (so the scheduler can alert).
"""
from __future__ import annotations

import json
import os
import sys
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


def _post(path: str, payload: dict, timeout: float) -> tuple[int, str]:
    body = json.dumps(payload).encode("utf-8")
    headers = {"Content-Type": "application/json"}
    if ADMIN_KEY:
        headers["X-Admin-Key"] = ADMIN_KEY
    req = urllib.request.Request(BASE + path, data=body, method="POST", headers=headers)
    with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310 - our own service
        return resp.status, resp.read().decode("utf-8", "replace")


def main() -> int:
    print(f"[refresh] target: {BASE}")
    try:
        if DO_INGEST:
            status, text = _post("/api/v1/ingest", {}, timeout=600)
            print(f"[refresh] ingest   -> {status} {text[:300]}")
        status, text = _post(
            "/api/v1/scout/research",
            {"seasons_back": SEASONS, "apply_to_players": True},
            timeout=1800,
        )
        print(f"[refresh] research  -> {status} {text[:600]}")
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
