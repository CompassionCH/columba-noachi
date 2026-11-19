"""Story 1.4a: the metering proxy, against a fake upstream (never the real API)."""

from __future__ import annotations

import asyncio
import gzip
import json
import logging
import socket
from dataclasses import dataclass, field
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
from columba.controller.ledger import Ledger, TokenStore, Usage, worst_case_usd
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


@dataclass
class Upstream:
    seen: list[Seen] = field(default_factory=list)
    respond: Responder = default_respond
    url: str = ""

    async def handle(self, request: web.Request) -> web.StreamResponse:
        raw = await request.read()
        self.seen.append(
            Seen(request.method, request.path_qs, CIMultiDict(request.headers), raw)
        )
        body = json.loads(raw) if raw else {}
        return await self.respond(request, body)

    def app(self) -> web.Application:
        app = web.Application(client_max_size=proxy.MAX_BODY)
        app.router.add_route("*", "/{tail:.*}", self.handle)
        return app


# --- fixtures ----------------------------------------------------------------


def make_cfg(tmp_path: Path, upstream_url: str, *, prices: bool = True):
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
    return config.parse(raw, secrets_dir=str(secrets))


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
    (row,) = env.rows()
    assert (row["state"], row["http_status"], row["cost_usd"]) == ("settled", 400, 0)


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
    gate = asyncio.Event()
    env.upstream.respond = chunks(stream(), gate=gate)
    body = msg(max_tokens=100_000, stream=True)  # worst case ~1.0 USD
    token = env.token(budget=1.5)
    first = asyncio.create_task(env.post(token, body))
    await until(lambda: len(env.upstream.seen) == 1)
    second = await env.post(token, body)
    assert second.status == 403
    assert await error_of(second) == "permission_error"
    assert "budget exhausted" in (await second.json())["error"]["message"]
    gate.set()
    resp = await first
    assert resp.status == 200
    await resp.read()
    # settled at its real cost, the reservation is free again
    third = await env.post(token, body)
    assert third.status == 200
    await third.read()
    assert len(env.upstream.seen) == 2
    states = [(r["state"], r["http_status"]) for r in env.rows()]
    assert states == [("settled", 200), ("settled", 403), ("settled", 200)]


async def test_the_reservation_is_the_worst_case(env):
    gate = asyncio.Event()
    env.upstream.respond = chunks(stream(), gate=gate)
    body = msg(max_tokens=20_000, stream=True)
    task = asyncio.create_task(env.post(env.token(), body))
    await until(lambda: len(env.upstream.seen) == 1)
    (row,) = env.rows()
    expected = worst_case_usd(
        "claude-sonnet-5-5",
        body_bytes=len(json.dumps(body, separators=(",", ":")).encode()),
        max_tokens=20_000,
        web_search_uses=0,
        prices=env.cfg.prices,
    )
    assert row["state"] == "pending"
    assert row["reserved_usd"] == pytest.approx(expected)
    gate.set()
    await (await task).read()


async def test_an_incomplete_call_keeps_its_reservation(env):
    env.upstream.respond = chunks(stream(stop=False))
    token = env.token(budget=1.5)
    body = msg(max_tokens=100_000, stream=True)
    resp = await env.post(token, body)
    assert resp.status == 200
    await resp.read()
    (row,) = env.rows()
    assert row["state"] == "incomplete"
    assert row["cost_usd"] == pytest.approx(row["reserved_usd"])
    assert row["cost_usd"] > 1.0
    assert (await env.post(token, body)).status == 403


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
    resp = await env.post(env.token(), msg(stream=True))
    assert resp.status == 200
    await resp.read()
    (row,) = env.rows()
    assert row["state"] == "incomplete"
    assert row["input_tokens"] == 100  # the usage seen so far is kept
    # at least its reservation (here the usage seen costs more)
    assert row["cost_usd"] >= row["reserved_usd"] > 0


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
    assert row["reserved_usd"] > 0


async def test_count_tokens_is_settled_free(env):
    resp = await env.post(
        env.token(),
        {"model": "claude-sonnet-5-5", "messages": []},
        path="/v1/messages/count_tokens?beta=true",
    )
    assert resp.status == 200
    assert await resp.json() == {"input_tokens": 42}
    (row,) = env.rows()
    assert (row["state"], row["cost_usd"], row["reserved_usd"]) == ("settled", 0, 0)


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
