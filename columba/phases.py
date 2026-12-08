"""How long each phase of a review took (PRD Decisions Log 2026-11-25).

The controller records its own steps in the `phases` table (migration 8).
The runner writes the steps it runs inside the container to
`out/phases.jsonl`, one JSON object per line made by `event_line`; the
controller imports them after the run with `read_events`. Phase names and
outcomes come from the fixed lists below, case IDs from fixed shapes: no
free text, so a phase row can be shown anywhere.

Cost per phase is not stored: it is the cost of the proxy `calls` of the
review whose `started_at` falls in the phase's window.
"""

from __future__ import annotations

import json
import re
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime

# The phases of a live session (E7, ADR 0011). Steps the controller times
# itself:
LIVE_CONTROLLER_PHASES = (
    "queue",  # enqueued -> claimed (from the jobs row)
    "prepare",  # worktrees, job.json
    "environment",  # companions, both databases, wiring, env/ (story 7.2)
    "review",  # the whole session in the container
    "check",  # validate result files, guard, verdict
    "publish",  # the review and the check on GitHub
    "cleanup",  # remove the container, drop the databases and the role
    "resume",  # an interrupted review claimed again: its next attempt (3.2)
)
# Steps the runner times inside the container; case_id names the database
# (`anon`, `scratch`), the invocation (`T<n>`) or the case (`E<n>`).
LIVE_CONTAINER_PHASES = (
    "bring_up",  # the background bring-up of one database
    "catch_up",  # odoo-bin -u of the installed modules behind the stack (2.7)
    "rehearsal",  # the migration rehearsal on scratch
    "upgrade",  # odoo-bin -u/-i of the PR's modules, --stop-after-init
    "odoo_start",  # the server until /web/login answers
    "test",  # one `odoo-env test` invocation (case_id T<n>)
    "browser_case",  # one case of e2e.json (case_id E<n>)
    "final_turn",  # recorded once the interrupt has returned (story 7.5)
    "wait_tasks",  # the session held open for the tasks it left running
)
CONTROLLER_PHASES = LIVE_CONTROLLER_PHASES
CONTAINER_PHASES = LIVE_CONTAINER_PHASES
PHASES = CONTROLLER_PHASES + CONTAINER_PHASES
OUTCOMES = ("ok", "failed", "timeout", "skipped", "blocked", "pass", "fail", "missing")

EVENTS_FILE = "phases.jsonl"
MAX_EVENTS = 500
MAX_LINE_BYTES = 512
# An `odoo-env test` invocation, a case of e2e.json, a database (E7).
CASE_ID = re.compile(r"^(T[0-9]{1,4}|E[0-9]{1,3}|anon|scratch)$")


@dataclass(frozen=True)
class Event:
    phase: str
    started_at: str
    finished_at: str | None = None
    outcome: str | None = None
    case_id: str | None = None


class PhaseError(ValueError):
    pass


def now() -> str:
    """UTC, ISO 8601, milliseconds: the format of every phase timestamp."""
    return datetime.now(UTC).isoformat(timespec="milliseconds")


def _time(value: object, field: str) -> str:
    if not isinstance(value, str):
        raise PhaseError(f"{field}: not a string")
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        raise PhaseError(f"{field}: not an ISO 8601 time") from None
    if parsed.tzinfo is None:
        raise PhaseError(f"{field}: no time zone")
    return value


def check(event: Event) -> Event:
    """Return `event` if every field is allowed, else raise PhaseError
    naming the field (never its value)."""
    if event.phase not in PHASES:
        raise PhaseError("phase: unknown")
    _time(event.started_at, "started_at")
    if event.finished_at is not None:
        _time(event.finished_at, "finished_at")
        if datetime.fromisoformat(event.finished_at) < datetime.fromisoformat(
            event.started_at
        ):
            raise PhaseError("finished_at: before started_at")
    if event.outcome is not None and event.outcome not in OUTCOMES:
        raise PhaseError("outcome: unknown")
    if event.case_id is not None and (
        not isinstance(event.case_id, str) or not CASE_ID.fullmatch(event.case_id)
    ):
        raise PhaseError("case_id: not a plan case ID")
    return event


def event_line(event: Event) -> str:
    """One line of out/phases.jsonl, newline included (the runner's side)."""
    check(event)
    data = {k: v for k, v in event.__dict__.items() if v is not None}
    return json.dumps(data, separators=(",", ":")) + "\n"


def read_events(raw: bytes) -> tuple[list[Event], list[str]]:
    """Parse out/phases.jsonl (the controller's side). Returns the valid
    events and one problem per refused line, by line number and field only."""
    events: list[Event] = []
    problems: list[str] = []
    for number, line in enumerate(raw.splitlines(), start=1):
        if not line.strip():
            continue
        if len(events) >= MAX_EVENTS:
            problems.append(f"line {number}: more than {MAX_EVENTS} events")
            break
        if len(line) > MAX_LINE_BYTES:
            problems.append(f"line {number}: longer than {MAX_LINE_BYTES} bytes")
            continue
        try:
            data = json.loads(line)
        except (ValueError, RecursionError):
            problems.append(f"line {number}: not JSON")
            continue
        if not isinstance(data, dict) or set(data) - set(Event.__dataclass_fields__):
            problems.append(f"line {number}: unexpected fields")
            continue
        try:
            events.append(check(Event(**data)))
        except TypeError:
            problems.append(f"line {number}: missing fields")
        except PhaseError as e:
            problems.append(f"line {number}: {e}")
    return events, problems


def record(db: sqlite3.Connection, review_id: str, event: Event) -> int:
    """Insert one phase row; returns its id."""
    check(event)
    cursor = db.execute(
        "INSERT INTO phases (review_id, phase, case_id, started_at, finished_at,"
        " outcome) VALUES (?, ?, ?, ?, ?, ?)",
        (
            review_id,
            event.phase,
            event.case_id,
            event.started_at,
            event.finished_at,
            event.outcome,
        ),
    )
    db.commit()
    return int(cursor.lastrowid or 0)


def finish(db: sqlite3.Connection, row_id: int, outcome: str) -> None:
    """Close an open row; a row already finished keeps its outcome."""
    if outcome not in OUTCOMES:
        raise PhaseError("outcome: unknown")
    db.execute(
        "UPDATE phases SET finished_at = ?, outcome = ?"
        " WHERE id = ? AND finished_at IS NULL",
        (now(), outcome, row_id),
    )
    db.commit()


@contextmanager
def timed(
    db: sqlite3.Connection, review_id: str, phase: str, case_id: str | None = None
) -> Iterator[int]:
    """Time a controller step: the row is written when the step starts and
    finished `ok`, or `failed` if the block raises. The block may finish the
    row itself with another outcome (`finish`); that one is kept."""
    row_id = record(db, review_id, Event(phase, now(), case_id=case_id))
    try:
        yield row_id
    except BaseException:
        finish(db, row_id, "failed")
        raise
    finish(db, row_id, "ok")
