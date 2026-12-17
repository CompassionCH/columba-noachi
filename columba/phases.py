"""How long each phase of a review took (PRD Decisions Log 2026-11-25).

The controller records its own steps in the `phases` table (migration 8).
The runner writes the steps it runs inside the container to
`out/phases.jsonl`, one JSON object per line: a step that takes minutes when
it starts and again when it ends (`step`), which `read_events` joins. The
controller reads them during the run for the check's page (story 9.4) and
imports them after it. Phase names and outcomes come from the fixed lists
below, case IDs from fixed shapes: no free text, so a phase row can be shown
anywhere.

Cost per phase is not stored: it is the cost of the proxy `calls` of the
review whose `started_at` falls in the phase's window.
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
import stat
from collections.abc import Callable, Iterator
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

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
# Steps the runner times inside the container. Those with a case_id are one
# Odoo run each, on a database (`anon`, `scratch`) or of a test (`T<n>`).
LIVE_CONTAINER_PHASES = (
    "reading",  # from the session's start to the static gate's opening (9.4)
    "catch_up",  # odoo-bin -u of the installed modules behind the stack (2.7)
    "upgrade",  # odoo-bin -u/-i of the PR's modules, --stop-after-init
    "install",  # scratch installed from nothing
    "fixtures",  # the fixture script on scratch
    "rehearsal",  # the migration rehearsal's upgrade, from the base to the PR
    "order",  # a deploy order's upgrade, after the install at the base
    "test",  # one `odoo-env test` invocation (case_id T<n>)
    "final_turn",  # recorded once the interrupt has returned (story 7.5)
    "wait_tasks",  # the session held open for the tasks it left running
)
CONTROLLER_PHASES = LIVE_CONTROLLER_PHASES
CONTAINER_PHASES = LIVE_CONTAINER_PHASES
PHASES = CONTROLLER_PHASES + CONTAINER_PHASES
OUTCOMES = ("ok", "failed", "timeout", "cancelled", "stack_failed")
OUTCOMES += ("skipped", "blocked", "pass", "fail", "missing")

EVENTS_FILE = "phases.jsonl"
MAX_EVENTS = 500
MAX_LINE_BYTES = 512
# An `odoo-env test` invocation or a database (E7).
CASE_ID = re.compile(r"^(T[0-9]{1,4}|anon|scratch)$")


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


def append(out: Path, event: Event) -> None:
    """Add a line to out/phases.jsonl (the runner's side), never through a
    link. Best effort: recording never fails or delays a step."""
    flags = os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK
    with suppress(OSError, PhaseError):
        fd = os.open(out / EVENTS_FILE, flags, 0o644)
        try:
            if stat.S_ISREG(os.fstat(fd).st_mode):
                os.write(fd, event_line(event).encode())
        finally:
            os.close(fd)


@contextmanager
def step(out: Path, phase: str, case_id: str) -> Iterator[Callable[[str], None]]:
    """Record a step of the container when it starts and when it ends. The
    block gives its outcome to what this yields; `failed` without one."""
    started, outcome = now(), "failed"

    def ended(value: str) -> None:
        nonlocal outcome
        outcome = value if value in OUTCOMES else "failed"

    append(out, Event(phase, started, case_id=case_id))
    try:
        yield ended
    finally:
        append(out, Event(phase, started, now(), outcome, case_id))


def read_events(raw: bytes) -> tuple[list[Event], list[str]]:
    """Parse out/phases.jsonl (the controller's side): one event per step,
    without `finished_at` while only its start was written. Returns the valid
    events and one problem per refused line, by line number and field only."""
    events: dict[tuple[str, str, str | None], Event] = {}
    problems: list[str] = []
    for number, line in enumerate(raw.splitlines(), start=1):
        if not line.strip():
            continue
        if number > 2 * MAX_EVENTS:  # a start and an end each
            problems.append(f"line {number}: more than {2 * MAX_EVENTS} lines")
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
            event = check(Event(**data))
        except TypeError:
            problems.append(f"line {number}: missing fields")
            continue
        except PhaseError as e:
            problems.append(f"line {number}: {e}")
            continue
        key = (event.phase, event.started_at, event.case_id)
        if key in events and events[key].finished_at is not None:
            problems.append(f"line {number}: already ended")
            continue
        events[key] = event
    return list(events.values()), problems


def record(db: sqlite3.Connection, review_id: str, *events: Event) -> int:
    """Insert one row per event, in one transaction; returns the last id."""
    last = 0
    with db:
        for event in events:
            check(event)
            cursor = db.execute(
                "INSERT INTO phases (review_id, phase, case_id, started_at,"
                " finished_at, outcome) VALUES (?, ?, ?, ?, ?, ?)",
                (
                    review_id,
                    event.phase,
                    event.case_id,
                    event.started_at,
                    event.finished_at,
                    event.outcome,
                ),
            )
            last = int(cursor.lastrowid or 0)
    return last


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
