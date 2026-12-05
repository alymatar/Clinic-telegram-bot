"""Shared SQLite connection configuration"""
from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Optional, Union

DatabasePath = Union[str, Path]


def connect_sqlite(
    database_path: DatabasePath,
    *,
    timeout: float = 15,
    foreign_keys: bool = False,
    row_factory: Optional[object] = None,
) -> sqlite3.Connection:
    raw_path = str(database_path)
    if raw_path != ":memory:" and not raw_path.startswith("file:"):
        path = Path(raw_path).expanduser()
        path.parent.mkdir(parents=True, exist_ok=True)
        raw_path = str(path)

    connection = sqlite3.connect(raw_path, timeout=timeout)
    connection.execute(f"PRAGMA busy_timeout = {max(0, int(timeout * 1000))}")
    if foreign_keys:
        connection.execute("PRAGMA foreign_keys = ON")
    if row_factory is not None:
        connection.row_factory = row_factory
    return connection
