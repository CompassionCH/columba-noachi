"""The SQLite queue and its state transitions."""

from __future__ import annotations

import fcntl
import json
import logging
import secrets
import sqlite3
from collections.abc import Callable, Collection, Iterator, Mapping
from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from enum import Enum
from pathlib import Path
from threading import Lock, Thread, current_thread
from typing import Any, Protocol, Self, TextIO

from columba.config import Config
from columba.controller import launcher
from columba.controller import resume as resumes
from columba.controller.eligibility import PullHead, PushProof
from columba.controller.jobs import (
    OPEN_STATES,
    REPLAY,
    UNFINISHED_STATES,
    Job,
    JobState,
    load_job,
    load_jobs,
)
from columba.controller.ledger import TokenStore, usd
from columba.controller.publisher import publication_archive_exists
from columba.controller.state import STOP_READ_TIMEOUT_SECONDS, State
from columba.controller.triage import Triage, TriageIncomplete

log = logging.getLogger(__name__)
_WAIT_STATES = {
    "WAIT_FUNDS": JobState.WAITING_FUNDS,
    "WAIT_OK": JobState.WAITING_OK,
}
_DISPATCHABLE = frozenset({JobState.QUEUED, *_WAIT_STATES.values()})
# What a tick looks at: dispatchable jobs, and paused ones that may resume
# (story 3.2: interrupted, never latched).
_CANDIDATES = _DISPATCHABLE | {JobState.PAUSED}
_UNRESOLVED = frozenset(
    {"container_not_removed", "container_state_unknown", "proxy_token_not_revoked"}
)
_INCOMPLETE_REASON = "incomplete_reason"
NO_TRIAGE = "no verified triage"
_WORKER_RETRY_LIMIT = 2
SLOT_LOST_AFTER = timedelta(minutes=30)  # story 8.2 D9
_WORKER_RETRY_EXHAUSTED = "worker retry limit reached"


def _verified(job: Job) -> bool:
    """Whether the row holds a complete triage of its revision: neither empty
    (a placeholder) nor marked incomplete."""
    return bool(job.triage) and _INCOMPLETE_REASON not in job.triage


def _stamp(now: datetime | None = None) -> str:
    return (now or datetime.now(UTC)).isoformat()


def _next_enqueue_stamp(job: Job) -> str:
    previous = datetime.fromisoformat(job.enqueued_at)
    return _stamp(max(datetime.now(UTC), previous + timedelta(microseconds=1)))


@contextmanager
def _write(state: State) -> Iterator[None]:
    with state.db:
        state.db.execute("BEGIN IMMEDIATE")
        yield


class Queue:
    def __init__(self, state: State):
        self.state = state

    def enqueue(
        self,
        head: PullHead,
        triage: Triage | TriageIncomplete,
        *,
        mode: str | None = None,
        rerun: int = 0,
        runnable_at: str | None = None,
        finishing: Collection[int] = (),
    ) -> Job:
        """`mode`: REPLAY for `review-local --sha` (story 6.1), recorded on
        a new row. A replay leaves every other job alone: it supersedes
        none, and a row of this head that is not a replay is returned as
        it is. A replay done or failed is asked again: requeued. A new live
        row uses the rerun number allocated from GitHub's review history.
        `runnable_at`: when its review may start (story 8.2 D1), for a row
        this makes or brings back. `finishing`: older jobs of the PR that
        this head does not replace (D3)."""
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
                    " finished_at, mode, reruns, base_ref, runnable_at)"
                    " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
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
                        mode,
                        rerun,
                        head.base,
                        runnable_at,
                    ),
                ).lastrowid
                _log_transition(
                    job_id,
                    head.repo,
                    head.number,
                    head.head_sha,
                    JobState.FAILED if incomplete else JobState.QUEUED,
                    triage.reason if incomplete else None,
                )
            else:
                job = Job.from_row(row)
                job_id = job.id
                if mode != REPLAY:
                    self._enqueue_existing(job, head, triage, runnable_at)
                elif job.mode == REPLAY:
                    self._enqueue_replay(job, head, triage)
            if mode != REPLAY:
                for other in self._unfinished(head.repo, head.number):
                    if other.id != job_id and other.id not in finishing:
                        self._stop(other, JobState.SUPERSEDED, head.head_sha)

            job = load_job(self.state, job_id)
            assert job is not None
            return job

    def adopt(
        self,
        head: PullHead,
        reason: str,
        *,
        rerun: int,
        github_id: int,
        finishing: Collection[int] = (),
    ) -> Job:
        """A head with no job whose finished review is already on GitHub: a
        done job, no launch, no spend, no post (go-live, conductor's
        decision 2026-12-08). It replaces the PR's unfinished older work,
        but for the jobs that are `finishing` (story 8.2 D3)."""
        now = datetime.now(UTC)
        stamp = _stamp(now)
        with _write(self.state):
            job_id = self.state.db.execute(
                "INSERT INTO jobs (repo, pr, head_sha, base_sha, author, state,"
                " reason, estimate_usd, changed_lines, triage_json, enqueued_at,"
                " finished_at, reruns, base_ref)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, 0, 0, '{}', ?, ?, ?, ?)",
                (
                    head.repo,
                    head.number,
                    head.head_sha,
                    head.base_sha,
                    head.author,
                    JobState.DONE,
                    reason,
                    stamp,
                    stamp,
                    rerun,
                    head.base,
                ),
            ).lastrowid
            self.state.save_post(
                head.repo,
                head.number,
                head.head_sha,
                "review",
                github_id,
                now,
                rerun=rerun,
            )
            _log_transition(
                job_id, head.repo, head.number, head.head_sha, JobState.DONE, reason
            )
            for other in self._unfinished(head.repo, head.number):
                if other.id != job_id and other.id not in finishing:
                    self._stop(other, JobState.SUPERSEDED, head.head_sha)
            job = load_job(self.state, job_id)
            assert job is not None
            return job

    def _enqueue_replay(
        self, job: Job, head: PullHead, triage: Triage | TriageIncomplete
    ) -> None:
        """Story 6.1: a replay asked again. Done or failed: a new attempt
        with this base and triage, under a new claim and budget. Still
        waiting: this base and triage replace the last ones."""
        if job.state not in {JobState.DONE, JobState.FAILED, *_DISPATCHABLE}:
            return  # running or paused: that attempt stands
        if isinstance(triage, TriageIncomplete):
            fields: dict = dict(estimate_usd=0, changed_lines=0, triage_json="{}")
            self._set_state(
                job, JobState.FAILED, triage.reason, base_sha=head.base_sha, **fields
            )
            return
        fields = dict(
            base_sha=head.base_sha,
            estimate_usd=float(round(triage.estimate_usd, 6)),
            changed_lines=triage.changed_lines,
            triage_json=json.dumps(triage.to_json()),
        )
        if job.state in _DISPATCHABLE:
            self._set_state(job, job.state, job.reason, **fields)
        else:
            self._requeue(job, **fields)

    def _enqueue_existing(
        self,
        job: Job,
        head: PullHead,
        triage: Triage | TriageIncomplete,
        runnable_at: str | None,
    ) -> None:
        if job.state in {JobState.DONE, JobState.FAILED}:
            return
        incomplete = isinstance(triage, TriageIncomplete)
        ended = job.state in {JobState.SUPERSEDED, JobState.CANCELLED}
        # Story 8.1 D3: a base branch that advanced disturbs nothing; only a
        # PR that targets another branch is triaged and reviewed again.
        retargeted = job.base_ref is not None and head.base != job.base_ref
        verified = _verified(job)
        # A failed repeat read leaves verified triage usable for this branch.
        # The current head still needs its lifecycle transition.
        fields: dict[str, Any] = {}
        if retargeted or not verified:
            if incomplete:
                data = (
                    {_INCOMPLETE_REASON: triage.reason}
                    if job.state == JobState.RUNNING
                    else {}
                )
                fields.update(
                    estimate_usd=0, changed_lines=0, triage_json=json.dumps(data)
                )
            else:
                fields.update(
                    estimate_usd=float(round(triage.estimate_usd, 6)),
                    changed_lines=triage.changed_lines,
                    triage_json=json.dumps(triage.to_json()),
                )
            fields["base_sha"] = head.base_sha
            fields["base_ref"] = head.base
        elif job.base_ref is None:  # a row older than the column
            self.state.db.execute(
                "UPDATE jobs SET base_ref = ? WHERE id = ?", (head.base, job.id)
            )
        if retargeted:
            fields["review_base"] = None  # the new branch's tip at its claim

        if job.state == JobState.RUNNING:
            if retargeted or (
                job.stop_reason is not None
                and (job.superseded_by != job.head_sha or fields)
            ):
                # A self-reference marks the desired head while the old claim
                # still owns its slot. Keep its original stop request latched.
                self._set_state(
                    job,
                    JobState.RUNNING,
                    job.reason,
                    superseded_by=job.head_sha,
                    stop_reason=job.stop_reason or f"superseded:{job.head_sha}",
                    **fields,
                )
            elif fields and not incomplete:
                # Same revision, verified now: keep it, so a recovery requeues
                # this triage and never the claim's placeholder (story 1.5).
                self._set_state(job, JobState.RUNNING, job.reason, **fields)
        elif incomplete and fields:
            self._set_state(job, JobState.FAILED, triage.reason, **fields)
        elif ended or fields:
            if ended:  # story 8.2 D1: after the push that brought it back
                fields["runnable_at"] = runnable_at
            self._reactivate(job, **fields)

    def retriage(self, job_id: int, triage: Triage) -> bool:
        """Story 8.2 D7: a waiting head sized again after an older review of
        its PR was published, in its place in the queue. The next tick judges
        its approval and its funds on the new estimate."""
        with _write(self.state):
            job = load_job(self.state, job_id)
            if job is None or job.state not in _DISPATCHABLE:
                return False
            self._set_state(
                job,
                job.state,
                job.reason,
                estimate_usd=float(round(triage.estimate_usd, 6)),
                changed_lines=triage.changed_lines,
                triage_json=json.dumps(triage.to_json()),
            )
            return True

    def overtake(self, job_id: int, head_sha: str | None) -> None:
        """Story 8.2 D3: the PR's newer head, which this started review may
        still finish before; None: this head is the PR's again."""
        with _write(self.state):
            self.state.db.execute(
                "UPDATE jobs SET overtaken_by = ? WHERE id = ?", (head_sha, job_id)
            )

    def rerun(
        self,
        job_id: int,
        comment_id: int,
        *,
        triage: dict[str, Any] | None = None,
        base_sha: str | None = None,
        base_ref: str | None = None,
    ) -> bool:
        """Story 7.6 D11: reopen a head published unfinished (the job's
        `published_unfinished` flag, milestone 2 V4, whatever its reason
        says) for one fresh review bought by `comment_id`.
        One statement consumes the command with the requeue: a new claim
        gets a new review id and budget, no resume is carried. False, and
        nothing changed, when the job is not done and flagged or the
        command is not newer than the one that bought its current rerun.
        `triage`: the full review's triage (`triage.full_review`), stored
        with its estimate in the same statement; `base_sha` and `base_ref`
        the PR's recorded base and target branch now. The branch's tip is
        read again at the claim (story 8.1 D2)."""
        if type(comment_id) is not int or comment_id < 1:
            raise ValueError("a comment id is a positive integer")
        with _write(self.state):
            job = load_job(self.state, job_id)
            if job is None:
                return False
            changed = self.state.db.execute(
                "UPDATE jobs SET reruns = reruns + 1, rerun_comment_id = :comment,"
                " state = 'queued', reason = NULL, review_id = NULL,"
                " budget_usd = NULL, started_at = NULL, finished_at = NULL,"
                " review_dir = NULL, session_id = NULL, resumes = 0,"
                " runnable_at = NULL, overtaken_by = NULL,"
                " resume_from = NULL, stop_reason = NULL, superseded_by = NULL,"
                " published_unfinished = 0, enqueued_at = :stamp,"
                " triage_json = COALESCE(:triage, triage_json),"
                " estimate_usd = COALESCE(:estimate, estimate_usd),"
                " base_sha = COALESCE(:base, base_sha),"
                " base_ref = COALESCE(:ref, base_ref), review_base = NULL"
                " WHERE id = :job AND state = 'done' AND published_unfinished = 1"
                " AND (rerun_comment_id IS NULL OR rerun_comment_id < :comment)",
                {
                    "comment": comment_id,
                    "stamp": _next_enqueue_stamp(job),
                    "job": job_id,
                    "triage": None if triage is None else json.dumps(triage),
                    "estimate": None if triage is None else triage["estimate_usd"],
                    "base": base_sha,
                    "ref": base_ref,
                },
            ).rowcount
        if changed:
            _log_transition(
                job.id, job.repo, job.pr, job.head_sha, JobState.QUEUED, "rerun"
            )
        return changed == 1

    def positions(self, now: datetime | None = None) -> dict[int, int]:
        """The place of each queued job that may start; one that settles
        (story 8.2 D1) has none yet."""
        now = now or datetime.now(UTC)
        queued = load_jobs(self.state, frozenset({JobState.QUEUED}))
        waiting = (job for job in queued if not job.settling(now))
        return {job.id: position for position, job in enumerate(waiting, 1)}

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
            if job.state == JobState.RUNNING and job.review_id is not None:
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

    def cancel_pr(self, repo: str, pr: int, reason: str) -> None:
        """End the PR's unfinished jobs: closed, refused or not listed. A
        running one is asked to stop; its worker applies the stop."""
        with _write(self.state):
            for job in self._unfinished(repo, pr):
                if job.stop_reason != f"{JobState.CANCELLED}:{reason}":
                    self._stop(job, JobState.CANCELLED, reason)

    def supersede_pr(
        self, repo: str, pr: int, head_sha: str, finishing: Collection[int] = ()
    ) -> None:
        """FR11 without an enqueue: the PR's current head replaces the
        unfinished work on its older heads, even when no job is made for it,
        but for the jobs that are `finishing` (story 8.2 D3)."""
        with _write(self.state):
            for job in self._unfinished(repo, pr):
                if (
                    job.head_sha != head_sha
                    and job.id not in finishing
                    and job.stop_reason != f"{JobState.SUPERSEDED}:{head_sha}"
                ):
                    self._stop(job, JobState.SUPERSEDED, head_sha)

    def mark_published(
        self, job_id: int, reason: str = "published", *, unfinished: bool = False
    ) -> bool:
        """Publication reconciliation: the App's review (or a held result)
        exists for this ended or paused job's head, so the job is done. A
        live claim is left to its worker. `unfinished`: the review was
        published unfinished (V4), flagged also on a job already done (one
        ended with its finalization pending)."""
        with _write(self.state):
            job = load_job(self.state, job_id)
            if job is None:
                return False
            if job.state == JobState.DONE and unfinished:
                self.state.db.execute(
                    "UPDATE jobs SET published_unfinished = 1 WHERE id = ?", (job.id,)
                )
            if job.state in (JobState.DONE, *OPEN_STATES):
                return False
            self._set_state(
                job, JobState.DONE, reason, published_unfinished=int(unfinished)
            )
            return True

    def record_checkpoint(
        self,
        claim: Job,
        *,
        review_dir: str | None = None,
        session_id: str | None = None,
    ) -> bool:
        """Story 3.2 D4: where the claim's checkpoint is, written while the
        claim is current: the directory its launch laid out, and the Agent
        SDK session as soon as the runner reports it."""
        fields: dict[str, str] = {}
        if review_dir is not None:
            fields["review_dir"] = review_dir
        if session_id is not None:
            if resumes.valid_session_id(session_id) is None:
                return False
            fields["session_id"] = session_id
        return self._record(claim, fields)

    def record_launch(self, claim: Job, head: PullHead, proof: PushProof) -> bool:
        """What the claim's review is about to run on, written before its
        launch: the base branch's tip read for it (story 8.1 D1), its branch
        and the push that proved its head (story 8.2 D5, D12)."""
        return self._record(
            claim,
            {
                "review_base": head.base_sha,
                "head_repo": head.head_repo,
                "head_ref": head.head_ref,
                "pushed_by": proof.pusher,
                "pushed_at": proof.pushed_at,
            },
        )

    def _record(self, claim: Job, fields: Mapping[str, str | None]) -> bool:
        if not fields:
            return False
        with _write(self.state):
            if self._current_claim(claim) is None:
                return False
            assignments = ", ".join(f"{name} = ?" for name in fields)
            self.state.db.execute(
                f"UPDATE jobs SET {assignments} WHERE id = ?",
                (*fields.values(), claim.id),
            )
        return True

    def stop_requested(self, job_id: int) -> str | None:
        row = self.state.db.execute(
            "SELECT stop_reason FROM jobs WHERE id = ?", (job_id,)
        ).fetchone()
        return row[0] if row is not None else None

    def unfinished(self, repo: str, pr: int) -> list[Job]:
        """The PR's unfinished jobs, replays left out."""
        return [job for job in self._unfinished(repo, pr) if job.mode != REPLAY]

    def _unfinished(self, repo: str, pr: int | None = None) -> Iterator[Job]:
        states = tuple(UNFINISHED_STATES)
        marks = ",".join("?" * len(states))
        query = f"SELECT * FROM jobs WHERE repo = ? AND state IN ({marks})"
        params = (repo, *states)
        if pr is not None:
            query += " AND pr = ?"
            params += (pr,)
        rows = self.state.db.execute(query, params).fetchall()
        for row in rows:
            yield Job.from_row(row)

    def _stop(self, job: Job, state: JobState, detail: str) -> None:
        if job.state == JobState.RUNNING:
            self.state.db.execute(
                "UPDATE jobs SET stop_reason = ?, superseded_by = NULL WHERE id = ?",
                (f"{state}:{detail}", job.id),
            )
            log.info(
                "job %d %s#%d %s: stop requested (%s)",
                job.id,
                job.repo,
                job.pr,
                job.head_sha[:7],
                state,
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

    def _worker_retry_candidate(self, claim: Job) -> Job | None:
        job = self._current_claim(claim)
        if job is None or job.stop_reason is not None or self._has_spent(job):
            return None
        post = self.state.get_post(
            job.repo, job.pr, job.head_sha, "review", rerun=job.reruns
        )
        if post is not None:
            return None
        return job

    def _finish_stop(self, job: Job, warning: str | None = None) -> bool:
        if job.stop_reason is None:
            return False
        incomplete = job.triage.get(_INCOMPLETE_REASON)
        if job.superseded_by == job.head_sha:
            if incomplete is not None:
                self._set_state(
                    job,
                    JobState.FAILED,
                    _with_warning(incomplete, warning),
                    triage_json="{}",
                )
            else:
                self._reactivate(job, warning)
            return True
        kind, detail = job.stop_reason.split(":", 1)
        state = JobState(kind)
        reason = "newer head" if state == JobState.SUPERSEDED else detail
        fields = {"triage_json": "{}"} if incomplete is not None else {}
        self._set_state(
            job,
            state,
            _with_warning(reason, warning),
            superseded_by=detail if state == JobState.SUPERSEDED else None,
            **fields,
        )
        return True

    def _reactivate(self, job: Job, warning: str | None = None, **fields) -> None:
        fields["enqueued_at"] = _next_enqueue_stamp(job)
        if self._has_spent(job):
            reason = _with_warning("interrupted after spending", warning)
            self._set_state(job, JobState.PAUSED, reason, **fields)
        else:
            self._requeue(job, warning, **fields)

    def _unlaunched(self, job: Job, reason: str | None = None) -> None:
        """A claim ended before any container started: requeued, or paused
        again when it had spent. A resumed claim paused again gets its
        attempt back: no resume was used (story 3.2 D2)."""
        if job.resume_from is not None and job.resumes and self._has_spent(job):
            self._reactivate(job, reason, resumes=job.resumes - 1)
        else:
            self._reactivate(job, reason)

    def _requeue(self, job: Job, reason: str | None = None, **fields) -> None:
        self._set_state(
            job,
            JobState.QUEUED,
            reason,
            review_id=None,
            budget_usd=None,
            started_at=None,
            review_dir=None,
            session_id=None,
            resumes=0,
            resume_from=None,
            **{"review_base": None, "overtaken_by": None, **fields},
        )

    def _current_claim(self, claim: Job) -> Job | None:
        job = load_job(self.state, claim.id)
        if (
            job is not None
            and job.state == JobState.RUNNING
            and job.review_id == claim.review_id
        ):
            return job
        return None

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
        if (
            state in _DISPATCHABLE
            and state != job.state
            and "enqueued_at" not in fields
        ):
            # A return to the same state must never revive an old approval read.
            fields["enqueued_at"] = _next_enqueue_stamp(job)
        if state == JobState.RUNNING and superseded_by is None:
            superseded_by = job.superseded_by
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
        if (state, reason) != (job.state, job.reason):
            _log_transition(job.id, job.repo, job.pr, job.head_sha, state, reason)


def _log_transition(
    job_id: int, repo: str, pr: int, sha: str, state: JobState, reason: str | None
) -> None:
    """One line per transition. Reasons are controller-written: never a
    secret, never model text."""
    suffix = f" ({reason})" if reason else ""
    log.info("job %d %s#%d %s -> %s%s", job_id, repo, pr, sha[:7], state, suffix)


class ClaimLost(launcher.LaunchError):
    """The claim is no longer current: recovery took it over."""


class ClaimTokens:
    """A proxy-token issuer bound to one claim (story 1.5): it issues the
    claim's token only for the claim's review id and only while the claim is
    current, in one transaction, so recovery (which revokes and takes the
    claim over in one transaction too) and issuance are serialized."""

    def __init__(self, state: State, claim: Job, tokens: launcher.TokenIssuer):
        if isinstance(tokens, TokenStore) and tokens._db is not state.db:
            # its write must join the claim's transaction, not wait on it
            raise ValueError("the token store must share the claim's connection")
        self._queue = Queue(state)
        self._claim = claim
        self._tokens = tokens

    def issue(self, review_id: str, *, budget_usd: float, ttl_seconds: int) -> str:
        """The claim's token, at exactly its current row's budget (the
        caller's amount is not trusted), refused once a stop is requested or
        the claim is no longer current."""
        if review_id != self._claim.review_id:
            raise ClaimLost("a token for another review id")
        with _write(self._queue.state):
            job = self._queue._current_claim(self._claim)
            if job is None:
                raise ClaimLost("the claim was taken over")
            if job.stop_reason is not None:
                raise ClaimLost("a stop was requested for this claim")
            if job.budget_usd is None:
                raise ClaimLost("the claim has no budget")
            if job.budget_usd != budget_usd:
                log.info(
                    "job %d: token issued at the claim's budget, not the caller's",
                    job.id,
                )
            if job.resume_from is not None:
                # story 3.2 D3: one ledger account per review id; a resume
                # gets a fresh credential, its ceiling, spend and latch kept
                rotate = getattr(self._tokens, "rotate", None)
                if rotate is None:
                    raise ClaimLost("this token store cannot rotate a credential")
                try:
                    if job.resume_from in (resumes.SESSION, resumes.START):
                        # story 7.5: a new attempt of the session starts
                        # before its final turn (the scheduler checked one
                        # call and the reserve are left)
                        return rotate(
                            review_id, ttl_seconds=ttl_seconds, reset_final=True
                        )
                    return rotate(review_id, ttl_seconds=ttl_seconds)
                except KeyError:
                    raise ClaimLost("the resumed review has no proxy token") from None
            return self._tokens.issue(
                review_id, budget_usd=job.budget_usd, ttl_seconds=ttl_seconds
            )

    def revoke(self, review_id: str) -> None:
        self._tokens.revoke(review_id)


class Position(Protocol):
    def reserve(self, amount: Decimal) -> Self: ...


class Decision(Protocol):
    kind: str | Enum
    reason: str | None
    budget_usd: Decimal | None


class Decide(Protocol):
    def __call__(
        self, job: Job, position: Position, cfg: Config, *, approved: bool
    ) -> Decision: ...


@dataclass(frozen=True)
class TickResult:
    claimed: list[Job]
    waits: list[tuple[Job, JobState, str | None]]


NO_SLOT = "no free review slot"


@dataclass(frozen=True)
class Ending:
    """How the controller's worker ended a claim (story 1.6), instead of a
    bare RunResult. `result` is the launcher's result; None when nothing was
    launched (no credential issued), which frees the slot at once."""

    state: JobState
    reason: str | None = None
    result: launcher.RunResult | None = None
    superseded_by: str | None = None
    # Milestone 2 (V4): a DONE ending whose review was published unfinished
    unfinished: bool = False


@dataclass(frozen=True)
class RunNow:
    """What Scheduler.run_one did: the claim it ran and its result, or the
    job's state and why it was not claimed."""

    claim: Job | None
    result: launcher.RunResult | None
    state: JobState | None = None
    reason: str | None = None


class Scheduler:
    def __init__(
        self,
        state_path: Path | str,
        cfg: Config,
        *,
        approval: Callable[[Job], bool],
        month_position: Callable[[sqlite3.Connection, Config, datetime], Position],
        decide: Decide,
        start: Callable[[Job, Callable[[], str | None]], launcher.RunResult | Ending],
        claimable: Callable[[Job], bool] | None = None,
        shutting_down: Callable[[], bool] | None = None,
        record_approval: Callable[[State, Any], object] | None = None,
        checkpoint: Callable[[Job], resumes.Checkpoint] | None = None,
        revoke_github: Callable[[str], bool] | None = None,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
        slot_lost: Callable[[Job], None] | None = None,
    ):
        self.state_path = state_path
        self.cfg = cfg
        self.approval = approval
        self.month_position = month_position
        self.decide = decide
        self.start = start
        # which jobs tick() may claim at all (story 1.6: listed PRs only)
        self.claimable = claimable or (lambda job: True)
        # D7: once true, nothing new is claimed or dispatched
        self.shutting_down = shutting_down or (lambda: False)
        # the audit row of a gate approval a claim relied on (FR34), written
        # in the claim's own transaction
        self.record_approval = record_approval
        # Where an interrupted review resumes from (story 3.2), read from
        # its review directory before the claim's transaction.
        self.checkpoint = checkpoint or (lambda job: resumes.checkpoint(job, cfg))
        # recovery revokes the GitHub token an abandoned attempt left behind
        self.revoke_github = revoke_github
        self.now = now
        # Told on every recovery of a claim whose cleanup stays unresolved
        # for SLOT_LOST_AFTER (story 8.2 D9), outside the guard.
        self.slot_lost = slot_lost or (lambda job: None)
        self._unresolved: dict[str, datetime] = {}  # review id, first seen
        self._guard = Lock()
        self._lock_file: TextIO | None = None
        self._closed = False
        self._workers: dict[str, Thread] = {}

    def _lock_scheduler(self) -> None:
        """Caller holds the guard. Keep the process lease until close()."""
        if self._closed:
            raise RuntimeError("scheduler is closed")
        if self._lock_file is None:
            self.cfg.state_dir.mkdir(parents=True, exist_ok=True)
            file = (self.cfg.state_dir / "scheduler.lock").open("a")
            try:
                fcntl.flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BaseException:
                file.close()
                raise
            self._lock_file = file

    def acquire(self) -> None:
        """Take the process lease now. BlockingIOError: another holds it."""
        with self._guard:
            self._lock_scheduler()

    def active(self) -> int:
        """How many review workers run in this process."""
        with self._guard:
            return len(self._workers)

    def wait(self) -> None:
        """Wait for the workers running now, without closing."""
        with self._guard:
            workers = list(self._workers.values())
        for worker in workers:
            if worker is not current_thread():
                worker.join()

    def close(self) -> None:
        with self._guard:
            self._closed = True
            workers = list(self._workers.values())
        for worker in workers:
            worker.join()
        with self._guard:
            if self._lock_file is not None:
                self._lock_file.close()
                self._lock_file = None

    def recover(self, *, again: bool = False) -> None:
        """Resolve abandoned claims while holding the scheduler's process
        lease: at the start, and on every iteration (`again`) for a claim
        whose cleanup its worker could not confirm (story 8.2 D9). Only a
        confirmed cleanup frees the slot. `again`: the worker failed in this
        process, so a review that has not spent counts a worker retry, and
        one that can never start ends failed."""
        lost: list[Job] = []
        with self._guard:
            self._lock_scheduler()
            state = State(self.state_path)
            with closing(state.db):
                queue = Queue(state)
                docker = launcher.Docker()
                tokens = TokenStore(state)
                for claim in load_jobs(state, frozenset({JobState.RUNNING})):
                    if claim.review_id is None or claim.review_id in self._workers:
                        continue
                    problem = launcher.remove_review_containers(docker, claim.review_id)
                    if claim.review_dir:
                        # the agents' GitHub token file (story 3.2 D6)
                        launcher.clear_github_token(
                            claim.review_dir, self.revoke_github
                        )
                    try:
                        tokens.revoke(claim.review_id)
                    except sqlite3.Error:
                        log.error(
                            "could not revoke the proxy token for job %d", claim.id
                        )
                        problem = problem or "proxy_token_not_revoked"
                    if self._slot_is_lost(claim.review_id, problem):
                        lost.append(claim)
                    with _write(state):
                        job = queue._current_claim(claim)
                        if job is None:
                            continue
                        # In the takeover's own transaction, which a claim's
                        # issuance (ClaimTokens) also writes in: no token of
                        # this claim outlives the takeover (story 1.5).
                        tokens.revoke(claim.review_id)
                        if problem is not None:
                            reason = (
                                "recovery: container state unknown"
                                if problem == "container_state_unknown"
                                else "cleanup unresolved"
                            )
                            if reason != job.reason:
                                queue._set_state(job, JobState.RUNNING, reason)
                        elif queue._finish_stop(job):
                            continue
                        elif queue._has_spent(job):
                            queue._set_state(
                                job, JobState.PAUSED, "interrupted after spending"
                            )
                        elif job.worker_retries >= _WORKER_RETRY_LIMIT:
                            queue._set_state(
                                job, JobState.FAILED, _WORKER_RETRY_EXHAUSTED
                            )
                        else:
                            retries = job.worker_retries + int(again)
                            queue._requeue(job, worker_retries=retries)
        for job in lost:
            self.slot_lost(job)

    def _slot_is_lost(self, review_id: str, problem: str | None) -> bool:
        """Whether its cleanup has been unresolved for SLOT_LOST_AFTER."""
        if problem is None:
            self._unresolved.pop(review_id, None)
            return False
        now = self.now()
        return now - self._unresolved.setdefault(review_id, now) >= SLOT_LOST_AFTER

    def tick(self) -> TickResult:
        with self._guard:
            self._lock_scheduler()
            state = State(self.state_path)
        with closing(state.db):
            candidates = []
            running = state.db.execute(
                "SELECT count(*) FROM jobs WHERE state = ?", (JobState.RUNNING,)
            ).fetchone()[0]
            tokens = TokenStore(state)
            now = self.now()
            for job in load_jobs(state, _CANDIDATES):
                if job.state != JobState.PAUSED and job.settling(now):
                    continue  # story 8.2 D1; the jobs behind it may start
                if not self.claimable(job):
                    continue
                if job.state == JobState.PAUSED:
                    # a resume needs no gate approval: decide() is not called
                    if (
                        running < self.cfg.concurrency
                        and job.review_id is not None
                        and job.budget_usd is not None
                        and not tokens.exhausted(job.review_id)
                    ):
                        candidates.append((job, self.checkpoint(job)))
                    continue
                try:
                    approved = self.approval(job)
                except Exception:
                    approved = False
                candidates.append((job, approved))

            with self._guard:
                self._lock_scheduler()
                if self.shutting_down():  # it came during the approval reads
                    return TickResult([], [])
                result = self._claim(Queue(state), candidates)
                started = []
                for job in result.claimed:
                    assert job.review_id is not None
                    if self.shutting_down():
                        # claimed, not dispatched: nothing was issued
                        self._finish(Queue(state), job, thread_failed=True)
                        continue
                    started.append(job)
                    try:
                        worker = Thread(target=self._work, args=(job,))
                        self._workers[job.review_id] = worker
                        worker.start()
                    except Exception:
                        self._workers.pop(job.review_id, None)
                        log.warning("could not start review worker for job %d", job.id)
                        self._finish(Queue(state), job, thread_failed=True)
            return TickResult(started, result.waits)

    def _claim(
        self,
        queue: Queue,
        candidates: list[tuple[Job, bool | resumes.Checkpoint]],
    ) -> TickResult:
        state = queue.state
        result = TickResult([], [])
        with _write(state):
            now = self.now()
            position = self.month_position(state.db, self.cfg, now)
            running = state.db.execute(
                "SELECT count(*) FROM jobs WHERE state = ?", (JobState.RUNNING,)
            ).fetchone()[0]
            for snapshot, evidence in candidates:
                job = load_job(state, snapshot.id)
                if job is None or job != snapshot:
                    continue
                if isinstance(evidence, resumes.Checkpoint):
                    claimed, position = self._resume(
                        queue,
                        job,
                        position,
                        evidence,
                        free=running < self.cfg.concurrency,
                    )
                    if claimed is not None:
                        result.claimed.append(claimed)
                        running += 1
                    continue
                if not _verified(job):
                    # never dispatched at a placeholder's guessed estimate;
                    # the head's next enqueue brings its triage (story 1.5)
                    if job.reason != NO_TRIAGE:
                        queue._set_state(job, JobState.QUEUED, NO_TRIAGE)
                    continue
                decision = self.decide(job, position, self.cfg, approved=evidence)
                kind = decision.kind
                if isinstance(kind, Enum):
                    kind = kind.name
                if kind in _WAIT_STATES:
                    wait = _WAIT_STATES[kind]
                    if (job.state, job.reason) != (wait, decision.reason):
                        queue._set_state(job, wait, decision.reason)
                    result.waits.append((job, wait, decision.reason))
                elif kind != "ADMIT" or decision.budget_usd is None:
                    raise ValueError("invalid admission decision")
                elif running < self.cfg.concurrency:
                    if self.record_approval is not None and self._relied_on(
                        job, position, evidence
                    ):
                        self.record_approval(state, evidence)
                    review_id = launcher.new_review_id(job, now, secrets.token_hex(4))
                    queue._set_state(
                        job,
                        JobState.RUNNING,
                        review_id=review_id,
                        budget_usd=float(round(decision.budget_usd, 6)),
                        started_at=_stamp(now),
                        review_dir=None,
                        session_id=None,
                        resumes=0,
                        resume_from=None,
                        review_base=None,
                        overtaken_by=None,
                    )
                    claimed = load_job(state, job.id)
                    assert claimed is not None
                    result.claimed.append(claimed)
                    running += 1
                    position = position.reserve(decision.budget_usd)
                elif job.state != JobState.QUEUED or job.reason is not None:
                    queue._set_state(job, JobState.QUEUED)
        return result

    def _resume(
        self,
        queue: Queue,
        job: Job,
        position: Position,
        point: resumes.Checkpoint,
        *,
        free: bool,
    ) -> tuple[Job | None, Position]:
        """Story 3.2 D2: claim an interrupted review again, inside the
        claim's transaction, keeping its review id and its ceiling. Returns
        the claim (or None: it stays paused, or failed) and the position
        after it. A latched review is never resumed (D1)."""
        state = queue.state
        if (
            job.review_id is None
            or job.budget_usd is None
            or TokenStore(state).exhausted(job.review_id)
        ):
            return None, position
        if job.overtaken_by is not None and not point.collected:
            # Story 8.2 D8: newer commits came and its result is not there:
            # no more model calls for it.
            queue._set_state(
                job,
                JobState.SUPERSEDED,
                "newer head",
                superseded_by=job.overtaken_by,
            )
            return None, position
        if not free:
            return None, position  # a resume waits for a slot like any job
        remainder = resumes.remainder_usd(state.db, job)
        enough = remainder >= max(resumes.one_call_usd(self.cfg), usd("0.01"))
        # as a first admission: up to the room's last cent
        room = remainder <= position.room - usd("0.01")
        allowed = job.resumes < self.cfg.review.max_resumes
        if point.kind == resumes.LIVE:
            # story 7.5 D7: a collected run publishes; a session resumes when
            # the remainder holds one call and the final reserve; otherwise
            # its last checkpoint publishes as unfinished (`interrupted`)
            needed = resumes.live_resume_usd(state.db, self.cfg, job)
            can = point.session and allowed and remainder >= max(needed, usd("0.01"))
            if point.collected:
                mode = resumes.PUBLISH
            elif can and room:
                mode = resumes.SESSION
            elif can:
                return None, position  # the month has no room for it
            elif point.checkpoint:
                mode = resumes.PUBLISH
            elif not allowed:
                queue._set_state(job, JobState.FAILED, resumes.RESUME_LIMIT)
                return None, position
            elif not enough:
                if job.reason != resumes.BUDGET_USED:
                    queue._set_state(job, JobState.PAUSED, resumes.BUDGET_USED)
                return None, position
            elif not room:
                return None, position
            else:
                mode = resumes.START
        elif not allowed:
            queue._set_state(job, JobState.FAILED, resumes.RESUME_LIMIT)
            return None, position
        elif not enough:
            if job.reason != resumes.BUDGET_USED:
                queue._set_state(job, JobState.PAUSED, resumes.BUDGET_USED)
            return None, position
        elif not room:
            return None, position  # the month has no room for its remainder
        else:
            mode = point.kind
        queue._set_state(
            job,
            JobState.RUNNING,
            started_at=_stamp(self.now()),
            resumes=job.resumes + 1,
            resume_from=mode,
        )
        claimed = load_job(state, job.id)
        assert claimed is not None
        if mode != resumes.PUBLISH:
            # its remainder counts as a running grant again (month_position)
            position = position.reserve(remainder)
        return claimed, position

    def _relied_on(self, job: Job, position: Position, approved: object) -> bool:
        """Whether this admission needed the gate approval it was given."""
        if not approved or isinstance(approved, bool):
            return False
        kind = self.decide(job, position, self.cfg, approved=False).kind
        return (kind.name if isinstance(kind, Enum) else kind) == "WAIT_OK"

    def run_one(self, job_id: int) -> RunNow:
        """`columba review-local`: claim this one job now, by the normal rules
        (gate, approval, room, slot, stop) in the scheduler's own transaction
        and under its lease, then run its worker in the foreground through the
        normal finish. Claims nothing else."""
        with self._guard:
            self._lock_scheduler()
            state = State(self.state_path)
        with closing(state.db):
            job = load_job(state, job_id)
            if job is None or job.state not in _DISPATCHABLE:
                current = None if job is None else job.state
                return RunNow(None, None, current, "not waiting for a review")
            try:
                approved = self.approval(job)
            except Exception:
                approved = False
            with self._guard:
                self._lock_scheduler()
                result = self._claim(Queue(state), [(job, approved)])
                if result.claimed:
                    (claim,) = result.claimed
                    assert claim.review_id is not None
                    self._workers[claim.review_id] = current_thread()
            if not result.claimed:
                if result.waits:
                    _, wait, reason = result.waits[0]
                    return RunNow(None, None, wait, reason)
                now = load_job(state, job_id)
                if now is not None and now.state == JobState.QUEUED:
                    return RunNow(None, None, now.state, now.reason or NO_SLOT)
                current = None if now is None else now.state
                return RunNow(None, None, current, "its job changed meanwhile")
        return RunNow(claim, self._work(claim, foreground=True))

    def _work(
        self, job: Job, *, foreground: bool = False
    ) -> launcher.RunResult | Ending | None:
        assert job.review_id is not None
        try:
            state = State(self.state_path)
            with closing(state.db):
                queue = Queue(state)
                try:
                    result = self.start(job, lambda: self._read_stop(job.id))
                except Exception as error:
                    if isinstance(error, launcher.LaunchError) and (
                        error.before_issuance
                    ):
                        # nothing was issued: no cleanup to wait for (AC7)
                        self._finish_unlaunched(queue, job, error)
                    elif (
                        foreground
                        or isinstance(error, launcher.LaunchError)
                        or not self._retry_failed_worker(queue, job, error)
                    ):
                        # The claim stays for startup recovery.
                        self._finish(queue, job, None)
                    if foreground:
                        raise
                    # the traceback too: the class name alone left the
                    # first live failure undiagnosable
                    log.error(
                        "review worker failed for job %d (%s)",
                        job.id,
                        type(error).__name__,
                        exc_info=error,
                    )
                    return None
                except BaseException:  # Ctrl-C in the foreground: same rule
                    self._finish(queue, job, None)
                    raise
                self._finish(queue, job, result)
                return result
        finally:
            with self._guard:
                self._workers.pop(job.review_id, None)

    def _retry_failed_worker(self, queue: Queue, claim: Job, error: Exception) -> bool:
        assert claim.review_id is not None
        try:
            job = queue._worker_retry_candidate(claim)
            if job is None or publication_archive_exists(self.cfg.state_dir, job):
                return False
            problem = launcher.remove_review_containers(
                launcher.Docker(), claim.review_id
            )
            if problem is not None:
                return False
            # Recheck the ledger, post and stop with the write lock held.
            with _write(queue.state):
                job = queue._worker_retry_candidate(claim)
                if job is None:
                    return False
                TokenStore(queue.state).revoke(claim.review_id)
                if job.worker_retries >= _WORKER_RETRY_LIMIT:
                    reason = f"{_WORKER_RETRY_EXHAUSTED} ({type(error).__name__})"
                    queue._set_state(job, JobState.FAILED, reason)
                else:
                    queue._requeue(job, worker_retries=job.worker_retries + 1)
        except Exception:
            log.warning("job %d: worker retry check failed", claim.id, exc_info=True)
            return False
        return True

    def _read_stop(self, job_id: int) -> str | None:
        # short: the stop monitor reads it again (launcher.STOP_READ_ATTEMPTS)
        state = State(self.state_path, timeout=STOP_READ_TIMEOUT_SECONDS)
        with closing(state.db):
            return Queue(state).stop_requested(job_id)

    def _finish_unlaunched(
        self, queue: Queue, claim: Job, error: launcher.LaunchError
    ) -> None:
        with _write(queue.state):
            job = queue._current_claim(claim)
            if job is None or queue._finish_stop(job):
                return
            if isinstance(error, launcher.PRMoved):
                # a resumed review keeps its money: paused, never requeued
                # with a second budget (story 3.2)
                queue._unlaunched(job)
            else:
                queue._set_state(job, JobState.FAILED, str(error))

    def _finish(
        self,
        queue: Queue,
        claim: Job,
        result: launcher.RunResult | Ending | None = None,
        *,
        thread_failed: bool = False,
    ) -> None:
        ending = result if isinstance(result, Ending) else None
        run = ending.result if ending is not None else result
        with _write(queue.state):
            job = queue._current_claim(claim)
            if job is None:
                return
            warning = None
            if run is not None and "github_token_not_revoked" in run.cleanup:
                warning = "github token expires on its own"
                log.warning("job %d: %s", job.id, warning)
            if ending is not None and run is None:
                # nothing launched, nothing issued: the slot frees at once
                if queue._finish_stop(job):
                    return
                if ending.state == JobState.QUEUED:
                    # a resumed review that spent before is paused again
                    queue._unlaunched(job, ending.reason)
                else:
                    queue._set_state(job, ending.state, ending.reason)
            elif not thread_failed and (
                run is None or _UNRESOLVED.intersection(run.cleanup)
            ):
                queue._set_state(job, JobState.RUNNING, "cleanup unresolved")
            elif ending is not None and ending.state == JobState.DONE:
                # published or held: what the PR shows, whatever came since
                queue._set_state(
                    job,
                    JobState.DONE,
                    _with_warning(ending.reason, warning),
                    published_unfinished=int(ending.unfinished),
                )
            elif queue._finish_stop(job, warning):
                return
            elif thread_failed:
                queue._unlaunched(job)
            elif ending is not None:
                queue._set_state(
                    job,
                    ending.state,
                    _with_warning(ending.reason, warning),
                    superseded_by=ending.superseded_by,
                )
            elif run is not None:
                state = JobState.DONE if run.outcome == "ok" else JobState.FAILED
                queue._set_state(job, state, _with_warning(run.error, warning))


def _with_warning(reason: str | None, warning: str | None) -> str | None:
    return "; ".join(part for part in (reason, warning) if part) or None
