"""Story 5.2: the staging proxy, against a fake staging Connect (never the
real one), with fake credentials in a temporary secrets directory."""

from __future__ import annotations

import base64
import json
import logging
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest
import yaml
from aiohttp import web
from multidict import CIMultiDict
from yarl import URL

from columba import config
from columba.controller import proxy, staging
from columba.controller.ledger import TokenStore
from columba.controller.state import State

API_KEY = "FAKE-STAGING-KEY-1a2b3c"
CLIENT = "fake-staging-client-4d5e"
SECRET = "fake/staging+secret=6f7g"
BEARER = "FAKE-STAGING-BEARER-8h9i"


@dataclass
class Seen:
    method: str
    path: str
    query: dict[str, str]
    headers: CIMultiDict
    body: bytes


@dataclass
class Upstream:
    """Staging's token server (/oauth/token) and Connect (/api/connect/...)."""

    seen: list[Seen] = field(default_factory=list)
    url: str = ""
    tokens_issued: int = 0
    answer: Any = None  # a Connect answer: (status, body, headers)

    async def handle(self, request: web.Request) -> web.Response:
        body = await request.read()
        self.seen.append(
            Seen(
                request.method,
                request.raw_path.split("?")[0],
                dict(request.query),
                CIMultiDict(request.headers),
                body,
            )
        )
        if request.path == "/oauth/token":
            self.tokens_issued += 1
            return web.json_response(
                {
                    "token_type": "Bearer",
                    "access_token": BEARER,
                    "expires_in": 3600,
                }
            )
        if self.answer is not None:
            status, text, headers = self.answer
            return web.Response(status=status, text=text, headers=headers)
        return web.json_response({"ok": True, "path": request.path})

    def connect(self) -> list[Seen]:
        return [s for s in self.seen if s.path.startswith("/api/connect/")]


def write_staging(secrets: Path, url: str, **changes: Any) -> None:
    connect = {
        "connect_url": f"{url}/api/connect/",
        "connect_api_key": API_KEY,
        "connect_client": CLIENT,
        "connect_secret": SECRET,
        "connect_token_server": f"{url}/oauth/token",
        "connect_token_cert": "unused",
        **changes,
    }
    path = secrets / "staging.yaml"
    path.write_text(yaml.safe_dump({"connect": connect}))
    path.chmod(0o600)


def make_cfg(tmp_path: Path, *, max_calls: int = 500) -> config.Config:
    raw = yaml.safe_load(Path("config/columba.yaml").read_text())
    raw["state_dir"] = str(tmp_path / "var")
    raw["e2e"]["staging_max_calls"] = max_calls
    raw["e2e"]["staging_proxy_port"] = 0
    secrets = tmp_path / "secrets"
    secrets.mkdir(exist_ok=True)
    return config.parse(raw, secrets_dir=str(secrets))


@dataclass
class Env:
    client: Any
    state: State
    cfg: config.Config
    upstream: Upstream
    window: staging.Window

    def token(self, review: str = "r1") -> str:
        return TokenStore(self.state).issue(review, budget_usd=1.0, ttl_seconds=3600)

    async def call(self, token: str, route: str, method: str = "GET", **kw):
        # encoded: the client must not normalize a `..` away before the proxy
        url = URL(f"/t/{token}{route}", encoded=True)
        return await self.client.request(method, url, **kw)


@pytest.fixture
async def upstream(aiohttp_server) -> Upstream:
    up = Upstream()
    app = web.Application()
    app.router.add_route("*", "/{tail:.*}", up.handle)
    server = await aiohttp_server(app, access_log=None)
    up.url = str(server.make_url("")).rstrip("/")
    return up


async def start(tmp_path, upstream, aiohttp_server, aiohttp_client, **kw) -> Env:
    cfg = make_cfg(tmp_path, **kw)
    write_staging(cfg.secrets_dir, upstream.url)
    credentials = staging.load_credentials(cfg)
    assert credentials is not None
    state = State(cfg.db_path)
    window = staging.Window()
    app = staging.create_app(cfg, state, credentials, window)
    server = await aiohttp_server(app, **proxy.SERVER_KWARGS)
    return Env(await aiohttp_client(server), state, cfg, upstream, window)


@pytest.fixture
async def env(tmp_path, upstream, aiohttp_server, aiohttp_client) -> Env:
    return await start(tmp_path, upstream, aiohttp_server, aiohttp_client)


def no_secret_in(text: str, *more: str) -> None:
    for value in (API_KEY, CLIENT, SECRET, BEARER, *more):
        assert value not in text


# --- /token ----------------------------------------------------------------------


async def test_the_token_exchange_keeps_the_bearer_on_the_host(env, caplog):
    caplog.set_level(logging.DEBUG)
    token = env.token()
    env.window.open("r1")
    resp = await env.call(
        token,
        "/token",
        "POST",
        data="grant_type=client_credentials&scope=connect/read-write",
        headers={"Content-Type": "application/x-www-form-urlencoded"},
    )
    assert resp.status == 200
    answer = await resp.json()
    assert answer == {
        "token_type": "Bearer",
        "access_token": "columba-dummy-token",
        "expires_in": 3600,
    }
    (seen,) = env.upstream.seen
    assert seen.method == "POST" and seen.path == "/oauth/token"
    basic = base64.b64encode(f"{CLIENT}:{SECRET}".encode()).decode()
    assert seen.headers["Authorization"] == f"Basic {basic}"
    form = dict(pair.split("=", 1) for pair in seen.body.decode().split("&"))
    assert form["grant_type"] == "client_credentials"
    assert form["scope"] in ("connect/read-write", "connect%2Fread-write")
    no_secret_in(caplog.text, token)


# --- /connect ----------------------------------------------------------------------


async def test_a_connect_call_carries_the_staging_key_and_bearer(env, caplog):
    caplog.set_level(logging.DEBUG)
    token = env.token()
    env.window.open("r1")
    resp = await env.call(
        token,
        "/connect/beneficiaries/123/summary?api_key=columba-dummy&gpid=CH&q=a+b",
        headers={"Authorization": "Bearer columba-dummy-token", "X-Extra": "kept"},
    )
    assert resp.status == 200
    (seen,) = env.upstream.connect()
    assert seen.path == "/api/connect/beneficiaries/123/summary"
    assert seen.query == {"gpid": "CH", "q": "a b", "api_key": API_KEY}
    assert seen.headers["Authorization"] == f"Bearer {BEARER}"
    assert seen.headers["X-Extra"] == "kept"
    assert env.upstream.tokens_issued == 1
    # The kept bearer serves the next call: no second token request.
    await env.call(token, "/connect/x")
    assert env.upstream.tokens_issued == 1
    no_secret_in(caplog.text, token)
    assert "gpid" not in caplog.text and "api_key" not in caplog.text


async def test_post_bodies_and_methods_are_forwarded(env):
    token = env.token()
    env.window.open("r1")
    resp = await env.call(token, "/connect/holds", "POST", json={"a": 1})
    assert resp.status == 200
    (seen,) = env.upstream.connect()
    assert (seen.method, json.loads(seen.body)) == ("POST", {"a": 1})
    assert "Host" not in seen.headers or env.upstream.url.endswith(seen.headers["Host"])


async def test_an_answer_echoing_a_credential_is_scrubbed(env):
    token = env.token()
    env.window.open("r1")
    echo = f"key={API_KEY} bearer={BEARER} c={CLIENT} s={SECRET}"
    env.upstream.answer = (200, echo, {"X-Echo": f"Bearer {BEARER}"})
    resp = await env.call(token, "/connect/echo")
    body = await resp.text()
    no_secret_in(body)
    no_secret_in(resp.headers["X-Echo"])
    assert "columba-dummy-token" in body and "key=columba-dummy" in body


@pytest.mark.parametrize(
    "method, rest",
    [
        ("POST", "/connect/v2/dataprotection/requests"),
        ("POST", "/connect/x/DataProtection"),
        ("PUT", "/connect/fo/egressControl/settings"),
    ],
)
async def test_refused_writes_send_nothing(env, method, rest):
    token = env.token()
    env.window.open("r1")
    resp = await env.call(token, rest, method, json={})
    assert resp.status == 403
    assert (await resp.json()) == {"Error": (await resp.json())["Error"]}
    assert (await resp.json())["Error"].startswith("Columba:")
    assert env.upstream.seen == []


async def test_reading_those_paths_is_forwarded(env):
    token = env.token()
    env.window.open("r1")
    assert (await env.call(token, "/connect/v2/dataprotection")).status == 200
    assert (await env.call(token, "/connect/egressControl")).status == 200


@pytest.mark.parametrize(
    "rest",
    [
        "/connect/",
        "/connect//other.host/x",
        "/connect/a/../../x",
        "/connect/a/%2e%2e/x",
        "/connect/a%5cb",
        "/connect/%2fother",
    ],
)
async def test_a_path_that_may_leave_connect_is_refused(env, rest):
    token = env.token()
    env.window.open("r1")
    resp = await env.call(token, rest)
    # a literal `..` may already be resolved by the server (then not found)
    assert resp.status == (404 if rest == "/connect/a/../../x" else 403)
    assert env.upstream.seen == []


def test_a_target_on_another_host_is_refused(tmp_path):
    cfg = make_cfg(tmp_path)
    creds = staging.Credentials(
        "https://connect.example.org", API_KEY, CLIENT, SECRET, "https://t.example.org"
    )
    state = State(cfg.db_path)
    proxy_ = staging.StagingProxy(cfg, state, creds, staging.Window())
    assert proxy_._target("@other.example.net/x") is None
    assert proxy_._target(".other.example.net/x") is None
    assert proxy_._target("/x") is None
    # a connect_url without its slash: the result's host changes, refused
    assert proxy_._target("x") is None
    assert proxy_._target("a/..") is None
    state.db.close()


# --- the window and the cap ----------------------------------------------------------


async def test_a_token_outside_its_window_is_refused(env):
    token = env.token("r1")
    # before the window opens (phase A, the freeze)
    assert (await env.call(token, "/connect/x")).status == 403
    assert (await env.call(token, "/token", "POST")).status == 403
    env.window.open("r1")
    assert (await env.call(token, "/connect/x")).status == 200
    # after phase B
    env.window.close("r1")
    assert (await env.call(token, "/connect/x")).status == 403
    # an unknown token, and another review's open window
    env.window.open("r2")
    assert (await env.call("nope", "/connect/x")).status == 403
    assert (await env.call(token, "/connect/x")).status == 403
    assert len(env.upstream.connect()) == 1


async def test_a_revoked_token_is_refused_while_its_window_is_open(env):
    token = env.token("r1")
    env.window.open("r1")
    TokenStore(env.state).revoke("r1")
    assert (await env.call(token, "/connect/x")).status == 403
    assert env.upstream.seen == []


async def test_the_call_cap(tmp_path, upstream, aiohttp_server, aiohttp_client):
    env = await start(tmp_path, upstream, aiohttp_server, aiohttp_client, max_calls=2)
    token = env.token()
    env.window.open("r1")
    assert (await env.call(token, "/connect/a")).status == 200
    assert (await env.call(token, "/connect/b")).status == 200
    capped = await env.call(token, "/connect/c")
    assert capped.status == 429
    assert (await capped.json())["Error"].startswith("Columba: this review")
    assert len(env.upstream.connect()) == 2
    # a new window (a phase B resumed) counts again
    env.window.close("r1")
    env.window.open("r1")
    assert (await env.call(token, "/connect/d")).status == 200


async def test_an_expired_bearer_is_fetched_again(env):
    clock = [0.0]
    env.window._clock = lambda: clock[0]
    token = env.token()
    env.window.open("r1")
    await env.call(token, "/connect/a")
    clock[0] = 3600 - staging.TOKEN_MARGIN_SECONDS + 1
    await env.call(token, "/connect/b")
    assert env.upstream.tokens_issued == 2


async def test_other_routes_are_not_found(env):
    token = env.token()
    env.window.open("r1")
    assert (await env.client.get("/connect/x")).status == 404
    assert (await env.call(token, "/other")).status == 404
    assert (await env.call(token, "/token", "GET")).status == 405
    assert env.upstream.seen == []


async def test_log_lines_hold_no_token_query_or_credential(env, caplog):
    caplog.set_level(logging.DEBUG)
    token = env.token()
    await env.call(token, "/connect/x?api_key=columba-dummy&gpid=1")
    env.window.open("r1")
    await env.call(token, "/token", "POST", data="scope=connect/read-write")
    await env.call(token, "/connect/x?api_key=columba-dummy&gpid=1")
    await env.call(token, "/connect/a/../b")
    env.upstream.answer = (500, f"boom {API_KEY}", {})
    await env.call(token, "/connect/y")
    lines = [r.getMessage() for r in caplog.records]
    assert any("review=r1 GET /connect/x 200" in line for line in lines)
    assert any("review=r1 GET /connect/x 403" in line for line in lines)
    assert any("review=r1 GET /connect/y 500" in line for line in lines)
    text = "\n".join(lines)
    no_secret_in(text, token)
    assert "?" not in text and "gpid" not in text


async def test_an_unreachable_staging_is_a_502(
    tmp_path, aiohttp_server, aiohttp_client
):
    down = Upstream(url="http://127.0.0.1:9")
    env = await start(tmp_path, down, aiohttp_server, aiohttp_client)
    token = env.token()
    env.window.open("r1")
    resp = await env.call(token, "/connect/x")
    assert resp.status == 502
    assert (await resp.json()) == {"Error": (await resp.json())["Error"]}
    assert (await resp.json())["Error"].startswith("Columba:")


# --- credentials ------------------------------------------------------------------


def test_no_file_means_off(tmp_path, caplog):
    caplog.set_level(logging.INFO)
    cfg = make_cfg(tmp_path)
    assert staging.load_credentials(cfg) is None
    assert staging.start(cfg) is None
    assert "staging proxy off" in caplog.text


@pytest.mark.parametrize(
    "changes",
    [
        {"connect_api_key": ""},
        {"connect_secret": None},
        {"connect_url": "not a url"},
        {"connect_token_server": "ftp://x"},
    ],
)
def test_missing_or_bad_keys_mean_off_and_name_only_keys(tmp_path, caplog, changes):
    caplog.set_level(logging.INFO)
    cfg = make_cfg(tmp_path)
    write_staging(cfg.secrets_dir, "https://staging.example.org", **changes)
    assert staging.load_credentials(cfg) is None
    no_secret_in(caplog.text)
    assert "staging.example.org" not in caplog.text


def test_a_file_others_can_read_or_without_connect_is_off(tmp_path, caplog):
    cfg = make_cfg(tmp_path)
    write_staging(cfg.secrets_dir, "https://staging.example.org")
    (cfg.secrets_dir / "staging.yaml").chmod(0o644)
    assert staging.load_credentials(cfg) is None
    path = cfg.secrets_dir / "staging.yaml"
    path.write_text(f"payu: {{key: {API_KEY}}}\n")
    path.chmod(0o600)
    assert staging.load_credentials(cfg) is None
    path.write_text(f"connect: [{API_KEY}\n")  # a YAML error quotes the file
    assert staging.load_credentials(cfg) is None
    no_secret_in(caplog.text)


def test_credentials_never_print(tmp_path):
    cfg = make_cfg(tmp_path)
    write_staging(cfg.secrets_dir, "https://staging.example.org")
    creds = staging.load_credentials(cfg)
    assert creds is not None and creds.api_key == API_KEY
    no_secret_in(repr(creds))


def test_the_proxy_serves_on_its_thread(tmp_path):
    cfg = make_cfg(tmp_path)
    write_staging(cfg.secrets_dir, "https://staging.example.org")
    served = staging.start(cfg)
    assert served is not None
    try:
        assert served.port > 0
        connect, token = served.urls("tok")
        assert connect == "http://host.docker.internal:8789/t/tok/connect/"
        assert token == "http://host.docker.internal:8789/t/tok/token"
    finally:
        served.stop()


def test_the_window_keeps_nothing_after_close():
    window = staging.Window()
    window.open("r1")
    assert window.keep("r1", BEARER, 3600, "s")
    assert window.bearer("r1") == (BEARER, "s")
    window.close("r1")
    assert window.bearer("r1") == (None, staging.DEFAULT_SCOPE)
    assert not window.keep("r1", BEARER, 3600, "s")
    assert window.admit("r1", 5) == staging.Window.CLOSED
