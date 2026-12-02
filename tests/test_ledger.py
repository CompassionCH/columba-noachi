"""Story 1.4a: token store, call rows, pricing and month totals."""

from __future__ import annotations

import hashlib
import logging
import math
from datetime import UTC, datetime
from decimal import Decimal

import pytest

from columba import config
from columba.controller import ledger
from columba.controller.ledger import Ledger, TokenStore, Usage, cost_usd
from columba.controller.state import State

M = 1_000_000


class Clock:
    def __init__(self, start: float = 1_800_000_000.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def state():
    return State(":memory:")


@pytest.fixture
def prices():
    """The price table of config/columba.yaml, so tests follow the real config."""
    return config.load("config/columba.yaml").prices


# --- AC1: token store --------------------------------------------------------


def test_issue_stores_only_the_hash_and_lookup_finds_it(state):
    tokens = TokenStore(state)
    token = tokens.issue("r1", budget_usd=2.0, ttl_seconds=3600)
    assert len(token) >= 43
    row = state.db.execute("SELECT * FROM proxy_tokens").fetchone()
    assert row["token_hash"] == hashlib.sha256(token.encode()).hexdigest()
    assert token not in tuple(str(v) for v in tuple(row))
    info = tokens.lookup(token)
    assert info is not None
    assert (info.review_id, info.budget_usd) == ("r1", 2.0)


def test_unknown_token_is_refused(state):
    tokens = TokenStore(state)
    tokens.issue("r1", budget_usd=2.0, ttl_seconds=3600)
    assert tokens.lookup("not-a-token") is None
    assert tokens.lookup("") is None


def test_revoked_token_is_refused_and_other_reviews_keep_working(state):
    tokens = TokenStore(state)
    t1 = tokens.issue("r1", budget_usd=2.0, ttl_seconds=3600)
    t2 = tokens.issue("r2", budget_usd=2.0, ttl_seconds=3600)
    tokens.revoke("r1")
    assert tokens.lookup(t1) is None
    assert tokens.lookup(t2) is not None


def test_expired_token_is_refused(state):
    clock = Clock()
    tokens = TokenStore(state, clock=clock)
    token = tokens.issue("r1", budget_usd=2.0, ttl_seconds=60)
    clock.now += 59
    assert tokens.lookup(token) is not None
    clock.now += 1
    assert tokens.lookup(token) is None


def test_issuing_again_replaces_the_old_token(state):
    tokens = TokenStore(state)
    old = tokens.issue("r1", budget_usd=2.0, ttl_seconds=3600)
    tokens.revoke("r1")
    new = tokens.issue("r1", budget_usd=3.0, ttl_seconds=3600)
    assert tokens.lookup(old) is None
    info = tokens.lookup(new)
    assert info is not None and info.budget_usd == 3.0
    assert tokens.budget_usd("r1") == 3.0


def test_exhausted_is_a_latch_stamped_once(state):
    """Story 1.5 AC5: the runaway latch outlives revocation and restarts."""
    clock = Clock()
    tokens = TokenStore(state, clock=clock)
    tokens.issue("r1", budget_usd=1.0, ttl_seconds=60)
    assert tokens.exhausted("r1") is False
    assert tokens.exhausted("unknown") is False
    assert tokens.mark_exhausted("unknown") is False
    assert tokens.mark_exhausted("r1") is True
    stamp = state.db.execute("SELECT exhausted_at FROM proxy_tokens").fetchone()[0]
    assert stamp is not None
    clock.now += 10
    assert tokens.mark_exhausted("r1") is False
    tokens.revoke("r1")
    clock.now += 3600
    again = state.db.execute("SELECT exhausted_at FROM proxy_tokens").fetchone()[0]
    assert again == stamp
    assert TokenStore(state).exhausted("r1") is True


@pytest.mark.parametrize("budget", [0, -1, math.inf, math.nan, True, "2"])
def test_issue_refuses_a_budget_that_is_not_finite_positive(state, budget):
    with pytest.raises(ValueError):
        TokenStore(state).issue("r1", budget_usd=budget, ttl_seconds=60)


def test_issue_refuses_a_non_positive_ttl(state):
    with pytest.raises(ValueError):
        TokenStore(state).issue("r1", budget_usd=1.0, ttl_seconds=0)


# --- story 3.2 D3: a resume's fresh credential -------------------------------


@pytest.mark.parametrize("latched", [False, True])
def test_rotation_keeps_the_ceiling_spent_amount_and_latch(state, latched):
    clock = Clock()
    tokens = TokenStore(state, clock=clock)
    old = tokens.issue("r1", budget_usd=6.0, ttl_seconds=60)
    book = Ledger(state, clock=clock)
    _settle(book, book.start_call("r1", "/v1/messages"))
    if latched:
        tokens.mark_exhausted("r1")
    latch = state.db.execute("SELECT exhausted_at FROM proxy_tokens").fetchone()[0]
    tokens.revoke("r1")  # recovery revoked it; only its hash was stored
    clock.now += 600
    new = tokens.rotate("r1", ttl_seconds=3600)
    assert new != old and tokens.lookup(old) is None
    info = tokens.lookup(new)
    assert info is not None and info.budget_usd == 6.0
    row = state.db.execute(
        "SELECT budget_usd, exhausted_at, revoked_at FROM proxy_tokens"
    ).fetchone()
    assert tuple(row) == (6.0, latch, None)
    assert tokens.exhausted("r1") is latched
    assert state.db.execute("SELECT count(*) FROM calls").fetchone()[0] == 1
    assert (
        hashlib.sha256(new.encode()).hexdigest()
        == state.db.execute("SELECT token_hash FROM proxy_tokens").fetchone()[0]
    )


def test_rotation_needs_the_reviews_row(state):
    with pytest.raises(KeyError):
        TokenStore(state).rotate("unknown", ttl_seconds=60)
    TokenStore(state).issue("r1", budget_usd=1.0, ttl_seconds=60)
    with pytest.raises(ValueError):
        TokenStore(state).rotate("r1", ttl_seconds=0)


# --- AC7: pricing ------------------------------------------------------------


def test_basic_cost_with_web_search(prices):
    usage = {
        "input_tokens": 1000,
        "output_tokens": 500,
        "cache_read_input_tokens": 2000,
        "cache_creation_input_tokens": 0,
        "server_tool_use": {"web_search_requests": 3},
    }
    expected = (1000 * 2 + 500 * 10 + 2000 * 0.10) / M + 3 * 10 / 1000
    assert float(cost_usd("claude-sonnet-5-5", usage, prices)) == pytest.approx(
        float(expected)
    )


def test_cache_write_split_5m_and_1h(prices):
    usage = {
        "input_tokens": 0,
        "output_tokens": 0,
        "cache_creation_input_tokens": 3000,
        "cache_creation": {
            "ephemeral_5m_input_tokens": 1000,
            "ephemeral_1h_input_tokens": 2000,
        },
    }
    expected = (1000 * 2.50 + 2000 * 4) / M
    assert float(cost_usd("claude-sonnet-5-5", usage, prices)) == pytest.approx(
        float(expected)
    )


def test_cache_writes_without_split_count_as_5m(prices):
    usage = {"cache_creation_input_tokens": 3000}
    assert cost_usd("claude-sonnet-5-5", usage, prices) == Decimal("0.0075")


def test_long_context_boundary_prices_the_whole_request(prices):
    at = {
        "input_tokens": 40_000,
        "cache_creation_input_tokens": 10_000,
        "cache_read_input_tokens": 50_000,
        "output_tokens": 1000,
    }
    base = (40_000 * 0.10 + 10_000 * 0.125 + 50_000 * 0.01 + 1000 * 0.50) / M
    assert float(cost_usd("claude-haiku-5-5", at, prices)) == pytest.approx(float(base))
    above = {**at, "input_tokens": 40_001}
    tier = (40_001 * 0.50 + 10_000 * 0.625 + 50_000 * 0.05 + 1000 * 2.50) / M
    assert float(cost_usd("claude-haiku-5-5", above, prices)) == pytest.approx(
        float(tier)
    )


def test_dated_model_id_matches_its_entry(prices):
    usage = {"input_tokens": 1000, "output_tokens": 100}
    assert cost_usd("claude-haiku-4-5-20251001", usage, prices) == pytest.approx(
        cost_usd("claude-haiku-4-5", usage, prices)
    )
    # claude-fable-5-1 is its own entry, not claude-fable-5 dated
    assert (
        ledger.resolve_price("claude-fable-5-1", prices)
        is prices.models["claude-fable-5-1"]
    )
    assert (
        ledger.resolve_price("claude-fable-5-20260101", prices)
        is prices.models["claude-fable-5"]
    )
    assert ledger.resolve_price("claude-haiku-4-5-2025", prices) is None


def test_unknown_sibling_is_priced_at_the_highest_known_cost(prices, caplog):
    usage = {
        "input_tokens": 1000,
        "output_tokens": 1000,
        "cache_read_input_tokens": 10_000,
    }
    highest = max(cost_usd(m, usage, prices) for m in prices.models)
    caplog.set_level(logging.WARNING, logger="columba")
    assert float(cost_usd("claude-sonnet-5-6", usage, prices)) == pytest.approx(
        float(highest)
    )
    assert float(cost_usd("claude-sonnet-5-6", usage, prices)) == pytest.approx(
        float(highest)
    )
    warnings = [r for r in caplog.records if "claude-sonnet-5-6" in r.getMessage()]
    assert len(warnings) == 1
    # fable-5 has the most expensive cache reads: it wins here, not fable-5-1
    assert float(highest) == pytest.approx(
        float(cost_usd("claude-fable-5", usage, prices))
    )


def test_iterations_are_priced_each_at_its_own_model(prices):
    usage = {
        "input_tokens": 100,
        "output_tokens": 100,
        "server_tool_use": {"web_search_requests": 1},
        "iterations": [
            {"model": "claude-opus-5-5", "input_tokens": 1000, "output_tokens": 200},
            {"model": "claude-sonnet-5-5", "input_tokens": 3000, "output_tokens": 400},
        ],
    }
    expected = (1000 * 4 + 200 * 20) / M + (3000 * 2 + 400 * 10) / M + 1 * 10 / 1000
    assert float(cost_usd("claude-sonnet-5-5", usage, prices)) == pytest.approx(
        float(expected)
    )
    counts = Usage.from_api(usage)
    assert (counts.input_tokens, counts.output_tokens) == (4000, 600)
    assert counts.web_search_requests == 1


def test_iteration_without_model_uses_the_response_model(prices):
    usage = {"iterations": [{"input_tokens": 1000}, {"input_tokens": 2000}]}
    assert float(cost_usd("claude-opus-5-5", usage, prices)) == pytest.approx(
        float(3000 * 4 / M)
    )


@pytest.mark.parametrize(
    "usage",
    [
        {"input_tokens": "12"},
        {"input_tokens": -1},
        {"output_tokens": 1.5},
        {"cache_creation": "x", "cache_creation_input_tokens": 1},
        {"iterations": "x"},
        {"server_tool_use": {"web_search_requests": True}},
    ],
)
def test_malformed_usage_raises(prices, usage):
    with pytest.raises(ValueError):
        cost_usd("claude-sonnet-5-5", usage, prices)


# --- AC2: worst case ---------------------------------------------------------


def test_worst_case_known_model(prices):
    got = ledger.worst_case_usd(
        "claude-sonnet-5-5",
        body_bytes=10_000,
        max_tokens=2000,
        web_search_uses=0,
        prices=prices,
    )
    assert float(got) == pytest.approx(float((10_000 * 4 + 2000 * 10) / M))


def test_worst_case_bills_the_input_again_per_search(prices):
    got = ledger.worst_case_usd(
        "claude-sonnet-5-5",
        body_bytes=10_000,
        max_tokens=2000,
        web_search_uses=5,
        prices=prices,
    )
    # each round bills the body again plus up to 50,000 tokens of results
    input_tokens = 10_000 * 6 + 50_000 * 5
    assert float(got) == pytest.approx(
        float((input_tokens * 4 + 2000 * 10) / M + 5 * 10 / 1000)
    )


def test_search_results_count_toward_the_long_context_tier(prices):
    def worst(uses):
        return ledger.worst_case_usd(
            "claude-haiku-5-5",
            body_bytes=10_000,
            max_tokens=0,
            web_search_uses=uses,
            prices=prices,
        )

    # 10,000 + 50,000 stays under the 100,000 threshold; 10,000 + 100,000 not
    assert float(worst(1)) == pytest.approx(
        float((10_000 * 2 + 50_000) * 0.20 / M + 0.01)
    )
    assert float(worst(2)) == pytest.approx(
        float((10_000 * 3 + 100_000) * 1 / M + 0.02)
    )


def test_worst_case_long_context_tier_and_byte_cap(prices):
    got = ledger.worst_case_usd(
        "claude-haiku-5-5",
        body_bytes=5_000_000,
        max_tokens=1000,
        web_search_uses=0,
        prices=prices,
    )
    assert float(got) == pytest.approx(float((1_000_000 * 1 + 1000 * 2.50) / M))
    small = ledger.worst_case_usd(
        "claude-haiku-5-5-20261001",
        body_bytes=100_000,
        max_tokens=1000,
        web_search_uses=0,
        prices=prices,
    )
    assert float(small) == pytest.approx(float((100_000 * 0.20 + 1000 * 0.50) / M))


def test_worst_case_unknown_model_uses_the_highest_rates(prices):
    got = ledger.worst_case_usd(
        "gpt-oops", body_bytes=1000, max_tokens=1000, web_search_uses=0, prices=prices
    )
    assert float(got) == pytest.approx(float((1000 * 20 + 1000 * 50) / M))


# --- AC6: call rows ----------------------------------------------------------


def _settle(book: Ledger, call_id: int, **kw):
    args = {
        "state": "settled",
        "http_status": 200,
        "model": "claude-sonnet-5-5",
        "request_id": "req_1",
        "usage": Usage(input_tokens=10, output_tokens=5),
        "cost_usd": 0.01,
    }
    args.update(kw)
    return book.settle(call_id, **args)


def test_call_row_lifecycle_settles_once(state):
    book = Ledger(state)
    call = book.start_call("r1", "/v1/messages", session_id="s-1", agent_id="a_2")
    row = book.row(call)
    assert (row["state"], row["session_id"], row["agent_id"]) == (
        "pending",
        "s-1",
        "a_2",
    )
    book.reserve(call, 0.5)
    assert _settle(book, call) is True
    assert _settle(book, call, cost_usd=99.0) is False
    row = book.row(call)
    assert row["state"] == "settled"
    assert row["cost_usd"] == pytest.approx(0.01)
    assert (row["input_tokens"], row["output_tokens"]) == (10, 5)
    assert row["finished_at"] is not None


@pytest.mark.parametrize("bad", ["", "a b", "x" * 101, "é", "a/b", "a\nb"])
def test_session_and_agent_ids_are_recorded_only_when_well_formed(state, bad):
    book = Ledger(state)
    call = book.start_call("r1", "/v1/messages", session_id=bad, agent_id=bad)
    row = book.row(call)
    assert row["session_id"] is None and row["agent_id"] is None


def test_incomplete_call_keeps_its_reservation(state):
    book = Ledger(state)
    call = book.start_call("r1", "/v1/messages")
    book.reserve(call, 0.40)
    _settle(book, call, state="incomplete", cost_usd=0.01)
    assert book.row(call)["cost_usd"] == pytest.approx(0.40)
    other = book.start_call("r1", "/v1/messages")
    book.reserve(other, 0.10)
    _settle(book, other, state="incomplete", cost_usd=0.25)
    assert book.row(other)["cost_usd"] == pytest.approx(0.25)


def test_a_measured_incomplete_call_costs_what_was_measured(state):
    """Story 3.7 D3: only measured=True skips the reservation floor."""
    book = Ledger(state)
    call = book.start_call("r1", "/v1/messages")
    book.reserve(call, 3.40)
    _settle(book, call, state="incomplete", cost_usd=0.05, measured=True)
    row = book.row(call)
    assert (row["state"], row["cost_usd"]) == ("incomplete", pytest.approx(0.05))
    assert book.committed_usd("r1") == Decimal("0.05")
    unmeasured = book.start_call("r1", "/v1/messages")
    book.reserve(unmeasured, 3.40)
    _settle(book, unmeasured, state="incomplete", cost_usd=0.05)
    assert book.row(unmeasured)["cost_usd"] == pytest.approx(3.40)


def test_committed_counts_settled_incomplete_and_in_flight(state):
    book = Ledger(state)
    a = book.start_call("r1", "/v1/messages")
    book.reserve(a, 1.0)
    _settle(book, a, cost_usd=0.10)
    b = book.start_call("r1", "/v1/messages")
    book.reserve(b, 0.30)
    _settle(book, b, state="incomplete", cost_usd=0.0)
    c = book.start_call("r1", "/v1/messages")
    book.reserve(c, 0.50)
    d = book.start_call("r1", "/v1/messages")
    book.reserve(d, 0.70)
    elsewhere = book.start_call("r2", "/v1/messages")
    book.reserve(elsewhere, 5.0)
    # exact: summed as Decimal, never as floats (story 1.5)
    assert book.committed_usd("r1") == Decimal("1.60")
    assert book.committed_usd("r1", exclude_call_id=d) == Decimal("0.90")


def test_restart_turns_pending_rows_incomplete_at_their_reservation(tmp_path):
    path = tmp_path / "state.sqlite3"
    book = Ledger(State(path))
    call = book.start_call("r1", "/v1/messages")
    book.reserve(call, 0.75)
    done = book.start_call("r1", "/v1/messages")
    _settle(book, done)
    # the process dies here; a new one opens the same file
    fresh = Ledger(State(path))
    assert fresh.recover_pending() == 1
    row = fresh.row(call)
    assert (row["state"], row["cost_usd"]) == ("incomplete", pytest.approx(0.75))
    assert row["finished_at"] is not None
    assert fresh.row(done)["state"] == "settled"


def test_month_totals_split_settled_and_incomplete(state):
    clock = Clock(datetime(2026, 11, 19, 12, tzinfo=UTC).timestamp())
    book = Ledger(state, clock=clock)
    old = book.start_call("r0", "/v1/messages")
    _settle(book, old, cost_usd=9.0)
    state.db.execute(
        "UPDATE calls SET started_at = '2026-10-31T23:59:59+00:00' WHERE id = ?",
        (old,),
    )
    a = book.start_call("r1", "/v1/messages")
    _settle(book, a, cost_usd=0.10)
    b = book.start_call("r1", "/v1/messages")
    book.reserve(b, 0.40)
    _settle(book, b, state="incomplete", cost_usd=0.0)
    c = book.start_call("r2", "/v1/messages/count_tokens")
    _settle(book, c, cost_usd=0.0)
    totals = book.month_totals()
    assert totals.month == "2026-11"
    assert totals.settled_usd == pytest.approx(0.10)
    assert totals.incomplete_usd == pytest.approx(0.40)
    by_review = {r.review_id: r for r in totals.reviews}
    assert set(by_review) == {"r1", "r2"}
    assert by_review["r1"].calls == 2
    assert by_review["r1"].incomplete_usd == pytest.approx(0.40)


def test_iteration_with_a_non_string_model_uses_the_response_model(prices):
    usage = {"iterations": [{"model": 7, "input_tokens": 1000}]}
    assert float(cost_usd("claude-opus-5-5", usage, prices)) == pytest.approx(
        float(1000 * 4 / M)
    )


# --- gate review round 1 -------------------------------------------------------


@pytest.mark.parametrize(
    "model", ["claude-haiku-4-5-20251001\n", "claude-haiku-4-5-２０２５１００１"]
)
def test_a_dated_id_needs_exactly_eight_ascii_digits(prices, model):
    usage = {"input_tokens": 1000, "output_tokens": 100}
    assert ledger.resolve_price(model, prices) is None
    highest = max(cost_usd(m, usage, prices) for m in prices.models)
    assert float(cost_usd(model, usage, prices)) == pytest.approx(float(highest))


def test_expiry_keeps_sub_second_precision(state):
    clock = Clock(1_800_000_000.6)
    tokens = TokenStore(state, clock=clock)
    token = tokens.issue("r1", budget_usd=1.0, ttl_seconds=1)
    clock.now += 0.5
    assert tokens.lookup(token) is not None
    clock.now += 0.5
    assert tokens.lookup(token) is None


@pytest.mark.parametrize("big", [2**63, 2**53 + 1])
def test_counts_out_of_range_are_malformed(prices, big):
    with pytest.raises(ValueError):
        Usage.from_api({"input_tokens": big})
    clean, bad = ledger.clean_usage({"input_tokens": big, "output_tokens": 5})
    assert bad and clean == {"output_tokens": 5}


def test_an_aggregate_out_of_range_is_malformed():
    half = 2**52 + 1
    usage = {"iterations": [{"input_tokens": half}, {"input_tokens": half}]}
    with pytest.raises(ValueError):
        Usage.from_api(usage)


def test_settle_refuses_values_sqlite_cannot_hold(state):
    book = Ledger(state)
    call = book.start_call("r1", "/v1/messages")
    with pytest.raises(ValueError):
        book.settle(
            call,
            state="settled",
            http_status=200,
            model=None,
            request_id=None,
            usage=Usage(input_tokens=2**63),
            cost_usd=0.0,
        )
    with pytest.raises(ValueError):
        book.settle(
            call,
            state="settled",
            http_status=200,
            model=None,
            request_id=None,
            usage=Usage(),
            cost_usd=math.inf,
        )
    assert book.row(call)["state"] == "pending"


def test_clean_usage_keeps_valid_counters_and_flags_the_rest():
    raw = {
        "input_tokens": 10,
        "output_tokens": None,
        "cache_read_input_tokens": "7",
        "cache_creation": {"ephemeral_5m_input_tokens": 3, "ephemeral_1h": 1},
        "server_tool_use": {"web_search_requests": -1},
        "iterations": [{"model": 5, "input_tokens": 1, "output_tokens": 2}, "x"],
        "service_tier": "standard",
    }
    clean, bad = ledger.clean_usage(raw)
    assert bad
    assert clean == {
        "input_tokens": 10,
        "cache_creation": {"ephemeral_5m_input_tokens": 3},
        "server_tool_use": {},
        "iterations": [{"input_tokens": 1, "output_tokens": 2}, {}],
    }
    assert ledger.clean_usage({"input_tokens": 1, "output_tokens": 2}) == (
        {"input_tokens": 1, "output_tokens": 2},
        False,
    )
    assert ledger.clean_usage("nope") == ({}, True)


def test_merge_usage_merges_nested_objects_by_field():
    start = {
        "input_tokens": 10,
        "cache_creation": {
            "ephemeral_5m_input_tokens": 0,
            "ephemeral_1h_input_tokens": 30,
        },
    }
    update = {"output_tokens": 5, "cache_creation": {"ephemeral_5m_input_tokens": 4}}
    assert ledger.merge_usage(start, update) == {
        "input_tokens": 10,
        "output_tokens": 5,
        "cache_creation": {
            "ephemeral_5m_input_tokens": 4,
            "ephemeral_1h_input_tokens": 30,
        },
    }


@pytest.mark.parametrize(
    ("usage", "complete"),
    [
        ({"input_tokens": 1, "output_tokens": 0}, True),
        ({}, False),
        ({"output_tokens": 5}, False),
        ({"input_tokens": 5}, False),
        ({"iterations": [{"input_tokens": 1, "output_tokens": 1}]}, True),
        (
            {
                "input_tokens": 1,
                "output_tokens": 1,
                "iterations": [{"input_tokens": 1}],
            },
            False,
        ),
    ],
)
def test_has_totals_needs_input_and_output_counts(usage, complete):
    assert ledger.has_totals(usage) is complete


def test_discard_removes_a_pending_row_only(state):
    book = Ledger(state)
    pending = book.start_call("r1", "/v1/messages")
    done = book.start_call("r1", "/v1/messages")
    _settle(book, done)
    assert book.discard(pending) is True
    assert book.discard(done) is False
    ids = [r[0] for r in state.db.execute("SELECT id FROM calls")]
    assert ids == [done]


def test_merge_usage_merges_iterations_by_position_and_field():
    start = {
        "iterations": [
            {"model": "claude-opus-5-5", "input_tokens": 10_000, "output_tokens": 1},
            {"input_tokens": 7, "output_tokens": 1},
        ]
    }
    update = {"iterations": [{"output_tokens": 5}, {}, {"input_tokens": 1}]}
    assert ledger.merge_usage(start, update) == {
        "iterations": [
            {"model": "claude-opus-5-5", "input_tokens": 10_000, "output_tokens": 5},
            {"input_tokens": 7, "output_tokens": 1},
            {"input_tokens": 1},
        ]
    }


def test_clean_usage_keeps_iteration_positions():
    clean, bad = ledger.clean_usage(
        {"iterations": ["x", {"input_tokens": 1, "output_tokens": 2}]}
    )
    assert bad
    assert clean["iterations"] == [{}, {"input_tokens": 1, "output_tokens": 2}]


def test_measure_drops_only_the_out_of_range_aggregate(prices):
    half = 2**52 + 1
    usage = {
        "iterations": [
            {"input_tokens": half, "output_tokens": 2500},
            {"input_tokens": half, "output_tokens": 2500},
        ]
    }
    counts, cost, dropped = ledger.measure("claude-sonnet-5-5", usage, prices)
    assert dropped is True
    assert (counts.input_tokens, counts.output_tokens) == (0, 5000)
    assert float(cost) == pytest.approx(float(5000 * 10 / M))
    counts, cost, dropped = ledger.measure("claude-sonnet-5-5", GOOD, prices)
    assert (dropped, counts.input_tokens, counts.output_tokens) == (False, 3, 4)


GOOD = {"input_tokens": 3, "output_tokens": 4}


# --- story 1.5 gate r2: money in Decimal from the first operation -------------


def test_the_worst_case_is_exact(prices):
    """Gate r2: 98 bytes and 159 output tokens on Sonnet priced at
    0.0019820000000000003 as floats."""
    worst = ledger.worst_case_usd(
        "claude-sonnet-5-5",
        body_bytes=98,
        max_tokens=159,
        web_search_uses=0,
        prices=prices,
    )
    assert isinstance(worst, Decimal)
    assert worst == Decimal("0.001982")


def two_iterations() -> dict:
    """Sonnet 4 output tokens (0.00004) + Haiku 300 output tokens (0.00015)."""
    return {
        "iterations": [
            {"model": "claude-sonnet-5-5", "input_tokens": 0, "output_tokens": 4},
            {"model": "claude-haiku-5-5", "input_tokens": 0, "output_tokens": 300},
        ],
        "input_tokens": 0,
        "output_tokens": 0,
    }


def test_iteration_costs_sum_exactly(prices):
    """Gate r2: as floats they summed to 0.00018999999999999998."""
    _, cost, _ = ledger.measure("claude-sonnet-5-5", two_iterations(), prices)
    assert isinstance(cost, Decimal)
    assert cost == Decimal("0.00019")
    assert cost_usd("claude-sonnet-5-5", two_iterations(), prices) == cost


def test_money_becomes_real_only_at_the_sqlite_boundary(state):
    book = Ledger(state)
    call = book.start_call("r1", "/v1/messages")
    book.reserve(call, Decimal("0.0000011"))  # a reservation rounds up
    assert book.row(call)["reserved_usd"] == 0.000002
    book.settle(
        call,
        state="settled",
        http_status=200,
        model=None,
        request_id=None,
        usage=Usage(),
        cost_usd=Decimal("0.0019820000"),
    )
    assert book.row(call)["cost_usd"] == 0.001982
    assert book.committed_usd("r1") == Decimal("0.001982")
