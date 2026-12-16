"""Story 1.5: money rules. Fakes only: never GitHub, never Anthropic."""

from __future__ import annotations

import hashlib
import json
import logging
import random
import sqlite3
import threading
import time
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from unittest.mock import MagicMock

import httpx
import pytest
import yaml

from columba import config
from columba.controller import money
from columba.controller.github import GitHub
from columba.controller.jobs import Job, JobState, load_job
from columba.controller.ledger import Ledger, TokenStore, Usage
from columba.controller.money import (
    AlertOutcome,
    Decision,
    DecisionKind,
    IssueAlertSink,
    LocalAlertSink,
    MonthPosition,
    approval_is_current,
    decide,
    month_position,
    pause_reason,
    record_approval,
    spend_alert,
)
from columba.controller.render import PauseReason
from columba.controller.state import State

D = Decimal
SHA = "a" * 40
OLD_SHA = "b" * 40
NOW = datetime(2026, 11, 19, 10, 0, tzinfo=UTC)
MESSAGES = "/v1/messages"


def at(when: datetime):
    return lambda: when.timestamp()


@pytest.fixture
def cfg(cfg, tmp_path):
    return replace(cfg, state_dir=tmp_path / "state")


@pytest.fixture
def state(cfg):
    return State(cfg.db_path)


def with_spend(cfg, **spend):
    return replace(cfg, spend=replace(cfg.spend, **spend))


def add_job(
    state: State,
    *,
    job_state: str = "queued",
    estimate: float = 1.0,
    budget: float | None = None,
    review_id: str | None = None,
    sha: str = SHA,
    pr: int = 7,
) -> Job:
    with state.db:
        cursor = state.db.execute(
            "INSERT INTO jobs (repo, pr, head_sha, base_sha, author, state,"
            " estimate_usd, changed_lines, triage_json, review_id, enqueued_at,"
            " budget_usd) VALUES ('site', ?, ?, ?, 'alice', ?, ?, 10, '{}', ?, ?, ?)",
            (
                pr,
                sha,
                "c" * 40,
                job_state,
                estimate,
                review_id,
                NOW.isoformat(),
                budget,
            ),
        )
    job = load_job(state, cursor.lastrowid)
    assert job is not None
    return job


def settled(book: Ledger, review_id: str, cost: float, *, reserve: float = 0) -> int:
    call = book.start_call(review_id, MESSAGES)
    if reserve:
        book.reserve(call, reserve)
    book.settle(
        call,
        state="settled",
        http_status=200,
        model="claude-sonnet-5-5",
        request_id=None,
        usage=Usage(),
        cost_usd=cost,
    )
    return call


def pending(book: Ledger, review_id: str, reserve: float) -> int:
    call = book.start_call(review_id, MESSAGES)
    book.reserve(call, reserve)
    return call


# --- AC1: month position -----------------------------------------------------


def test_an_empty_month_has_the_whole_room(state, cfg):
    position = month_position(state.db, cfg, NOW)
    assert position.month == "2026-11"
    assert position.cap == D("200")
    assert (position.settled, position.incomplete) == (0, 0)
    assert (position.pending, position.grants) == (0, 0)
    assert position.room == D("190")
    assert all(
        isinstance(getattr(position, name), Decimal)
        for name in ("cap", "settled", "incomplete", "pending", "grants", "room")
    )


def test_opening_spend_survives_reopen_and_counts_toward_month_limits(
    state, cfg, monkeypatch, capsys
):
    from contextlib import closing

    from columba import cli

    monkeypatch.setattr(cli.config_mod, "load", lambda path: cfg)

    def opening(amount):
        return cli.main(
            [
                "spend",
                "opening",
                "--month",
                "2026-11",
                "--usd",
                amount,
                "--note",
                "Previous controller",
            ]
        )

    assert opening("140") == 0
    assert opening("149.50") == 0
    settled(Ledger(state, clock=at(NOW)), "local", 0.50)
    with closing(State(cfg.db_path).db) as conn:
        position = month_position(conn, cfg, NOW)
        assert position.opening == D("149.50")
        assert position.exposure == D("150") and position.room == D("40")
        assert month_position(conn, cfg, NOW + timedelta(days=30)).opening == 0
        assert decide(job_of(45), position, cfg, approved=False).kind == (
            DecisionKind.WAIT_OK
        )
        assert decide(job_of(45), position, cfg, approved=True).kind == (
            DecisionKind.WAIT_FUNDS
        )
        assert "opening balance" in "\n".join(money.describe(conn, cfg, NOW))
    results = spend_alert(state, cfg, now=NOW, sink=LocalAlertSink(cfg, state))
    assert results == [("2026-11", AlertOutcome.RAISED)]
    assert "149.50" in capsys.readouterr().out


def test_opening_spend_is_shown_in_current_month_reports(state, cfg, capsys):
    from columba import cli

    month = datetime.now(UTC).date().isoformat()[:7]
    assert cli.cmd_spend_opening(cfg, month, "123.45", None) == 0
    for command in (
        cli.cmd_spend,
        cli.cmd_money,
        lambda cfg: cli.cmd_stats(cfg, None, 5),
    ):
        assert command(cfg) == 0
    assert capsys.readouterr().out.lower().count("opening balance") == 4


@pytest.mark.parametrize(
    ("month", "amount"),
    [
        ("2026-13", "1"),
        ("2026-1", "1"),
        ("2026-11", "-1"),
        ("2026-11", "NaN"),
        ("2026-11", "Infinity"),
        ("2026-11", "not money"),
    ],
)
def test_invalid_openings_do_not_change_the_ledger(state, month, amount):
    with pytest.raises(ValueError):
        Ledger(state).set_month_opening(month, amount, None)
    assert state.db.execute("SELECT * FROM month_openings").fetchall() == []


def test_a_pending_call_that_settles(state, cfg):
    book = Ledger(state, clock=at(NOW))
    call = pending(book, "r1", 2.5)
    before = month_position(state.db, cfg, NOW)
    assert (before.pending, before.settled) == (D("2.5"), 0)
    assert before.room == D("187.5")
    book.settle(
        call,
        state="settled",
        http_status=200,
        model="claude-sonnet-5-5",
        request_id=None,
        usage=Usage(),
        cost_usd=1.25,
    )
    after = month_position(state.db, cfg, NOW)
    assert (after.pending, after.settled, after.incomplete) == (0, D("1.25"), 0)
    assert after.room == D("188.75")


def test_a_pending_call_that_becomes_incomplete(state, cfg):
    book = Ledger(state, clock=at(NOW))
    cut = pending(book, "r1", 2.5)
    pending(book, "r2", 1.0)
    book.settle(
        cut,
        state="incomplete",
        http_status=200,
        model=None,
        request_id=None,
        usage=Usage(),
        cost_usd=0.5,
    )
    position = month_position(state.db, cfg, NOW)
    # an incomplete call costs at least its reservation
    assert (position.incomplete, position.pending) == (D("2.5"), D("1"))
    book.recover_pending()
    position = month_position(state.db, cfg, NOW)
    assert (position.incomplete, position.pending) == (D("3.5"), 0)
    assert position.room == D("186.5")


def test_a_measured_incomplete_call_counts_at_its_measured_cost(state, cfg):
    """Story 3.7: a cut call whose usage was seen holds what it used, in the
    month and in its review's budget."""
    book = Ledger(state, clock=at(NOW))
    add_job(state, job_state="running", budget=6, review_id="r1")
    book.settle(
        pending(book, "r1", 3.5),
        state="incomplete",
        http_status=200,
        model="claude-sonnet-5-5",
        request_id=None,
        usage=Usage(input_tokens=1000, output_tokens=4096),
        cost_usd=0.05,
        measured=True,
    )
    position = month_position(state.db, cfg, NOW)
    assert (position.incomplete, position.pending) == (D("0.05"), 0)
    assert position.grants == D("5.95")
    assert book.committed_usd("r1") == D("0.05")


def test_a_stopped_job_with_an_outstanding_call(state, cfg):
    book = Ledger(state, clock=at(NOW))
    add_job(state, job_state="superseded", budget=6, review_id="r1")
    settled(book, "r1", 1.0)
    pending(book, "r1", 2.0)
    position = month_position(state.db, cfg, NOW)
    # its grant is gone, its in-flight reservation is not
    assert (position.settled, position.pending, position.grants) == (1, 2, 0)
    assert position.room == D("187")


def test_a_running_job_reserves_its_unused_grant_once(state, cfg):
    book = Ledger(state, clock=at(NOW))
    add_job(state, job_state="running", budget=6, review_id="r1")
    settled(book, "r1", 1.0)
    pending(book, "r1", 0.5)
    book.settle(
        pending(book, "r1", 0.25),
        state="incomplete",
        http_status=None,
        model=None,
        request_id=None,
        usage=Usage(),
        cost_usd=0,
    )
    position = month_position(state.db, cfg, NOW)
    assert position.settled == 1
    assert position.incomplete == D("0.25")
    assert position.pending == D("0.5")
    assert position.grants == D("4.25")
    # the whole budget, counted once
    assert position.room == D("184")


def test_a_running_job_past_its_budget_has_no_negative_grant(state, cfg):
    book = Ledger(state, clock=at(NOW))
    add_job(state, job_state="running", budget=1, review_id="r1")
    settled(book, "r1", 1.5)
    position = month_position(state.db, cfg, NOW)
    assert (position.settled, position.grants) == (D("1.5"), 0)


def test_a_run_spanning_midnight_keeps_its_unused_grant_in_the_new_month(state, cfg):
    before = datetime(2026, 11, 30, 23, 50, tzinfo=UTC)
    after = datetime(2026, 12, 1, 0, 5, tzinfo=UTC)
    add_job(state, job_state="running", budget=6, review_id="r1")
    settled(Ledger(state, clock=at(before)), "r1", 2.0)
    november = month_position(state.db, cfg, before)
    assert (november.settled, november.grants) == (2, 4)
    december = month_position(state.db, cfg, after)
    assert december.month == "2026-12"
    assert (december.settled, december.grants) == (0, 4)
    assert december.room == D("186")
    settled(Ledger(state, clock=at(after)), "r1", 1.0)
    december = month_position(state.db, cfg, after)
    assert (december.settled, december.grants) == (1, 3)


def test_last_months_spend_is_gone_but_its_pending_calls_are_not(state, cfg):
    october = datetime(2026, 10, 31, 23, 59, tzinfo=UTC)
    book = Ledger(state, clock=at(october))
    settled(book, "old", 50.0)
    book.settle(
        pending(book, "old", 3.0),
        state="incomplete",
        http_status=None,
        model=None,
        request_id=None,
        usage=Usage(),
        cost_usd=0,
    )
    pending(book, "old", 1.5)
    position = month_position(state.db, cfg, NOW)
    assert (position.settled, position.incomplete, position.pending) == (0, 0, 1.5)


def test_the_position_reads_inside_the_callers_transaction(state, cfg):
    Ledger(state, clock=at(NOW)).start_call("r1", MESSAGES)
    state.db.execute("BEGIN IMMEDIATE")
    month_position(state.db, cfg, NOW)
    assert state.db.in_transaction
    state.db.rollback()


def test_reserve_takes_a_grant_out_of_the_room(state, cfg):
    position = month_position(state.db, cfg, NOW)
    reserved = position.reserve(D("10.99"))
    assert reserved.grants == D("10.99")
    assert reserved.room == D("179.01")
    assert position.room == D("190")


def test_a_naive_now_is_refused(state, cfg):
    with pytest.raises(ValueError):
        month_position(state.db, cfg, datetime(2026, 11, 19))


# --- AC2: decision -----------------------------------------------------------


def position_at(cfg, exposure: str) -> MonthPosition:
    cap = D(str(cfg.spend.monthly_cap_usd))
    exposure_d = D(exposure)
    return MonthPosition(
        month="2026-11",
        cap=cap,
        settled=exposure_d,
        incomplete=D(0),
        pending=D(0),
        grants=D(0),
        room=D(str(cfg.spend.admit_ratio)) * cap - exposure_d,
    )


def job_of(estimate: float, **fields) -> Job:
    return Job(
        id=1,
        repo="site",
        pr=7,
        head_sha=SHA,
        base_sha="c" * 40,
        author="alice",
        state=JobState.QUEUED,
        reason=None,
        estimate_usd=estimate,
        changed_lines=10,
        triage={},
        review_id=None,
        enqueued_at=NOW.isoformat(),
        started_at=None,
        finished_at=None,
        **fields,
    )


def test_exactly_the_gate_ratio_needs_no_approval(cfg):
    # cap 200, gate 20%: 40 USD
    position = position_at(cfg, "0")
    assert decide(job_of(40.0), position, cfg, approved=False) == Decision(
        DecisionKind.ADMIT, None, D("120.00")
    )
    above = decide(job_of(40.01), position, cfg, approved=False)
    assert above.kind == DecisionKind.WAIT_OK
    assert above.budget_usd is None and above.reason
    approved = decide(job_of(40.01), position, cfg, approved=True)
    assert approved == Decision(DecisionKind.ADMIT, None, D("120.03"))


def test_reaching_exactly_the_admission_ratio_waits(cfg):
    position = position_at(cfg, "179")  # room 11
    assert position.room == 11
    reaching = decide(job_of(10.99), position, cfg, approved=False)
    assert reaching.kind == DecisionKind.WAIT_FUNDS
    assert reaching.budget_usd is None and reaching.reason
    under = decide(job_of(10.98), position, cfg, approved=False)
    assert under == Decision(DecisionKind.ADMIT, None, D("10.99"))


def test_the_example_cap_100_exposure_84_estimate_10(cfg):
    cfg = with_spend(cfg, monthly_cap_usd=100.0)
    position = position_at(cfg, "84")
    assert position.room == 11
    admitted = decide(job_of(10.0), position, cfg, approved=False)
    # not 30: a 30 USD token could take the month past 95
    assert admitted == Decision(DecisionKind.ADMIT, None, D("10.99"))
    assert position.reserve(admitted.budget_usd).room == D("0.01")
    assert D("84") + admitted.budget_usd < D("95")
    assert decide(job_of(11.0), position, cfg, approved=False).kind == (
        DecisionKind.WAIT_FUNDS
    )


def test_the_budget_is_the_runaway_factor_when_the_room_allows(cfg):
    position = position_at(cfg, "0")
    assert decide(job_of(0.5), position, cfg, approved=False).budget_usd == D("1.50")
    cfg = with_spend(cfg, runaway_factor=2.5)
    assert decide(job_of(0.5), position, cfg, approved=False).budget_usd == D("1.25")


def test_an_estimate_below_a_cent_counts_as_a_cent(cfg):
    position = position_at(cfg, "0")
    for estimate in (0.0, 0.004, -1.0):
        decision = decide(job_of(estimate), position, cfg, approved=False)
        assert decision == Decision(DecisionKind.ADMIT, None, D("0.03"))


def test_a_sub_cent_estimate_gets_the_floored_grant_that_covers_it(cfg):
    """Gate r1: the factor and the funds comparison use the stored estimate;
    only the final grant is floored, and it must cover the estimate."""
    estimate = 0.502  # 0.50 base + 0.002 per line gives sub-cent estimates
    roomy = decide(job_of(estimate), position_at(cfg, "0"), cfg, approved=False)
    assert roomy.budget_usd == D("1.50")  # 3 x 0.502 = 1.506, not 1.53
    room_052 = position_at(cfg, "189.48")
    assert room_052.room == D("0.52")
    assert decide(job_of(estimate), room_052, cfg, approved=False) == Decision(
        DecisionKind.ADMIT, None, D("0.51")
    )
    tight = position_at(cfg, "189.4875")  # room - 0.01 = 0.5025
    decision = decide(job_of(estimate), tight, cfg, approved=False)
    assert decision.kind == DecisionKind.WAIT_FUNDS  # 0.50 would not cover it
    # a factor of 1 floors any sub-cent estimate below itself: never admitted
    one = with_spend(cfg, runaway_factor=1.0)
    decision = decide(job_of(estimate), position_at(one, "0"), one, approved=False)
    assert decision.kind == DecisionKind.WAIT_FUNDS
    assert "runaway" in decision.reason


def test_no_room_waits_for_funds(cfg):
    for exposure in ("190", "250"):
        decision = decide(job_of(0.5), position_at(cfg, exposure), cfg, approved=True)
        assert decision.kind == DecisionKind.WAIT_FUNDS


def test_admitted_grants_always_fit_and_cover_the_estimate(cfg):
    rng = random.Random(1905)
    for _ in range(2000):
        cap = rng.choice([50.0, 100.0, 200.0, 333.33])
        c = with_spend(
            cfg, monthly_cap_usd=cap, runaway_factor=rng.choice([1.0, 2.0, 3.0])
        )
        exposure = D(rng.randrange(0, int(cap * 100))) / 100 + D("0.001")
        estimate = rng.randrange(0, 5000) / 1000
        position = position_at(c, str(exposure))
        decision = decide(job_of(estimate), position, c, approved=True)
        if decision.kind != DecisionKind.ADMIT:
            continue
        budget = decision.budget_usd
        assert budget == budget.quantize(D("0.01"))
        assert budget >= D(str(estimate))
        counted = max(D(str(estimate)), D("0.01"))
        assert budget <= D(str(c.spend.runaway_factor)) * counted
        assert position.exposure + budget < D(str(c.spend.admit_ratio)) * D(str(cap))


def test_decision_values_name_their_kind():
    assert [k.value for k in DecisionKind] == ["ADMIT", "WAIT_FUNDS", "WAIT_OK"]


def exact_spend(state: State) -> None:
    """Gate r1: 100.10 + 49.80 settled sum to 149.89999999999998 as floats;
    with 0.10 incomplete that was below 150."""
    book = Ledger(state, clock=at(NOW))
    settled(book, "r1", 100.10)
    settled(book, "r2", 49.80)
    book.settle(
        pending(book, "r3", 0.10),
        state="incomplete",
        http_status=None,
        model=None,
        request_id=None,
        usage=Usage(),
        cost_usd=0,
    )


def test_the_month_position_sums_exact_money(cfg, state):
    exact_spend(state)
    position = month_position(state.db, cfg, NOW)
    assert position.exposure == D("150")
    assert position.room == D("40")


def test_the_funds_boundary_is_exact(cfg, state):
    exact_spend(state)
    position = month_position(state.db, cfg, NOW)
    assert decide(job_of(39.99), position, cfg, approved=False).kind == (
        DecisionKind.WAIT_FUNDS
    )
    assert decide(job_of(39.98), position, cfg, approved=False) == Decision(
        DecisionKind.ADMIT, None, D("39.99")
    )


def test_the_alert_counts_iteration_costs_exactly(cfg, state):
    """Gate r2: two iterations worth 0.00019 left the month at
    149.99999999999999999998 and the 150 alert silent."""
    from columba.controller.ledger import measure

    book = Ledger(state, clock=at(NOW))
    settled(book, "r1", 149.99981)
    usage = {
        "iterations": [
            {"model": "claude-sonnet-5-5", "input_tokens": 0, "output_tokens": 4},
            {"model": "claude-haiku-5-5", "input_tokens": 0, "output_tokens": 300},
        ],
        "input_tokens": 0,
        "output_tokens": 0,
    }
    prices = config.load("config/columba.yaml").prices
    _, cost, _ = measure("claude-sonnet-5-5", usage, prices)
    call = book.start_call("r2", MESSAGES)
    book.settle(
        call,
        state="settled",
        http_status=200,
        model=None,
        request_id=None,
        usage=Usage(),
        cost_usd=cost,
    )
    assert spend_alert(state, cfg, now=NOW, sink=LocalAlertSink(cfg, state)) == [
        ("2026-11", AlertOutcome.RAISED)
    ]


def test_the_alert_threshold_is_exact(cfg, state):
    exact_spend(state)
    assert spend_alert(state, cfg, now=NOW, sink=LocalAlertSink(cfg, state)) == [
        ("2026-11", AlertOutcome.RAISED)
    ]


# --- AC3: gate approval ------------------------------------------------------


COMMENTS = "/repos/acme/site/issues/7/comments"


def approver_cfg(cfg, *approvers: str):
    return replace(cfg, github=replace(cfg.github, gate_approvers=approvers))


def reader(fake) -> GitHub:
    return GitHub(fake.http(), lambda: "tok", sleep=lambda s: None)


def gh_comment(
    number: int = 1,
    body: str = f"/columba go {SHA}",
    login: str = "NoeBerdoz",
    kind: str = "User",
) -> dict:
    return {
        "id": number,
        "node_id": f"IC_node{number}",
        "body": body,
        "user": {"login": login, "type": kind},
        "created_at": "2026-11-19T09:00:00Z",
        "updated_at": "2026-11-19T09:00:00Z",
    }


class GraphQL:
    """Answers node(id:) from the comments it knows; records each query."""

    def __init__(self, *comments: dict, **overrides):
        self.nodes = {
            c["node_id"]: {
                "body": c["body"],
                "lastEditedAt": None,
                "author": {"login": c["user"]["login"]},
            }
            for c in comments
        }
        self.overrides = overrides
        self.asked: list[dict] = []

    def __call__(self, request: httpx.Request):
        payload = json.loads(request.content)
        self.asked.append(payload)
        node = self.nodes.get(payload["variables"]["id"])
        if node is not None:
            node = {**node, **self.overrides}
        return {"data": {"node": node}}


def serve(fake, *comments: dict, **overrides) -> GraphQL:
    fake.on("GET", COMMENTS, list(comments))
    graphql = GraphQL(*comments, **overrides)
    fake.on("POST", "/graphql", graphql)
    return graphql


def test_a_go_comment_from_an_approver_approves(cfg, fake):
    cfg = approver_cfg(cfg, "noeberdoz")
    graphql = serve(fake, gh_comment(2, f"  /Columba GO {SHA}\n"))
    approval = approval_is_current(reader(fake), cfg, job_of(50.0))
    assert approval is not None
    assert (approval.repo, approval.pr, approval.head_sha) == ("site", 7, SHA)
    assert (approval.approver, approval.comment_id) == ("NoeBerdoz", 2)
    (asked,) = graphql.asked
    assert asked["variables"] == {"id": "IC_node2"}
    assert "lastEditedAt" in asked["query"] and "IssueComment" in asked["query"]
    assert all(r.method in ("GET", "POST") for r in fake.requests)
    (listing,) = fake.calls("GET", COMMENTS)
    assert listing.url.params["per_page"] == "100"


def test_an_approval_is_read_fresh_on_every_check(cfg, fake):
    """Approved while funds are short; then edited, deleted, or unreadable."""
    cfg = approver_cfg(cfg, "NoeBerdoz")
    job = job_of(50.0)  # above the 40 USD gate
    short = position_at(cfg, "180")
    comment = gh_comment()
    serve(fake, comment)
    approval = approval_is_current(reader(fake), cfg, job)
    assert decide(job, short, cfg, approved=approval is not None).kind == (
        DecisionKind.WAIT_FUNDS
    )

    edited = GraphQL(comment, lastEditedAt="2026-11-19T09:05:00Z")
    fake.on("POST", "/graphql", edited)
    approval = approval_is_current(reader(fake), cfg, job)
    assert approval is None
    assert decide(job, short, cfg, approved=False).kind == DecisionKind.WAIT_OK

    serve(fake)  # deleted
    assert approval_is_current(reader(fake), cfg, job) is None

    fake.on("GET", COMMENTS, [comment])
    fake.on("POST", "/graphql", lambda r: {"data": {"node": None}})  # deleted since
    assert approval_is_current(reader(fake), cfg, job) is None

    fake.on("GET", COMMENTS, 500)
    assert approval_is_current(reader(fake), cfg, job) is None

    fake.on("GET", COMMENTS, [comment])
    fake.on("POST", "/graphql", 502)
    assert approval_is_current(reader(fake), cfg, job) is None

    fake.on(
        "POST",
        "/graphql",
        lambda r: {"data": None, "errors": [{"message": "Resource not accessible"}]},
    )
    assert approval_is_current(reader(fake), cfg, job) is None

    fake.on("POST", "/graphql", lambda r: httpx.Response(200, content=b"not json"))
    assert approval_is_current(reader(fake), cfg, job) is None

    def unreachable(request):
        raise httpx.ConnectError("down")

    fake.on("GET", COMMENTS, unreachable)
    assert approval_is_current(reader(fake), cfg, job) is None


@pytest.mark.parametrize(
    "comment",
    [
        gh_comment(login="mallory"),
        gh_comment(kind="Bot"),
        gh_comment(login="NoeBerdoz[bot]", kind="Bot"),
        gh_comment(body=f"/columba go {OLD_SHA}"),
        gh_comment(body=f"/columba go {SHA} please"),
        gh_comment(body=f"LGTM /columba go {SHA}"),
        gh_comment(body=f"/columba go {SHA.upper()}"),
        gh_comment(body=f"/columba go {SHA[:7]}"),
        gh_comment(body=f"/columba  go {SHA}"),
        gh_comment(body=f"/columba go\n{SHA}"),
        gh_comment(body=f"/columba go {SHA}"),
        gh_comment(body=f"/columba go {SHA}\n\nsecond line"),
    ],
    ids=[
        "another-account",
        "a-bot",
        "a-bot-named-like-the-approver",
        "an-old-head",
        "extra-text-after",
        "extra-text-before",
        "upper-case-sha",
        "short-sha",
        "two-spaces",
        "newline",
        "non-breaking-space",
        "second-line",
    ],
)
def test_only_an_exact_go_from_an_approver_counts(cfg, fake, comment):
    cfg = approver_cfg(cfg, "NoeBerdoz")
    graphql = serve(fake, comment)
    assert approval_is_current(reader(fake), cfg, job_of(50.0)) is None
    assert graphql.asked == []


def test_graphql_must_agree_with_the_listing(cfg, fake):
    cfg = approver_cfg(cfg, "NoeBerdoz")
    comment = gh_comment()
    serve(fake, comment, body="something else")
    assert approval_is_current(reader(fake), cfg, job_of(50.0)) is None
    serve(fake, comment, author={"login": "mallory"})
    assert approval_is_current(reader(fake), cfg, job_of(50.0)) is None
    serve(fake, comment, author=None)
    assert approval_is_current(reader(fake), cfg, job_of(50.0)) is None
    graphql = GraphQL(comment)
    del graphql.nodes[comment["node_id"]]["lastEditedAt"]
    fake.on("POST", "/graphql", graphql)
    assert approval_is_current(reader(fake), cfg, job_of(50.0)) is None


def test_nobody_approves_without_configured_approvers(cfg, fake):
    serve(fake, gh_comment())
    assert approval_is_current(reader(fake), cfg, job_of(50.0)) is None


def test_an_edited_go_does_not_hide_a_later_clean_one(cfg, fake):
    cfg = approver_cfg(cfg, "NoeBerdoz")
    first, second = gh_comment(1), gh_comment(5)
    fake.on("GET", COMMENTS, [first, second])
    graphql = GraphQL(first, second)
    graphql.nodes[first["node_id"]]["lastEditedAt"] = "2026-11-19T09:01:00Z"
    fake.on("POST", "/graphql", graphql)
    approval = approval_is_current(reader(fake), cfg, job_of(50.0))
    assert approval is not None and approval.comment_id == 5


def test_an_approval_on_a_later_page_is_found(cfg, fake):
    cfg = approver_cfg(cfg, "NoeBerdoz")
    later = gh_comment(150)
    page_one = [gh_comment(n, body="thanks") for n in range(1, 101)]

    def listing(request):
        if request.url.params.get("page") == "2":
            return [later]
        link = f'<https://api.github.com{COMMENTS}?per_page=100&page=2>; rel="next"'
        return httpx.Response(200, json=page_one, headers={"link": link})

    fake.on("GET", COMMENTS, listing)
    fake.on("POST", "/graphql", GraphQL(later))
    approval = approval_is_current(reader(fake), cfg, job_of(50.0))
    assert approval is not None and approval.comment_id == 150


def test_an_error_body_of_any_shape_is_unreadable_not_a_crash(cfg, fake):
    """Gate r1: a GraphQL 502 with a JSON array raised AttributeError."""
    cfg = approver_cfg(cfg, "NoeBerdoz")
    fake.on("GET", COMMENTS, [gh_comment()])
    fake.on("POST", "/graphql", lambda r: httpx.Response(502, json=["oops"]))
    assert approval_is_current(reader(fake), cfg, job_of(50.0)) is None
    fake.on("GET", COMMENTS, lambda r: httpx.Response(200, json={"not": "a list"}))
    assert approval_is_current(reader(fake), cfg, job_of(50.0)) is None


def test_comment_bodies_never_reach_the_logs(cfg, fake, caplog):
    cfg = approver_cfg(cfg, "NoeBerdoz")
    caplog.set_level(logging.DEBUG)
    comment = gh_comment(body=f"/columba go {SHA}")
    serve(fake, comment, body="SENTINEL-body-7f3a")
    approval_is_current(reader(fake), cfg, job_of(50.0))
    fake.on("POST", "/graphql", 502)
    approval_is_current(reader(fake), cfg, job_of(50.0))
    assert "SENTINEL" not in caplog.text
    assert "/columba go" not in caplog.text


def test_record_approval_keeps_the_callers_transaction(cfg, state):
    """Gate r1: it committed the claim transaction it was called in."""
    job = add_job(state)
    approval = money.Approval("site", 7, SHA, "NoeBerdoz", 3, "2026-11-19T09:00:00Z")
    state.db.execute("BEGIN IMMEDIATE")
    state.db.execute("UPDATE jobs SET state = 'running' WHERE id = ?", (job.id,))
    assert record_approval(state, approval) is True
    assert state.db.in_transaction
    state.db.rollback()
    fresh = State(cfg.db_path)
    assert load_job(fresh, job.id).state == JobState.QUEUED
    assert fresh.db.execute("SELECT COUNT(*) FROM approvals").fetchone()[0] == 0
    # committed by the caller, both land
    state.db.execute("BEGIN IMMEDIATE")
    state.db.execute("UPDATE jobs SET state = 'running' WHERE id = ?", (job.id,))
    record_approval(state, approval)
    state.db.commit()
    assert load_job(fresh, job.id).state == JobState.RUNNING
    assert fresh.db.execute("SELECT COUNT(*) FROM approvals").fetchone()[0] == 1


def test_record_approval_stores_one_audit_row(cfg, fake, state):
    cfg = approver_cfg(cfg, "NoeBerdoz")
    serve(fake, gh_comment(3))
    approval = approval_is_current(reader(fake), cfg, job_of(50.0))
    assert record_approval(state, approval) is True
    assert record_approval(state, approval) is False
    rows = [dict(r) for r in state.db.execute("SELECT * FROM approvals")]
    assert rows == [
        {
            "repo": "site",
            "pr": 7,
            "head_sha": SHA,
            "approver": "NoeBerdoz",
            "comment_id": 3,
            "approved_at": "2026-11-19T09:00:00Z",
        }
    ]


# --- AC4: the 75% alert ------------------------------------------------------


def spend(state: State, when: datetime, cost: float, review: str = "r1") -> None:
    settled(Ledger(state, clock=at(when)), review, cost)


def alert_rows(state: State) -> list[tuple]:
    return [
        tuple(r)
        for r in state.db.execute(
            "SELECT kind, period, state, issue_number FROM alerts ORDER BY kind, period"
        )
    ]


def alert_file(cfg, period: str) -> Path:
    return cfg.state_dir / "alerts" / f"{period}-spend.md"


def test_two_crossings_in_one_month_raise_one_alert(cfg, state):
    sink = LocalAlertSink(cfg, state)
    spend(state, NOW, 149.0)
    assert spend_alert(state, cfg, now=NOW, sink=sink) == []
    assert not alert_file(cfg, "2026-11").exists()
    spend(state, NOW, 1.0, review="r2")  # 150: 75% of 200
    assert spend_alert(state, cfg, now=NOW, sink=sink) == [
        ("2026-11", AlertOutcome.RAISED)
    ]
    text = alert_file(cfg, "2026-11").read_text()
    spend(state, NOW, 20.0)
    assert spend_alert(state, cfg, now=NOW, sink=sink) == []
    assert alert_file(cfg, "2026-11").read_text() == text
    assert alert_rows(state) == [("spend-local", "2026-11", "done", None)]


def test_the_alert_text(cfg, state):
    book = Ledger(state, clock=at(NOW))
    settled(book, "r1", 140.0)
    book.start_call("r2", MESSAGES)
    book.recover_pending()  # incomplete, reserved 0
    call = pending(book, "r3", 12.5)
    book.settle(
        call,
        state="incomplete",
        http_status=None,
        model=None,
        request_id=None,
        usage=Usage(),
        cost_usd=0,
    )
    spend_alert(state, cfg, now=NOW, sink=LocalAlertSink(cfg, state))
    text = alert_file(cfg, "2026-11").read_text()
    title, _, body = text.partition("\n\n")
    assert title == "# Columba spend reached 75% of the monthly cap (2026-11)"
    assert "200.00" in body and "140.00" in body and "12.50" in body
    assert "3 reviews" in body
    assert body.rstrip("\n").endswith("<!-- columba:alert spend 2026-11 -->")
    for private in ("r1", "r3", "claude", "sonnet", "127.0.0.1", "localhost"):
        assert private not in text


def test_the_next_month_gets_a_new_alert(cfg, state):
    sink = LocalAlertSink(cfg, state)
    spend(state, NOW, 160.0)
    spend_alert(state, cfg, now=NOW, sink=sink)
    december = datetime(2026, 12, 20, tzinfo=UTC)
    assert spend_alert(state, cfg, now=december, sink=sink) == []
    spend(state, december, 151.0)
    assert spend_alert(state, cfg, now=december, sink=sink) == [
        ("2026-12", AlertOutcome.RAISED)
    ]
    assert alert_rows(state) == [
        ("spend-local", "2026-11", "done", None),
        ("spend-local", "2026-12", "done", None),
    ]
    assert alert_file(cfg, "2026-12").is_file()


def test_a_crossing_at_23_59_seen_at_00_01(cfg, state):
    spend(state, datetime(2026, 11, 30, 23, 59, tzinfo=UTC), 150.0)
    seen = datetime(2026, 12, 1, 0, 1, tzinfo=UTC)
    assert spend_alert(state, cfg, now=seen, sink=LocalAlertSink(cfg, state)) == [
        ("2026-11", AlertOutcome.RAISED)
    ]
    assert alert_file(cfg, "2026-11").is_file()


def test_the_ratio_comes_from_the_config(cfg, state):
    cfg = with_spend(cfg, alert_ratio=0.5)
    spend(state, NOW, 100.0)
    spend_alert(state, cfg, now=NOW, sink=LocalAlertSink(cfg, state))
    assert "reached 50% of" in alert_file(cfg, "2026-11").read_text()


@pytest.mark.parametrize("mode", ["dry-run", "replay"])
def test_only_live_mode_alerts_on_github(cfg, state, mode):
    """Story 8.5 D4, FR37: an app that fails any use."""
    assert isinstance(
        money.alert_sink(replace(cfg, mode="live"), state, MagicMock()), IssueAlertSink
    )
    cfg = replace(cfg, mode=mode)
    sink = money.alert_sink(cfg, state, None)
    assert isinstance(sink, LocalAlertSink)
    spend(state, NOW, 150.0)
    assert spend_alert(state, cfg, now=NOW, sink=sink) == [
        ("2026-11", AlertOutcome.RAISED)
    ]


# the issue sink, for go-live; tested with a fake GitHub only

ISSUES = "/repos/acme/columba/issues"
BOT = "columba-test[bot]"


class Issues:
    """The alerts repo's issues, as GitHub lists them (PRs included)."""

    def __init__(self, fake, *existing: dict, page_size: int = 100):
        self.items = list(existing)
        self.page_size = page_size
        self.fake = fake
        self.on_post = None
        self.post_status: int | None = None
        fake.on("GET", ISSUES, self.list)
        fake.on("POST", ISSUES, self.create)

    def list(self, request: httpx.Request):
        wanted = request.url.params["state"]
        assert wanted in ("all", "open")
        items = [i for i in self.items if wanted == "all" or i["state"] == "open"]
        page = int(request.url.params.get("page", "1"))
        start = (page - 1) * self.page_size
        chunk = items[start : start + self.page_size]
        headers = {}
        if start + self.page_size < len(items):
            headers["link"] = (
                f"<https://api.github.com{ISSUES}?state={wanted}&page={page + 1}>;"
                ' rel="next"'
            )
        return httpx.Response(200, json=chunk, headers=headers)

    def create(self, request: httpx.Request):
        if self.on_post is not None:
            self.on_post()
        if self.post_status is not None:
            return httpx.Response(self.post_status, json={"message": "nope"})
        payload = json.loads(request.content)
        issue = issue_of(100 + len(self.items), payload["body"], title=payload["title"])
        self.items.append(issue)
        self.fake.on("GET", f"{ISSUES}/{issue['number']}", lambda r: issue)
        return httpx.Response(201, json=issue)


def issue_of(number: int, body: str, *, login: str = BOT, **extra) -> dict:
    return {
        "number": number,
        "state": "open",
        "body": body,
        "user": {"login": login, "type": "Bot" if login.endswith("[bot]") else "User"},
        **extra,
    }


def issue_sink(cfg, state, fake) -> IssueAlertSink:
    client = GitHub(fake.http(), lambda: "tok", sleep=lambda s: None)
    return IssueAlertSink(cfg, state, client, bot_login=BOT)


MARKER = "<!-- columba:alert spend 2026-11 -->"


def test_the_issue_sink_creates_once_with_a_pending_row_first(cfg, state, fake):
    issues = Issues(fake)
    seen_rows = []
    issues.on_post = lambda: seen_rows.append(alert_rows(State(cfg.db_path)))
    sink = issue_sink(cfg, state, fake)
    spend(state, NOW, 150.0)
    assert spend_alert(state, cfg, now=NOW, sink=sink) == [
        ("2026-11", AlertOutcome.RAISED)
    ]
    assert seen_rows == [[("spend", "2026-11", "pending", None)]]
    assert alert_rows(state) == [("spend", "2026-11", "done", 100)]
    (post,) = fake.calls("POST", ISSUES)
    payload = json.loads(post.content)
    assert payload["title"] == "Columba spend reached 75% of the monthly cap (2026-11)"
    assert payload["body"].endswith(MARKER)
    assert spend_alert(state, cfg, now=NOW, sink=sink) == []
    assert len(fake.calls("POST", ISSUES)) == 1


def test_the_issue_sink_reconciles_before_any_create(cfg, state, fake):
    lookalikes = [
        issue_of(1, f"text\n{MARKER}", pull_request={"url": "x"}),  # a PR
        issue_of(2, f"text\n{MARKER}", login="mallory"),  # someone else
        issue_of(3, f"text\n{MARKER.replace('2026-11', '2026-10')}"),
        issue_of(4, f"text {MARKER}"),  # not the exact marker line
    ]
    filler = [issue_of(n, "other") for n in range(5, 7)]
    ours = issue_of(9, f"text\n{MARKER}\n", state="closed")
    Issues(fake, *lookalikes, *filler, ours, page_size=3)
    sink = issue_sink(cfg, state, fake)
    spend(state, NOW, 150.0)
    assert spend_alert(state, cfg, now=NOW, sink=sink) == [
        ("2026-11", AlertOutcome.ALREADY)
    ]
    assert fake.calls("POST", ISSUES) == []
    assert alert_rows(state) == [("spend", "2026-11", "done", 9)]
    assert len(fake.calls("GET", ISSUES)) == 3  # all pages


def test_an_ambiguous_create_stays_pending_for_a_human(cfg, state, fake, caplog):
    issues = Issues(fake)
    issues.post_status = 502
    sink = issue_sink(cfg, state, fake)
    spend(state, NOW, 150.0)
    assert spend_alert(state, cfg, now=NOW, sink=sink) == [
        ("2026-11", AlertOutcome.PENDING)
    ]
    issues.post_status = None
    for _ in range(2):
        assert spend_alert(state, cfg, now=NOW, sink=sink) == [
            ("2026-11", AlertOutcome.PENDING)
        ]
    assert len(fake.calls("POST", ISSUES)) == 1
    assert alert_rows(state) == [("spend", "2026-11", "pending", None)]
    assert "human" in caplog.text
    # the issue shows up after all: reconciled, still one issue
    issues.items.append(issue_of(55, f"late\n{MARKER}"))
    assert spend_alert(state, cfg, now=NOW, sink=sink) == [
        ("2026-11", AlertOutcome.ALREADY)
    ]
    assert alert_rows(state) == [("spend", "2026-11", "done", 55)]


def test_a_refused_create_is_retried_later(cfg, state, fake):
    issues = Issues(fake)
    issues.post_status = 422
    sink = issue_sink(cfg, state, fake)
    spend(state, NOW, 150.0)
    assert spend_alert(state, cfg, now=NOW, sink=sink) == [
        ("2026-11", AlertOutcome.FAILED)
    ]
    assert alert_rows(state) == []
    issues.post_status = None
    assert spend_alert(state, cfg, now=NOW, sink=sink) == [
        ("2026-11", AlertOutcome.RAISED)
    ]


def test_an_unreadable_listing_creates_nothing(cfg, state, fake):
    Issues(fake)
    fake.on("GET", ISSUES, 500)
    sink = issue_sink(cfg, state, fake)
    spend(state, NOW, 150.0)
    assert spend_alert(state, cfg, now=NOW, sink=sink) == [
        ("2026-11", AlertOutcome.FAILED)
    ]
    assert fake.calls("POST", ISSUES) == []
    assert alert_rows(state) == []


def test_an_issue_listing_that_is_not_a_list_creates_nothing(cfg, state, fake):
    """Gate r1: an object page was read as no issues, and a create followed."""
    Issues(fake)
    fake.on("GET", ISSUES, {"message": "an object, not a list"})
    spend(state, NOW, 150.0)
    assert spend_alert(state, cfg, now=NOW, sink=issue_sink(cfg, state, fake)) == [
        ("2026-11", AlertOutcome.FAILED)
    ]
    assert fake.calls("POST", ISSUES) == []
    assert alert_rows(state) == []


def test_our_marked_issue_without_a_number_is_ambiguous(cfg, state, fake):
    """Gate r2: it was ignored, and a duplicate create followed."""
    numberless = issue_of(1, f"text\n{MARKER}")
    del numberless["number"]
    Issues(fake, numberless)
    spend(state, NOW, 150.0)
    assert spend_alert(state, cfg, now=NOW, sink=issue_sink(cfg, state, fake)) == [
        ("2026-11", AlertOutcome.PENDING)
    ]
    assert fake.calls("POST", ISSUES) == []
    assert alert_rows(state) == [("spend", "2026-11", "pending", None)]


def test_two_ambiguous_issues_stay_pending(cfg, state, fake):
    Issues(fake, issue_of(1, f"a\n{MARKER}"), issue_of(2, f"b\n{MARKER}"))
    sink = issue_sink(cfg, state, fake)
    spend(state, NOW, 150.0)
    assert spend_alert(state, cfg, now=NOW, sink=sink) == [
        ("2026-11", AlertOutcome.PENDING)
    ]
    assert alert_rows(state) == [("spend", "2026-11", "pending", None)]
    assert fake.calls("POST", ISSUES) == []


def test_issue_deliveries_are_serialized(cfg, state, fake):
    issues = Issues(fake)
    entered = threading.Event()

    def slow_post():
        entered.set()
        time.sleep(0.2)

    issues.on_post = slow_post
    spend(state, NOW, 150.0)
    results = []

    def deliver():
        own = State(cfg.db_path)
        results.extend(spend_alert(own, cfg, now=NOW, sink=issue_sink(cfg, own, fake)))

    threads = [threading.Thread(target=deliver) for _ in range(2)]
    threads[0].start()
    entered.wait(5)
    threads[1].start()
    for thread in threads:
        thread.join(10)
    assert len(fake.calls("POST", ISSUES)) == 1
    assert sorted(results) == [
        ("2026-11", AlertOutcome.ALREADY),
        ("2026-11", AlertOutcome.RAISED),
    ]


def test_a_local_alert_never_suppresses_a_real_issue(cfg, state, fake):
    Issues(fake)
    spend(state, NOW, 150.0)
    spend_alert(state, cfg, now=NOW, sink=LocalAlertSink(cfg, state))
    assert spend_alert(state, cfg, now=NOW, sink=issue_sink(cfg, state, fake)) == [
        ("2026-11", AlertOutcome.RAISED)
    ]
    assert alert_rows(state) == [
        ("spend", "2026-11", "done", 100),
        ("spend-local", "2026-11", "done", None),
    ]


# --- AC5: why a review paused ------------------------------------------------


def test_pause_reason_tells_funds_from_runaway(cfg):
    assert pause_reason(job_of(0.5, budget_usd=1.5), cfg) == PauseReason.RUNAWAY
    assert pause_reason(job_of(0.5, budget_usd=1.49), cfg) == PauseReason.FUNDS
    # the budget decide() grants, round trip through SQLite REAL included
    for exposure, estimates, expected in (
        ("0", (0.502, 0.333, 0.0, 10.0), PauseReason.RUNAWAY),
        ("189", (0.502, 0.4), PauseReason.FUNDS),  # room 1: limited to 0.99
    ):
        for estimate in estimates:
            granted = decide(
                job_of(estimate), position_at(cfg, exposure), cfg, approved=True
            ).budget_usd
            stored = float(round(granted, 6))
            job = job_of(estimate, budget_usd=stored)
            assert pause_reason(job, cfg) == expected, (exposure, estimate)
    # 2.5 x 0.33 = 0.825 is granted as 0.82: still the full runaway budget
    cfg = with_spend(cfg, runaway_factor=2.5)
    granted = decide(job_of(0.33), position_at(cfg, "0"), cfg, approved=True)
    assert granted.budget_usd == D("0.82")
    job = job_of(0.33, budget_usd=float(granted.budget_usd))
    assert pause_reason(job, cfg) == PauseReason.RUNAWAY


# --- AC7: columba money ------------------------------------------------------


def config_file(tmp_path: Path, cfg) -> Path:
    raw = yaml.safe_load(Path("config/columba.yaml").read_text())
    raw["state_dir"] = str(cfg.state_dir)
    raw["spend"]["monthly_cap_usd"] = 200  # the figures below assume this cap
    path = tmp_path / "columba.yaml"
    path.write_text(yaml.safe_dump(raw))
    return path


def digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def test_cli_money_shows_the_month_and_the_jobs(tmp_path, cfg, state, capsys):
    from columba import cli

    path = config_file(tmp_path, cfg)
    now = datetime.now(UTC)
    book = Ledger(state)
    settled(book, "r0", 12.0)
    settled(book, "r1", 0.5)
    pending(book, "r1", 0.75)
    add_job(state, job_state="running", budget=3.0, review_id="r1", pr=1)
    add_job(state, estimate=0.5, pr=2, sha="2" * 40)
    add_job(state, estimate=45.0, pr=3, sha="3" * 40, job_state="waiting_ok")
    add_job(state, job_state="done", pr=4, sha="4" * 40)
    TokenStore(state).issue("r1", budget_usd=3.0, ttl_seconds=60)
    state.db.close()
    before = digest(cfg.db_path)

    assert cli.main(["--config", str(path), "money"]) == 0
    out = capsys.readouterr().out
    assert now.strftime("%Y-%m") in out
    assert "200.00" in out  # cap
    assert "12.50" in out  # settled
    assert "0.75" in out  # pending
    assert "1.75" in out  # running grant: 3 - 0.75 - 0.50 committed
    # room: 190 - 12.50 - 0.75 - 1.75
    assert "175.00" in out
    assert "not raised" in out
    lines = out.splitlines()
    by_pr = {pr: next(line for line in lines if f"#{pr} " in line) for pr in (1, 2, 3)}
    assert "running" in by_pr[1]
    assert "ADMIT" in by_pr[2] and "1.50" in by_pr[2]
    assert "WAIT_OK" in by_pr[3] and "not checked" in by_pr[3]
    assert not any("#4 " in line for line in lines)

    assert digest(cfg.db_path) == before
    assert not (cfg.state_dir / "alerts").exists()


def test_cli_money_reports_a_raised_alert_and_writes_nothing(
    tmp_path, cfg, state, capsys
):
    from columba import cli

    path = config_file(tmp_path, cfg)
    now = datetime.now(UTC)
    spend(state, now, 160.0)
    state.db.close()
    before = digest(cfg.db_path)
    assert cli.main(["--config", str(path), "money"]) == 0
    out = capsys.readouterr().out
    assert "reached" in out and "not raised" in out
    assert digest(cfg.db_path) == before
    assert not (cfg.state_dir / "alerts").exists()

    own = State(cfg.db_path)
    spend_alert(own, cfg, now=now, sink=LocalAlertSink(cfg, own))
    own.db.close()
    assert cli.main(["--config", str(path), "money"]) == 0
    assert "raised" in capsys.readouterr().out.replace("not raised", "")


def test_the_report_reads_one_snapshot(cfg, state, monkeypatch):
    """Gate r1: a claim between the report's reads showed 0 in grants, a
    running 180 budget, and ADMIT for 15 with 10 left."""
    big = add_job(state, estimate=60.0, pr=1)
    add_job(state, estimate=15.0, pr=2, sha="2" * 40)
    original = money._alert_state
    claims = []

    def claim_meanwhile(conn, cfg, now):
        other = State(cfg.db_path)
        other.db.execute("PRAGMA busy_timeout = 100")
        try:
            with other.db:
                other.db.execute(
                    "UPDATE jobs SET state = 'running', review_id = 'r-big',"
                    " budget_usd = 180 WHERE id = ?",
                    (big.id,),
                )
            claims.append("committed")
        except sqlite3.OperationalError:
            claims.append("blocked")
        return original(conn, cfg, now)

    monkeypatch.setattr(money, "_alert_state", claim_meanwhile)
    lines = money.describe(state.db, cfg, NOW)
    grants = next(line for line in lines if "running grants" in line)
    small = next(line for line in lines if "#2 " in line)
    if any("#1 " in line and "running" in line for line in lines):
        assert "180.00" in grants and "WAIT_FUNDS" in small
    else:
        assert "0.00" in grants and "ADMIT" in small
    assert claims == ["blocked"]
    assert not state.db.in_transaction


def test_cli_money_without_state_creates_nothing(tmp_path, cfg, capsys):
    from columba import cli

    path = config_file(tmp_path, cfg)
    assert cli.main(["--config", str(path), "money"]) == 0
    out = capsys.readouterr().out
    assert "190.00" in out
    assert not cfg.db_path.exists()


def test_month_bounds_roll_over_the_year():
    # a month's end is the first of the next month, December included
    assert money.month_bounds(datetime(2026, 12, 31, 23, 59, tzinfo=UTC)) == (
        "2026-12-01T00:00:00+00:00",
        "2027-01-01T00:00:00+00:00",
    )
    assert money.month_bounds(
        datetime(2026, 3, 1, 0, 30, tzinfo=UTC) - timedelta(hours=1)
    ) == ("2026-02-01T00:00:00+00:00", "2026-03-01T00:00:00+00:00")


def test_the_issue_sink_uses_the_alerts_token_and_the_apps_login(
    cfg, state, fake, rsa_key
):
    from columba.controller.github import GitHubApp, role_scopes

    def mint(request):
        scope = json.loads(request.content)
        alerts = scope == role_scopes(cfg)[money.Role.ALERTS]
        return {
            "token": "alerts-token" if alerts else "other-token",
            "expires_at": "2099-01-01T00:00:00Z",
        }

    fake.on("GET", "/app", {"id": 42, "slug": "columba-test"})
    fake.on("GET", "/orgs/acme/installation", {"id": 7})
    fake.on("POST", "/app/installations/7/access_tokens", mint)
    Issues(fake, issue_of(3, f"x\n{MARKER}", login="columba-other[bot]"))
    app = GitHubApp(
        app_id=42,
        org="acme",
        private_key=rsa_key[1],
        scopes=role_scopes(cfg),
        http=fake.http(),
        sleep=lambda s: None,
    )
    sink = IssueAlertSink.from_app(cfg, state, app)
    spend(state, NOW, 150.0)
    assert spend_alert(state, cfg, now=NOW, sink=sink) == [
        ("2026-11", AlertOutcome.RAISED)
    ]
    issue_requests = fake.calls("GET", ISSUES) + fake.calls("POST", ISSUES)
    assert len(issue_requests) == 2
    assert {r.headers["authorization"] for r in issue_requests} == {
        "Bearer alerts-token"
    }
    # the same marker by another App's bot did not count; ours does now
    assert alert_rows(state) == [("spend", "2026-11", "done", 101)]
    assert spend_alert(state, cfg, now=NOW, sink=sink) == []


def test_float_noise_in_an_estimate_does_not_cost_a_cent(cfg):
    noisy = 0.5 + 0.002 * 5 + 1e-16  # 0.5100000000000001
    assert noisy != 0.51
    decision = decide(job_of(noisy), position_at(cfg, "0"), cfg, approved=False)
    assert decision.budget_usd == D("1.53")
    assert pause_reason(job_of(noisy, budget_usd=1.53), cfg) == PauseReason.RUNAWAY


# --- story 7.6 D11: a fresh review of an unfinished head ----------------------

PUBLISHED_AT = "2026-11-19T09:30:00+00:00"  # the unfinished review's post


def later_comment(number: int, created_at: str = "2026-11-19T10:00:00Z") -> dict:
    return {**gh_comment(number), "created_at": created_at}


def test_a_rerun_command_counts_only_after_the_unfinished_publication(cfg, fake, state):
    cfg = approver_cfg(cfg, "NoeBerdoz")
    job = add_job(state, job_state="done")
    original = gh_comment(3)  # 09:00, before the publication
    record_approval(
        state, money.Approval("site", 7, SHA, "NoeBerdoz", 3, original["created_at"])
    )
    serve(fake, original)
    assert (
        money.rerun_command(reader(fake), cfg, state, job, published_at=PUBLISHED_AT)
        is None
    )
    # the original approval never counts, even dated after the publication
    serve(fake, later_comment(3))
    assert (
        money.rerun_command(reader(fake), cfg, state, job, published_at=PUBLISHED_AT)
        is None
    )
    serve(fake, original, later_comment(9), later_comment(8))
    command = money.rerun_command(
        reader(fake), cfg, state, job, published_at=PUBLISHED_AT
    )
    assert command is not None and command.comment_id == 8  # the oldest new one


def test_a_consumed_or_foreign_rerun_command_does_not_count(cfg, fake, state):
    cfg = approver_cfg(cfg, "NoeBerdoz")
    add_job(state, job_state="done")
    with state.db:
        state.db.execute("UPDATE jobs SET reruns = 1, rerun_comment_id = 8")
    job = load_job(state, 1)
    assert job is not None and (job.reruns, job.rerun_comment_id) == (1, 8)
    serve(
        fake,
        later_comment(8),  # already consumed
        {**later_comment(10), "user": {"login": "mallory", "type": "User"}},
        {**later_comment(11), "body": f"/columba go {OLD_SHA}"},
    )
    assert (
        money.rerun_command(reader(fake), cfg, state, job, published_at=PUBLISHED_AT)
        is None
    )
    serve(fake, later_comment(12))
    edited = GraphQL(later_comment(12), lastEditedAt="2026-11-19T10:05:00Z")
    fake.on("POST", "/graphql", edited)
    assert (
        money.rerun_command(reader(fake), cfg, state, job, published_at=PUBLISHED_AT)
        is None
    )
