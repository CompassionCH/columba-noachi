"""The conductor's combined test of the real pair (stories 1.4c and 1.5):
Scheduler.tick with the real month_position, decide and approval_is_current,
against a fake GitHub. Never GitHub, never Anthropic."""

from __future__ import annotations

import json
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from dataclasses import replace
from datetime import UTC, datetime
from decimal import Decimal
from threading import Barrier, Event

import httpx
import pytest

from columba.controller import launcher, money
from columba.controller.github import GitHub
from columba.controller.jobs import JobState, load_job
from columba.controller.ledger import Ledger, Usage
from columba.controller.queue import Queue, Scheduler
from columba.controller.state import State
from columba.controller.triage import triage
from tests.test_triage import HEAD

COMMENTS = f"/repos/acme/site/issues/{HEAD.number}/comments"


@pytest.fixture
def cfg(cfg, tmp_path):
    github = replace(cfg.github, gate_approvers=("NoeBerdoz",))
    return replace(cfg, state_dir=tmp_path, github=github)


@pytest.fixture
def state(cfg):
    return State(cfg.db_path)


def changed(lines: int) -> list[dict]:
    """A diff of this many lines: estimate 0.50 + 0.002 per line."""
    return [
        {"filename": "a.py", "status": "modified", "additions": lines, "deletions": 0}
    ]


class GoComments:
    """The PR's comments, and GraphQL answers that confirm them unedited."""

    def __init__(self, fake):
        self.comments: list[dict] = []
        fake.on("GET", COMMENTS, lambda request: list(self.comments))
        fake.on("POST", "/graphql", self.graphql)

    def go(self, sha: str) -> None:
        number = len(self.comments) + 1
        self.comments.append(
            {
                "id": number,
                "node_id": f"IC_{number}",
                "body": f"/columba go {sha}",
                "user": {"login": "NoeBerdoz", "type": "User"},
                "created_at": "2026-11-19T09:00:00Z",
            }
        )

    def graphql(self, request: httpx.Request) -> dict:
        wanted = json.loads(request.content)["variables"]["id"]
        for comment in self.comments:
            if comment["node_id"] == wanted:
                node = {
                    "body": comment["body"],
                    "lastEditedAt": None,
                    "author": {"login": comment["user"]["login"]},
                }
                return {"data": {"node": node}}
        return {"data": {"node": None}}


@pytest.fixture
def comments(fake):
    return GoComments(fake)


@pytest.fixture
def release():
    """Opens the workers' runs; set at teardown at the latest."""
    event = Event()
    yield event
    event.set()


@pytest.fixture
def make_scheduler(cfg, fake, release):
    reader = GitHub(fake.http(), lambda: "tok", sleep=lambda s: None)
    with ExitStack() as stack:

        def make(*, concurrency=1, before_approval=lambda job: None, record=None):
            def approval(job):
                before_approval(job)
                return money.approval_is_current(reader, replace(cfg), job)

            def start(job, should_stop):
                assert release.wait(10)
                return launcher.RunResult(
                    job.review_id, "ok", None, 0, None, cfg.state_dir
                )

            scheduler = Scheduler(
                cfg.db_path,
                replace(cfg, concurrency=concurrency),
                approval=approval,
                month_position=money.month_position,
                decide=money.decide,
                start=start,
                record_approval=record,
            )
            stack.callback(scheduler.close)
            stack.callback(release.set)  # runs first: workers end, then close
            return scheduler

        yield make


def spent(state: State, amount: float) -> None:
    book = Ledger(state)
    call = book.start_call("earlier", "/v1/messages")
    book.settle(
        call,
        state="settled",
        http_status=200,
        model=None,
        request_id=None,
        usage=Usage(),
        cost_usd=amount,
    )


def position(cfg, state):
    return money.month_position(state.db, cfg, datetime.now(UTC))


def racing_ticks(scheduler) -> list:
    with ThreadPoolExecutor(2) as pool:
        ticks = [pool.submit(scheduler.tick) for _ in range(2)]
        return [job for tick in ticks for job in tick.result(10).claimed]


def test_two_ticks_racing_for_the_last_slot_claim_it_once(
    cfg, state, comments, make_scheduler
):
    queue = Queue(state)
    jobs = [
        queue.enqueue(replace(HEAD, number=n), triage(changed(10), cfg)) for n in (1, 2)
    ]
    barrier = Barrier(2, timeout=5)
    scheduler = make_scheduler(before_approval=lambda job: barrier.wait())
    claimed = racing_ticks(scheduler)
    assert [job.id for job in claimed] == [jobs[0].id]
    # 0.52 estimated: the real rule grants 3x
    assert claimed[0].budget_usd == 1.56
    assert load_job(state, jobs[1].id).state == JobState.QUEUED
    assert position(cfg, state).grants == Decimal("1.56")


def test_two_ticks_racing_for_the_last_funds_grant_them_once(
    cfg, state, comments, make_scheduler
):
    spent(state, 188.0)  # 2.00 left under 95% of 200
    queue = Queue(state)
    jobs = [
        queue.enqueue(replace(HEAD, number=n), triage(changed(0), cfg)) for n in (1, 2)
    ]
    barrier = Barrier(2, timeout=5)
    scheduler = make_scheduler(
        concurrency=2, before_approval=lambda job: barrier.wait()
    )
    claimed = racing_ticks(scheduler)
    assert [(job.id, job.budget_usd) for job in claimed] == [(jobs[0].id, 1.5)]
    waiting = load_job(state, jobs[1].id)
    assert waiting.state == JobState.WAITING_FUNDS
    now = position(cfg, state)
    assert now.grants == Decimal("1.5")
    assert now.exposure < Decimal("190")


def test_a_supersede_between_approval_and_claim_launches_nothing(
    cfg, state, comments, make_scheduler
):
    queue = Queue(state)
    large = triage(changed(20_000), cfg)  # 40.80 (one child): above the 40.00 gate
    original = queue.enqueue(HEAD, large)
    comments.go(HEAD.head_sha)  # approved, for that head only
    newer = replace(HEAD, head_sha="d" * 40)
    pushed = []

    def push_meanwhile(job):
        if not pushed:  # after the first approval read began
            pushed.append(queue.enqueue(newer, large))

    scheduler = make_scheduler(before_approval=push_meanwhile)
    assert scheduler.tick().claimed == []
    assert load_job(state, original.id).state == JobState.SUPERSEDED
    # the old head's approval does not carry over to the new head
    result = scheduler.tick()
    assert result.claimed == []
    assert [(job.id, wait) for job, wait, _ in result.waits] == [
        (pushed[0].id, JobState.WAITING_OK)
    ]
    assert position(cfg, state).grants == 0


def test_a_large_job_waits_for_its_approval_without_taking_a_slot(
    cfg, state, comments, make_scheduler, release
):
    queue = Queue(state)
    large = queue.enqueue(HEAD, triage(changed(20_000), cfg))
    small = queue.enqueue(replace(HEAD, number=2), triage(changed(0), cfg))
    scheduler = make_scheduler()
    comments.go("b" * 40)  # an approval for another SHA does not count
    first = scheduler.tick()
    assert [job.id for job in first.claimed] == [small.id]
    waiting = load_job(state, large.id)
    assert waiting.state == JobState.WAITING_OK
    assert "above 20% of the monthly cap" in waiting.reason
    assert waiting.budget_usd is None

    # the small review ends and frees the only slot; then the approval comes
    release.set()
    deadline = time.monotonic() + 5
    while load_job(state, small.id).state != JobState.DONE:
        assert time.monotonic() < deadline
        time.sleep(0.01)
    comments.go(HEAD.head_sha)
    (claimed,) = scheduler.tick().claimed
    assert claimed.id == large.id
    assert claimed.budget_usd == 122.4  # 3 x 40.80, room allowing


class NoContainers:
    def find(self, review_id):
        return []

    def state(self, cid):
        return launcher.GONE


def test_recovery_never_redispatches_a_placeholder_without_approval(
    cfg, state, comments, make_scheduler, monkeypatch
):
    """Gate r3 (1): a running $2 placeholder with empty triage got the PR's
    40.80 triage during its run; recovery requeued the placeholder and the
    scheduler granted $6 without approval at a $40 gate."""
    queue = Queue(state)
    job = queue.enqueue(HEAD, triage(changed(0), cfg))
    with state.db:  # the placeholder claim
        state.db.execute(
            "UPDATE jobs SET state = 'running', review_id = 'local-1',"
            " budget_usd = 2, estimate_usd = 2, triage_json = '{}',"
            " started_at = 'then' WHERE id = ?",
            (job.id,),
        )
    queue.enqueue(HEAD, triage(changed(20_000), cfg))  # 40.80, during the run
    monkeypatch.setattr(launcher, "Docker", NoContainers)
    scheduler = make_scheduler()
    scheduler.recover()
    requeued = load_job(state, job.id)
    assert (requeued.state, requeued.estimate_usd) == (JobState.QUEUED, 40.8)
    result = scheduler.tick()
    assert result.claimed == []
    assert [(waiting.id, wait) for waiting, wait, _ in result.waits] == [
        (job.id, JobState.WAITING_OK)
    ]


# --- gate 1.6 r1: a claim that relied on a gate approval records it ------------


def approvals(state):
    return [
        tuple(row)
        for row in state.db.execute(
            "SELECT repo, pr, head_sha, approver, comment_id FROM approvals"
        )
    ]


def test_a_claim_relying_on_a_gate_approval_records_which_comment(
    cfg, state, comments, make_scheduler
):
    job = Queue(state).enqueue(HEAD, triage(changed(20_000), cfg))  # above the gate
    comments.go(HEAD.head_sha)
    scheduler = make_scheduler(record=money.record_approval)
    (claimed,) = scheduler.tick().claimed
    assert claimed.id == job.id
    assert approvals(state) == [("site", 12, HEAD.head_sha, "NoeBerdoz", 1)]


def test_a_claim_below_the_gate_records_no_approval(
    cfg, state, comments, make_scheduler
):
    Queue(state).enqueue(HEAD, triage(changed(10), cfg))
    comments.go(HEAD.head_sha)  # present, but not needed
    scheduler = make_scheduler(record=money.record_approval)
    assert scheduler.tick().claimed
    assert approvals(state) == []


def test_an_approval_is_recorded_only_with_its_claim(
    cfg, state, comments, make_scheduler
):
    spent(state, 189.0)  # no room: the approved job waits for funds
    Queue(state).enqueue(HEAD, triage(changed(20_000), cfg))
    comments.go(HEAD.head_sha)
    scheduler = make_scheduler(record=money.record_approval)
    assert not scheduler.tick().claimed
    assert approvals(state) == []
