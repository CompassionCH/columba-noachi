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

SQLite runs on the event loop thread (see columba.controller.ledger). One
proxy per database: a lock file next to it is held from startup to shutdown.
"""

from __future__ import annotations

import asyncio
import fcntl
import inspect
import json
import logging
import os
import re
import sqlite3
import sys
import time
import zlib
from collections.abc import Awaitable, Iterator, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

import aiohttp
from aiohttp import web
from multidict import CIMultiDict
from yarl import URL

from columba.config import Config, PricesConfig
from columba.controller.github import SecretFileError, read_secret
from columba.controller.ledger import (
    Ledger,
    TokenInfo,
    TokenStore,
    Usage,
    clean_usage,
    cost_usd,
    has_totals,
    merge_usage,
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


class _SafeServerLogger:
    """Stands in for aiohttp's server logger. aiohttp's protocol errors quote
    the request's bytes in their messages and exceptions, so this logs only the
    exception's type: never a message, an argument or a traceback (FR9)."""

    def __init__(self, logger: logging.Logger) -> None:
        self._log = logger

    def _emit(self, level: int, exc_info: Any) -> None:
        if exc_info is True:
            exc_info = sys.exc_info()
        if isinstance(exc_info, BaseException):
            kind = type(exc_info).__name__
        elif isinstance(exc_info, tuple) and exc_info and exc_info[0] is not None:
            kind = exc_info[0].__name__
        else:
            kind = "-"
        self._log.log(level, "http server error (%s)", kind)

    def debug(self, *args: Any, **kw: Any) -> None:
        self._emit(logging.DEBUG, kw.get("exc_info"))

    def info(self, *args: Any, **kw: Any) -> None:
        self._emit(logging.INFO, kw.get("exc_info"))

    def warning(self, *args: Any, **kw: Any) -> None:
        self._emit(logging.WARNING, kw.get("exc_info"))

    def error(self, *args: Any, **kw: Any) -> None:
        self._emit(logging.ERROR, kw.get("exc_info"))

    def exception(self, *args: Any, **kw: Any) -> None:
        self._emit(logging.ERROR, kw.get("exc_info", True))

    def critical(self, *args: Any, **kw: Any) -> None:
        self._emit(logging.CRITICAL, kw.get("exc_info"))

    def log(self, level: int, *args: Any, **kw: Any) -> None:
        self._emit(level, kw.get("exc_info"))

    def isEnabledFor(self, level: int) -> bool:  # noqa: N802 (logging's name)
        return self._log.isEnabledFor(level)


# How the server runs, in production and in tests (FR9): no access log, a
# server logger that logs no request bytes, and request bodies never decoded
# (a compressed body is refused, not inflated).
SERVER_KWARGS: dict[str, Any] = {
    "access_log": None,
    "auto_decompress": False,
    "logger": _SafeServerLogger(logging.getLogger("columba.proxy.http")),
}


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


STALE_TOKEN = Refusal(401, "authentication_error", "Columba: invalid token")


class Hooks(Protocol):
    """Called under the review's lock, in this order, for each call:

    before_forward refuses or rewrites the parsed body; the proxy then picks
    the exact bytes it will send (the client's bytes when the body is
    unchanged) and revalidates the client's token; admit reserves against the
    token's budget, sized by those bytes. A refused call's row is rolled back
    and after_call is not called; otherwise after_call gets the settled row.
    """

    def before_forward(
        self, call_id: int, review_id: str, endpoint: str, body: dict[str, Any]
    ) -> dict[str, Any] | Refusal | Awaitable[dict[str, Any] | Refusal]: ...

    def admit(
        self,
        call_id: int,
        token: TokenInfo,
        endpoint: str,
        body: dict[str, Any],
        wire_bytes: int,
    ) -> Refusal | None | Awaitable[Refusal | None]: ...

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


def _web_searches(body: dict[str, Any]) -> list[dict[str, Any]]:
    tools = body.get("tools")
    if not isinstance(tools, list):
        return []
    return [
        tool
        for tool in tools
        if isinstance(tool, dict)
        and isinstance(tool.get("type"), str)
        and tool["type"].startswith("web_search")
    ]


def cap_web_search(body: dict[str, Any]) -> None:
    """Cap every web search tool's max_uses in place."""
    for tool in _web_searches(body):
        tool["max_uses"] = min(
            tool.get("max_uses", WEB_SEARCH_MAX_USES), WEB_SEARCH_MAX_USES
        )


class BudgetHooks:
    """Design §5: refuse what cannot be bounded, cap web search, and reserve the
    worst case of the bytes sent against the token's hard budget."""

    def __init__(self, ledger: Ledger, prices: PricesConfig):
        self._ledger = ledger
        self._prices = prices

    def before_forward(
        self, call_id: int, review_id: str, endpoint: str, body: dict[str, Any]
    ) -> dict[str, Any] | Refusal:
        if endpoint != MESSAGES:
            return body  # count_tokens is free
        reason = unbounded(body)
        if reason:
            return Refusal(400, "invalid_request_error", f"Columba: {reason}")
        cap_web_search(body)
        return body

    def admit(
        self,
        call_id: int,
        token: TokenInfo,
        endpoint: str,
        body: dict[str, Any],
        wire_bytes: int,
    ) -> Refusal | None:
        if endpoint != MESSAGES:
            return None
        searches = _web_searches(body)
        if not _is_int(body.get("max_tokens")) or not all(
            _is_int(t.get("max_uses")) for t in searches
        ):
            return Refusal(400, "invalid_request_error", "Columba: cannot bound cost")
        model = body.get("model")
        worst = worst_case_usd(
            model if isinstance(model, str) else None,
            body_bytes=wire_bytes,
            max_tokens=body["max_tokens"],
            web_search_uses=sum(max(0, t["max_uses"]) for t in searches),
            prices=self._prices,
        )
        committed = self._ledger.committed_usd(token.review_id, exclude_call_id=call_id)
        if worst > token.budget_usd - committed:
            # 403, never 429: Claude Code retries a 429
            return Refusal(403, "permission_error", BUDGET_EXHAUSTED)
        self._ledger.reserve(call_id, worst)
        return None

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
_PIECE = 1024 * 1024


class SseUsage:
    """Reads model and usage from an SSE stream fed in arbitrary chunks.

    Usage is cumulative: each update's valid counters win, nested objects
    merge by field, and a malformed counter never erases a known one. A
    stream is complete only with message_stop, no error event, nothing
    malformed, and input and output counts.
    """

    _WANTED = frozenset({"message_start", "message_delta", "message_stop", "error"})

    def __init__(self) -> None:
        self._buf = bytearray()
        self._event: str | None = None
        self._data: list[bytes] = []
        self._model: str | None = None
        self._usage: dict[str, Any] = {}
        self._started = False
        self._stopped = False
        self._errored = False
        self._malformed = False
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

    def _merge(self, usage: Any) -> None:
        clean, malformed = clean_usage(usage)
        self._usage = merge_usage(self._usage, clean)
        # parsing goes on: a later valid counter still counts
        self._malformed |= malformed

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
            self._started = True
            model = message.get("model")
            self._model = model if isinstance(model, str) else None
            self._merge(message.get("usage"))
        elif kind == "message_delta":
            if payload.get("usage") is not None:
                self._merge(payload["usage"])
        elif kind == "message_stop":
            self._stopped = True
        elif kind == "error":
            self._errored = True

    def outcome(self) -> Outcome:
        complete = (
            self._started
            and self._stopped
            and not self._errored
            and not self._broken
            and not self._malformed
            and has_totals(self._usage)
        )
        return Outcome(complete, self._model, self._usage or None)


_STRUCTURAL = re.compile(rb'["{}\[\],:]')
_STRING_STOP = re.compile(rb'["\\]')
_WHITESPACE = b" \t\r\n"


class _TopLevelMembers:
    """Pulls the chosen members of a top-level JSON object out of a stream of
    chunks. Only those members' bytes are kept; everything else is scanned
    and dropped, so an answer of any size reads in constant memory."""

    MAX_MEMBER = 1024 * 1024
    MAX_KEY = 256

    def __init__(self, wanted: frozenset[str]) -> None:
        self._wanted = wanted
        self.members: dict[str, bytes] = {}
        self.closed = False
        self.failed = False
        self._depth = 0
        self._in_string = False
        self._escaped = False
        self._expect_key = False
        self._key: bytearray | None = None  # the member name being read
        self._name: str | None = None  # the current member's name
        self._value: bytearray | None = None  # a wanted value being read

    def feed(self, data: bytes) -> None:
        if self.closed or self.failed:
            return
        i, n = 0, len(data)
        key_from = 0 if self._key is not None else -1
        value_from = 0 if self._value is not None else -1
        while i < n:
            if self._in_string:
                if self._escaped:
                    self._escaped = False
                    i += 1
                    continue
                found = _STRING_STOP.search(data, i)
                if found is None:
                    break
                j = found.start()
                i = j + 1
                if data[j] == 0x5C:  # a backslash escapes the next byte
                    self._escaped = True
                    continue
                self._in_string = False
                if self._key is not None:
                    self._key += data[key_from:j]
                    self._name = self._decode_key(bytes(self._key))
                    self._key, key_from = None, -1
                    self._expect_key = False
                continue
            if self._depth == 0:
                while i < n and data[i] in _WHITESPACE:
                    i += 1
                if i == n:
                    break
                if data[i] != 0x7B:  # the answer must be one object
                    self.failed = True
                    return
                self._depth, self._expect_key = 1, True
                i += 1
                continue
            found = _STRUCTURAL.search(data, i)
            if found is None:
                break
            j = found.start()
            c = data[j]
            i = j + 1
            if c == 0x22:  # "
                self._in_string = True
                if self._depth == 1 and self._expect_key:
                    self._key, key_from = bytearray(), i
            elif c in (0x7B, 0x5B):  # { [
                self._depth += 1
            elif c in (0x7D, 0x5D):  # } ]
                self._depth -= 1
                if self._depth == 0:
                    if self._value is not None:
                        self._end_value(data[value_from:j])
                    self.closed = True
                    return
            elif c == 0x3A and self._depth == 1:  # :
                if self._name in self._wanted and self._value is None:
                    self._value, value_from = bytearray(), i
            elif c == 0x2C and self._depth == 1:  # ,
                if self._value is not None:
                    self._end_value(data[value_from:j])
                    value_from = -1
                self._expect_key, self._name = True, None
        if self._key is not None:
            self._key += data[key_from:n]
            del self._key[self.MAX_KEY :]
        if self._value is not None:
            self._value += data[value_from:n]
            if len(self._value) > self.MAX_MEMBER:
                self.failed = True

    def _decode_key(self, raw: bytes) -> str | None:
        try:
            name = json.loads(b'"' + raw + b'"')
        except ValueError:
            return None
        return name if isinstance(name, str) else None

    def _end_value(self, tail: bytes) -> None:
        assert self._value is not None and self._name is not None
        raw = bytes(self._value) + tail
        self._value = None
        if len(raw) > self.MAX_MEMBER:
            self.failed = True
            return
        self.members[self._name] = raw.strip()


def _json_value(raw: bytes | None) -> Any:
    if raw is None:
        return None
    try:
        return json.loads(raw)
    except ValueError:
        return None


class JsonUsage:
    """Reads model and usage from a JSON answer without keeping it whole."""

    def __init__(self) -> None:
        self._scan = _TopLevelMembers(frozenset({"type", "model", "usage"}))

    def feed(self, chunk: bytes) -> None:
        self._scan.feed(chunk)

    def outcome(self) -> Outcome:
        members = self._scan.members
        model = _json_value(members.get("model"))
        model = model if isinstance(model, str) else None
        usage, malformed = clean_usage(_json_value(members.get("usage")))
        complete = (
            self._scan.closed
            and not self._scan.failed
            and _json_value(members.get("type")) == "message"
            and not malformed
            and has_totals(usage)
        )
        return Outcome(complete, model, usage or None)


class _Decoder:
    """Decodes the parser's copy of an answer the upstream compressed anyway;
    the client still gets the bytes as sent. Unknown codings fail."""

    _WBITS = {
        "gzip": 16 + zlib.MAX_WBITS,
        "x-gzip": 16 + zlib.MAX_WBITS,
        "deflate": zlib.MAX_WBITS,
    }

    def __init__(self, content_encoding: str) -> None:
        codings = [
            c.strip().lower()
            for c in content_encoding.split(",")
            if c.strip() and c.strip().lower() != "identity"
        ]
        self.failed = len(codings) > 1 or any(c not in self._WBITS for c in codings)
        self._z = (
            zlib.decompressobj(self._WBITS[codings[0]])
            if codings and not self.failed
            else None
        )

    def decode(self, data: bytes) -> Iterator[bytes]:
        if self.failed:
            return
        if self._z is None:
            yield data
            return
        try:
            piece = self._z.decompress(data, _PIECE)
            while True:
                if piece:
                    yield piece
                if not self._z.unconsumed_tail:
                    break
                piece = self._z.decompress(self._z.unconsumed_tail, _PIECE)
        except zlib.error:
            self.failed = True

    def finish(self) -> Iterator[bytes]:
        if self.failed or self._z is None:
            return
        try:
            tail = self._z.flush()
        except zlib.error:
            self.failed = True
            return
        if tail:
            yield tail
        if not self._z.eof:
            self.failed = True  # the compressed answer was cut


class UsageReader:
    """The parser's side of the relay: it never raises into the relay."""

    def __init__(self, content_type: str, content_encoding: str) -> None:
        self._decoder = _Decoder(content_encoding)
        self._parser = (
            SseUsage()
            if content_type.lower().startswith("text/event-stream")
            else JsonUsage()
        )
        self._failed = False
        self._outcome: Outcome | None = None

    def feed(self, chunk: bytes) -> None:
        if self._failed:
            return
        try:
            for piece in self._decoder.decode(chunk):
                self._parser.feed(piece)
        except Exception as e:
            log.error("usage parser failed: %s", type(e).__name__)
            self._failed = True

    def outcome(self) -> Outcome:
        if self._outcome is None:
            try:
                for piece in self._decoder.finish():
                    self._parser.feed(piece)
                outcome = self._parser.outcome()
            except Exception as e:
                log.error("usage parser failed: %s", type(e).__name__)
                outcome, self._failed = _NOTHING, True
            if self._failed or self._decoder.failed:
                outcome = Outcome(False, outcome.model, outcome.usage)
            self._outcome = outcome
        return self._outcome


# --- the proxy ---------------------------------------------------------------


class _BadBody(ValueError):
    pass


class ProxyLockError(RuntimeError):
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


def _tokens_of(headers: Mapping[str, str], name: str) -> list[str]:
    """The comma-separated tokens of every field of that name, lowercased."""
    return [
        token.strip().lower()
        for value in headers.getall(name, [])  # type: ignore[attr-defined]
        for token in value.split(",")
    ]


def _identity_only(headers: Mapping[str, str]) -> bool:
    return all(
        coding == "identity" for coding in _tokens_of(headers, "Content-Encoding")
    )


def _hop_by_hop(headers: Mapping[str, str]) -> frozenset[str]:
    """Fields that stop at this hop: the fixed ones and those Connection names."""
    return _HOP_BY_HOP | {t for t in _tokens_of(headers, "Connection") if t}


def _forwarded(name: str) -> bool:
    lower = name.lower()
    if lower in ("content-type", "accept", "user-agent"):
        return True
    if lower.startswith("anthropic-"):
        # the key pins the funded workspace; a client must not pick another
        return lower != "anthropic-workspace-id"
    return lower.startswith("x-claude-code-")


def lock_path(db_path: Path) -> Path:
    return db_path.with_name(db_path.name + ".proxy.lock")


def _database_file(state: State) -> Path | None:
    for row in state.db.execute("PRAGMA database_list"):
        if row[1] == "main":
            return Path(row[2]) if row[2] else None
    return None


class _DatabaseLock:
    """One proxy per database: only the proxy that holds the lock may turn
    pending rows incomplete. An flock, held from startup to shutdown."""

    def __init__(self, path: Path) -> None:
        self._path = path
        self._fd: int | None = None

    def acquire(self) -> None:
        fd = os.open(self._path, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            os.close(fd)
            raise ProxyLockError(
                f"another metering proxy holds {self._path.name}"
            ) from None
        self._fd = fd

    def release(self) -> None:
        if self._fd is not None:
            fcntl.flock(self._fd, fcntl.LOCK_UN)
            os.close(self._fd)
            self._fd = None


async def _resolved(value: Any) -> Any:
    return await value if inspect.isawaitable(value) else value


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
        self.hooks: Hooks = hooks or BudgetHooks(self.ledger, cfg.prices)
        self._timeout = timeout
        self._locks: dict[str, asyncio.Lock] = {}
        self._session: aiohttp.ClientSession | None = None
        db_file = _database_file(state)
        self._db_lock = _DatabaseLock(lock_path(db_file)) if db_file else None

    def __repr__(self) -> str:
        return f"<Proxy to {self._origin}>"

    # lifecycle

    async def on_startup(self, app: web.Application) -> None:
        if self._db_lock is not None:
            self._db_lock.acquire()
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
        if self._db_lock is not None:
            self._db_lock.release()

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
        if token is None or info is None:
            log.info("refused %s: 401 invalid proxy token", path)
            return api_error(401, "authentication_error", "Columba: invalid token")
        if not _identity_only(request.headers):
            return api_error(
                415, "invalid_request_error", "Columba: compressed bodies not allowed"
            )
        raw = await request.read()
        try:
            pristine = parse_body(raw)
        except _BadBody as e:
            return api_error(400, "invalid_request_error", f"Columba: {e}")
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
            refusal, data = await self._admit(call, token, raw, pristine)
        except asyncio.CancelledError:
            self.ledger.discard(call.id)
            raise
        except Exception as e:
            log.error("call %d: admission failed: %s", call.id, type(e).__name__)
            self.ledger.discard(call.id)
            return api_error(500, "api_error", "Columba: internal error")
        if refusal is not None:
            # nothing forwarded: the provisional row is rolled back
            self.ledger.discard(call.id)
            log.info(
                "review=%s %s refused: %d %s",
                call.review_id,
                path,
                refusal.status,
                refusal.kind,
            )
            return api_error(refusal.status, refusal.kind, refusal.message)
        return await self._relay(request, call, data, beta=query == "beta=true")

    async def _admit(
        self, call: _Call, token: str, raw: bytes, pristine: dict[str, Any]
    ) -> tuple[Refusal | None, bytes]:
        """Under the review's lock: hooks, exact outbound bytes, a token still
        valid, and the reservation. Returns a refusal or the bytes to send."""
        body = json.loads(raw)  # the hooks' own copy, to rewrite if they must
        lock = self._locks.setdefault(call.review_id, asyncio.Lock())
        async with lock:
            result = await _resolved(
                self.hooks.before_forward(call.id, call.review_id, call.endpoint, body)
            )
            if isinstance(result, Refusal):
                return result, b""
            if result == pristine:
                data = raw
            else:
                log.info("call %d: request body rewritten by the proxy", call.id)
                data = json.dumps(result, separators=(",", ":")).encode()
            # the token may have expired, been revoked or replaced meanwhile
            current = self.tokens.lookup(token)
            if current is None or current.review_id != call.review_id:
                return STALE_TOKEN, b""
            verdict = self.hooks.admit(
                call.id, current, call.endpoint, result, len(data)
            )
            if inspect.isawaitable(verdict):
                verdict = await verdict
                if self.tokens.lookup(token) is None:
                    return STALE_TOKEN, b""
            if isinstance(verdict, Refusal):
                return verdict, b""
            return None, data

    def _upstream_headers(self, headers: Mapping[str, str]) -> CIMultiDict[str]:
        stop = _hop_by_hop(headers)
        out: CIMultiDict[str] = CIMultiDict()
        for name, value in headers.items():
            if _forwarded(name) and name.lower() not in stop:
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
        reader: UsageReader | None = None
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
                reader = UsageReader(
                    upstream.headers.get("Content-Type", ""),
                    ",".join(upstream.headers.getall("Content-Encoding", [])),
                )
                response = web.StreamResponse(status=status, reason=upstream.reason)
                stop = _hop_by_hop(upstream.headers)
                for name, value in upstream.headers.items():
                    if name.lower() not in stop:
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
            if response is None or not response.prepared:
                timeout = isinstance(e, asyncio.TimeoutError)
                failure = 504 if timeout else 502
                self._finish(
                    call, status, request_id, reader, relayed=False, failure=failure
                )
                return api_error(
                    failure,
                    "api_error",
                    "Columba: upstream timed out"
                    if timeout
                    else "Columba: relay failed",
                )
            self._finish(call, status, request_id, reader, relayed=False)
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
        reader: UsageReader | None,
        *,
        relayed: bool,
        failure: int | None = None,
    ) -> None:
        """Settle a forwarded call. `status` is the upstream's (None when no
        answer came); `failure` the status the client got instead."""
        recorded = status if status is not None else failure
        if call.endpoint == COUNT_TOKENS:
            # free, answered or not
            self._settle(call, "settled", recorded, request_id, Usage(), 0.0)
            return
        if status is not None and not 200 <= status < 300:
            # an error answer (or redirect) processed no tokens
            self._settle(call, "settled", status, request_id, Usage(), 0.0)
            return
        outcome = reader.outcome() if reader is not None else _NOTHING
        evidence = outcome.usage or {}
        usage, cost, readable = Usage(), 0.0, True
        if evidence:
            try:
                usage = Usage.from_api(evidence)
                # price by the response's model; without one, as an unknown
                # model (the request's model is the client's word)
                cost = cost_usd(outcome.model, evidence, self._prices)
            except ValueError:
                usage, cost, readable = Usage(), 0.0, False
        ok = relayed and readable and outcome.complete and status is not None
        self._settle(
            call,
            "settled" if ok else "incomplete",
            recorded,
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
        fields = {
            "http_status": status,
            "model": response_model,
            "request_id": request_id[:200] if request_id else None,
        }
        try:
            settled = self.ledger.settle(
                call.id, state=state, usage=usage, cost_usd=cost, **fields
            )
        except (ValueError, OverflowError, sqlite3.Error) as e:
            # never leave the row pending: incomplete at its reservation
            log.error("call %d: usage not recordable (%s)", call.id, type(e).__name__)
            state, usage = "incomplete", Usage()
            settled = self.ledger.settle(
                call.id, state=state, usage=usage, cost_usd=0.0, **fields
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
    """Run the proxy until interrupted. Raises ProxyLockError when another
    proxy already serves this database."""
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
