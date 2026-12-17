"""Story 2.6, D6: `columba stats` on a seeded state database."""

from __future__ import annotations

from contextlib import closing
from dataclasses import replace

from columba import cli, phases
from columba.controller import stats
from columba.controller.state import State

T0 = "2026-11-25T10:00:00.000+00:00"


def at(seconds: float) -> str:
    minutes, rest = divmod(seconds, 60)
    return f"2026-11-25T10:{int(minutes):02d}:{rest:06.3f}+00:00"


def seed(db, review_id="r1", offset=0):
    def phase(name, start, end, outcome="ok", case_id=None):
        phases.record(
            db,
            review_id,
            phases.Event(name, at(offset + start), at(offset + end), outcome, case_id),
        )

    def call(start, cost, state="settled"):
        db.execute(
            "INSERT INTO calls (review_id, endpoint, state, started_at, cost_usd)"
            " VALUES (?, '/v1/messages', ?, ?, ?)",
            (review_id, state, at(offset + start), cost),
        )
        db.commit()

    phase("queue", 0, 5)
    phase("review", 5, 300)
    phase("upgrade", 310, 400, "ok", "anon")
    phase("test", 312, 353, "pass", "T1")
    phase("rehearsal", 400, 520)
    phase("install", 405, 500, "cancelled", "scratch")
    phase("publish", 530, 535)
    call(10, 0.25)
    call(200, 0.10, "incomplete")
    call(250, 0.05, "pending")  # not spent yet: never counted
    call(450, 0.20)  # inside rehearsal and install
    call(600, 9.0, "settled")  # after every phase: only the total


def test_a_resumed_review_shows_each_attempt_under_its_review_id():
    """Story 3.2 D7."""
    state = State(":memory:")
    seed(state.db)
    phases.record(state.db, "r1", phases.Event("resume", at(700), at(700), "ok"))
    phases.record(state.db, "r1", phases.Event("review", at(701), at(800), "ok"))
    lines = stats.review_report(state.db, "r1")
    assert lines[0] == "Review r1 (UTC), 2 attempts"
    order = [line.split()[0] for line in lines[2:]]
    assert order[-4:] == ["publish", "resume", "review", "total"]


def test_a_review_report_has_each_phase_its_cases_and_cost_per_window():
    state = State(":memory:")
    seed(state.db)
    lines = stats.review_report(state.db, "r1")
    assert lines[0] == "Review r1 (UTC)"
    body = "\n".join(lines)
    rows = {
        line.split()[0]
        + (" " + line.split()[1] if line.startswith("    ") else ""): line
        for line in lines[2:]
    }
    assert "0.3500 $" in rows["review"]  # 0.25 settled + 0.10 incomplete
    assert "295.0 s" in rows["review"]
    assert "0.2000 $" in rows["rehearsal"]
    install = rows["install scratch"]
    assert "0.2000 $" in install and "cancelled" in install
    assert len({len(line) for line in rows.values()}) == 1  # the columns line up
    assert "41.0 s" in rows["test T1"]
    # cases sit right under their phase
    order = [line.split()[0] for line in lines[2:]]
    assert order == [
        "queue",
        "review",
        "upgrade",
        "test",
        "rehearsal",
        "install",
        "publish",
        "total",
    ]
    assert "535.0 s" in rows["total"] and "9.5500 $" in rows["total"]
    assert "0.05" not in body


def test_the_summary_over_the_last_reviews():
    state = State(":memory:")
    seed(state.db, "r1")
    seed(state.db, "r2", offset=1000)
    seed(state.db, "r3", offset=2000)
    lines = stats.summary(state.db, 2)
    assert lines[0] == "Last 2 reviews (UTC)"
    assert lines[1].split()[0] == "r3" and lines[2].split()[0] == "r2"
    review = next(line for line in lines if line.split()[:1] == ["review"])
    assert review.split()[1:] == ["2", "295.0", "s", "295.0", "s", "0.3500", "$"]


def test_the_summary_keeps_phases_from_before_the_live_session():
    state = State(":memory:")
    seed(state.db, "r1")
    state.db.execute(
        "INSERT INTO phases (review_id, phase, case_id, started_at, finished_at,"
        " outcome) VALUES ('r0', 'handover', NULL, ?, ?, 'ok')",
        (at(100), at(150)),
    )
    state.db.commit()
    lines = stats.summary(state.db, 5)
    names = [line.split()[0] for line in lines if line.startswith("  ")]
    assert "handover" in names
    assert names.index("handover") > names.index("review")


def test_the_cli_prints_stats(cfg, tmp_path, capsys, monkeypatch):
    cfg = replace(cfg, state_dir=tmp_path / "state")
    assert cli.cmd_stats(cfg, None, 10) == 0
    assert "No phases recorded yet." in capsys.readouterr().out
    state = State(cfg.db_path)
    with closing(state.db):
        seed(state.db)
    assert cli.cmd_stats(cfg, "r1", 10) == 0
    assert "Review r1 (UTC)" in capsys.readouterr().out
    assert cli.cmd_stats(cfg, None, 10) == 0
    assert "Last 1 reviews (UTC)" in capsys.readouterr().out
    monkeypatch.setattr(cli.config_mod, "load", lambda path: cfg)
    assert cli.main(["stats", "--review", "nope"]) == 0
    assert "No phases recorded for review nope." in capsys.readouterr().out


def test_a_call_in_the_first_second_of_a_phase_counts_there():
    state = State(":memory:")
    db = state.db
    for name, start, end in (("review", 5.3, 9.7), ("check", 9.8, 12.0)):
        phases.record(db, "r1", phases.Event(name, at(start), at(end), "ok"))
    for second, cost in ((5, 1.0), (9, 0.5), (12, 2.0)):
        db.execute(
            "INSERT INTO calls (review_id, endpoint, state, started_at, cost_usd)"
            " VALUES ('r1', '/v1/messages', 'settled', ?, ?)",
            (f"2026-11-25T10:00:{second:02d}+00:00", cost),
        )
    db.commit()
    found = {row.phase: row.cost for row in stats.rows(db, "r1")}
    # whole seconds, start inclusive, end exclusive: 10:00:09 is in check
    assert found == {"review": 1.0, "check": 0.5}
