import sqlite3

from columba.controller.state import MIGRATIONS, State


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
