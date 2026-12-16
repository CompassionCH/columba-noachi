"""Money rules (story 1.5): admission under the monthly cap (FR32), the 75%
alert (FR33), the large-review gate (FR34) and why the runaway guard paused a
review (FR35).

The queue (story 1.4c) owns every job transition. From `Scheduler.tick()` it
calls `approval_is_current` (outside any transaction), then `month_position`
and `decide` inside its `BEGIN IMMEDIATE` transaction; this module writes no
job state. The per-call worst-case reservation and the per-review hard budget
live in the proxy (story 1.4a).

Money is `Decimal` here and `REAL` in SQLite: stored as `float(round(d, 6))`,
read back as `Decimal(str(x))`.
"""

from __future__ import annotations

import fcntl
import logging
import os
import re
import sqlite3
import tempfile
from collections import defaultdict
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from decimal import ROUND_FLOOR, ROUND_HALF_UP, Decimal
from enum import StrEnum
from pathlib import Path
from typing import Any, Protocol

import httpx

from columba.config import Config
from columba.controller.github import GitHub, GitHubApp, GitHubError, Role
from columba.controller.jobs import UNFINISHED_STATES, Job, JobState
from columba.controller.render import PauseReason
from columba.controller.state import State

log = logging.getLogger("columba.money")

CENT = Decimal("0.01")
MICRO = Decimal("0.000001")
ZERO = Decimal(0)


def usd(value: Decimal | float | int) -> Decimal:
    """A float from SQLite or the config as Decimal, through its shortest repr."""
    return value if isinstance(value, Decimal) else Decimal(str(value))


def _cents_down(amount: Decimal) -> Decimal:
    return amount.quantize(CENT, rounding=ROUND_FLOOR)


def _counted(estimate: Decimal) -> Decimal:
    """An estimate as admission counts it: as stored (six places, so float
    noise is ignored), at least a cent."""
    return max(estimate.quantize(MICRO, rounding=ROUND_HALF_UP), CENT)


def _show(amount: Decimal) -> str:
    if not amount.is_finite():
        return str(amount)
    return str(amount.quantize(CENT, rounding=ROUND_HALF_UP))


def _show_exact(amount: Decimal) -> str:
    """At least the cents, and every further digit the amount has."""
    if not amount.is_finite() or amount == amount.quantize(CENT):
        return _show(amount)
    return format(amount.normalize(), "f")


def _percent(ratio: float) -> str:
    return format((usd(ratio) * 100).normalize(), "f")


# --- the month's position ----------------------------------------------------


def _utc(now: datetime) -> datetime:
    if now.tzinfo is None or now.utcoffset() is None:
        raise ValueError("now must be timezone-aware")
    return now.astimezone(UTC)


def _month_start(now: datetime) -> datetime:
    return _utc(now).replace(day=1, hour=0, minute=0, second=0, microsecond=0)


def month_bounds(now: datetime) -> tuple[str, str]:
    """The UTC calendar month of `now`, as the ledger's `started_at` text."""
    start = _month_start(now)
    end = (start + timedelta(days=32)).replace(day=1)
    return start.isoformat(timespec="seconds"), end.isoformat(timespec="seconds")


@dataclass(frozen=True)
class MonthPosition:
    """This UTC month's exposure and the room left under the admission ratio."""

    cap: Decimal
    settled: Decimal  # this month's settled calls
    incomplete: Decimal  # this month's calls with unknown usage
    pending: Decimal  # reservations of calls in flight, any month
    grants: Decimal  # unused budgets of running reviews
    room: Decimal  # admit_ratio x cap - exposure
    month: str = ""
    opening: Decimal = ZERO

    @property
    def exposure(self) -> Decimal:
        return (
            self.opening + self.settled + self.incomplete + self.pending + self.grants
        )

    def reserve(self, amount: Decimal | float) -> MonthPosition:
        """The position after granting `amount` to a review just claimed."""
        amount = usd(amount)
        return replace(self, grants=self.grants + amount, room=self.room - amount)


# One statement, so one consistent snapshot even outside a transaction. It
# returns the money rows themselves: they are summed in Decimal, one by one
# (float sums drift off the cent). The calls: this month's, every pending one,
# and every call of a running review (its grant is its budget minus what its
# calls hold, any month, so nothing counts twice). A running job without a
# budget falls back to its token's budget.
_POSITION = """
SELECT 'call', c.review_id, c.state,
    c.started_at >= ?1 AND c.started_at < ?2, c.cost_usd, c.reserved_usd
FROM calls AS c
WHERE (c.started_at >= ?1 AND c.started_at < ?2) OR c.state = 'pending'
    OR c.review_id IN (SELECT review_id FROM jobs WHERE state = 'running')
UNION ALL
SELECT 'job', j.review_id, NULL, NULL, j.budget_usd,
    (SELECT t.budget_usd FROM proxy_tokens AS t WHERE t.review_id = j.review_id)
FROM jobs AS j WHERE j.state = 'running'
UNION ALL
SELECT 'opening', NULL, NULL, NULL, usd, NULL FROM month_openings WHERE month = ?3
"""


def month_position(
    conn: sqlite3.Connection, cfg: Config, now: datetime
) -> MonthPosition:
    """Opening balance and booked calls for the UTC month, pending
    reservations of any month, and running jobs' unused grants."""
    start, end = month_bounds(now)
    month = start[:7]
    opening = settled = incomplete = pending = ZERO
    held: dict[str, Decimal] = defaultdict(Decimal)
    budgets: list[tuple[str | None, Decimal]] = []
    for kind, review_id, state, this_month, first, second in conn.execute(
        _POSITION, (start, end, month)
    ):
        if kind == "opening":
            opening = usd(first)
            continue
        if kind == "job":
            budget = first if first is not None else second
            budgets.append((review_id, usd(budget if budget is not None else 0)))
            continue
        if state == "pending":
            amount = usd(second)
            pending += amount
        else:
            amount = usd(first)
            if this_month and state == "settled":
                settled += amount
            elif this_month:
                incomplete += amount
        held[review_id] += amount
    grants = sum(
        (
            max(ZERO, budget - held.get(review_id, ZERO))
            for review_id, budget in budgets
        ),
        ZERO,
    )
    cap = usd(cfg.spend.monthly_cap_usd)
    position = MonthPosition(
        cap=cap,
        settled=settled,
        incomplete=incomplete,
        pending=pending,
        grants=grants,
        room=ZERO,
        month=month,
        opening=opening,
    )
    return replace(position, room=usd(cfg.spend.admit_ratio) * cap - position.exposure)


# --- the decision ------------------------------------------------------------


class DecisionKind(StrEnum):
    ADMIT = "ADMIT"
    WAIT_FUNDS = "WAIT_FUNDS"  # FR32
    WAIT_OK = "WAIT_OK"  # FR34


@dataclass(frozen=True)
class Decision:
    kind: DecisionKind
    reason: str | None = None
    budget_usd: Decimal | None = None  # ADMIT only: the token's whole budget


def decide(
    job: Job, position: MonthPosition, cfg: Config, *, approved: bool
) -> Decision:
    """The money rule. Pure; the reasons depend on the job and the config only,
    so a waiting job's reason does not change from tick to tick."""
    spend = cfg.spend
    cap = usd(spend.monthly_cap_usd)
    estimate = usd(job.estimate_usd)
    if estimate.is_nan():
        return Decision(DecisionKind.WAIT_FUNDS, "the estimate is not a number")
    if not estimate.is_finite():
        shown = str(estimate)
    else:
        estimate = _counted(estimate)
        shown = _show_exact(estimate)
    if estimate > usd(spend.gate_ratio) * cap and not approved:
        return Decision(
            DecisionKind.WAIT_OK,
            f"estimated {shown} USD, above {_percent(spend.gate_ratio)}% of the"
            " monthly cap: waits for /columba go <sha>",
        )
    no_room = Decision(
        DecisionKind.WAIT_FUNDS,
        f"estimated {shown} USD: no room for it under"
        f" {_percent(spend.admit_ratio)}% of this month's cap",
    )
    limit = position.room - CENT
    if not estimate.is_finite() or estimate >= limit:
        return no_room
    runaway = usd(spend.runaway_factor) * estimate
    if _cents_down(runaway) < estimate:
        return Decision(
            DecisionKind.WAIT_FUNDS,
            f"estimated {shown} USD: its runaway budget,"
            f" {format(usd(spend.runaway_factor).normalize(), 'f')}x the estimate,"
            " rounds down to the cent below the estimate",
        )
    grant = _cents_down(min(runaway, limit))
    if grant < estimate:  # the room's last cent cannot cover it
        return no_room
    return Decision(DecisionKind.ADMIT, None, grant)


def pause_reason(job: Job, cfg: Config) -> PauseReason:
    """Why the runaway guard stopped this job's review: its grant was limited
    by the month's room (FUNDS) or was the full runaway budget (RUNAWAY),
    computed as decide() grants it."""
    estimate = usd(job.estimate_usd)
    if job.budget_usd is None or not estimate.is_finite():
        return PauseReason.RUNAWAY
    full = _cents_down(usd(cfg.spend.runaway_factor) * _counted(estimate))
    return PauseReason.FUNDS if usd(job.budget_usd) < full else PauseReason.RUNAWAY


# --- the gate approval -------------------------------------------------------


GO_COMMAND = "/columba go "
_FULL_SHA = re.compile(r"[0-9a-f]{40}")
# REST timestamps cannot prove that a comment was never edited; GraphQL's
# lastEditedAt can.
EDIT_QUERY = (
    "query($id: ID!) { node(id: $id) { ... on IssueComment"
    " { body lastEditedAt author { login } } } }"
)


@dataclass(frozen=True)
class Approval:
    repo: str
    pr: int
    head_sha: str
    approver: str
    comment_id: int
    approved_at: str  # the comment's created_at


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def is_go_command(body: str, sha: str) -> bool:
    """The body, trimmed, is exactly `/columba go <sha>`: the command in any
    case, one space each, the SHA as given."""
    text = body.strip()
    head, tail = text[: len(GO_COMMAND)], text[len(GO_COMMAND) :]
    return text.isascii() and head.lower() == GO_COMMAND and tail == sha


def _go_from_approver(comment: Any, sha: str, approvers: set[str]) -> bool:
    if not isinstance(comment, dict):
        return False
    body, user = comment.get("body"), comment.get("user")
    if not isinstance(body, str) or not isinstance(user, dict):
        return False
    login = user.get("login")
    node_id = comment.get("node_id")
    return (
        user.get("type") == "User"
        and isinstance(login, str)
        and login.lower() in approvers
        and _is_int(comment.get("id"))
        and isinstance(node_id, str)
        and bool(node_id)
        and isinstance(comment.get("created_at"), str)
        and is_go_command(body, sha)
    )


def _never_edited(github: GitHub, comment: dict[str, Any]) -> bool:
    answer = github.post(
        "/graphql", {"query": EDIT_QUERY, "variables": {"id": comment["node_id"]}}
    )
    if not isinstance(answer, dict) or answer.get("errors"):
        return False
    data = answer.get("data")
    node = data.get("node") if isinstance(data, dict) else None
    if not isinstance(node, dict) or "lastEditedAt" not in node:
        return False
    author = node.get("author")
    return (
        node["lastEditedAt"] is None
        and node.get("body") == comment["body"]
        and isinstance(author, dict)
        and author.get("login") == comment["user"]["login"]
    )


def approval_is_current(github: GitHub, cfg: Config, job: Job) -> Approval | None:
    """A `/columba go <full head sha>` comment on the job's PR by a gate
    approver, never edited; None when there is none or it cannot be read.

    Read-only, and read fresh on every tick: an approval edited or deleted
    since the last tick no longer counts. Never logs a comment body.
    """
    sha = job.head_sha
    approvers = {login.lower() for login in cfg.github.gate_approvers}
    if not approvers or not isinstance(sha, str) or not _FULL_SHA.fullmatch(sha):
        return None
    path = f"/repos/{cfg.github.org}/{job.repo}/issues/{job.pr}/comments"
    try:
        for comment in github.paginate(path):
            if _go_from_approver(comment, sha, approvers) and _never_edited(
                github, comment
            ):
                return Approval(
                    repo=job.repo,
                    pr=job.pr,
                    head_sha=sha,
                    approver=comment["user"]["login"],
                    comment_id=comment["id"],
                    approved_at=comment["created_at"],
                )
    except (GitHubError, httpx.HTTPError, ValueError, TypeError) as error:
        log.warning(
            "gate approval of %s#%d unreadable (%s)",
            job.repo,
            job.pr,
            type(error).__name__,
        )
    return None


def _after(created_at: str, published_at: str) -> bool:
    try:
        created = datetime.fromisoformat(created_at.replace("Z", "+00:00"))
        published = datetime.fromisoformat(published_at.replace("Z", "+00:00"))
    except ValueError:
        return False
    if created.tzinfo is None or published.tzinfo is None:
        return False
    return created > published


def rerun_command(
    github: GitHub, cfg: Config, state: State, job: Job, *, published_at: str
) -> Approval | None:
    """Story 7.6 D11: the `/columba go <sha>` that buys a fresh review of a
    head published unfinished. A gate approver's command, never edited,
    posted after the unfinished review was published (`published_at`, its
    post's `updated_at`), with an id above the job's `rerun_comment_id`
    and other than the head's original spending approval. The oldest such
    command, or None. Read-only; never logs a comment body."""
    sha = job.head_sha
    approvers = {login.lower() for login in cfg.github.gate_approvers}
    if not approvers or not isinstance(sha, str) or not _FULL_SHA.fullmatch(sha):
        return None
    spent = {
        row[0]
        for row in state.db.execute(
            "SELECT comment_id FROM approvals WHERE repo = ? AND pr = ?"
            " AND head_sha = ?",
            (job.repo, job.pr, sha),
        )
    }
    floor = job.rerun_comment_id or 0
    path = f"/repos/{cfg.github.org}/{job.repo}/issues/{job.pr}/comments"
    try:
        candidates = sorted(
            (
                comment
                for comment in github.paginate(path)
                if _go_from_approver(comment, sha, approvers)
                and comment["id"] > floor
                and comment["id"] not in spent
                and _after(comment["created_at"], published_at)
            ),
            key=lambda comment: comment["id"],
        )
        for comment in candidates:
            if _never_edited(github, comment):
                return Approval(
                    repo=job.repo,
                    pr=job.pr,
                    head_sha=sha,
                    approver=comment["user"]["login"],
                    comment_id=comment["id"],
                    approved_at=comment["created_at"],
                )
    except (GitHubError, httpx.HTTPError, ValueError, TypeError) as error:
        log.warning(
            "rerun command of %s#%d unreadable (%s)",
            job.repo,
            job.pr,
            type(error).__name__,
        )
    return None


def record_approval(state: State, approval: Approval) -> bool:
    """Store the audit row of the approval a claim relied on. False if the
    head already has one (the first is kept). Inside the caller's transaction
    (the claim's), the row commits or rolls back with it."""
    insert = (
        "INSERT OR IGNORE INTO approvals"
        " (repo, pr, head_sha, approver, comment_id, approved_at)"
        " VALUES (?, ?, ?, ?, ?, ?)"
    )
    values = (
        approval.repo,
        approval.pr,
        approval.head_sha,
        approval.approver,
        approval.comment_id,
        approval.approved_at,
    )
    if state.db.in_transaction:
        cursor = state.db.execute(insert, values)
    else:
        with state.db:
            cursor = state.db.execute(insert, values)
    return cursor.rowcount == 1


# --- the 75% alert -----------------------------------------------------------


SPEND = "spend"
INCIDENT = "incident"
LOCAL_SUFFIX = "-local"


class AlertOutcome(StrEnum):
    RAISED = "raised"  # delivered by this call
    ALREADY = "already"  # found delivered
    PENDING = "pending"  # outcome unknown: a human checks the alerts repo
    FAILED = "failed"  # nothing delivered; the next check tries again


@dataclass(frozen=True)
class Alert:
    kind: str
    period: str  # YYYY-MM; an incident's problem
    title: str
    body: str  # ends with the marker

    @property
    def marker(self) -> str:
        return alert_marker(self.kind, self.period)


def alert_marker(kind: str, period: str) -> str:
    return f"<!-- columba:alert {kind} {period} -->"


class AlertSink(Protocol):
    def delivered(self, kind: str, period: str) -> bool: ...

    def deliver(self, alert: Alert) -> AlertOutcome:
        """Once and for all per kind and period."""
        ...

    def open_incident(self, alert: Alert) -> AlertOutcome:
        """One open at a time per kind and period (story 8.5 D7): nothing
        while the last one is open, a new one after it was closed."""
        ...


@dataclass(frozen=True)
class MonthSpend:
    month: str
    settled: Decimal
    incomplete: Decimal
    reviews: int
    opening: Decimal

    @property
    def total(self) -> Decimal:
        return self.opening + self.settled + self.incomplete


def month_spend(conn: sqlite3.Connection, now: datetime) -> MonthSpend:
    """Spend carried into the UTC month, the costs booked there, and how
    many local reviews made those calls."""
    start, end = month_bounds(now)
    month = start[:7]
    opening = settled = incomplete = ZERO
    reviews: set[str] = set()
    for review_id, state, cost in conn.execute(
        "SELECT review_id, state, cost_usd FROM calls"
        " WHERE started_at >= ? AND started_at < ?"
        " UNION ALL SELECT NULL, 'opening', usd FROM month_openings WHERE month = ?",
        (start, end, month),
    ):
        if state == "opening":
            opening = usd(cost)
            continue
        reviews.add(review_id)
        if state == "settled":
            settled += usd(cost)
        elif state == "incomplete":
            incomplete += usd(cost)
    return MonthSpend(month, settled, incomplete, len(reviews), opening)


def spend_alert_text(cfg: Config, spent: MonthSpend) -> Alert:
    """The alert's words: figures only, never an infrastructure detail, PR
    content or model text."""
    ratio = _percent(cfg.spend.alert_ratio)
    reviews = f"{spent.reviews} review{'' if spent.reviews == 1 else 's'}"
    body = "\n".join(
        [
            f"Columba's model spend for {spent.month} (UTC) reached {ratio}% of"
            " its monthly cap.",
            "",
            f"- Monthly cap: {_show(usd(cfg.spend.monthly_cap_usd))} USD",
            f"- Opening balance: {_show(spent.opening)} USD",
            f"- Settled: {_show(spent.settled)} USD",
            f"- Incomplete (usage unknown, counted as spent):"
            f" {_show(spent.incomplete)} USD",
            f"- {reviews} made model calls in this ledger this month.",
            "",
            "New reviews wait for funds once this month's exposure would reach"
            f" {_percent(cfg.spend.admit_ratio)}% of the cap.",
            "",
            alert_marker(SPEND, spent.month),
        ]
    )
    return Alert(
        kind=SPEND,
        period=spent.month,
        title=f"Columba spend reached {ratio}% of the monthly cap ({spent.month})",
        body=body,
    )


def spend_alert(
    state: State, cfg: Config, *, now: datetime, sink: AlertSink
) -> list[tuple[str, AlertOutcome]]:
    """FR33: once booked spend plus the opening balance reaches alert_ratio x
    cap, raise its alert once. Checks the previous month too, so a crossing
    just before midnight is not missed. Returns what each delivery did."""
    current = _month_start(now)
    threshold = usd(cfg.spend.alert_ratio) * usd(cfg.spend.monthly_cap_usd)
    results = []
    for start in (_month_start(current - timedelta(days=1)), current):
        period = start.strftime("%Y-%m")
        if sink.delivered(SPEND, period):
            continue
        spent = month_spend(state.db, start)
        if spent.total < threshold:
            continue
        results.append((period, sink.deliver(spend_alert_text(cfg, spent))))
    return results


def alert_sink(cfg: Config, state: State, app: GitHubApp) -> AlertSink:
    """Issues in live mode (FR38, story 8.5 D4), a local file in the modes
    that write nothing on GitHub (FR37)."""
    if cfg.mode == "live":
        return IssueAlertSink.from_app(cfg, state, app)
    return LocalAlertSink(cfg, state)


def _now() -> datetime:
    return datetime.now(UTC)


@contextmanager
def _alerts_locked(cfg: Config) -> Iterator[None]:
    cfg.state_dir.mkdir(parents=True, exist_ok=True)
    with (cfg.state_dir / "alerts.lock").open("a") as lock:
        # each thread and process opens its own descriptor; closing releases
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def _alert_row(db: sqlite3.Connection, kind: str, period: str) -> Any:
    return db.execute(
        "SELECT state, issue_number, created_at FROM alerts"
        " WHERE kind = ? AND period = ?",
        (kind, period),
    ).fetchone()


def _save_alert(
    db: sqlite3.Connection,
    kind: str,
    period: str,
    state: str,
    issue_number: int | None,
    when: datetime,
) -> None:
    with db:
        db.execute(
            "INSERT INTO alerts (kind, period, state, issue_number, created_at)"
            " VALUES (?, ?, ?, ?, ?) ON CONFLICT(kind, period) DO UPDATE SET"
            " state = excluded.state, issue_number = excluded.issue_number",
            (kind, period, state, issue_number, when.isoformat(timespec="seconds")),
        )


def write_atomically(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(
        "w", encoding="utf-8", dir=path.parent, prefix=f".{path.name}.", delete=False
    ) as handle:
        handle.write(text)
        temporary = Path(handle.name)
    try:
        os.replace(temporary, path)
    except OSError:
        temporary.unlink(missing_ok=True)
        raise


class LocalAlertSink:
    """E1's alert: `<state_dir>/alerts/<YYYY-MM>-<kind>.md`. Its rows have
    their own kind (`<kind>-local`), so a local alert never stands for an
    issue and never suppresses a later real one."""

    def __init__(self, cfg: Config, state: State, *, now=_now):
        self._cfg = cfg
        self._db = state.db
        self._now = now

    def path(self, kind: str, period: str) -> Path:
        return self._cfg.state_dir / "alerts" / f"{period}-{kind}.md"

    def delivered(self, kind: str, period: str) -> bool:
        row = _alert_row(self._db, kind + LOCAL_SUFFIX, period)
        return row is not None and row["state"] == "done"

    def deliver(self, alert: Alert) -> AlertOutcome:
        path = self.path(alert.kind, alert.period)
        with _alerts_locked(self._cfg):
            if self.delivered(alert.kind, alert.period):
                return AlertOutcome.ALREADY
            write_atomically(path, f"# {alert.title}\n\n{alert.body}\n")
            _save_alert(
                self._db,
                alert.kind + LOCAL_SUFFIX,
                alert.period,
                "done",
                None,
                self._now(),
            )
        log.warning("%s: see %s", alert.title, path)
        return AlertOutcome.RAISED

    def open_incident(self, alert: Alert) -> AlertOutcome:
        """Its file is the open incident: deleting the file closes it."""
        path = self.path(alert.kind, alert.period)
        with _alerts_locked(self._cfg):
            if path.exists():
                return AlertOutcome.ALREADY
            write_atomically(path, f"# {alert.title}\n\n{alert.body}\n")
        log.warning("%s: see %s", alert.title, path)
        return AlertOutcome.RAISED


class IssueAlertSink:
    """From go-live on: one issue per alert in the alerts repo, created with
    the ALERTS token. Serialized under a lock; the row is `pending` before the
    create, and the App's own issues are reconciled before any create. An
    outcome it cannot know stays pending: for a human (`deliver`), or until
    the next occurrence looks it up (`open_incident`)."""

    def __init__(
        self,
        cfg: Config,
        state: State,
        client: GitHub,
        *,
        bot_login: str | Callable[[], str],
        now=_now,
    ):
        self._cfg = cfg
        self._db = state.db
        self._client = client
        self._login = bot_login
        self._now = now
        self._path = f"/repos/{cfg.github.org}/{cfg.github.alerts_repo}/issues"

    @classmethod
    def from_app(cls, cfg: Config, state: State, app: GitHubApp) -> IssueAlertSink:
        """Asks GitHub nothing before there is an alert to deliver."""

        def login() -> str:
            return f"{app.app_info()['slug']}[bot]"

        return cls(cfg, state, app.client(Role.ALERTS), bot_login=login)

    def delivered(self, kind: str, period: str) -> bool:
        row = _alert_row(self._db, kind, period)
        return row is not None and row["state"] == "done"

    def _ours(self, item: Any, marker: str) -> bool:
        if not isinstance(item, dict) or "pull_request" in item:
            return False
        user, body = item.get("user"), item.get("body")
        lines = body.strip().splitlines() if isinstance(body, str) else []
        return (
            isinstance(user, dict)
            and user.get("type") == "Bot"
            and user.get("login") == self._login
            and bool(lines)
            and lines[-1].strip() == marker
        )

    def _existing(self, alert: Alert, state: str = "all") -> list[Any]:
        """Numbers of the App's issues (open and closed unless `state` says
        otherwise, every page) that carry this alert's exact marker line, as
        listed (a missing or odd number makes the match ambiguous, never
        absent)."""
        if callable(self._login):
            self._login = self._login()
        return [
            item.get("number")
            for item in self._client.paginate(self._path, {"state": state})
            if self._ours(item, alert.marker)
        ]

    def _save(self, alert: Alert, state: str, number: int | None = None) -> None:
        _save_alert(self._db, alert.kind, alert.period, state, number, self._now())

    def _release(self, alert: Alert) -> None:
        with self._db:
            self._db.execute(
                "DELETE FROM alerts"
                " WHERE kind = ? AND period = ? AND state = 'pending'",
                (alert.kind, alert.period),
            )

    def _unknown(self, alert: Alert) -> AlertOutcome:
        self._save(alert, "pending")
        log.warning(
            "alert %s %s: outcome unknown; %s",
            alert.kind,
            alert.period,
            "looked up at its next occurrence"
            if alert.kind == INCIDENT
            else "a human must check the alerts repo",
        )
        return AlertOutcome.PENDING

    def deliver(self, alert: Alert) -> AlertOutcome:
        with _alerts_locked(self._cfg):
            row = _alert_row(self._db, alert.kind, alert.period)
            if row is not None and row["state"] == "done":
                return AlertOutcome.ALREADY
            try:
                found = self._existing(alert)
            except (GitHubError, httpx.HTTPError, ValueError, TypeError) as error:
                log.warning("alert issues unreadable (%s)", type(error).__name__)
                return AlertOutcome.FAILED if row is None else AlertOutcome.PENDING
            if len(found) == 1 and _is_int(found[0]):
                self._save(alert, "done", found[0])
                return AlertOutcome.ALREADY
            if found or row is not None:
                # several issues, or an earlier create whose outcome is unknown
                return self._unknown(alert)
            return self._create(alert)

    def _create(self, alert: Alert) -> AlertOutcome:
        """Caller holds the lock and found no issue to adopt."""
        self._save(alert, "pending")
        try:
            issue = self._client.post(
                self._path, {"title": alert.title, "body": alert.body}
            )
        except GitHubError as error:
            if 400 <= error.status < 500:  # refused: nothing was created
                log.warning("alert issue refused (HTTP %d)", error.status)
                self._release(alert)
                return AlertOutcome.FAILED
            return self._unknown(alert)
        except (httpx.ConnectError, httpx.ConnectTimeout):  # never sent
            log.warning("alert issue not sent: GitHub unreachable")
            self._release(alert)
            return AlertOutcome.FAILED
        except (httpx.HTTPError, ValueError):
            return self._unknown(alert)
        number = issue.get("number") if isinstance(issue, dict) else None
        if not _is_int(number):
            return self._unknown(alert)
        self._save(alert, "done", number)
        return AlertOutcome.RAISED

    def open_incident(self, alert: Alert) -> AlertOutcome:
        """The recorded issue first, then every open one with the marker (a
        create in doubt, a lost row); a create only when none is open."""
        with _alerts_locked(self._cfg):
            row = _alert_row(self._db, alert.kind, alert.period)
            try:
                if (
                    row is not None
                    and row["state"] == "done"
                    and self._is_open(row["issue_number"])
                ):
                    return AlertOutcome.ALREADY
                found = self._existing(alert, "open")
            except (GitHubError, httpx.HTTPError, ValueError, TypeError) as error:
                log.warning("alert issues unreadable (%s)", type(error).__name__)
                return AlertOutcome.FAILED
            if found:
                if _is_int(found[0]):
                    self._save(alert, "done", found[0])
                return AlertOutcome.ALREADY
            return self._create(alert)

    def _is_open(self, number: int) -> bool:
        try:
            issue = self._client.get(f"{self._path}/{number}")
        except GitHubError as error:
            if error.status in (301, 404, 410):  # moved away or deleted
                return False
            raise
        return isinstance(issue, dict) and issue.get("state") == "open"


# --- columba money -----------------------------------------------------------


def describe(conn: sqlite3.Connection, cfg: Config, now: datetime) -> list[str]:
    """`columba money`: the month's position, the alert state, and what each
    unfinished job would get now. Reads only, from one snapshot (its own read
    transaction unless the caller holds one); approvals are not checked."""
    own = not conn.in_transaction
    if own:
        conn.execute("BEGIN")
    try:
        return _describe(conn, cfg, now)
    finally:
        if own:
            conn.rollback()


def _describe(conn: sqlite3.Connection, cfg: Config, now: datetime) -> list[str]:
    position = month_position(conn, cfg, now)
    admit = _percent(cfg.spend.admit_ratio)
    lines = [
        f"Money in {position.month} (UTC), USD",
        f"  {'monthly cap':<24} {_show(position.cap):>10}",
        f"  {'opening balance':<24} {_show_exact(position.opening):>10}",
        f"  {'settled':<24} {_show(position.settled):>10}",
        f"  {'incomplete':<24} {_show(position.incomplete):>10}"
        "  usage unknown, counted as spent",
        f"  {'pending':<24} {_show(position.pending):>10}"
        "  calls in flight, at their worst case",
        f"  {'running grants':<24} {_show(position.grants):>10}"
        "  unused budgets of running reviews",
        f"  {f'room under {admit}%':<24} {_show(position.room):>10}",
        _alert_state(conn, cfg, now),
    ]
    marks = ",".join("?" * len(UNFINISHED_STATES))
    jobs = [
        Job.from_row(row)
        for row in conn.execute(
            f"SELECT * FROM jobs WHERE state IN ({marks}) ORDER BY id",
            tuple(str(s) for s in UNFINISHED_STATES),
        )
    ]
    if not jobs:
        lines.append("No unfinished jobs.")
        return lines
    lines.append("Unfinished jobs, in queue order (approvals not checked):")
    free = cfg.concurrency - sum(job.state == JobState.RUNNING for job in jobs)
    for job in jobs:
        if job.state == JobState.RUNNING:
            budget = "-" if job.budget_usd is None else _show(usd(job.budget_usd))
            what = f"budget {budget}"
        elif job.state == JobState.PAUSED:
            what = f"reason: {job.reason or '-'}"
        else:
            decision = decide(job, position, cfg, approved=False)
            what = str(decision.kind)
            if decision.kind == DecisionKind.ADMIT:
                what += f", budget {_show(decision.budget_usd)}"
                if free > 0:
                    free -= 1
                    position = position.reserve(decision.budget_usd)
                else:
                    what += ", waits for a free slot"
            elif decision.kind == DecisionKind.WAIT_OK:
                what += f" (approval not checked): {decision.reason}"
            else:
                what += f": {decision.reason}"
        lines.append(
            f"  {job.repo}#{job.pr} {job.head_sha[:7]} {job.state:<13}"
            f" estimate {_estimate(job):>8}  {what}"
        )
    return lines


def _estimate(job: Job) -> str:
    estimate = usd(job.estimate_usd)
    return _show_exact(_counted(estimate)) if estimate.is_finite() else str(estimate)


def _alert_state(conn: sqlite3.Connection, cfg: Config, now: datetime) -> str:
    spent = month_spend(conn, now)
    threshold = usd(cfg.spend.alert_ratio) * usd(cfg.spend.monthly_cap_usd)
    label = f"{_percent(cfg.spend.alert_ratio)}% alert for {spent.month}:"
    figures = f"{_show(spent.total)} of {_show(threshold)} USD spent"
    issue = _alert_row(conn, SPEND, spent.month)
    local = _alert_row(conn, SPEND + LOCAL_SUFFIX, spent.month)
    if issue is not None and issue["state"] == "done":
        return f"{label} raised as issue #{issue['issue_number']}"
    if issue is not None:
        return (
            f"{label} issue outcome unknown since {issue['created_at']};"
            " check the alerts repo"
        )
    if local is not None and local["state"] == "done":
        return f"{label} raised {local['created_at']} (local file)"
    if spent.total >= threshold:
        return f"{label} reached, not raised yet ({figures})"
    return f"{label} not raised ({figures})"
