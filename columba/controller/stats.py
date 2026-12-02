"""`columba stats`: where a review's time and money go (story 2.6, D6).

Reads the `phases` and `calls` tables only. A phase's cost is the cost of
the review's settled and incomplete calls that started inside its window
(an incomplete call's `cost_usd` is its booked cost: its usage seen or its
reservation).
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from datetime import datetime
from statistics import median

from columba.phases import PHASES

# Per-case phases, shown under the phase that runs them.
CASE_PARENT = {"tour": "tours", "browser_case": "browser"}


@dataclass(frozen=True)
class Row:
    phase: str
    case_id: str | None
    started: datetime
    finished: datetime | None
    outcome: str | None
    cost: float

    @property
    def seconds(self) -> float | None:
        if self.finished is None:
            return None
        return (self.finished - self.started).total_seconds()


def _time(value: str) -> datetime:
    return datetime.fromisoformat(value)


def _second(value: datetime) -> datetime:
    return value.replace(microsecond=0)


def _calls(db: sqlite3.Connection, review_id: str) -> list[tuple[datetime, float]]:
    rows = db.execute(
        "SELECT started_at, cost_usd FROM calls WHERE review_id = ?"
        " AND state IN ('settled', 'incomplete')",
        (review_id,),
    )
    return [(_time(started), float(cost or 0)) for started, cost in rows]


def rows(db: sqlite3.Connection, review_id: str) -> list[Row]:
    calls = _calls(db, review_id)
    found = []
    for phase, case_id, started_at, finished_at, outcome in db.execute(
        "SELECT phase, case_id, started_at, finished_at, outcome FROM phases"
        " WHERE review_id = ? ORDER BY started_at, id",
        (review_id,),
    ):
        started = _time(started_at)
        finished = _time(finished_at) if finished_at else None
        # calls are stamped to the second, phases to the millisecond: compare
        # on whole seconds, start inclusive, end exclusive
        low = _second(started)
        high = None if finished is None else _second(finished)
        cost = sum(
            amount
            for when, amount in calls
            if low <= _second(when) and (high is None or _second(when) < high)
        )
        found.append(Row(phase, case_id, started, finished, outcome, cost))
    return found


def _seconds(value: float | None) -> str:
    return "-" if value is None else f"{value:.1f} s"


def _usd(value: float) -> str:
    return f"{value:.4f} $"


def _ordered(found: list[Row]) -> list[Row]:
    """Each case row right under the last row of its parent phase."""
    ordered: list[Row] = []
    cases = [row for row in found if row.phase in CASE_PARENT]
    for row in found:
        if row.phase in CASE_PARENT:
            continue
        ordered.append(row)
        ordered.extend(
            case
            for case in cases
            if CASE_PARENT[case.phase] == row.phase
            and case.started >= row.started
            and (row.finished is None or case.started <= row.finished)
        )
    shown = {id(row) for row in ordered}
    ordered.extend(row for row in cases if id(row) not in shown)  # no parent row
    return ordered


def review_report(db: sqlite3.Connection, review_id: str) -> list[str]:
    found = rows(db, review_id)
    if not found:
        return [f"No phases recorded for review {review_id}."]
    # story 3.2 D7: a resumed review's attempts, under the same review id
    attempts = 1 + sum(row.phase == "resume" for row in found)
    title = f"Review {review_id} (UTC)"
    if attempts > 1:
        title += f", {attempts} attempts"
    lines = [
        title,
        f"  {'phase':<30} {'start':<8} {'duration':>10} {'outcome':<8} {'cost':>10}",
    ]
    for row in _ordered(found):
        name = row.phase if row.case_id is None else f"  {row.phase} {row.case_id}"
        lines.append(
            f"  {name:<30} {row.started:%H:%M:%S} {_seconds(row.seconds):>10}"
            f" {row.outcome or '-':<8} {_usd(row.cost):>10}"
        )
    start = min(row.started for row in found)
    ends = [row.finished for row in found if row.finished is not None]
    wall = (max(ends) - start).total_seconds() if ends else None
    total = sum(amount for _, amount in _calls(db, review_id))
    lines.append(
        f"  {'total':<30} {start:%H:%M:%S} {_seconds(wall):>10} {'':<8}"
        f" {_usd(total):>10}"
    )
    return lines


def last_reviews(db: sqlite3.Connection, count: int) -> list[str]:
    """The `count` reviews whose first phase started last, newest first."""
    return [
        review_id
        for (review_id,) in db.execute(
            "SELECT review_id FROM phases GROUP BY review_id"
            " ORDER BY MIN(started_at) DESC LIMIT ?",
            (count,),
        )
    ]


def summary(db: sqlite3.Connection, count: int) -> list[str]:
    reviews = last_reviews(db, count)
    if not reviews:
        return ["No phases recorded yet."]
    lines = [f"Last {len(reviews)} reviews (UTC)"]
    by_phase: dict[str, list[Row]] = {}
    for review_id in reviews:
        found = rows(db, review_id)
        start = min(row.started for row in found)
        ends = [row.finished for row in found if row.finished is not None]
        wall = (max(ends) - start).total_seconds() if ends else None
        cost = sum(amount for _, amount in _calls(db, review_id))
        lines.append(
            f"  {review_id:<40} {start:%Y-%m-%d %H:%M} {_seconds(wall):>10}"
            f" {_usd(cost):>10}"
        )
        for row in found:
            by_phase.setdefault(row.phase, []).append(row)
    lines.extend(
        (
            "",
            f"  {'phase':<14} {'count':>5} {'median':>10} {'max':>10}"
            f" {'median cost':>12}",
        )
    )
    for phase in sorted(by_phase, key=lambda name: PHASES.index(name)):
        found = by_phase[phase]
        durations = [row.seconds for row in found if row.seconds is not None]
        lines.append(
            f"  {phase:<14} {len(found):>5}"
            f" {_seconds(median(durations) if durations else None):>10}"
            f" {_seconds(max(durations) if durations else None):>10}"
            f" {_usd(median(row.cost for row in found)):>12}"
        )
    return lines
