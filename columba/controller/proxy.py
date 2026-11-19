"""The metering proxy: the only road from the review agents to Anthropic
(story 1.4a, ADR 0001, ADR 0002).

Review containers hold no Anthropic key. Claude Code inside them sends its
model calls here with a per-review token; the proxy accepts only the endpoints
Claude Code needs, refuses what it cannot price, reserves the call's worst case
against the review's budget, swaps the token for the real key, streams the
answer back byte for byte, and settles the call's real cost in the ledger.

The real key lives only in this process's memory. Logs carry the review id,
endpoint, status, model, token counts, cost and duration, never a body, a
header value, a query string or a key (FR9).

SQLite runs on the event loop thread (see columba.controller.ledger).
"""

from __future__ import annotations

import asyncio
import inspect
import json
import logging
import re
import time
from collections.abc import Awaitable, Mapping
from dataclasses import dataclass
from typing import Any, Protocol

import aiohttp
from aiohttp import web
from multidict import CIMultiDict
from yarl import URL

from columba.config import Config, PricesConfig
from columba.controller.github import SecretFileError, read_secret
from columba.controller.ledger import (
    Ledger,
    TokenStore,
    Usage,
    cost_usd,
    worst_case_usd,
)
from columba.controller.state import State

log = logging.getLogger("columba.proxy")

MESSAGES = "/v1/messages"
COUNT_TOKENS = "/v1/messages/count_tokens"
HELLO = "/api/hello"
# The allowlist: path -> the one method it accepts.
ROUTES: Mapping[str, str] = {
    MESSAGES: "POST",
    COUNT_TOKENS: "POST",
    HELLO: "HEAD",
}
QUERIES = ("", "beta=true")

# The Messages API's own request size limit.
MAX_BODY = 32 * 1024 * 1024
UPSTREAM_TIMEOUT = aiohttp.ClientTimeout(total=None, connect=10, sock_read=600)
# How the server runs, in production and in tests: no access log (FR9), and
# request bodies never decoded (a compressed body is refused, not inflated).
SERVER_KWARGS: dict[str, Any] = {"access_log": None, "auto_decompress": False}

WEB_SEARCH_MAX_USES = 5
BUDGET_EXHAUSTED = "Columba: review budget exhausted"

_HOP_BY_HOP = frozenset(
    {
        "connection",
        "keep-alive",
        "proxy-authenticate",
        "proxy-authorization",
        "te",
        "trailer",
        "trailers",
        "transfer-encoding",
        "upgrade",
        # the relay re-chunks the body
        "content-length",
    }
)
_LOGGABLE_MODEL_RE = re.compile(r"^[A-Za-z0-9._:@-]{1,100}$")


def api_error(
    status: int, kind: str, message: str, headers: Mapping[str, str] | None = None
) -> web.Response:
    """An error shaped like the Anthropic API's."""
    return web.json_response(
        {"type": "error", "error": {"type": kind, "message": message}},
        status=status,
        headers=headers,
    )


# --- hooks (story 1.5 extends them) ------------------------------------------


@dataclass(frozen=True)
class Refusal:
    status: int
    kind: str
    message: str


class Hooks(Protocol):
    def before_forward(
        self, call_id: int, review_id: str, endpoint: str, body: dict[str, Any]
    ) -> dict[str, Any] | Refusal | Awaitable[dict[str, Any] | Refusal]: ...

    def after_call(self, call_id: int, row: dict[str, Any]) -> Any: ...


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def unbounded(body: dict[str, Any]) -> str | None:
    """Why the proxy cannot bound this /v1/messages body's cost, if it cannot."""
    if body.get("speed") == "fast":
        return "speed fast is not allowed"
    if "inference_geo" in body and body["inference_geo"] != "global":
        return "inference_geo other than global is not allowed"
    for key in ("fallbacks", "mcp_servers", "container"):
        if key in body:
            return f"{key} is not allowed"
    if not _is_int(body.get("max_tokens")):
        return "max_tokens must be an integer"
    if _external_source(body):
        return "image and document sources must be inline, not url or file"
    tools = body.get("tools")
    if tools is None:
        return None
    if not isinstance(tools, list) or not all(isinstance(t, dict) for t in tools):
        return "tools must be a list of objects"
    for tool in tools:
        kind = tool.get("type")
        if not isinstance(kind, str):
            continue
        if kind.startswith(("advisor", "code_execution")):
            return "advisor and code execution tools are not allowed"
        if kind.startswith("web_fetch"):
            return "server-side web fetch is not allowed"
        if (
            kind.startswith("web_search")
            and "max_uses" in tool
            and not _is_int(tool["max_uses"])
        ):
            return "web search max_uses must be an integer"
    return None


def _external_source(body: dict[str, Any]) -> bool:
    """An image or document block, anywhere in the messages or system prompt,
    whose content the API fetches (url) or loads (file): its size is not in
    the body, so the proxy cannot bound it."""
    stack: list[Any] = [body.get("messages"), body.get("system")]
    while stack:
        node = stack.pop()
        if isinstance(node, list):
            stack.extend(node)
        elif isinstance(node, dict):
            source = node.get("source")
            if (
                node.get("type") in ("image", "document")
                and isinstance(source, dict)
                and source.get("type") in ("url", "file")
            ):
                return True
            stack.extend(node.values())
    return False


def cap_web_search(body: dict[str, Any]) -> int:
    """Cap every web search tool's max_uses in place; return their total."""
    total = 0
    for tool in body.get("tools") or ():
        kind = tool.get("type")
        if isinstance(kind, str) and kind.startswith("web_search"):
            uses = min(tool.get("max_uses", WEB_SEARCH_MAX_USES), WEB_SEARCH_MAX_USES)
            tool["max_uses"] = uses
            total += max(0, uses)
    return total


def body_bytes(body: dict[str, Any]) -> int:
    """UTF-8 length of the body as compact JSON: a bound on its text bytes."""
    text = json.dumps(body, ensure_ascii=False, separators=(",", ":"))
    return len(text.encode("utf-8", "surrogatepass"))


class BudgetHooks:
    """Design §5: refuse what cannot be bounded, cap web search, and reserve the
    worst case against the review's hard budget. The proxy calls
    before_forward under the review's lock."""

    def __init__(self, ledger: Ledger, tokens: TokenStore, prices: PricesConfig):
        self._ledger = ledger
        self._tokens = tokens
        self._prices = prices

    def before_forward(
        self, call_id: int, review_id: str, endpoint: str, body: dict[str, Any]
    ) -> dict[str, Any] | Refusal:
        if endpoint != MESSAGES:
            return body  # count_tokens is free
        reason = unbounded(body)
        if reason:
            return Refusal(400, "invalid_request_error", f"Columba: {reason}")
        searches = cap_web_search(body)
        model = body.get("model")
        worst = worst_case_usd(
            model if isinstance(model, str) else None,
            body_bytes=body_bytes(body),
            max_tokens=body["max_tokens"],
            web_search_uses=searches,
            prices=self._prices,
        )
        budget = self._tokens.budget_usd(review_id) or 0.0
        committed = self._ledger.committed_usd(review_id, exclude_call_id=call_id)
        if worst > budget - committed:
            # 403, never 429: Claude Code retries a 429
            return Refusal(403, "permission_error", BUDGET_EXHAUSTED)
        self._ledger.reserve(call_id, worst)
        return body

    def after_call(self, call_id: int, row: dict[str, Any]) -> None:
        return None


# --- usage readers -----------------------------------------------------------


@dataclass(frozen=True)
class Outcome:
    complete: bool
    model: str | None
    usage: dict[str, Any] | None


_NOTHING = Outcome(False, None, None)
_MAX_PENDING = 16 * 1024 * 1024


class SseUsage:
    """Reads model and usage from an SSE stream fed in arbitrary chunks.

    message_delta usage is cumulative: the last value of each field wins, and
    message_start fills the fields no delta carried. A stream is complete only
    with message_stop and no error event.
    """

    _WANTED = frozenset({"message_start", "message_delta", "message_stop", "error"})

    def __init__(self) -> None:
        self._buf = bytearray()
        self._event: str | None = None
        self._data: list[bytes] = []
        self._model: str | None = None
        self._start: dict[str, Any] | None = None
        self._delta: dict[str, Any] = {}
        self._stopped = False
        self._errored = False
        self._broken = False

    def feed(self, chunk: bytes) -> None:
        if self._broken:
            return
        self._buf += chunk
        begin = 0
        while (end := self._buf.find(b"\n", begin)) >= 0:
            line = bytes(self._buf[begin:end])
            begin = end + 1
            self._line(line[:-1] if line.endswith(b"\r") else line)
        del self._buf[:begin]
        if len(self._buf) > _MAX_PENDING:
            self._broken = True
            self._buf.clear()

    def _line(self, line: bytes) -> None:
        if not line:
            self._dispatch()
            return
        if line.startswith(b":"):
            return
        name, _, value = line.partition(b":")
        if value.startswith(b" "):
            value = value[1:]
        if name == b"event":
            self._event = value.decode("utf-8", "replace")
        elif name == b"data" and (self._event is None or self._event in self._WANTED):
            self._data.append(value)

    def _dispatch(self) -> None:
        event, data = self._event, self._data
        self._event, self._data = None, []
        if not data:
            return
        try:
            payload = json.loads(b"\n".join(data))
        except ValueError:
            payload = None
        if not isinstance(payload, dict):
            if event in self._WANTED:
                self._broken = True
            return
        kind = event or payload.get("type")
        if kind == "message_start":
            message = payload.get("message")
            if not isinstance(message, dict):
                self._broken = True
                return
            model = message.get("model")
            self._model = model if isinstance(model, str) else None
            usage = message.get("usage")
            self._start = usage if isinstance(usage, dict) else {}
        elif kind == "message_delta":
            usage = payload.get("usage")
            if isinstance(usage, dict):
                self._delta.update((k, v) for k, v in usage.items() if v is not None)
            elif usage is not None:
                self._broken = True
        elif kind == "message_stop":
            self._stopped = True
        elif kind == "error":
            self._errored = True

    def outcome(self) -> Outcome:
        if self._start is None:
            return Outcome(False, self._model, self._delta or None)
        usage = {**self._start, **self._delta}
        complete = (
            self._stopped and not self._errored and not self._broken and bool(usage)
        )
        return Outcome(complete, self._model, usage)


class JsonUsage:
    """Reads model and usage from a JSON answer."""

    def __init__(self) -> None:
        self._buf = bytearray()
        self._too_big = False

    def feed(self, chunk: bytes) -> None:
        if len(self._buf) + len(chunk) > _MAX_PENDING:
            self._too_big = True
            self._buf.clear()
        elif not self._too_big:
            self._buf += chunk

    def outcome(self) -> Outcome:
        if self._too_big:
            return _NOTHING
        try:
            data = json.loads(self._buf)
        except ValueError:
            return _NOTHING
        if not isinstance(data, dict):
            return _NOTHING
        model = data.get("model")
        usage = data.get("usage")
        usage = usage if isinstance(usage, dict) else None
        return Outcome(
            usage is not None, model if isinstance(model, str) else None, usage
        )


def usage_reader(content_type: str) -> SseUsage | JsonUsage:
    if content_type.lower().startswith("text/event-stream"):
        return SseUsage()
    return JsonUsage()


# --- the proxy ---------------------------------------------------------------


class _BadBody(ValueError):
    pass


def _no_duplicates(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    obj: dict[str, Any] = {}
    for key, value in pairs:
        if key in obj:
            raise _BadBody("duplicate key")
        obj[key] = value
    return obj


def _no_constants(name: str) -> Any:
    raise _BadBody("non-finite number")


def parse_body(raw: bytes) -> dict[str, Any]:
    """One plain JSON object: no duplicate keys (the API might read another
    one than the proxy priced) and no NaN or Infinity."""
    try:
        data = json.loads(
            raw, object_pairs_hook=_no_duplicates, parse_constant=_no_constants
        )
    except (ValueError, UnicodeDecodeError, RecursionError) as e:
        raise _BadBody("body is not valid JSON") from e
    if not isinstance(data, dict):
        raise _BadBody("body is not a JSON object")
    return data


@dataclass
class _Call:
    id: int
    review_id: str
    endpoint: str
    started: float


def _loggable(model: str | None) -> str:
    return model if model and _LOGGABLE_MODEL_RE.match(model) else "-"


def _client_token(headers: Mapping[str, str]) -> str | None:
    """The proxy token from Authorization: Bearer or x-api-key; None when
    missing, malformed, repeated, or the two headers disagree."""
    auth = headers.getall("Authorization", [])  # type: ignore[attr-defined]
    keys = headers.getall("x-api-key", [])  # type: ignore[attr-defined]
    if len(auth) > 1 or len(keys) > 1:
        return None
    bearer = None
    if auth:
        scheme, _, value = auth[0].strip().partition(" ")
        if scheme.lower() != "bearer" or not value.strip():
            return None
        bearer = value.strip()
    key = keys[0].strip() if keys else None
    if bearer is not None and key is not None and bearer != key:
        return None
    return bearer or key or None


def _forwarded(name: str) -> bool:
    lower = name.lower()
    if lower in ("content-type", "accept", "user-agent"):
        return True
    if lower.startswith("anthropic-"):
        # the key pins the funded workspace; a client must not pick another
        return lower != "anthropic-workspace-id"
    return lower.startswith("x-claude-code-")


class Proxy:
    def __init__(
        self,
        cfg: Config,
        state: State,
        *,
        api_key: str,
        hooks: Hooks | None = None,
        timeout: aiohttp.ClientTimeout = UPSTREAM_TIMEOUT,
    ):
        upstream = URL(cfg.proxy.upstream_url)
        if (
            upstream.scheme not in ("http", "https")
            or not upstream.host
            or upstream.path not in ("", "/")
            or upstream.query_string
            or upstream.fragment
        ):
            raise ValueError("proxy.upstream_url must be a bare http(s) origin")
        self._origin = upstream.origin()
        self._prices = cfg.prices
        self._key = api_key
        self.ledger = Ledger(state)
        self.tokens = TokenStore(state)
        self.hooks: Hooks = hooks or BudgetHooks(self.ledger, self.tokens, cfg.prices)
        self._timeout = timeout
        self._locks: dict[str, asyncio.Lock] = {}
        self._session: aiohttp.ClientSession | None = None

    def __repr__(self) -> str:
        return f"<Proxy to {self._origin}>"

    # lifecycle

    async def on_startup(self, app: web.Application) -> None:
        recovered = self.ledger.recover_pending()
        if recovered:
            log.warning(
                "%d call(s) left pending by a crash are now incomplete", recovered
            )
        self._session = aiohttp.ClientSession(
            auto_decompress=False,
            timeout=self._timeout,
            cookie_jar=aiohttp.DummyCookieJar(),
        )

    async def on_cleanup(self, app: web.Application) -> None:
        if self._session is not None:
            await self._session.close()

    # request handling

    async def handle(self, request: web.Request) -> web.StreamResponse:
        path = request.rel_url.raw_path
        method = ROUTES.get(path)
        if method is None:
            return api_error(404, "not_found_error", "Not found")
        if request.method != method:
            return api_error(
                405,
                "invalid_request_error",
                "Method not allowed",
                headers={"Allow": method},
            )
        if path == HELLO:
            return web.Response(status=200)
        query = request.rel_url.raw_query_string
        if query not in QUERIES:
            return api_error(400, "invalid_request_error", "Columba: query not allowed")
        token = _client_token(request.headers)
        info = self.tokens.lookup(token) if token else None
        if info is None:
            log.info("refused %s: 401 invalid proxy token", path)
            return api_error(401, "authentication_error", "Columba: invalid token")
        encoding = request.headers.get("Content-Encoding", "identity")
        if encoding.strip().lower() != "identity":
            return api_error(
                415, "invalid_request_error", "Columba: compressed bodies not allowed"
            )
        raw = await request.read()
        try:
            pristine = parse_body(raw)
        except _BadBody as e:
            return api_error(400, "invalid_request_error", f"Columba: {e}")
        body = json.loads(raw)  # the hooks' own copy, to rewrite if they must
        model = pristine.get("model")
        call = _Call(
            id=self.ledger.start_call(
                info.review_id,
                path,
                model=model[:200] if isinstance(model, str) else None,
                session_id=request.headers.get("x-claude-code-session-id"),
                agent_id=request.headers.get("x-claude-code-agent-id"),
            ),
            review_id=info.review_id,
            endpoint=path,
            started=time.monotonic(),
        )
        try:
            lock = self._locks.setdefault(info.review_id, asyncio.Lock())
            async with lock:
                result = self.hooks.before_forward(call.id, call.review_id, path, body)
                if inspect.isawaitable(result):
                    result = await result
        except asyncio.CancelledError:
            self._settle(call, "settled", None, None, Usage(), 0.0)
            raise
        except Exception as e:
            log.error("call %d: before_forward failed: %s", call.id, type(e).__name__)
            self._settle(call, "settled", 500, None, Usage(), 0.0)
            return api_error(500, "api_error", "Columba: internal error")
        if isinstance(result, Refusal):
            self._settle(call, "settled", result.status, None, Usage(), 0.0)
            return api_error(result.status, result.kind, result.message)
        if result != pristine:
            log.info("call %d: request body rewritten by the proxy", call.id)
            data = json.dumps(result, separators=(",", ":")).encode()
        else:
            data = raw
        return await self._relay(request, call, data, beta=query == "beta=true")

    def _upstream_headers(self, headers: Mapping[str, str]) -> CIMultiDict[str]:
        out: CIMultiDict[str] = CIMultiDict()
        for name, value in headers.items():
            if _forwarded(name):
                out.add(name, value)
        out["Authorization"] = f"Bearer {self._key}"
        out["Accept-Encoding"] = "identity"
        return out

    async def _relay(
        self, request: web.Request, call: _Call, data: bytes, *, beta: bool
    ) -> web.StreamResponse:
        assert self._session is not None, "the proxy has not started"
        url = self._origin.with_path(call.endpoint)
        if beta:
            url = url.with_query("beta=true")
        headers = self._upstream_headers(request.headers)
        skip = [h for h in ("User-Agent", "Content-Type") if h not in headers]
        reader: SseUsage | JsonUsage | None = None
        response: web.StreamResponse | None = None
        status: int | None = None
        request_id: str | None = None
        upstream: aiohttp.ClientResponse | None = None
        try:
            async with self._session.post(
                url,
                data=data,
                headers=headers,
                allow_redirects=False,
                skip_auto_headers=skip,
            ) as upstream:
                status = upstream.status
                request_id = upstream.headers.get("request-id")
                reader = usage_reader(upstream.headers.get("Content-Type", ""))
                response = web.StreamResponse(status=status, reason=upstream.reason)
                for name, value in upstream.headers.items():
                    if name.lower() not in _HOP_BY_HOP:
                        response.headers.add(name, value)
                await response.prepare(request)
                async for chunk in upstream.content.iter_any():
                    reader.feed(chunk)
                    await response.write(chunk)
                await response.write_eof()
        except (aiohttp.ClientConnectorError, aiohttp.ConnectionTimeoutError) as e:
            # the connection never opened: nothing reached the API
            log.warning("call %d: upstream unreachable (%s)", call.id, type(e).__name__)
            self._settle(call, "settled", 502, None, Usage(), 0.0)
            return api_error(502, "api_error", "Columba: upstream unreachable")
        except asyncio.CancelledError:
            # the client left: cancel the upstream request
            if upstream is not None:
                upstream.close()
            self._finish(call, status, request_id, reader, relayed=False)
            raise
        except Exception as e:
            if upstream is not None:
                upstream.close()
            log.warning("call %d: relay broke (%s)", call.id, type(e).__name__)
            self._finish(call, status, request_id, reader, relayed=False)
            if response is None or not response.prepared:
                timeout = isinstance(e, asyncio.TimeoutError)
                return api_error(
                    504 if timeout else 502,
                    "api_error",
                    "Columba: upstream timed out"
                    if timeout
                    else "Columba: relay failed",
                )
            # end the client's response unfinished, so it sees a broken stream
            if request.transport is not None:
                request.transport.close()
            return response
        self._finish(call, status, request_id, reader, relayed=True)
        return response

    # settling

    def _finish(
        self,
        call: _Call,
        status: int | None,
        request_id: str | None,
        reader: SseUsage | JsonUsage | None,
        *,
        relayed: bool,
    ) -> None:
        outcome = reader.outcome() if reader is not None else _NOTHING
        if status is not None and not 200 <= status < 300:
            # an error answer (or redirect) processed no tokens
            self._settle(call, "settled", status, request_id, Usage(), 0.0)
            return
        if call.endpoint == COUNT_TOKENS:
            state = "settled" if relayed else "incomplete"
            self._settle(call, state, status, request_id, Usage(), 0.0)
            return
        usage, cost, parsed = Usage(), 0.0, outcome.usage is not None
        # price by the response's model; without one, as an unknown model
        # (the request's model is the client's word, and never logged)
        model = outcome.model
        if outcome.usage is not None:
            try:
                usage = Usage.from_api(outcome.usage)
                cost = cost_usd(model, outcome.usage, self._prices)
            except ValueError:
                usage, cost, parsed = Usage(), 0.0, False
        ok = (
            relayed
            and parsed
            and outcome.complete
            and status is not None
            and 200 <= status < 300
        )
        self._settle(
            call,
            "settled" if ok else "incomplete",
            status,
            request_id,
            usage,
            cost,
            response_model=outcome.model,
        )

    def _settle(
        self,
        call: _Call,
        state: str,
        status: int | None,
        request_id: str | None,
        usage: Usage,
        cost: float,
        *,
        response_model: str | None = None,
    ) -> None:
        settled = self.ledger.settle(
            call.id,
            state=state,
            http_status=status,
            model=response_model,
            request_id=request_id[:200] if request_id else None,
            usage=usage,
            cost_usd=cost,
        )
        if not settled:
            return
        row = self.ledger.row(call.id)
        log.info(
            "review=%s call=%d %s %s status=%s model=%s in=%d cw5m=%d cw1h=%d"
            " cr=%d out=%d ws=%d cost=%.6f reserved=%.6f %.2fs",
            call.review_id,
            call.id,
            call.endpoint,
            row["state"],
            status if status is not None else "-",
            _loggable(response_model),
            usage.input_tokens,
            usage.cache_write_5m_tokens,
            usage.cache_write_1h_tokens,
            usage.cache_read_tokens,
            usage.output_tokens,
            usage.web_search_requests,
            row["cost_usd"],
            row["reserved_usd"],
            time.monotonic() - call.started,
        )
        try:
            self.hooks.after_call(call.id, row)
        except Exception as e:
            log.error("call %d: after_call failed: %s", call.id, type(e).__name__)


PROXY_KEY = web.AppKey("proxy", Proxy)


def create_app(
    cfg: Config,
    state: State,
    *,
    hooks: Hooks | None = None,
    timeout: aiohttp.ClientTimeout = UPSTREAM_TIMEOUT,
) -> web.Application:
    """The proxy app. Refuses to build without prices or a private key file."""
    if not cfg.prices.models:
        raise ValueError("prices.models is empty: the proxy cannot price calls")
    key_path = cfg.secrets_dir / "anthropic.key"
    key = read_secret(key_path).strip()
    if not key:
        raise SecretFileError(f"{key_path} is empty")
    proxy = Proxy(cfg, state, api_key=key, hooks=hooks, timeout=timeout)
    app = web.Application(client_max_size=MAX_BODY)
    app[PROXY_KEY] = proxy
    app.on_startup.append(proxy.on_startup)
    app.on_cleanup.append(proxy.on_cleanup)
    app.router.add_route("*", "/{tail:.*}", proxy.handle)
    return app


def serve(cfg: Config) -> None:
    """Run the proxy until interrupted."""
    app = create_app(cfg, State(cfg.db_path))
    host, port = cfg.proxy.listen_host, cfg.proxy.listen_port
    log.info("metering proxy on http://%s:%d", host, port)
    web.run_app(
        app,
        host=host,
        port=port,
        print=None,
        handler_cancellation=True,
        **SERVER_KWARGS,
    )
