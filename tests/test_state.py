import sqlite3
import subprocess
import sys
from contextlib import closing
from textwrap import dedent

from columba.controller.state import BUSY_TIMEOUT_SECONDS, MIGRATIONS, State


def test_upgrade_from_version_1_keeps_heads(tmp_path):
    path = tmp_path / "s.sqlite3"
    db = sqlite3.connect(path)
    db.executescript(MIGRATIONS[0])
    db.execute("PRAGMA user_version = 1")
    db.execute(
        "INSERT INTO heads (repo, pr, head_sha, author, first_seen)"
        " VALUES ('site', 1, 'a', 'alice', 'now')"
    )
    db.commit()
    db.close()

    state = State(path)
    assert state.db.execute("PRAGMA user_version").fetchone()[0] == len(MIGRATIONS)
    assert state.db.execute("SELECT count(*) FROM heads").fetchone()[0] == 1
    tables = {
        r[0]
        for r in state.db.execute("SELECT name FROM sqlite_master WHERE type='table'")
    }
    assert {"heads", "polls", "posts", "proxy_tokens", "calls"} <= tables


def test_second_startup_is_a_no_op(tmp_path):
    path = tmp_path / "s.sqlite3"
    State(path).record_head("site", 1, "a", "alice")
    state = State(path)
    assert not state.record_head("site", 1, "a", "alice")


def test_jobs_gain_the_resume_columns(tmp_path):
    """Story 3.2 D4: migration 10 on a database at version 9."""
    path = tmp_path / "s.sqlite3"
    db = sqlite3.connect(path)
    for number, script in enumerate(MIGRATIONS[:9], start=1):
        db.executescript(script)
        db.execute(f"PRAGMA user_version = {number}")
    db.execute(
        "INSERT INTO jobs (repo, pr, head_sha, base_sha, author, state,"
        " estimate_usd, changed_lines, triage_json, enqueued_at)"
        " VALUES ('site', 1, 'a', 'b', 'alice', 'paused', 1, 1, '{}', 'now')"
    )
    db.commit()
    db.close()
    state = State(path)
    row = state.db.execute(
        "SELECT review_dir, session_id, resumes, resume_from FROM jobs"
    ).fetchone()
    assert tuple(row) == (None, None, 0, None)


def test_migration_13_adds_the_final_turn_marks_to_proxy_tokens():
    """E7 contracts: `final_due_at` and `final_open_at`, NULL until set."""
    state = State(":memory:")
    columns = {
        row["name"]: row for row in state.db.execute("PRAGMA table_info(proxy_tokens)")
    }
    for name in ("final_due_at", "final_open_at"):
        assert columns[name]["type"] == "TEXT"
        assert columns[name]["dflt_value"] is None


def test_migration_14_keys_posts_by_rerun():
    """E7 contracts, story 7.6 D11: one authorized command, one new review."""
    from datetime import UTC, datetime

    state = State(":memory:")
    now = datetime.now(UTC)
    state.save_post("r", 1, "a", "review", 7, now)
    state.save_post("r", 1, "a", "review", None, now, rerun=1)
    assert state.get_post("r", 1, "a", "review")["github_id"] == 7
    assert state.get_post("r", 1, "a", "review", rerun=1)["state"] == "pending"
    state.discard_pending_post("r", 1, "a", "review", rerun=1)
    assert state.get_post("r", 1, "a", "review", rerun=1) is None
    columns = {row["name"] for row in state.db.execute("PRAGMA table_info(jobs)")}
    assert {"reruns", "rerun_comment_id"} <= columns


def test_migration_14_carries_existing_posts(tmp_path):
    path = tmp_path / "s.sqlite3"
    db = sqlite3.connect(path)
    for number, script in enumerate(MIGRATIONS[:13], start=1):
        db.executescript(script)
        db.execute(f"PRAGMA user_version = {number}")
    db.execute("INSERT INTO posts VALUES ('r', 1, 'a', 'review', 'done', 7, 't', 't')")
    db.commit()
    db.close()
    state = State(path)
    row = state.get_post("r", 1, "a", "review")
    assert (row["state"], row["github_id"]) == ("done", 7)


def test_migration_18_restarts_after_interruption(tmp_path):
    path = tmp_path / "s.sqlite3"
    with closing(sqlite3.connect(path)) as db:
        db.executescript("\n".join(MIGRATIONS[:17]))
        db.execute("PRAGMA user_version = 17")
        db.execute(
            "INSERT INTO jobs (repo, pr, head_sha, base_sha, author, state,"
            " estimate_usd, changed_lines, triage_json, enqueued_at)"
            " VALUES ('site', 1, 'a', 'b', 'alice', 'running', 1, 1, '{}', 'now')"
        )
        db.commit()

    # Stop before SQLite writes the version, without letting Python clean up.
    upgrade = dedent("""\
        import os
        import sqlite3
        import sys

        from columba.controller.state import State

        connect = sqlite3.connect

        def interrupt_version_write(statement):
            if " ".join(statement.split()).rstrip(";") == "PRAGMA user_version = 18":
                os._exit(42)

        def connect_with_interrupt(*args, **kwargs):
            db = connect(*args, **kwargs)
            db.set_trace_callback(interrupt_version_write)
            return db

        sqlite3.connect = connect_with_interrupt
        State(sys.argv[1])
        """)
    result = subprocess.run([sys.executable, "-c", upgrade, str(path)], timeout=10)
    assert result.returncode == 42

    with closing(State(path).db) as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == len(MIGRATIONS)
        row = db.execute("SELECT state, worker_retries FROM jobs").fetchone()
        assert tuple(row) == ("running", 0)


def test_connections_wait_for_a_busy_database(tmp_path):
    """Workers, the poll loop and the proxy share the file: a connection
    waits out a writer slowed by the disk instead of failing in 5 s."""
    state = State(tmp_path / "s.sqlite3")
    busy_ms = state.db.execute("PRAGMA busy_timeout").fetchone()[0]
    assert busy_ms == BUSY_TIMEOUT_SECONDS * 1000 >= 30_000


def test_a_latency_sensitive_connection_keeps_a_short_wait(tmp_path):
    """The stop reads (read again) and the proxy's single thread must not
    wait 30 s for a lock."""
    from columba.controller.state import (
        PROXY_BUSY_TIMEOUT_SECONDS,
        STOP_READ_TIMEOUT_SECONDS,
    )

    assert STOP_READ_TIMEOUT_SECONDS <= PROXY_BUSY_TIMEOUT_SECONDS <= 5
    state = State(tmp_path / "s.sqlite3", timeout=STOP_READ_TIMEOUT_SECONDS)
    busy_ms = state.db.execute("PRAGMA busy_timeout").fetchone()[0]
    assert busy_ms == STOP_READ_TIMEOUT_SECONDS * 1000
