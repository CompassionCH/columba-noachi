"""The SQLite queue and its state transitions."""

from __future__ import annotations

import json
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime

from columba.controller.eligibility import PullHead
from columba.controller.jobs import (
    UNFINISHED_STATES,
    Job,
    JobState,
    load_job,
    load_jobs,
)
from columba.controller.ledger import TokenStore
from columba.controller.state import State
from columba.controller.triage import Triage, TriageIncomplete


def _stamp(now: datetime | None = None) -> str:
    return (now or datetime.now(UTC)).isoformat()


@contextmanager
def _write(state: State) -> Iterator[None]:
    with state.db:
        state.db.execute("BEGIN IMMEDIATE")
        yield


class Queue:
    def __init__(self, state: State):
        self.state = state

    def enqueue(self, head: PullHead, triage: Triage | TriageIncomplete) -> Job:
        incomplete = isinstance(triage, TriageIncomplete)
        now = _stamp()
        with _write(self.state):
            row = self.state.db.execute(
                "SELECT * FROM jobs WHERE repo = ? AND pr = ? AND head_sha = ?",
                (head.repo, head.number, head.head_sha),
            ).fetchone()
            if row is None:
                job_id = self.state.db.execute(
                    "INSERT INTO jobs (repo, pr, head_sha, base_sha, author, state,"
                    " reason, estimate_usd, changed_lines, triage_json, enqueued_at,"
                    " finished_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        head.repo,
                        head.number,
                        head.head_sha,
                        head.base_sha,
                        head.author,
                        JobState.FAILED if incomplete else JobState.QUEUED,
                        triage.reason if incomplete else None,
                        0 if incomplete else float(round(triage.estimate_usd, 6)),
                        0 if incomplete else triage.changed_lines,
                        json.dumps({} if incomplete else triage.to_json()),
                        now,
                        now if incomplete else None,
                    ),
                ).lastrowid
            else:
                job = Job.from_row(row)
                job_id = job.id
                if not incomplete and job.state in {
                    JobState.SUPERSEDED,
                    JobState.CANCELLED,
                }:
                    if self._has_spent(job):
                        self._set_state(
                            job, JobState.PAUSED, "interrupted after spending"
                        )
                    else:
                        self._requeue(job)
            for other in self._unfinished(head.repo, head.number):
                if other.id != job_id:
                    self._stop(other, JobState.SUPERSEDED, head.head_sha)

            job = load_job(self.state, job_id)
            assert job is not None
            return job

    def positions(self) -> dict[int, int]:
        return {
            job.id: position
            for position, job in enumerate(
                load_jobs(self.state, frozenset({JobState.QUEUED})), 1
            )
        }

    def set_state(
        self,
        job_id: int,
        state: JobState,
        reason: str | None = None,
        *,
        expect: JobState | None = None,
    ) -> bool:
        with _write(self.state):
            job = load_job(self.state, job_id)
            if job is None or job.state not in UNFINISHED_STATES:
                return False
            if expect is not None and job.state != expect:
                return False
            self._set_state(job, state, reason)
            return True

    def cancel_closed(self, open_prs: set[int], repo: str) -> None:
        """Apply the result of a complete, successful poll of this repo."""
        with _write(self.state):
            for job in self._unfinished(repo):
                if job.pr not in open_prs:
                    self._stop(job, JobState.CANCELLED, "PR closed")

    def stop_requested(self, job_id: int) -> str | None:
        row = self.state.db.execute(
            "SELECT stop_reason FROM jobs WHERE id = ?", (job_id,)
        ).fetchone()
        return row[0] if row is not None else None

    def _unfinished(self, repo: str, pr: int | None = None) -> Iterator[Job]:
        rows = self.state.db.execute(
            "SELECT * FROM jobs WHERE repo = ? AND (? IS NULL OR pr = ?)",
            (repo, pr, pr),
        ).fetchall()
        for row in rows:
            if row["state"] in UNFINISHED_STATES:
                yield Job.from_row(row)

    def _stop(self, job: Job, state: JobState, detail: str) -> None:
        if job.state == JobState.RUNNING:
            self.state.db.execute(
                "UPDATE jobs SET stop_reason = ? WHERE id = ?",
                (f"{state}:{detail}", job.id),
            )
        elif state == JobState.SUPERSEDED:
            self._set_state(job, state, "newer head", superseded_by=detail)
        else:
            self._set_state(job, state, detail)

    def _has_spent(self, job: Job) -> bool:
        if job.review_id is None:
            return False
        call = self.state.db.execute(
            "SELECT 1 FROM calls WHERE review_id = ? LIMIT 1", (job.review_id,)
        ).fetchone()
        return call is not None or TokenStore(self.state).exhausted(job.review_id)

    def _requeue(self, job: Job) -> None:
        self._set_state(
            job, JobState.QUEUED, review_id=None, budget_usd=None, started_at=None
        )

    def _set_state(
        self,
        job: Job,
        state: JobState,
        reason: str | None = None,
        *,
        superseded_by: str | None = None,
        **fields: str | float | None,
    ) -> None:
        """The transition writer. Its caller holds the write transaction."""
        if state != JobState.RUNNING:
            fields["stop_reason"] = None
        fields.update(
            state=state,
            reason=reason,
            finished_at=None if state in UNFINISHED_STATES else _stamp(),
            superseded_by=superseded_by,
        )
        assignments = ", ".join(f"{name} = ?" for name in fields)
        self.state.db.execute(
            f"UPDATE jobs SET {assignments} WHERE id = ?", (*fields.values(), job.id)
        )
