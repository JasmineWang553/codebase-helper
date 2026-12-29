"""Locks shared by every process that uses the data folder."""

import asyncio
import sqlite3
from collections.abc import Callable
from pathlib import Path


def try_lock(file: Path) -> sqlite3.Connection | None:
    """Takes a lock, or returns None if another run holds it. Close the result to free the lock.

    SQLite frees the lock even if the process that holds it crashes.
    """
    file.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(file, timeout=0, isolation_level=None)
    try:
        db.execute("BEGIN EXCLUSIVE")
        return db
    except sqlite3.OperationalError as error:
        db.close()
        if error.sqlite_errorcode == sqlite3.SQLITE_BUSY:
            return None
        raise


async def wait_for_lock(file: Path, on_wait: Callable[[], None] = lambda: None) -> sqlite3.Connection:
    lock = try_lock(file)
    if lock is None:
        on_wait()
    while lock is None:
        await asyncio.sleep(0.1)
        lock = try_lock(file)
    return lock
