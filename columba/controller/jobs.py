"""A review job: one PR head waiting for, running, or done with a review.

Shared by the queue (story 1.4c), the money rules (story 1.5) and the
controller loop. The table is migration 5 in `state.py`; this module only
names its rows. The queue owns the transitions.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import StrEnum
from typing import Any

from columba.controller.state import State

# A job's mode for `review-local --sha` (story 6.1): a past commit of a PR
# reviewed for comparison; nothing is posted and the controller never claims it.
REPLAY = "replay"


class JobState(StrEnum):
    QUEUED = "queued"  # admitted by nobody yet, or admitted and waiting for a slot
    WAITING_FUNDS = "waiting_funds"  # FR32: the monthly cap has no room for it
    WAITING_OK = "waiting_ok"  # FR34: above the gate, needs `/columba go <sha>`
    RUNNING = "running"
    DONE = "done"  # a result was published (or held) for this head
    SUPERSEDED = "superseded"  # FR11: a newer head of the PR replaced it
    CANCELLED = "cancelled"  # FR40: the PR was merged or closed
    FAILED = "failed"  # could not finish; the reason says why
    # FR35: the runaway guard stopped it (stays paused), or Columba stopped
    # while it ran after spending (resumes on its own, story 3.2)
    PAUSED = "paused"


# States in which a job still waits for or holds a review slot.
OPEN_STATES = frozenset(
    {JobState.QUEUED, JobState.WAITING_FUNDS, JobState.WAITING_OK, JobState.RUNNING}
)
# Unfinished work: open jobs plus paused ones. A newer head or a closed PR
# ends these too; paused jobs never take a slot.
UNFINISHED_STATES = OPEN_STATES | {JobState.PAUSED}


@dataclass(frozen=True)
class Job:
    id: int
    repo: str  # short name, as in the config (e.g. compassion-website)
    pr: int
    head_sha: str
    base_sha: str
    author: str
    state: JobState
    reason: str | None
    estimate_usd: float
    changed_lines: int
    triage: dict[str, Any]
    review_id: str | None
    enqueued_at: str
    started_at: str | None
    finished_at: str | None
    budget_usd: float | None = None  # reserved at claim: the token's budget
    stop_reason: str | None = None  # set while a running job must stop
    superseded_by: str | None = None  # full SHA of the head that replaced it
    # Story 3.2: the checkpoint of an interrupted review and its resumes.
    review_dir: str | None = None  # the directory of its last launch
    session_id: str | None = None  # the Agent SDK session the runner reported
    resumes: int = 0  # resumed attempts so far (the attempt is resumes + 1)
    resume_from: str | None = None  # publish | phase_b | session | start
    mode: str | None = None  # None, or REPLAY (story 6.1)
    # Story 7.6 D11: fresh reviews of a head published unfinished, and the
    # `/columba go <sha>` comment that bought the current one.
    reruns: int = 0
    rerun_comment_id: int | None = None
    # Milestone 2 (V4): its review was published unfinished (a rerun may
    # reopen it), whatever its reason's text says.
    published_unfinished: bool = False
    worker_retries: int = 0
    # Story 8.1: the branch the PR targets (None on an older row), and the
    # tip of it the review runs on, read at its first claim. `base_sha` is
    # the base GitHub records for the PR.
    base_ref: str | None = None
    review_base: str | None = None
    # Story 8.2: not before this time (D1); what its review was launched on
    # (D12); the newer head it may still finish and publish before (D3).
    runnable_at: str | None = None
    head_repo: str | None = None
    head_ref: str | None = None
    pushed_by: str | None = None
    pushed_at: str | None = None
    overtaken_by: str | None = None

    @classmethod
    def from_row(cls, row: Any) -> Job:
        return cls(
            id=int(row["id"]),
            repo=row["repo"],
            pr=int(row["pr"]),
            head_sha=row["head_sha"],
            base_sha=row["base_sha"],
            author=row["author"],
            state=JobState(row["state"]),
            reason=row["reason"],
            estimate_usd=float(row["estimate_usd"]),
            changed_lines=int(row["changed_lines"]),
            triage=json.loads(row["triage_json"]),
            review_id=row["review_id"],
            enqueued_at=row["enqueued_at"],
            started_at=row["started_at"],
            finished_at=row["finished_at"],
            budget_usd=row["budget_usd"],
            stop_reason=row["stop_reason"],
            superseded_by=row["superseded_by"],
            review_dir=row["review_dir"],
            session_id=row["session_id"],
            resumes=int(row["resumes"]),
            resume_from=row["resume_from"],
            mode=row["mode"],
            reruns=int(row["reruns"]),
            rerun_comment_id=row["rerun_comment_id"],
            published_unfinished=bool(row["published_unfinished"]),
            worker_retries=int(row["worker_retries"]),
            base_ref=row["base_ref"],
            review_base=row["review_base"],
            runnable_at=row["runnable_at"],
            head_repo=row["head_repo"],
            head_ref=row["head_ref"],
            pushed_by=row["pushed_by"],
            pushed_at=row["pushed_at"],
            overtaken_by=row["overtaken_by"],
        )

    def settling(self, now: datetime) -> bool:
        """Story 8.2 D1: whether its branch must stay quiet a while longer."""
        return (
            self.runnable_at is not None
            and datetime.fromisoformat(self.runnable_at) > now
        )

    def ran_for(self, now: datetime) -> timedelta:
        """How long the current claim has run."""
        if self.started_at is None:
            return timedelta(0)
        return now - datetime.fromisoformat(self.started_at)


def load_job(state: State, job_id: int) -> Job | None:
    row = state.db.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
    return Job.from_row(row) if row else None


def load_jobs(state: State, states: frozenset[JobState] | None = None) -> list[Job]:
    """Jobs in enqueue order, optionally only those in `states`."""
    if states is None:
        rows = state.db.execute(
            "SELECT * FROM jobs ORDER BY enqueued_at, id"
        ).fetchall()
    else:
        marks = ",".join("?" * len(states))
        rows = state.db.execute(
            f"SELECT * FROM jobs WHERE state IN ({marks}) ORDER BY enqueued_at, id",
            tuple(str(s) for s in states),
        ).fetchall()
    return [Job.from_row(r) for r in rows]
