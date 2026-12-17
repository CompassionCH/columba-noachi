import json
import os

import pytest

from columba import phases
from columba.controller.state import State
from columba.phases import Event, PhaseError

T0 = "2026-11-25T10:00:00+00:00"


def db():
    return State(":memory:").db


def test_event_line_round_trips():
    event = Event("test", phases.now(), phases.now(), "pass", "T1")
    events, problems = phases.read_events(phases.event_line(event).encode())
    assert events == [event]
    assert problems == []


@pytest.mark.parametrize(
    "data, problem",
    [
        ({"phase": "lunch", "started_at": "2026-11-25T10:00:00+00:00"}, "phase"),
        ({"phase": "test", "started_at": "yesterday"}, "started_at"),
        ({"phase": "test", "started_at": "2026-11-25T10:00:00"}, "time zone"),
        (
            {
                "phase": "test",
                "started_at": "2026-11-25T10:00:01+00:00",
                "finished_at": "2026-11-25T10:00:00+00:00",
            },
            "before",
        ),
        (
            {"phase": "test", "started_at": T0, "outcome": "meh"},
            "outcome",
        ),
        (
            {
                "phase": "test",
                "started_at": "2026-11-25T10:00:00+00:00",
                "case_id": "Jane Doe",
            },
            "case_id",
        ),
        ({"phase": "test", "started_at": T0, "x": 1}, "fields"),
        ({"started_at": "2026-11-25T10:00:00+00:00"}, "missing"),
    ],
)
def test_read_events_refuses_bad_lines_without_echoing_values(data, problem):
    events, problems = phases.read_events(json.dumps(data).encode())
    assert events == []
    assert len(problems) == 1 and problem in problems[0]
    assert "Jane" not in problems[0] and "lunch" not in problems[0]


def test_read_events_caps_the_number_of_lines():
    line = phases.event_line(Event("test", phases.now()))
    events, problems = phases.read_events(
        (line + "x\n" * (2 * phases.MAX_EVENTS + 3)).encode()
    )
    assert len(events) == 1
    assert len(problems) == 2 * phases.MAX_EVENTS
    assert "more than" in problems[-1]


def test_a_step_is_one_event_from_its_start_to_its_end(tmp_path):
    """Story 9.4 D2: what runs now can be read, and no step counts twice."""

    def read():
        raw = (tmp_path / phases.EVENTS_FILE).read_bytes()
        events, problems = phases.read_events(raw)
        assert problems == []
        return events

    with phases.step(tmp_path, "install", "scratch") as ended:
        (running,) = read()
        assert (running.finished_at, running.outcome) == (None, None)
        ended("ok")
    with (
        pytest.raises(RuntimeError),
        phases.step(tmp_path, "test", "T1"),
    ):
        raise RuntimeError("boom")
    with phases.step(tmp_path, "upgrade", "anon") as ended:
        ended("stack_failed")  # an outcome of odoo-env's the table has not
    first, test, last = read()
    assert (first.phase, first.case_id, first.outcome) == ("install", "scratch", "ok")
    assert first.started_at == running.started_at and first.finished_at is not None
    assert (test.phase, test.case_id, test.outcome) == ("test", "T1", "failed")
    assert (last.phase, last.outcome) == ("upgrade", "failed")


def test_an_ended_step_is_not_ended_again():
    ended = Event("test", T0, "2026-11-25T10:01:00+00:00", "ok", "T1")
    later = Event("test", T0, "2026-11-25T11:00:00+00:00", "ok", "T1")
    lines = phases.event_line(ended) + phases.event_line(later)
    events, problems = phases.read_events(lines.encode())
    assert events == [ended]
    assert problems == ["line 2: already ended"]


def test_recording_a_step_never_fails_it(tmp_path):
    """The container's files may be anything: a link, a FIFO, no directory."""
    outside = tmp_path / "outside"
    for name in ("link", "fifo", "missing"):
        out = tmp_path / name
        if name != "missing":
            out.mkdir()
        if name == "link":
            (out / phases.EVENTS_FILE).symlink_to(outside)
        if name == "fifo":
            os.mkfifo(out / phases.EVENTS_FILE)
        with phases.step(out, "install", "scratch") as ended:
            ended("ok")
    with phases.step(tmp_path, "install", "not a database") as ended:
        ended("ok")
    assert not outside.exists()
    assert not (tmp_path / phases.EVENTS_FILE).exists() or (
        (tmp_path / phases.EVENTS_FILE).read_bytes() == b""
    )


@pytest.mark.parametrize(
    "phase", ["lunch", "handover", "clone", "tours", "browser_case"]
)
def test_event_line_refuses_an_unknown_phase(phase):
    """Story 7.8: the two-phase path's phases are gone."""
    with pytest.raises(PhaseError):
        phases.event_line(Event(phase, phases.now()))


@pytest.mark.parametrize("case_id", ["T1.test_contact_us", "B1", "T1@both_ch"])
def test_a_two_phase_case_id_is_refused(case_id):
    with pytest.raises(PhaseError):
        phases.event_line(Event("test", phases.now(), case_id=case_id))


def test_timed_records_ok_failed_and_a_kept_outcome():
    conn = db()
    with phases.timed(conn, "r1", "prepare"):
        pass
    with pytest.raises(RuntimeError), phases.timed(conn, "r1", "publish"):
        raise RuntimeError("boom")
    with phases.timed(conn, "r1", "environment") as row:
        phases.finish(conn, row, "blocked")
    rows = conn.execute(
        "SELECT phase, outcome, finished_at IS NOT NULL FROM phases ORDER BY id"
    ).fetchall()
    assert [tuple(r) for r in rows] == [
        ("prepare", "ok", 1),
        ("publish", "failed", 1),
        ("environment", "blocked", 1),
    ]
