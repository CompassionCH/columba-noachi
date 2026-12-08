"""The metering proxy's books (story 1.4a, ADR 0002): per-review tokens, call
rows, prices and month totals.

Tokens are stored as SHA-256 only, expire, and carry a hard per-review budget.
Every forwarded call gets a row written 'pending' before it leaves and settled
exactly once: 'settled' with its real cost, or 'incomplete' when its usage is
not fully known. An incomplete call costs at least its reservation (money
assumed spent), unless the proxy measured it: a stream cut after its usage was
seen costs that usage (story 3.7).

SQLite runs on the proxy's event loop thread through the one State connection
of the process: every write is a single short statement, so it never blocks
the loop for long and needs no thread.
"""

from __future__ import annotations

import hashlib
import logging
import math
import re
import secrets
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, fields, replace
from datetime import UTC, datetime, timedelta
from decimal import ROUND_CEILING, ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Any

from columba.config import LongContextPrice, ModelPrice, PricesConfig, ReviewConfig
from columba.controller.state import State

log = logging.getLogger("columba.ledger")

# A text token never spans less than one byte, and no model takes more.
MAX_INPUT_TOKENS = 1_000_000
# Input a server-side web search may add to each later round (its results).
SEARCH_RESULT_TOKENS = 50_000
_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,100}$")
# entry + "-YYYYMMDD", matched whole: eight ASCII digits, nothing after
_DATED_RE = re.compile(r"(.+)-[0-9]{8}")
# A larger count is malformed; any sum of a few stays inside SQLite's INTEGER.
MAX_COUNT = 2**53
_SQLITE_MAX = 2**63 - 1
_LOGGABLE_MODEL_RE = re.compile(r"^[A-Za-z0-9._:@-]{1,100}$")
_unknown_models_logged: set[str] = set()

Clock = Callable[[], float]


def _iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, UTC).isoformat(timespec="seconds")


def _iso_precise(ts: float) -> str:
    return datetime.fromtimestamp(ts, UTC).isoformat(timespec="microseconds")


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def usd(value: Decimal | float | int) -> Decimal:
    """A money value as Decimal: a float from SQLite or the config through its
    shortest repr. Money is computed, summed and compared this way, never as
    floats (story 1.5)."""
    return value if isinstance(value, Decimal) else Decimal(str(value))


MICRO = Decimal("0.000001")
PER_MILLION = Decimal(1_000_000)
PER_THOUSAND = Decimal(1000)


def _real(amount: Decimal | float, rounding: str) -> float:
    """The SQLite boundary: money is stored as REAL in micro-dollars (the
    contract's float(round(d, 6))), so it reads back exactly."""
    return float(usd(amount).quantize(MICRO, rounding=rounding))


def held_usd(db: Any, review_id: str, *, exclude_call_id: int | None = None):
    """What a review's calls hold, exactly: settled and incomplete cost plus
    the reservations of calls in flight, summed one by one as Decimal."""
    rows = db.execute(
        "SELECT state, cost_usd, reserved_usd FROM calls"
        " WHERE review_id = ? AND id IS NOT ?",
        (review_id, exclude_call_id),
    )
    return sum(
        (
            usd(reserved if state == "pending" else cost)
            for state, cost, reserved in rows
        ),
        Decimal(0),
    )


def _latch_if_over(db: Any, review_id: str, when: str) -> bool:
    """Stamp the review's runaway latch if its calls hold more than its
    token's budget. Runs inside the caller's transaction."""
    row = db.execute(
        "SELECT budget_usd FROM proxy_tokens"
        " WHERE review_id = ? AND exhausted_at IS NULL",
        (review_id,),
    ).fetchone()
    if row is None or held_usd(db, review_id) <= usd(row[0]):
        return False
    db.execute(
        "UPDATE proxy_tokens SET exhausted_at = ?"
        " WHERE review_id = ? AND exhausted_at IS NULL",
        (when, review_id),
    )
    log.warning("review=%s went past its budget: latched", review_id)
    return True


# --- tokens ------------------------------------------------------------------


@contextmanager
def _writing(db: Any) -> Iterator[None]:
    """Write inside the caller's transaction when one is open (the caller
    commits: a claim's issuance or a recovery's takeover), else in our own."""
    if db.in_transaction:
        yield
    else:
        with db:
            yield


@dataclass(frozen=True)
class TokenInfo:
    review_id: str
    budget_usd: float
    expires_at: datetime


class TokenStore:
    """One proxy token per review. Issuing again replaces the old token."""

    def __init__(self, state: State, *, clock: Clock = time.time):
        self._db = state.db
        self._clock = clock

    def issue(self, review_id: str, *, budget_usd: float, ttl_seconds: float) -> str:
        if (
            isinstance(budget_usd, bool)
            or not isinstance(budget_usd, int | float)
            or not math.isfinite(budget_usd)
            or budget_usd <= 0
        ):
            raise ValueError("budget_usd must be a finite positive number")
        if isinstance(ttl_seconds, bool) or not ttl_seconds > 0:
            raise ValueError("ttl_seconds must be positive")
        token = secrets.token_urlsafe(32)
        now = self._clock()
        with _writing(self._db):
            self._db.execute(
                "INSERT OR REPLACE INTO proxy_tokens"
                " (review_id, token_hash, issued_at, expires_at, revoked_at,"
                "  budget_usd) VALUES (?, ?, ?, ?, NULL, ?)",
                (
                    review_id,
                    _hash(token),
                    _iso_precise(now),
                    _iso_precise(now + ttl_seconds),
                    float(budget_usd),
                ),
            )
        return token

    def rotate(
        self, review_id: str, *, ttl_seconds: float, reset_final: bool = False
    ) -> str:
        """A fresh credential for a review that already has its row (a
        resume, story 3.2 D3): one ledger account per review id. The row's
        budget, calls and runaway latch stay as they are; only the token
        hash, its issue and expiry times change and the revocation clears.
        Never `issue` for this: its INSERT OR REPLACE clears the latch.
        `reset_final` (story 7.5, a resumed live session): the earlier
        attempt's `final_due_at` and `final_open_at` are cleared in the same
        statement, so the new attempt starts with ordinary calls against
        the budget minus the reserve; spend and the latch stay."""
        if isinstance(ttl_seconds, bool) or not ttl_seconds > 0:
            raise ValueError("ttl_seconds must be positive")
        token = secrets.token_urlsafe(32)
        now = self._clock()
        with _writing(self._db):
            cursor = self._db.execute(
                "UPDATE proxy_tokens SET token_hash = ?, issued_at = ?,"
                " expires_at = ?, revoked_at = NULL"
                + (", final_due_at = NULL, final_open_at = NULL" if reset_final else "")
                + " WHERE review_id = ?",
                (
                    _hash(token),
                    _iso_precise(now),
                    _iso_precise(now + ttl_seconds),
                    review_id,
                ),
            )
        if cursor.rowcount != 1:
            raise KeyError("no proxy token row for this review")
        return token

    def revoke(self, review_id: str) -> None:
        with _writing(self._db):
            self._db.execute(
                "UPDATE proxy_tokens SET revoked_at = ?"
                " WHERE review_id = ? AND revoked_at IS NULL",
                (_iso(self._clock()), review_id),
            )

    def lookup(self, token: str) -> TokenInfo | None:
        """The token's review, or None when unknown, revoked or expired."""
        if not token:
            return None
        row = self._db.execute(
            "SELECT review_id, expires_at, revoked_at, budget_usd"
            " FROM proxy_tokens WHERE token_hash = ?",
            (_hash(token),),
        ).fetchone()
        if row is None or row["revoked_at"] is not None:
            return None
        expires_at = datetime.fromisoformat(row["expires_at"])
        if datetime.fromtimestamp(self._clock(), UTC) >= expires_at:
            return None
        return TokenInfo(row["review_id"], row["budget_usd"], expires_at)

    def budget_usd(self, review_id: str) -> float | None:
        row = self._db.execute(
            "SELECT budget_usd FROM proxy_tokens WHERE review_id = ?", (review_id,)
        ).fetchone()
        return None if row is None else row[0]

    def exhausted(self, review_id: str) -> bool:
        """Whether the review's runaway latch is set (story 1.5, FR35): it
        outlives revocation, expiry and a proxy restart."""
        row = self._db.execute(
            "SELECT exhausted_at FROM proxy_tokens WHERE review_id = ?", (review_id,)
        ).fetchone()
        return row is not None and row[0] is not None

    def mark_exhausted(self, review_id: str) -> bool:
        """Set the review's runaway latch, once. True if this call set it."""
        with _writing(self._db):
            cursor = self._db.execute(
                "UPDATE proxy_tokens SET exhausted_at = ?"
                " WHERE review_id = ? AND exhausted_at IS NULL",
                (_iso_precise(self._clock()), review_id),
            )
        return cursor.rowcount == 1

    # --- the final reserve (story 7.5 D5, C12) -----------------------------

    def _stamp_once(self, column: str, review_id: str) -> bool:
        with _writing(self._db):
            cursor = self._db.execute(
                f"UPDATE proxy_tokens SET {column} = ?"
                f" WHERE review_id = ? AND {column} IS NULL",
                (_iso_precise(self._clock()), review_id),
            )
        return cursor.rowcount == 1

    def _stamped(self, column: str, review_id: str) -> bool:
        row = self._db.execute(
            f"SELECT {column} FROM proxy_tokens WHERE review_id = ?", (review_id,)
        ).fetchone()
        return row is not None and row[0] is not None

    def mark_final_due(self, review_id: str, *, floor_tokens: int = 0) -> bool:
        """The review reached its final reserve: ordinary calls are refused
        from now on (without latching). Set once; True if this call set it.
        `floor_tokens` (M1): the refused call's input size, kept as the
        final bound's floor (the largest such size wins, also across a
        resume: the resumed session continues the same conversation)."""
        if floor_tokens > 0:
            with _writing(self._db):
                self._db.execute(
                    "UPDATE proxy_tokens SET final_floor_tokens"
                    " = MAX(COALESCE(final_floor_tokens, 0), ?) WHERE review_id = ?",
                    (int(floor_tokens), review_id),
                )
        return self._stamp_once("final_due_at", review_id)

    def final_due(self, review_id: str) -> bool:
        return self._stamped("final_due_at", review_id)

    def open_final(self, review_id: str) -> bool:
        """The runner is in its final turn: the reserve opens, to bounded
        calls only. Set once; True if this call set it."""
        return self._stamp_once("final_open_at", review_id)

    def final_open(self, review_id: str) -> bool:
        return self._stamped("final_open_at", review_id)


# --- usage and prices --------------------------------------------------------


def _count(value: Any) -> int:
    """A token count from the API: absent or null is 0, anything odd is an error."""
    if value is None:
        return 0
    if not _valid_count(value):
        raise ValueError("malformed usage count")
    return value


def _valid_count(value: Any) -> bool:
    return (
        isinstance(value, int)
        and not isinstance(value, bool)
        and 0 <= value <= MAX_COUNT
    )


_COUNTERS = (
    "input_tokens",
    "output_tokens",
    "cache_creation_input_tokens",
    "cache_read_input_tokens",
)
_NESTED = {
    "cache_creation": ("ephemeral_5m_input_tokens", "ephemeral_1h_input_tokens"),
    "server_tool_use": ("web_search_requests", "web_fetch_requests"),
}


def _clean_counters(raw: dict[str, Any]) -> tuple[dict[str, Any], bool]:
    clean: dict[str, Any] = {}
    bad = False
    for key in _COUNTERS:
        value = raw.get(key)
        if value is None:
            continue
        if _valid_count(value):
            clean[key] = value
        else:
            bad = True
    for key, subkeys in _NESTED.items():
        value = raw.get(key)
        if value is None:
            continue
        if not isinstance(value, dict):
            bad = True
            continue
        nested = {}
        for sub in subkeys:
            count = value.get(sub)
            if count is None:
                continue
            if _valid_count(count):
                nested[sub] = count
            else:
                bad = True
        clean[key] = nested
    return clean, bad


def clean_usage(raw: Any) -> tuple[dict[str, Any], bool]:
    """The valid counters of an API usage object, and whether anything in it
    was malformed. A malformed counter is dropped, never trusted; null and
    absent counters are just absent."""
    if not isinstance(raw, dict):
        return {}, True
    clean, bad = _clean_counters(raw)
    iterations = raw.get("iterations")
    if iterations is not None:
        if not isinstance(iterations, list):
            return clean, True
        kept = []
        for iteration in iterations:
            if not isinstance(iteration, dict):
                # keep its place: cumulative updates merge by position
                kept.append({})
                bad = True
                continue
            counters, wrong = _clean_counters(iteration)
            bad |= wrong
            model = iteration.get("model")
            if isinstance(model, str) and model:
                counters["model"] = model
            kept.append(counters)
        clean["iterations"] = kept
    return clean, bad


def merge_usage(base: dict[str, Any], update: dict[str, Any]) -> dict[str, Any]:
    """Cumulative usage: the update's fields win; nested objects merge by field
    and iterations by position and field, so a partial update keeps every
    counter (and model) it does not mention."""
    merged = dict(base)
    for key, value in update.items():
        old = merged.get(key)
        if key == "iterations" and isinstance(value, list) and isinstance(old, list):
            merged[key] = [
                merge_usage(old[i], value[i])
                if i < len(old) and i < len(value)
                else (value[i] if i < len(value) else old[i])
                for i in range(max(len(old), len(value)))
            ]
        elif isinstance(value, dict) and isinstance(old, dict):
            merged[key] = {**old, **value}
        else:
            merged[key] = value
    return merged


def has_totals(usage: dict[str, Any]) -> bool:
    """Whether a clean usage object states its input and output counts (in
    every iteration, when it has iterations)."""
    parts = usage.get("iterations") or [usage]
    return all("input_tokens" in p and "output_tokens" in p for p in parts)


def _mapping(value: Any) -> dict[str, Any]:
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise ValueError("malformed usage object")
    return value


@dataclass(frozen=True)
class Usage:
    """Billed token counts of one call, as the ledger columns hold them."""

    input_tokens: int = 0
    cache_write_5m_tokens: int = 0
    cache_write_1h_tokens: int = 0
    cache_read_tokens: int = 0
    output_tokens: int = 0
    web_search_requests: int = 0

    @classmethod
    def _one(cls, usage: dict[str, Any]) -> Usage:
        writes = _count(usage.get("cache_creation_input_tokens"))
        split = usage.get("cache_creation")
        if split is None:
            w5, w1 = writes, 0
        else:
            split = _mapping(split)
            w5 = _count(split.get("ephemeral_5m_input_tokens"))
            w1 = _count(split.get("ephemeral_1h_input_tokens"))
            # writes the split does not explain count as 5-minute writes
            w5 += max(0, writes - w5 - w1)
        return cls(
            input_tokens=_count(usage.get("input_tokens")),
            cache_write_5m_tokens=w5,
            cache_write_1h_tokens=w1,
            cache_read_tokens=_count(usage.get("cache_read_input_tokens")),
            output_tokens=_count(usage.get("output_tokens")),
        )

    @classmethod
    def from_api(cls, usage: dict[str, Any]) -> Usage:
        """Counts of an API `usage` object; with iterations, their sum.

        Raises ValueError on a malformed object.
        """
        usage = _mapping(usage)
        searches = _count(
            _mapping(usage.get("server_tool_use")).get("web_search_requests")
        )
        parts = [cls._one(it) for it in _iterations(usage)] or [cls._one(usage)]
        total = {f.name: sum(getattr(p, f.name) for p in parts) for f in fields(cls)}
        total["web_search_requests"] = searches
        if any(count > MAX_COUNT for count in total.values()):
            raise ValueError("usage count out of range")
        return cls(**total)

    @property
    def context_tokens(self) -> int:
        return (
            self.input_tokens
            + self.cache_write_5m_tokens
            + self.cache_write_1h_tokens
            + self.cache_read_tokens
        )


def _iterations(usage: dict[str, Any]) -> list[dict[str, Any]]:
    iterations = usage.get("iterations")
    if iterations is None:
        return []
    if not isinstance(iterations, list):
        raise ValueError("malformed usage iterations")
    return [_mapping(it) for it in iterations]


def resolve_price(model: str | None, prices: PricesConfig) -> ModelPrice | None:
    """The table entry of a model id: exact, or entry + '-YYYYMMDD'."""
    if not model:
        return None
    if model in prices.models:
        return prices.models[model]
    dated = _DATED_RE.fullmatch(model)
    if dated and dated.group(1) in prices.models:
        return prices.models[dated.group(1)]
    return None


def _rates(price: ModelPrice, context_tokens: int) -> ModelPrice | LongContextPrice:
    tier = price.long_context
    if tier is not None and context_tokens > tier.above_tokens:
        return tier
    return price


def _token_cost(price: ModelPrice, u: Usage) -> Decimal:
    r = _rates(price, u.context_tokens)
    return (
        u.input_tokens * usd(r.input)
        + u.cache_write_5m_tokens * usd(r.cache_write_5m)
        + u.cache_write_1h_tokens * usd(r.cache_write_1h)
        + u.cache_read_tokens * usd(r.cache_read)
        + u.output_tokens * usd(r.output)
    ) / PER_MILLION


def _priced(model: str | None, u: Usage, prices: PricesConfig) -> Decimal:
    price = resolve_price(model, prices)
    if price is not None:
        return _token_cost(price, u)
    # FR45: an unknown model costs what the most expensive known one would
    if str(model) not in _unknown_models_logged:
        _unknown_models_logged.add(str(model))
        if not model:
            shown = "<none>"
        elif _LOGGABLE_MODEL_RE.match(model):
            shown = model
        else:
            shown = "<malformed>"
        log.warning("unknown model %s: priced as the most expensive one", shown)
    return max((_token_cost(p, u) for p in prices.models.values()), default=Decimal(0))


def _model_of(iteration: dict[str, Any]) -> str | None:
    model = iteration.get("model")
    return model if isinstance(model, str) and model else None


def cost_usd(model: str | None, usage: dict[str, Any], prices: PricesConfig) -> Decimal:
    """USD cost of an API `usage` object answered by `model`.

    Iterations are priced each at its own model (the response's when it has
    none) and summed; web searches are counted from the top level.
    """
    return measure(model, usage, prices)[1]


_TOKEN_FIELDS = tuple(f.name for f in fields(Usage) if f.name != "web_search_requests")


def measure(
    model: str | None, usage: dict[str, Any], prices: PricesConfig
) -> tuple[Usage, Decimal, bool]:
    """Counts to store, exact cost, and whether a summed count was out of range.

    Each count is summed over the iterations on its own: one out of range is
    dropped (stored and priced as 0) and the others are kept. Raises
    ValueError on a malformed object.
    """
    usage = _mapping(usage)
    searches = _count(_mapping(usage.get("server_tool_use")).get("web_search_requests"))
    iterations = _iterations(usage)
    parts = [(_model_of(it) or model, Usage._one(it)) for it in iterations] or [
        (model, Usage._one(usage))
    ]
    totals = {n: sum(getattr(p, n) for _, p in parts) for n in _TOKEN_FIELDS}
    dropped = {n for n, total in totals.items() if total > MAX_COUNT}
    if dropped:
        parts = [(m, replace(p, **dict.fromkeys(dropped, 0))) for m, p in parts]
        totals.update(dict.fromkeys(dropped, 0))
    cost = sum((_priced(m, p, prices) for m, p in parts), Decimal(0))
    cost += searches * usd(prices.web_search_per_1k) / PER_THOUSAND
    return Usage(**totals, web_search_requests=searches), cost, bool(dropped)


def worst_case_usd(
    model: str | None,
    *,
    body_bytes: int,
    max_tokens: int,
    web_search_uses: int,
    prices: PricesConfig,
) -> Decimal:
    """The most a /v1/messages call can cost (design §5), exactly.

    The body's UTF-8 length bounds its input tokens. Each server-side search
    bills the input again, plus up to SEARCH_RESULT_TOKENS of results; all
    input at the 1-hour cache-write rate (the dearest input). The long-context
    tier applies when the largest round's input (body + all results) passes
    its threshold.
    """
    bound = min(max(0, body_bytes), MAX_INPUT_TOKENS)
    uses = max(0, web_search_uses)
    out = max(0, max_tokens)
    results = SEARCH_RESULT_TOKENS * uses
    price = resolve_price(model, prices)
    if price is not None:
        rates = [_rates(price, bound + results)]
    else:
        rates = [_rates(p, bound + results) for p in prices.models.values()]
    write_1h = max(usd(r.cache_write_1h) for r in rates)
    output = max(usd(r.output) for r in rates)
    return (
        (bound * (1 + uses) + results) * write_1h / PER_MILLION
        + out * output / PER_MILLION
        + uses * usd(prices.web_search_per_1k) / PER_THOUSAND
    )


# --- the final bound and reserve (story 7.5 D5, C12) -------------------------


@dataclass(frozen=True)
class FinalBound:
    """What one call of the final turn may be: at most `input_tokens` of
    input (counted by /v1/messages/count_tokens), at most `output_tokens`
    of max_tokens, no priced tool."""

    input_tokens: int
    output_tokens: int


def largest_request_tokens(db: Any, review_id: str) -> int:
    """The largest request the ledger recorded for the review, in tokens:
    input + cache writes + cache reads of one call."""
    row = db.execute(
        "SELECT MAX(COALESCE(input_tokens, 0) + COALESCE(cache_write_5m_tokens, 0)"
        " + COALESCE(cache_write_1h_tokens, 0) + COALESCE(cache_read_tokens, 0))"
        " FROM calls WHERE review_id = ? AND endpoint = '/v1/messages'",
        (review_id,),
    ).fetchone()
    return int(row[0] or 0)


def final_floor_tokens(db: Any, review_id: str) -> int:
    """M1: the largest input of an ordinary call refused at the final
    reserve (0 when none was)."""
    row = db.execute(
        "SELECT final_floor_tokens FROM proxy_tokens WHERE review_id = ?",
        (review_id,),
    ).fetchone()
    return int(row[0] or 0) if row is not None else 0


def final_bound(
    db: Any, review_id: str, review: ReviewConfig, *, at_least: int = 0
) -> FinalBound:
    """The final bound; `at_least` (gate 7.5) is a request size, in tokens,
    the bound must cover beside the recorded ones (a call being admitted,
    the calls in flight: they will be recorded once settled). The floor
    (M1) is the size of an ordinary call refused at the reserve: the final
    turn's first call resumes that conversation."""
    return FinalBound(
        min(
            max(
                largest_request_tokens(db, review_id),
                final_floor_tokens(db, review_id),
                at_least,
            )
            + review.final_turn_input_margin_tokens,
            MAX_INPUT_TOKENS,
        ),
        review.final_turn_max_output_tokens,
    )


def review_models(db: Any, review_id: str, review: ReviewConfig) -> list[str | None]:
    """The models the reserve is priced at: the review's configured model
    and every model its calls named (the dearest of them counts)."""
    rows = db.execute(
        "SELECT DISTINCT model FROM calls WHERE review_id = ?", (review_id,)
    ).fetchall()
    return [review.model, *(row[0] for row in rows if row[0])]


def final_call_usd(
    db: Any,
    review_id: str,
    review: ReviewConfig,
    prices: PricesConfig,
    *,
    at_least: int = 0,
) -> Decimal:
    """The worst case of one call at the final bound, at the dearest of
    the review's models, no web search."""
    bound = final_bound(db, review_id, review, at_least=at_least)
    return max(
        worst_case_usd(
            model,
            body_bytes=bound.input_tokens,
            max_tokens=bound.output_tokens,
            web_search_uses=0,
            prices=prices,
        )
        for model in review_models(db, review_id, review)
    ).quantize(MICRO, rounding=ROUND_CEILING)


def final_reserve_usd(
    db: Any,
    review_id: str,
    review: ReviewConfig,
    prices: PricesConfig,
    *,
    at_least: int = 0,
) -> Decimal:
    """`review.final_turn_calls` calls at the final bound: what ordinary
    calls may never use."""
    return review.final_turn_calls * final_call_usd(
        db, review_id, review, prices, at_least=at_least
    )


# --- call rows ---------------------------------------------------------------


@dataclass(frozen=True)
class ReviewSpend:
    review_id: str
    calls: int
    settled_usd: float
    incomplete_usd: float


@dataclass(frozen=True)
class MonthTotals:
    month: str
    reviews: list[ReviewSpend]
    opening_usd: Decimal

    @property
    def settled_usd(self) -> float:
        return sum(r.settled_usd for r in self.reviews)

    @property
    def incomplete_usd(self) -> float:
        return sum(r.incomplete_usd for r in self.reviews)

    @property
    def booked_usd(self) -> Decimal:
        return self.opening_usd + usd(self.settled_usd) + usd(self.incomplete_usd)


def month_opening(db: Any, month: str) -> Decimal:
    row = db.execute(
        "SELECT usd FROM month_openings WHERE month = ?", (month,)
    ).fetchone()
    return usd(row[0]) if row is not None else Decimal(0)


def _well_formed_id(value: str | None) -> str | None:
    return value if value is not None and _ID_RE.fullmatch(value) else None


class Ledger:
    def __init__(self, state: State, *, clock: Clock = time.time):
        self._db = state.db
        self._clock = clock

    def start_call(
        self,
        review_id: str,
        endpoint: str,
        *,
        model: str | None = None,
        session_id: str | None = None,
        agent_id: str | None = None,
    ) -> int:
        """Insert the 'pending' row of a call before it is forwarded."""
        with self._db:
            cursor = self._db.execute(
                "INSERT INTO calls (review_id, endpoint, state, model, session_id,"
                " agent_id, started_at) VALUES (?, ?, 'pending', ?, ?, ?, ?)",
                (
                    review_id,
                    endpoint,
                    model,
                    _well_formed_id(session_id),
                    _well_formed_id(agent_id),
                    _iso(self._clock()),
                ),
            )
        return int(cursor.lastrowid)

    def reserve(self, call_id: int, amount: Decimal | float) -> None:
        """Store a call's worst case, rounded up to the micro-dollar."""
        with self._db:
            self._db.execute(
                "UPDATE calls SET reserved_usd = ? WHERE id = ? AND state = 'pending'",
                (_real(amount, ROUND_CEILING), call_id),
            )

    def committed_usd(
        self, review_id: str, *, exclude_call_id: int | None = None
    ) -> Decimal:
        """Settled + incomplete cost + reservations of in-flight calls,
        exactly (Decimal)."""
        return held_usd(self._db, review_id, exclude_call_id=exclude_call_id)

    def final_bound(self, review_id: str, review: ReviewConfig) -> FinalBound:
        return final_bound(self._db, review_id, review)

    def final_call_usd(
        self, review_id: str, review: ReviewConfig, prices: PricesConfig
    ) -> Decimal:
        return final_call_usd(self._db, review_id, review, prices)

    def final_reserve_usd(
        self,
        review_id: str,
        review: ReviewConfig,
        prices: PricesConfig,
        *,
        at_least: int = 0,
    ) -> Decimal:
        return final_reserve_usd(self._db, review_id, review, prices, at_least=at_least)

    def largest_request_tokens(self, review_id: str) -> int:
        return largest_request_tokens(self._db, review_id)

    def final_floor_tokens(self, review_id: str) -> int:
        return final_floor_tokens(self._db, review_id)

    def pending_ids(self, review_id: str) -> set[int]:
        rows = self._db.execute(
            "SELECT id FROM calls WHERE review_id = ? AND state = 'pending'",
            (review_id,),
        )
        return {int(row[0]) for row in rows}

    def reserved_in_flight(
        self, review_id: str, *, exclude_call_id: int | None = None
    ) -> int:
        """How many of the review's calls are pending with a reservation:
        forwarded calls whose settlement can free budget."""
        row = self._db.execute(
            "SELECT COUNT(*) FROM calls WHERE review_id = ? AND state = 'pending'"
            " AND reserved_usd > 0 AND id IS NOT ?",
            (review_id, exclude_call_id),
        ).fetchone()
        return int(row[0])

    def settle(
        self,
        call_id: int,
        *,
        state: str,
        http_status: int | None,
        model: str | None,
        request_id: str | None,
        usage: Usage,
        cost_usd: Decimal | float,
        measured: bool = False,
    ) -> bool:
        """Settle a pending row once. An incomplete call costs at least its
        reservation, unless `measured` says its cost was measured from the
        usage the proxy saw (story 3.7). Replace the pending request model
        with the provider's model, or NULL if the response did not identify
        one. A settlement that leaves the review above its token's budget
        stamps its runaway latch in the same transaction (story 1.5).
        False if the row was already settled. Raises ValueError, touching
        nothing, on a value the row cannot hold."""
        if state not in ("settled", "incomplete"):
            raise ValueError(state)
        counts = [getattr(usage, f.name) for f in fields(usage)]
        if not all(0 <= c <= _SQLITE_MAX for c in counts):
            raise ValueError("usage count out of range")
        amount = usd(cost_usd)
        if not amount.is_finite() or amount < 0:
            raise ValueError("cost must be finite")
        floored = state == "incomplete" and not measured
        cost = "MAX(reserved_usd, ?)" if floored else "?"
        with self._db:
            cursor = self._db.execute(
                "UPDATE calls SET state = ?, finished_at = ?, http_status = ?,"
                " model = ?, request_id = ?, input_tokens = ?,"
                " cache_write_5m_tokens = ?, cache_write_1h_tokens = ?,"
                " cache_read_tokens = ?, output_tokens = ?, web_search_requests = ?,"
                f" cost_usd = {cost} WHERE id = ? AND state = 'pending'",
                (
                    state,
                    _iso(self._clock()),
                    http_status,
                    model,
                    request_id,
                    usage.input_tokens,
                    usage.cache_write_5m_tokens,
                    usage.cache_write_1h_tokens,
                    usage.cache_read_tokens,
                    usage.output_tokens,
                    usage.web_search_requests,
                    _real(amount, ROUND_HALF_UP),
                    call_id,
                ),
            )
            if cursor.rowcount == 1:
                (review_id,) = self._db.execute(
                    "SELECT review_id FROM calls WHERE id = ?", (call_id,)
                ).fetchone()
                _latch_if_over(self._db, review_id, _iso_precise(self._clock()))
        return cursor.rowcount == 1

    def discard(self, call_id: int) -> bool:
        """Remove the row of a call refused before it was forwarded."""
        with self._db:
            cursor = self._db.execute(
                "DELETE FROM calls WHERE id = ? AND state = 'pending'", (call_id,)
            )
        return cursor.rowcount == 1

    def row(self, call_id: int) -> dict[str, Any]:
        row = self._db.execute("SELECT * FROM calls WHERE id = ?", (call_id,))
        return dict(row.fetchone())

    def recover_pending(self) -> int:
        """At startup: rows a crash left 'pending' become 'incomplete' at their
        reservation. Returns how many."""
        with self._db:
            cursor = self._db.execute(
                "UPDATE calls SET state = 'incomplete', cost_usd = reserved_usd,"
                " finished_at = ? WHERE state = 'pending'",
                (_iso(self._clock()),),
            )
        return cursor.rowcount

    def latch_overruns(self) -> int:
        """At startup: latch every review whose calls hold more than its
        token's budget and that is not latched yet. Returns how many."""
        when = _iso_precise(self._clock())
        self._db.execute("BEGIN IMMEDIATE")
        try:
            reviews = [
                row[0]
                for row in self._db.execute(
                    "SELECT review_id FROM proxy_tokens WHERE exhausted_at IS NULL"
                )
            ]
            latched = sum(_latch_if_over(self._db, r, when) for r in reviews)
        except BaseException:
            self._db.rollback()
            raise
        self._db.commit()
        return latched

    def set_month_opening(self, month: str, amount: str, note: str | None) -> Decimal:
        """Replace the spend carried into a UTC month from another ledger."""
        if not re.fullmatch(r"[0-9]{4}-(0[1-9]|1[0-2])", month) or month[:4] == "0000":
            raise ValueError("Use a UTC month in YYYY-MM format.")
        try:
            value = Decimal(amount)
            if not value.is_finite() or value < 0:
                raise InvalidOperation
            stored = _real(value, ROUND_CEILING)
            if usd(stored) < value:
                raise InvalidOperation
        except InvalidOperation as error:
            raise ValueError("Use a finite, non-negative USD amount.") from error
        with self._db:
            self._db.execute(
                "INSERT INTO month_openings (month, usd, set_at, note)"
                " VALUES (?, ?, ?, ?) ON CONFLICT(month) DO UPDATE SET"
                " usd = excluded.usd, set_at = excluded.set_at, note = excluded.note",
                (month, stored, _iso(self._clock()), note),
            )
        return usd(stored)

    def month_totals(self) -> MonthTotals:
        """Spend of the current UTC calendar month, per review."""
        now = datetime.fromtimestamp(self._clock(), UTC)
        start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        end = (start + timedelta(days=32)).replace(day=1)
        rows = self._db.execute(
            "SELECT review_id, COUNT(*) AS calls,"
            " COALESCE(SUM(CASE state WHEN 'settled' THEN cost_usd END), 0),"
            " COALESCE(SUM(CASE state WHEN 'incomplete' THEN cost_usd END), 0)"
            " FROM calls WHERE started_at >= ? AND started_at < ?"
            " GROUP BY review_id ORDER BY MIN(started_at)",
            (start.isoformat(timespec="seconds"), end.isoformat(timespec="seconds")),
        ).fetchall()
        month = start.strftime("%Y-%m")
        return MonthTotals(
            month=month,
            reviews=[ReviewSpend(r[0], r[1], r[2], r[3]) for r in rows],
            opening_usd=month_opening(self._db, month),
        )
