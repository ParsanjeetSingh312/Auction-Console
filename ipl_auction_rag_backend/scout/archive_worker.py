"""
archive_worker.py
Reads the ball-by-ball archive for a training run, in a process of its own.

Reading 1,200 matches and matching their players to the pool is a minute or two
of pure Python. In the web server's process that work holds the interpreter
lock, and everything else waits for it: a SCOUT question took over a minute
during one run, and the auction's bid timers share the same process. Here it
runs beside the server, at low priority, and hands back the result.

    python -m scout.archive_worker < request.pickle > result.pickle

Only `read_in_background` starts it. Both ends are this file, so the pickles
never hold anything from outside.
"""
from __future__ import annotations

import logging
import os
import pickle
import subprocess
import sys
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

#: Far above the minute or two it takes, so a stuck reader ends.
LIMIT_SECONDS = 900


def read_in_background(archive: Path, pool: list[dict[str, Any]]) -> tuple[Any, dict[int, str]]:
    """
    The archive and which pool player each identity is: (ArchiveRead, mapping).

    Done in this process if the other cannot be started, which is slower for
    everyone else and still right.
    """
    from scout import knowledge

    low_priority = (
        {"creationflags": subprocess.BELOW_NORMAL_PRIORITY_CLASS | subprocess.CREATE_NO_WINDOW}
        if os.name == "nt" else {}
    )
    try:
        done = subprocess.run(
            [sys.executable, "-m", "scout.archive_worker"],
            input=pickle.dumps((str(archive), pool)), capture_output=True, check=True,
            cwd=Path(__file__).resolve().parent.parent, timeout=LIMIT_SECONDS, **low_priority,
        )
        return pickle.loads(done.stdout)  # noqa: S301 - written by main() below
    except Exception as exc:  # noqa: BLE001 - see the docstring
        detail = (getattr(exc, "stderr", None) or b"")[-300:].decode("utf-8", "replace")
        logger.warning("archive worker failed (%s %s); reading in this process", type(exc).__name__, detail)
        read = knowledge.read_archive(archive)
        return read, knowledge._map_pool(read, pool)  # noqa: SLF001


def main() -> None:
    if hasattr(os, "nice"):
        os.nice(10)
    logging.basicConfig(level=logging.WARNING, stream=sys.stderr)
    from scout import knowledge

    archive, pool = pickle.loads(sys.stdin.buffer.read())  # noqa: S301 - written by read_in_background
    read = knowledge.read_archive(Path(archive))
    sys.stdout.buffer.write(pickle.dumps((read, knowledge._map_pool(read, pool))))  # noqa: SLF001


if __name__ == "__main__":
    main()
