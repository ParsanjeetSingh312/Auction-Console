"""
backups.py
A copy of the databases every day, the last BACKUP_KEEP days kept.

What is copied is what cannot be rebuilt: accounts and passes, the player pool
with SCOUT's research in it, and SCOUT's conversations. The vector store and the
graph checkpoints are left out, because they are made again from these.

SQLite's own backup call is used, not a file copy: it gives a consistent copy
while the site is writing, a few pages at a time so that nothing waits on it.
Each copy is checked before it replaces anything, and a day's folder appears
only when all of it is good.

    <database folder>/backups/2026-12-29/accounts.db

WHAT THIS DOES NOT COVER. The copies sit on the same volume as the originals.
They answer a bad import, a mistaken delete or a damaged file. Losing the volume
loses both, and that needs the host's own volume backups (deploy/RAILWAY.md).

To restore: stop the service, copy the file back over the original, delete any
-wal and -shm files beside it, start the service.
"""
from __future__ import annotations

import asyncio
import logging
import re
import shutil
import sqlite3
import time
from contextlib import closing
from datetime import date
from pathlib import Path

from config.settings import get_settings

logger = logging.getLogger("db.backups")

DAY = re.compile(r"\d{4}-\d{2}-\d{2}")
#: After start-up, so that a deploy's first minutes are the visitors'.
FIRST_AFTER_SECONDS = 120
CHECK_EVERY_SECONDS = 3600


def sources() -> list[Path]:
    from accounts.store import db_path

    settings = get_settings()
    paths = [Path(db_path()), Path(settings.SQLITE_DB_PATH), Path(settings.SCOUT_MEMORY_PATH)]
    return [p for p in dict.fromkeys(paths) if p.is_file()]


def folder() -> Path:
    return Path(get_settings().SQLITE_DB_PATH).parent / "backups"


def _copy(source: Path, target: Path) -> None:
    with closing(sqlite3.connect(f"file:{source.as_posix()}?mode=ro", uri=True, timeout=10)) as live:
        with closing(sqlite3.connect(target)) as copy:
            live.backup(copy, pages=200, sleep=0.01)
            verdict = copy.execute("PRAGMA quick_check").fetchone()[0]
    if verdict != "ok":
        raise sqlite3.DatabaseError(f"the copy of {source.name} failed its check: {verdict}")


def back_up(today: date | None = None) -> Path | None:
    """Today's copy, unless there is one already. Returns its folder if made."""
    root = folder()
    day = root / (today or date.today()).isoformat()
    files = sources()
    if day.is_dir() or not files:
        return None

    root.mkdir(parents=True, exist_ok=True)
    needed = sum(p.stat().st_size for p in files)
    if shutil.disk_usage(root).free < needed * 3:
        raise OSError(f"not enough free space for a backup of {needed / 1e6:.0f} MB")

    unfinished = root / "unfinished"
    shutil.rmtree(unfinished, ignore_errors=True)
    unfinished.mkdir()
    for source in files:
        _copy(source, unfinished / source.name)
    unfinished.rename(day)

    # Only folders named as a day, and only once today's is safely there.
    days = sorted(p for p in root.iterdir() if p.is_dir() and DAY.fullmatch(p.name))
    for old in days[: -max(1, get_settings().BACKUP_KEEP)]:
        shutil.rmtree(old, ignore_errors=True)
    return day


async def run_daily() -> None:
    """The background loop (api/main.py). A failed copy is logged and tried again."""
    await asyncio.sleep(FIRST_AFTER_SECONDS)
    while True:
        started = time.perf_counter()
        try:
            made = await asyncio.to_thread(back_up)
            if made:
                logger.info("Backed up the databases to %s in %.1fs", made.name, time.perf_counter() - started)
        except Exception as exc:  # noqa: BLE001 - the site outlives a failed backup
            logger.error("The daily backup failed: %s", exc)
        await asyncio.sleep(CHECK_EVERY_SECONDS)
