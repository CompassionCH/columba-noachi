import json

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


def test_read_events_caps_the_number_of_events():
    line = phases.event_line(Event("test", phases.now()))
    events, problems = phases.read_events((line * (phases.MAX_EVENTS + 3)).encode())
    assert len(events) == phases.MAX_EVENTS
    assert problems and "more than" in problems[0]


@pytest.mark.parametrize("phase", ["lunch", "handover", "clone", "tours", "tour"])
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
