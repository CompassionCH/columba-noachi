import json
import sqlite3
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, closing
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from decimal import Decimal
from enum import Enum
from errno import EIO
from pathlib import Path
from threading import Barrier, Event

import pytest

from columba import cli
from columba.controller import launcher
from columba.controller import queue as queue_module
from columba.controller.jobs import JobState, load_job
from columba.controller.ledger import Ledger, TokenStore
from columba.controller.queue import Queue, Scheduler
from columba.controller.state import State
from columba.controller.triage import TriageIncomplete, triage
from tests.conftest import BASE_CONFIG
from tests.test_triage import HEAD


@pytest.fixture
def state(tmp_path):
    state = State(tmp_path / "state.sqlite3")
    with closing(state.db):
        yield state


@pytest.fixture
def token_latch(monkeypatch):
    # Story 1.5 supplies this API. The migration already holds its latch.
    def exhausted(self, review_id):
        row = self._db.execute(
            "SELECT exhausted_at FROM proxy_tokens WHERE review_id = ?", (review_id,)
        ).fetchone()
        return row is not None and row[0] is not None

    monkeypatch.setattr(TokenStore, "exhausted", exhausted, raising=False)


def test_enqueue_is_idempotent_and_positions_follow_queue_order(state, cfg):
    queue = Queue(state)
    result = triage([], cfg)
    first = queue.enqueue(HEAD, result)
    second = queue.enqueue(replace(HEAD, number=13), result)
    assert (
        queue.enqueue(
            HEAD,
            triage([], replace(cfg, spend=replace(cfg.spend, estimate_base_usd=2))),
        )
        == first
    )
    assert first.triage == result.to_json()
    assert queue.positions() == {first.id: 1, second.id: 2}
    assert queue.set_state(first.id, JobState.WAITING_OK, "needs approval")
    assert queue.positions() == {second.id: 1}


def test_incomplete_triage_is_final_from_enqueue(state, cfg):
    queue = Queue(state)
    job = queue.enqueue(HEAD, TriageIncomplete("missing files"))
    assert (job.state, job.reason, job.estimate_usd, job.triage) == (
        JobState.FAILED,
        "missing files",
        0,
        {},
    )
    assert not queue.set_state(job.id, JobState.QUEUED)
    assert queue.enqueue(HEAD, triage([], cfg)) == job


@pytest.mark.parametrize("repeat_read_failed", [False, True])
def test_enqueue_supersedes_paused_jobs_and_reactivates_an_unspent_head(
    state, cfg, repeat_read_failed
):
    queue = Queue(state)
    result = triage([], cfg)
    first = queue.enqueue(HEAD, result)
    assert queue.set_state(first.id, JobState.PAUSED, "interrupted")
    newer = queue.enqueue(replace(HEAD, head_sha="c" * 40), result)
    old = load_job(state, first.id)
    assert (old.state, old.superseded_by) == (JobState.SUPERSEDED, newer.head_sha)
    assert not queue.set_state(old.id, JobState.QUEUED)
    repeat = (
        TriageIncomplete("transient file-list failure")
        if repeat_read_failed
        else result
    )
    revived = queue.enqueue(HEAD, repeat)
    assert revived.id == first.id
    assert revived.state is JobState.QUEUED
    assert revived.superseded_by is None
    assert load_job(state, newer.id).superseded_by == HEAD.head_sha


def test_a_revived_head_keeps_its_spent_budget(state, cfg, token_latch):
    queue = Queue(state)
    result = triage([], cfg)
    job = queue.enqueue(HEAD, result)
    TokenStore(state).issue("attempt", budget_usd=3, ttl_seconds=100)
    with state.db:
        state.db.execute(
            "UPDATE jobs SET review_id = 'attempt', budget_usd = 3 WHERE id = ?",
            (job.id,),
        )
        state.db.execute("UPDATE proxy_tokens SET exhausted_at = 'latched'")
    queue.cancel_closed(set(), HEAD.repo)
    revived = queue.enqueue(HEAD, result)
    assert (revived.state, revived.review_id, revived.budget_usd) == (
        JobState.PAUSED,
        "attempt",
        3,
    )


def test_state_expectation_and_close_only_the_specified_repo(state, cfg):
    queue = Queue(state)
    result = triage([], cfg)
    first = queue.enqueue(HEAD, result)
    second = queue.enqueue(replace(HEAD, number=13), result)
    other = queue.enqueue(replace(HEAD, repo="other"), result)
    assert not queue.set_state(first.id, JobState.RUNNING, expect=JobState.WAITING_OK)
    assert queue.set_state(first.id, JobState.RUNNING, expect=JobState.QUEUED)
    queue.cancel_closed(set(), HEAD.repo)
    assert queue.stop_requested(first.id) == "cancelled:PR closed"
    assert load_job(state, first.id).state is JobState.RUNNING
    closed = load_job(state, second.id)
    assert (closed.state, closed.reason) == (JobState.CANCELLED, "PR closed")
    assert load_job(state, other.id) == other


@dataclass(frozen=True)
class MonthPosition:
    settled: Decimal = Decimal("0")
    incomplete: Decimal = Decimal("0")
    pending: Decimal = Decimal("0")
    grants: Decimal = Decimal("0")
    cap: Decimal = Decimal("200")
    room: Decimal = Decimal("190")

    def reserve(self, amount):
        return replace(self, grants=self.grants + amount, room=self.room - amount)


@dataclass(frozen=True)
class Decision:
    kind: str | Enum
    reason: str | None
    budget_usd: Decimal | None


def month_position(conn, cfg, now):
    assert conn.in_transaction
    return MonthPosition(room=Decimal(str(cfg.spend.monthly_cap_usd)) * Decimal("0.95"))


def decide(job, position, cfg, *, approved):
    if not approved:
        return Decision("WAIT_OK", "needs approval", None)
    if position.room < Decimal("2"):
        return Decision("WAIT_FUNDS", "monthly limit", None)
    return Decision("ADMIT", None, Decimal("2"))


@pytest.fixture
def schedulers(cfg, tmp_path, state):
    cfg = replace(cfg, state_dir=tmp_path)
    file = tmp_path / "state.sqlite3"
    with ExitStack() as stack:

        def make(start, *, approval=lambda job: True, money=month_position, slots=2):
            scheduler = Scheduler(
                file,
                replace(cfg, concurrency=slots),
                approval=approval,
                month_position=money,
                decide=decide,
                start=start,
            )
            stack.callback(scheduler.close)
            return scheduler

        yield make


def settled(job, tmp_path, *, outcome="ok", error=None, cleanup=()):
    return launcher.RunResult(job.review_id, outcome, error, 0, None, tmp_path, cleanup)


def eventually(get, predicate):
    deadline = time.monotonic() + 5
    while True:
        value = get()
        if predicate(value):
            return value
        assert time.monotonic() < deadline, value
        time.sleep(0.01)


def test_scheduler_runs_two_and_starts_the_third_when_a_slot_frees(
    state, cfg, tmp_path, schedulers
):
    queue = Queue(state)
    jobs = [queue.enqueue(replace(HEAD, number=n), triage([], cfg)) for n in (1, 2, 3)]
    first, second, third = [job.id for job in jobs]
    entered = {j.id: Event() for j in jobs}
    release = {j.id: Event() for j in jobs}

    def start(job, should_stop):
        with closing(State(tmp_path / "state.sqlite3").db) as conn:
            row = conn.execute("SELECT state FROM jobs WHERE id = ?", (job.id,))
            assert row.fetchone()[0] == "running"
        assert should_stop() is None
        entered[job.id].set()
        assert release[job.id].wait(5)
        return settled(job, tmp_path)

    scheduler = schedulers(start)
    try:
        assert [job.id for job in scheduler.tick().claimed] == [first, second]
        assert entered[first].wait(5) and entered[second].wait(5)
        assert queue.positions() == {third: 1}
        assert not scheduler.tick().claimed
        release[first].set()
        eventually(
            lambda: load_job(state, first), lambda job: job.state == JobState.DONE
        )
        assert [job.id for job in scheduler.tick().claimed] == [third]
        assert entered[third].wait(5)
    finally:
        for event in release.values():
            event.set()


def test_approval_and_funds_waits_do_not_take_slots(state, cfg, tmp_path, schedulers):
    queue = Queue(state)
    jobs = [queue.enqueue(replace(HEAD, number=n), triage([], cfg)) for n in (1, 2, 3)]

    def approval(job):
        if job.id == jobs[0].id:
            raise OSError("GitHub unavailable")
        return True

    def one_grant(conn, cfg, now):
        return replace(month_position(conn, cfg, now), room=Decimal("2"))

    scheduler = schedulers(
        lambda job, should_stop: settled(job, tmp_path),
        approval=approval,
        money=one_grant,
    )
    result = scheduler.tick()
    assert [job.id for job in result.claimed] == [jobs[1].id]
    assert [(job.id, state, reason) for job, state, reason in result.waits] == [
        (jobs[0].id, JobState.WAITING_OK, "needs approval"),
        (jobs[2].id, JobState.WAITING_FUNDS, "monthly limit"),
    ]


def test_a_thread_that_fails_to_start_releases_its_claim(
    state, cfg, schedulers, monkeypatch
):
    job = Queue(state).enqueue(HEAD, triage([], cfg))

    class BrokenThread:
        def __init__(self, **kwargs):
            pass

        def start(self):
            raise RuntimeError("threads unavailable")

    monkeypatch.setattr(queue_module, "Thread", BrokenThread)
    schedulers(lambda *_: pytest.fail("worker did not start")).tick()
    reset = load_job(state, job.id)
    assert (reset.state, reset.review_id, reset.budget_usd) == (
        JobState.QUEUED,
        None,
        None,
    )


def test_concurrent_ticks_recheck_committed_claims(state, cfg, tmp_path, schedulers):
    queue = Queue(state)
    jobs = [queue.enqueue(replace(HEAD, number=n), triage([], cfg)) for n in (1, 2, 3)]
    approvals = Barrier(2, timeout=5)
    release = Event()

    def approval(job):
        approvals.wait()
        return True

    def start(job, should_stop):
        assert release.wait(5)
        return settled(job, tmp_path)

    scheduler = schedulers(start, approval=approval)
    try:
        with ThreadPoolExecutor(2) as pool:
            ticks = [pool.submit(scheduler.tick) for _ in range(2)]
            claimed = [job for tick in ticks for job in tick.result(6).claimed]
        assert [job.id for job in claimed] == [jobs[0].id, jobs[1].id]
        assert queue.positions() == {jobs[2].id: 1}
    finally:
        release.set()


def test_superseded_during_approval_is_skipped(state, cfg, tmp_path, schedulers):
    store = Queue(state)
    original = store.enqueue(HEAD, triage([], cfg))
    new_head = replace(HEAD, head_sha="d" * 40)

    def approval(job):
        store.enqueue(new_head, triage([], cfg))
        return True

    scheduler = schedulers(
        lambda *_: pytest.fail("stale worker launched"), approval=approval
    )
    assert not scheduler.tick().claimed
    assert load_job(state, original.id).state == JobState.SUPERSEDED


@pytest.mark.parametrize(
    ("cleanup", "expected"),
    [
        ((), JobState.SUPERSEDED),
        (("github_token_not_revoked",), JobState.SUPERSEDED),
        (("container_not_removed",), JobState.RUNNING),
        (("container_state_unknown",), JobState.RUNNING),
        (("proxy_token_not_revoked", "github_token_not_revoked"), JobState.RUNNING),
    ],
)
def test_worker_completion_obeys_the_current_stop_and_cleanup_state(
    state, cfg, tmp_path, schedulers, cleanup, expected, caplog
):
    queue = Queue(state)
    result = triage([], cfg)
    old = queue.enqueue(HEAD, result)
    latest = replace(HEAD, head_sha="f" * 40)
    release = Event()
    observed = []

    def start(job, should_stop):
        assert release.wait(5)
        observed.append(should_stop())
        return settled(job, tmp_path, cleanup=cleanup)

    scheduler = schedulers(start)
    try:
        scheduler.tick()
        queue.enqueue(latest, result)
    finally:
        release.set()
        scheduler.close()

    finished = load_job(state, old.id)
    assert observed == [f"superseded:{latest.head_sha}"]
    assert finished.state == expected
    if expected == JobState.SUPERSEDED:
        assert finished.superseded_by == latest.head_sha
    else:
        assert finished.reason == "cleanup unresolved"
    if cleanup == ("github_token_not_revoked",):
        assert "github token expires on its own" in finished.reason
        assert "github token expires on its own" in caplog.text


def test_github_only_cleanup_finishes_a_successful_job(
    state, cfg, tmp_path, schedulers
):
    old = Queue(state).enqueue(HEAD, triage([], cfg))
    scheduler = schedulers(
        lambda job, should_stop: settled(
            job, tmp_path, cleanup=("github_token_not_revoked",)
        )
    )
    scheduler.tick()
    scheduler.close()
    finished = load_job(state, old.id)
    assert (finished.state, finished.reason) == (
        JobState.DONE,
        "github token expires on its own",
    )


def test_stop_wins_when_thread_start_fails(state, cfg, schedulers, monkeypatch):
    queue = Queue(state)
    original = queue.enqueue(HEAD, triage([], cfg))

    class BrokenThread:
        def __init__(self, **kwargs):
            pass

        def start(self):
            queue.cancel_closed(set(), HEAD.repo)
            raise RuntimeError("threads unavailable")

    monkeypatch.setattr(queue_module, "Thread", BrokenThread)
    schedulers(lambda *_: pytest.fail("worker did not start")).tick()
    stopped = load_job(state, original.id)
    assert (stopped.state, stopped.reason) == (JobState.CANCELLED, "PR closed")


class RecoveryDocker:
    def __init__(self, *, unavailable=False):
        self.unavailable = unavailable
        self.containers = {"local": "unclaimed-review-local"}
        self.removed = []
        self.killed = []

    def find(self, review_id):
        if self.unavailable:
            return None
        return [cid for cid, label in self.containers.items() if label == review_id]

    def state(self, cid):
        return launcher.RUNNING if cid in self.containers else launcher.GONE

    def kill(self, cid):
        self.killed.append(cid)

    def rm(self, cid):
        self.removed.append(cid)
        del self.containers[cid]


@pytest.mark.parametrize(
    ("interruption", "expected", "reason"),
    [
        ("unreachable", JobState.RUNNING, "recovery: container state unknown"),
        ("calls", JobState.PAUSED, "interrupted after spending"),
        ("first refusal", JobState.PAUSED, "interrupted after spending"),
        ("before calls", JobState.QUEUED, None),
        ("closed", JobState.CANCELLED, "PR closed"),
        ("superseded", JobState.SUPERSEDED, "newer head"),
    ],
)
def test_recovery_cleans_owned_reviews_and_preserves_lifetime_budgets(
    state,
    cfg,
    tmp_path,
    schedulers,
    monkeypatch,
    token_latch,
    interruption,
    expected,
    reason,
):
    queue = Queue(state)
    job = queue.enqueue(HEAD, triage([], cfg))
    scheduler = schedulers(
        lambda job, should_stop: settled(
            job, tmp_path, cleanup=("container_state_unknown",)
        )
    )
    claim = scheduler.tick().claimed[0]
    scheduler.close()

    tokens = TokenStore(state)
    token = tokens.issue(claim.review_id, budget_usd=2, ttl_seconds=100)
    docker = RecoveryDocker(unavailable=interruption == "unreachable")
    docker.containers["owned"] = claim.review_id
    monkeypatch.setattr(launcher, "Docker", lambda: docker)
    monkeypatch.setattr(launcher, "CLEANUP_PAUSE_SECONDS", 0)
    if interruption in {"calls", "closed", "superseded"}:
        Ledger(state).start_call(claim.review_id, "messages")
    if interruption == "first refusal":
        with state.db:
            state.db.execute("UPDATE proxy_tokens SET exhausted_at = 'latched'")
    if interruption == "closed":
        queue.cancel_closed(set(), HEAD.repo)
    if interruption == "superseded":
        new_head = replace(HEAD, head_sha="f" * 40)
        queue.enqueue(new_head, triage([], cfg))

    restarted = schedulers(lambda *_: pytest.fail("recovery cannot dispatch"))
    restarted.recover()
    recovered = load_job(state, job.id)
    assert (recovered.state, recovered.reason) == (expected, reason)
    assert tokens.lookup(token) is None
    if expected == JobState.QUEUED:
        assert (recovered.review_id, recovered.budget_usd) == (None, None)
    else:
        assert (recovered.review_id, recovered.budget_usd) == (claim.review_id, 2)
    if expected == JobState.SUPERSEDED:
        assert recovered.superseded_by == new_head.head_sha
    if interruption == "unreachable":
        assert docker.removed == docker.killed == []
        assert set(docker.containers) == {"owned", "local"}
    else:
        assert docker.removed == docker.killed == ["owned"]
        assert set(docker.containers) == {"local"}


def test_scheduler_lock_is_held_after_recovery(schedulers, monkeypatch):
    monkeypatch.setattr(launcher, "Docker", RecoveryDocker)
    first = schedulers(lambda *_: pytest.fail("no worker"))
    second = schedulers(lambda *_: pytest.fail("no worker"))
    first.recover()
    with pytest.raises(BlockingIOError):
        second.recover()
    first.close()
    second.recover()


def test_queue_cli_shows_only_unfinished_jobs_with_position_or_reason(
    cfg, tmp_path, capsys
):
    config_path = tmp_path / "columba.yaml"
    config_path.write_text(json.dumps({**BASE_CONFIG, "state_dir": str(tmp_path)}))
    db = State(tmp_path / "columba.sqlite3")
    with closing(db.db):
        queue = Queue(db)
        size = triage([], cfg)
        queue.enqueue(HEAD, size)
        waiting = queue.enqueue(replace(HEAD, number=13), size)
        queue.set_state(waiting.id, JobState.WAITING_OK, "needs approval")
        running = queue.enqueue(replace(HEAD, number=14), size)
        queue.set_state(running.id, JobState.RUNNING)
        with db.db:
            db.db.execute("UPDATE jobs SET budget_usd = 2 WHERE id = ?", (running.id,))
        queue.enqueue(replace(HEAD, number=15), TriageIncomplete("triage failed"))

    assert cli.main(["--config", str(config_path), "queue"]) == 0
    output = capsys.readouterr().out
    assert "queued acme/site#12 aaaaaaa $0.50 - 1" in output
    assert "waiting_ok acme/site#13 aaaaaaa $0.50 - needs approval" in output
    assert "running acme/site#14 aaaaaaa $0.50 $2.00 -" in output
    assert "acme/site#15" not in output


@pytest.mark.parametrize("fails", [False, True])
def test_image_build_cli_reports_success_or_build_failure(
    cfg, monkeypatch, fails, capsys, caplog
):
    from columba.controller import image

    def build(actual):
        assert actual == cfg
        if fails:
            raise image.ImageBuildError("docker build failed")

    monkeypatch.setattr(cli.config_mod, "load", lambda path: cfg)
    monkeypatch.setattr(image, "build_image", build)
    assert cli.main(["image-build"]) == int(fails)
    if fails:
        assert "docker build failed" in caplog.text
    else:
        assert cfg.review.image in capsys.readouterr().out


def test_dispatch_accepts_the_named_admission_decisions(state, cfg, tmp_path):
    class DecisionKind(Enum):
        ADMIT = "admit"
        WAIT_OK = "wait_ok"

    store = Queue(state)
    size = triage([], cfg)
    allowed = store.enqueue(HEAD, size)
    gated = store.enqueue(replace(HEAD, number=13), size)

    def decide(job, position, cfg, *, approved):
        if approved:
            return Decision(DecisionKind.ADMIT, None, Decimal("1"))
        return Decision(DecisionKind.WAIT_OK, "needs approval", None)

    scheduler = Scheduler(
        tmp_path / "state.sqlite3",
        replace(cfg, state_dir=tmp_path),
        approval=lambda job: job.id == allowed.id,
        month_position=month_position,
        decide=decide,
        start=lambda job, should_stop: settled(job, tmp_path),
    )
    try:
        result = scheduler.tick()
        assert [job.id for job in result.claimed] == [allowed.id]
        assert result.waits == [(gated, JobState.WAITING_OK, "needs approval")]
    finally:
        scheduler.close()


def test_unresolved_claim_cannot_lose_its_only_slot_through_set_state(
    state, cfg, tmp_path
):
    store = Queue(state)
    size = triage([], cfg)
    held = store.enqueue(HEAD, size)
    waiting = store.enqueue(replace(HEAD, number=13), size)
    scheduler = Scheduler(
        tmp_path / "state.sqlite3",
        replace(cfg, state_dir=tmp_path, concurrency=1),
        approval=lambda job: True,
        month_position=month_position,
        decide=decide,
        start=lambda job, should_stop: settled(
            job, tmp_path, cleanup=("proxy_token_not_revoked",)
        ),
    )
    try:
        assert [job.id for job in scheduler.tick().claimed] == [held.id]
        eventually(
            lambda: load_job(state, held.id),
            lambda job: job.reason == "cleanup unresolved",
        )
        assert not store.set_state(held.id, JobState.PAUSED, expect=JobState.RUNNING)
        assert not scheduler.tick().claimed
        assert store.positions() == {waiting.id: 1}
        assert load_job(state, held.id).budget_usd == 2
    finally:
        scheduler.close()


@pytest.mark.parametrize("replacement_verified", [True, False])
def test_same_head_new_target_branch_uses_only_the_new_revision_at_dispatch(
    state, cfg, tmp_path, schedulers, replacement_verified
):
    store = Queue(state)

    def size(lines):
        return triage(
            [
                {
                    "filename": "site/a.py",
                    "status": "modified",
                    "additions": lines,
                    "deletions": 0,
                }
            ],
            cfg,
        )

    old = store.enqueue(HEAD, size(1))
    updated = replace(HEAD, base="17.0", base_sha="c" * 40)
    failure = TriageIncomplete("incomplete new base")
    new_triage = size(1000) if replacement_verified else failure
    store.enqueue(updated, new_triage)
    observed = []

    def start(job, should_stop):
        observed.append(job)
        return settled(job, tmp_path)

    scheduler = schedulers(start)
    scheduler.tick()
    scheduler.close()
    current = load_job(state, old.id)
    assert current.base_sha == updated.base_sha
    if replacement_verified:
        assert len(observed) == 1
        assert (observed[0].base_sha, observed[0].changed_lines) == (
            updated.base_sha,
            1000,
        )
        assert observed[0].estimate_usd == 2.50
    else:
        assert observed == []
        assert (
            current.state,
            current.reason,
            current.estimate_usd,
            current.triage,
        ) == (
            JobState.FAILED,
            failure.reason,
            0,
            {},
        )


@pytest.mark.parametrize("spent", [False, True])
@pytest.mark.parametrize("recover", [False, True])
@pytest.mark.parametrize("repeat_read_failed", [False, True])
def test_force_push_back_reactivates_a_running_head_after_cleanup(
    state,
    cfg,
    tmp_path,
    schedulers,
    monkeypatch,
    token_latch,
    spent,
    recover,
    repeat_read_failed,
):
    store = Queue(state)
    size = triage([], cfg)
    first = store.enqueue(HEAD, size)
    second_head = replace(HEAD, head_sha="c" * 40)
    superseded = Event()
    acknowledged = Event()
    cleanup_finished = Event()

    def start(job, should_stop):
        assert superseded.wait(5)
        assert should_stop() == f"superseded:{second_head.head_sha}"
        acknowledged.set()
        assert cleanup_finished.wait(5)
        return settled(
            job,
            tmp_path,
            outcome="stopped",
            cleanup=("container_state_unknown",) if recover else (),
        )

    scheduler = schedulers(start)
    try:
        claim = scheduler.tick().claimed[0]
        if spent:
            Ledger(state).start_call(claim.review_id, "messages")
        second = store.enqueue(second_head, size)
        superseded.set()
        assert acknowledged.wait(5)
        repeat = (
            TriageIncomplete("transient file-list failure")
            if repeat_read_failed
            else size
        )
        pending = store.enqueue(HEAD, repeat)
        assert pending.state == JobState.RUNNING
        assert (pending.triage, pending.estimate_usd) == (
            first.triage,
            first.estimate_usd,
        )
    finally:
        superseded.set()
        cleanup_finished.set()
        scheduler.close()

    if recover:
        monkeypatch.setattr(launcher, "Docker", RecoveryDocker)
        schedulers(lambda *_: pytest.fail("no worker during recovery")).recover()
    result = load_job(state, first.id)
    superseded_job = load_job(state, second.id)
    assert superseded_job.state == JobState.SUPERSEDED
    assert (result.superseded_by, superseded_job.superseded_by) != (
        second.head_sha,
        first.head_sha,
    ), "jobs of one PR must never supersede each other"
    assert superseded_job.superseded_by == first.head_sha
    assert result.triage == first.triage
    if spent:
        assert (result.state, result.review_id, result.budget_usd) == (
            JobState.PAUSED,
            claim.review_id,
            claim.budget_usd,
        )
    else:
        assert (result.state, result.review_id, result.budget_usd) == (
            JobState.QUEUED,
            None,
            None,
        )
        assert store.positions() == {first.id: 1}


def test_reactivation_during_approval_requires_a_new_approval_read(
    state, cfg, tmp_path, schedulers
):
    store = Queue(state)
    size = triage([], cfg)
    original = store.enqueue(HEAD, size)
    other = replace(HEAD, head_sha="c" * 40)
    approvals = []

    def approval(job):
        approvals.append(job.enqueued_at)
        if len(approvals) == 1:
            store.enqueue(other, size)
            store.enqueue(HEAD, size)
        return True

    scheduler = schedulers(
        lambda job, should_stop: settled(job, tmp_path), approval=approval
    )
    assert not scheduler.tick().claimed
    assert [job.id for job in scheduler.tick().claimed] == [original.id]
    assert len(approvals) == 2 and approvals[0] != approvals[1]


def test_closure_poll_filters_out_historical_triage_in_sql(state, cfg):
    store = Queue(state)
    size = triage([], cfg)
    for number in range(40):
        old = store.enqueue(replace(HEAD, number=number), size)
        store.set_state(old.id, JobState.DONE)
    open_job = store.enqueue(replace(HEAD, number=50), size)
    closed_job = store.enqueue(replace(HEAD, number=51), size)

    # Observe the rows returned by SQLite before application-level filtering.
    results = []
    row_factory = state.db.row_factory

    def count_rows(cursor, row):
        results.append(row)
        return row_factory(cursor, row)

    state.db.row_factory = count_rows
    try:
        store.cancel_closed({open_job.pr}, HEAD.repo)
    finally:
        state.db.row_factory = row_factory
    assert len(results) == 2
    assert load_job(state, open_job.id).state == JobState.QUEUED
    assert load_job(state, closed_job.id).state == JobState.CANCELLED


def test_worker_stop_callback_can_read_from_a_separate_thread(
    state, cfg, tmp_path, schedulers
):
    store = Queue(state)
    initial = store.enqueue(HEAD, triage([], cfg))
    allow_read = Event()
    observed = []

    def start(job, should_stop):
        assert allow_read.wait(5)
        with ThreadPoolExecutor(1) as reader:
            observed.append(reader.submit(should_stop).result(5))
        return settled(job, tmp_path)

    scheduler = schedulers(start)
    try:
        scheduler.tick()
        store.cancel_closed(set(), HEAD.repo)
    finally:
        allow_read.set()
        scheduler.close()
    assert observed == ["cancelled:PR closed"]
    assert load_job(state, initial.id).state == JobState.CANCELLED


@pytest.mark.parametrize(
    "job_state", [JobState.QUEUED, JobState.WAITING_OK, JobState.PAUSED]
)
def test_repeat_incomplete_triage_leaves_the_identical_verified_revision_intact(
    state, cfg, job_state
):
    store = Queue(state)
    size = triage([], cfg)
    job = store.enqueue(HEAD, size)
    if job_state == JobState.PAUSED:
        with state.db:
            state.db.execute(
                "UPDATE jobs SET review_id = 'spent', budget_usd = 2 WHERE id = ?",
                (job.id,),
            )
        Ledger(state).start_call("spent", "messages")
    if job_state != JobState.QUEUED:
        store.set_state(job.id, job_state, "previous decision")
    before = load_job(state, job.id)
    changes = state.db.total_changes
    assert store.enqueue(HEAD, TriageIncomplete("transient read failure")) == before
    assert state.db.total_changes == changes
    assert store.enqueue(HEAD, size) == before
    assert state.db.total_changes == changes


@pytest.mark.parametrize("ended", [JobState.CANCELLED, JobState.SUPERSEDED])
def test_ended_job_reappearing_on_an_unverified_base_records_the_failed_revision(
    state, cfg, ended
):
    store = Queue(state)
    size = triage([], cfg)
    job = store.enqueue(HEAD, size)
    with state.db:
        state.db.execute(
            "UPDATE jobs SET review_id = 'spent', budget_usd = 2 WHERE id = ?",
            (job.id,),
        )
    Ledger(state).start_call("spent", "messages")
    if ended == JobState.CANCELLED:
        store.cancel_closed(set(), HEAD.repo)
    else:
        store.enqueue(replace(HEAD, head_sha="e" * 40), size)
    assert load_job(state, job.id).state == ended

    current = replace(HEAD, base="17.0", base_sha="d" * 40)
    saved = store.enqueue(current, TriageIncomplete("new base cannot be verified"))
    assert (saved.state, saved.base_sha, saved.reason) == (
        JobState.FAILED,
        current.base_sha,
        "new base cannot be verified",
    )
    assert (saved.estimate_usd, saved.changed_lines, saved.triage) == (0, 0, {})
    assert (saved.review_id, saved.budget_usd) == ("spent", 2)
    assert store.positions() == {}


def test_overlapping_tick_cannot_reuse_an_approval_after_a_wait_state_round_trip(
    state, cfg, tmp_path
):
    store = Queue(state)
    size = triage([], cfg)
    holder = store.enqueue(replace(HEAD, number=13), size)
    release_holder, stale_read, resume_tick = Event(), Event(), Event()
    current_approval = True

    def approval(job):
        nonlocal current_approval
        if job.id == holder.id:
            return True
        snapshot = current_approval
        if not stale_read.is_set():
            stale_read.set()
            assert resume_tick.wait(5)
        return snapshot

    def start(job, should_stop):
        if job.id == holder.id:
            assert release_holder.wait(5)
        return settled(job, tmp_path)

    scheduler = Scheduler(
        tmp_path / "state.sqlite3",
        replace(cfg, state_dir=tmp_path, concurrency=1),
        approval=approval,
        month_position=month_position,
        decide=decide,
        start=start,
    )
    try:
        assert [job.id for job in scheduler.tick().claimed] == [holder.id]
        waiting = store.enqueue(HEAD, size)
        with ThreadPoolExecutor(1) as pool:
            stale_tick = pool.submit(scheduler.tick)
            try:
                assert stale_read.wait(5)
                current_approval = False
                assert scheduler.tick().waits[0][1] == JobState.WAITING_OK
                current_approval = True
                assert not scheduler.tick().claimed
                assert load_job(state, waiting.id).state == JobState.QUEUED
                current_approval = False
                release_holder.set()
                eventually(
                    lambda: load_job(state, holder.id),
                    lambda job: job.state == JobState.DONE,
                )
            finally:
                resume_tick.set()
            assert not stale_tick.result(5).claimed
        assert scheduler.tick().waits[0][1] == JobState.WAITING_OK
    finally:
        release_holder.set()
        scheduler.close()


def test_positions_and_dispatch_use_recorded_enqueue_order_after_reactivation(
    state, cfg, tmp_path
):
    store = Queue(state)
    size = triage([], cfg)
    original = store.enqueue(HEAD, size)
    earlier = store.enqueue(replace(HEAD, number=13), size)
    store.cancel_closed({earlier.pr}, HEAD.repo)
    reactivated = store.enqueue(HEAD, size)
    assert (
        reactivated.id == original.id and reactivated.enqueued_at > earlier.enqueued_at
    )

    scheduler = Scheduler(
        tmp_path / "state.sqlite3",
        replace(cfg, state_dir=tmp_path, concurrency=1),
        approval=lambda job: True,
        month_position=month_position,
        decide=decide,
        start=lambda job, should_stop: settled(job, tmp_path),
    )
    try:
        positions = store.positions()
        claimed = scheduler.tick().claimed
        assert (positions, [job.id for job in claimed]) == (
            {earlier.id: 1, reactivated.id: 2},
            [earlier.id],
        )
    finally:
        scheduler.close()


# --- story 1.5: claim-bound token issuance, verified triage at dispatch ----


def running_claim(state, cfg, *, budget=0.99, triage_json=None, review_id="claim-1"):
    """A scheduler claim as _claim writes it."""
    job = Queue(state).enqueue(HEAD, triage([], cfg))
    with state.db:
        state.db.execute(
            "UPDATE jobs SET state = 'running', review_id = ?, budget_usd = ?,"
            " started_at = 'now', triage_json = COALESCE(?, triage_json)"
            " WHERE id = ?",
            (review_id, budget, triage_json, job.id),
        )
    return load_job(state, job.id)


def issuer(state, claim):
    from columba.controller.queue import ClaimTokens

    return ClaimTokens(state, claim, TokenStore(state))


def test_a_claims_token_carries_exactly_the_rows_budget(state, cfg):
    """Gate r3: a 0.99 claim got a token at the launcher's 2.00 default."""
    claim = running_claim(state, cfg, budget=0.99)
    token = issuer(state, claim).issue(claim.review_id, budget_usd=2.0, ttl_seconds=9)
    assert TokenStore(state).lookup(token).budget_usd == 0.99


def test_a_stop_requested_claim_gets_no_token(state, cfg):
    """Gate r3: a PR closed before issuance still got its token."""
    from columba.controller.queue import ClaimLost

    claim = running_claim(state, cfg)
    Queue(state).cancel_closed(set(), HEAD.repo)
    with pytest.raises(ClaimLost):
        issuer(state, claim).issue(claim.review_id, budget_usd=1, ttl_seconds=9)
    assert TokenStore(state).budget_usd(claim.review_id) is None


def test_a_lost_claim_or_another_review_id_gets_no_token(state, cfg):
    from columba.controller.queue import ClaimLost

    claim = running_claim(state, cfg)
    with pytest.raises(ClaimLost):
        issuer(state, claim).issue("another", budget_usd=1, ttl_seconds=9)
    with state.db:
        state.db.execute("UPDATE jobs SET review_id = 'claim-2'")
    with pytest.raises(ClaimLost):
        issuer(state, claim).issue(claim.review_id, budget_usd=1, ttl_seconds=9)


def test_recovery_revokes_a_token_issued_after_its_first_revocation(
    state, cfg, schedulers, monkeypatch
):
    """Issuance and recovery are serialized on the claim."""
    from columba.controller.queue import ClaimLost

    claim = running_claim(state, cfg)
    claimed = issuer(state, claim)
    real_revoke = TokenStore.revoke
    issued = []

    def revoke_then_issue(self, review_id):
        real_revoke(self, review_id)
        if not issued:  # between recovery's first revocation and its takeover
            issued.append(claimed.issue(claim.review_id, budget_usd=2, ttl_seconds=60))

    monkeypatch.setattr(TokenStore, "revoke", revoke_then_issue)
    monkeypatch.setattr(launcher, "Docker", RecoveryDocker)
    schedulers(lambda *_: pytest.fail("no dispatch")).recover()
    assert issued and TokenStore(state).lookup(issued[0]) is None
    assert load_job(state, claim.id).state == JobState.QUEUED
    with pytest.raises(ClaimLost):
        claimed.issue(claim.review_id, budget_usd=2, ttl_seconds=60)


@pytest.mark.parametrize(
    "placeholder", ["{}", json.dumps({"incomplete_reason": "file list unreadable"})]
)
def test_dispatch_never_claims_a_row_without_verified_triage(
    state, cfg, schedulers, placeholder
):
    """Gate r3: an empty-triage placeholder was redispatched at a guessed
    estimate."""
    job = Queue(state).enqueue(HEAD, triage([], cfg))
    with state.db:
        state.db.execute(
            "UPDATE jobs SET triage_json = ? WHERE id = ?", (placeholder, job.id)
        )
    scheduler = schedulers(lambda *_: pytest.fail("no dispatch"))
    assert scheduler.tick().claimed == []
    waiting = load_job(state, job.id)
    assert (waiting.state, waiting.reason) == (JobState.QUEUED, "no verified triage")
    # the head's triage arrives again: dispatchable
    Queue(state).enqueue(HEAD, triage([], cfg))
    assert load_job(state, job.id).triage != json.loads(placeholder)


def test_a_running_claim_keeps_verified_triage_that_arrives_meanwhile(state, cfg):
    claim = running_claim(state, cfg, triage_json="{}")
    verified = triage([], cfg)
    Queue(state).enqueue(HEAD, verified)
    job = load_job(state, claim.id)
    assert job.state == JobState.RUNNING and job.review_id == claim.review_id
    assert job.triage == verified.to_json()


# --- story 1.6: the loop's finish rules, cancellation, listed-only claims ------

from columba.controller.queue import Ending  # noqa: E402


def run_to_end(state, cfg, schedulers, end, *, stop_with=None):
    """Claim HEAD, let its worker return `end` (a callable of the claim),
    optionally after a stop was requested, and return the finished job."""
    queue = Queue(state)
    job = queue.enqueue(HEAD, triage([], cfg))

    path = state.db.execute("PRAGMA database_list").fetchone()["file"]

    def start(claim, should_stop):
        if stop_with is not None:
            own = State(path)  # sqlite connections stay on their thread
            with closing(own.db):
                stop_with(Queue(own))
        return end(claim)

    scheduler = schedulers(start)
    scheduler.tick()
    scheduler.close()
    return load_job(state, job.id)


@pytest.mark.parametrize(
    ("ending", "expected"),
    [
        (Ending(JobState.FAILED, "findings_invalid"), JobState.FAILED),
        (Ending(JobState.PAUSED, "runaway guard"), JobState.PAUSED),
        (Ending(JobState.CANCELLED, "PR closed"), JobState.CANCELLED),
        (Ending(JobState.SUPERSEDED, "newer head", superseded_by="f" * 40), "s"),
    ],
)
def test_a_launched_ending_sets_its_state_and_keeps_the_spent_budget(
    state, cfg, tmp_path, schedulers, ending, expected
):
    def end(claim):
        return replace(ending, result=settled(claim, tmp_path))

    finished = run_to_end(state, cfg, schedulers, end)
    if expected == "s":
        assert (finished.state, finished.superseded_by) == (
            JobState.SUPERSEDED,
            "f" * 40,
        )
    else:
        assert (finished.state, finished.reason) == (expected, ending.reason)
    assert finished.review_id is not None and finished.budget_usd == 2.0


def test_a_published_review_is_done_even_when_a_stop_came_meanwhile(
    state, cfg, tmp_path, schedulers
):
    def stop(queue):
        queue.enqueue(replace(HEAD, head_sha="f" * 40), triage([], cfg))

    finished = run_to_end(
        state,
        cfg,
        schedulers,
        lambda claim: Ending(JobState.DONE, None, settled(claim, tmp_path)),
        stop_with=stop,
    )
    assert finished.state == JobState.DONE


def test_a_stop_wins_over_a_pause_or_a_failure(state, cfg, tmp_path, schedulers):
    finished = run_to_end(
        state,
        cfg,
        schedulers,
        lambda claim: Ending(JobState.PAUSED, "runaway", settled(claim, tmp_path)),
        stop_with=lambda queue: queue.cancel_pr(HEAD.repo, HEAD.number, "draft"),
    )
    assert (finished.state, finished.reason) == (JobState.CANCELLED, "draft")


def test_unresolved_cleanup_keeps_the_claim_whatever_the_ending(
    state, cfg, tmp_path, schedulers
):
    finished = run_to_end(
        state,
        cfg,
        schedulers,
        lambda claim: Ending(
            JobState.DONE,
            None,
            settled(claim, tmp_path, cleanup=("container_not_removed",)),
        ),
    )
    assert (finished.state, finished.reason) == (JobState.RUNNING, "cleanup unresolved")


@pytest.mark.parametrize(
    ("ending", "expected"),
    [
        (Ending(JobState.QUEUED, "the PR head moved"), JobState.QUEUED),
        (Ending(JobState.CANCELLED, "draft"), JobState.CANCELLED),
    ],
)
def test_an_unlaunched_ending_frees_the_slot_and_returns_the_budget(
    state, cfg, schedulers, ending, expected
):
    finished = run_to_end(state, cfg, schedulers, lambda claim: ending)
    assert finished.state == expected
    if expected == JobState.QUEUED:
        assert (finished.review_id, finished.budget_usd) == (None, None)


def test_an_unlaunched_ending_applies_a_requested_stop_first(state, cfg, schedulers):
    finished = run_to_end(
        state,
        cfg,
        schedulers,
        lambda claim: Ending(JobState.QUEUED, "GitHub unreadable"),
        stop_with=lambda queue: queue.cancel_closed(set(), HEAD.repo),
    )
    assert (finished.state, finished.reason) == (JobState.CANCELLED, "PR closed")


def _raises(error):
    def end(claim):
        raise error

    return end


def _before_issuance(error):
    error.before_issuance = True
    return error


@pytest.mark.parametrize(
    ("error", "state_", "reason"),
    [
        (_before_issuance(launcher.PRMoved("head moved")), JobState.QUEUED, None),
        (
            _before_issuance(launcher.LaunchError("git fetch failed")),
            JobState.FAILED,
            "git fetch failed",
        ),
        (
            launcher.LaunchError("after issuance"),
            JobState.RUNNING,
            "cleanup unresolved",
        ),
        (RuntimeError("anything else"), JobState.RUNNING, "cleanup unresolved"),
    ],
)
def test_a_launch_that_never_started_frees_its_slot(
    state, cfg, schedulers, worker_docker, error, state_, reason
):
    worker_docker.unavailable = not isinstance(error, launcher.LaunchError)
    finished = run_to_end(state, cfg, schedulers, _raises(error))
    assert (finished.state, finished.reason) == (state_, reason)


def test_a_launch_that_never_started_obeys_a_stop_first(state, cfg, schedulers):
    finished = run_to_end(
        state,
        cfg,
        schedulers,
        _raises(_before_issuance(launcher.PRMoved("moved"))),
        stop_with=lambda queue: queue.cancel_closed(set(), HEAD.repo),
    )
    assert (finished.state, finished.reason) == (JobState.CANCELLED, "PR closed")


def test_the_claim_filter_skips_unlisted_jobs(state, cfg, tmp_path):
    queue = Queue(state)
    unlisted = queue.enqueue(HEAD, triage([], cfg))
    listed = queue.enqueue(replace(HEAD, number=13), triage([], cfg))
    scheduler = Scheduler(
        tmp_path / "state.sqlite3",
        replace(cfg, state_dir=tmp_path),
        approval=lambda job: True,
        month_position=month_position,
        decide=decide,
        start=lambda job, should_stop: settled(job, tmp_path),
        claimable=lambda job: job.pr == 13,
    )
    try:
        assert [job.id for job in scheduler.tick().claimed] == [listed.id]
        assert not scheduler.tick().claimed
        scheduler.wait()
        assert load_job(state, unlisted.id).state == JobState.QUEUED
        assert load_job(state, listed.id).state == JobState.DONE
    finally:
        scheduler.close()


def test_cancel_and_supersede_by_pr(state, cfg):
    queue = Queue(state)
    old = queue.enqueue(HEAD, triage([], cfg))
    other = queue.enqueue(replace(HEAD, number=13), triage([], cfg))
    queue.supersede_pr(HEAD.repo, HEAD.number, HEAD.head_sha)  # its own head
    assert load_job(state, old.id).state == JobState.QUEUED
    queue.supersede_pr(HEAD.repo, HEAD.number, "f" * 40)
    superseded = load_job(state, old.id)
    assert (superseded.state, superseded.superseded_by) == (
        JobState.SUPERSEDED,
        "f" * 40,
    )
    queue.cancel_pr(HEAD.repo, 13, "author someone is not in the roster")
    cancelled = load_job(state, other.id)
    assert (cancelled.state, cancelled.reason) == (
        JobState.CANCELLED,
        "author someone is not in the roster",
    )


def test_cancel_and_supersede_stop_a_running_claim(state, cfg):
    claim = running_claim(state, cfg)
    queue = Queue(state)
    queue.cancel_pr(HEAD.repo, HEAD.number, "draft")
    assert queue.stop_requested(claim.id) == "cancelled:draft"
    queue.supersede_pr(HEAD.repo, HEAD.number, "f" * 40)
    assert queue.stop_requested(claim.id) == f"superseded:{'f' * 40}"
    assert load_job(state, claim.id).state == JobState.RUNNING


@pytest.mark.parametrize(
    "ended", [JobState.PAUSED, JobState.FAILED, JobState.SUPERSEDED]
)
def test_a_review_found_published_marks_the_job_done(state, cfg, ended):
    claim = running_claim(state, cfg)
    with state.db:
        state.db.execute("UPDATE jobs SET state = ? WHERE id = ?", (ended, claim.id))
    queue = Queue(state)
    assert queue.mark_published(claim.id)
    done = load_job(state, claim.id)
    assert (done.state, done.review_id) == (JobState.DONE, claim.review_id)
    assert not queue.mark_published(claim.id)


def test_a_running_claim_is_not_marked_published(state, cfg):
    claim = running_claim(state, cfg)
    assert not Queue(state).mark_published(claim.id)
    assert load_job(state, claim.id).state == JobState.RUNNING


def test_the_lease_is_taken_alone_and_refuses_a_second_holder(cfg, tmp_path):
    def make():
        return Scheduler(
            tmp_path / "state.sqlite3",
            replace(cfg, state_dir=tmp_path),
            approval=lambda job: True,
            month_position=month_position,
            decide=decide,
            start=lambda job, should_stop: None,
        )

    first, second = make(), make()
    try:
        first.acquire()
        with pytest.raises(BlockingIOError):
            second.acquire()
        assert not (tmp_path / "state.sqlite3").exists()
        assert first.active() == 0
    finally:
        first.close()
        second.close()


def test_each_transition_is_logged_once_without_model_text(state, cfg, caplog):
    caplog.set_level("INFO", logger="columba.controller.queue")
    queue = Queue(state)
    job = queue.enqueue(HEAD, triage([], cfg))
    queue.cancel_pr(HEAD.repo, HEAD.number, "draft")
    lines = [r.getMessage() for r in caplog.records if "->" in r.getMessage()]
    assert lines == [
        f"job {job.id} site#12 aaaaaaa -> queued",
        f"job {job.id} site#12 aaaaaaa -> cancelled (draft)",
    ]


# --- gate 1.6 r1 #6: nothing new is claimed once shutdown began ----------------


def test_a_shutdown_during_the_approval_reads_claims_nothing(state, cfg, tmp_path):
    Queue(state).enqueue(HEAD, triage([], cfg))
    stopping = Event()

    def approval(job):
        stopping.set()  # the signal arrives during the blocking read
        return True

    scheduler = Scheduler(
        tmp_path / "state.sqlite3",
        replace(cfg, state_dir=tmp_path),
        approval=approval,
        month_position=month_position,
        decide=decide,
        start=lambda job, should_stop: pytest.fail("launched after shutdown"),
        shutting_down=stopping.is_set,
    )
    try:
        assert scheduler.tick().claimed == []
        (job,) = [load_job(state, 1)]
        assert (job.state, job.review_id) == (JobState.QUEUED, None)
    finally:
        scheduler.close()


def test_a_shutdown_between_claim_and_dispatch_releases_the_claim(
    state, cfg, tmp_path, monkeypatch
):
    Queue(state).enqueue(HEAD, triage([], cfg))
    stopping = Event()
    real = Scheduler._claim

    def claim_then_signal(self, queue, approvals):
        result = real(self, queue, approvals)
        stopping.set()
        return result

    monkeypatch.setattr(Scheduler, "_claim", claim_then_signal)
    scheduler = Scheduler(
        tmp_path / "state.sqlite3",
        replace(cfg, state_dir=tmp_path),
        approval=lambda job: True,
        month_position=month_position,
        decide=decide,
        start=lambda job, should_stop: pytest.fail("launched after shutdown"),
        shutting_down=stopping.is_set,
    )
    try:
        assert scheduler.tick().claimed == []
        job = load_job(state, 1)
        assert (job.state, job.review_id, job.budget_usd) == (
            JobState.QUEUED,
            None,
            None,
        )
    finally:
        scheduler.close()


# --- story 7.6 D11: a fresh review of an unfinished head ----------------------

UNFINISHED = "published unfinished"


def _done(state, cfg, reason=UNFINISHED):
    queue = Queue(state)
    job = queue.enqueue(HEAD, triage([], cfg))
    with state.db:
        state.db.execute(
            "UPDATE jobs SET state = 'done', reason = ?, review_id = 'r1',"
            " published_unfinished = (? = 'published unfinished'),"
            " budget_usd = 2.5, started_at = '2026-12-07T09:00:00+00:00',"
            " finished_at = '2026-12-07T10:00:00+00:00', review_dir = '/x',"
            " session_id = 's', resumes = 1, resume_from = 'session'"
            " WHERE id = ?",
            (reason, reason, job.id),
        )
    return queue, job


def test_a_rerun_reopens_an_unfinished_head_once_per_command(state, cfg):
    queue, job = _done(state, cfg)
    assert queue.rerun(job.id, 20)
    again = load_job(state, job.id)
    assert again is not None
    assert (again.state, again.reason, again.reruns, again.rerun_comment_id) == (
        JobState.QUEUED,
        None,
        1,
        20,
    )
    # a new claim: new review id and budget, no resume carried
    assert (again.review_id, again.budget_usd, again.review_dir) == (None, None, None)
    assert (again.session_id, again.resumes, again.resume_from) == (None, 0, None)
    assert again.finished_at is None and again.enqueued_at > job.enqueued_at
    # the same command polled again, or before the rerun is done: nothing
    assert not queue.rerun(job.id, 20)
    assert not queue.rerun(job.id, 21)
    # the rerun published unfinished too: an older command still does nothing
    with state.db:
        state.db.execute(
            "UPDATE jobs SET state = 'done', reason = ?, published_unfinished = 1"
            " WHERE id = ?",
            (UNFINISHED, job.id),
        )
    assert not queue.rerun(job.id, 19)
    assert not queue.rerun(job.id, 20)
    assert queue.rerun(job.id, 21)
    assert load_job(state, job.id).reruns == 2


def test_a_complete_head_is_not_rerun(state, cfg):
    queue, job = _done(state, cfg, reason="published")
    assert not queue.rerun(job.id, 20)
    assert load_job(state, job.id).state == JobState.DONE
    assert not queue.rerun(job.id + 1, 20)
    with pytest.raises(ValueError):
        queue.rerun(job.id, 0)


def test_a_job_done_with_its_finalization_pending_is_flagged_by_reconciliation(
    state, cfg
):
    """Milestone 2 (V4): reconciliation flags a job already done (its
    finalization was pending) whose review it finds published unfinished."""
    queue, job = _done(state, cfg, reason="finalization pending")
    assert not load_job(state, job.id).published_unfinished
    assert not queue.mark_published(job.id, UNFINISHED, unfinished=True)
    again = load_job(state, job.id)
    assert again.published_unfinished and again.reason == "finalization pending"
    assert queue.rerun(job.id, 20)
    assert not load_job(state, job.id).published_unfinished  # cleared


def test_migration_16_carries_jobs_already_published_unfinished(tmp_path):
    import sqlite3

    from columba.controller.state import MIGRATIONS

    path = tmp_path / "s.db"
    db = sqlite3.connect(path)
    for number, script in enumerate(MIGRATIONS[:15], start=1):
        db.executescript(script)
        db.execute(f"PRAGMA user_version = {number}")
    cols = "repo, pr, head_sha, base_sha, author, state, reason, estimate_usd,"
    cols += " changed_lines, triage_json, enqueued_at"
    for n, reason in enumerate(
        [UNFINISHED, UNFINISHED + "; github token expires on its own", "published"]
    ):
        db.execute(
            f"INSERT INTO jobs ({cols}) VALUES ('site', ?, ?, ?, 'a', 'done', ?,"
            " 1, 1, '{}', '2026-12-07T10:00:00+00:00')",
            (n + 1, f"{n}" * 40, "b" * 40, reason),
        )
    db.commit()
    db.close()
    state = State(path)
    flags = [
        row[0]
        for row in state.db.execute("SELECT published_unfinished FROM jobs ORDER BY pr")
    ]
    assert flags == [1, 1, 0]


def test_a_rerun_stores_the_current_base(state, cfg):
    """Gate O1: the requeue keeps the base the command was read on, so a
    moved base does not re-triage it as a delta."""
    queue, job = _done(state, cfg)
    assert queue.rerun(job.id, 20, base_sha="d" * 40)
    assert load_job(state, job.id).base_sha == "d" * 40


def test_a_failed_worker_logs_its_traceback(
    state, cfg, schedulers, worker_docker, caplog
):
    """The 2026-12-09 go-live failure logged only `OperationalError`: the
    worker's error is logged with its message and traceback."""
    caplog.set_level("ERROR", logger="columba.controller.queue")
    worker_docker.unavailable = True
    error = sqlite3.OperationalError("database is locked")
    finished = run_to_end(state, cfg, schedulers, _raises(error))
    assert (finished.state, finished.reason) == (JobState.RUNNING, "cleanup unresolved")
    (record,) = [r for r in caplog.records if "review worker failed" in r.getMessage()]
    assert record.exc_info is not None and record.exc_info[1] is error
    assert "database is locked" in caplog.text


def test_checkpoint_inspection_leaves_sqlite_available_to_other_writers(
    state, cfg, tmp_path, schedulers
):
    from columba.controller import resume

    paused = run_to_end(
        state,
        cfg,
        schedulers,
        lambda claim: Ending(JobState.PAUSED, result=settled(claim, tmp_path)),
    )
    scheduler = schedulers(lambda job, _: settled(job, tmp_path))

    def checkpoint(job):
        # The scan may have to read large checkpoint files off a busy disk.
        other = State(tmp_path / "state.sqlite3", timeout=0)
        with closing(other.db):
            other.start_poll()
        return resume.START_OVER

    scheduler.checkpoint = checkpoint
    assert [claim.id for claim in scheduler.tick().claimed] == [paused.id]


@pytest.fixture
def worker_docker(monkeypatch):
    docker = RecoveryDocker()
    monkeypatch.setattr(launcher, "Docker", lambda: docker)
    monkeypatch.setattr(launcher, "CLEANUP_PAUSE_SECONDS", 0)
    return docker


def test_an_unspent_worker_crash_frees_the_only_slot(
    state, cfg, tmp_path, schedulers, worker_docker
):
    queue = Queue(state)
    first = queue.enqueue(HEAD, triage([], cfg))
    second = queue.enqueue(replace(HEAD, number=13), triage([], cfg))
    tokens = []

    def start(claim, _):
        if claim.id == first.id:
            own = State(tmp_path / "state.sqlite3")
            with closing(own.db):
                tokens.append(
                    TokenStore(own).issue(
                        claim.review_id, budget_usd=2, ttl_seconds=100
                    )
                )
            worker_docker.containers["owned"] = claim.review_id
            raise RuntimeError("worker crashed")
        return settled(claim, tmp_path)

    scheduler = schedulers(start, slots=1)
    assert [claim.id for claim in scheduler.tick().claimed] == [first.id]
    eventually(scheduler.active, lambda active: active == 0)
    retried = load_job(state, first.id)
    assert (retried.state, retried.review_id, retried.budget_usd) == (
        JobState.QUEUED,
        None,
        None,
    )
    assert retried.worker_retries == 1
    assert worker_docker.removed == ["owned"]
    assert TokenStore(state).lookup(tokens[0]) is None
    assert [claim.id for claim in scheduler.tick().claimed] == [second.id]
    eventually(scheduler.active, lambda active: active == 0)
    assert load_job(state, second.id).state == JobState.DONE


@pytest.mark.parametrize(
    "restart", ["none", "between retries", "after unknown cleanup"]
)
def test_worker_crashes_allow_only_two_retries(
    state, cfg, schedulers, worker_docker, restart
):
    job = Queue(state).enqueue(HEAD, triage([], cfg))

    def crash(*_):
        raise RuntimeError("worker crashed")

    scheduler = schedulers(crash, slots=1)
    for retries in (1, 2):
        assert [claim.id for claim in scheduler.tick().claimed] == [job.id]
        eventually(scheduler.active, lambda active: active == 0)
        queued = load_job(state, job.id)
        assert (queued.state, queued.worker_retries) == (JobState.QUEUED, retries)
        if retries == 1 and restart == "between retries":
            scheduler.close()
            scheduler = schedulers(crash, slots=1)
            scheduler.recover()

    worker_docker.unavailable = restart == "after unknown cleanup"
    assert [claim.id for claim in scheduler.tick().claimed] == [job.id]
    eventually(scheduler.active, lambda active: active == 0)
    if worker_docker.unavailable:
        stuck = load_job(state, job.id)
        assert (stuck.state, stuck.reason) == (JobState.RUNNING, "cleanup unresolved")
        scheduler.close()
        worker_docker.unavailable = False
        scheduler = schedulers(crash, slots=1)
        scheduler.recover()
    failed = load_job(state, job.id)
    assert (failed.state, failed.worker_retries) == (JobState.FAILED, 2)
    assert "worker retry limit reached" in failed.reason
    assert scheduler.tick().claimed == []


@pytest.mark.parametrize(
    "obstacle", ["spent", "pending post", "hold", "findings", "verdict", "stop", "EIO"]
)
def test_worker_crash_with_uncertain_or_unsafe_retry_keeps_the_claim(
    state, cfg, tmp_path, schedulers, worker_docker, monkeypatch, obstacle
):
    job = Queue(state).enqueue(HEAD, triage([], cfg), rerun=1)
    directory = tmp_path / "findings" / job.repo / str(job.pr) / f"{job.head_sha}~r1"
    tokens = []
    if obstacle in {"hold", "findings", "verdict"}:
        filename = {
            "hold": "held/findings.json",
            "findings": "findings.json",
            "verdict": "verdict.json",
        }[obstacle]
        record = directory / filename
        record.parent.mkdir(parents=True)
        record.write_text("{}")
    if obstacle == "EIO":
        directory.mkdir(parents=True)
        iterdir = Path.iterdir

        def unreadable(path):
            if path == directory:
                raise OSError(EIO, "archive read failed")
            return iterdir(path)

        monkeypatch.setattr(Path, "iterdir", unreadable)

    def crash(claim, _):
        own = State(tmp_path / "state.sqlite3")
        with closing(own.db):
            tokens.append(
                TokenStore(own).issue(claim.review_id, budget_usd=2, ttl_seconds=100)
            )
            if obstacle == "spent":
                Ledger(own).start_call(claim.review_id, "messages")
            elif obstacle == "pending post":
                own.save_post(
                    job.repo,
                    job.pr,
                    job.head_sha,
                    "review",
                    None,
                    datetime.now(UTC),
                    rerun=job.reruns,
                )
            elif obstacle == "stop":
                Queue(own).cancel_closed(set(), job.repo)
        raise RuntimeError("worker crashed")

    scheduler = schedulers(crash, slots=1)
    (claim,) = scheduler.tick().claimed
    eventually(scheduler.active, lambda active: active == 0)
    stop = "cancelled:PR closed" if obstacle == "stop" else None
    assert load_job(state, job.id) == replace(
        claim, reason="cleanup unresolved", stop_reason=stop
    )
    assert TokenStore(state).lookup(tokens[0]) is not None
    assert scheduler.tick().claimed == []


# --- story 8.2 ------------------------------------------------------------------------

SOON = "2999-01-01T00:00:00+00:00"


def test_a_settling_job_is_not_claimed_and_holds_no_place(
    state, cfg, schedulers, tmp_path
):
    queue = Queue(state)
    size = triage([], cfg)
    settling = queue.enqueue(HEAD, size, runnable_at=SOON)
    other = queue.enqueue(replace(HEAD, number=13), size)
    assert queue.positions() == {other.id: 1}
    assert [
        job.id
        for job in schedulers(lambda job, stop: settled(job, tmp_path)).tick().claimed
    ] == [other.id]
    assert load_job(state, settling.id).state == JobState.QUEUED
    # seen again: the same push, the same time
    assert queue.enqueue(HEAD, size, runnable_at="later").runnable_at == SOON


def test_a_rerun_and_a_resume_never_wait(state, cfg, schedulers, tmp_path):
    queue = Queue(state)
    size = triage([], cfg)
    bought = queue.enqueue(HEAD, size, runnable_at=SOON)
    paused = queue.enqueue(replace(HEAD, number=13), size, runnable_at=SOON)
    TokenStore(state).issue("spent", budget_usd=3, ttl_seconds=100)
    with state.db:
        state.db.execute(
            "UPDATE jobs SET state = 'done', published_unfinished = 1 WHERE id = ?",
            (bought.id,),
        )
        state.db.execute(
            "UPDATE jobs SET state = 'paused', review_id = 'spent', budget_usd = 3"
            " WHERE id = ?",
            (paused.id,),
        )
    assert queue.rerun(bought.id, 20)
    assert {
        job.id
        for job in schedulers(lambda job, stop: settled(job, tmp_path)).tick().claimed
    } == {bought.id, paused.id}


def test_a_head_that_comes_back_waits_after_the_push_that_brought_it(state, cfg):
    queue = Queue(state)
    size = triage([], cfg)
    first = queue.enqueue(HEAD, size, runnable_at="2026-01-01T00:00:00+00:00")
    queue.enqueue(replace(HEAD, head_sha="c" * 40), size)
    assert queue.enqueue(HEAD, size, runnable_at=SOON).runnable_at == SOON
    assert load_job(state, first.id).state == JobState.QUEUED


def test_a_head_triaged_again_keeps_its_place_and_is_judged_on_its_new_size(state, cfg):
    queue = Queue(state)
    first = queue.enqueue(HEAD, triage([], cfg))
    second = queue.enqueue(replace(HEAD, number=13), triage([], cfg))
    changed = [
        {"filename": "a.py", "status": "modified", "additions": 900, "deletions": 0}
    ]
    assert queue.retriage(first.id, triage(changed, cfg))
    again = load_job(state, first.id)
    assert again.changed_lines == 900 and again.estimate_usd > first.estimate_usd
    assert queue.positions() == {first.id: 1, second.id: 2}
    with state.db:
        state.db.execute("UPDATE jobs SET state = 'running'")
    assert not queue.retriage(first.id, triage([], cfg))
