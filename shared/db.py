from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Iterable


class SQLiteDB:
    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)

    def connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.path, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        return conn

    def execute_script(self, script: str) -> None:
        with self.connect() as conn:
            conn.executescript(script)
            conn.commit()

    def execute(self, query: str, params: tuple = ()) -> int:
        with self.connect() as conn:
            cur = conn.execute(query, params)
            conn.commit()
            return int(cur.lastrowid or 0)

    def executemany(self, query: str, seq: Iterable[tuple]) -> None:
        with self.connect() as conn:
            conn.executemany(query, seq)
            conn.commit()

    def query_all(self, query: str, params: tuple = ()) -> list[dict]:
        with self.connect() as conn:
            rows = conn.execute(query, params).fetchall()
        return [dict(row) for row in rows]

    def query_one(self, query: str, params: tuple = ()) -> dict | None:
        with self.connect() as conn:
            row = conn.execute(query, params).fetchone()
        return dict(row) if row else None

