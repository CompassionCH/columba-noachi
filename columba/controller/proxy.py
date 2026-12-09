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
import contextvars
import fcntl
import inspect
import json
import logging
import os
import re
import sqlite3
import sys
import threading
import time
import zlib
from collections.abc import Awaitable, Callable, Iterator, Mapping
from contextlib import suppress
from dataclasses import dataclass
from decimal import ROUND_CEILING, Decimal
from pathlib import Path
from typing import Any, Protocol

import aiohttp
from aiohttp import web
from multidict import CIMultiDict
from yarl import URL

from columba import session
from columba.config import Config, PricesConfig, ReviewConfig
from columba.controller.github import SecretFileError, read_secret
from columba.controller.ledger import (
    MICRO,
    Ledger,
    TokenInfo,
    TokenStore,
    Usage,
    clean_usage,
    has_totals,
    measure,
    merge_usage,
    usd,
    worst_case_usd,
)
from columba.controller.state import PROXY_BUSY_TIMEOUT_SECONDS, State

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
# Story 7.5: a final-turn call's count_tokens request (free) and the
# request whose headers it carries (the handler's task's own value).
COUNT_TIMEOUT = aiohttp.ClientTimeout(total=60, connect=10)
# M3: an uncounted call's input, for the reserve, is estimated at one token
# per this many bytes (cautious: Claude Code's requests run about 3.5)
BYTES_PER_TOKEN_ESTIMATE = 3
_REQUEST: contextvars.ContextVar[tuple[Mapping[str, str], bool]] = (
    contextvars.ContextVar("columba_proxy_request")
)
BUDGET_EXHAUSTED = "Columba: this review reached its spending limit"
# How long a call that does not fit waits for the review's calls in flight to
# settle before it is refused and the review latched (story 1.5).
WAIT_FOR_SETTLEMENT = 120.0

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


@dataclass(frozen=True)
class Forward:
    """What before_forward lets through. rewritten=False sends the client's
    bytes as they came (any change to `body` is then ignored); True sends
    `body` serialized."""

    body: dict[str, Any]
    rewritten: bool = False


@dataclass(frozen=True)
class Wait:
    """admit's answer for a call that may fit once its review's calls in
    flight settle: the proxy waits outside the review's lock and asks again."""


WAIT = Wait()
STALE_TOKEN = Refusal(401, "authentication_error", "Columba: invalid token")
# 403, never 429: Claude Code retries a 429
SPENDING_LIMIT = Refusal(403, "permission_error", BUDGET_EXHAUSTED)
# Story 7.5 (C12): refusals that never latch. The session's turn ends on
# them (a 403 is not retried); the runner's final turn follows.
FINAL_DUE = Refusal(
    403,
    "permission_error",
    "Columba: this review's budget is kept for its final turn",
)
FINAL_BOUND = Refusal(
    403,
    "permission_error",
    "Columba: a final-turn call must stay within its bound"
    " (input, max_tokens, no web search)",
)
FINAL_UNCOUNTED = Refusal(
    403, "permission_error", "Columba: the final-turn call could not be counted"
)


class Hooks(Protocol):
    """Called under the review's lock, in this order, for each call:

    before_forward refuses, or lets the body through and says whether it
    rewrote it; the proxy then fixes the exact bytes it will send (the
    client's bytes unless rewritten) and revalidates the client's token;
    admit gets those bytes parsed and their length, and reserves against the
    token's budget. It may answer WAIT: the proxy then releases the lock,
    waits for a settle or discard of the review's calls (at most until the
    deadline set when the call arrived), revalidates the token under the lock
    and asks admit again. A hook that answers WAIT also implements
    wait_expired(call_id, token) -> Refusal, called under the lock when admit
    still answers WAIT past the deadline. A refused call's row is rolled back
    and after_call is not called; otherwise after_call gets the settled row.
    """

    def before_forward(
        self, call_id: int, review_id: str, endpoint: str, body: dict[str, Any]
    ) -> Forward | Refusal | Awaitable[Forward | Refusal]: ...

    def admit(
        self,
        call_id: int,
        token: TokenInfo,
        endpoint: str,
        body: dict[str, Any],
        wire_bytes: int,
    ) -> Refusal | Wait | None | Awaitable[Refusal | Wait | None]: ...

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


def cap_web_search(body: dict[str, Any]) -> bool:
    """Cap every web search tool's max_uses in place; True if any changed."""
    changed = False
    for tool in _web_searches(body):
        uses = min(tool.get("max_uses", WEB_SEARCH_MAX_USES), WEB_SEARCH_MAX_USES)
        if "max_uses" not in tool or tool["max_uses"] != uses:
            tool["max_uses"] = uses
            changed = True
    return changed


class BudgetHooks:
    """Design §5: refuse what cannot be bounded, cap web search, and reserve the
    worst case of the bytes sent against the token's hard budget.

    The final reserve (story 7.5 D5, C12): until the runner's final turn
    opens it (`final_open`), a call is admitted only if its worst case fits
    the budget minus the reserve (`final_turn_calls` calls at the final
    bound). One that does not is refused without latching (FINAL_DUE) and
    marks the review `final_due`; so is every later ordinary call, and a
    call whose wait for room expires. Once the reserve is open, only calls
    within the final bound are admitted, against the full budget, reserved
    at their input as /v1/messages/count_tokens counts it plus their
    max_tokens: one outside the bound, or whose count fails, is refused
    without latching; one within it that still does not fit latches.

    The runaway guard (story 1.5, FR35): a settlement that leaves the review
    above its budget latches it (in the ledger, with the settlement). Once
    latched, every later paid call of the review is refused, however small,
    also after a restart (the latch is in SQLite). Money is compared
    exactly, as Decimal."""

    def __init__(
        self,
        ledger: Ledger,
        prices: PricesConfig,
        tokens: TokenStore,
        review: ReviewConfig | None = None,
        count_tokens: Callable[[dict[str, Any]], Awaitable[int | None]] | None = None,
    ):
        self._ledger = ledger
        self._prices = prices
        self._tokens = tokens
        self._review = review if review is not None else ReviewConfig()
        self._count_tokens = count_tokens
        # gate 7.5 A1: per call admitted or waiting, its review and the
        # most input tokens it can have (counted, else its bytes)
        self._sizes: dict[int, tuple[str, int]] = {}
        # M2: the calls whose input count_tokens counted (their worst case
        # is priced at that count, not at their bytes)
        self._counted: dict[int, int] = {}

    def _committed(self, call_id: int, token: TokenInfo) -> Decimal:
        return self._ledger.committed_usd(token.review_id, exclude_call_id=call_id)

    def _latch(self, review_id: str) -> None:
        if self._tokens.mark_exhausted(review_id):
            log.warning("review=%s reached its spending limit", review_id)

    def _final_due(self, review_id: str, floor_tokens: int = 0) -> Refusal:
        """`floor_tokens` (M1): the refused call's input size; the final
        bound covers it, as the final turn resumes that conversation."""
        if self._tokens.mark_final_due(review_id, floor_tokens=floor_tokens):
            log.warning("review=%s reached its final reserve", review_id)
        return FINAL_DUE

    def reserve_usd(self, review_id: str, *, at_least: int = 0) -> Decimal:
        return self._ledger.final_reserve_usd(
            review_id, self._review, self._prices, at_least=at_least
        )

    def before_forward(
        self, call_id: int, review_id: str, endpoint: str, body: dict[str, Any]
    ) -> Forward | Refusal:
        if endpoint != MESSAGES:
            return Forward(body)  # count_tokens is free
        reason = unbounded(body)
        if reason:
            return Refusal(400, "invalid_request_error", f"Columba: {reason}")
        cap = (
            self._review.final_turn_max_output_tokens
            if self._tokens.final_open(review_id)
            else self._review.max_output_tokens
        )
        clamped = clamp_output(body, cap)
        return Forward(body, rewritten=cap_web_search(body) or clamped)

    def admit(
        self,
        call_id: int,
        token: TokenInfo,
        endpoint: str,
        body: dict[str, Any],
        wire_bytes: int,
    ) -> Refusal | Wait | None | Awaitable[Refusal | Wait | None]:
        if endpoint != MESSAGES:
            return None
        review_id = token.review_id
        if self._tokens.exhausted(review_id):
            return SPENDING_LIMIT
        searches = _web_searches(body)
        if not _is_int(body.get("max_tokens")) or not all(
            _is_int(t.get("max_uses")) for t in searches
        ):
            return Refusal(400, "invalid_request_error", "Columba: cannot bound cost")
        if self._tokens.final_open(review_id):
            return self._admit_final(call_id, token, body)
        if self._tokens.final_due(review_id):
            return self._refuse_due(call_id, token, body, wire_bytes)
        largest = self._ledger.largest_request_tokens(review_id)
        if (
            wire_bytes > largest
            and call_id not in self._sizes
            and self._count_tokens is not None
        ):
            # gate 7.5 A1: this call may raise the final bound; its exact
            # input sizes the reserve it must leave (the recorded bound if
            # the count fails)
            return self._admit_counted(call_id, token, body, wire_bytes)
        return self._admit_ordinary(call_id, token, body, wire_bytes)

    async def _admit_counted(
        self, call_id: int, token: TokenInfo, body: dict[str, Any], wire_bytes: int
    ) -> Refusal | Wait | None:
        size = await self._admit_counted_size(call_id, token, body, wire_bytes)
        if self._tokens.exhausted(token.review_id):  # meanwhile
            return SPENDING_LIMIT
        if self._tokens.final_due(token.review_id):  # meanwhile: M1, its floor
            self._sizes.pop(call_id, None)
            self._counted.pop(call_id, None)
            return self._final_due(token.review_id, size)
        return self._admit_ordinary(call_id, token, body, wire_bytes)

    async def _admit_counted_size(
        self, call_id: int, token: TokenInfo, body: dict[str, Any], wire_bytes: int
    ) -> int:
        """The call's input as count_tokens counts it, else estimated (M3);
        kept in `_sizes` (and `_counted` when counted)."""
        counted = None
        try:
            counted = await self._count_tokens(count_tokens_body(body))
        except Exception as error:  # noqa: BLE001 - its bytes bound it
            log.warning(
                "review=%s count_tokens failed (%s)",
                token.review_id,
                type(error).__name__,
            )
        size = counted if _is_int(counted) and 0 <= counted <= wire_bytes else None
        if size is None:
            # M3: a failed count (429, 529, timeout) is no reason to refuse
            # the call nor to set final_due; the reserve is sized at a
            # cautious estimate of its input, a third of its bytes (between
            # the recorded bound and the raw bytes), and its worst case
            # stays priced at its bytes
            size = max(
                self._ledger.largest_request_tokens(token.review_id),
                min(wire_bytes, -(-wire_bytes // BYTES_PER_TOKEN_ESTIMATE)),
            )
            log.warning(
                "review=%s call not counted: reserve at %d tokens estimated",
                token.review_id,
                size,
            )
        else:
            self._counted[call_id] = size
        self._sizes[call_id] = (token.review_id, size)
        return size

    def _refuse_due(
        self, call_id: int, token: TokenInfo, body: dict[str, Any], wire_bytes: int
    ) -> Refusal | Awaitable[Refusal]:
        """An ordinary call after final_due is refused; M1 (recheck): when
        it may be larger than the bound covers, its size (counted, else
        estimated) raises the floor, as the final turn may resume it."""
        review_id = token.review_id
        covered = max(
            self._ledger.largest_request_tokens(review_id),
            self._ledger.final_floor_tokens(review_id),
        )
        if wire_bytes <= covered or self._count_tokens is None:
            return FINAL_DUE
        return self._refuse_due_counted(call_id, token, body, wire_bytes)

    async def _refuse_due_counted(
        self, call_id: int, token: TokenInfo, body: dict[str, Any], wire_bytes: int
    ) -> Refusal:
        await self._admit_counted_size(call_id, token, body, wire_bytes)
        known = self._sizes.pop(call_id, None)
        self._counted.pop(call_id, None)
        return self._final_due(token.review_id, known[1] if known else 0)

    def _size(self, call_id: int, review_id: str, wire_bytes: int) -> int:
        """At most this many input tokens: its count, else its bytes."""
        known = self._sizes.get(call_id)
        if known is None:
            size = min(wire_bytes, self._ledger.largest_request_tokens(review_id))
            if self._count_tokens is None:
                size = wire_bytes  # no count: the bytes bound it
            self._sizes[call_id] = (review_id, size)
            return size
        return known[1]

    def _in_flight_size(self, review_id: str, call_id: int) -> int:
        """The largest input of the review's other calls in flight (they
        are recorded once settled, and raise the final bound then)."""
        pending = self._ledger.pending_ids(review_id)
        largest = 0
        for other, (owner, size) in list(self._sizes.items()):
            if owner != review_id or other == call_id:
                continue
            if other not in pending:
                del self._sizes[other]  # settled or discarded
                self._counted.pop(other, None)
            else:
                largest = max(largest, size)
        return largest

    def _admit_ordinary(
        self, call_id: int, token: TokenInfo, body: dict[str, Any], wire_bytes: int
    ) -> Refusal | Wait | None:
        review_id = token.review_id
        searches = _web_searches(body)
        model = body.get("model")
        # M2: priced at its counted input when there is one, else its
        # bytes, and at its max_tokens as sent (clamped to the session's
        # cap by before_forward)
        worst = worst_case_usd(
            model if isinstance(model, str) else None,
            body_bytes=self._counted.get(call_id, wire_bytes),
            max_tokens=body["max_tokens"],
            web_search_uses=sum(max(0, t["max_uses"]) for t in searches),
            prices=self._prices,
        ).quantize(MICRO, rounding=ROUND_CEILING)  # exactly what is reserved
        # gate 7.5 A1: the reserve as it will be once this call and the
        # calls in flight are recorded
        size = self._size(call_id, review_id, wire_bytes)
        at_least = max(size, self._in_flight_size(review_id, call_id))
        room = usd(token.budget_usd) - self.reserve_usd(review_id, at_least=at_least)
        if self._committed(call_id, token) + worst <= room:
            self._ledger.reserve(call_id, worst)
            return None
        if self._ledger.reserved_in_flight(review_id, exclude_call_id=call_id):
            return WAIT
        self._sizes.pop(call_id, None)
        self._counted.pop(call_id, None)
        return self._final_due(review_id, size)

    async def _admit_final(
        self, call_id: int, token: TokenInfo, body: dict[str, Any]
    ) -> Refusal | Wait | None:
        """A call of the final turn: within the bound, against the full
        budget, reserved at its counted input plus its max_tokens."""
        review_id = token.review_id
        bound = self._ledger.final_bound(review_id, self._review)
        if _web_searches(body):
            return FINAL_BOUND
        if body["max_tokens"] > bound.output_tokens or body["max_tokens"] < 0:
            return FINAL_BOUND
        counted = None
        if self._count_tokens is not None:
            try:
                counted = await self._count_tokens(count_tokens_body(body))
            except Exception as error:  # noqa: BLE001 - refused, never latched
                log.warning(
                    "review=%s count_tokens failed (%s)",
                    review_id,
                    type(error).__name__,
                )
        if not _is_int(counted) or counted < 0:
            return FINAL_UNCOUNTED
        if counted > bound.input_tokens:
            return FINAL_BOUND
        if self._tokens.exhausted(review_id):  # meanwhile
            return SPENDING_LIMIT
        model = body.get("model")
        worst = worst_case_usd(
            model if isinstance(model, str) else None,
            body_bytes=counted,
            max_tokens=body["max_tokens"],
            web_search_uses=0,
            prices=self._prices,
        ).quantize(MICRO, rounding=ROUND_CEILING)
        committed = self._committed(call_id, token)
        if committed + worst <= usd(token.budget_usd):
            self._ledger.reserve(call_id, worst)
            return None
        if self._ledger.reserved_in_flight(review_id, exclude_call_id=call_id):
            return WAIT
        self._latch(review_id)
        return SPENDING_LIMIT

    def wait_expired(self, call_id: int, token: TokenInfo) -> Refusal:
        """Nothing freed room before the deadline. A final-turn call within
        its bound latches; any other is refused without latching, the
        review marked `final_due`."""
        if self._tokens.final_open(token.review_id):
            self._latch(token.review_id)
            return SPENDING_LIMIT
        known = self._sizes.pop(call_id, None)
        self._counted.pop(call_id, None)
        return self._final_due(token.review_id, known[1] if known else 0)

    def after_call(self, call_id: int, row: dict[str, Any]) -> None:
        self._sizes.pop(call_id, None)  # recorded now: the ledger has it
        self._counted.pop(call_id, None)


def clamp_output(body: dict[str, Any], cap: int) -> bool:
    """Milestone 2 recheck: a /v1/messages body asks for at most `cap`
    output tokens, whatever the client sent (the proxy reserves what it
    forwards, never what the CLI is assumed to obey). An enabled thinking
    budget is lowered below the new max_tokens, as the API requires. True
    if the body changed."""
    if not _is_int(body.get("max_tokens")) or body["max_tokens"] <= cap:
        return False
    body["max_tokens"] = cap
    thinking = body.get("thinking")
    if (
        isinstance(thinking, dict)
        and thinking.get("type") == "enabled"
        and _is_int(thinking.get("budget_tokens"))
        and thinking["budget_tokens"] >= cap
    ):
        thinking["budget_tokens"] = cap - 1
    return True


def count_tokens_body(body: dict[str, Any]) -> dict[str, Any]:
    """C12: the /v1/messages/count_tokens body of a final-turn call: only
    `session.COUNT_TOKENS_FIELDS` that the call has (never max_tokens,
    stream, metadata or sampling fields, which the endpoint refuses)."""
    return {name: body[name] for name in session.COUNT_TOKENS_FIELDS if name in body}


# --- usage readers -----------------------------------------------------------


@dataclass(frozen=True)
class Outcome:
    complete: bool
    model: str | None
    usage: dict[str, Any] | None
    # story 3.7: a stream's message_start stated its input side and nothing
    # in the stream was malformed, so a cut call can be booked at its usage
    seen: bool = False


_NOTHING = Outcome(False, None, None)
# The longest SSE line or event data the parser reads; longer is malformed.
_MAX_PENDING = 16 * 1024 * 1024
# The largest JSON answer the parser buffers; larger is unreadable.
_MAX_JSON = 64 * 1024 * 1024
_PIECE = 1024 * 1024


def _reject_constant(name: str) -> Any:
    raise ValueError(f"non-finite number {name}")


def _strict_loads(raw: bytes | bytearray) -> Any:
    """JSON as the standard defines it: NaN and Infinity are not numbers."""
    return json.loads(raw, parse_constant=_reject_constant)


class SseUsage:
    """Reads model and usage from an SSE stream fed in arbitrary chunks.

    Usage is cumulative: each update's valid counters win, nested objects
    merge by field, iterations by position, and a malformed counter never
    erases a known one. A usage object counts as soon as its event is
    complete. A malformed event (bad JSON, bad counters, a line or data over
    the limit) marks the call incomplete and parsing resumes at the next
    event, so the outcome never depends on where chunks are cut. Complete
    only with message_stop, no error event, nothing malformed, and input and
    output counts.
    """

    _WANTED = frozenset({"message_start", "message_delta", "message_stop", "error"})

    def __init__(self) -> None:
        self._buf = bytearray()
        self._discarding = False  # dropping the rest of an over-long line
        self._skip_event = False  # the current event had an over-long part
        self._event: str | None = None
        self._data: list[bytes] = []
        self._data_size = 0
        self._model: str | None = None
        self._usage: dict[str, Any] = {}
        self._started = False
        self._input_seen = False
        self._stopped = False
        self._errored = False
        self._malformed = False

    def feed(self, chunk: bytes) -> None:
        if self._discarding:
            newline = chunk.find(b"\n")
            if newline < 0:
                return
            chunk = chunk[newline + 1 :]
            self._discarding = False
        self._buf += chunk
        begin = 0
        while (end := self._buf.find(b"\n", begin)) >= 0:
            line = bytes(self._buf[begin:end])
            begin = end + 1
            if len(line) > _MAX_PENDING:
                self._overlong()
            else:
                self._line(line[:-1] if line.endswith(b"\r") else line)
        del self._buf[:begin]
        if len(self._buf) > _MAX_PENDING:
            self._buf.clear()
            self._discarding = True
            self._overlong()

    def _overlong(self) -> None:
        self._malformed = True
        self._skip_event = True
        self._data, self._data_size = [], 0

    def _line(self, line: bytes) -> None:
        if not line:
            self._dispatch()
            return
        if self._skip_event or line.startswith(b":"):
            return
        name, _, value = line.partition(b":")
        if value.startswith(b" "):
            value = value[1:]
        if name == b"event":
            self._event = value.decode("utf-8", "replace")
        elif name == b"data" and (self._event is None or self._event in self._WANTED):
            self._data.append(value)
            self._data_size += len(value)
            if self._data_size > _MAX_PENDING:
                self._overlong()

    def _merge(self, usage: Any) -> None:
        clean, malformed = clean_usage(usage)
        self._usage = merge_usage(self._usage, clean)
        self._malformed |= malformed

    def _dispatch(self) -> None:
        event, data, skip = self._event, self._data, self._skip_event
        self._event, self._data, self._data_size = None, [], 0
        self._skip_event = False
        if skip or not data:
            return
        try:
            payload = _strict_loads(b"\n".join(data))
        except (ValueError, RecursionError):
            payload = None
        if not isinstance(payload, dict):
            if event in self._WANTED:
                self._malformed = True
            return
        kind = event or payload.get("type")
        if kind == "message_start":
            message = payload.get("message")
            if not isinstance(message, dict):
                self._malformed = True
                return
            self._started = True
            model = message.get("model")
            self._model = model if isinstance(model, str) else None
            self._merge(message.get("usage"))
            self._input_seen = "input_tokens" in self._usage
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
            and not self._malformed
            and has_totals(self._usage)
        )
        seen = self._started and self._input_seen and not self._malformed
        return Outcome(complete, self._model, self._usage or None, seen)


class JsonUsage:
    """Reads model and usage from a JSON answer: its copy is buffered up to
    _MAX_JSON (the client still gets the bytes as they arrive) and parsed
    whole at the end. Malformed, cut or over the cap: nothing is read."""

    def __init__(self) -> None:
        self._buf = bytearray()
        self._over = False

    def feed(self, chunk: bytes) -> None:
        if self._over:
            return
        if len(self._buf) + len(chunk) > _MAX_JSON:
            self._over = True
            self._buf = bytearray()
            return
        self._buf += chunk

    def outcome(self) -> Outcome:
        if self._over:
            return _NOTHING
        try:
            data = _strict_loads(self._buf)
        except (ValueError, RecursionError):
            return _NOTHING
        if not isinstance(data, dict):
            return _NOTHING
        model = data.get("model")
        model = model if isinstance(model, str) else None
        usage, malformed = clean_usage(data.get("usage"))
        complete = data.get("type") == "message" and not malformed and has_totals(usage)
        return Outcome(complete, model, usage or None)


class _Decoder:
    """Decodes the parser's copy of an answer the upstream compressed anyway;
    the client still gets the bytes as sent. gzip may have several members;
    bytes after a deflate stream, a cut stream or an unknown coding fail."""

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
        self._coding = codings[0] if codings and not self.failed else None
        self._z = self._member() if self._coding else None

    def _member(self) -> Any:
        assert self._coding is not None
        return zlib.decompressobj(self._WBITS[self._coding])

    def decode(self, data: bytes) -> Iterator[bytes]:
        if self.failed:
            return
        if self._z is None:
            yield data
            return
        try:
            while data:
                if self._z.eof:
                    if self._coding == "deflate":
                        self.failed = True  # bytes after the stream
                        return
                    self._z = self._member()  # the next gzip member
                piece = self._z.decompress(data, _PIECE)
                while True:
                    if piece:
                        yield piece
                    # at a member's end, what follows is in unused_data (and
                    # may linger in unconsumed_tail): never feed it back
                    if self._z.eof or not self._z.unconsumed_tail:
                        break
                    piece = self._z.decompress(self._z.unconsumed_tail, _PIECE)
                # handed to the next member exactly once
                data = self._z.unused_data if self._z.eof else b""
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
    # the forwarded request carried a web search tool (story 3.7)
    web_search: bool = False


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
        wait_seconds: float = WAIT_FOR_SETTLEMENT,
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
        self._output_floor = cfg.spend.incomplete_output_floor_tokens
        self._key = api_key
        self.ledger = Ledger(state)
        self.tokens = TokenStore(state)
        self.hooks: Hooks = hooks or BudgetHooks(
            self.ledger,
            cfg.prices,
            self.tokens,
            cfg.review,
            count_tokens=self.count_tokens,
        )
        self._timeout = timeout
        self._locks: dict[str, asyncio.Lock] = {}
        self.wait_seconds = wait_seconds
        self.waiting = 0  # calls waiting outside their review's lock now
        # per review, set (and replaced) on every settle or discard of its
        # calls: wakes the calls waiting for room, from synchronous code
        self._wakeups: dict[str, asyncio.Event] = {}
        self._session: aiohttp.ClientSession | None = None
        db_file = _database_file(state)
        self._db_lock = _DatabaseLock(lock_path(db_file)) if db_file else None

    def __repr__(self) -> str:
        return f"<Proxy to {self._origin}>"

    # lifecycle

    async def on_startup(self, app: web.Application) -> None:
        if self._db_lock is not None:
            self._db_lock.acquire()
        try:
            recovered = self.ledger.recover_pending()
            if recovered:
                log.warning(
                    "%d call(s) left pending by a crash are now incomplete",
                    recovered,
                )
            latched = self.ledger.latch_overruns()
            if latched:
                log.warning("%d review(s) found over budget are now latched", latched)
            self._session = aiohttp.ClientSession(
                auto_decompress=False,
                timeout=self._timeout,
                cookie_jar=aiohttp.DummyCookieJar(),
            )
        except BaseException:
            if self._db_lock is not None:
                self._db_lock.release()
            raise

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
        _REQUEST.set((request.headers, query == "beta=true"))
        try:
            refusal, data = await self._admit(call, token, raw, pristine)
        except asyncio.CancelledError:
            self._discard(call)
            raise
        except Exception as e:
            log.error("call %d: admission failed: %s", call.id, type(e).__name__)
            self._discard(call)
            return api_error(500, "api_error", "Columba: internal error")
        if refusal is not None:
            # nothing forwarded: the provisional row is rolled back
            self._discard(call)
            log.info(
                "review=%s %s refused: %d %s",
                call.review_id,
                path,
                refusal.status,
                refusal.kind,
            )
            return api_error(refusal.status, refusal.kind, refusal.message)
        return await self._relay(request, call, data, beta=query == "beta=true")

    def _released(self, review_id: str) -> None:
        wakeup = self._wakeups.pop(review_id, None)
        if wakeup is not None:
            wakeup.set()

    def _discard(self, call: _Call) -> None:
        self.ledger.discard(call.id)
        self._released(call.review_id)

    async def _admit(
        self, call: _Call, token: str, raw: bytes, pristine: dict[str, Any]
    ) -> tuple[Refusal | None, bytes]:
        """Under the review's lock: hooks, exact outbound bytes, a token still
        valid, and the reservation. Returns a refusal or the bytes to send.

        A call the hooks tell to WAIT waits outside the lock for a settle or
        discard of its review's calls, until a deadline set on arrival, then
        is checked again under the lock, token first."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self.wait_seconds
        body = json.loads(raw)  # the hooks' own copy, to rewrite if they must
        lock = self._locks.setdefault(call.review_id, asyncio.Lock())
        outbound: tuple[bytes, dict[str, Any]] | None = None
        while True:
            # taken before the check: a settle after it sets this very event
            wakeup = self._wakeups.setdefault(call.review_id, asyncio.Event())
            async with lock:
                if outbound is None:
                    result = await _resolved(
                        self.hooks.before_forward(
                            call.id, call.review_id, call.endpoint, body
                        )
                    )
                    if isinstance(result, Refusal):
                        return result, b""
                    if not isinstance(result, Forward):
                        raise TypeError("before_forward must return Forward or Refusal")
                    if result.rewritten:
                        log.info(
                            "call %d: request body rewritten by the proxy", call.id
                        )
                        data = json.dumps(
                            result.body, separators=(",", ":"), allow_nan=False
                        ).encode()
                        outbound = data, json.loads(data)  # what the API will read
                    else:
                        outbound = raw, pristine
                data, sent = outbound
                # the token may have expired, been revoked or replaced meanwhile
                current = self.tokens.lookup(token)
                if current is None or current.review_id != call.review_id:
                    return STALE_TOKEN, b""
                verdict = self.hooks.admit(
                    call.id, current, call.endpoint, sent, len(data)
                )
                if inspect.isawaitable(verdict):
                    verdict = await verdict
                    if self.tokens.lookup(token) is None:
                        return STALE_TOKEN, b""
                if isinstance(verdict, Refusal):
                    return verdict, b""
                if verdict is None:
                    call.web_search = bool(_web_searches(sent))
                    return None, data
                if not isinstance(verdict, Wait):
                    raise TypeError("admit must return None, Refusal or WAIT")
                if loop.time() >= deadline:
                    expire = getattr(self.hooks, "wait_expired", None)
                    if expire is None:
                        return SPENDING_LIMIT, b""
                    return await _resolved(expire(call.id, current)), b""
            log.info(
                "review=%s call=%d waits for its calls in flight",
                call.review_id,
                call.id,
            )
            self.waiting += 1
            try:
                await asyncio.wait_for(wakeup.wait(), max(0.0, deadline - loop.time()))
            except TimeoutError:
                pass
            finally:
                self.waiting -= 1

    async def count_tokens(self, body: dict[str, Any]) -> int | None:
        """Story 7.5 (C12): the input of a final-turn call, counted upstream
        by /v1/messages/count_tokens (free, not metered) with the client's
        own headers (its API version and betas). None when it fails."""
        assert self._session is not None, "the proxy has not started"
        headers, beta = _REQUEST.get((CIMultiDict(), False))
        url = self._origin.with_path(COUNT_TOKENS)
        if beta:
            url = url.with_query("beta=true")
        upstream = self._upstream_headers(headers)
        upstream["Content-Type"] = "application/json"
        data = json.dumps(body, separators=(",", ":"), allow_nan=False).encode()
        async with self._session.post(
            url,
            data=data,
            headers=upstream,
            allow_redirects=False,
            timeout=COUNT_TIMEOUT,
        ) as response:
            if response.status != 200:
                log.warning("count_tokens answered %d", response.status)
                return None
            answer = await response.json(content_type=None)
        count = answer.get("input_tokens") if isinstance(answer, dict) else None
        return count if _is_int(count) and count >= 0 else None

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
            timeout = isinstance(e, asyncio.TimeoutError)
            failure = 504 if timeout else 502
            self._finish(
                call, status, request_id, reader, relayed=False, failure=failure
            )
            if response is None or not response.prepared:
                return api_error(
                    failure,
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
        reader: UsageReader | None,
        *,
        relayed: bool,
        failure: int | None = None,
    ) -> None:
        """Settle a forwarded call. `status` is the upstream's (None when no
        answer came); `failure` the relay's own failure, recorded instead."""
        recorded = failure if failure is not None else status
        if call.endpoint == COUNT_TOKENS:
            # free, answered or not
            self._settle(call, "settled", recorded, request_id, Usage(), 0.0)
            return
        if status is not None and not 200 <= status < 300:
            # an error answer (or redirect) processed no tokens
            self._settle(call, "settled", status, request_id, Usage(), 0.0)
            return
        outcome = reader.outcome() if reader is not None else _NOTHING
        ok = relayed and outcome.complete and status is not None
        evidence = outcome.usage or {}
        # story 3.7: a cut stream whose usage was seen costs that usage, with
        # output it may have produced after the cut; unless later server-side
        # rounds (web searches, iterations) may hide input it never showed
        measurable = (
            not ok
            and outcome.seen
            and not call.web_search
            and "iterations" not in evidence
        )
        if measurable:
            seen = evidence.get("output_tokens", 0)
            evidence = {**evidence, "output_tokens": max(seen, self._output_floor)}
        usage, cost, readable = Usage(), 0.0, True
        if evidence:
            try:
                # price by the response's model; without one, as an unknown
                # model (the request's model is the client's word)
                usage, cost, dropped = measure(outcome.model, evidence, self._prices)
                readable = not dropped
            except ValueError:
                usage, cost, readable = Usage(), 0.0, False
        ok = ok and readable
        self._settle(
            call,
            "settled" if ok else "incomplete",
            recorded,
            request_id,
            usage,
            cost,
            response_model=outcome.model,
            measured=measurable and readable,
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
        measured: bool = False,
    ) -> None:
        fields = {
            "http_status": status,
            "model": response_model,
            "request_id": request_id[:200] if request_id else None,
        }
        try:
            settled = self.ledger.settle(
                call.id,
                state=state,
                usage=usage,
                cost_usd=cost,
                measured=measured,
                **fields,
            )
        except (ValueError, OverflowError, sqlite3.Error) as e:
            # never leave the row pending: incomplete at its reservation
            log.error("call %d: usage not recordable (%s)", call.id, type(e).__name__)
            state, usage, measured = "incomplete", Usage(), False
            settled = self.ledger.settle(
                call.id, state=state, usage=usage, cost_usd=0.0, **fields
            )
        # waiters resume only after this synchronous settle, after_call included
        self._released(call.review_id)
        if not settled:
            return
        row = self.ledger.row(call.id)
        booked = row["state"]
        if booked == "incomplete":
            booked += " (usage seen)" if measured else " (reservation)"
        log.info(
            "review=%s call=%d %s %s status=%s model=%s in=%d cw5m=%d cw1h=%d"
            " cr=%d out=%d ws=%d cost=%.6f reserved=%.6f %.2fs",
            call.review_id,
            call.id,
            call.endpoint,
            booked,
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
    wait_seconds: float = WAIT_FOR_SETTLEMENT,
) -> web.Application:
    """The proxy app. Refuses to build without prices or a private key file."""
    if not cfg.prices.models:
        raise ValueError("prices.models is empty: the proxy cannot price calls")
    key_path = cfg.secrets_dir / "anthropic.key"
    key = read_secret(key_path).strip()
    if not key:
        raise SecretFileError(f"{key_path} is empty")
    proxy = Proxy(
        cfg, state, api_key=key, hooks=hooks, timeout=timeout, wait_seconds=wait_seconds
    )
    app = web.Application(client_max_size=MAX_BODY)
    app[PROXY_KEY] = proxy
    app.on_startup.append(proxy.on_startup)
    app.on_cleanup.append(proxy.on_cleanup)
    app.router.add_route("*", "/{tail:.*}", proxy.handle)
    return app


class ProxyThread:
    """The proxy served on a background thread with its own asyncio loop
    (story 1.6: `columba run` is one process). The same app and server
    settings as serve(), no signal handling on that thread, and the proxy's
    State opened there (SQLite runs on the event loop thread). A daemon
    thread: the proxy stops when the process stops."""

    def __init__(self, cfg: Config, **app_kwargs: Any) -> None:
        self.cfg = cfg
        self.port = 0
        self._app_kwargs = app_kwargs
        self._ready = threading.Event()
        self._error: BaseException | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._stopping: asyncio.Event | None = None
        self.thread = threading.Thread(
            target=self._main, name="columba-proxy", daemon=True
        )

    def start(self, timeout: float = 60.0) -> None:
        """Serve, or raise what kept the proxy from starting
        (ProxyLockError, SecretFileError, ValueError, OSError)."""
        self.thread.start()
        if not self._ready.wait(timeout):
            raise RuntimeError("the metering proxy did not start in time")
        if self._error is not None:
            self.thread.join()
            raise self._error

    def stop(self) -> None:
        loop, stopping = self._loop, self._stopping
        if loop is not None and stopping is not None and self.thread.is_alive():
            with suppress(RuntimeError):  # the loop already closed
                loop.call_soon_threadsafe(stopping.set)
        if self.thread.is_alive():
            self.thread.join()

    def _main(self) -> None:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        try:
            loop.run_until_complete(self._serve())
        except BaseException as e:  # never leave start() waiting
            if not self._ready.is_set():
                self._error = e
                self._ready.set()
            else:
                log.error("metering proxy stopped: %s", type(e).__name__)
        finally:
            loop.close()

    async def _serve(self) -> None:
        self._loop = asyncio.get_running_loop()
        self._stopping = asyncio.Event()
        state = State(self.cfg.db_path, timeout=PROXY_BUSY_TIMEOUT_SECONDS)
        try:
            app = create_app(self.cfg, state, **self._app_kwargs)
            runner = web.AppRunner(
                app, handle_signals=False, handler_cancellation=True, **SERVER_KWARGS
            )
            await runner.setup()  # the app's startup: lock, recovery, latches
            try:
                host = self.cfg.proxy.listen_host
                site = web.TCPSite(runner, host, self.cfg.proxy.listen_port)
                await site.start()
                self.port = runner.addresses[0][1]
                log.info("metering proxy on http://%s:%d", host, self.port)
                self._ready.set()
                await self._stopping.wait()
            finally:
                await runner.cleanup()
        finally:
            state.db.close()


def serve(cfg: Config) -> None:
    """Run the proxy until interrupted. Raises ProxyLockError when another
    proxy already serves this database."""
    app = create_app(cfg, State(cfg.db_path, timeout=PROXY_BUSY_TIMEOUT_SECONDS))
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
