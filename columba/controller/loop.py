"""The controller loop (story 1.6): `columba run`.

One process: the metering proxy on a background thread, and on the main
thread an iteration every `poll_interval_seconds` (poll → queue, image,
scheduler tick, status display, spend alert). Reviews run on the
scheduler's worker threads; each opens its own State and Publisher (sqlite3
connections never cross threads; the publisher's file lock serializes
writes between them).

Only PRs their repo's `live_prs` covers get jobs (`listed`, D5): since
go-live (2026-12-08) `all` covers every eligible PR; a list of numbers
restricts a staged rollout to those, and every other eligible PR is polled
and logged, never queued.
"""

from __future__ import annotations

import json
import logging
import re
import sqlite3
import threading
import time
from collections.abc import Callable
from contextlib import closing
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime, timedelta
from decimal import ROUND_CEILING, ROUND_HALF_UP, Decimal
from pathlib import Path
from typing import Any

import httpx

from columba import checkpoint as cp
from columba import phases
from columba.config import REVIEW_EFFORTS, Config
from columba.controller import delta as deltas
from columba.controller import (
    image,
    incidents,
    launcher,
    money,
    plugins,
    retention,
    rules,
    stack,
)
from columba.controller import inputs as texts
from columba.controller import report as reports
from columba.controller import resume as resumes
from columba.controller.diff import Diff
from columba.controller.eligibility import (
    Ancestry,
    Launched,
    PullHead,
    PushProof,
    Recheck,
    ancestry,
    branch_tip,
    recheck,
)
from columba.controller.github import GitHubApp, GitHubError, Role
from columba.controller.guard import scan
from columba.controller.jobs import (
    REPLAY,
    UNFINISHED_STATES,
    Job,
    JobState,
    load_job,
    load_jobs,
)
from columba.controller.ledger import TokenStore, usd
from columba.controller.live_page import LivePage
from columba.controller.names import CopyCheck, rendered_texts
from columba.controller.poller import poll_once
from columba.controller.publisher import Outcome, Publisher, guard_hits
from columba.controller.queue import (
    _UNRESOLVED,
    ClaimTokens,
    Ending,
    Queue,
    Scheduler,
    _verified,
)
from columba.controller.render import (
    REVIEW_URL,
    SHA,
    Decision,
    PauseReason,
    Reason,
    Status,
    decide,
    decide_legacy,
    decide_live,
    done_by_line,
    duration_text,
    notes_only_findings,
    render_live_review,
    render_review,
)
from columba.controller.state import STOP_READ_TIMEOUT_SECONDS, State
from columba.controller.triage import (
    TriageIncomplete,
    complete_coverage,
    fetch_triage,
    full_review,
)
from columba.schemas import previous_findings_problems, previous_review_head

log = logging.getLogger(__name__)

NOT_LISTED = "not in live_prs"
ADOPTED = "adopted the review already on GitHub"
PUBLICATION_FAILED = "publication failed"
PREVIOUS_UNAVAILABLE = "previous review's findings unavailable"  # story 3.3
_MODEL_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/@\[\]-]{0,199}")
_CODE_VERSION = re.compile(r"(?:[0-9]{1,4}\.){2}[0-9]{1,4}")
_CENT = Decimal("0.01")
PUBLICATION_WINDOW_SECONDS = 15 * 60
REFRESH_RETRY_SECONDS = 60 * 60
REFRESH_ALERT_AFTER = timedelta(days=1)  # FR38: failing that long, people are told
SIGN_JOIN_SECONDS = 5.0
FIRST_RETRY_SECONDS = 5.0
MAX_RETRY_SECONDS = 120.0
INVALID_FINDINGS = "findings_invalid"
# Story 7.6: the reason of a job whose live review published unfinished;
# `/columba go <sha>` may reopen it (D11).
UNFINISHED = "published unfinished"
# D9: a latched run's stop, by the runaway guard's reason.
LATCH_STOPS = {PauseReason.FUNDS: "funds"}

HeadKey = tuple[str, int, str]


def listed(cfg: Config, repo: str, pr: int) -> bool:
    """D5, the go-live rule: only PRs their repo's `live_prs` covers (`all`
    or a list of numbers, `Config.live_pr`) get jobs, in every mode."""
    return cfg.live_pr(repo, pr)


def _describe(error: BaseException) -> str:
    """An error for the log: ours, or its type only (never a body)."""
    if isinstance(error, GitHubError):
        return f"GitHub HTTP {error.status}"
    if isinstance(error, httpx.HTTPError):
        return "GitHub connection failed"
    return type(error).__name__


@dataclass(frozen=True)
class Poll:
    """What this iteration's poll found. Failed: nothing may be created."""

    ok: bool
    heads: dict[tuple[str, int], PullHead] = field(default_factory=dict)
    # heads whose PR this successful poll found eligible, listed and proven
    creatable: frozenset[HeadKey] = frozenset()


NO_POLL = Poll(ok=False)


def _reason_is(job: Job, text: str) -> bool:
    """A reason the controller wrote, maybe extended by a cleanup warning.
    For the shown text only: no decision depends on a reason."""
    reason = job.reason or ""
    return reason == text or reason.startswith(f"{text}; ")


def _show_failed(job: Job) -> Reason:
    if _reason_is(job, INVALID_FINDINGS):
        return Reason.INVALID_RESULT
    if _reason_is(job, PUBLICATION_FAILED):
        return Reason.PUBLICATION_FAILED
    return Reason.REVIEW_FAILED


# A job in one of these states waits for its first claim.
WAITING_STATES = frozenset(
    {JobState.QUEUED, JobState.WAITING_FUNDS, JobState.WAITING_OK}
)
# A claimed job in one of these states may have a review (or a held result)
# that its state does not show yet: the publication reconciliation decides.
RECONCILED_STATES = frozenset(
    {
        JobState.DONE,
        JobState.FAILED,
        JobState.PAUSED,
        JobState.SUPERSEDED,
        JobState.CANCELLED,
    }
)


class Controller:
    def __init__(
        self,
        cfg: Config,
        app: GitHubApp,
        *,
        launch: Callable[..., launcher.RunResult] = launcher.launch,
        context7_key: str = "",
        image_is_stale: Callable[[Config], bool] = image.image_is_stale,
        build_image: Callable[[Config], None] = image.build_image,
        stack_is_stale: Callable[[Config], bool] = stack.is_stale,
        sync_stack: Callable[..., Any] = stack.sync,
        proxy_factory: Callable[[Config], Any] | None = None,
        publisher_factory: Callable[[State], Publisher] | None = None,
        monotonic: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
        publication_window: float = PUBLICATION_WINDOW_SECONDS,
        postgres_factory: Callable[[Config], Any] | None = None,
        staging_factory: Callable[[Config], Any] | None = None,
        reviewed_diff: Callable[[Config, PullHead], Diff] = launcher.reviewed_diff,
    ):
        self.cfg = cfg
        self.app = app
        self.reader = app.client(Role.READER)
        self.launch = launch
        self.context7_key = context7_key
        self.image_is_stale = image_is_stale
        self.build_image = build_image
        self.stack_is_stale = stack_is_stale
        self.sync_stack = sync_stack
        if proxy_factory is None:
            from columba.controller.proxy import ProxyThread

            proxy_factory = ProxyThread
        self.proxy_factory = proxy_factory
        if staging_factory is None:
            from columba.controller import staging

            staging_factory = staging.start
        # Story 5.2: None when staging.yaml is missing or the proxy failed.
        self.staging_factory = staging_factory
        self.staging: Any = None
        self.publisher_factory = publisher_factory or (
            lambda state: Publisher(cfg, app, state)
        )
        self.monotonic = monotonic
        self.sleep = sleep
        self.now = now
        self.publication_window = publication_window
        self.reviewed_diff = reviewed_diff
        if postgres_factory is None:
            from columba.controller.pg import Postgres

            postgres_factory = Postgres
        self.postgres_factory = postgres_factory
        self.stopping = threading.Event()
        self.scheduler = Scheduler(
            cfg.db_path,
            cfg,
            approval=lambda job: money.approval_is_current(self.reader, cfg, job),
            month_position=money.month_position,
            decide=money.decide,
            start=self._start,
            claimable=self._claimable,
            shutting_down=self.stopping.is_set,
            record_approval=money.record_approval,
            revoke_github=launcher.github_revoker(app),
            now=lambda: self.now(),
            slot_lost=self._slot_lost,
        )
        # when a failed refresh (image, stack, plugins) is tried again
        self._retry_at: dict[str, float] = {}
        self._failing = incidents.Failing(cfg.state_dir / "failing.json")
        self._sign_at = float("-inf")  # when the next sign of life is due
        self.signing: threading.Thread | None = None
        # Story 7.9 D3: the last UTC day swept; a restart may sweep again.
        self._retention_day: date | None = None
        # Caches only: what they hold is found again from durable records
        # after a restart. Settled: nothing left to reconcile or show.
        # No review: reconciliation found definitely nothing published or
        # held, so the display may show the job's end.
        self._settled: set[int] = set()
        self._no_review: set[int] = set()
        self._state: State | None = None
        self._publisher: Publisher | None = None
        self._served: Any = None

    def _claimable(self, job: Job) -> bool:
        """Listed PRs only (D5). A paused review whose findings were
        archived or held is the publication reconciliation's to finish,
        never a resume's (story 3.2): only when it found that nothing is on
        GitHub may the collected result be sent (story 8.2 D8). A waiting
        head waits for its predecessor (D11). A replay is review-local's
        only (story 6.1)."""
        if job.mode == REPLAY or not listed(self.cfg, job.repo, job.pr):
            return False
        if self._publisher is None:
            return True
        if job.state == JobState.PAUSED:
            return not self._publisher.publication_attempted(
                job.repo, job.pr, job.head_sha
            ) or (
                job.id in self._no_review and self.scheduler.checkpoint(job).collected
            )
        return self._predecessors_settled(job) and not self._triage_outdated(job)

    def _predecessors_settled(self, job: Job) -> bool:
        """Story 8.2 D11: no other head of the PR may still publish, nor has
        a publication in doubt."""
        publisher = self.publisher
        rows = self.state.db.execute(
            "SELECT * FROM jobs WHERE repo = ? AND pr = ? AND id != ?",
            (job.repo, job.pr, job.id),
        ).fetchall()
        for other in map(Job.from_row, rows):
            if other.mode == REPLAY:
                continue
            if other.state in (JobState.RUNNING, JobState.PAUSED):
                return False
            answered = other.id in self._no_review or other.id in self._settled
            if not answered and publisher.review_in_doubt(
                other.repo, other.pr, other.head_sha
            ):
                return False
        return True

    def _triage_outdated(self, job: Job) -> bool:
        """Story 8.2 D7: a review of the PR was published since this head was
        triaged, so it is no longer sized, nor judged, against the last one.
        The next poll triages it again."""
        if job.reruns or not _verified(job):  # never a delta; not triaged yet
            return False
        known = deltas.since(job.triage)
        last = deltas.previous_review(self.state, self.publisher, job_head(job))
        return (known.head_sha if known else None) != (last.head_sha if last else None)

    def _finishing(self, queue: Queue, head: PullHead) -> frozenset[int]:
        """Story 8.2 D3, D4, D8: the jobs of the PR's older heads that this
        one does not stop: a review that has run long enough, or whose
        result is collected, when this head builds on its commit. A
        comparison that cannot be read stops nothing: the next poll asks
        again, and nothing is published on it."""
        kept = set()
        for job in queue.unfinished(head.repo, head.number):
            if (
                job.head_sha == head.head_sha
                or job.base_ref != head.base
                or not self._may_finish(job)
            ):
                continue
            if job.overtaken_by != head.head_sha:
                relation = ancestry(
                    self.reader, self.cfg, head.repo, job.head_sha, head.head_sha
                )
                if relation == Ancestry.REWRITTEN:
                    continue
                if relation == Ancestry.DESCENDANT:
                    queue.overtake(job.id, head.head_sha)
                    log.info(
                        "job %d: finishes although %s is newer",
                        job.id,
                        head.head_sha[:7],
                    )
            kept.add(job.id)
        return frozenset(kept)

    def _may_finish(self, job: Job) -> bool:
        if job.state == JobState.RUNNING:
            return job.stop_reason is None and ran_long_enough(
                job, self.cfg, self.now()
            )
        return (
            job.state == JobState.PAUSED
            and job.review_id is not None
            and not TokenStore(self.state).exhausted(job.review_id)
            and self.scheduler.checkpoint(job).collected
        )

    def _slot_lost(self, job: Job) -> None:
        """Story 8.2 D9: a review's cleanup could not be confirmed for 30
        minutes; its slot stays taken. Called on every iteration from then
        on, so that an alert GitHub refused is sent later; its issue is
        opened once (story 8.5)."""
        self.incident(
            "review-slot-stuck",
            "a review slot is stuck",
            f"The cleanup of the review of {job.repo}#{job.pr} has not been"
            " confirmed for more than 30 minutes: its container or its proxy"
            " token may still be there. Its slot stays taken, and no other"
            " review can use it, until Columba confirms the cleanup. It tries"
            " again every few minutes; check that Docker answers.",
        )

    # --- process -------------------------------------------------------------

    def run(self, *, once: bool = False) -> int:
        """D2 then the loop (D3); D7 shutdown, D9 `--once`. 0 on a clean exit,
        1 when the lease or the proxy is held, or the proxy cannot start."""
        if not self.start():
            return 1
        try:
            if once:
                poll = self.iteration()
                self.scheduler.wait()  # the reviews it started, and publication
                self._step("reconciliation", self.reconcile)
                self._step("status display", self.display, poll)
                self._step("spend alert", self.alert)
                return 0
            while not self.stopping.is_set():
                self.iteration()
                self.stopping.wait(self.cfg.poll_interval_seconds)
            log.info("stopping: waiting for the running reviews to finish")
            self.scheduler.wait()
            self._step("reconciliation", self.reconcile)
            self._step("status display", self.display, NO_POLL)
            self._step("spend alert", self.alert)
            return 0
        finally:
            self.close()

    def start(self) -> bool:
        """D2: the lease, the proxy, recovery, publication reconciliation and
        the status display. False (nothing written) when the lease or the
        proxy's lock is held, or the proxy cannot start."""
        try:
            # the lease before anything writes: a second controller (or a
            # review-local run) stops here having written nothing
            self.scheduler.acquire()
        except BlockingIOError:
            log.error("the scheduler is in use (another controller or review-local)")
            self.scheduler.close()
            return False
        served = self.proxy_factory(self.cfg)
        try:
            served.start()
        except Exception as error:
            log.error("metering proxy not started: %s", error)
            self.scheduler.close()
            return False
        self._served = served
        self.staging = self._step("staging proxy", self.staging_factory, self.cfg)
        try:
            self._state = State(self.cfg.db_path)
            self._publisher = self.publisher_factory(self._state)
            self.scheduler.recover()
        except BaseException:
            self.close()
            raise
        self._step("orphan clones", self.drop_orphan_clones)
        self._step("reconciliation", self.reconcile)
        self._step("status display", self.display, NO_POLL)
        return True

    def drop_orphan_clones(self) -> list[str]:
        """FR31, on start (story 2.3 D8), whenever Columba's PostgreSQL
        answers, E2E enabled or not: the clone of every review not running
        is dropped (a resumed session gets fresh databases, story 7.5 D7)."""
        postgres = self.postgres_factory(self.cfg)
        if not postgres.reachable():
            return []
        running = {
            rid
            for (rid,) in self.state.db.execute(
                "SELECT review_id FROM jobs WHERE state = ? AND review_id IS NOT NULL",
                (JobState.RUNNING,),
            )
        }
        # story 7.2 D8: both prefixes (cr_ roles and anon, cs_ scratch)
        from columba.controller import environment

        return environment.drop_orphans(postgres, running)

    def sweep_retention(self) -> list[Path]:
        """Story 7.9 (FR39, D3): at most once per UTC day, delete the review
        directories older than `retention_days` that no unfinished job
        needs. The first sweep after a restart is harmless."""
        today = self.now().date()
        if self._retention_day == today:
            return []
        self._retention_day = today
        deleted = retention.sweep(
            self.cfg.state_dir.resolve() / "reviews",
            retention.keep_dirs(self.state.db),
            self.cfg.retention_days,
            now=self.now().timestamp(),
        )
        log.info("retention: %d review directories deleted", len(deleted))  # D4
        return deleted

    def close(self) -> None:
        """Wait for the workers, release the lease, stop the proxy."""
        self.scheduler.close()
        if self.signing is not None:
            self.signing.join(SIGN_JOIN_SECONDS)  # else it ends with the process
        if self._state is not None:
            self._state.db.close()
            self._state = None
        if self._served is not None:
            self._served.stop()
            self._served = None
        if self.staging is not None:
            self.staging.stop()
            self.staging = None

    def request_stop(self) -> None:
        """D7, first signal: no more polls or claims; running reviews finish."""
        self.stopping.set()

    def _step(self, name: str, action: Callable[..., Any], *args: Any, **kw: Any):
        try:
            return action(*args, **kw)
        except Exception as error:
            log.error("%s failed: %s", name, _describe(error))
            return None

    @property
    def state(self) -> State:
        assert self._state is not None, "the controller is not running"
        return self._state

    @property
    def publisher(self) -> Publisher:
        assert self._publisher is not None, "the controller is not running"
        return self._publisher

    def iteration(self) -> Poll:
        """D3: one iteration on the main thread. A failed poll skips step 1
        only; every other step runs, and none stops the loop."""
        poll = self._step("poll", self.poll) or NO_POLL
        if poll.ok:
            self._step("sign of life", self.sign_of_life)
        self._step("image", self.refresh_image)
        self._step("stack", self.refresh_stack)
        self._step("rules plugins", self.refresh_plugins)
        if not self.stopping.is_set():
            self._step("recovery", self.scheduler.recover, again=True)  # 8.2 D9
            self._step("scheduler tick", self.tick)
        self._step("retention", self.sweep_retention)
        self._step("reconciliation", self.reconcile)
        self._step("status display", self.display, poll)
        self._step("spend alert", self.alert)
        return poll

    def tick(self) -> None:
        for job in self.scheduler.tick().claimed:
            # its new attempt may publish: what an earlier one's
            # reconciliation found no longer answers for it
            self._settled.discard(job.id)
            self._no_review.discard(job.id)

    # --- D3.1: poll to queue ---------------------------------------------------

    def poll(self) -> Poll:
        try:
            verdicts = poll_once(self.cfg, self.reader, self.state)
        except Exception as error:
            log.error(
                "poll failed (%s): nothing queued or cancelled this time",
                _describe(error),
            )
            return NO_POLL
        queue = Queue(self.state)
        heads: dict[tuple[str, int], PullHead] = {}
        creatable: set[HeadKey] = set()
        for repo in self.cfg.repos:
            open_prs: set[int] = set()
            for found in verdicts:
                head = found.head
                if head.repo != repo.name:
                    continue
                where = f"{head.repo}#{head.number} {head.head_sha[:7]}"
                open_prs.add(head.number)
                heads[(head.repo, head.number)] = head
                if found.refusal:
                    queue.cancel_pr(head.repo, head.number, found.refusal)
                elif not listed(self.cfg, head.repo, head.number):
                    log.info("%s: eligible, %s: no job", where, NOT_LISTED)
                    queue.cancel_pr(head.repo, head.number, NOT_LISTED)
                elif found.proof is None or not found.proof.ok:
                    # D4: no proof, no job; a newer head still replaces older work
                    reason = found.proof.reason if found.proof else "not checked"
                    log.info("%s: no push proof (%s): no job", where, reason)
                    queue.supersede_pr(
                        head.repo,
                        head.number,
                        head.head_sha,
                        # a review that could never be published stops now; a
                        # push GitHub does not show yet may still be proven
                        ()
                        if found.proof is not None and found.proof.outsider
                        else self._finishing(queue, head),
                    )
                elif self._enqueue(queue, head, found.proof):
                    creatable.add((head.repo, head.number, head.head_sha))
            queue.cancel_closed(open_prs, repo.name)
        return Poll(True, heads, frozenset(creatable))

    def _runnable_at(self, proof: PushProof) -> str:
        """Story 8.2 D1: `review.settle_minutes` after the push that brought
        the head; a push GitHub gives no time for counts as seen now."""
        now = self.now()
        try:
            pushed = datetime.fromisoformat(
                (proof.pushed_at or "").replace("Z", "+00:00")
            )
            pushed = min(pushed, now)
        except (ValueError, TypeError):  # none, or without a time zone
            pushed = now
        return (pushed + timedelta(minutes=self.cfg.review.settle_minutes)).isoformat()

    def _enqueue(self, queue: Queue, head: PullHead, proof: PushProof) -> bool:
        """Bring the head into the queue, returning whether it may start."""
        finishing = self._finishing(queue, head)
        row = self.state.db.execute(
            "SELECT * FROM jobs WHERE repo = ? AND pr = ? AND head_sha = ?",
            (head.repo, head.number, head.head_sha),
        ).fetchone()
        job = Job.from_row(row) if row is not None else None
        rerun = job.reruns if job is not None else 0
        if job is not None and job.overtaken_by is not None:
            queue.overtake(job.id, None)  # the branch is back on this head
        if job is None and self._publisher is not None:
            where = f"{head.repo}#{head.number} {head.head_sha[:7]}"
            try:
                rerun, github_id = self._publisher.review_history(head)
            except Exception as error:
                log.warning(
                    "%s: its review on GitHub could not be looked up (%s): no job "
                    "until the next poll",
                    where,
                    _describe(error),
                )
                # A newer head still replaces older work while discovery retries.
                queue.supersede_pr(head.repo, head.number, head.head_sha, finishing)
                return False
            if github_id is not None:
                job = queue.adopt(
                    head,
                    ADOPTED,
                    rerun=rerun,
                    github_id=github_id,
                    finishing=finishing,
                )
                log.info("job %d %s: %s", job.id, where, ADOPTED)
                return False
        if job is not None and (
            job.state in (JobState.DONE, JobState.FAILED)
            or (
                job.state in UNFINISHED_STATES
                and job.stop_reason is None
                and job.base_ref == head.base
                and _verified(job)
            )
        ):
            # nothing an enqueue would change: spare the triage reads
            queue.supersede_pr(head.repo, head.number, head.head_sha, finishing)
            self._rerun(queue, job, head)
            if job.state in WAITING_STATES and self._triage_outdated(job):
                self._retriage(queue, job, head)
            return True
        # story 3.3 D1: the PR's last published review, for a delta review;
        # never for a rerun, a fresh full review (story 7.6, gate O1)
        previous = (
            deltas.previous_review(self.state, self._publisher, head)
            if self._publisher is not None and not rerun
            else None
        )
        try:
            found: Any = fetch_triage(self.reader, self.cfg, head, previous)
        except TriageIncomplete as incomplete:
            found = incomplete
            usable = (
                job is not None and _verified(job) and job.base_ref in (None, head.base)
            )
            if incomplete.retryable and not usable:
                # Story 8.2 D10: left to the next polls, never a final failure
                log.warning(
                    "%s#%d %s: not triaged (%s); the next poll tries again",
                    head.repo,
                    head.number,
                    head.head_sha[:7],
                    incomplete.reason,
                )
                queue.supersede_pr(head.repo, head.number, head.head_sha, finishing)
                return False
        if job is not None and job.state in (JobState.SUPERSEDED, JobState.CANCELLED):
            # Story 9.1 D4: what the PR shows of it starts over. Before the
            # job: a crash in between leaves it ended, for the next poll.
            if not self.publisher.reopen(head):
                queue.supersede_pr(head.repo, head.number, head.head_sha, finishing)
                return False
            self._settled.discard(job.id)
        queue.enqueue(
            head,
            found,
            rerun=rerun,
            runnable_at=self._runnable_at(proof),
            finishing=finishing,
        )
        return True

    def _retriage(self, queue: Queue, job: Job, head: PullHead) -> None:
        """Story 8.2 D7: size a waiting head against the review published
        since. It is not admitted before (`_claimable`)."""
        previous = deltas.previous_review(self.state, self.publisher, head)
        try:
            found = fetch_triage(self.reader, self.cfg, head, previous)
        except TriageIncomplete as incomplete:
            log.warning(
                "job %d: not triaged again (%s); the next poll tries again",
                job.id,
                incomplete.reason,
            )
            return
        if queue.retriage(job.id, found):
            log.info(
                "job %d: triaged again after the review of %s",
                job.id,
                previous.head_sha[:7] if previous else "no other head",
            )

    def _rerun(self, queue: Queue, job: Job, head: PullHead) -> None:
        """Story 7.6 D11: a head published unfinished, still the PR's
        eligible head, is reviewed afresh once per approver's
        `/columba go <sha>` posted after that publication. A head whose
        review was complete, a command already consumed, the original
        approval and an older command change nothing."""
        if job.state != JobState.DONE or not job.published_unfinished:
            return  # V4: the flag, whatever the reason's text
        post = self.state.get_post(
            job.repo, job.pr, job.head_sha, "review", rerun=job.reruns
        )
        if post is None or post["state"] != "done":
            return
        command = money.rerun_command(
            self.reader, self.cfg, self.state, job, published_at=post["updated_at"]
        )
        if command is None:
            return
        # Decisions Log 2026-12-03: a fresh full review, never a delta
        full = full_review(job.triage, self.cfg) if "areas" in job.triage else None
        if queue.rerun(
            job.id,
            command.comment_id,
            triage=full,
            base_sha=head.base_sha,
            base_ref=head.base,
        ):
            log.info(
                "job %d: fresh review of an unfinished head (rerun %d)",
                job.id,
                job.reruns + 1,
            )
            # the new review is reconciled and shown afresh
            self._settled.discard(job.id)
            self._no_review.discard(job.id)

    # --- D3.2: image and stack ----------------------------------------------------

    def refresh_image(self) -> None:
        self._refresh(
            "image build",
            stale=lambda: self.image_is_stale(self.cfg),
            refresh=lambda: self.build_image(self.cfg),
        )

    def refresh_stack(self) -> None:
        """Story 8.5 D1: the Odoo stack, before anything is claimed."""
        if not self.cfg.e2e.enabled:
            return
        self._refresh(
            "stack sync",
            stale=lambda: self.stack_is_stale(self.cfg),
            refresh=lambda: self.sync_stack(
                self.cfg, self.app, on_step=lambda step: log.info("stack: %s", step)
            ),
        )

    def refresh_plugins(self) -> None:
        """Story 9.2 D1: the team's rules plugins, kept as the stack is."""
        self._refresh(
            "rules plugins sync",
            stale=lambda: plugins.is_stale(self.cfg),
            refresh=lambda: plugins.sync(self.cfg),
        )

    def _refresh(
        self, name: str, *, stale: Callable[[], bool], refresh: Callable[[], Any]
    ) -> None:
        """When no review runs and it is stale; after a failure, again in an
        hour, and people are told once it has failed for a day (D5)."""
        if self.scheduler.active() or self.monotonic() < self._retry_at.get(
            name, float("-inf")
        ):
            return
        if not stale():
            self._failing.worked(name)  # also when refreshed by hand
            return
        try:
            refresh()
        except stack.StackInUse as error:
            log.debug("%s: %s", name, error)  # not a failure: the next iteration
        except Exception as error:
            self._retry_at[name] = self.monotonic() + REFRESH_RETRY_SECONDS
            ours = isinstance(error, image.ImageBuildError | stack.StackError)
            log.error(
                "%s failed (%s): the current one stays; retried in an hour",
                name,
                error if ours else _describe(error),
            )
            if self._failing.failed(name, self.now()) >= REFRESH_ALERT_AFTER:
                self.incident(
                    f"{name.replace(' ', '-')}-failing",
                    f"the {name} has been failing for a day",
                    f"The {name} has failed for more than a day. Reviews go on"
                    " with the last good one, which gets older.",
                )
        else:
            self._failing.worked(name)
            log.info("%s done", name)

    # --- incidents (FR38, story 8.5) -----------------------------------------------

    def incident(
        self, key: str, title: str, text: str, *, state: State | None = None
    ) -> None:
        """Tell people about a problem of Columba's own: one open issue per
        `key`, however often this is called. Never raises. A worker thread
        passes its own `state`. `title` and `text` are controller text: no
        data, no machine or database name."""
        self._step(
            "incident",
            incidents.report,
            self.cfg,
            state or self.state,
            self.app,
            incidents.Incident(key, title, text),
        )

    def sign_of_life(self) -> None:
        """Story 9.3 D1: what tells the outside check that Columba polls, on a
        thread of its own so that a slow GitHub holds up nothing else. A
        failed write waits for the next half hour too: the check allows for
        several."""
        if self.cfg.mode != "live" or self.monotonic() < self._sign_at:
            return
        if self.signing is not None and self.signing.is_alive():
            return  # one at a time
        self._sign_at = self.monotonic() + incidents.SIGN_EVERY.total_seconds()
        signing = threading.Thread(
            target=self._step,
            args=("sign of life", incidents.sign_of_life, self.cfg, self.app),
            kwargs={"polled_at": self.now()},
            daemon=True,
        )
        signing.start()
        self.signing = signing

    # --- D3.5: spend alert ---------------------------------------------------------

    def alert(self) -> None:
        money.spend_alert(
            self.state,
            self.cfg,
            now=self.now(),
            sink=money.alert_sink(self.cfg, self.state, self.app),
        )

    # --- AC4: status display ------------------------------------------------------

    def _head(
        self, job: Job, poll: Poll, cache: dict[tuple[str, int], PullHead | None]
    ) -> PullHead | None:
        """The job's own head, built from the PR as read now. None when
        GitHub cannot be read."""
        pr = poll.heads.get((job.repo, job.pr))
        if pr is None:
            if (job.repo, job.pr) not in cache:
                path = f"/repos/{self.cfg.github.org}/{job.repo}/pulls/{job.pr}"
                try:
                    cache[(job.repo, job.pr)] = PullHead.from_api(
                        job.repo, self.reader.get(path)
                    )
                except (GitHubError, httpx.HTTPError, KeyError, TypeError) as error:
                    log.warning(
                        "job %d: cannot read %s#%d (%s)",
                        job.id,
                        job.repo,
                        job.pr,
                        _describe(error),
                    )
                    cache[(job.repo, job.pr)] = None
            pr = cache[(job.repo, job.pr)]
        if pr is None:
            return None
        return replace(
            pr,
            head_sha=job.head_sha,
            base=job.base_ref or pr.base,
            base_sha=job.review_base or job.base_sha,
        )

    def pause_reason(self, job: Job, state: State | None = None) -> PauseReason:
        latched = job.review_id is not None and TokenStore(
            state or self.state
        ).exhausted(job.review_id)
        if latched:
            return money.pause_reason(job, self.cfg)
        if _reason_is(job, resumes.BUDGET_USED):
            return PauseReason.BUDGET_USED
        return PauseReason.INTERRUPTED

    def display(self, poll: Poll) -> None:
        """Show each job's state on its check and its started comment (FR4,
        FR43). Creates them only for heads this iteration's successful poll
        found eligible, listed and proven; otherwise updates existing ones.
        A waiting review has its check alone (story 8.2 D2): the comment
        comes when it starts (`_Worker.prepare`), or here when an approver
        must release it. Writes nothing when what is shown is current."""
        publisher = self.publisher
        queued = [
            job
            for job in load_jobs(self.state, frozenset({JobState.QUEUED}))
            if listed(self.cfg, job.repo, job.pr) and not job.settling(self.now())
        ]
        positions = {job.id: n for n, job in enumerate(queued, 1)}
        cache: dict[tuple[str, int], PullHead | None] = {}
        for job in load_jobs(self.state):
            if job.id in self._settled or job.state == JobState.DONE:
                continue  # done: the publication reconciliation finishes it
            key = (job.repo, job.pr, job.head_sha)
            ended = job.state not in UNFINISHED_STATES
            if ended and job.review_id is not None and job.id not in self._no_review:
                continue  # a review may exist: reconciliation answers first
            if publisher.shown_final(*key):
                if ended:
                    self._settled.add(job.id)
                continue
            comment = job.state == JobState.WAITING_OK
            create = (
                key in poll.creatable
                and job.state != JobState.RUNNING
                and not ended
                and not publisher.shown(*key, comment=comment)
            )
            if not create and not publisher.has_check(*key):
                if ended:
                    self._settled.add(job.id)
                continue
            head = self._head(job, poll, cache)
            if head is None:
                continue
            try:
                self._show(
                    job, head, positions.get(job.id), create=create, comment=comment
                )
            except Exception as error:
                log.warning("job %d: status not shown (%s)", job.id, _describe(error))

    def _show(
        self,
        job: Job,
        head: PullHead,
        position: int | None,
        *,
        create: bool,
        comment: bool,
    ) -> None:
        publisher = self.publisher
        details: dict[str, Any] = {}
        match job.state:
            case JobState.QUEUED:
                status = Status.QUEUED
                if job.settling(self.now()):
                    details["starts_at"] = job.runnable_at
                elif position is not None:
                    details["position"] = position
                else:
                    return
            case JobState.WAITING_FUNDS:
                status = Status.WAITING_FUNDS
            case JobState.WAITING_OK:
                status = Status.WAITING_OK
            case JobState.RUNNING:
                status = Status.RUNNING
                details.update(_attempt(job))
            case JobState.PAUSED:
                status = Status.PAUSED
                details["pause"] = self.pause_reason(job)
            case JobState.SUPERSEDED:
                new = job.superseded_by
                if isinstance(new, str) and SHA.fullmatch(new) and new != job.head_sha:
                    publisher.finish(head, None, Reason.SUPERSEDED)
                    publisher.set_status(head, Status.SUPERSEDED, new_sha=new)
                else:
                    publisher.finish(head, None, Reason.SUPERSEDED)
                    publisher.set_status(head, Status.BASE_CHANGED)
                return
            case JobState.CANCELLED:
                reason = (
                    Reason.PR_CLOSED
                    if job.reason == "PR closed"
                    else Reason.NOT_ELIGIBLE
                )
                publisher.finish(head, None, reason)
                publisher.set_status(head, Status.CANCELLED, reason=reason)
                return
            case JobState.FAILED:
                publisher.finish(head, None, _show_failed(job))
                publisher.set_status(head, Status.FAILED)
                return
            case _:
                return
        if create:
            position = details.pop("position", None)
            publisher.start(head, position, status=status, comment=comment, **details)
            if not comment:
                return
        publisher.set_status(head, status, **details)
        publisher.set_check(head, status, **details)

    # --- AC5 and AC3.4: publication reconciliation -------------------------------

    def reconcile(self) -> None:
        """Every iteration, from durable records: a claimed head whose
        findings were archived (a review may exist) or whose result was held
        is looked up until the lookup answers. A review makes the job done
        and finalizes it with the verdict of the findings archived before the
        first send (nothing is re-posted); a held result with no review makes
        it done and held. A read error or a create in doubt: next iteration.
        A crash after finalization, a missed publication window or a cleanup
        warning on the reason changes none of this."""
        publisher = self.publisher
        cache: dict[tuple[str, int], PullHead | None] = {}
        for job in load_jobs(self.state, RECONCILED_STATES):
            if (
                job.review_id is None
                or job.id in self._settled
                or job.id in self._no_review
            ):
                continue
            key = (job.repo, job.pr, job.head_sha)
            if not publisher.has_started(*key) or not publisher.publication_attempted(
                *key
            ):
                # nothing was ever sent or held for this head
                if job.state == JobState.DONE:
                    self._settled.add(job.id)
                else:
                    self._no_review.add(job.id)
                continue
            if job.state == JobState.DONE and publisher.comment_final(*key):
                self._settled.add(job.id)
                continue
            head = self._head(job, NO_POLL, cache)
            if head is None:
                continue  # kept: the next iteration asks again
            try:
                self._reconcile_one(job, head)
            except Exception as error:
                log.warning(
                    "job %d: publication not reconciled (%s)", job.id, _describe(error)
                )

    def _reconcile_one(self, job: Job, head: PullHead) -> None:
        publisher = self.publisher
        key = (job.repo, job.pr, job.head_sha)
        outcome = publisher.review_status(head)
        if outcome == Outcome.ALREADY_PUBLISHED:
            findings = publisher.archived_findings(head)
            if findings is None:
                log.error("job %d: its review exists but no archived findings", job.id)
                return
            # the verdict stored before the first send (story 2.6); an older
            # archive has none: its findings alone decided, by the rule it
            # was posted under (Decisions Log 2026-12-09)
            decision = publisher.archived_decision(head) or decide_legacy(findings)
            publisher.finalize(
                head,
                decision.verdict,
                decision.reason,
                status=Status.DONE,
                review_url=_review_url(publisher.published_review_url(head)),
            )
            unfinished = publisher.archived_unfinished(head)  # story 7.6
            Queue(self.state).mark_published(
                job.id, UNFINISHED if unfinished else "published", unfinished=unfinished
            )
        elif outcome is None and publisher.held_record(head):
            # no review and no create in doubt: the hold is confirmed
            publisher.finalize(head, None, Reason.RESULT_HELD, status=Status.HELD)
            Queue(self.state).mark_published(job.id, "result held")
        elif outcome is None:
            self._no_review.add(job.id)  # definite: the display shows its end
            return
        else:
            return  # a create in doubt or a read that failed: next iteration
        if publisher.comment_final(*key):
            self._settled.add(job.id)

    # --- AC3: the worker ---------------------------------------------------------

    def _start(
        self, claim: Job, should_stop: Callable[[], str | None]
    ) -> Ending | launcher.RunResult:
        state = State(self.cfg.db_path)
        try:
            publisher = self.publisher_factory(state)
            return _Worker(self, claim, should_stop, state, publisher).run()
        finally:
            state.db.close()


def _review_url(url: str | None) -> str | None:
    return url if isinstance(url, str) and REVIEW_URL.fullmatch(url) else None


def job_head(job: Job) -> PullHead:
    """The head a job reviews, from what is stored of it. Its title is not,
    nor whether its author is a bot, nor whether it is a draft and its labels:
    what publishes judges the PR as read then (`recheck`), never this."""
    return PullHead(
        repo=job.repo,
        number=job.pr,
        head_sha=job.head_sha,
        head_repo=job.head_repo,
        head_ref=job.head_ref or "",
        author=job.author,
        author_is_bot=False,
        base=job.base_ref or "",
        base_sha=job.review_base or job.base_sha,
        draft=False,
        labels=frozenset(),
        title="",
    )


def ran_long_enough(job: Job, cfg: Config, now: datetime) -> bool:
    """Story 8.2 D3: whether a claimed review is kept when newer commits
    build on its head: it ran for `review.finish_after_minutes`, or only has
    its collected result to publish."""
    return (
        job.overtaken_by is not None
        or job.resume_from == resumes.PUBLISH
        or job.ran_for(now) >= timedelta(minutes=cfg.review.finish_after_minutes)
    )


def _attempt(job: Job) -> dict[str, int]:
    """Story 3.2 D7: a resumed review's started comment names its attempt."""
    return {"attempt": job.resumes + 1} if job.resumes else {}


def _with_collected(result: launcher.RunResult, collected: Path) -> launcher.RunResult:
    """The run's result read from its collected directory (story 7.6)."""
    if result.frozen is not None and result.frozen.dir == collected:
        return result
    files = result.frozen.files if result.frozen is not None else {}
    return replace(result, frozen=launcher.Frozen(collected, files, {}, ()))


def _answered(review_dir: Path) -> frozenset[str]:
    """The findings with replies in the launch's snapshot (story 8.7)."""
    return cp.answered_findings(texts.recorded(review_dir).answers)


def _areas(triage: dict[str, Any] | None) -> tuple[str, ...]:
    """The triage areas a progress label may name (story 7.7 D5)."""
    areas = (triage or {}).get("areas") or ()
    return tuple(
        area["name"]
        for area in areas
        if isinstance(area, dict) and isinstance(area.get("name"), str)
    )


def _latched(cfg: Config, review_id: str, timeout: float | None = None) -> bool:
    """Read on its own connection: the stop monitor's thread calls it too
    (with STOP_READ_TIMEOUT_SECONDS: it reads again)."""
    state = State(cfg.db_path, timeout=timeout)
    with closing(state.db):
        return TokenStore(state).exhausted(review_id)


class _Worker:
    """One claim, on a scheduler worker thread (AC3)."""

    def __init__(
        self,
        controller: Controller,
        claim: Job,
        should_stop: Callable[[], str | None],
        state: State,
        publisher: Publisher,
    ):
        self.c = controller
        self.cfg = controller.cfg
        self.claim = claim
        self.scheduler_stop = should_stop
        self.state = state
        self.publisher = publisher
        assert claim.review_id is not None
        self.review_id = claim.review_id
        self.live: reports.Report | None = None  # story 7.6: a live result
        self.search: Any = None  # story 7.5: the companion search
        self.inputs: texts.Inputs | None = None  # story 8.7
        self.diff: Diff | None = None  # story 8.2 D6: the reviewed commit's
        self.finishes = True  # story 8.2: it may, before newer commits

    def stop(self) -> str | None:
        """The scheduler's stop, or the review's latch (FR35)."""
        return self.scheduler_stop() or (
            "exhausted"
            if _latched(self.cfg, self.review_id, STOP_READ_TIMEOUT_SECONDS)
            else None
        )

    def run(self) -> Ending | launcher.RunResult:
        claim = self.claim
        self._record_queue()
        if claim.resume_from == resumes.PUBLISH:
            head = job_head(claim)
            with LivePage(self.cfg, claim, head, self.publisher.show_page) as page:
                if claim.review_dir:
                    page.follow(Path(claim.review_dir))
                return self.publish_checkpoint()
        try:
            ready = self.prepare()
        except Exception as error:  # nothing issued yet: free the slot
            log.warning("job %d: not launched (%s)", claim.id, _describe(error))
            return Ending(JobState.QUEUED, "pre-launch check failed")
        if isinstance(ready, Ending):
            return ready
        head, reader_token = ready
        previous_head = previous_review_head(claim.triage)
        previous = None
        if previous_head is not None:
            # story 3.3 D3: the review priced at triage, or none
            previous = self._previous_findings(previous_head)
            if previous is None:
                return Ending(JobState.FAILED, PREVIOUS_UNAVAILABLE)

        # 3. The run. A launch error propagates: the scheduler frees the
        # slot only when nothing was issued (AC7).
        with LivePage(self.cfg, claim, head, self.publisher.show_page) as page:
            return self._review(head, reader_token, previous, page)

    def _review(
        self,
        head: PullHead,
        reader_token: str,
        previous: dict[str, Any] | None,
        page: LivePage,
    ) -> Ending:
        """Steps 3 and 4, with their page on the check (story 9.4)."""
        claim = self.claim
        areas = _areas(claim.triage)

        def on_progress(step: str) -> None:
            label = launcher.progress_label(step, areas=areas)
            if label is not None:
                page.say(label)

        def on_review_dir(root: Path) -> None:
            page.follow(root)
            self._record_review_dir(root)

        try:
            result = self.c.launch(
                head,
                self.cfg,
                app=self.c.app,
                tokens=ClaimTokens(self.state, claim, TokenStore(self.state)),
                reader_token=reader_token,
                context7_key=self.c.context7_key,
                on_progress=on_progress,
                review_id=self.review_id,
                triage=claim.triage,
                budget_usd=Decimal(str(claim.budget_usd)),
                should_stop=self.stop,
                state=self.state,
                resume=self._resume(),
                on_review_dir=on_review_dir,
                on_session=self._record_session,
                previous_findings=previous,
                staging=self.c.staging,
                companion_search=self.search,
                companion_pins=self._companion_pins(),
                last_launch=self._last_launch(),
                inputs=self.inputs,
            )
        except launcher.EnvironmentFailed as error:
            if not self._cancelled():
                self._report([incidents.of_preparation(error, self.review_id)])
            raise

        # 4. After the run.
        try:
            ending = self.after(head, result)
        except Exception as error:  # never hold the slot as "cleanup unresolved"
            log.error("job %d: after the run: %s", claim.id, _describe(error))
            ending = Ending(JobState.FAILED, PUBLICATION_FAILED, result)
        # after the publication, which it never delays
        if ending.state not in (JobState.CANCELLED, JobState.SUPERSEDED) and (
            not self._cancelled()
        ):
            self._report_environment(result)
        return ending

    def _cancelled(self) -> bool:
        """The scheduler wants this review stopped. Unreadable: no."""
        try:
            return self.scheduler_stop() is not None
        except Exception as error:
            log.warning("job %d: stop not read (%s)", self.claim.id, _describe(error))
            return False

    def _report_environment(self, result: launcher.RunResult) -> None:
        """Story 8.5 D5: a database that did not come up for a reason that
        is not the PR's. A stopped review's databases prove nothing."""
        if "stopped" in (result.outcome, result.stop):
            return
        collected = result.session_dir.parent / reports.COLLECTED
        if not (collected / reports.ENV_STATUS).is_file():
            return
        status = reports.read_env_status(collected)
        if status is not None:
            self._report(incidents.of_environment(status, self.review_id))

    def _report(self, found: list[incidents.Incident]) -> None:
        for one in found:
            self.c.incident(one.key, one.title, one.text, state=self.state)

    def _record_queue(self) -> None:
        """D5 (story 2.6): the wait from enqueue to this claim. A resumed
        claim marks its new attempt instead (story 3.2 D7): each attempt's
        phases follow under the same review id."""
        if self.claim.started_at is None:
            return
        if self.claim.resumes:
            event = phases.Event(
                "resume", self.claim.started_at, self.claim.started_at, "ok"
            )
        else:
            event = phases.Event(
                "queue", self.claim.enqueued_at, self.claim.started_at, "ok"
            )
        try:
            phases.record(self.state.db, self.review_id, event)
        except (phases.PhaseError, sqlite3.Error) as error:
            log.warning("job %d: queue time not recorded (%s)", self.claim.id, error)

    def prepare(self) -> Ending | tuple[PullHead, str]:
        """Steps 1 and 2: nothing is issued here. The fresh head and the
        reader token, or how the claim ends."""
        claim = self.claim
        try:
            repo = self.cfg.repo(claim.repo)
        except KeyError:
            return Ending(JobState.CANCELLED, "the repo is no longer watched")

        # 1. Right before launch: the PR read again, judged on that copy.
        fresh = recheck(
            self.c.reader,
            self.cfg,
            repo,
            claim.pr,
            head_sha=claim.head_sha,
            base_ref=claim.base_ref,
        )
        match fresh.kind:
            case "unreadable":
                return Ending(JobState.QUEUED, "GitHub unreadable before launch")
            case "moved":
                return Ending(JobState.QUEUED, fresh.problem)
            case "closed":
                return Ending(JobState.CANCELLED, "PR closed")
            case "refused":
                return Ending(JobState.CANCELLED, fresh.problem)
            case "no_proof":
                return Ending(JobState.CANCELLED, f"no push proof: {fresh.problem}")
        assert fresh.head is not None and fresh.proof is not None
        try:
            head = self._on_review_base(fresh.head, fresh.proof)
        except (GitHubError, httpx.HTTPError):
            return Ending(JobState.QUEUED, "GitHub unreadable before launch")

        # 2. Started comment and check, status running; the recheck above is
        # the evidence that allows creating them.
        try:
            attempt = _attempt(claim)
            shown = self.publisher.start(
                head, status=Status.RUNNING, **attempt
            ) or self.publisher.set_status(head, Status.RUNNING, **attempt)
            reader_token = self.c.app.token(Role.READER)
            # story 7.5: the companion PRs found (or fetched again at their
            # pinned SHAs on a resume) with the reader's client
            self.search = launcher.companion_search(self.c.reader, self.cfg, head)
            self.inputs = self._inputs(head)
        except Exception as error:
            log.warning("job %d: not started (%s)", claim.id, _describe(error))
            return Ending(JobState.QUEUED, "GitHub unavailable before launch")
        if shown is not None:
            return Ending(JobState.QUEUED, f"publication {shown} before launch")
        return head, reader_token

    def _on_review_base(self, head: PullHead, proof: PushProof) -> PullHead:
        """Story 8.1 D1, D2: the head on the base its review runs on, the
        base branch's tip read at the first claim; a resumed review keeps
        the one it started on, wherever the branch is now."""
        base = self.claim.review_base or branch_tip(
            self.c.reader, self.cfg, head.repo, head.base
        )
        head = replace(head, base_sha=base)
        Queue(self.state).record_launch(self.claim, head, proof)
        return head

    # --- story 3.2: a resumed claim ----------------------------------------

    def _resume(self) -> launcher.Resume | None:
        """How the launch resumes (D5.2, story 7.5 D7: the session's next
        attempt), or None: a launch in a new directory (D5.3, and every
        first attempt)."""
        claim = self.claim
        if claim.resume_from != resumes.SESSION or not claim.review_dir:
            return None
        root = Path(claim.review_dir)
        session = resumes.valid_session_id(claim.session_id)
        if session is None or resumes.transcript(root, session) is None:
            return None  # the transcript is gone: the review again
        return launcher.Resume(root, session)

    def _companion_pins(self) -> list[dict[str, Any]] | None:
        """The companions this review's last launch pinned, for an attempt
        that starts over in a new directory: the same code as before,
        whatever was pushed to them since (story 8.1 D7). None on a first
        attempt, and for a review now on another base (a PR that targets
        another branch)."""
        root = self._last_launch()
        return root and launcher.pinned_companions(resumes.recorded_job(root))

    def _last_launch(self) -> Path | None:
        """The directory of this review's last launch, if it was on the
        same base."""
        claim = self.claim
        root = resumes.review_root(claim, self.cfg)
        recorded = resumes.recorded_job(root) if root is not None else None
        if (
            recorded is None
            or recorded.get("review_id") != claim.review_id
            or recorded.get("base_sha") != claim.review_base
        ):
            return None
        return root

    def _inputs(self, head: PullHead) -> texts.Inputs:
        """Story 8.7: what people wrote about the PR, read at the review's
        first launch and kept by the next ones. The answers and what was
        declined go with the previous findings, so a review without them (a
        first one, a `/columba go` rerun) has none."""
        if (root := self._last_launch()) is not None:
            return texts.recorded(root)
        description = texts.description(self.search.body)
        previous = previous_review_head(self.claim.triage)
        if previous is None:
            return texts.Inputs(description)
        return texts.Inputs(
            description,
            self.publisher.answers(head, previous, self.search.roster),
            deltas.declined(self.state, self.publisher, head),
        )

    def _record_review_dir(self, root: Path) -> None:
        Queue(self.state).record_checkpoint(self.claim, review_dir=str(root))

    def _record_session(self, session_id: str) -> None:
        Queue(self.state).record_checkpoint(self.claim, session_id=session_id)

    def _previous_findings(self, head_sha: str) -> dict[str, Any] | None:
        claim = self.claim
        return self.publisher.published_findings(claim.repo, claim.pr, head_sha)

    def publish_checkpoint(self) -> Ending:
        """Without a model call (story 7.5 D7, 7.6 D9): a live review's
        collected result, or its last checkpoint collected with stop
        `interrupted`, is published after the usual re-checks of the
        publication. Story 8.2 D12: nothing is launched, so nothing here
        asks for the exact head or a credential; the publication judges the
        PR against what is stored of the launch."""
        claim = self.claim
        head = job_head(claim)
        try:
            path = f"/repos/{self.cfg.github.org}/{claim.repo}/pulls/{claim.pr}"
            pull = PullHead.from_api(claim.repo, self.c.reader.get(path))
        except Exception as error:  # paused again: the result is kept
            log.warning("job %d: not published (%s)", claim.id, _describe(error))
            return Ending(JobState.QUEUED, "GitHub unreadable before publication")
        if claim.base_ref is None:  # claimed before the column
            head = replace(head, base=pull.base)
        collected = Path(claim.review_dir or "") / reports.COLLECTED
        if claim.review_dir and not reports.is_live(collected):
            # story 7.5 D7: a live review that cannot resume publishes its
            # last checkpoint with stop `interrupted`; with newer commits it
            # gives way to them instead (story 8.2 D8)
            self.finishes = False
            self._collect_interrupted(head)
        if claim.review_dir and reports.is_live(collected):
            # story 7.6 D9: the collected live result, without a model call
            result = launcher.RunResult(
                self.review_id,
                "ok",
                None,
                0,
                launcher.Frozen(collected, {}, {}, ()),
                Path(claim.review_dir) / "session",
                secrets=tuple(s for s in (self.c.context7_key,) if s),
            )
            try:
                return self.after(head, result)
            except Exception as error:  # never hold the slot
                log.error("job %d: after the run: %s", claim.id, _describe(error))
                return Ending(JobState.FAILED, PUBLICATION_FAILED, result)
        log.warning("job %d: checkpoint not publishable", claim.id)
        return Ending(JobState.FAILED, "checkpoint unusable")

    def _collect_interrupted(self, head: PullHead) -> None:
        try:
            dirs = launcher.live_dirs(
                launcher.resumed_dirs(
                    head,
                    self.cfg,
                    Path(self.claim.review_dir or ""),
                    self.review_id,
                )
            )
            if dirs.live:
                launcher.collect_interrupted(dirs)
        except (launcher.LaunchError, OSError, ValueError) as error:
            log.warning(
                "job %d: checkpoint not collected (%s)",
                self.claim.id,
                _describe(error),
            )

    def after(self, head: PullHead, result: launcher.RunResult) -> Ending:
        if _UNRESOLVED.intersection(result.cleanup):
            # the claim waits for recovery, whatever the outcome; nothing posts
            return Ending(JobState.FAILED, result.error, result)
        if self.scheduler_stop() is not None:
            return Ending(JobState.FAILED, result.error, result)  # the stop applies
        collected = reports.collected_dir(
            result.frozen.dir if result.frozen else None, result.session_dir
        )
        if collected is not None:
            return self.after_live(head, result, collected)
        if self._pauses(result):
            return self.paused(head, result)
        match result.outcome:
            case "ok":
                return self.publish(head, result)
            case "invalid_findings":
                return Ending(JobState.FAILED, INVALID_FINDINGS, result)
            case _:
                return Ending(JobState.FAILED, result.error or result.outcome, result)

    def after_live(
        self, head: PullHead, result: launcher.RunResult, collected: Path
    ) -> Ending:
        """Story 7.6: a live result publishes its last coherent checkpoint,
        unfinished at a stop; a latched run too, with stop `funds` or
        `runaway` (D9). Refused (incoherent without a stop): invalid
        findings; refused and latched: paused as today."""
        loaded = reports.load(
            collected,
            reports.read_env(collected),
            minutes=self.cfg.review.timeout_minutes,
        )
        latched = _latched(self.cfg, self.review_id)
        result = _with_collected(result, collected)
        if isinstance(loaded, reports.Refused):
            log.warning(
                "job %d: live result refused (%s)",
                self.claim.id,
                "; ".join(loaded.problems[:5]),
            )
            if latched:
                return self.paused(head, result)
            return Ending(JobState.FAILED, INVALID_FINDINGS, result)
        if latched and loaded.stop not in ("funds", "runaway"):
            pause = money.pause_reason(self.claim, self.cfg)
            loaded.with_stop(LATCH_STOPS.get(pause, "runaway"))
        elif loaded.stop == "budget":
            # story 7.5 D6: the final reserve reached in a grant the month's
            # room had cut
            pause = money.pause_reason(self.claim, self.cfg)
            loaded.with_stop(LATCH_STOPS.get(pause, "budget"))
        self.live = loaded
        return self.publish(head, result)

    def _pauses(self, result: launcher.RunResult) -> bool:
        """The latch pauses the review. A live result publishes as
        unfinished instead (story 7.6 D9)."""
        if self.live is not None:
            return False
        return _latched(self.cfg, self.review_id)

    def paused(self, head: PullHead, result: launcher.RunResult) -> Ending:
        pause = money.pause_reason(self.claim, self.cfg)
        try:
            self.publisher.set_status(head, Status.PAUSED, pause=pause)
        except Exception as error:
            log.warning("job %d: pause not shown (%s)", self.claim.id, _describe(error))
        return Ending(JobState.PAUSED, f"runaway guard ({pause})", result)

    def _frozen_findings(self, result: launcher.RunResult) -> dict[str, Any] | None:
        frozen = result.frozen
        if frozen is None or not frozen.findings_ok:
            return None
        try:
            data = json.loads(frozen.files["findings.json"].read_text(encoding="utf-8"))
        except (OSError, ValueError, KeyError):
            return None
        return data if isinstance(data, dict) else None

    def _done_by(self, result: launcher.RunResult) -> str:
        metadata = {}
        run = result.frozen.files.get("run.json") if result.frozen else None
        if run is not None:
            try:
                record = json.loads(run.read_text(encoding="utf-8"))
                if isinstance(record, dict):
                    metadata = record
            except (OSError, ValueError, RecursionError):
                pass  # Older or unreadable records use controller defaults.
        effort = metadata.get("effort")
        if effort not in REVIEW_EFFORTS:
            effort = self.cfg.review.effort
        version = metadata.get("claude_code_version")
        if not isinstance(version, str) or not _CODE_VERSION.fullmatch(version):
            version = None

        rows = self.state.db.execute(
            "SELECT model, state, cost_usd, reserved_usd FROM calls"
            " WHERE review_id = ? ORDER BY id",
            (self.review_id,),
        )
        total = Decimal(0)
        unsettled = False
        models = {}
        for model, status, cost, reserved in rows:
            if (
                status == "settled"
                and model
                and model != self.cfg.review.background_model
            ):
                models[model] = None
            # An incomplete row's cost_usd is already its booked cost.
            total += usd(reserved if status == "pending" else cost)
            unsettled |= status != "settled"
        # Apply the publication guard to the provider's labels before formatting.
        labels = [
            model
            for model in models
            if _MODEL_ID.fullmatch(model)
            and not scan({"model": model}, diff_text="", secrets=result.secrets)
        ]
        if unsettled:
            cost = f"at most {total.quantize(_CENT, rounding=ROUND_CEILING)} $"
        elif 0 < total < _CENT:
            cost = "under 0.01 $"
        else:
            cost = f"{total.quantize(_CENT, rounding=ROUND_HALF_UP)} $"
        return done_by_line(
            labels or [self.cfg.review.model], effort, version, cost, self._wall()
        )

    def _wall(self) -> str | None:
        """The review's wall time, from its claim to now (its publication)."""
        try:
            claimed = datetime.fromisoformat(self.claim.started_at or "")
        except ValueError:
            return None
        return duration_text((datetime.now(UTC) - claimed).total_seconds())

    def _apply_rules(
        self, head: PullHead, findings: dict[str, Any], result: launcher.RunResult
    ) -> dict[str, Any]:
        """Story 3.4: questions must point at a line of the PR or its base
        (D3); critical paths and changed agent docs ask for a human (D1, D4).
        Lines are read from the base checkout's git objects, which the review
        could only read."""
        assert result.frozen is not None
        base = result.frozen.dir.parent / "base"  # ReviewDirs: root/frozen, root/base
        lines = rules.git_line_count(
            base, launcher._git_env(self.cfg.state_dir.resolve())
        )
        triage = self.claim.triage or {}
        # Story 5.4 D3: only the recorded job.json has the tour edits.
        recorded = resumes.recorded_job(result.frozen.dir.parent) or {}
        tour_edits = (recorded.get("triage") or {}).get("tour_edits")
        if isinstance(tour_edits, list) and all(isinstance(p, str) for p in tour_edits):
            triage = {**triage, "tour_edits": tour_edits}
        findings, dropped = rules.check_questions(
            findings, triage, lines, base_sha=head.base_sha, head_sha=head.head_sha
        )
        if dropped:
            log.warning(
                "job %d: dropped %d question(s) that name no line of the PR or"
                " its base",
                self.claim.id,
                dropped,
            )
        return rules.add_human_needed(findings, triage, self.cfg.review.human_needed)

    def _check(self, head: PullHead, result: launcher.RunResult) -> Decision:
        """D2 (story 2.6): decide the verdict once and store it with the
        frozen results before anything is posted."""
        frozen = result.frozen
        assert frozen is not None
        decision = decide(self.findings, ())
        path = frozen.dir / "verdict.json"
        path.write_text(json.dumps(decision.to_json()) + "\n", encoding="utf-8")
        return decision

    def checked(
        self, head: PullHead, result: launcher.RunResult
    ) -> dict[str, Any] | None:
        """The findings as they publish, with the verdict decided and stored
        (`self.decision`); None when they are invalid. Shared with a replay
        (story 6.1)."""
        if self.live is not None:
            return self._checked_live(head, result)
        findings = self._frozen_findings(result)
        previous_head = previous_review_head(self.claim.triage)
        previous = (
            self._previous_findings(previous_head)
            if previous_head is not None
            else None
        )
        if findings is None or previous_findings_problems(
            findings,
            previous_head,
            previous,
            answered=_answered(result.frozen.dir.parent),
        ):
            return None
        # story 3.3 D4b: areas the delta left alone keep their review
        if previous is not None:
            findings = deltas.carry_coverage(findings, self.claim.triage, previous)
        # story 3.1 D4: every triage area is in the coverage
        findings = complete_coverage(findings, self.claim.triage)
        findings = self._apply_rules(head, findings, result)
        self.findings = findings
        self.decision = self._check(head, result)
        return findings

    def _checked_live(
        self, head: PullHead, result: launcher.RunResult
    ) -> dict[str, Any] | None:
        """Story 7.6: a live result's findings as they publish (a
        notes-only checkpoint gives none and every area not reviewed), the
        verdict decided by C9's rule and stored in `collected/`."""
        report = self.live
        assert report is not None
        findings = report.findings
        if findings is None:
            findings = notes_only_findings(report, self.claim.triage)
        previous_head = previous_review_head(self.claim.triage)
        previous = (
            self._previous_findings(previous_head)
            if previous_head is not None
            else None
        )
        if report.findings is not None and previous_findings_problems(
            findings,
            previous_head,
            previous,
            answered=_answered(report.collected.parent),
        ):
            return None
        if previous is not None and report.findings is not None:
            findings = deltas.carry_coverage(findings, self.claim.triage, previous)
        findings = complete_coverage(findings, self.claim.triage or {})
        if report.findings is not None:
            findings = self._apply_rules(head, findings, result)
        self.findings = findings
        self.decision = decide_live(report, findings)
        path = report.collected / "verdict.json"
        path.write_text(json.dumps(self.decision.to_json()) + "\n", encoding="utf-8")
        return findings

    def publish(self, head: PullHead, result: launcher.RunResult) -> Ending:
        """AC3.4 for outcome ok: retried with backoff for up to the window."""
        with phases.timed(self.state.db, self.review_id, "check") as row:
            findings = self.checked(head, result)
            if findings is None:
                phases.finish(self.state.db, row, "failed")
                return Ending(JobState.FAILED, INVALID_FINDINGS, result)
        with phases.timed(self.state.db, self.review_id, "publish") as row:
            ending = self._publish(head, findings, result)
            if ending.state == JobState.FAILED:
                phases.finish(self.state.db, row, "failed")
            return ending

    def _publish(
        self, head: PullHead, findings: dict[str, Any], result: launcher.RunResult
    ) -> Ending:
        deadline = self.c.monotonic() + self.c.publication_window
        delay = FIRST_RETRY_SECONDS
        # A review GitHub confirmed: only finalization is left. A held
        # result is never "confirmed": publish_review decides it again on
        # each attempt, after any review create in doubt is resolved.
        self.published = False
        while True:
            try:
                ending = self._attempt(head, findings, result)
            except (
                GitHubError,
                httpx.HTTPError,
                OSError,
                sqlite3.Error,
                launcher.LaunchError,  # the reviewed commit's diff
            ) as error:
                log.warning(
                    "job %d: publication attempt failed (%s)",
                    self.claim.id,
                    _describe(error),
                )
                ending = None
            if ending is not None:
                return ending
            if self.c.monotonic() + delay > deadline:
                break
            self.c.sleep(delay)
            delay = min(delay * 2, MAX_RETRY_SECONDS)
        if self.published or self.publisher.held_record(head):
            # the publication reconciliation finishes it, verdict or hold
            log.warning("job %d: finalization still pending", self.claim.id)
            return Ending(
                JobState.DONE,
                "finalization pending",
                result,
                unfinished=self.published
                and self.live is not None
                and self.live.unfinished,
            )
        return Ending(JobState.FAILED, PUBLICATION_FAILED, result)

    def _attempt(
        self, head: PullHead, findings: dict[str, Any], result: launcher.RunResult
    ) -> Ending | None:
        publisher = self.publisher
        if not self.published:
            key = (head.repo, head.number, head.head_sha)
            repo = self.cfg.repo(head.repo)
            launched = self._launched()

            def judge() -> Recheck:
                """Story 8.2 D4, D5: here, and in the publisher before every
                send."""
                nonlocal fresh
                fresh = recheck(
                    self.c.reader,
                    self.cfg,
                    repo,
                    head.number,
                    head_sha=head.head_sha,
                    base_ref=head.base,
                    launched=launched,
                )
                return fresh

            fresh = judge()
            if fresh.kind == "unreadable":
                return None
            if not fresh.ok:
                return self._not_published(head, fresh, result)
            if self.diff is None:
                self.diff = self.c.reviewed_diff(self.cfg, head)
            if self.scheduler_stop() is not None:
                return Ending(JobState.FAILED, "stopped before publication", result)
            if self._pauses(result):
                return self.paused(head, result)
            if not publisher.shown(*key, comment=False):
                # Story 9.1 D4: a head that came back with its result never
                # goes through `prepare`, where its new check is made.
                blocked = publisher.start(
                    head, status=Status.RUNNING, comment=False, judge=judge
                )
                if blocked is not None:
                    return None
                publisher.set_status(head, Status.RUNNING, **_attempt(self.claim))
            outcome = publisher.publish_review(
                head,
                findings,
                secrets=result.secrets,
                done_by=self._done_by(result),
                decision=self.decision,
                fan_out=self.claim.triage.get("fan_out") is True,
                since=deltas.since(self.claim.triage),
                report=self.live,
                diff=self.diff,
                judge=judge,
            )
            match outcome:
                case Outcome.PUBLISHED | Outcome.ALREADY_PUBLISHED:
                    self.published = True
                case Outcome.HELD:
                    return Ending(JobState.DONE, "result held", result)
                case Outcome.PENDING:
                    return None
                case Outcome.SUPERSEDED | Outcome.CLOSED | Outcome.REFUSED:
                    return self._not_published(head, fresh, result)
                case Outcome.INVALID:
                    return Ending(JobState.FAILED, INVALID_FINDINGS, result)
        url = publisher.review_url(head) or publisher.published_review_url(head)
        finished = publisher.finalize(
            head,
            self.decision.verdict,
            self.decision.reason,
            status=Status.DONE,
            review_url=_review_url(url),
        )
        if finished is not None:
            return None
        unfinished = self.live is not None and self.live.unfinished
        return Ending(
            JobState.DONE,
            UNFINISHED if unfinished else None,
            result,
            unfinished=unfinished,
        )

    def _launched(self) -> Launched | None:
        """What the review was launched on, when it may be published after
        newer commits (story 8.2 D3, D5); None: only on the PR's head."""
        job = load_job(self.state, self.claim.id)
        if (
            not self.finishes
            or job is None
            or not job.head_repo
            or not job.head_ref
            or not job.pushed_by
            or not ran_long_enough(job, self.cfg, self.c.now())
        ):
            return None
        return Launched(job.head_repo, job.head_ref, job.pushed_by)

    def _not_published(
        self, head: PullHead, fresh: Recheck, result: launcher.RunResult
    ) -> Ending:
        """How a review ends that the PR, judged again, no longer accepts."""
        match fresh.kind:
            case "closed":
                return Ending(JobState.CANCELLED, "PR closed", result)
            case "refused":
                return Ending(JobState.CANCELLED, fresh.problem, result)
            case "no_proof":
                return Ending(
                    JobState.FAILED, f"no push proof: {fresh.problem}", result
                )
        new = fresh.head.head_sha if fresh.head is not None else head.head_sha
        return Ending(
            JobState.SUPERSEDED,
            "newer head",
            result,
            superseded_by=new if new != head.head_sha else None,
        )


@dataclass(frozen=True)
class Replayed:
    """A replay's review as the publisher would post it (story 6.1 D5)."""

    # render_review's: body, and no inline comments; None when held
    payload: dict[str, Any] | None
    findings: dict[str, Any]  # as they publish: coverage completed, rules applied
    decision: Decision

    @property
    def held(self) -> bool:
        """The publication guard would have held it: nothing posted."""
        return self.payload is None


class _NoController:
    """What a worker that only checks a result needs of a controller."""

    def __init__(self, cfg: Config):
        self.cfg = cfg


def replay_review(
    cfg: Config,
    state: State,
    claim: Job,
    head: PullHead,
    result: launcher.RunResult,
    diff: Diff,
) -> Replayed | None:
    """Story 6.1 D5: the review of a replayed run, through the same checks,
    verdict, publication guard (`diff`: the replayed commit's changes) and
    rendering as a publication, with each inline comment in the body under
    its file:line. None when the findings are invalid. Reads nothing from
    GitHub and writes nothing there."""
    # no controller and no publisher: a replay posts nothing
    controller: Any = _NoController(cfg)
    publisher: Any = None
    worker = _Worker(controller, claim, lambda: None, state, publisher)
    collected = reports.collected_dir(
        result.frozen.dir if result.frozen else None, result.session_dir
    )
    if collected is not None:  # story 7.6 D10: the live format
        return _replay_live(cfg, worker, claim, head, result, diff, collected)
    findings = worker.checked(head, result)
    if findings is None:
        return None
    if guard_hits(cfg, findings, diff, result.secrets):
        return Replayed(None, findings, worker.decision)
    payload = render_review(
        findings,
        diff,
        inline=False,  # nothing is commented on a line
        done_by=worker._done_by(result),
        decision=worker.decision,
        fan_out=claim.triage.get("fan_out") is True,
    )
    return Replayed(payload, findings, worker.decision)


def _replay_live(
    cfg: Config,
    worker: _Worker,
    claim: Job,
    head: PullHead,
    result: launcher.RunResult,
    diff: Diff,
    collected: Path,
) -> Replayed | None:
    """D10: a replayed live result through the same checks, verdict, guard
    and render as its publication."""
    loaded = reports.load(
        collected, reports.read_env(collected), minutes=cfg.review.timeout_minutes
    )
    if isinstance(loaded, reports.Refused):
        return None
    worker.live = loaded
    result = _with_collected(result, collected)
    findings = worker.checked(head, result)
    if findings is None:
        return None
    held = loaded.secrets is None  # gate A1: fail closed
    secrets = (*result.secrets, *(loaded.secrets or ()))
    copy = CopyCheck(cfg, collected.parent, head)
    if held or guard_hits(cfg, findings, diff, secrets, loaded.prose(), copy=copy):
        return Replayed(None, findings, worker.decision)
    payload = render_live_review(
        loaded,
        findings,
        diff,
        inline=False,
        done_by=worker._done_by(result),
        decision=worker.decision,
        fan_out=claim.triage.get("fan_out") is True,
        org=cfg.github.org,
    )
    if copy.holds(rendered_texts(payload)):
        return Replayed(None, findings, worker.decision)
    return Replayed(payload, findings, worker.decision)
