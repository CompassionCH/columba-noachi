"""How long each phase of a review took (PRD Decisions Log 2026-11-25).

The controller records its own steps in the `phases` table (migration 8).
The runner writes the steps it runs inside the container to
`out/phases.jsonl`, one JSON object per line made by `event_line`; the
controller imports them after the run with `read_events`. Phase names and
outcomes come from the fixed lists below, case IDs from the E2E plan: no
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

# Steps the controller times itself.
CONTROLLER_PHASES = (
    "queue",  # enqueued -> claimed (from the jobs row)
    "prepare",  # worktrees, job.json
    "review",  # phase A in the container: the agent's code review and plan
    "handover",  # freeze phase A, clone, write the Odoo config, join the network
    "clone",  # the clone alone (CREATE DATABASE ... TEMPLATE), inside handover
    "check",  # validate result files, guard, verdict
    "publish",  # the review and the check on GitHub
    "cleanup",  # drop the clone and the role, remove the container
    "resume",  # an interrupted review claimed again: its next attempt (3.2)
    "environment",  # E7: companions, both databases, wiring, env/ (story 7.2)
)
# Steps the runner times inside the container (phase B).
CONTAINER_PHASES = (
    "catch_up",  # odoo-bin -u of the installed modules behind the stack (2.7)
    "upgrade",  # odoo-bin -u/-i of the PR's modules, --stop-after-init
    "contexts",  # the company contexts' users and companies (5.5)
    "tours",  # the whole tour run
    "tour",  # one tour test method (case_id T<n>.<method>[@<context>])
    "odoo_start",  # the server until /web/login answers
    "browser",  # the agent's whole browser session
    "browser_case",  # one planned browser check (case_id B<n>[@<context>])
    # E7 (ADR 0011): the live session's steps; case_id names the database
    # (`anon`, `scratch`), the invocation (`T<n>`) or the case (`E<n>`).
    "bring_up",  # the background bring-up of one database
    "rehearsal",  # the migration rehearsal on scratch
    "test",  # one `odoo-env test` invocation (case_id T<n>)
    "final_turn",  # recorded once the interrupt has returned (story 7.5)
)
# The phases of a live session (E7); story 7.8 drops the others: the
# controller's `handover` and `clone`, the container's `contexts`, `tours`,
# `tour` and `browser`.
LIVE_CONTROLLER_PHASES = (
    "queue",
    "prepare",
    "environment",
    "review",  # the whole session
    "check",
    "publish",
    "cleanup",
    "resume",
)
LIVE_CONTAINER_PHASES = (
    "bring_up",
    "catch_up",
    "rehearsal",
    "upgrade",
    "odoo_start",
    "test",
    "browser_case",  # one case of e2e.json (case_id E<n>)
    "final_turn",
)
PHASES = CONTROLLER_PHASES + CONTAINER_PHASES
OUTCOMES = ("ok", "failed", "timeout", "skipped", "blocked", "pass", "fail", "missing")

EVENTS_FILE = "phases.jsonl"
MAX_EVENTS = 500
MAX_LINE_BYTES = 512
CASE_ID = re.compile(
    r"^[TB][0-9]{1,2}(\.[A-Za-z_][A-Za-z0-9_]{0,80})?"
    r"(@(ch_only|pl_only|both_ch|both_pl))?$"  # story 5.5: a company context
    # E7: an `odoo-env test` invocation, a case of e2e.json, a database
    r"|^T[0-9]{1,4}$|^E[0-9]{1,3}$|^(anon|scratch)$"
)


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
