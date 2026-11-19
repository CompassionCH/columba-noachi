from contextlib import closing
from dataclasses import replace

import pytest

from columba.controller.jobs import JobState, load_job
from columba.controller.ledger import TokenStore
from columba.controller.queue import Queue
from columba.controller.state import State
from columba.controller.triage import TriageIncomplete, triage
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


def test_enqueue_supersedes_paused_jobs_and_reactivates_an_unspent_head(state, cfg):
    queue = Queue(state)
    result = triage([], cfg)
    first = queue.enqueue(HEAD, result)
    assert queue.set_state(first.id, JobState.PAUSED, "interrupted")
    newer = queue.enqueue(replace(HEAD, head_sha="c" * 40), result)
    old = load_job(state, first.id)
    assert (old.state, old.superseded_by) == (JobState.SUPERSEDED, newer.head_sha)
    assert not queue.set_state(old.id, JobState.QUEUED)
    revived = queue.enqueue(HEAD, result)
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
