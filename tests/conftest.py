"""Pytest session fixtures keeping offline unit & browser tests isolated from live shack/cluster hosts."""

from __future__ import annotations

from collections.abc import Iterator
import os
import sqlite3

import pytest

from xarac.db import SQLiteBackend

# Prevent default StationConfig() in offline tests from reaching live Grid Buster / Wavelog endpoints.
os.environ.setdefault("GRID_BUSTER_URL", "")
os.environ.setdefault("GRID_BUSTER_LOG_ENABLED", "false")
os.environ.setdefault("GRID_BUSTER_AUTO_LOG_ON_DISCONNECT", "false")
os.environ.setdefault("GRID_BUSTER_INTERLOCK_ENABLED", "false")
os.environ.setdefault("GRID_BUSTER_INTERLOCK_FAIL_CLOSED", "false")


@pytest.fixture(scope="session", autouse=True)
def _fast_offline_sqlite_pragmas() -> Iterator[None]:
    """Disables disk fsync/journal overhead for disposable test SQLite databases on shared CI storage."""
    orig_init = SQLiteBackend.__init__

    def _patched_init(self: SQLiteBackend, db_path: str, prefix: str = "") -> None:
        orig_init(self, db_path, prefix)
        try:
            self.conn.execute("PRAGMA synchronous = OFF")
            self.conn.execute("PRAGMA journal_mode = MEMORY")
        except sqlite3.DatabaseError:
            # Leave corrupt-file test cases to fail in the normal schema-init / fallback path.
            pass

    SQLiteBackend.__init__ = _patched_init  # type: ignore[method-assign]
    try:
        yield
    finally:
        SQLiteBackend.__init__ = orig_init  # type: ignore[method-assign]
