"""The controller's SQLite state: heads, polls, posts, proxy tokens, calls.

Schema changes are numbered migrations tracked with PRAGMA user_version; add
a new entry to MIGRATIONS, never edit an applied one.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable
from contextlib import closing, nullcontext
from datetime import UTC, datetime
from pathlib import Path

# How long a connection waits for another one's lock before `database is
# locked`. One process shares the file across the poll loop, the proxy and
# the review workers, on a disk that a clone's CREATE DATABASE can saturate:
# sqlite3's default 5 s was too short there (2026-12-09). For ordinary
# writers: the poll loop, the workers' job transitions.
BUSY_TIMEOUT_SECONDS = 30.0
# The metering proxy's ledger connection: its single asyncio thread must
# not stall past the settlement deadlines of other calls.
PROXY_BUSY_TIMEOUT_SECONDS = 5.0
# The review's stop reads and the supervisor's round signals: retried, and
# never allowed to hold the supervisor's deadline check for long.
STOP_READ_TIMEOUT_SECONDS = 1.0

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
    # 2: what the publisher posted per head (FR12). GitHub is the source of
    # truth; a 'pending' row means a create was sent and its outcome must be
    # reconciled from GitHub before any new create (story 1.3).
    """
    CREATE TABLE posts (
        repo        TEXT    NOT NULL,
        pr          INTEGER NOT NULL,
        head_sha    TEXT    NOT NULL,
        kind        TEXT    NOT NULL CHECK (kind IN ('started', 'check', 'review')),
        state       TEXT    NOT NULL CHECK (state IN ('pending', 'done')),
        github_id   INTEGER,
        created_at  TEXT    NOT NULL,
        updated_at  TEXT    NOT NULL,
        PRIMARY KEY (repo, pr, head_sha, kind)
    );
    """,
    # 3: metering proxy (story 1.4a, ADR 0002). Tokens are stored as SHA-256
    # only, expire, and carry a hard per-review budget. A call row is written
    # 'pending' before it is forwarded and settled once; 'incomplete' keeps
    # its cost uncertain (stream cut, crash, missing usage).
    """
    CREATE TABLE proxy_tokens (
        review_id   TEXT    PRIMARY KEY,
        token_hash  TEXT    NOT NULL UNIQUE,
        issued_at   TEXT    NOT NULL,
        expires_at  TEXT    NOT NULL,
        revoked_at  TEXT,
        budget_usd  REAL    NOT NULL
    );
    CREATE TABLE calls (
        id                    INTEGER PRIMARY KEY,
        review_id             TEXT    NOT NULL,
        endpoint              TEXT    NOT NULL,
        state                 TEXT    NOT NULL
                              CHECK (state IN ('pending', 'settled', 'incomplete')),
        model                 TEXT,
        request_id            TEXT,
        session_id            TEXT,
        agent_id              TEXT,
        started_at            TEXT    NOT NULL,
        finished_at           TEXT,
        http_status           INTEGER,
        input_tokens          INTEGER NOT NULL DEFAULT 0,
        cache_write_5m_tokens INTEGER NOT NULL DEFAULT 0,
        cache_write_1h_tokens INTEGER NOT NULL DEFAULT 0,
        cache_read_tokens     INTEGER NOT NULL DEFAULT 0,
        output_tokens         INTEGER NOT NULL DEFAULT 0,
        web_search_requests   INTEGER NOT NULL DEFAULT 0,
        cost_usd              REAL    NOT NULL DEFAULT 0
    );
    CREATE INDEX calls_review ON calls (review_id);
    CREATE INDEX calls_started ON calls (started_at);
    """,
    # 4: the worst-case cost reserved before a call is forwarded (design §5).
    # An 'incomplete' call keeps costing its reservation.
    """
    ALTER TABLE calls ADD COLUMN reserved_usd REAL NOT NULL DEFAULT 0;
    """,
    # 5: the review queue (story 1.4c, FR44). One row per head to review;
    # the newest head of a PR supersedes older unfinished rows.
    """
    CREATE TABLE jobs (
        id           INTEGER PRIMARY KEY,
        repo         TEXT    NOT NULL,
        pr           INTEGER NOT NULL,
        head_sha     TEXT    NOT NULL,
        base_sha     TEXT    NOT NULL,
        author       TEXT    NOT NULL,
        state        TEXT    NOT NULL CHECK (state IN ('queued', 'waiting_funds',
                     'waiting_ok', 'running', 'done', 'superseded', 'cancelled',
                     'failed', 'paused')),
        reason       TEXT,
        estimate_usd REAL    NOT NULL,
        changed_lines INTEGER NOT NULL,
        triage_json  TEXT    NOT NULL,
        review_id    TEXT,
        enqueued_at  TEXT    NOT NULL,
        started_at   TEXT,
        finished_at  TEXT,
        UNIQUE (repo, pr, head_sha)
    );
    CREATE INDEX jobs_state ON jobs (state);
    """,
    # 6: money rules (story 1.5): gate approvals (FR34), alert issues sent
    # once per month (FR33), and when a review's token ran out of budget
    # (runaway guard, FR35).
    """
    CREATE TABLE approvals (
        repo        TEXT    NOT NULL,
        pr          INTEGER NOT NULL,
        head_sha    TEXT    NOT NULL,
        approver    TEXT    NOT NULL,
        comment_id  INTEGER NOT NULL,
        approved_at TEXT    NOT NULL,
        PRIMARY KEY (repo, pr, head_sha)
    );
    CREATE TABLE alerts (
        kind        TEXT    NOT NULL,
        period      TEXT    NOT NULL,
        state       TEXT    NOT NULL CHECK (state IN ('pending', 'done')),
        issue_number INTEGER,
        created_at  TEXT    NOT NULL,
        PRIMARY KEY (kind, period)
    );
    ALTER TABLE proxy_tokens ADD COLUMN exhausted_at TEXT;
    """,
    # 7: what a claimed job reserved (its whole token budget, story 1.5), a
    # stop requested while it runs, and the full SHA that replaced it.
    """
    ALTER TABLE jobs ADD COLUMN budget_usd REAL;
    ALTER TABLE jobs ADD COLUMN stop_reason TEXT;
    ALTER TABLE jobs ADD COLUMN superseded_by TEXT;
    """,
    # 8: how long each phase of a review took (PRD Decisions Log
    # 2026-11-25), per case for tours and browser checks. Written by the
    # controller for its own steps and imported from the container's
    # out/phases.jsonl (columba.controller.phases). Cost per phase is
    # computed from `calls` in the phase's time window.
    """
    CREATE TABLE phases (
        id          INTEGER PRIMARY KEY,
        review_id   TEXT    NOT NULL,
        phase       TEXT    NOT NULL,
        case_id     TEXT,
        started_at  TEXT    NOT NULL,
        finished_at TEXT,
        outcome     TEXT
    );
    CREATE INDEX phases_review ON phases (review_id, started_at);
    """,
    # 9: E2E templates on Columba's PostgreSQL (story 2.1). One row per
    # promotion; the newest approved row of a name is the one in use. The
    # check report holds counts only, never values.
    """
    CREATE TABLE templates (
        id            INTEGER PRIMARY KEY,
        name          TEXT    NOT NULL,
        dataset       TEXT    NOT NULL CHECK (dataset IN ('anonymized', 'fixture')),
        source        TEXT    NOT NULL,
        source_sha256 TEXT,
        state         TEXT    NOT NULL
                      CHECK (state IN ('approved', 'refused', 'retired')),
        check_json    TEXT    NOT NULL,
        created_at    TEXT    NOT NULL,
        approved_at   TEXT
    );
    CREATE INDEX templates_name ON templates (name, approved_at);
    """,
    # 10: resuming an interrupted review (story 3.2). Where its checkpoint
    # is (the review directory of its last launch and the Agent SDK session
    # the runner reported), how many times it was resumed, and how the
    # current claim resumes (NULL for a first attempt; publish, phase_b,
    # session or start).
    """
    ALTER TABLE jobs ADD COLUMN review_dir TEXT;
    ALTER TABLE jobs ADD COLUMN session_id TEXT;
    ALTER TABLE jobs ADD COLUMN resumes INTEGER NOT NULL DEFAULT 0;
    ALTER TABLE jobs ADD COLUMN resume_from TEXT;
    """,
    # 11: module names and company count of the approved template (story 3.5).
    "ALTER TABLE templates ADD COLUMN inventory_json TEXT;",
    # 12: how a job was asked for (story 6.1): NULL for a review of the PR's
    # head, 'replay' for `review-local --sha`, a past commit reviewed for
    # comparison only.
    "ALTER TABLE jobs ADD COLUMN mode TEXT;",
    # 13: E7's final turn (ADR 0011, story 7.5). When the proxy marked the
    # review `final_due` (an ordinary call refused at the final reserve,
    # without latching) and when the supervisor opened the final turn
    # (`final_open`: from then only calls within the final bound, against
    # the full budget). NULL until it happens; set once.
    """
    ALTER TABLE proxy_tokens ADD COLUMN final_due_at TEXT;
    ALTER TABLE proxy_tokens ADD COLUMN final_open_at TEXT;
    """,
    # 14: a fresh full review of a head published unfinished (Decisions Log
    # 2026-12-03, story 7.6 D11). `/columba go <sha>` by an approver reopens
    # the head's job: `reruns` counts the reopenings, `rerun_comment_id` is
    # the command that bought the current one (one command, one review).
    # Posts gain `rerun` in their key, so the new review is a new post and
    # every earlier post of the head stays deduplicated (0: the first).
    """
    ALTER TABLE jobs ADD COLUMN reruns INTEGER NOT NULL DEFAULT 0;
    ALTER TABLE jobs ADD COLUMN rerun_comment_id INTEGER;
    CREATE TABLE posts_14 (
        repo        TEXT    NOT NULL,
        pr          INTEGER NOT NULL,
        head_sha    TEXT    NOT NULL,
        kind        TEXT    NOT NULL CHECK (kind IN ('started', 'check', 'review')),
        state       TEXT    NOT NULL CHECK (state IN ('pending', 'done')),
        github_id   INTEGER,
        created_at  TEXT    NOT NULL,
        updated_at  TEXT    NOT NULL,
        rerun       INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY (repo, pr, head_sha, kind, rerun)
    );
    INSERT INTO posts_14 (repo, pr, head_sha, kind, state, github_id,
                          created_at, updated_at, rerun)
        SELECT repo, pr, head_sha, kind, state, github_id, created_at,
               updated_at, 0 FROM posts;
    DROP TABLE posts;
    ALTER TABLE posts_14 RENAME TO posts;
    """,
    # 15: the final bound's floor (milestone 2, M1): the largest input, in
    # tokens, of an ordinary call refused at the final reserve. The final
    # turn resumes that conversation, so its first call is at least as
    # large; the bound covers it although no call of that size was
    # recorded. NULL until such a refusal; it only grows.
    "ALTER TABLE proxy_tokens ADD COLUMN final_floor_tokens INTEGER;",
    # 16: rerun eligibility from a flag, not the reason's text (milestone 2,
    # V4): 1 when the job's review was published unfinished; a rerun
    # clears it. Jobs already done so are carried.
    """
    ALTER TABLE jobs ADD COLUMN published_unfinished INTEGER NOT NULL DEFAULT 0;
    UPDATE jobs SET published_unfinished = 1
        WHERE state = 'done' AND (reason = 'published unfinished'
                                  OR reason LIKE 'published unfinished; %');
    """,
    # 17: spend carried from a controller whose call ledger was not moved.
    """
    CREATE TABLE month_openings (
        month   TEXT PRIMARY KEY NOT NULL,
        usd     REAL NOT NULL CHECK (usd >= 0),
        set_at  TEXT NOT NULL,
        note    TEXT
    );
    """,
    # 18: retries granted after an unexpected background worker exception.
    "ALTER TABLE jobs ADD COLUMN worker_retries INTEGER NOT NULL DEFAULT 0;",
    # 19: the live base (story 8.1). `base_sha` stays the base GitHub records
    # for the PR. `base_ref` is the branch the PR targets (NULL on an older
    # row until its next enqueue); `review_base` the branch's tip read at the
    # first claim and kept by every resume, NULL until then. A review claimed
    # before this migration ran on its recorded base.
    """
    ALTER TABLE jobs ADD COLUMN base_ref TEXT;
    ALTER TABLE jobs ADD COLUMN review_base TEXT;
    UPDATE jobs SET review_base = base_sha WHERE review_id IS NOT NULL;
    """,
    # 20: when a review starts, and finishing one after newer commits (story
    # 8.2). `runnable_at`: the quiet time after the push that brought the head
    # (NULL: no wait). `head_repo`, `head_ref`, `pushed_by` and `pushed_at`:
    # the branch and the proven push its review was launched on.
    # `overtaken_by`: the newer head the review may still finish before.
    """
    ALTER TABLE jobs ADD COLUMN runnable_at TEXT;
    ALTER TABLE jobs ADD COLUMN head_repo TEXT;
    ALTER TABLE jobs ADD COLUMN head_ref TEXT;
    ALTER TABLE jobs ADD COLUMN pushed_by TEXT;
    ALTER TABLE jobs ADD COLUMN pushed_at TEXT;
    ALTER TABLE jobs ADD COLUMN overtaken_by TEXT;
    """,
]


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


class State:
    def __init__(self, path: Path | str, *, timeout: float | None = None):
        """`timeout`: how long to wait for another connection's lock,
        BUSY_TIMEOUT_SECONDS unless the caller is latency-sensitive."""
        if str(path) != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        wait = BUSY_TIMEOUT_SECONDS if timeout is None else timeout
        self.db = sqlite3.connect(path, timeout=wait)
        self.db.row_factory = sqlite3.Row
        self._migrate()

    def _migrate(self) -> None:
        version = self.db.execute("PRAGMA user_version").fetchone()[0]
        for number, script in enumerate(MIGRATIONS[version:], start=version + 1):
            with self.db:
                if number >= 18:
                    # Keep the columns and version together if startup is interrupted.
                    self.db.execute("BEGIN IMMEDIATE")
                    for statement in filter(str.strip, script.split(";")):
                        self.db.execute(statement)
                else:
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

    def get_post(
        self, repo: str, pr: int, head_sha: str, kind: str, *, rerun: int = 0
    ) -> sqlite3.Row | None:
        return self._get_post(self.db, repo, pr, head_sha, kind, rerun)

    @staticmethod
    def _get_post(
        db: sqlite3.Connection,
        repo: str,
        pr: int,
        head_sha: str,
        kind: str,
        rerun: int = 0,
    ) -> sqlite3.Row | None:
        return db.execute(
            "SELECT state, github_id, updated_at FROM posts"
            " WHERE repo = ? AND pr = ? AND head_sha = ? AND kind = ? AND rerun = ?",
            (repo, pr, head_sha, kind, rerun),
        ).fetchone()

    def post_reader(self) -> Callable[[str, int, str, str], sqlite3.Row | None]:
        """Read committed posts from timer threads without sharing a connection."""
        filename = self.db.execute("PRAGMA database_list").fetchone()["file"]
        if not filename:
            return self.get_post
        uri = Path(filename).as_uri() + "?mode=ro"

        def read(repo: str, pr: int, head_sha: str, kind: str) -> sqlite3.Row | None:
            with closing(
                sqlite3.connect(uri, uri=True, timeout=BUSY_TIMEOUT_SECONDS)
            ) as db:
                db.row_factory = sqlite3.Row
                return self._get_post(db, repo, pr, head_sha, kind)

        return read

    def save_post(
        self,
        repo: str,
        pr: int,
        head_sha: str,
        kind: str,
        github_id: int | None,
        when: datetime,
        *,
        rerun: int = 0,
    ) -> None:
        status = "pending" if github_id is None else "done"
        timestamp = when.isoformat()
        # Adoption records the job and its post in the queue's transaction.
        with nullcontext() if self.db.in_transaction else self.db:
            self.db.execute(
                "INSERT INTO posts (repo, pr, head_sha, kind, state, github_id,"
                " created_at, updated_at, rerun) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)"
                " ON CONFLICT(repo, pr, head_sha, kind, rerun) DO UPDATE SET"
                " state = excluded.state, github_id = excluded.github_id,"
                " updated_at = excluded.updated_at",
                (
                    repo,
                    pr,
                    head_sha,
                    kind,
                    status,
                    github_id,
                    timestamp,
                    timestamp,
                    rerun,
                ),
            )

    def forget_post(
        self, repo: str, pr: int, head_sha: str, kind: str, *, rerun: int = 0
    ) -> None:
        """The head's next post of this kind is a new one (story 9.1 D4)."""
        with self.db:
            self.db.execute(
                "DELETE FROM posts WHERE repo = ? AND pr = ? AND head_sha = ?"
                " AND kind = ? AND rerun = ?",
                (repo, pr, head_sha, kind, rerun),
            )

    def discard_pending_post(
        self, repo: str, pr: int, head_sha: str, kind: str, *, rerun: int = 0
    ) -> None:
        """Release a reservation created under the lock before any create attempt."""
        with self.db:
            self.db.execute(
                "DELETE FROM posts WHERE repo = ? AND pr = ? AND head_sha = ?"
                " AND kind = ? AND rerun = ? AND state = 'pending'",
                (repo, pr, head_sha, kind, rerun),
            )
