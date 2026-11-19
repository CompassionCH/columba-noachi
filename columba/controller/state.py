"""The controller's SQLite state: heads seen and poll health.

Schema changes are numbered migrations tracked with PRAGMA user_version; add
a new entry to MIGRATIONS, never edit an applied one.
"""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime
from pathlib import Path

MIGRATIONS = [
    # 1: eligible heads (one review per head, FR1) and poll health (NFR4)
    """
    CREATE TABLE heads (
        repo        TEXT    NOT NULL,
        pr          INTEGER NOT NULL,
        head_sha    TEXT    NOT NULL,
        author      TEXT    NOT NULL,
        first_seen  TEXT    NOT NULL,
        status      TEXT    NOT NULL DEFAULT 'new',
        PRIMARY KEY (repo, pr, head_sha)
    );
    CREATE TABLE polls (
        id          INTEGER PRIMARY KEY,
        started_at  TEXT    NOT NULL,
        finished_at TEXT,
        ok          INTEGER NOT NULL DEFAULT 0,
        error       TEXT
    );
    """,
]


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


class State:
    def __init__(self, path: Path | str):
        if str(path) != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(path)
        self.db.row_factory = sqlite3.Row
        self._migrate()

    def _migrate(self) -> None:
        version = self.db.execute("PRAGMA user_version").fetchone()[0]
        for number, script in enumerate(MIGRATIONS[version:], start=version + 1):
            with self.db:
                self.db.executescript(script)
                self.db.execute(f"PRAGMA user_version = {number}")

    def record_head(self, repo: str, pr: int, head_sha: str, author: str) -> bool:
        """Remember an eligible head. True if it was not seen before."""
        with self.db:
            cursor = self.db.execute(
                "INSERT OR IGNORE INTO heads (repo, pr, head_sha, author, first_seen)"
                " VALUES (?, ?, ?, ?, ?)",
                (repo, pr, head_sha, author, _now()),
            )
        return cursor.rowcount == 1

    def start_poll(self) -> int:
        with self.db:
            cursor = self.db.execute(
                "INSERT INTO polls (started_at) VALUES (?)", (_now(),)
            )
        return int(cursor.lastrowid)

    def finish_poll(self, poll_id: int, *, ok: bool, error: str | None = None) -> None:
        with self.db:
            self.db.execute(
                "UPDATE polls SET finished_at = ?, ok = ?, error = ? WHERE id = ?",
                (_now(), int(ok), error, poll_id),
            )

    def last_successful_poll(self) -> str | None:
        row = self.db.execute(
            "SELECT max(finished_at) FROM polls WHERE ok = 1"
        ).fetchone()
        return row[0]
