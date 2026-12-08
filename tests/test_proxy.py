"""Story 1.4a: the metering proxy, against a fake upstream (never the real API)."""

from __future__ import annotations

import asyncio
import contextlib
import gzip
import json
import logging
import os
import signal
import socket
import sqlite3
import time
import zlib
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import aiohttp
import pytest
import yaml
from aiohttp import web
from multidict import CIMultiDict

from columba import config
from columba.controller import proxy
from columba.controller.github import SecretFileError
from columba.controller.ledger import (
    Ledger,
    TokenInfo,
    TokenStore,
    Usage,
    worst_case_usd,
)
from columba.controller.state import State

FAKE_KEY = "sk-ant-fake-REALKEY-0123456789abcdef"
SENTINEL = "SENTINEL-7f3a9c"
BETAS = (
    "claude-code-20250219,oauth-2025-04-20,interleaved-thinking-2025-05-14,"
    "context-management-2025-06-27, prompt-caching-scope-2026-01-05"
)


# --- fake upstream -----------------------------------------------------------


@dataclass
class Seen:
    method: str
    path_qs: str
    headers: CIMultiDict
    body: bytes


def sse(event: str, data: dict[str, Any]) -> bytes:
    return f"event: {event}\ndata: {json.dumps(data)}\n\n".encode()


START_USAGE = {
    "input_tokens": 100,
    "cache_creation_input_tokens": 3000,
    "cache_read_input_tokens": 5000,
    "cache_creation": {
        "ephemeral_5m_input_tokens": 1000,
        "ephemeral_1h_input_tokens": 2000,
    },
    "output_tokens": 1,
}


def stream(
    *,
    model: str = "claude-sonnet-5-5",
    start: dict | None = None,
    deltas: tuple[dict, ...] = ({"output_tokens": 50},),
    stop: bool = True,
    middle: tuple[bytes, ...] = (),
) -> list[bytes]:
    message = {
        "id": "msg_1",
        "type": "message",
        "role": "assistant",
        "model": model,
        "content": [],
        "stop_reason": None,
        "usage": START_USAGE if start is None else start,
    }
    parts = [
        sse("message_start", {"type": "message_start", "message": message}),
        sse(
            "content_block_start",
            {
                "type": "content_block_start",
                "index": 0,
                "content_block": {"type": "text", "text": ""},
            },
        ),
        sse("ping", {"type": "ping"}),
        *middle,
        sse(
            "content_block_delta",
            {
                "type": "content_block_delta",
                "index": 0,
                "delta": {"type": "text_delta", "text": "hello"},
            },
        ),
        sse("content_block_stop", {"type": "content_block_stop", "index": 0}),
    ]
    for usage in deltas:
        parts.append(
            sse(
                "message_delta",
                {
                    "type": "message_delta",
                    "delta": {"stop_reason": "end_turn"},
                    "usage": usage,
                },
            )
        )
    if stop:
        parts.append(sse("message_stop", {"type": "message_stop"}))
    return parts


def json_message(model: str = "claude-sonnet-5-5", **usage: Any) -> dict:
    return {
        "id": "msg_1",
        "type": "message",
        "role": "assistant",
        "model": model,
        "content": [{"type": "text", "text": "hello"}],
        "stop_reason": "end_turn",
        "usage": usage or {"input_tokens": 10, "output_tokens": 5},
    }


Responder = Any


def chunks(parts: list[bytes], *, gate: asyncio.Event | None = None, **headers):
    """Send parts one by one; with a gate, wait on it after the first part."""

    async def respond(request: web.Request, body: dict) -> web.StreamResponse:
        resp = web.StreamResponse(
            headers={
                "Content-Type": "text/event-stream",
                "request-id": "req_up_1",
                **headers,
            }
        )
        await resp.prepare(request)
        for i, part in enumerate(parts):
            await resp.write(part)
            if gate is not None and i == 0:
                await gate.wait()
        await resp.write_eof()
        return resp

    return respond


async def default_respond(request: web.Request, body: dict) -> web.StreamResponse:
    if request.path == proxy.COUNT_TOKENS:
        return web.json_response({"input_tokens": 42})
    if body.get("stream"):
        return await chunks(stream())(request, body)
    return web.json_response(json_message(), headers={"request-id": "req_up_1"})


async def count_42(request: web.Request, body: dict) -> web.StreamResponse:
    return web.json_response({"input_tokens": 42})


async def count_unavailable(request: web.Request, body: dict) -> web.StreamResponse:
    """The proxy's own count_tokens fails: these tests' calls are priced
    at their bytes (M2 prices a counted call at its count;
    test_final_reserve.py covers that)."""
    return web.json_response({"type": "error"}, status=529)


@dataclass
class Upstream:
    seen: list[Seen] = field(default_factory=list)
    respond: Responder = default_respond
    url: str = ""
    # the proxy's own /v1/messages/count_tokens (story 7.5: it counts a
    # large call's input; its body has no max_tokens, a client's here has),
    # whatever `respond` does; None hands it to `respond`
    count: Responder | None = count_unavailable
    counted: list[Seen] = field(default_factory=list)

    async def handle(self, request: web.Request) -> web.StreamResponse:
        raw = await request.read()
        seen = Seen(request.method, request.path_qs, CIMultiDict(request.headers), raw)
        body = json.loads(raw) if raw else {}
        own = request.path == proxy.COUNT_TOKENS and "max_tokens" not in body
        if own and self.count is not None:
            self.counted.append(seen)  # the proxy's own, apart from `seen`
            return await self.count(request, body)
        self.seen.append(seen)
        return await self.respond(request, body)

    def app(self) -> web.Application:
        app = web.Application(client_max_size=proxy.MAX_BODY)
        app.router.add_route("*", "/{tail:.*}", self.handle)
        return app


# --- fixtures ----------------------------------------------------------------


def make_cfg(
    tmp_path: Path,
    upstream_url: str,
    *,
    prices: bool = True,
    final_reserve: bool = False,
):
    """The proxy's config. Without `final_reserve` (these tests' runaway
    mechanics), the final reserve is zero and an ordinary call's output is
    priced at its whole max_tokens: test_final_reserve.py covers both."""
    raw = yaml.safe_load(Path("config/columba.yaml").read_text())
    raw["proxy"] = {"upstream_url": upstream_url}
    raw["state_dir"] = str(tmp_path / "var")
    if not prices:
        raw["prices"] = {"models": {}}
    secrets = tmp_path / "secrets"
    secrets.mkdir(exist_ok=True)
    key = secrets / "anthropic.key"
    key.write_text(FAKE_KEY + "\n")
    key.chmod(0o600)
    cfg = config.parse(raw, secrets_dir=str(secrets))
    if final_reserve:
        return cfg
    return replace(
        cfg,
        review=replace(cfg.review, final_turn_calls=0, max_output_tokens=10**9),
    )


def user(content: list[dict]) -> dict[str, Any]:
    return {"role": "user", "content": content}


def image(kind: str, **source: Any) -> dict[str, Any]:
    return {"type": kind, "source": source}


def msg(**fields: Any) -> dict[str, Any]:
    return {
        "model": "claude-sonnet-5-5",
        "max_tokens": 1000,
        "messages": [{"role": "user", "content": "hi"}],
        **fields,
    }


@dataclass
class Env:
    client: Any
    state: State
    cfg: Any
    upstream: Upstream

    @property
    def proxy(self) -> proxy.Proxy:
        return self.client.server.app[proxy.PROXY_KEY]

    @property
    def tokens(self) -> TokenStore:
        return TokenStore(self.state)

    @property
    def ledger(self) -> Ledger:
        return Ledger(self.state)

    def token(self, review: str = "r1", budget: float = 2.0) -> str:
        return self.tokens.issue(review, budget_usd=budget, ttl_seconds=3600)

    async def post(
        self,
        token: str | None,
        body: dict | bytes | None = None,
        *,
        path: str = "/v1/messages?beta=true",
        headers: dict[str, str] | None = None,
    ) -> aiohttp.ClientResponse:
        h = {"content-type": "application/json", "anthropic-version": "2023-06-01"}
        if token is not None:
            h["Authorization"] = f"Bearer {token}"
        h.update(headers or {})
        data = body if isinstance(body, bytes) else json.dumps(body or msg()).encode()
        return await self.client.post(path, data=data, headers=h)

    def rows(self) -> list[dict]:
        cur = self.state.db.execute("SELECT * FROM calls ORDER BY id")
        return [dict(r) for r in cur.fetchall()]


@pytest.fixture
async def upstream(aiohttp_server) -> Upstream:
    up = Upstream()
    server = await aiohttp_server(up.app(), access_log=None)
    up.url = str(server.make_url("")).rstrip("/")
    return up


async def start(tmp_path, upstream, aiohttp_server, aiohttp_client, **app_kwargs):
    cfg = make_cfg(tmp_path, upstream.url)
    state = State(cfg.db_path)
    app = proxy.create_app(cfg, state, **app_kwargs)
    server = await aiohttp_server(app, **proxy.SERVER_KWARGS)
    return Env(await aiohttp_client(server), state, cfg, upstream)


@pytest.fixture
async def env(tmp_path, upstream, aiohttp_server, aiohttp_client) -> Env:
    return await start(tmp_path, upstream, aiohttp_server, aiohttp_client)


async def error_of(resp: aiohttp.ClientResponse) -> str:
    data = await resp.json()
    assert data["type"] == "error"
    return data["error"]["type"]


async def until(predicate, timeout: float = 5.0) -> None:
    async def wait():
        while not predicate():
            await asyncio.sleep(0.01)

    await asyncio.wait_for(wait(), timeout)


# --- AC1: token refusals -----------------------------------------------------


async def test_unknown_revoked_and_expired_tokens_get_401(env):
    good = env.token("r1")
    env.tokens.revoke("r1")
    other = env.token("r2")
    expired = env.tokens.issue("r3", budget_usd=1.0, ttl_seconds=1)
    env.state.db.execute(
        "UPDATE proxy_tokens SET expires_at = '2020-01-01T00:00:00+00:00'"
        " WHERE review_id = 'r3'"
    )
    for token in (None, "nope", good, expired):
        resp = await env.post(token)
        assert resp.status == 401
        assert await error_of(resp) == "authentication_error"
    assert env.upstream.seen == []
    assert (await env.post(other)).status == 200


async def test_token_from_x_api_key_and_conflicting_headers(env):
    token = env.token()
    resp = await env.post(None, headers={"x-api-key": token})
    assert resp.status == 200
    resp = await env.post(token, headers={"x-api-key": token})
    assert resp.status == 200
    resp = await env.post(token, headers={"x-api-key": env.token("r2")})
    assert resp.status == 401
    resp = await env.post(None, headers={"Authorization": f"Basic {token}"})
    assert resp.status == 401
    assert len(env.upstream.seen) == 2


# --- AC2: refusals, web search cap, reservation ------------------------------


@pytest.mark.parametrize(
    "body",
    [
        msg(speed="fast"),
        msg(inference_geo="us"),
        msg(inference_geo=None),
        msg(fallbacks=[{"model": "claude-opus-5-5"}]),
        msg(mcp_servers=[]),
        msg(container="c_1"),
        msg(tools=[{"type": "advisor_20260301", "name": "advisor"}]),
        msg(tools=[{"type": "code_execution_20250825", "name": "code_execution"}]),
        msg(tools=[{"type": "web_search_20250305", "name": "ws", "max_uses": "3"}]),
        msg(tools={"type": "web_search_20250305"}),
        msg(tools=[{"type": "web_fetch_20250910", "name": "web_fetch"}]),
        msg(messages=[user([image("image", type="url", url="https://x/a.png")])]),
        msg(messages=[user([image("document", type="file", file_id="file_1")])]),
        msg(messages=[user([image("document", type="url", url="https://x/a.pdf")])]),
        msg(
            messages=[
                user(
                    [
                        {
                            "type": "tool_result",
                            "tool_use_id": "t1",
                            "content": [image("image", type="file", file_id="f")],
                        }
                    ]
                )
            ]
        ),
        msg(max_tokens="1000"),
        msg(max_tokens=True),
        msg(max_tokens=1000.0),
        {k: v for k, v in msg().items() if k != "max_tokens"},
    ],
)
async def test_bodies_the_proxy_cannot_bound_are_refused(env, body):
    resp = await env.post(env.token(), body)
    assert resp.status == 400
    assert await error_of(resp) == "invalid_request_error"
    assert env.upstream.seen == []
    # nothing was forwarded: the provisional row is rolled back
    assert env.rows() == []


@pytest.mark.parametrize(
    "raw",
    [
        b"not json",
        b"[1, 2]",
        b'{"model": "a", "max_tokens": 1, "max_tokens": 99999}',
        b'{"model": "a", "max_tokens": 1, "temperature": NaN}',
    ],
)
async def test_bodies_that_are_not_one_plain_json_object_are_refused(env, raw):
    resp = await env.post(env.token(), raw)
    assert resp.status == 400
    assert await error_of(resp) == "invalid_request_error"
    assert env.upstream.seen == []


async def test_allowed_speed_geo_and_inline_images_pass(env):
    resp = await env.post(env.token(), msg(speed="standard", inference_geo="global"))
    assert resp.status == 200
    inline = image("image", type="base64", media_type="image/png", data="iVBORw0=")
    text_doc = image("document", type="text", media_type="text/plain", data="x")
    resp = await env.post(env.token(), msg(messages=[user([inline, text_doc])]))
    assert resp.status == 200


async def test_web_search_max_uses_is_capped_and_the_rewrite_logged(env, caplog):
    caplog.set_level(logging.INFO)
    tools = [
        {"type": "web_search_20250305", "name": "a", "max_uses": 8},
        {"type": "web_search_20260209", "name": "b"},
        {"type": "web_search_20250305", "name": "c", "max_uses": 2},
        {"name": "Read", "input_schema": {"type": "object"}},
    ]
    body = msg(tools=tools, system=SENTINEL)
    # 12 searches: ~2.5 USD worst case, above the default 2 USD budget
    resp = await env.post(env.token(budget=5.0), body)
    assert resp.status == 200
    sent = json.loads(env.upstream.seen[0].body)
    assert [t.get("max_uses") for t in sent["tools"]] == [5, 5, 2, None]
    assert {k: v for k, v in sent.items() if k != "tools"} == {
        k: v for k, v in body.items() if k != "tools"
    }
    assert any("rewritten" in r.getMessage() for r in caplog.records)
    assert SENTINEL not in caplog.text


async def test_an_unchanged_body_is_forwarded_byte_for_byte(env):
    raw = b'{ "model" : "claude-sonnet-5-5",\n "max_tokens": 10, "messages": [] }'
    resp = await env.post(env.token(), raw)
    assert resp.status == 200
    assert env.upstream.seen[0].body == raw


async def test_budget_fits_one_call_but_not_two_concurrent_ones(env):
    """The second call waits for the first to settle, then fits (story 1.5:
    a concurrent call never latches the review)."""
    gate = asyncio.Event()
    env.upstream.respond = chunks(stream(), gate=gate)
    body = msg(max_tokens=100_000, stream=True)  # worst case ~1.0 USD
    token = env.token(budget=1.5)
    first = asyncio.create_task(env.post(token, body))
    await until(lambda: len(env.upstream.seen) == 1)
    second = asyncio.create_task(env.post(token, body))
    await until(lambda: env.proxy.waiting == 1)
    assert len(env.upstream.seen) == 1 and not second.done()
    gate.set()  # the first settles at its real, small cost
    for task in (first, second):
        resp = await task
        assert resp.status == 200
        await resp.read()
    assert len(env.upstream.seen) == 2
    states = [(r["state"], r["http_status"]) for r in env.rows()]
    assert states == [("settled", 200), ("settled", 200)]
    assert not env.tokens.exhausted("r1")
    assert env.proxy.waiting == 0


async def test_the_reservation_is_the_worst_case(env):
    gate = asyncio.Event()
    env.upstream.respond = chunks(stream(), gate=gate)
    body = msg(max_tokens=20_000, stream=True)
    task = asyncio.create_task(env.post(env.token(), body))
    await until(lambda: len(env.upstream.seen) == 1)
    (row,) = env.rows()
    assert row["state"] == "pending"
    assert row["reserved_usd"] == pytest.approx(sent_worst(env, max_tokens=20_000))
    gate.set()
    await (await task).read()


# --- story 3.7: a cut call costs what it used --------------------------------

# START_USAGE's input side at the Sonnet 5.5 prices, in USD
START_INPUT_USD = (100 * 2 + 1000 * 2.5 + 2000 * 4 + 5000 * 0.1) / 1e6
FLOOR = 4096


async def test_a_stream_cut_after_its_usage_costs_that_usage(env, caplog):
    caplog.set_level(logging.INFO, logger="columba")
    env.upstream.respond = chunks(stream(stop=False))  # one delta, no stop
    token = env.token(budget=1.5)
    body = msg(max_tokens=100_000, stream=True)
    resp = await env.post(token, body)
    assert resp.status == 200
    await resp.read()
    (row,) = env.rows()
    assert row["state"] == "incomplete"
    assert (row["input_tokens"], row["output_tokens"]) == (100, FLOOR)
    assert row["cost_usd"] == pytest.approx(START_INPUT_USD + FLOOR * 10 / 1e6)
    assert row["cost_usd"] < row["reserved_usd"]
    assert "incomplete (usage seen)" in caplog.text
    # the review's budget holds what the call used, not its reservation
    resp = await env.post(token, body)
    assert resp.status == 200
    await resp.read()


async def test_a_cut_stream_counts_its_seen_output_above_the_floor(env):
    deltas = ({"output_tokens": 6000},)
    env.upstream.respond = chunks(stream(stop=False, deltas=deltas))
    resp = await env.post(env.token(), msg(max_tokens=100_000, stream=True))
    await resp.read()
    (row,) = env.rows()
    assert (row["state"], row["output_tokens"]) == ("incomplete", 6000)
    assert row["cost_usd"] == pytest.approx(START_INPUT_USD + 6000 * 10 / 1e6)


async def test_a_cut_stream_with_a_web_search_tool_keeps_its_reservation(env):
    """Later search rounds bill input that only the final delta shows."""
    env.upstream.respond = chunks(stream(stop=False))
    tools = [{"type": "web_search_20250305", "name": "web_search", "max_uses": 2}]
    resp = await env.post(
        env.token(), msg(max_tokens=100_000, stream=True, tools=tools)
    )
    await resp.read()
    (row,) = env.rows()
    assert row["state"] == "incomplete"
    assert row["cost_usd"] == pytest.approx(row["reserved_usd"])
    assert row["cost_usd"] > 1.0


async def test_a_cut_stream_with_iterations_keeps_its_reservation(env):
    deltas = ({"output_tokens": 5, "iterations": [{"output_tokens": 5}]},)
    env.upstream.respond = chunks(stream(deltas=deltas, stop=False))
    resp = await env.post(env.token(), msg(max_tokens=100_000, stream=True))
    await resp.read()
    (row,) = env.rows()
    assert row["state"] == "incomplete"
    assert row["cost_usd"] == pytest.approx(row["reserved_usd"])
    assert row["cost_usd"] > 1.0


async def test_a_connection_lost_before_any_event_keeps_its_reservation(env, caplog):
    caplog.set_level(logging.INFO, logger="columba")

    async def drop(request, body):
        resp = web.StreamResponse(headers={"Content-Type": "text/event-stream"})
        await resp.prepare(request)
        await resp.write(b"event: message_start\ndata: {")
        assert request.transport is not None
        request.transport.close()
        return resp

    env.upstream.respond = drop
    resp = await env.post(env.token(), msg(max_tokens=100_000, stream=True))
    with contextlib.suppress(aiohttp.ClientPayloadError):
        await resp.read()
    await until(lambda: env.rows()[0]["state"] != "pending")
    (row,) = env.rows()
    assert row["state"] == "incomplete"
    assert row["cost_usd"] == pytest.approx(row["reserved_usd"])
    assert row["cost_usd"] > 1.0
    assert "incomplete (reservation)" in caplog.text


# --- story 1.5 AC5: the runaway latch ----------------------------------------

SPENDING_LIMIT = "Columba: this review reached its spending limit"
# Story 7.5: before the final turn opens, a call that does not fit is
# refused without latching and marks the review final_due.
FINAL_DUE = proxy.FINAL_DUE.message


async def test_a_refused_first_call_marks_final_due_without_latching(env):
    token = env.token(budget=0.5)
    first = await env.post(token, msg(max_tokens=100_000))  # worst case ~1.0 USD
    assert first.status == 403
    assert await error_of(first) == "permission_error"
    assert (await first.json())["error"]["message"] == FINAL_DUE
    assert not env.tokens.exhausted("r1") and env.tokens.final_due("r1")
    smaller = await env.post(token, msg(max_tokens=10))
    assert smaller.status == 403
    assert (await smaller.json())["error"]["message"] == FINAL_DUE
    assert env.upstream.seen == [] and env.rows() == []
    # count_tokens is free: not a paid call
    free = await env.post(token, msg(), path="/v1/messages/count_tokens")
    assert free.status == 200
    # another review is not affected
    other = await env.post(env.token("r2", budget=0.5), msg(max_tokens=10))
    assert other.status == 200
    await other.read()


async def test_a_waiting_call_that_still_does_not_fit_is_final_due(env):
    gate = asyncio.Event()
    # the first call's stream ends before its usage: incomplete, it keeps its
    # ~1.0 reservation
    parts = [sse("ping", {"type": "ping"}), sse("ping", {"type": "ping"})]
    env.upstream.respond = chunks(parts, gate=gate)
    body = msg(max_tokens=100_000, stream=True)
    token = env.token(budget=1.5)
    first = asyncio.create_task(env.post(token, body))
    await until(lambda: len(env.upstream.seen) == 1)
    second = asyncio.create_task(env.post(token, body))
    await until(lambda: env.proxy.waiting == 1)
    assert not env.tokens.exhausted("r1")
    gate.set()
    await (await first).read()
    # woken by the settlement, not by the 120-second limit
    refused = await asyncio.wait_for(second, 5)
    assert refused.status == 403
    assert (await refused.json())["error"]["message"] == FINAL_DUE
    assert not env.tokens.exhausted("r1") and env.tokens.final_due("r1")
    assert len(env.upstream.seen) == 1
    assert [r["state"] for r in env.rows()] == ["incomplete"]


async def test_a_call_waits_at_most_the_limit_then_is_final_due(
    tmp_path, upstream, aiohttp_server, aiohttp_client
):
    env = await start(
        tmp_path, upstream, aiohttp_server, aiohttp_client, wait_seconds=0.3
    )
    assert proxy.WAIT_FOR_SETTLEMENT == 120
    gate = asyncio.Event()
    env.upstream.respond = chunks(stream(), gate=gate)
    body = msg(max_tokens=100_000, stream=True)
    token = env.token(budget=1.5)
    first = asyncio.create_task(env.post(token, body))
    await until(lambda: len(env.upstream.seen) == 1)
    started = time.monotonic()
    second = await env.post(token, body)  # nothing settles meanwhile
    assert time.monotonic() - started >= 0.3
    assert second.status == 403
    assert (await second.json())["error"]["message"] == FINAL_DUE
    assert not env.tokens.exhausted("r1") and env.tokens.final_due("r1")
    assert env.proxy.waiting == 0
    gate.set()
    resp = await first
    assert resp.status == 200
    await resp.read()
    assert len(env.upstream.seen) == 1


async def test_a_waiting_call_wakes_when_another_settlement_overruns(env):
    # the first answer is priced above its reservation: the review latches
    # while the second waits, and the second is refused at once
    gate = asyncio.Event()

    async def dearer(request, body):
        await gate.wait()
        message = json_message(
            model="claude-fable-5-2", input_tokens=10_000, output_tokens=2_000
        )
        return web.json_response(message)

    env.upstream.respond = dearer
    token = env.token(budget=0.1)
    cheap = msg(model="claude-haiku-5-5", max_tokens=1000)
    first = asyncio.create_task(env.post(token, cheap))
    await until(lambda: len(env.upstream.seen) == 1)
    # ~0.0999: fits alone, not beside the first call's ~0.0005 reservation
    second = asyncio.create_task(env.post(token, msg(max_tokens=9_950)))
    await until(lambda: env.proxy.waiting == 1)
    gate.set()
    await (await first).read()
    assert (await asyncio.wait_for(second, 5)).status == 403
    assert env.tokens.exhausted("r1")
    assert len(env.upstream.seen) == 1


async def test_queued_calls_without_a_reservation_are_not_waited_for(env):
    """A call that does not fit waits only for calls that hold a reservation:
    one queued behind the review's lock is not one of them."""
    token = env.token(budget=0.5)
    ledger = env.ledger
    queued = ledger.start_call("r1", proxy.MESSAGES)  # row, no reservation
    started = time.monotonic()
    resp = await env.post(token, msg(max_tokens=100_000))
    assert resp.status == 403
    assert time.monotonic() - started < 5
    assert env.tokens.final_due("r1") and not env.tokens.exhausted("r1")
    ledger.discard(queued)


def gated_calls(env: Env) -> list[asyncio.Event]:
    """Each forwarded call streams once its own gate (by arrival) opens."""
    gates = [asyncio.Event() for _ in range(5)]

    async def respond(request, body):
        gate = gates[len(env.upstream.seen) - 1]
        return await chunks(stream(), gate=gate)(request, body)

    env.upstream.respond = respond
    return gates


async def test_each_wait_counts_from_its_own_arrival(
    tmp_path, upstream, aiohttp_server, aiohttp_client
):
    """Gate r1: time spent behind another waiter used to escape the limit
    (0.6 s became 1 s)."""
    env = await start(
        tmp_path, upstream, aiohttp_server, aiohttp_client, wait_seconds=0.6
    )
    gates = gated_calls(env)
    body = msg(max_tokens=100_000, stream=True)  # worst case ~1.0 USD each
    token = env.token(budget=1.5)
    a = asyncio.create_task(env.post(token, body))
    await until(lambda: len(env.upstream.seen) == 1)
    b = asyncio.create_task(env.post(token, body))
    c_started = time.monotonic()
    c = asyncio.create_task(env.post(token, body))
    await until(lambda: env.proxy.waiting == 2)
    await asyncio.sleep(0.35)
    gates[0].set()  # a settles cheaply: b fits; c still does not
    await (await a).read()
    await until(lambda: len(env.upstream.seen) == 2)
    refused = await c
    assert refused.status == 403
    assert time.monotonic() - c_started < 0.6 + 0.2
    assert env.tokens.final_due("r1") and not env.tokens.exhausted("r1")
    gates[1].set()
    assert (await b).status == 200


async def test_a_token_revoked_while_waiting_is_stale_not_latched(
    tmp_path, upstream, aiohttp_server, aiohttp_client
):
    env = await start(
        tmp_path, upstream, aiohttp_server, aiohttp_client, wait_seconds=0.3
    )
    gates = gated_calls(env)
    body = msg(max_tokens=100_000, stream=True)
    token = env.token(budget=1.5)
    a = asyncio.create_task(env.post(token, body))
    await until(lambda: len(env.upstream.seen) == 1)
    b = asyncio.create_task(env.post(token, body))
    await until(lambda: env.proxy.waiting == 1)
    env.tokens.revoke("r1")
    stale = await b
    assert stale.status == 401
    assert not env.tokens.exhausted("r1")
    gates[0].set()
    await (await a).read()


def settled_call(book: Ledger, review_id: str, cost: float) -> int:
    call = book.start_call(review_id, proxy.MESSAGES)
    book.settle(
        call,
        state="settled",
        http_status=200,
        model=None,
        request_id=None,
        usage=Usage(),
        cost_usd=cost,
    )
    return call


async def test_a_call_that_fits_exactly_is_forwarded(env):
    """Gate r1: 0.989604 committed + a 0.010396 worst case = 1 exactly; float
    arithmetic refused it and latched the review."""
    raw = json.dumps(msg()).encode()
    assert len(raw) == 99
    worst = worst_case_usd(
        "claude-sonnet-5-5",
        body_bytes=99,
        max_tokens=1000,
        web_search_uses=0,
        prices=env.cfg.prices,
    )
    assert str(worst) == "0.010396"
    token = env.token(budget=1.0)
    settled_call(env.ledger, "r1", 0.989604)
    resp = await env.post(token, raw)
    assert resp.status == 200
    await resp.read()
    assert not env.tokens.exhausted("r1")
    # a micro-dollar more does not fit, and nothing else is in flight
    other = env.token("r2", budget=1.0)
    settled_call(env.ledger, "r2", 0.989605)
    assert (await env.post(other, raw)).status == 403
    assert env.tokens.final_due("r2") and not env.tokens.exhausted("r2")


async def test_an_exactly_affordable_call_priced_in_decimal_is_forwarded(env):
    """Gate r2: 0.998018 committed + 98 bytes and 159 output tokens (0.001982)
    priced at 0.0019820000000000003 as floats, and latched a 1.00 review."""
    raw = json.dumps(
        {
            "model": "claude-sonnet-5-5",
            "max_tokens": 159,
            "messages": [{"role": "user", "content": "hi"}],
        }
    ).encode()
    assert len(raw) == 98
    token = env.token(budget=1.0)
    settled_call(env.ledger, "r1", 0.998018)
    resp = await env.post(token, raw)
    assert resp.status == 200
    await resp.read()
    assert not env.tokens.exhausted("r1")
    (_, row) = env.rows()
    assert row["reserved_usd"] == 0.001982


def test_a_settlement_exactly_at_the_budget_does_not_latch(tmp_path):
    """Gate r1: 0.1 + 0.2 is 0.30000000000000004 as floats."""
    state = State(tmp_path / "db.sqlite3")
    TokenStore(state).issue("r1", budget_usd=0.3, ttl_seconds=60)
    book = Ledger(state)
    settled_call(book, "r1", 0.1)
    settled_call(book, "r1", 0.2)
    assert not TokenStore(state).exhausted("r1")
    settled_call(book, "r1", 0.000001)
    assert TokenStore(state).exhausted("r1")


def test_an_overrunning_settlement_latches_in_the_same_transaction(tmp_path):
    """Gate r1: the stamp used to follow the settlement's commit; a crash in
    between left the review over budget and unlatched."""
    state = State(tmp_path / "db.sqlite3")
    TokenStore(state).issue("r1", budget_usd=0.1, ttl_seconds=60)
    book = Ledger(state)
    call = book.start_call("r1", proxy.MESSAGES)
    book.reserve(call, 0.01)
    commits = []
    state.db.set_trace_callback(
        lambda sql: commits.append(sql) if sql.strip().upper() == "COMMIT" else None
    )
    book.settle(
        call,
        state="settled",
        http_status=200,
        model=None,
        request_id=None,
        usage=Usage(),
        cost_usd=0.2,
    )
    state.db.set_trace_callback(None)
    assert len(commits) == 1
    assert TokenStore(state).exhausted("r1")


async def test_startup_latches_a_review_left_over_its_budget(
    tmp_path, upstream, aiohttp_server, aiohttp_client
):
    cfg = make_cfg(tmp_path, upstream.url)
    state = State(cfg.db_path)
    TokenStore(state).issue("r1", budget_usd=0.1, ttl_seconds=600)
    TokenStore(state).issue("r2", budget_usd=0.3, ttl_seconds=600)
    with state.db:  # as a crash between settlement and stamp left it
        for review, cost in (("r1", 0.2), ("r2", 0.1), ("r2", 0.2)):
            state.db.execute(
                "INSERT INTO calls (review_id, endpoint, state, started_at,"
                " cost_usd) VALUES (?, '/v1/messages', 'settled', ?, ?)",
                (review, "2026-11-19T10:00:00+00:00", cost),
            )
    env = await start(tmp_path, upstream, aiohttp_server, aiohttp_client)
    assert env.tokens.exhausted("r1")
    assert not env.tokens.exhausted("r2")


async def test_the_latch_survives_a_proxy_restart(env):
    token = env.token(budget=0.5)
    env.tokens.mark_exhausted("r1")
    assert (await env.post(token, msg(max_tokens=10))).status == 403
    state = State(env.cfg.db_path)  # what a restarted proxy opens
    hooks = proxy.BudgetHooks(
        Ledger(state), env.cfg.prices, TokenStore(state), env.cfg.review
    )
    info = TokenStore(state).lookup(token)
    refusal = hooks.admit(1, info, proxy.MESSAGES, msg(max_tokens=1), 100)
    assert refusal == proxy.Refusal(403, "permission_error", SPENDING_LIMIT)


async def test_an_over_limit_settlement_latches_the_review(env):
    # the request names a cheap model; the answer is priced at its own model
    async def dearer(request, body):
        message = json_message(
            model="claude-fable-5-2", input_tokens=10_000, output_tokens=2_000
        )
        return web.json_response(message)

    env.upstream.respond = dearer
    token = env.token(budget=0.05)
    resp = await env.post(token, msg(model="claude-haiku-5-5", max_tokens=1000))
    assert resp.status == 200
    await resp.read()
    (row,) = env.rows()
    assert row["cost_usd"] == pytest.approx(0.16)
    assert row["cost_usd"] > row["reserved_usd"]
    assert env.tokens.exhausted("r1")
    later = await env.post(token, msg(model="claude-haiku-5-5", max_tokens=10))
    assert later.status == 403
    assert len(env.upstream.seen) == 1


async def test_a_settlement_within_the_budget_leaves_no_latch(env):
    token = env.token(budget=0.5)
    for _ in range(2):
        resp = await env.post(token, msg(max_tokens=1000))
        assert resp.status == 200
        await resp.read()
    assert not env.tokens.exhausted("r1")


async def test_a_refusal_for_another_reason_leaves_no_latch(env):
    token = env.token(budget=0.5)
    unbounded = await env.post(token, msg(speed="fast"))
    assert unbounded.status == 400
    no_limit = await env.post(token, {**msg(), "max_tokens": "many"})
    assert no_limit.status == 400
    env.tokens.revoke("r1")
    stale = await env.post(token, msg(max_tokens=100_000))
    assert stale.status == 401
    assert not env.tokens.exhausted("r1")
    hooks = proxy.BudgetHooks(env.ledger, env.cfg.prices, env.tokens, env.cfg.review)
    info = TokenInfo("r1", 0.5, datetime.now(UTC) + timedelta(hours=1))
    bad = {**msg(), "max_tokens": None}
    assert hooks.admit(1, info, proxy.MESSAGES, bad, 10).status == 400
    assert not env.tokens.exhausted("r1")


# --- AC3: routes -------------------------------------------------------------


async def test_hello_needs_no_token_and_no_upstream(env):
    resp = await env.client.head("/api/hello")
    assert resp.status == 200
    assert await resp.read() == b""
    assert env.upstream.seen == []


@pytest.mark.parametrize(
    ("method", "path", "status", "kind"),
    [
        ("GET", "/api/hello", 405, "invalid_request_error"),
        ("GET", "/v1/messages", 405, "invalid_request_error"),
        ("POST", "/v1/models", 404, "not_found_error"),
        ("GET", "/v1/models", 404, "not_found_error"),
        ("POST", "/v1/messages/", 404, "not_found_error"),
        ("POST", "/v1/messages/batches", 404, "not_found_error"),
        ("POST", "/v1/messages?beta=false", 400, "invalid_request_error"),
        ("POST", "/v1/messages?beta=true&x=1", 400, "invalid_request_error"),
        ("POST", "/v1/messages/count_tokens?a=b", 400, "invalid_request_error"),
    ],
)
async def test_routes_outside_the_allowlist(env, method, path, status, kind):
    resp = await env.client.request(
        method, path, headers={"Authorization": f"Bearer {env.token()}"}, data=b"{}"
    )
    assert resp.status == status
    assert await error_of(resp) == kind
    assert env.upstream.seen == []


@pytest.mark.parametrize(
    "path",
    [
        "/v1/messages",
        "/v1/messages?beta=true",
        "/v1/messages/count_tokens",
        "/v1/messages/count_tokens?beta=true",
    ],
)
async def test_allowed_routes_reach_the_same_upstream_path(env, path):
    resp = await env.post(env.token(), path=path)
    assert resp.status == 200
    assert env.upstream.seen[0].path_qs == path


async def test_upstream_redirects_are_relayed_not_followed(env):
    async def redirect(request, body):
        raise web.HTTPTemporaryRedirect("/elsewhere")

    env.upstream.respond = redirect
    resp = await env.client.post(
        "/v1/messages",
        data=json.dumps(msg()),
        headers={"Authorization": f"Bearer {env.token()}"},
        allow_redirects=False,
    )
    assert resp.status == 307
    assert resp.headers["Location"] == "/elsewhere"
    assert [s.path_qs for s in env.upstream.seen] == ["/v1/messages"]
    (row,) = env.rows()
    assert (row["state"], row["http_status"], row["cost_usd"]) == ("settled", 307, 0)


# --- AC4: auth swap and headers ----------------------------------------------


async def test_client_can_change_neither_destination_nor_workspace(env):
    token = env.token()
    resp = await env.post(
        token,
        headers={
            "Host": "evil.example",
            "x-api-key": token,
            "anthropic-workspace-id": "wrkspc_other",
            "anthropic-beta": BETAS,
            "x-claude-code-session-id": "sess-1",
            "x-claude-code-agent-id": "agent_2",
            "User-Agent": "claude-cli/2.1.328 (external, cli)",
            "Accept": "application/json",
            "Cookie": "a=b",
            "X-Forwarded-Host": "evil.example",
            "Connection": "keep-alive",
            "Proxy-Authorization": "Basic eA==",
            "Accept-Encoding": "gzip, br",
        },
    )
    assert resp.status == 200
    (seen,) = env.upstream.seen
    h = seen.headers
    assert h.getall("Authorization") == [f"Bearer {FAKE_KEY}"]
    assert h["Host"] == env.upstream.url.split("//")[1]
    assert h["Accept-Encoding"] == "identity"
    assert h["anthropic-beta"] == BETAS
    assert h["anthropic-version"] == "2023-06-01"
    assert h["x-claude-code-session-id"] == "sess-1"
    assert h["x-claude-code-agent-id"] == "agent_2"
    assert h["User-Agent"] == "claude-cli/2.1.328 (external, cli)"
    assert h["Accept"] == "application/json"
    assert h["Content-Type"] == "application/json"
    for gone in (
        "anthropic-workspace-id",
        "x-api-key",
        "Cookie",
        "X-Forwarded-Host",
        "Proxy-Authorization",
    ):
        assert gone not in h
    (row,) = env.rows()
    assert (row["session_id"], row["agent_id"]) == ("sess-1", "agent_2")


@pytest.mark.parametrize("gzipped", [True, False])
async def test_compressed_request_bodies_are_refused(env, caplog, gzipped):
    raw = json.dumps(msg()).encode()
    body = gzip.compress(raw) if gzipped else raw
    resp = await env.post(env.token(), body, headers={"Content-Encoding": "gzip"})
    assert resp.status == 415
    assert await error_of(resp) == "invalid_request_error"
    assert env.upstream.seen == []
    assert not [r for r in caplog.records if r.levelno >= logging.ERROR]
    ok = await env.post(env.token(), headers={"Content-Encoding": "identity"})
    assert ok.status == 200


async def test_proxy_refuses_to_start_without_prices_or_a_private_key(
    tmp_path, upstream
):
    state = State(":memory:")
    with pytest.raises(ValueError, match="prices"):
        proxy.create_app(make_cfg(tmp_path, upstream.url, prices=False), state)
    cfg = make_cfg(tmp_path, upstream.url)
    (cfg.secrets_dir / "anthropic.key").chmod(0o640)
    with pytest.raises(SecretFileError):
        proxy.create_app(cfg, state)
    (cfg.secrets_dir / "anthropic.key").write_text("\n")
    (cfg.secrets_dir / "anthropic.key").chmod(0o600)
    with pytest.raises(SecretFileError):
        proxy.create_app(cfg, state)


# --- AC5: exact relay and usage ----------------------------------------------


async def test_stream_split_anywhere_is_relayed_identically_and_metered(env):
    parts = stream(
        deltas=(
            {"output_tokens": 20, "input_tokens": None},
            {"output_tokens": 50, "input_tokens": 400},
        ),
        middle=(sse("brand_new_event", {"type": "brand_new_event"}),),
    )
    whole = b"".join(parts)
    pieces = [whole[i : i + 7] for i in range(0, len(whole), 7)]
    env.upstream.respond = chunks(pieces)
    resp = await env.post(env.token(), msg(stream=True))
    assert resp.status == 200
    assert resp.headers["Content-Type"] == "text/event-stream"
    assert resp.headers["request-id"] == "req_up_1"
    assert await resp.read() == whole
    (row,) = env.rows()
    assert row["state"] == "settled"
    assert row["request_id"] == "req_up_1"
    assert (row["input_tokens"], row["output_tokens"]) == (400, 50)
    assert (row["cache_write_5m_tokens"], row["cache_write_1h_tokens"]) == (1000, 2000)
    assert row["cache_read_tokens"] == 5000
    expected = (400 * 2 + 1000 * 2.5 + 2000 * 4 + 5000 * 0.1 + 50 * 10) / 1e6
    assert row["cost_usd"] == pytest.approx(expected)


async def test_first_event_reaches_the_client_before_upstream_finishes(env):
    gate = asyncio.Event()
    parts = stream()
    env.upstream.respond = chunks(parts, gate=gate)
    resp = await env.post(env.token(), msg(stream=True))
    first = await asyncio.wait_for(resp.content.readuntil(b"\n\n"), 5)
    assert first == parts[0]
    assert env.rows()[0]["state"] == "pending"
    gate.set()
    rest = await resp.read()
    assert first + rest == b"".join(parts)


async def test_error_event_after_200_makes_the_call_incomplete(env):
    error = sse(
        "error",
        {"type": "error", "error": {"type": "overloaded_error", "message": "x"}},
    )
    env.upstream.respond = chunks(stream(stop=False)[:3] + [error])
    resp = await env.post(env.token(), msg(max_tokens=100_000, stream=True))
    assert resp.status == 200
    await resp.read()
    (row,) = env.rows()
    assert row["state"] == "incomplete"
    # story 3.7: the usage seen, with the floor for output never seen
    assert (row["input_tokens"], row["output_tokens"]) == (100, FLOOR)
    assert row["cost_usd"] == pytest.approx(START_INPUT_USD + FLOOR * 10 / 1e6)
    assert row["cost_usd"] < row["reserved_usd"]


async def test_garbled_usage_makes_the_call_incomplete(env):
    parts = stream()
    parts[0] = b"event: message_start\ndata: {not json\n\n"
    env.upstream.respond = chunks(parts)
    resp = await env.post(env.token(), msg(stream=True))
    await resp.read()
    (row,) = env.rows()
    assert row["state"] == "incomplete"
    assert row["cost_usd"] == pytest.approx(row["reserved_usd"])


async def test_a_200_json_answer_without_usage_keeps_its_reservation(env):
    async def respond(request, body):
        return web.json_response({"type": "message", "model": "claude-sonnet-5-5"})

    env.upstream.respond = respond
    resp = await env.post(env.token())
    assert resp.status == 200
    (row,) = env.rows()
    assert (row["state"], row["http_status"]) == ("incomplete", 200)
    assert row["cost_usd"] == pytest.approx(row["reserved_usd"])


async def test_json_answer_is_relayed_unchanged_and_priced_by_its_model(env):
    answer = json.dumps(
        json_message(
            model="claude-haiku-4-5-20251001", input_tokens=1000, output_tokens=100
        ),
        indent=1,
    ).encode()

    async def respond(request, body):
        return web.Response(
            body=answer,
            content_type="application/json",
            headers={"request-id": "req_j"},
        )

    env.upstream.respond = respond
    resp = await env.post(env.token(), msg(model="claude-opus-5-5"))
    assert await resp.read() == answer
    (row,) = env.rows()
    assert (row["state"], row["model"], row["request_id"]) == (
        "settled",
        "claude-haiku-4-5-20251001",
        "req_j",
    )
    assert row["cost_usd"] == pytest.approx((1000 * 1 + 100 * 5) / 1e6)


async def test_success_without_a_provider_model_leaves_the_ledger_model_empty(env):
    answer = json_message(input_tokens=1000, output_tokens=100)
    del answer["model"]

    async def respond(request, body):
        return web.json_response(answer)

    env.upstream.respond = respond
    response = await env.post(env.token(), msg(model="claude-opus-5-5"))
    assert await response.json() == answer
    (row,) = env.rows()
    assert row["state"] == "settled"
    assert row["model"] is None


@pytest.mark.parametrize("status", [400, 401, 403, 413, 429, 500, 529])
async def test_upstream_errors_are_relayed_unchanged_and_cost_nothing(env, status):
    error = b'{"type":"error","error":{"type":"api_error","message":"No"}}'

    async def respond(request, body):
        return web.Response(
            status=status,
            body=error,
            content_type="application/json",
            headers={"request-id": "req_e"},
        )

    env.upstream.respond = respond
    resp = await env.post(env.token())
    assert resp.status == status
    assert await resp.read() == error
    assert resp.headers["request-id"] == "req_e"
    (row,) = env.rows()
    # an error answer processed no tokens: settled at 0, reservation released
    assert (row["state"], row["http_status"]) == ("settled", status)
    assert (row["cost_usd"], row["request_id"]) == (0, "req_e")
    assert row["model"] is None
    assert row["reserved_usd"] > 0


async def test_count_tokens_is_settled_free(env):
    env.upstream.count = count_42
    resp = await env.post(
        env.token(),
        {"model": "claude-sonnet-5-5", "messages": []},
        path="/v1/messages/count_tokens?beta=true",
    )
    assert resp.status == 200
    assert await resp.json() == {"input_tokens": 42}
    (row,) = env.rows()
    assert (row["state"], row["cost_usd"], row["reserved_usd"]) == ("settled", 0, 0)
    assert row["model"] is None


# --- AC6: rows that survive a crash ------------------------------------------


async def test_startup_turns_pending_rows_incomplete(
    tmp_path, upstream, aiohttp_server, aiohttp_client
):
    cfg = make_cfg(tmp_path, upstream.url)
    book = Ledger(State(cfg.db_path))
    crashed = book.start_call("r1", proxy.MESSAGES)
    book.reserve(crashed, 0.6)
    env = await start(tmp_path, upstream, aiohttp_server, aiohttp_client)
    row = env.ledger.row(crashed)
    assert (row["state"], row["cost_usd"]) == ("incomplete", pytest.approx(0.6))


async def test_two_concurrent_calls_of_one_review_get_their_own_rows(env):
    gate = asyncio.Event()
    env.upstream.respond = chunks(stream(), gate=gate)
    token = env.token()
    calls = [
        asyncio.create_task(
            env.post(
                token,
                msg(stream=True),
                headers={
                    "x-claude-code-session-id": "s1",
                    "x-claude-code-agent-id": agent,
                },
            )
        )
        for agent in ("main", "bad agent id")
    ]
    await until(lambda: len(env.upstream.seen) == 2)
    assert [r["state"] for r in env.rows()] == ["pending", "pending"]
    gate.set()
    for task in calls:
        await (await task).read()
    rows = env.rows()
    assert [r["state"] for r in rows] == ["settled", "settled"]
    assert sorted(str(r["agent_id"]) for r in rows) == ["None", "main"]
    assert {r["session_id"] for r in rows} == {"s1"}
    assert rows[0]["cost_usd"] == pytest.approx(rows[1]["cost_usd"])
    assert rows[0]["cost_usd"] > 0


# --- AC8: nothing sensitive in logs ------------------------------------------


async def test_no_secret_or_payload_reaches_the_logs(env, caplog):
    caplog.set_level(logging.DEBUG)
    token = env.token()
    body = msg(messages=[{"role": "user", "content": SENTINEL}], stream=True)
    resp = await env.post(token, body, headers={"x-claude-code-note": SENTINEL})
    assert resp.status == 200
    await resp.read()
    resp = await env.post(token, path=f"/v1/messages?beta={SENTINEL}")
    assert resp.status == 400
    resp = await env.post(SENTINEL)
    assert resp.status == 401
    resp = await env.post(token, msg(model=SENTINEL))
    await resp.read()
    assert caplog.records, "the proxy logs its calls"
    for record in caplog.records:
        text = record.getMessage() + str(record.exc_text or "")
        for secret in (SENTINEL, FAKE_KEY, token):
            assert secret not in text


async def test_a_client_model_never_reaches_the_logs(env, caplog):
    caplog.set_level(logging.DEBUG)
    # usage without message_start: no response model to price by
    parts = [sse("message_delta", {"type": "message_delta", "usage": START_USAGE})]
    env.upstream.respond = chunks(parts)
    resp = await env.post(env.token(), msg(model=SENTINEL, stream=True))
    await resp.read()
    (row,) = env.rows()
    assert row["state"] == "incomplete"
    assert SENTINEL not in caplog.text


async def test_unreachable_upstream_is_a_502_without_the_key_in_logs(
    tmp_path, aiohttp_server, aiohttp_client, caplog
):
    caplog.set_level(logging.DEBUG)
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    dead = Upstream(url=f"http://127.0.0.1:{port}")
    env = await start(tmp_path, dead, aiohttp_server, aiohttp_client)
    resp = await env.post(env.token())
    assert resp.status == 502
    assert await error_of(resp) == "api_error"
    (row,) = env.rows()
    # nothing reached the API: no money spent
    assert (row["state"], row["cost_usd"]) == ("settled", 0)
    assert FAKE_KEY not in caplog.text


# --- AC9: robustness ---------------------------------------------------------


def test_upstream_timeouts():
    assert proxy.UPSTREAM_TIMEOUT.connect == 10
    assert proxy.UPSTREAM_TIMEOUT.sock_read == 600
    assert proxy.UPSTREAM_TIMEOUT.total is None


async def test_client_leaving_cancels_upstream_and_others_keep_working(env):
    cancelled = asyncio.Event()

    async def hang(request, body):
        resp = web.StreamResponse(headers={"Content-Type": "text/event-stream"})
        await resp.prepare(request)
        await resp.write(stream()[0])
        try:
            await asyncio.sleep(60)
        except asyncio.CancelledError:
            cancelled.set()
            raise
        return resp

    env.upstream.respond = hang
    resp = await env.post(env.token("r1"), msg(stream=True))
    await resp.content.readuntil(b"\n\n")
    resp.close()
    await asyncio.wait_for(cancelled.wait(), 5)
    await until(lambda: env.rows()[0]["state"] != "pending")
    (row,) = env.rows()
    assert row["state"] == "incomplete"
    assert row["input_tokens"] == 100
    env.upstream.respond = default_respond
    other = await env.post(env.token("r2"))
    assert other.status == 200


async def test_upstream_read_timeout(
    tmp_path, upstream, aiohttp_server, aiohttp_client
):
    env = await start(
        tmp_path,
        upstream,
        aiohttp_server,
        aiohttp_client,
        timeout=aiohttp.ClientTimeout(total=None, connect=1, sock_read=0.2),
    )

    async def slow_headers(request, body):
        await asyncio.sleep(2)
        return web.json_response(json_message())

    env.upstream.respond = slow_headers
    resp = await env.post(env.token("r1"))
    assert resp.status == 504
    assert env.rows()[0]["state"] == "incomplete"

    env.upstream.respond = chunks(stream(), gate=asyncio.Event())  # never released
    resp = await env.post(env.token("r2"), msg(stream=True))
    assert resp.status == 200
    with pytest.raises(aiohttp.ClientPayloadError):
        await resp.read()
    await until(lambda: env.rows()[1]["state"] != "pending")
    assert env.rows()[1]["state"] == "incomplete"


# --- AC10: CLI ---------------------------------------------------------------


def _config_file(tmp_path: Path, upstream_url: str = "https://api.anthropic.com"):
    cfg = make_cfg(tmp_path, upstream_url)
    raw = yaml.safe_load(Path("config/columba.yaml").read_text())
    raw["state_dir"] = str(cfg.state_dir)
    path = tmp_path / "columba.yaml"
    path.write_text(yaml.safe_dump(raw))
    return path, cfg


def test_cli_proxy_serves_with_the_config(tmp_path, monkeypatch):
    from columba import cli

    path, cfg = _config_file(tmp_path)
    monkeypatch.setenv("COLUMBA_SECRETS_DIR", str(cfg.secrets_dir))
    served = []
    monkeypatch.setattr(proxy, "serve", lambda c: served.append(c))
    assert cli.main(["--config", str(path), "proxy"]) == 0
    (got,) = served
    assert (got.proxy.listen_host, got.proxy.listen_port) == ("127.0.0.1", 8788)
    assert got.secrets_dir == cfg.secrets_dir


def test_cli_proxy_refusing_to_start_is_an_error(tmp_path, monkeypatch, capsys):
    from columba import cli

    path, cfg = _config_file(tmp_path)
    monkeypatch.setenv("COLUMBA_SECRETS_DIR", str(cfg.secrets_dir))
    (cfg.secrets_dir / "anthropic.key").chmod(0o644)
    assert cli.main(["--config", str(path), "proxy"]) == 1
    assert FAKE_KEY not in capsys.readouterr().out


def test_cli_spend_shows_settled_and_incomplete_apart(tmp_path, capsys):
    from columba import cli

    path, cfg = _config_file(tmp_path)
    book = Ledger(State(cfg.db_path))
    a = book.start_call("acme/site#7@abc1234", proxy.MESSAGES)
    book.settle(
        a,
        state="settled",
        http_status=200,
        model="claude-sonnet-5-5",
        request_id="req_1",
        usage=Usage(),
        cost_usd=0.125,
    )
    b = book.start_call("acme/site#7@abc1234", proxy.MESSAGES)
    book.reserve(b, 0.5)
    book.recover_pending()
    c = book.start_call("acme/site#8@def5678", proxy.MESSAGES)
    book.settle(
        c,
        state="settled",
        http_status=200,
        model="claude-sonnet-5-5",
        request_id="req_2",
        usage=Usage(),
        cost_usd=0.25,
    )
    assert cli.main(["--config", str(path), "spend"]) == 0
    out = capsys.readouterr().out
    lines = {line.split()[0]: line.split()[1:] for line in out.splitlines()[2:]}
    assert lines["acme/site#7@abc1234"] == ["2", "0.1250", "0.5000"]
    assert lines["acme/site#8@def5678"] == ["1", "0.2500", "0.0000"]
    assert lines["total"] == ["3", "0.3750", "0.5000"]


def test_cli_spend_with_no_calls(tmp_path, capsys):
    from columba import cli

    path, _ = _config_file(tmp_path)
    assert cli.main(["--config", str(path), "spend"]) == 0
    assert "no calls" in capsys.readouterr().out


# --- gate review round 1 -------------------------------------------------------


def sent_worst(env: Env, *, max_tokens: int, uses: int = 0) -> float:
    """The reservation as stored: the exact worst case, up to the micro-dollar."""
    worst = worst_case_usd(
        "claude-sonnet-5-5",
        body_bytes=len(env.upstream.seen[0].body),
        max_tokens=max_tokens,
        web_search_uses=uses,
        prices=env.cfg.prices,
    )
    return float(worst.quantize(Decimal("0.000001"), rounding="ROUND_CEILING"))


async def test_the_reservation_prices_the_exact_bytes_sent(env):
    gate = asyncio.Event()
    env.upstream.respond = chunks(stream(), gate=gate)
    body = msg(stream=True, system="é" * 500)
    raw = json.dumps(body, indent=4, ensure_ascii=False).encode()
    task = asyncio.create_task(env.post(env.token(), raw))
    await until(lambda: len(env.upstream.seen) == 1)
    assert env.upstream.seen[0].body == raw
    (row,) = env.rows()
    assert row["reserved_usd"] == pytest.approx(sent_worst(env, max_tokens=1000))
    gate.set()
    await (await task).read()


async def test_a_rewritten_body_is_priced_at_its_sent_bytes(env):
    gate = asyncio.Event()
    env.upstream.respond = chunks(stream(), gate=gate)
    tools = [{"type": "web_search_20250305", "name": "web_search"}]
    body = msg(stream=True, system="é" * 2000, tools=tools)
    task = asyncio.create_task(env.post(env.token(budget=5.0), body))
    await until(lambda: len(env.upstream.seen) == 1)
    assert json.loads(env.upstream.seen[0].body)["tools"][0]["max_uses"] == 5
    (row,) = env.rows()
    expected = sent_worst(env, max_tokens=1000, uses=5)
    assert row["reserved_usd"] == pytest.approx(expected)
    gate.set()
    await (await task).read()


@pytest.mark.parametrize("change", ["revoke", "expire", "replace"])
async def test_a_token_gone_stale_during_the_upload_is_refused(env, change):
    token = env.token("r1")
    looked_up = asyncio.Event()
    real_lookup = env.proxy.tokens.lookup

    def spy(value):
        looked_up.set()
        return real_lookup(value)

    env.proxy.tokens.lookup = spy
    release = asyncio.Event()
    raw = json.dumps(msg()).encode()

    async def upload():
        yield raw[:10]
        await release.wait()
        yield raw[10:]

    task = asyncio.create_task(
        env.client.post(
            "/v1/messages",
            data=upload(),
            headers={"Authorization": f"Bearer {token}"},
        )
    )
    await asyncio.wait_for(looked_up.wait(), 5)
    if change == "revoke":
        env.tokens.revoke("r1")
    elif change == "expire":
        env.state.db.execute(
            "UPDATE proxy_tokens SET expires_at = '2020-01-01T00:00:00+00:00'"
        )
    else:
        env.token("r1", budget=50.0)
    release.set()
    resp = await task
    assert resp.status == 401
    assert await error_of(resp) == "authentication_error"
    assert env.upstream.seen == []
    assert env.rows() == []


def answer_with(usage: dict) -> Responder:
    async def respond(request, body):
        message = {**json_message(), "usage": usage}
        return web.json_response(message, headers={"request-id": "req_u"})

    return respond


@pytest.mark.parametrize(
    "usage",
    [
        {},
        {"input_tokens": None, "output_tokens": 5},
        {"output_tokens": 5},
        {"input_tokens": 5},
        {"iterations": [{"input_tokens": 5}], "input_tokens": 5, "output_tokens": 1},
    ],
)
async def test_an_answer_without_input_and_output_counts_keeps_its_reservation(
    env, usage
):
    env.upstream.respond = answer_with(usage)
    resp = await env.post(env.token())
    assert resp.status == 200
    await resp.read()
    (row,) = env.rows()
    assert row["state"] == "incomplete"
    assert row["cost_usd"] >= row["reserved_usd"] > 0


async def test_a_stream_without_input_count_keeps_its_reservation(env):
    env.upstream.respond = chunks(stream(start={"output_tokens": 1}))
    resp = await env.post(env.token(), msg(stream=True))
    await resp.read()
    (row,) = env.rows()
    assert row["state"] == "incomplete"
    assert row["cost_usd"] >= row["reserved_usd"] > 0


async def test_a_partial_cache_update_keeps_the_other_writes(env):
    start = {
        "input_tokens": 10,
        "output_tokens": 1,
        "cache_creation_input_tokens": 30,
        "cache_creation": {
            "ephemeral_5m_input_tokens": 0,
            "ephemeral_1h_input_tokens": 30,
        },
    }
    deltas = ({"output_tokens": 5, "cache_creation": {"ephemeral_5m_input_tokens": 0}},)
    env.upstream.respond = chunks(stream(start=start, deltas=deltas))
    resp = await env.post(env.token(), msg(stream=True))
    await resp.read()
    (row,) = env.rows()
    assert row["state"] == "settled"
    assert (row["cache_write_5m_tokens"], row["cache_write_1h_tokens"]) == (0, 30)


async def test_a_malformed_final_counter_keeps_the_known_ones(env):
    start = {"input_tokens": 10_000, "output_tokens": 1}
    deltas = ({"output_tokens": 5}, {"output_tokens": "x", "input_tokens": -1})
    env.upstream.respond = chunks(stream(start=start, deltas=deltas))
    resp = await env.post(env.token(), msg(stream=True))
    await resp.read()
    (row,) = env.rows()
    assert row["state"] == "incomplete"
    assert (row["input_tokens"], row["output_tokens"]) == (10_000, 5)
    observed = (10_000 * 2 + 5 * 10) / 1e6
    assert row["cost_usd"] == pytest.approx(max(observed, row["reserved_usd"]))
    assert row["cost_usd"] == pytest.approx(observed)


@pytest.mark.parametrize(
    "usage",
    [
        {"input_tokens": 2**63, "output_tokens": 5},
        {
            "input_tokens": 1,
            "output_tokens": 1,
            "iterations": [
                {"input_tokens": 2**52 + 1, "output_tokens": 1},
                {"input_tokens": 2**52 + 1, "output_tokens": 1},
            ],
        },
    ],
)
async def test_counts_out_of_range_finish_the_call_conservatively(env, usage):
    env.upstream.respond = answer_with(usage)
    resp = await env.post(env.token())
    assert resp.status == 200
    await resp.read()
    (row,) = env.rows()
    assert row["state"] == "incomplete"
    assert row["cost_usd"] >= row["reserved_usd"] > 0


async def test_a_second_proxy_on_the_same_database_refuses_to_start(
    tmp_path, upstream, aiohttp_server, aiohttp_client
):
    env = await start(tmp_path, upstream, aiohttp_server, aiohttp_client)
    gate = asyncio.Event()
    upstream.respond = chunks(stream(), gate=gate)
    task = asyncio.create_task(env.post(env.token(), msg(stream=True)))
    await until(lambda: len(upstream.seen) == 1)
    with pytest.raises(proxy.ProxyLockError):
        await start(tmp_path, upstream, aiohttp_server, aiohttp_client)
    assert env.rows()[0]["state"] == "pending"
    gate.set()
    await (await task).read()
    assert env.rows()[0]["state"] == "settled"


async def test_the_database_lock_is_released_at_shutdown(
    tmp_path, upstream, aiohttp_server, aiohttp_client
):
    env = await start(tmp_path, upstream, aiohttp_server, aiohttp_client)
    await env.client.close()
    again = await start(tmp_path, upstream, aiohttp_server, aiohttp_client)
    assert (await again.post(again.token())).status == 200


@pytest.mark.parametrize(
    "raw",
    [
        b"POST /v1/messages HTTP/1.1\r\nHost: x\r\nX-MARK\x01: y\r\n\r\n",
        b"POST /v1/messages HTTP/1.1\r\nHost: x\r\nMARK no colon\r\n\r\n",
        b"POST /v1/messages HTTP/1.1\r\nHost: x\r\nContent-Length: z-MARK\r\n\r\n",
    ],
)
async def test_http_protocol_errors_log_no_request_bytes(env, caplog, raw):
    caplog.set_level(logging.DEBUG)
    reader, writer = await asyncio.open_connection(
        env.client.server.host, env.client.server.port
    )
    writer.write(raw.replace(b"MARK", SENTINEL.encode()))
    await writer.drain()
    await asyncio.wait_for(reader.read(), 5)
    writer.close()
    assert any(r.name == "columba.proxy.http" for r in caplog.records)
    # caplog.text is the formatted output, exception text included
    assert SENTINEL not in caplog.text


async def test_every_content_coding_is_checked(env):
    headers = CIMultiDict(
        [
            ("Authorization", f"Bearer {env.token()}"),
            ("Content-Encoding", "identity"),
            ("Content-Encoding", "gzip"),
        ]
    )
    resp = await env.client.post(
        "/v1/messages", data=json.dumps(msg()), headers=headers
    )
    assert resp.status == 415
    headers = CIMultiDict(
        [
            ("Authorization", f"Bearer {env.token()}"),
            ("Content-Encoding", "identity, br"),
        ]
    )
    resp = await env.client.post(
        "/v1/messages", data=json.dumps(msg()), headers=headers
    )
    assert resp.status == 415
    assert env.upstream.seen == []


async def test_connection_nominated_headers_stop_at_each_hop(env):
    async def respond(request, body):
        return web.json_response(
            json_message(),
            headers={"Connection": "X-Hop-Up", "X-Hop-Up": "1", "X-Kept": "1"},
        )

    env.upstream.respond = respond
    resp = await env.post(
        env.token(),
        headers={
            "Connection": "keep-alive, anthropic-beta, X-Claude-Code-Hop",
            "anthropic-beta": BETAS,
            "x-claude-code-hop": "1",
            "x-claude-code-session-id": "s1",
        },
    )
    assert resp.status == 200
    (seen,) = env.upstream.seen
    assert "anthropic-beta" not in seen.headers
    assert "x-claude-code-hop" not in seen.headers
    assert seen.headers["x-claude-code-session-id"] == "s1"
    assert "X-Hop-Up" not in resp.headers
    assert resp.headers["X-Kept"] == "1"


def encoded(parts: list[bytes], coding: str) -> bytes:
    data = b"".join(parts)
    if coding == "gzip":
        return gzip.compress(data)
    return zlib.compress(data)


@pytest.mark.parametrize("coding", ["gzip", "deflate"])
async def test_a_compressed_json_answer_is_metered(env, coding):
    body = encoded([json.dumps(json_message()).encode()], coding)

    async def respond(request, _):
        return web.Response(
            body=body,
            headers={"Content-Type": "application/json", "Content-Encoding": coding},
        )

    env.upstream.respond = respond
    resp = await env.post(env.token())
    assert await resp.json() == json_message()
    (row,) = env.rows()
    assert row["state"] == "settled"
    assert (row["input_tokens"], row["output_tokens"]) == (10, 5)


async def test_a_compressed_stream_is_metered(env):
    data = encoded(stream(), "gzip")
    pieces = [data[i : i + 50] for i in range(0, len(data), 50)]
    env.upstream.respond = chunks(pieces, **{"Content-Encoding": "gzip"})
    resp = await env.post(env.token(), msg(stream=True))
    assert await resp.read() == b"".join(stream())
    (row,) = env.rows()
    assert row["state"] == "settled"
    assert row["output_tokens"] == 50


async def test_an_unknown_answer_coding_keeps_the_reservation(env):
    async def respond(request, _):
        return web.Response(
            body=b"\x00\x01opaque",
            headers={"Content-Type": "application/json", "Content-Encoding": "br"},
        )

    env.upstream.respond = respond
    async with aiohttp.ClientSession(auto_decompress=False) as raw_client:
        resp = await raw_client.post(
            env.client.make_url("/v1/messages"),
            data=json.dumps(msg()),
            headers={"Authorization": f"Bearer {env.token()}"},
        )
        assert resp.status == 200
        assert await resp.read() == b"\x00\x01opaque"
    (row,) = env.rows()
    assert row["state"] == "incomplete"


async def test_a_json_answer_above_16_mib_is_metered(env):
    message = json_message(input_tokens=7, output_tokens=3)
    message["content"] = [{"type": "text", "text": "x" * (17 * 1024 * 1024)}]
    message["stop_reason"] = "max_tokens"
    body = json.dumps(message).encode()

    async def respond(request, _):
        return web.Response(body=body, content_type="application/json")

    env.upstream.respond = respond
    resp = await env.post(env.token())
    assert len(await resp.read()) == len(body)
    (row,) = env.rows()
    assert row["state"] == "settled"
    assert (row["input_tokens"], row["output_tokens"]) == (7, 3)


async def test_count_tokens_failures_are_free_with_their_status(
    tmp_path, upstream, aiohttp_server, aiohttp_client
):
    env = await start(
        tmp_path,
        upstream,
        aiohttp_server,
        aiohttp_client,
        timeout=aiohttp.ClientTimeout(total=None, connect=1, sock_read=0.2),
    )

    async def slow(request, body):
        await asyncio.sleep(2)
        return web.json_response({"input_tokens": 1})

    env.upstream.respond = slow
    env.upstream.count = None  # the client's own count_tokens call
    resp = await env.post(env.token(), {"messages": []}, path=proxy.COUNT_TOKENS)
    assert resp.status == 504
    (row,) = env.rows()
    assert (row["state"], row["http_status"], row["cost_usd"]) == ("settled", 504, 0)


def test_cli_proxy_refuses_to_start_while_another_holds_the_database(tmp_path):
    import fcntl
    import os

    from columba import cli

    path, cfg = _config_file(tmp_path)
    book = Ledger(State(cfg.db_path))
    live = book.start_call("r1", proxy.MESSAGES)
    book.reserve(live, 0.5)
    fd = os.open(proxy.lock_path(cfg.db_path), os.O_RDWR | os.O_CREAT, 0o600)
    fcntl.flock(fd, fcntl.LOCK_EX)
    try:
        code = cli.main(["--config", str(path), "proxy"])
    finally:
        os.close(fd)
    assert code == 1
    # the running proxy's live call was left alone
    assert book.row(live)["state"] == "pending"


# --- gate review round 2 -------------------------------------------------------


def json_outcome(raw: bytes, size: int | None = None) -> proxy.Outcome:
    reader = proxy.JsonUsage()
    size = size or len(raw) or 1
    for i in range(0, len(raw), size):
        reader.feed(raw[i : i + size])
    return reader.outcome()


GOOD_USAGE = {"input_tokens": 3, "output_tokens": 4}


@pytest.mark.parametrize("size", [1, 7, None])
def test_a_json_answer_is_read_whole_whatever_its_chunks(size):
    message = {**json_message(), "usage": GOOD_USAGE}
    raw = json.dumps(message).encode()
    got = json_outcome(raw, size)
    assert (got.complete, got.model, got.usage) == (
        True,
        "claude-sonnet-5-5",
        GOOD_USAGE,
    )


def test_a_usage_object_padded_with_whitespace_is_read():
    raw = (
        b'{"type": "message", "model": "claude-sonnet-5-5", "usage": {'
        + b" " * (1024 * 1024)
        + b'"input_tokens": 3, "output_tokens": 4}}'
    )
    assert json_outcome(raw, 4096).usage == GOOD_USAGE


@pytest.mark.parametrize(
    "raw",
    [
        # a mismatched closing delimiter
        b'{"type": "message", "usage": {"input_tokens": 3, "output_tokens": 4}]',
        # trailing garbage after the object
        b'{"type": "message", "usage": {"input_tokens": 3, "output_tokens": 4}} x',
        # an invalid value skipped by a scanner
        b'{"type": "message", "content": [tru], '
        b'"usage": {"input_tokens": 3, "output_tokens": 4}}',
        # cut right after the usage object
        b'{"type": "message", "usage": {"input_tokens": 3, "output_tokens": 4},',
        b"[1]",
    ],
)
def test_a_malformed_or_cut_json_answer_is_incomplete(raw):
    assert json_outcome(raw).complete is False


def test_a_json_answer_over_the_cap_is_incomplete(monkeypatch):
    monkeypatch.setattr(proxy, "_MAX_JSON", 1024)
    message = {**json_message(), "usage": GOOD_USAGE, "pad": "x" * 2048}
    assert json_outcome(json.dumps(message).encode(), 100).complete is False


async def test_a_cut_json_answer_keeps_its_reservation(env):
    raw = json.dumps({**json_message(), "usage": GOOD_USAGE}).encode()

    async def respond(request, body):
        resp = web.StreamResponse(headers={"Content-Type": "application/json"})
        await resp.prepare(request)
        await resp.write(raw[:-10])
        return resp

    env.upstream.respond = respond
    resp = await env.post(env.token())
    await resp.read()
    (row,) = env.rows()
    assert row["state"] == "incomplete"
    assert row["cost_usd"] == pytest.approx(row["reserved_usd"])


def sse_outcome(pieces: list[bytes]) -> proxy.Outcome:
    reader = proxy.SseUsage()
    for piece in pieces:
        reader.feed(piece)
    return reader.outcome()


def test_sse_accounting_does_not_depend_on_chunk_boundaries():
    broken = b"event: message_delta\ndata: {broken\n\n"
    parts = stream(
        start={"input_tokens": 5, "output_tokens": 2},
        middle=(broken,),
        deltas=({"input_tokens": 2000, "output_tokens": 50},),
    )
    raw = b"".join(parts)
    whole = sse_outcome([raw])
    assert whole.complete is False
    assert whole.usage == {"input_tokens": 2000, "output_tokens": 50}
    for i in range(1, len(raw)):
        assert sse_outcome([raw[:i], raw[i:]]) == whole, i
    assert sse_outcome([raw[i : i + 1] for i in range(len(raw))]) == whole


def test_an_overlong_sse_line_is_malformed_whatever_the_chunks(monkeypatch):
    monkeypatch.setattr(proxy, "_MAX_PENDING", 1000)
    long_delta = sse(
        "content_block_delta",
        {"type": "content_block_delta", "delta": {"text": "y" * 3000}},
    )
    raw = b"".join(stream(middle=(long_delta,)))
    assert max(len(line) for line in raw.split(b"\n") if b"yyy" not in line) < 1000
    whole = sse_outcome([raw])
    assert whole.complete is False
    assert whole.usage is not None and whole.usage["output_tokens"] == 50
    for size in (1, 5, 999, 1000, 1001, 3000):
        pieces = [raw[i : i + size] for i in range(0, len(raw), size)]
        assert sse_outcome(pieces) == whole, size


async def test_a_stream_cut_after_a_usage_event_keeps_that_usage(env):
    parts = stream(start={"input_tokens": 18_000, "output_tokens": 1}, stop=False) + [
        b"event: message_stop\nda"
    ]
    env.upstream.respond = chunks(parts)
    resp = await env.post(env.token(), msg(stream=True))
    await resp.read()
    (row,) = env.rows()
    assert row["state"] == "incomplete"
    assert (row["input_tokens"], row["output_tokens"]) == (18_000, FLOOR)
    assert row["cost_usd"] == pytest.approx((18_000 * 2 + FLOOR * 10) / 1e6)


async def test_cumulative_iterations_merge_by_position_and_field(env):
    start = {
        "input_tokens": 1,
        "output_tokens": 1,
        "iterations": [
            {
                "type": "message",
                "model": "claude-sonnet-5-5",
                "input_tokens": 10_000,
                "output_tokens": 1,
            }
        ],
    }
    deltas = ({"output_tokens": 5, "iterations": [{"output_tokens": 5}]},)
    env.upstream.respond = chunks(stream(start=start, deltas=deltas))
    resp = await env.post(env.token(), msg(stream=True))
    await resp.read()
    (row,) = env.rows()
    assert row["state"] == "settled"
    assert (row["input_tokens"], row["output_tokens"]) == (10_000, 5)
    assert row["cost_usd"] == pytest.approx((10_000 * 2 + 5 * 10) / 1e6)


async def test_a_multi_member_gzip_answer_is_metered(env):
    raw = json.dumps(json_message(input_tokens=7, output_tokens=3)).encode()
    body = gzip.compress(raw[:20]) + gzip.compress(raw[20:])

    async def respond(request, _):
        return web.Response(
            body=body,
            headers={"Content-Type": "application/json", "Content-Encoding": "gzip"},
        )

    env.upstream.respond = respond
    resp = await env.post(env.token())
    assert await resp.read() == raw
    (row,) = env.rows()
    assert row["state"] == "settled"
    assert (row["input_tokens"], row["output_tokens"]) == (7, 3)


def test_bytes_after_a_deflate_stream_fail_the_decoder():
    raw = json.dumps(json_message()).encode()
    reader = proxy.UsageReader("application/json", "deflate")
    reader.feed(zlib.compress(raw) + b"trailing")
    assert reader.outcome().complete is False


class RewritingHooks(proxy.BudgetHooks):
    """Turns a tool-schema default 1 into true: equal in Python, not in JSON."""

    def __init__(self, ledger, prices, tokens, review, *, flag: bool):
        super().__init__(ledger, prices, tokens, review)
        self.flag = flag
        self.admitted: list[tuple[dict, int]] = []

    def before_forward(self, call_id, review_id, endpoint, body):
        result = super().before_forward(call_id, review_id, endpoint, body)
        if isinstance(result, proxy.Refusal):
            return result
        prop = body["tools"][0]["input_schema"]["properties"]["x"]
        prop["default"] = True
        return proxy.Forward(body, rewritten=self.flag)

    def admit(self, call_id, token, endpoint, body, wire_bytes):
        # the documented five-argument hook (gate r2: it got HTTP 500)
        self.admitted.append((body, wire_bytes))
        return super().admit(call_id, token, endpoint, body, wire_bytes)


def schema_tool() -> dict:
    return {
        "name": "t",
        "input_schema": {"type": "object", "properties": {"x": {"default": 1}}},
    }


@pytest.mark.parametrize("flag", [True, False])
async def test_forward_and_admit_see_the_same_bytes(
    tmp_path, upstream, aiohttp_server, aiohttp_client, flag
):
    cfg = make_cfg(tmp_path, upstream.url)
    state = State(cfg.db_path)
    hooks = RewritingHooks(
        Ledger(state), cfg.prices, TokenStore(state), cfg.review, flag=flag
    )
    app = proxy.create_app(cfg, state, hooks=hooks)
    server = await aiohttp_server(app, **proxy.SERVER_KWARGS)
    env = Env(await aiohttp_client(server), state, cfg, upstream)
    resp = await env.post(env.token(), msg(tools=[schema_tool()]))
    assert resp.status == 200
    sent = env.upstream.seen[0].body
    ((admitted, wire_bytes),) = hooks.admitted
    assert wire_bytes == len(sent)
    assert admitted == json.loads(sent)
    sent_default = json.loads(sent)["tools"][0]["input_schema"]["properties"]["x"]
    admitted_default = admitted["tools"][0]["input_schema"]["properties"]["x"]
    # with the flag the rewrite goes out; without it the client's bytes do
    assert sent_default["default"] is (True if flag else 1)
    assert admitted_default["default"] is sent_default["default"]


async def test_an_out_of_range_aggregate_keeps_the_other_counters(env):
    half = 2**52 + 1
    usage = {
        "input_tokens": 1,
        "output_tokens": 1,
        "iterations": [
            {"input_tokens": half, "output_tokens": 2500},
            {"input_tokens": half, "output_tokens": 2500},
        ],
    }
    env.upstream.respond = answer_with(usage)
    resp = await env.post(env.token())
    await resp.read()
    (row,) = env.rows()
    assert row["state"] == "incomplete"
    assert (row["input_tokens"], row["output_tokens"]) == (0, 5000)
    assert row["cost_usd"] == pytest.approx(max(5000 * 10 / 1e6, row["reserved_usd"]))


async def test_a_failed_startup_releases_the_database_lock(
    tmp_path, upstream, aiohttp_server, aiohttp_client, monkeypatch
):
    def boom(self):
        raise sqlite3.OperationalError("disk I/O error")

    with monkeypatch.context() as patch:
        patch.setattr(Ledger, "recover_pending", boom)
        with pytest.raises(sqlite3.OperationalError):
            await start(tmp_path, upstream, aiohttp_server, aiohttp_client)
    again = await start(tmp_path, upstream, aiohttp_server, aiohttp_client)
    assert (await again.post(again.token())).status == 200


async def test_count_tokens_cut_mid_body_records_the_relay_failure(
    tmp_path, upstream, aiohttp_server, aiohttp_client
):
    env = await start(
        tmp_path,
        upstream,
        aiohttp_server,
        aiohttp_client,
        timeout=aiohttp.ClientTimeout(total=None, connect=1, sock_read=0.2),
    )

    async def hang(request, body):
        resp = web.StreamResponse(headers={"Content-Type": "application/json"})
        await resp.prepare(request)
        await resp.write(b'{"input_tokens"')
        await asyncio.sleep(5)
        return resp

    env.upstream.respond = hang
    env.upstream.count = None  # the client's own count_tokens call
    resp = await env.post(env.token(), {"messages": []}, path=proxy.COUNT_TOKENS)
    assert resp.status == 200
    with pytest.raises(aiohttp.ClientPayloadError):
        await resp.read()
    await until(lambda: env.rows()[0]["state"] != "pending")
    (row,) = env.rows()
    assert (row["state"], row["http_status"], row["cost_usd"]) == ("settled", 504, 0)


# --- gate review round 3 -------------------------------------------------------


@contextlib.contextmanager
def deadline(seconds: int):
    """Raise TimeoutError in a Python loop that runs past `seconds`."""

    def expire(signum, frame):
        raise TimeoutError("still running")

    previous = signal.signal(signal.SIGALRM, expire)
    signal.alarm(seconds)
    try:
        yield
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, previous)


def test_a_gzip_member_ending_past_1_mib_hands_on_to_the_next():
    message = {**json_message(), "usage": GOOD_USAGE}
    message["content"] = [{"type": "text", "text": os.urandom(8).hex() * 200_000}]
    raw = json.dumps(message).encode()
    cut = 2 * 1024 * 1024  # the first member decompresses past the 1 MiB pieces
    body = gzip.compress(raw[:cut]) + gzip.compress(raw[cut:])
    for size in (len(body), 4096):
        reader = proxy.UsageReader("application/json", "gzip")
        with deadline(5):
            for i in range(0, len(body), size):
                reader.feed(body[i : i + size])
            got = reader.outcome()
        assert (got.complete, got.usage) == (True, GOOD_USAGE), size


@pytest.mark.parametrize("constant", [b"NaN", b"Infinity", b"-Infinity"])
def test_non_finite_numbers_make_an_answer_incomplete(constant):
    raw = (
        b'{"type": "message", "model": "claude-sonnet-5-5", "stop_sequence": '
        + constant
        + b', "usage": {"input_tokens": 3, "output_tokens": 4}}'
    )
    assert json_outcome(raw).complete is False
    event = (
        b'event: message_delta\ndata: {"type": "message_delta", "x": '
        + constant
        + b', "usage": {"output_tokens": 50}}\n\n'
    )
    parts = stream()
    assert sse_outcome(parts).complete is True
    assert sse_outcome([*parts[:-1], event, parts[-1]]).complete is False


# --- story 1.6: the proxy served on a thread of `columba run` ------------------


def _threaded_cfg(tmp_path, upstream_url):
    from dataclasses import replace

    cfg = make_cfg(tmp_path, upstream_url)
    return replace(cfg, proxy=replace(cfg.proxy, listen_port=0))


def _rows(cfg) -> list[dict]:
    state = State(cfg.db_path)
    try:
        return [dict(r) for r in state.db.execute("SELECT * FROM calls ORDER BY id")]
    finally:
        state.db.close()


def _token(cfg, review="r1") -> str:
    state = State(cfg.db_path)
    try:
        return TokenStore(state).issue(review, budget_usd=2.0, ttl_seconds=3600)
    finally:
        state.db.close()


async def _post_threaded(session, port, token, body=None):
    return await session.post(
        f"http://127.0.0.1:{port}/v1/messages?beta=true",
        data=json.dumps(body or msg()).encode(),
        headers={
            "content-type": "application/json",
            "anthropic-version": "2023-06-01",
            "Authorization": f"Bearer {token}",
        },
    )


async def test_threaded_proxy_serves_on_an_ephemeral_port_and_stops(tmp_path, upstream):
    cfg = _threaded_cfg(tmp_path, upstream.url)
    served = proxy.ProxyThread(cfg)
    await asyncio.to_thread(served.start)
    try:
        assert served.port > 0 and served.thread.daemon
        async with aiohttp.ClientSession() as session:
            resp = await _post_threaded(session, served.port, _token(cfg))
            assert resp.status == 200
            await resp.read()
    finally:
        await asyncio.to_thread(served.stop)
    assert not served.thread.is_alive()
    with socket.socket() as probe:
        assert probe.connect_ex(("127.0.0.1", served.port)) != 0
    again = proxy.ProxyThread(cfg)  # the database lock was released
    await asyncio.to_thread(again.start)
    await asyncio.to_thread(again.stop)


def test_threaded_proxy_refuses_a_held_lock_and_writes_nothing(tmp_path):
    cfg = _threaded_cfg(tmp_path, "https://api.anthropic.com")
    first = proxy.ProxyThread(cfg)
    first.start()
    try:
        state = State(cfg.db_path)
        with state.db:
            state.db.execute(
                "INSERT INTO calls (review_id, endpoint, state, started_at,"
                " reserved_usd) VALUES ('r', '/v1/messages', 'pending', 'x', 1)"
            )
        state.db.close()
        second = proxy.ProxyThread(cfg)
        with pytest.raises(proxy.ProxyLockError):
            second.start()
        assert not second.thread.is_alive()
        assert [r["state"] for r in _rows(cfg)] == ["pending"]  # not recovered
    finally:
        first.stop()


async def test_threaded_proxy_cancels_upstream_when_the_client_leaves(
    tmp_path, upstream
):
    cancelled = asyncio.Event()

    async def hang(request, body):
        resp = web.StreamResponse(headers={"Content-Type": "text/event-stream"})
        await resp.prepare(request)
        await resp.write(stream()[0])
        try:
            await asyncio.sleep(60)
        except asyncio.CancelledError:
            cancelled.set()
            raise
        return resp

    upstream.respond = hang
    cfg = _threaded_cfg(tmp_path, upstream.url)
    served = proxy.ProxyThread(cfg)
    await asyncio.to_thread(served.start)
    try:
        async with aiohttp.ClientSession() as session:
            resp = await _post_threaded(
                session, served.port, _token(cfg), msg(stream=True)
            )
            await resp.content.readuntil(b"\n\n")
            resp.close()
            await asyncio.wait_for(cancelled.wait(), 5)
            await until(lambda: _rows(cfg)[0]["state"] != "pending")
            (row,) = _rows(cfg)
            assert row["state"] == "incomplete"
            assert row["input_tokens"] == 100
            upstream.respond = default_respond
            other = await _post_threaded(session, served.port, _token(cfg, "r2"))
            assert other.status == 200
            await other.read()
    finally:
        await asyncio.to_thread(served.stop)
