"""Story 7.5 D5 (C12): the proxy's final reserve, against a fake upstream.

Before the final turn opens, ordinary calls never use the reserve and a
refusal never latches; after it, only calls within the final bound are
admitted, against the full budget, reserved at their counted input.
"""

from __future__ import annotations

import asyncio
import json
from decimal import Decimal

import pytest
from aiohttp import web

from columba import session
from columba.controller import proxy
from columba.controller.ledger import (
    MICRO,
    Ledger,
    TokenStore,
    Usage,
    final_bound,
    final_reserve_usd,
    worst_case_usd,
)
from columba.controller.state import State
from tests.test_proxy import (
    FINAL_DUE,
    SPENDING_LIMIT,
    Env,
    Upstream,
    chunks,
    make_cfg,
    msg,
    stream,
    until,
)

OPUS, SONNET = "claude-opus-5-5", "claude-sonnet-5-5"
MESSAGES_QS = proxy.MESSAGES + "?"
COUNTED = 15_000  # what the fake count_tokens answers (within the bound)


@pytest.fixture
async def upstream(aiohttp_server) -> Upstream:
    up = Upstream()
    server = await aiohttp_server(up.app(), access_log=None)
    up.url = str(server.make_url("")).rstrip("/")
    return up


async def start(tmp_path, upstream, aiohttp_server, aiohttp_client, **kwargs):
    cfg = make_cfg(tmp_path, upstream.url, final_reserve=True)
    state = State(cfg.db_path)
    app = proxy.create_app(cfg, state, **kwargs)
    server = await aiohttp_server(app, **proxy.SERVER_KWARGS)
    return Env(await aiohttp_client(server), state, cfg, upstream)


@pytest.fixture
async def env(tmp_path, upstream, aiohttp_server, aiohttp_client) -> Env:
    env = await start(tmp_path, upstream, aiohttp_server, aiohttp_client)
    counts: list[dict] = []

    async def respond(request, body):
        if request.path == proxy.COUNT_TOKENS:
            counts.append(body)
            return web.json_response({"input_tokens": env.counted})
        if body.get("stream"):
            return await chunks(stream())(request, body)
        return web.json_response(
            {
                "id": "msg_1",
                "type": "message",
                "role": "assistant",
                "model": body.get("model"),
                "content": [{"type": "text", "text": "ok"}],
                "stop_reason": "end_turn",
                "usage": {"input_tokens": 10, "output_tokens": 10},
            }
        )

    env.upstream.respond = respond
    env.upstream.count = None  # these tests answer and record the counts
    env.counted = COUNTED
    env.counts = counts
    return env


def reserve(env, review_id: str = "r1") -> Decimal:
    return final_reserve_usd(env.state.db, review_id, env.cfg.review, env.cfg.prices)


def call_worst(env, body: dict, *, tokens: int | None = None) -> Decimal:
    raw = json.dumps(body).encode()
    return worst_case_usd(
        body["model"],
        body_bytes=len(raw) if tokens is None else tokens,
        max_tokens=body["max_tokens"],
        web_search_uses=0,
        prices=env.cfg.prices,
    ).quantize(MICRO)


def recorded(env, review_id: str, *, tokens: int, model: str = OPUS) -> None:
    """A settled call of `tokens` input (split as Claude Code's are)."""
    book = Ledger(env.state)
    call = book.start_call(review_id, proxy.MESSAGES, model=model)
    book.settle(
        call,
        state="settled",
        http_status=200,
        model=model,
        request_id=None,
        usage=Usage(
            input_tokens=tokens // 10,
            cache_write_5m_tokens=tokens // 10,
            cache_read_tokens=tokens - 2 * (tokens // 10),
            output_tokens=100,
        ),
        cost_usd=Decimal("0.01"),
    )


async def message(resp) -> str:
    return (await resp.json())["error"]["message"]


# --- the bound and the reserve ------------------------------------------------


def test_the_reserve_grows_with_the_largest_request_counted_in_tokens(tmp_path):
    cfg = make_cfg(tmp_path, "https://api.example.invalid", final_reserve=True)
    state = State(cfg.db_path)
    TokenStore(state).issue("r1", budget_usd=10.0, ttl_seconds=60)
    margin = cfg.review.final_turn_input_margin_tokens
    first = final_bound(state.db, "r1", cfg.review)
    assert first.input_tokens == margin
    assert first.output_tokens == cfg.review.final_turn_max_output_tokens
    empty = final_reserve_usd(state.db, "r1", cfg.review, cfg.prices)

    class E:  # the helper's shape
        pass

    e = E()
    e.state = state
    recorded(e, "r1", tokens=50_000)
    recorded(e, "r1", tokens=20_000)
    bound = final_bound(state.db, "r1", cfg.review)
    assert bound.input_tokens == 50_000 + margin  # input + cache writes + reads
    grown = final_reserve_usd(state.db, "r1", cfg.review, cfg.prices)
    one = worst_case_usd(
        cfg.review.model,
        body_bytes=50_000 + margin,
        max_tokens=cfg.review.final_turn_max_output_tokens,
        web_search_uses=0,
        prices=cfg.prices,
    ).quantize(MICRO)
    assert grown == cfg.review.final_turn_calls * one > empty
    # another review's calls do not count
    assert final_bound(state.db, "r2", cfg.review).input_tokens == margin


# --- before final_open ----------------------------------------------------------


async def test_a_call_that_would_eat_into_the_reserve_is_refused_without_latch(env):
    budget = reserve(env) + Decimal("0.05")
    token = env.token(budget=float(budget))
    big = msg(model=SONNET, max_tokens=10_000)  # 0.1: fits the budget, not
    assert call_worst(env, big) < budget  # the budget minus the reserve
    resp = await env.post(token, big)
    assert resp.status == 403 and await message(resp) == FINAL_DUE
    assert env.tokens.final_due("r1") and not env.tokens.exhausted("r1")
    # every later ordinary call too, however small
    small = await env.post(token, msg(model=SONNET, max_tokens=10))
    assert small.status == 403 and await message(small) == FINAL_DUE
    assert not env.tokens.exhausted("r1")
    # nothing forwarded (only counted, for free)
    assert [
        s.path_qs
        for s in env.upstream.seen
        if not s.path_qs.startswith(proxy.COUNT_TOKENS)
    ] == []


async def test_a_small_call_within_the_room_is_admitted(env):
    budget = reserve(env) + Decimal("0.05")
    token = env.token(budget=float(budget))
    resp = await env.post(token, msg(model=SONNET, max_tokens=100))
    assert resp.status == 200
    await resp.read()
    assert not env.tokens.final_due("r1")


async def test_an_expired_wait_is_refused_without_latching(
    tmp_path, upstream, aiohttp_server, aiohttp_client
):
    env = await start(
        tmp_path, upstream, aiohttp_server, aiohttp_client, wait_seconds=0.3
    )
    gate = asyncio.Event()
    env.upstream.respond = chunks(stream(), gate=gate)
    body = msg(model=SONNET, max_tokens=30_000, stream=True)
    token = env.token(budget=float(reserve(env) + call_worst(env, body) + Decimal(0.1)))
    first = asyncio.create_task(env.post(token, body))
    await until(lambda: len(env.upstream.seen) == 1)
    second = await env.post(token, body)  # waits, nothing settles
    assert second.status == 403 and await message(second) == FINAL_DUE
    assert env.tokens.final_due("r1") and not env.tokens.exhausted("r1")
    gate.set()
    await (await first).read()


async def test_nothing_uses_the_full_budget_before_final_open(env):
    token = env.token(budget=float(reserve(env) + Decimal("0.01")))
    env.tokens.mark_final_due("r1")  # final_due, but not open yet
    resp = await env.post(token, msg(model=OPUS, max_tokens=100))
    assert resp.status == 403 and await message(resp) == FINAL_DUE
    assert [  # only counted, for free (M1: its size may raise the floor)
        s for s in env.upstream.seen if not s.path_qs.startswith(proxy.COUNT_TOKENS)
    ] == []
    assert not env.tokens.exhausted("r1")


# --- after final_open -----------------------------------------------------------


def open_final(env, review_id: str = "r1") -> None:
    env.tokens.mark_final_due(review_id)
    assert env.tokens.open_final(review_id)
    assert not env.tokens.open_final(review_id)  # set once


async def test_after_final_open_a_call_within_the_bound_is_admitted(env):
    token = env.token(budget=float(reserve(env) + Decimal("0.01")))
    open_final(env)
    body = msg(model=OPUS, max_tokens=8000)
    resp = await env.post(token, body)
    assert resp.status == 200
    await resp.read()
    assert not env.tokens.exhausted("r1")


async def test_a_final_call_is_reserved_at_its_counted_input_not_its_bytes(env):
    gate = asyncio.Event()
    respond = env.upstream.respond

    async def held(request, body):
        if request.path == proxy.MESSAGES:
            await gate.wait()
        return await respond(request, body)

    env.upstream.respond = held
    token = env.token(budget=5.0)
    open_final(env)
    env.counted = 1234
    body = msg(
        model=OPUS,
        max_tokens=8000,
        system="s" * 200_000,  # 200 kB: far more bytes than tokens counted
    )
    task = asyncio.create_task(env.post(token, body))
    await until(
        lambda: any(
            s.path_qs.startswith(proxy.MESSAGES + "?") for s in env.upstream.seen
        )
    )
    (row,) = [r for r in env.rows() if r["endpoint"] == proxy.MESSAGES]
    expected = call_worst(env, body, tokens=1234)
    assert Decimal(str(row["reserved_usd"])) == expected
    assert expected < call_worst(env, body)
    gate.set()
    await (await task).read()


async def test_the_count_tokens_body_holds_only_the_listed_fields(env):
    token = env.token(budget=5.0)
    open_final(env)
    body = msg(
        model=OPUS,
        max_tokens=8000,
        stream=True,
        system=[{"type": "text", "text": "sys"}],
        tools=[{"name": "t", "input_schema": {"type": "object"}}],
        tool_choice={"type": "auto"},
        thinking={"type": "adaptive"},
        output_config={"effort": "medium"},
        metadata={"user_id": "x"},
        temperature=1,
        context_management={"edits": []},
    )
    resp = await env.post(token, body)
    assert resp.status == 200
    await resp.read()
    (counted,) = env.counts
    assert set(counted) == {
        "model",
        "system",
        "messages",
        "tools",
        "tool_choice",
        "thinking",
        "output_config",
    }
    assert set(counted) <= set(session.COUNT_TOKENS_FIELDS)
    counting = [
        s for s in env.upstream.seen if s.path_qs.startswith(proxy.COUNT_TOKENS)
    ]
    assert counting[0].headers["anthropic-version"] == "2023-06-01"
    assert counting[0].headers["Authorization"] != f"Bearer {token}"


@pytest.mark.parametrize(
    "change",
    [
        {
            "tools": [
                {"type": "web_search_20250305", "name": "web_search", "max_uses": 1}
            ]
        },
    ],
)
async def test_a_final_call_outside_the_bound_is_refused_without_latching(env, change):
    token = env.token(budget=5.0)
    open_final(env)
    resp = await env.post(token, msg(**{"model": OPUS, "max_tokens": 8000, **change}))
    assert resp.status == 403
    assert await message(resp) == proxy.FINAL_BOUND.message
    assert not env.tokens.exhausted("r1")


async def test_a_final_call_above_the_input_bound_is_refused_without_latching(env):
    token = env.token(budget=5.0)
    open_final(env)
    env.counted = env.cfg.review.final_turn_input_margin_tokens + 1  # nothing recorded
    resp = await env.post(token, msg(model=OPUS, max_tokens=8000))
    assert resp.status == 403
    assert await message(resp) == proxy.FINAL_BOUND.message
    assert not env.tokens.exhausted("r1")
    assert [
        s for s in env.upstream.seen if s.path_qs.startswith(proxy.MESSAGES + "?")
    ] == []


async def test_a_failed_count_refuses_the_call_without_latching(env):
    respond = env.upstream.respond

    async def broken(request, body):
        if request.path == proxy.COUNT_TOKENS:
            return web.json_response({"type": "error"}, status=500)
        return await respond(request, body)

    env.upstream.respond = broken
    token = env.token(budget=5.0)
    open_final(env)
    resp = await env.post(token, msg(model=OPUS, max_tokens=8000))
    assert resp.status == 403
    assert await message(resp) == proxy.FINAL_UNCOUNTED.message
    assert not env.tokens.exhausted("r1")


async def test_a_final_call_within_the_bound_that_does_not_fit_latches(env):
    token = env.token(budget=0.1)
    recorded(env, "r1", tokens=10_000)  # costs 0.01 of the 0.1
    open_final(env)
    resp = await env.post(token, msg(model=OPUS, max_tokens=8000))  # ~0.4
    assert resp.status == 403 and await message(resp) == SPENDING_LIMIT
    assert env.tokens.exhausted("r1")


async def test_final_due_by_a_small_call_still_leaves_the_orchestrators_final_call(
    env,
):
    """A Sonnet reviewer's small call reaches final_due; the orchestrator's
    (Opus) first final call still fits the reserve and nothing latches."""
    recorded(env, "r1", tokens=40_000, model=OPUS)
    room = Decimal("0.02")
    budget = Decimal("0.01") + reserve(env) + room  # what was spent + reserve + room
    token = env.token(budget=float(budget))
    sonnet = msg(model=SONNET, max_tokens=4000)  # 0.04: does not fit the room
    resp = await env.post(token, sonnet)
    assert resp.status == 403 and await message(resp) == FINAL_DUE
    assert env.tokens.final_due("r1")
    assert env.tokens.open_final("r1")
    env.counted = 40_000 + env.cfg.review.final_turn_input_margin_tokens
    for _ in range(env.cfg.review.final_turn_calls):
        final = await env.post(token, msg(model=OPUS, max_tokens=8000))
        assert final.status == 200
        await final.read()
    assert not env.tokens.exhausted("r1")


async def test_count_tokens_from_the_client_stays_free_and_unbounded(env):
    token = env.token(budget=5.0)
    open_final(env)
    resp = await env.post(token, msg(), path="/v1/messages/count_tokens")
    assert resp.status == 200


# --- gate 7.5 A1: an ordinary call is sized before it raises the bound ---------


async def test_a_large_cheap_call_cannot_starve_the_final_turn(env):
    """A Haiku call with a large context is cheap, but once recorded it
    raises the final bound: the reserve it must leave is sized at its
    counted input, so it is refused (final_due), and the orchestrator's
    final call still fits; nothing latches."""
    budget = reserve(env) + Decimal("0.10")
    token = env.token(budget=float(budget))
    env.counted = 150_000
    big = msg(model="claude-haiku-5-5", max_tokens=1000, system="s" * 600_000)
    resp = await env.post(token, big)
    assert resp.status == 403 and await message(resp) == FINAL_DUE
    assert not env.tokens.exhausted("r1")
    assert env.counts  # it was counted, for free
    assert env.tokens.open_final("r1")
    env.counted = 15_000
    final = await env.post(token, msg(model=OPUS, max_tokens=8000))
    assert final.status == 200
    await final.read()
    assert not env.tokens.exhausted("r1")


async def test_a_small_call_with_a_known_size_is_not_counted(env):
    recorded(env, "r1", tokens=50_000)
    token = env.token(budget=5.0)
    resp = await env.post(token, msg(model=OPUS, max_tokens=100))  # ~100 bytes
    assert resp.status == 200
    await resp.read()
    assert env.counts == []


async def test_calls_in_flight_size_the_reserve_too(tmp_path):
    """A second call leaves room for the bound the first, still in flight,
    will raise once recorded."""
    from columba.controller.ledger import Ledger, TokenStore

    cfg = make_cfg(tmp_path, "https://api.example.invalid", final_reserve=True)
    state = State(cfg.db_path)
    tokens, book = TokenStore(state), Ledger(state)

    async def count(body):
        return 150_000 if body.get("system") else 10_000  # 0.0025 at Haiku

    hooks = proxy.BudgetHooks(book, cfg.prices, tokens, cfg.review, count)
    first = msg(model="claude-haiku-5-5", max_tokens=1000, system="s" * 600_000)
    second = msg(model="claude-haiku-5-5", max_tokens=1000)
    sized = book.final_reserve_usd("r1", cfg.review, cfg.prices, at_least=150_000)
    raw = len(json.dumps(first).encode())
    worst_first = worst_case_usd(  # M2: priced at its count
        "claude-haiku-5-5",
        body_bytes=150_000,
        max_tokens=1000,
        web_search_uses=0,
        prices=cfg.prices,
    ).quantize(MICRO)
    budget = sized + worst_first + Decimal("0.001")
    token = tokens.issue("r1", budget_usd=float(budget), ttl_seconds=60)
    info = tokens.lookup(token)
    a = book.start_call("r1", proxy.MESSAGES, model="claude-haiku-5-5")
    assert await hooks.admit(a, info, proxy.MESSAGES, first, raw) is None
    b = book.start_call("r1", proxy.MESSAGES, model="claude-haiku-5-5")
    verdict = hooks.admit(b, info, proxy.MESSAGES, second, 2_000_000)
    if not isinstance(verdict, proxy.Wait | proxy.Refusal | type(None)):
        verdict = await verdict
    # without the first call's size the reserve is far smaller and it fits
    assert verdict is proxy.WAIT


def overloaded_count(env) -> None:
    """count_tokens answers 529; messages answer as usual."""

    async def overloaded(request, body):
        if request.path == proxy.COUNT_TOKENS:
            return web.json_response({"type": "error"}, status=529)
        return web.json_response(
            {
                "id": "msg_1",
                "type": "message",
                "role": "assistant",
                "model": body.get("model"),
                "content": [],
                "stop_reason": "end_turn",
                "usage": {"input_tokens": 10, "output_tokens": 10},
            }
        )

    env.upstream.respond = overloaded


async def test_a_failed_count_is_no_refusal_and_sizes_the_reserve_by_bytes(env):
    """Gate 7.5 recheck and milestone 2 M3: a 529 on count_tokens neither
    refuses a large call that fits nor sets final_due; the reserve it must
    leave is sized at a third of its bytes, its worst case at its bytes."""
    overloaded_count(env)
    big = msg(model=SONNET, max_tokens=1000, system="s" * 300_000)
    estimate = -(-len(json.dumps(big).encode()) // 3)
    sized = final_reserve_usd(
        env.state.db, "r1", env.cfg.review, env.cfg.prices, at_least=estimate
    )
    token = env.token(budget=float(sized + call_worst(env, big) + Decimal("0.01")))
    resp = await env.post(token, big)
    assert resp.status == 200
    await resp.read()
    assert not env.tokens.final_due("r1") and not env.tokens.exhausted("r1")


async def test_a_failed_count_cannot_hide_a_large_call_behind_the_recorded_bound(
    env,
):
    """Milestone 2 M3 (A1): sized at the recorded bound, this call would fit
    and leave too little for the final turn; sized at its estimate it is
    refused (final_due, never latched)."""
    overloaded_count(env)
    big = msg(model=SONNET, max_tokens=1000, system="s" * 300_000)
    token = env.token(
        budget=float(reserve(env) + call_worst(env, big) + Decimal("0.5"))
    )
    resp = await env.post(token, big)
    assert resp.status == 403 and await message(resp) == FINAL_DUE
    assert env.tokens.final_due("r1") and not env.tokens.exhausted("r1")


# --- milestone 2 M1: the call refused at the reserve sets the bound's floor ---


async def test_the_final_turn_fits_the_large_call_that_reached_the_reserve(env):
    """Opus O1: 100k recorded, a 150k ordinary call is refused (final_due);
    the final turn resumes that conversation, so its first call (152k) must
    be within the bound, and the reserve was sized for it."""
    recorded(env, "r1", tokens=100_000)
    sized = final_reserve_usd(
        env.state.db, "r1", env.cfg.review, env.cfg.prices, at_least=150_000
    )
    token = env.token(budget=float(Decimal("0.01") + sized + Decimal("0.05")))
    env.counted = 150_000
    big = msg(model=OPUS, max_tokens=32_000, system="s" * 600_000)
    resp = await env.post(token, big)
    assert resp.status == 403 and await message(resp) == FINAL_DUE
    margin = env.cfg.review.final_turn_input_margin_tokens
    assert final_bound(env.state.db, "r1", env.cfg.review).input_tokens == (
        150_000 + margin
    )
    assert reserve(env) == sized  # the floor keeps the reserve it left
    open_final(env)
    for counted in (152_000, 155_000, 160_000):
        env.counted = counted
        final = await env.post(token, msg(model=OPUS, max_tokens=8000))
        assert final.status == 200, await final.text()
        await final.read()
    assert not env.tokens.exhausted("r1")


def test_the_floor_only_grows(tmp_path):
    cfg = make_cfg(tmp_path, "https://api.example.invalid", final_reserve=True)
    state = State(cfg.db_path)
    tokens = TokenStore(state)
    tokens.issue("r1", budget_usd=15.0, ttl_seconds=60)
    margin = cfg.review.final_turn_input_margin_tokens
    assert tokens.mark_final_due("r1", floor_tokens=120_000)
    assert not tokens.mark_final_due("r1", floor_tokens=90_000)
    assert final_bound(state.db, "r1", cfg.review).input_tokens == 120_000 + margin
    tokens.mark_final_due("r1", floor_tokens=130_000)
    assert final_bound(state.db, "r1", cfg.review).input_tokens == 130_000 + margin
    # a resumed attempt continues the same conversation: the floor stays
    tokens.rotate("r1", ttl_seconds=60, reset_final=True)
    assert not tokens.final_due("r1")
    assert final_bound(state.db, "r1", cfg.review).input_tokens == 130_000 + margin


# --- milestone 2 M2: an ordinary call priced at its count and the output cap ---


async def test_a_replay_sized_session_spends_most_of_its_budget_before_final_due(
    tmp_path,
):
    """Opus O2: an Opus session whose context grows from 110k to 150k
    tokens, Claude Code asking 128k output on each call, on the 15 USD
    budget (3 x the 5 USD base). Priced at its bytes and its whole
    max_tokens, it reached final_due after 3 to 5 USD of real spend; priced
    at its count and the 32k output cap it spends above 8 USD (the room is
    15 - the reserve at 150k + 40k - one call's worst case, 8.1 USD)."""
    cfg = make_cfg(tmp_path, "https://api.example.invalid", final_reserve=True)
    assert cfg.review.max_output_tokens == 32_000
    state = State(cfg.db_path)
    tokens, book = TokenStore(state), Ledger(state)

    async def count(body):
        return len(body["system"]) * 2 // 7  # Claude Code's ~3.5 bytes a token

    hooks = proxy.BudgetHooks(book, cfg.prices, tokens, cfg.review, count)
    info = tokens.lookup(tokens.issue("r1", budget_usd=15.0, ttl_seconds=60))
    spent = Decimal(0)
    for i in range(1000):
        context = min(150_000, 110_000 + 500 * i)
        body = msg(model=OPUS, max_tokens=128_000, system="s" * (context * 7 // 2))
        call = book.start_call("r1", proxy.MESSAGES, model=OPUS)
        sent = hooks.before_forward(call, "r1", proxy.MESSAGES, body)
        assert sent.rewritten and body["max_tokens"] == 32_000  # clamped
        verdict = hooks.admit(
            call, info, proxy.MESSAGES, body, len(json.dumps(body).encode())
        )
        if not isinstance(verdict, proxy.Wait | proxy.Refusal | type(None)):
            verdict = await verdict
        if verdict is not None:
            assert verdict.message == FINAL_DUE
            break
        # a turn of Claude Code's: most of the context read from the cache
        usage = Usage(
            input_tokens=1000,
            cache_write_5m_tokens=4000,
            cache_read_tokens=context - 5000,
            output_tokens=2000,
        )
        cost = (
            Decimal(1000 * 4 + 4000 * 5 + 2000 * 20) + Decimal(context - 5000) / 5
        ) / Decimal(1_000_000)
        book.settle(
            call,
            state="settled",
            http_status=200,
            model=OPUS,
            request_id=None,
            usage=usage,
            cost_usd=cost,
        )
        hooks.after_call(call, {})
        spent += cost
    else:
        pytest.fail("never reached final_due")
    assert tokens.final_due("r1") and not tokens.exhausted("r1")
    assert spent >= Decimal(8), spent


# --- milestone 2 recheck: clamp the output, never trust the CLI ---------------


async def test_an_ordinary_call_is_clamped_to_the_cap_and_reserved_as_sent(env):
    gate = asyncio.Event()
    respond = env.upstream.respond

    async def held(request, body):
        if request.path == proxy.MESSAGES:
            await gate.wait()
        return await respond(request, body)

    env.upstream.respond = held
    token = env.token(budget=15.0)
    body = msg(
        model=OPUS,
        max_tokens=128_000,
        thinking={"type": "enabled", "budget_tokens": 100_000},
    )
    task = asyncio.create_task(env.post(token, body))
    await until(
        lambda: any(s.path_qs.startswith(MESSAGES_QS) for s in env.upstream.seen)
    )
    (sent,) = [s for s in env.upstream.seen if s.path_qs.startswith(MESSAGES_QS)]
    forwarded = json.loads(sent.body)
    assert forwarded["max_tokens"] == 32_000
    assert forwarded["thinking"] == {"type": "enabled", "budget_tokens": 31_999}
    (row,) = [r for r in env.rows() if r["endpoint"] == proxy.MESSAGES]
    expected = worst_case_usd(
        OPUS,
        body_bytes=len(sent.body),  # a count above its bytes is not used
        max_tokens=32_000,
        web_search_uses=0,
        prices=env.cfg.prices,
    ).quantize(MICRO)
    assert Decimal(str(row["reserved_usd"])) == expected
    gate.set()
    await (await task).read()


def test_clamp_output_leaves_a_body_within_the_cap_alone():
    body = msg(max_tokens=1000, thinking={"type": "enabled", "budget_tokens": 900})
    assert not proxy.clamp_output(body, 32_000)
    assert body["max_tokens"] == 1000 and body["thinking"]["budget_tokens"] == 900
    adaptive = msg(max_tokens=64_000, thinking={"type": "adaptive"})
    assert proxy.clamp_output(adaptive, 32_000)
    assert adaptive["max_tokens"] == 32_000
    assert adaptive["thinking"] == {"type": "adaptive"}
    low = msg(max_tokens=64_000, thinking={"type": "enabled", "budget_tokens": 2000})
    assert proxy.clamp_output(low, 32_000)
    assert low["thinking"]["budget_tokens"] == 2000


async def test_a_final_call_above_its_cap_is_clamped_not_refused(env):
    token = env.token(budget=5.0)
    open_final(env)
    resp = await env.post(token, msg(model=OPUS, max_tokens=128_000))
    assert resp.status == 200
    await resp.read()
    (sent,) = [s for s in env.upstream.seen if s.path_qs.startswith(MESSAGES_QS)]
    assert json.loads(sent.body)["max_tokens"] == 8000
    assert not env.tokens.exhausted("r1")


# --- milestone 2 recheck: every refusal after final_due records its size -----


async def test_a_larger_call_refused_after_final_due_raises_the_floor(env):
    token = env.token(budget=15.0)
    env.tokens.mark_final_due("r1", floor_tokens=100_000)
    env.counted = 140_000
    big = msg(model=OPUS, max_tokens=1000, system="s" * 600_000)
    resp = await env.post(token, big)
    assert resp.status == 403 and await message(resp) == FINAL_DUE
    margin = env.cfg.review.final_turn_input_margin_tokens
    assert final_bound(env.state.db, "r1", env.cfg.review).input_tokens == (
        140_000 + margin
    )
    # a small call is refused without a count, the floor unchanged
    env.counts.clear()
    small = await env.post(token, msg(model=OPUS, max_tokens=100))
    assert small.status == 403 and env.counts == []
    assert final_bound(env.state.db, "r1", env.cfg.review).input_tokens == (
        140_000 + margin
    )


async def test_a_call_counted_while_final_due_is_set_raises_the_floor(tmp_path):
    """The `meanwhile` path: final_due is set while the call is counted."""
    cfg = make_cfg(tmp_path, "https://api.example.invalid", final_reserve=True)
    state = State(cfg.db_path)
    tokens, book = TokenStore(state), Ledger(state)

    async def count(body):
        tokens.mark_final_due("r1")  # another call reached the reserve
        return 150_000

    hooks = proxy.BudgetHooks(book, cfg.prices, tokens, cfg.review, count)
    info = tokens.lookup(tokens.issue("r1", budget_usd=15.0, ttl_seconds=60))
    body = msg(model=OPUS, max_tokens=1000, system="s" * 600_000)
    call = book.start_call("r1", proxy.MESSAGES, model=OPUS)
    verdict = await hooks.admit(
        call, info, proxy.MESSAGES, body, len(json.dumps(body).encode())
    )
    assert verdict.message == FINAL_DUE
    margin = cfg.review.final_turn_input_margin_tokens
    assert final_bound(state.db, "r1", cfg.review).input_tokens == 150_000 + margin
