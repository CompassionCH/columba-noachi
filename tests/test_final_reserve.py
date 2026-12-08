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
    assert env.upstream.seen == []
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
        {"max_tokens": 8001},  # above the output cap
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
        return 150_000 if body.get("system") else 10

    hooks = proxy.BudgetHooks(book, cfg.prices, tokens, cfg.review, count)
    first = msg(model="claude-haiku-5-5", max_tokens=1000, system="s" * 600_000)
    second = msg(model="claude-haiku-5-5", max_tokens=1000)
    sized = book.final_reserve_usd("r1", cfg.review, cfg.prices, at_least=150_000)
    raw = len(json.dumps(first).encode())
    worst_first = worst_case_usd(
        "claude-haiku-5-5",
        body_bytes=raw,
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


async def test_a_failed_count_of_an_ordinary_call_keeps_the_recorded_bound(env):
    """Gate 7.5 recheck: a 529 on count_tokens neither refuses a large call
    with most of the budget left nor sets final_due."""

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
    token = env.token(budget=float(reserve(env) + Decimal("2.0")))
    # sized by its 300 kB, the reserve alone would pass the budget
    big = msg(model=SONNET, max_tokens=1000, system="s" * 300_000)
    resp = await env.post(token, big)
    assert resp.status == 200
    await resp.read()
    assert not env.tokens.final_due("r1") and not env.tokens.exhausted("r1")
