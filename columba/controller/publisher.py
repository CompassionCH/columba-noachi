"""Publish one set of controller-owned GitHub objects per pull request head."""

from __future__ import annotations

import fcntl
import json
import logging
import re
import sqlite3
import time
from collections.abc import Callable, Collection, Iterable, Iterator
from contextlib import closing, contextmanager, suppress
from dataclasses import asdict, dataclass, field, replace
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from functools import cached_property, partial
from pathlib import Path
from tempfile import NamedTemporaryFile
from threading import Timer
from typing import Any, Literal, TypedDict
from uuid import uuid4

import httpx

from columba.config import Config, GuardConfig
from columba.controller import inputs
from columba.controller.delta import (
    UNCITED_CASES,
    Since,
    Thread,
    compare_cases,
    failed_case_methods,
)
from columba.controller.diff import Diff
from columba.controller.eligibility import PullHead, Recheck
from columba.controller.github import GitHubApp, GitHubError, Role, WriteTiming
from columba.controller.guard import scan
from columba.controller.jobs import Job
from columba.controller.names import CopyCheck, rendered_texts
from columba.controller.render import (
    REVIEW_URL,
    SHA,
    Decision,
    PauseReason,
    Reason,
    Reasons,
    Status,
    Verdict,
    finding_paragraph,
    inline_finding,
    pause_text,
    queued_text,
    render_live_review,
    render_review,
    review_marker,
    started_body,
    started_is_final,
    started_marker,
    still_present,
    uncited_failures,
    unfinished_review,
    verdict_title,
)
from columba.controller.report import BASE, STOP, Report
from columba.controller.sanitize import plain_text, sanitize
from columba.controller.state import BUSY_TIMEOUT_SECONDS, State
from columba.schemas import SchemaError, read_findings_archive, validate_findings

log = logging.getLogger(__name__)

CHECK_NAME = "Columba review"
VERDICT_FILE = "verdict.json"
INLINE_FILE = "inline.json"  # story 8.6 D6, beside the archived findings
# The check run's conclusion per verdict. Decisions Log 2026-12-09: only
# a Must fix fails the check; "Fixes recommended" blocks nothing, but it
# is no clean pass either, so it is neutral, like no verdict (the check's
# title tells them apart).
CHECK_CONCLUSIONS: dict[Verdict | None, str] = {
    Verdict.NO_BLOCKING_ISSUES: "success",
    Verdict.FIXES_RECOMMENDED: "neutral",
    Verdict.CHANGES_REQUESTED: "failure",
    None: "neutral",
}
PENDING_WINDOW = timedelta(minutes=10)
PROGRESS_INTERVAL = 10.0
REPO_NAME = re.compile(r"[A-Za-z0-9_.-]+")
FINAL_STATUSES = frozenset(
    {
        Status.DONE,
        Status.FAILED,
        Status.HELD,
        Status.SUPERSEDED,
        Status.BASE_CHANGED,
        Status.CANCELLED,
    }
)
Kind = Literal["started", "check", "review"]
HeadKey = tuple[str, int, str]
Payload = dict[str, Any]
CallLater = Callable[[float, Callable[[], None]], Callable[[], None]]
BeforeSend = Callable[[], None]


class Outcome(StrEnum):
    PUBLISHED = "published"
    ALREADY_PUBLISHED = "already_published"
    PENDING = "pending"
    INVALID = "invalid"
    CLOSED = "closed"
    SUPERSEDED = "superseded"
    HELD = "held"
    REFUSED = "refused"  # no longer eligible, or no push proof


# The caller's judgement of the PR, read again at each call.
Judge = Callable[[], Recheck]


class _NewerCommits(Exception):
    """Right before a send: newer commits came, or went, since the review
    was rendered. It is rendered again to say so (story 8.2 D4)."""

    def __init__(self, newer: bool):
        self.newer = newer


class _TargetChanged(Exception):
    def __init__(self, outcome: Outcome, new_sha: str | None = None):
        self.outcome = outcome
        self.new_sha = new_sha


class _Held(Exception):
    """The rendered review holds a name or an address of the copy."""


def step_label(
    raw: object,
    *,
    secrets: Iterable[str] = (),
    diff_text: str = "",
    allowed_email_domains: Iterable[str] = GuardConfig().allowed_email_domains,
) -> str | None:
    if not isinstance(raw, str):
        return None
    label = raw.strip()
    if not 1 <= len(label) <= 80 or any(
        not (char.isalpha() or char.isdigit() or char in " -:,.()/'_") for char in label
    ):
        return None
    # a check's title is plain text: a module's `_` needs no escape there
    if sanitize(label).replace("\\_", "_") != label or scan(
        {"step": label},
        diff_text=diff_text,
        secrets=secrets,
        allowed_email_domains=allowed_email_domains,
    ):
        return None
    return label


def valid_findings(head: PullHead, findings: Any) -> bool:
    try:
        validate_findings(findings)
    except SchemaError:
        log.warning("Invalid findings schema")
        return False
    if findings["head_sha"] != head.head_sha:
        log.warning("Findings do not match field head_sha")
        return False
    return True


def _now() -> datetime:
    return datetime.now(UTC)


def _call_later(delay: float, callback: Callable[[], None]) -> Callable[[], None]:
    timer = Timer(delay, callback)
    timer.daemon = True
    timer.start()
    return timer.cancel


def _key(head: PullHead) -> HeadKey:
    return _key_of(head.repo, head.number, head.head_sha)


def _key_of(repo: str, pr: int, sha: str) -> HeadKey:
    if (
        not REPO_NAME.fullmatch(repo)
        or repo in {".", ".."}
        or type(pr) is not int
        or pr < 1
        or not SHA.fullmatch(sha)
    ):
        raise ValueError("invalid publication head")
    return (repo, pr, sha)


def publication_archive_exists(root: Path, job: Job) -> bool:
    """Check the current rerun's archives. An unreadable archive raises."""
    repo, pr, sha = _key_of(job.repo, job.pr, job.head_sha)
    name = f"{sha}~r{job.reruns}" if job.reruns else sha
    for kind in ("findings", "dry-run"):
        directory = root / kind / repo / str(pr) / name
        try:
            directory.lstat()
        except FileNotFoundError:
            continue
        if any(
            entry.name in {"findings.json", VERDICT_FILE, "held", "review.json"}
            for entry in directory.iterdir()
        ):
            return True
    return False


Query = Callable[[str, tuple[Any, ...]], "sqlite3.Row | None"]


def _query_reader(state: State) -> Query:
    """One-row reads of committed state on a connection of their own (timer
    threads call them), or on the state's own when it is in memory."""
    filename = state.db.execute("PRAGMA database_list").fetchone()["file"]
    if not filename:
        return lambda sql, params: state.db.execute(sql, params).fetchone()
    uri = Path(filename).as_uri() + "?mode=ro"

    def read(sql: str, params: tuple[Any, ...]) -> sqlite3.Row | None:
        with closing(
            sqlite3.connect(uri, uri=True, timeout=BUSY_TIMEOUT_SECONDS)
        ) as db:
            db.row_factory = sqlite3.Row
            return db.execute(sql, params).fetchone()

    return read


def review_marker_pattern(head_sha: str) -> re.Pattern[str]:
    """A posted review of this head, its rerun in group 1: the marker ends
    the body (`review_history`)."""
    return re.compile(
        rf"<!-- columba:head={re.escape(head_sha)}(?: rerun=([1-9][0-9]*))? -->\Z"
    )


def _with_review_marker(payload: Payload, sha: str, marker: str) -> Payload:
    """Replace the renderer's default marker for samples and reruns."""
    body = payload.get("body")
    old = review_marker(sha)
    if marker == old or not isinstance(body, str) or not body.endswith(old):
        return payload
    return {**payload, "body": body[: -len(old)] + marker}


def _write_file(path: Path, contents: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(
        mode="w", dir=path.parent, encoding="utf-8", delete=False
    ) as temp:
        temporary = Path(temp.name)
        try:
            temp.write(contents)
            temp.close()
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)


def _check_update(status: str, title: str, summary: str) -> Payload:
    return {"status": status, "output": {"title": title, "summary": summary}}


def _check_queued(position: int | None, starts_at: str | None = None) -> Payload:
    title = "Queued" if starts_at is None else "Waiting for a quiet branch"
    return _check_update("queued", title, queued_text(position, starts_at))


def _check_payload(
    status: Status,
    position: int | None = None,
    *,
    starts_at: str | None = None,
    pause: PauseReason | str | None = None,
    runaway_factor: float | None = None,
) -> Payload:
    """The check of a job in a non-final status (AC4)."""
    match Status(status):
        case Status.QUEUED:
            return _check_queued(position, starts_at)
        case Status.RUNNING:
            return _check_update("in_progress", "Running", "Review in progress.")
        case Status.WAITING_FUNDS:
            return _check_update(
                "queued", "Waiting for budget", "Waits for room in the monthly budget."
            )
        case Status.WAITING_OK:
            return _check_update(
                "queued",
                "Waiting for approval",
                "Waits for an approver's OK on this head.",
            )
        case Status.PAUSED:
            why = pause_text(pause, runaway_factor)
            return _check_update("queued", "Paused", f"{why[:1].upper()}{why[1:]}.")
    raise ValueError(f"a started comment cannot be created as {status}")


def _model_fields(value: Any, path: str = "") -> Iterator[tuple[str, str]]:
    if isinstance(value, str):
        yield path, value
    elif isinstance(value, dict):
        for key, child in value.items():
            yield from _model_fields(child, f"{path}/{key}" if path else key)
    elif isinstance(value, list):
        for index, child in enumerate(value):
            yield from _model_fields(child, f"{path}/{index}")


@dataclass
class _Progress:
    latest: tuple[str, str] | None = None
    cancel: Callable[[], None] | None = None


class _PendingComment(TypedDict):
    body: str
    requires_completion: bool
    target_changed: bool


@dataclass
class _CheckState:
    github_id: int | None = None
    completed: bool = False
    comment_final: bool = False
    pending_finish: Payload | None = None
    pending_comment: _PendingComment | None = None
    last_progress: float | None = None
    latest_event: str | None = None
    # Story 9.1 D4, a head whose ended job came back (`reopen`): the check runs
    # completed before, never taken for its new one, and whether its comment
    # may leave its final text.
    ended_checks: list[int] = field(default_factory=list)
    reopened: bool = False


@dataclass(frozen=True)
class _Reconciliation:
    item: Payload | None = None
    pending: bool = False
    reserved_here: bool = False


def guard_hits(
    cfg: Config,
    findings: Payload,
    diff: Diff,
    secrets: Iterable[str],
    prose: dict[str, str] | None = None,
    published_titles: Collection[str] = (),
    copy: CopyCheck | None = None,
) -> bool:
    """Whether the publication guard holds this review: a hit of `scan` in
    the model's words, or a name or an address of the copy (`copy`, story
    8.3). Also applied to a replay (story 6.1)."""
    fields = dict(_model_fields(findings))
    fields.pop("head_sha", None)
    fields.update(prose or {})  # a live report's words (story 7.6 D8)
    if copy is not None and copy.holds(fields):
        return True
    fields = {path: raw for path, raw in fields.items() if raw not in published_titles}
    normalized = {}
    for path, raw in fields.items():
        value = plain_text(raw)
        if value != raw:
            normalized[path] = value
    for index, item in enumerate(findings["findings"]):
        if finding_paragraph(item, str) not in published_titles:
            normalized[f"findings/{index}/paragraph"] = finding_paragraph(
                item, lambda text: plain_text(text).strip()
            )
    secret_values = tuple(secrets)
    return any(
        scan(
            values,
            diff_text=diff.text,
            secrets=secret_values,
            allowed_email_domains=cfg.guard.allowed_email_domains,
        )
        for values in (fields, normalized)
    )


class Publisher:
    def __init__(
        self,
        cfg: Config,
        app: GitHubApp,
        state: State,
        *,
        now: Callable[[], datetime] = _now,
        monotonic: Callable[[], float] = time.monotonic,
        call_later: CallLater = _call_later,
        allow_inline: bool = True,
        sample: bool = False,
    ):
        self.cfg = cfg
        self._sample = sample
        self._artifact_dir = cfg.state_dir / "samples" if sample else cfg.state_dir
        self._app = app
        self._reader = app.client(Role.READER)
        self._writer = app.client(
            Role.PUBLISHER,
            write_timing=WriteTiming(self._read_write_time, self._record_write_time),
        )
        self._state = state
        self._query = _query_reader(state)
        self._now = now
        self._monotonic = monotonic
        self._call_later = call_later
        self._allow_inline = allow_inline
        self._progress: dict[HeadKey, _Progress] = {}
        self._review_urls: dict[tuple[str, int, str, int], str] = {}

    def may_write(self, repo: str, pr: int) -> bool:
        return self.cfg.mode == "live" and self.cfg.live_pr(repo, pr)

    @contextmanager
    def _locked(self) -> Iterator[None]:
        self.cfg.state_dir.mkdir(parents=True, exist_ok=True)
        with (self.cfg.state_dir / "publisher.lock").open("a") as lock:
            # Each thread/process opens its own descriptor. Closing releases the lock.
            fcntl.flock(lock, fcntl.LOCK_EX)
            yield

    def _dry_directory(self, head: PullHead) -> Path:
        return self._dry_directory_of(_key(head))

    def _dry_directory_of(self, key: HeadKey) -> Path:
        repo, pr, _ = key
        return self._artifact_dir / "dry-run" / repo / str(pr) / self._head_dir(key)

    # --- story 7.6 D11: the head's current rerun ---------------------------

    def rerun(self, repo: str, pr: int, sha: str) -> int:
        """The head's current rerun: its job's `reruns` (0 without a job).
        Every post, remote marker and id, and local record of the head is
        keyed by it, so a rerun never adopts an earlier review's post."""
        row = self._query(
            "SELECT reruns FROM jobs WHERE repo = ? AND pr = ? AND head_sha = ?",
            (repo, pr, sha),
        )
        return int(row["reruns"]) if row is not None else 0

    def _rerun(self, head: PullHead) -> int:
        return self.rerun(head.repo, head.number, head.head_sha)

    def _url_key(self, head: PullHead) -> tuple[str, int, str, int]:
        return (*_key(head), self._rerun(head))

    def _head_dir(self, key: HeadKey) -> str:
        """A head's local directory name: its SHA, `~r<n>` for rerun n."""
        rerun = self.rerun(*key)
        return key[2] if not rerun else f"{key[2]}~r{rerun}"

    def _read_post(
        self, repo: str, pr: int, sha: str, kind: str, rerun: int
    ) -> sqlite3.Row | None:
        return self._query(
            "SELECT state, github_id, updated_at FROM posts WHERE repo = ?"
            " AND pr = ? AND head_sha = ? AND kind = ? AND rerun = ?",
            (repo, pr, sha, kind, rerun),
        )

    def _read_write_time(self) -> float | None:
        try:
            return float((self.cfg.state_dir / "publication.last").read_text())
        except FileNotFoundError:
            return None

    def _record_write_time(self, timestamp: float) -> None:
        _write_file(self.cfg.state_dir / "publication.last", str(timestamp))

    def _repo(self, head: PullHead) -> str:
        return f"/repos/{self.cfg.github.org}/{head.repo}"

    def _remote_path(self, head: PullHead, kind: Kind) -> str:
        repo = self._repo(head)
        match kind:
            case "started":
                return f"{repo}/issues/{head.number}/comments"
            case "check":
                return f"{repo}/check-runs"
            case "review":
                return f"{repo}/pulls/{head.number}/reviews"

    def _external_id(self, head: PullHead) -> str:
        rerun = self._rerun(head)
        suffix = "~sample" if self._sample else f"~r{rerun}" if rerun else ""
        return f"{head.repo}#{head.number}@{head.head_sha}{suffix}"

    @cached_property
    def _identity(self) -> tuple[int, str]:
        info = self._app.app_info()
        return info["id"], f"{info['slug']}[bot]"

    def _is_app_post(self, item: Payload) -> bool:
        _, login = self._identity
        user = item.get("user") or {}
        return user.get("type") == "Bot" and user.get("login") == login

    @staticmethod
    def _is_head_review(head: PullHead, item: Payload) -> bool:
        return (
            item.get("commit_id") == head.head_sha and item.get("state") == "COMMENTED"
        )

    def _matches(self, head: PullHead, kind: Kind, item: Payload) -> bool:
        if kind == "check":
            app_id, _ = self._identity
            return (
                item.get("name") == CHECK_NAME
                and (item.get("app") or {}).get("id") == app_id
                and item.get("external_id") == self._external_id(head)
            )
        rerun = self._rerun(head)
        marker = (
            started_marker(head.head_sha, rerun, sample=self._sample)
            if kind == "started"
            else review_marker(head.head_sha, rerun, sample=self._sample)
        )
        return (
            self._is_app_post(item)
            and (item.get("body") or "").endswith(marker)
            and (kind == "started" or self._is_head_review(head, item))
        )

    def _remote_object(
        self, head: PullHead, kind: Kind, *, github_id: int | None = None
    ) -> Payload | None:
        if kind == "check":
            app_id, _ = self._identity
            items = self._writer.paginate(
                f"{self._repo(head)}/commits/{head.head_sha}/check-runs",
                {"check_name": CHECK_NAME, "app_id": app_id, "filter": "all"},
                key="check_runs",
            )
            ended = self._read_check_state(head).ended_checks
            items = (item for item in items if item.get("id") not in ended)
        else:
            items = self._reader.paginate(self._remote_path(head, kind))
        return next(
            (
                item
                for item in items
                if (github_id is None or item.get("id") == github_id)
                and self._matches(head, kind, item)
            ),
            None,
        )

    def _object_path(self, head: PullHead, kind: Kind, github_id: int) -> str:
        if kind == "started":
            return f"{self._repo(head)}/issues/comments/{github_id}"
        return f"{self._remote_path(head, kind)}/{github_id}"

    def _remote_by_id(
        self, head: PullHead, kind: Kind, github_id: int
    ) -> Payload | None:
        client = self._writer if kind == "check" else self._reader
        try:
            item = client.get(self._object_path(head, kind, github_id))
        except (GitHubError, httpx.HTTPError):
            return None
        if item.get("id") == github_id and self._matches(head, kind, item):
            return item
        return None

    def _reconcile(
        self, head: PullHead, kind: Kind, *, reserve: bool = False
    ) -> _Reconciliation:
        key = _key(head)
        rerun = self._rerun(head)
        row = self._state.get_post(*key, kind, rerun=rerun)
        reserved_here = row is None and reserve
        if reserved_here:
            self._state.save_post(*key, kind, None, self._now(), rerun=rerun)

        try:
            github_id = (
                row["github_id"]
                if kind == "review" and row is not None and row["state"] == "done"
                else None
            )
            existing = self._remote_object(head, kind, github_id=github_id)
        except (GitHubError, httpx.HTTPError):
            if row is None:
                raise
            existing = None
            if row["state"] != "done":
                return _Reconciliation(pending=True)
        if existing is None and row is not None and row["state"] == "done":
            existing = self._remote_by_id(head, kind, row["github_id"])
            if existing is None:
                return _Reconciliation(pending=True)
        if existing is not None:
            self._state.save_post(*key, kind, existing["id"], self._now(), rerun=rerun)
            return _Reconciliation(item=existing)
        return _Reconciliation(
            pending=row is not None and self._recent_attempt(row["updated_at"]),
            reserved_here=reserved_here,
        )

    def _recent_attempt(self, timestamp: str) -> bool:
        return self._now() - datetime.fromisoformat(timestamp) <= PENDING_WINDOW

    def _writes_blocked(self, head: PullHead) -> bool:
        if not self.may_write(head.repo, head.number):
            return False
        row = self._read_post(*_key(head), "review", self._rerun(head))
        if row is None or row["state"] != "pending":
            return False
        if self._recent_attempt(row["updated_at"]):
            return True
        # An expired reservation only releases writes after a successful listing.
        try:
            return self._remote_object(head, "review") is not None
        except (GitHubError, httpx.HTTPError):
            return True

    def _ensure(
        self,
        head: PullHead,
        kind: Kind,
        create: Callable[[BeforeSend], Payload],
    ) -> tuple[Payload | None, bool]:
        """Reconcile a possible remote create under the publisher lock."""
        key = _key(head)
        rerun = self._rerun(head)
        existing = self._reconcile(head, kind, reserve=True)
        if existing.item is not None or existing.pending:
            return existing.item, False
        attempted = False

        def mark_attempt() -> None:
            nonlocal attempted
            self._state.save_post(*key, kind, None, self._now(), rerun=rerun)
            attempted = True

        try:
            item = create(mark_attempt)
        except _TargetChanged:
            if existing.reserved_here and not attempted:
                self._state.discard_pending_post(*key, kind, rerun=rerun)
            raise
        self._state.save_post(*key, kind, item["id"], self._now(), rerun=rerun)
        return item, True

    def _create_object(
        self, path: str, payload: Payload, before_send: BeforeSend
    ) -> Payload:
        return self._writer.post(path, payload, before_send=before_send)

    def start(
        self,
        head: PullHead,
        position: int | None = None,
        *,
        status: Status = Status.QUEUED,
        comment: bool = True,
        judge: Judge | None = None,
        **details: Any,
    ) -> Outcome | None:
        """Ensure the started comment and the check, or the check alone
        (`comment` False: the review waits, story 8.2 D2). Created in
        `status` (queued needs a position >= 1 or a time); an existing one
        is left as it is. `judge`: as in `publish_review`."""
        key = _key(head)
        status = Status(status)
        if status == Status.QUEUED:
            details["position"] = position
        body = self._status_body(head, status, **details)
        payload = {
            "name": CHECK_NAME,
            "head_sha": head.head_sha,
            "external_id": self._external_id(head),
            "started_at": self._now().isoformat(),
            **_check_payload(
                status,
                position,
                starts_at=details.get("starts_at"),
                pause=details.get("pause"),
                runaway_factor=self.cfg.spend.runaway_factor,
            ),
        }
        with self._locked():
            if self._writes_blocked(head):
                return self._target_outcome(head, judge) or Outcome.PENDING
            if self.may_write(head.repo, head.number):
                creates = (("started", {"body": body}), ("check", payload))
                for kind, data in creates if comment else creates[1:]:
                    path = self._remote_path(head, kind)
                    item, _ = self._ensure(
                        head, kind, partial(self._create_object, path, data)
                    )
                    if item is None:
                        return self._target_outcome(head, judge) or Outcome.PENDING
                    if kind == "check":
                        check = self._read_check_state(head)
                        check.github_id = item["id"]
                        # A listing can be stale. Only the direct read or a
                        # successful completion PATCH can confirm this state.
                        self._save_check_state(head, check)
            else:
                directory = self._dry_directory(head)
                files = (
                    (directory / "started.md", body),
                    (directory / "check.jsonl", json.dumps(payload) + "\n"),
                )
                for path, content in files if comment else files[1:]:
                    if not path.exists():
                        _write_file(path, content)
            self._progress.setdefault(key, _Progress())
        return None

    def reopen(self, head: PullHead) -> bool:
        """Story 9.1 D4: the head's job had ended and is queued again. A
        completed check stays as it is and GitHub gets a new one of the same
        name, which a PR shows in its place (as for a rerun); one that was
        not completed yet goes on. Its started comment, if it has one, is
        edited again. Local records only: the next display writes. False,
        and nothing changed: whether GitHub ended the check is unknown."""
        with self._locked():
            state = self._read_check_state(head, recover_id=True)
            if state.pending_finish and state.github_id is not None:
                check = self._remote_by_id(head, "check", state.github_id)
                if check is None:
                    return False
                state.completed = check["status"] == "completed"
            opened = _CheckState(
                github_id=state.github_id,
                ended_checks=state.ended_checks,
                reopened=True,
            )
            if state.completed:
                if self.may_write(head.repo, head.number):
                    rerun = self._rerun(head)
                    self._state.forget_post(*_key(head), "check", rerun=rerun)
                else:
                    (self._dry_directory(head) / "check.jsonl").unlink(missing_ok=True)
                if state.github_id is not None:
                    opened.ended_checks = [*state.ended_checks, state.github_id]
                opened.github_id = None
            self._save_check_state(head, opened)
            return True

    def _write_status(self, head: PullHead, body: str, *, reopened: bool) -> bool:
        """Edit the started comment. A final text stays, unless the head was
        reopened since."""
        if self.may_write(head.repo, head.number):
            rerun = self._rerun(head)
            row = self._read_post(*_key(head), "started", rerun)
            github_id = row["github_id"] if row is not None else None
            if github_id is None:
                listed = self._remote_object(head, "started")
                if listed is None:
                    return False
                github_id = listed["id"]
            comment = self._remote_by_id(head, "started", github_id)
            if comment is None:
                return False
            if row is None or row["github_id"] is None:
                self._state.save_post(
                    *_key(head), "started", github_id, self._now(), rerun=rerun
                )
            final = started_is_final(comment["body"]) and not reopened
            if body == comment["body"] or final:
                return True
            path = self._object_path(head, "started", github_id)
            updated = self._writer.patch(path, {"body": body})
            return (
                updated.get("id") == github_id
                and updated.get("body") == body
                and self._matches(head, "started", updated)
            )
        path = self._dry_directory(head) / "started.md"
        if not path.is_file():
            return False
        current = path.read_text(encoding="utf-8")
        if body != current and (reopened or not started_is_final(current)):
            _write_file(path, body)
        return True

    def _status_body(self, head: PullHead, status: Status, **details: Any) -> str:
        return started_body(
            head.head_sha,
            status,
            gate_ratio=self.cfg.spend.gate_ratio,
            runaway_factor=self.cfg.spend.runaway_factor,
            rerun=self._rerun(head),
            sample=self._sample,
            **details,
        )

    def _remember_final_comment(
        self,
        head: PullHead,
        state: _CheckState,
        status: Status,
        *,
        target_changed: bool = False,
        **details: Any,
    ) -> None:
        if (
            not state.comment_final
            and state.pending_comment is None
            and self.has_started(*_key(head))  # else the check alone says it
        ):
            state.pending_comment = {
                "body": self._status_body(head, status, **details),
                "requires_completion": status == Status.DONE,
                "target_changed": target_changed,
            }

    def set_status(
        self, head: PullHead, status: Status, **details: Any
    ) -> Outcome | None:
        status = Status(status)
        with self._locked():
            state = self._read_check_state(head)
            if state.comment_final:
                return None
            if status in FINAL_STATUSES:
                self._remember_final_comment(head, state, status, **details)
                self._save_check_state(head, state)
                return self._recheck_pending(
                    head, self._resume_finalization(head, state)
                )
            if self._writes_blocked(head):
                return self._target_outcome(head) or Outcome.PENDING
            if state.pending_finish or state.pending_comment:
                return self._recheck_pending(
                    head, self._resume_finalization(head, state)
                )
            if self.has_started(*_key(head)):
                body = self._status_body(head, status, **details)
                self._write_status(head, body, reopened=state.reopened)
            return None

    @staticmethod
    def _should_update(current: Payload, update: Payload) -> bool:
        if current["status"] == "completed":
            return False
        if update["status"] == "queued" and current["status"] != "queued":
            return False
        output = current.get("output") or {}
        return update["status"] != current["status"] or any(
            output.get(key) != value for key, value in update["output"].items()
        )

    def _check_state_path(self, head: PullHead) -> Path:
        return self._check_state_path_of(_key(head))

    def _check_state_path_of(self, key: HeadKey) -> Path:
        repo, pr, _ = key
        if self.may_write(repo, pr):
            name = self._head_dir(key)
            directory = self._artifact_dir / "publication" / repo / str(pr) / name
        else:
            directory = self._dry_directory_of(key)
        return directory / ".check-state.json"

    # Read-only questions about one head, answered from local records: no
    # GitHub read (story 1.6, the controller's status display).

    def comment_final(self, repo: str, pr: int, sha: str) -> bool:
        """Whether this head's started comment is recorded final."""
        path = self._check_state_path_of(_key_of(repo, pr, sha))
        try:
            return bool(json.loads(path.read_text(encoding="utf-8"))["comment_final"])
        except (FileNotFoundError, KeyError, TypeError, ValueError):
            return False

    def shown_final(self, repo: str, pr: int, sha: str) -> bool:
        """Whether nothing is left to show on this head: its comment is
        final and no end of its check is left to send, or it has no comment
        and its check is completed (story 8.2 D2)."""
        path = self._check_state_path_of(_key_of(repo, pr, sha))
        try:
            state = _CheckState(**json.loads(path.read_text(encoding="utf-8")))
        except (FileNotFoundError, TypeError, ValueError):
            return False
        if state.comment_final:
            return state.pending_finish is None
        return state.completed and not self.has_started(repo, pr, sha)

    def has_started(self, repo: str, pr: int, sha: str) -> bool:
        """Whether a started comment was created, or its create attempted."""
        return self._has_post(_key_of(repo, pr, sha), "started", "started.md")

    def has_check(self, repo: str, pr: int, sha: str) -> bool:
        """Whether a check was created, or its create attempted."""
        return self._has_post(_key_of(repo, pr, sha), "check", "check.jsonl")

    def shown(self, repo: str, pr: int, sha: str, *, comment: bool) -> bool:
        """Whether the head's check, and with `comment` its started comment,
        are known to be on GitHub. A create that failed is not: `start`
        reconciles it, then creates it again (gate 8.2, finding 6)."""
        key = _key_of(repo, pr, sha)
        if not self.may_write(repo, pr):
            return self.has_check(*key) and (not comment or self.has_started(*key))
        kinds: tuple[Kind, ...] = ("check", "started") if comment else ("check",)
        rerun = self.rerun(*key)
        posts = [self._state.get_post(*key, kind, rerun=rerun) for kind in kinds]
        return all(post is not None and post["state"] == "done" for post in posts)

    def _has_post(self, key: HeadKey, kind: Kind, dry_name: str) -> bool:
        repo, pr, _ = key
        if self.may_write(repo, pr):
            return self._state.get_post(*key, kind, rerun=self.rerun(*key)) is not None
        return (self._dry_directory_of(key) / dry_name).is_file()

    def review_in_doubt(self, repo: str, pr: int, sha: str) -> bool:
        """Whether a create of this head's review was reserved or sent and
        no listing has shown the review yet."""
        key = _key_of(repo, pr, sha)
        if not self.may_write(repo, pr):
            return False
        row = self._state.get_post(*key, "review", rerun=self.rerun(*key))
        return row is not None and row["state"] == "pending"

    def _findings_directory(self, head: PullHead) -> Path:
        return self._findings_directory_of(_key(head))

    def _findings_directory_of(self, key: HeadKey) -> Path:
        repo, pr, _ = key
        if self.may_write(repo, pr):
            name = self._head_dir(key)
            return self._artifact_dir / "findings" / repo / str(pr) / name
        return self._dry_directory_of(key)

    def publication_attempted(self, repo: str, pr: int, sha: str) -> bool:
        """Whether a review of this head may exist or a result was held:
        its findings were archived (before the first send), a review create
        was reserved, or the guard held a result. Durable, local, no read."""
        key = _key_of(repo, pr, sha)
        directory = self._findings_directory_of(key)
        if (directory / "findings.json").is_file() or (
            directory / "held" / "findings.json"
        ).is_file():
            return True
        if self.may_write(repo, pr):
            return (
                self._state.get_post(*key, "review", rerun=self.rerun(*key)) is not None
            )
        return (self._dry_directory_of(key) / "review.json").is_file()

    def archived_findings(self, head: PullHead) -> Payload | None:
        """The findings archived before this head's review was first sent."""
        path = self._findings_directory(head) / "findings.json"
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        return data if valid_findings(head, data) else None

    def published_findings(self, repo: str, pr: int, sha: str) -> Payload | None:
        """The archived findings of a head whose review was published (story
        3.3 D1): live, its review post is recorded done; in a dry run, its
        review file was written. None otherwise, or when held. Local only."""
        key = _key_of(repo, pr, sha)
        if self.may_write(repo, pr):
            row = self._state.get_post(*key, "review", rerun=self.rerun(*key))
            if row is None or row["state"] != "done":
                return None
        elif not (self._dry_directory_of(key) / "review.json").is_file():
            return None
        path = self._findings_directory_of(key) / "findings.json"
        data = read_findings_archive(path)
        return data if data is not None and data["head_sha"] == sha else None

    def inline_threads(self, repo: str, pr: int, sha: str) -> tuple[Thread, ...]:
        """Story 8.6 D6: the inline comments a published review's findings
        have on GitHub: its own, then those of earlier reviews for findings
        it did not post again. What was sent does not say it (a refused
        payload goes again without comments, a size step leaves some out, a
        create can end in doubt), so the review's comments are read from
        GitHub the first time they are asked for, then kept beside its
        archive. When some could not be read, those confirmed are returned
        and nothing is recorded, so the next call reads again."""
        return self._inline_threads(repo, pr, sha)[0]

    def _inline_threads(
        self, repo: str, pr: int, sha: str
    ) -> tuple[tuple[Thread, ...], bool]:
        """`inline_threads`, and whether every review it needed was read."""
        key = _key_of(repo, pr, sha)
        if not self.may_write(repo, pr):
            return (), True
        directory = self._findings_directory_of(key)
        path = directory / INLINE_FILE
        try:
            return tuple(Thread(**i) for i in json.loads(path.read_text())), True
        except FileNotFoundError:
            pass
        except (OSError, TypeError, ValueError):
            log.warning("%s: unreadable, read again from GitHub", path)
        post = self._state.get_post(*key, "review", rerun=self.rerun(*key))
        findings = read_findings_archive(directory / "findings.json")
        if post is None or post["state"] != "done" or findings is None:
            return (), True
        comments = []
        complete = True
        try:
            for comment in self._reader.paginate(
                f"/repos/{self.cfg.github.org}/{repo}/pulls/{pr}/reviews"
                f"/{post['github_id']}/comments"
            ):
                comments.append(comment)
        except (GitHubError, httpx.HTTPError):
            log.warning("inline comments of %s#%d unreadable", repo, pr)
            complete = False
        threads = []
        left = list(findings["findings"])
        for comment in comments:
            item = inline_finding(comment, left) if self._is_app_post(comment) else None
            url = comment.get("html_url")
            if item is None or not REVIEW_URL.fullmatch(url or ""):
                continue
            left.remove(item)
            threads.append(
                Thread(item["title"], item["path"], item["level"], comment["id"], url)
            )
        previous = findings.get("previous")
        rest = {**findings, "findings": left}
        if previous and still_present(rest, Since(previous["head_sha"])):
            earlier, read = self._inline_threads(repo, pr, previous["head_sha"])
            since = Since(previous["head_sha"], threads=earlier)
            threads += [t for t in still_present(rest, since).values() if t]
            complete = complete and read
        if complete:
            contents = json.dumps([asdict(t) for t in threads], indent=2)
            _write_file(path, contents + "\n")
        return tuple(threads), complete

    def answers(
        self, head: PullHead, previous_sha: str, roster: frozenset[str]
    ) -> tuple[dict[str, Any], ...]:
        """Story 8.7 D2: the team's answers in the App's threads of this PR,
        with the findings of the review of `previous_sha` they are about.
        Raises on a GitHub failure: the launch waits."""
        if not self.may_write(head.repo, head.number):
            return ()  # a dry run has no threads
        threads = self.inline_threads(head.repo, head.number, previous_sha)
        archive = self.published_findings(head.repo, head.number, previous_sha)
        path = f"{self._repo(head)}/pulls/{head.number}/comments"
        return inputs.answers(
            self._reader.paginate(path),
            ours=self._is_app_post,
            titles={thread.comment_id: thread.title for thread in threads},
            previous=archive["findings"] if archive is not None else [],
            roster=roster,
            author=head.author,
        )

    def archived_decision(self, head: PullHead) -> Decision | None:
        """The verdict archived with the findings (story 2.6), or None for an
        archive made before verdicts were stored."""
        path = self._findings_directory(head) / VERDICT_FILE
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        return Decision.from_json(data)

    def archived_unfinished(self, head: PullHead) -> bool:
        """Whether the archived result was an unfinished live review (its
        stop.json names a stop, story 7.6 C11)."""
        path = self._findings_directory(head) / STOP
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return False
        return isinstance(data, dict) and (
            data.get("stop") is not None or data.get("wrap_up") is not None
        )

    def review_history(self, head: PullHead) -> tuple[int, int | None]:
        """Return the highest finished rerun and its post ID. Without a
        finished review, return the next unused rerun and no post ID."""
        marker = review_marker_pattern(head.head_sha)
        highest = -1
        finished: tuple[int, int] | None = None
        with self._locked():
            for item in self._reader.paginate(self._remote_path(head, "review")):
                if not self._is_head_review(head, item) or not self._is_app_post(item):
                    continue
                body = item.get("body") or ""
                if match := marker.search(body):
                    rerun = int(match[1] or 0)
                    highest = max(highest, rerun)
                    if not unfinished_review(body):
                        candidate = (rerun, item["id"])
                        finished = (
                            candidate if finished is None else max(finished, candidate)
                        )
        return finished if finished is not None else (highest + 1, None)

    def held_record(self, head: PullHead) -> bool:
        """Whether the guard held a result for this head."""
        return (self._findings_directory(head) / "held" / "findings.json").is_file()

    def published_review_url(self, head: PullHead) -> str | None:
        """The URL of the App's review of this head, also after a restart:
        read from GitHub when this publisher did not post it."""
        key = self._url_key(head)
        if key in self._review_urls or not self.may_write(head.repo, head.number):
            return self._review_urls.get(key)
        with self._locked():
            item = self._reconcile(head, "review").item
        url = (item or {}).get("html_url")
        if isinstance(url, str):
            self._review_urls[key] = url
            return url
        return None

    def _read_check_state(
        self, head: PullHead, *, recover_id: bool = False
    ) -> _CheckState:
        path = self._check_state_path(head)
        try:
            state = _CheckState(**json.loads(path.read_text(encoding="utf-8")))
        except FileNotFoundError:
            state = _CheckState()
        if (
            recover_id
            and state.github_id is None
            and self.may_write(head.repo, head.number)
        ):
            row = self._state.get_post(*_key(head), "check", rerun=self._rerun(head))
            if row is not None:
                state.github_id = row["github_id"]
        return state

    def _save_check_state(self, head: PullHead, state: _CheckState) -> None:
        data = asdict(state)
        for name in ("ended_checks", "reopened"):
            if not data[name]:  # readable by the version before story 9.1
                del data[name]
        _write_file(self._check_state_path(head), json.dumps(data) + "\n")

    def _confirm_completion(self, head: PullHead, state: _CheckState) -> None:
        state.completed = True
        state.pending_finish = None
        state.latest_event = None
        self._save_check_state(head, state)

    def _update_check(
        self,
        head: PullHead,
        state: _CheckState,
        payload: Payload,
        should_update: Callable[[Payload, Payload], bool] | None = None,
    ) -> bool:
        should_update = should_update or self._should_update
        if state.completed:
            return True
        progress = payload["status"] == "in_progress"

        def record_progress() -> None:
            state.last_progress = self._monotonic()
            self._save_check_state(head, state)

        if self.may_write(head.repo, head.number):
            if state.github_id is not None:
                current = self._remote_by_id(head, "check", state.github_id)
            else:
                # Use the listing to discover an ID, then read it directly for status.
                listed = self._remote_object(head, "check")
                if listed is None:
                    return False
                state.github_id = listed["id"]
                self._save_check_state(head, state)
                current = self._remote_by_id(head, "check", state.github_id)
            if current is None:
                return False
            if current["status"] == "completed":
                self._confirm_completion(head, state)
                return True
            if not should_update(current, payload):
                return True
            path = self._object_path(head, "check", current["id"])
            response = self._writer.patch(
                path,
                payload,
                before_send=record_progress if progress else None,
                retry_interval=PROGRESS_INTERVAL if progress else 0,
            )
            if response.get("id") != current["id"] or not self._matches(
                head, "check", response
            ):
                return False
            if response.get("status") == "completed":
                self._confirm_completion(head, state)
                return True
            return response.get("status") == payload["status"] and all(
                (response.get("output") or {}).get(key) == value
                for key, value in payload["output"].items()
            )

        path = self._dry_directory(head) / "check.jsonl"
        if not path.is_file():
            return False
        history = path.read_text(encoding="utf-8")
        current = json.loads(history.splitlines()[-1])
        if should_update(current, payload):
            if progress:
                record_progress()
            _write_file(path, history + json.dumps(payload) + "\n")
            current = payload
        if current["status"] == "completed":
            self._confirm_completion(head, state)
        return True

    @staticmethod
    def _follows_job(current: Payload, update: Payload) -> bool:
        """AC4: the check follows the job, back to queued too; a running
        check keeps its live progress step."""
        if current["status"] == "completed":
            return False
        if update["status"] == "in_progress" and current["status"] == "in_progress":
            return False
        output = current.get("output") or {}
        return update["status"] != current["status"] or any(
            output.get(key) != value for key, value in update["output"].items()
        )

    def set_check(self, head: PullHead, status: Status, **details: Any) -> None:
        """Show a job's non-final status on its existing check."""
        payload = _check_payload(
            status,
            details.get("position"),
            starts_at=details.get("starts_at"),
            pause=details.get("pause"),
            runaway_factor=self.cfg.spend.runaway_factor,
        )
        with self._locked():
            if self._writes_blocked(head):
                return
            state = self._read_check_state(head, recover_id=True)
            if state.pending_finish or state.pending_comment:
                self._resume_finalization(head, state)
            else:
                self._update_check(head, state, payload, self._follows_job)

    def set_queue_position(self, head: PullHead, n: int) -> None:
        _key(head)
        with self._locked():
            if self._writes_blocked(head):
                return
            state = self._read_check_state(head, recover_id=True)
            if state.pending_finish or state.pending_comment:
                self._resume_finalization(head, state)
            else:
                self._update_check(head, state, _check_queued(n))

    def _flush_progress(
        self, head: PullHead, slot: _Progress, state: _CheckState
    ) -> None:
        if state.completed or slot.latest is None or slot.cancel is not None:
            return
        if self._writes_blocked(head):
            return
        event, title = slot.latest
        if event != state.latest_event:
            slot.latest = None
            return
        remaining = 0.0
        now = self._monotonic()
        if state.last_progress is not None and state.last_progress <= now:
            remaining = PROGRESS_INTERVAL - (now - state.last_progress)
        if remaining > 0:
            slot.cancel = self._call_later(
                remaining, lambda: self._timed_progress(head, slot)
            )
            return
        try:
            confirmed = self._update_check(
                head, state, _check_update("in_progress", title, "Review in progress.")
            )
        except (GitHubError, httpx.HTTPError):
            confirmed = False
        if confirmed:
            slot.latest = None
            state.latest_event = None
            self._save_check_state(head, state)
        else:
            slot.cancel = self._call_later(
                PROGRESS_INTERVAL, lambda: self._timed_progress(head, slot)
            )

    def _timed_progress(self, head: PullHead, slot: _Progress) -> None:
        try:
            with self._locked():
                slot.cancel = None
                self._flush_progress(head, slot, self._read_check_state(head))
        except GitHubError as error:
            log.warning("Check progress update failed (HTTP %d)", error.status)
        except (OSError, httpx.HTTPError):
            log.warning("Check progress update failed")

    def progress(
        self,
        head: PullHead,
        raw_step: str,
        *,
        secrets: Iterable[str],
        diff_text: str,
    ) -> None:
        key = _key(head)
        label = step_label(
            raw_step,
            secrets=secrets,
            diff_text=diff_text,
            allowed_email_domains=self.cfg.guard.allowed_email_domains,
        )
        if label is None:
            return
        with self._locked():
            if self._writes_blocked(head):
                return
            state = self._read_check_state(head, recover_id=True)
            if state.pending_finish or state.pending_comment:
                self._resume_finalization(head, state)
                return
            if state.completed:
                return
            slot = self._progress.setdefault(key, _Progress())
            state.latest_event = uuid4().hex
            slot.latest = (state.latest_event, label)
            self._save_check_state(head, state)
            self._flush_progress(head, slot, state)

    def _resume_finalization(
        self, head: PullHead, state: _CheckState
    ) -> Outcome | None:
        if not (state.pending_finish or state.pending_comment):
            return None
        blocked = self._writes_blocked(head)
        if state.pending_finish is not None and not blocked:
            with suppress(GitHubError, httpx.HTTPError):
                self._update_check(head, state, state.pending_finish)
        comment = state.pending_comment
        if comment is not None and (
            comment["target_changed"]
            or (
                not blocked
                and state.pending_finish is None
                and (state.completed or not comment["requires_completion"])
            )
        ):
            try:
                confirmed = self._write_status(
                    head, comment["body"], reopened=state.reopened
                )
            except (GitHubError, httpx.HTTPError):
                confirmed = False
            if confirmed:
                state.pending_comment = None
                state.comment_final = True
                self._save_check_state(head, state)
        if state.pending_finish or state.pending_comment:
            return Outcome.PENDING
        return None

    @staticmethod
    def _remember_finish(
        state: _CheckState, verdict: Verdict | None, reason: Reasons | None
    ) -> None:
        if not state.completed and state.pending_finish is None:
            title = verdict_title(verdict, reason)
            state.pending_finish = {
                **_check_update("completed", title, title),
                "conclusion": CHECK_CONCLUSIONS[verdict],
            }

    def _finalize(
        self,
        head: PullHead,
        verdict: Verdict | None,
        reason: Reasons | None,
        *,
        status: Status | None = None,
        review_url: str | None = None,
    ) -> Outcome | None:
        if status is not None and status not in FINAL_STATUSES:
            raise ValueError("finalization requires a final status")
        state = self._read_check_state(head, recover_id=True)
        self._remember_finish(state, verdict, reason)
        if status is not None:
            self._remember_final_comment(
                head,
                state,
                status,
                verdict=verdict,
                reason=reason,
                review_url=review_url,
            )
        if slot := self._progress.get(_key(head)):
            self._clear_progress(slot)
        state.latest_event = None
        self._save_check_state(head, state)
        return self._resume_finalization(head, state)

    def finish(
        self, head: PullHead, verdict: Verdict | None, reason: Reasons | None
    ) -> Outcome | None:
        with self._locked():
            return self._recheck_pending(head, self._finalize(head, verdict, reason))

    def finalize(
        self,
        head: PullHead,
        verdict: Verdict | None,
        reason: Reasons | None,
        *,
        status: Status | None = None,
        review_url: str | None = None,
    ) -> Outcome | None:
        """Return PENDING until the final actions are confirmed."""
        with self._locked():
            return self._finalize(
                head, verdict, reason, status=status, review_url=review_url
            )

    @staticmethod
    def _clear_progress(slot: _Progress) -> None:
        if slot.cancel is not None:
            slot.cancel()
            slot.cancel = None
        slot.latest = None

    def cancel_progress(self, head: PullHead) -> None:
        with self._locked():
            if slot := self._progress.pop(_key(head), None):
                state = self._read_check_state(head)
                if slot.latest is not None and slot.latest[0] == state.latest_event:
                    state.latest_event = None
                    self._save_check_state(head, state)
                self._clear_progress(slot)

    def _assert_target(self, head: PullHead, judge: Judge | None = None) -> bool:
        """Raise when the PR is no longer what `head` is reviewed for, else
        return whether it has newer commits. `judge` gives the caller's
        whole judgement (story 8.2 D4, D5: eligible, proven, and whether a
        newer head may follow the reviewed one); what it could not read
        raises GitHubError, and the send is tried again. Without it, the PR
        must be open, on this head and this target branch."""
        path = f"{self._repo(head)}/pulls/{head.number}"
        if judge is not None:
            fresh = judge()
            if fresh.kind == "unreadable":
                raise GitHubError(503, "GET", path, "the PR is not judged")
            if fresh.kind == "closed":
                raise _TargetChanged(Outcome.CLOSED)
            if fresh.kind in ("refused", "no_proof"):
                raise _TargetChanged(Outcome.REFUSED)
            assert fresh.head is not None
            newer = fresh.head.head_sha != head.head_sha
            if fresh.kind == "moved":
                new_sha = fresh.head.head_sha if newer else None
                raise _TargetChanged(Outcome.SUPERSEDED, new_sha)
            return newer
        pr = self._reader.get(path)
        if pr["state"] != "open":
            raise _TargetChanged(Outcome.CLOSED)
        new_sha = pr["head"]["sha"]
        if new_sha != head.head_sha:
            raise _TargetChanged(Outcome.SUPERSEDED, new_sha)
        # A base branch that advanced blocks nothing (story 8.1 D3).
        if pr["base"]["ref"] != head.base:
            raise _TargetChanged(Outcome.SUPERSEDED)
        return False

    def _record_change(self, head: PullHead, change: _TargetChanged) -> Outcome:
        # With a review create in doubt the comment waits: the review may be
        # there, and the reconciliation then says so (story 8.2 D4).
        if change.outcome == Outcome.SUPERSEDED and not self.review_in_doubt(
            *_key(head)
        ):
            state = self._read_check_state(head, recover_id=True)
            if self.has_check(*_key(head)):
                self._remember_finish(state, None, Reason.SUPERSEDED)
            if change.new_sha is None:
                self._remember_final_comment(
                    head, state, Status.BASE_CHANGED, target_changed=True
                )
            else:
                self._remember_final_comment(
                    head,
                    state,
                    Status.SUPERSEDED,
                    target_changed=True,
                    new_sha=change.new_sha,
                )
            self._save_check_state(head, state)
            self._resume_finalization(head, state)
        return change.outcome

    def _target_outcome(
        self, head: PullHead, judge: Judge | None = None
    ) -> Outcome | None:
        try:
            self._assert_target(head, judge)
        except _TargetChanged as change:
            return self._record_change(head, change)
        return None

    def _recheck_pending(
        self, head: PullHead, outcome: Outcome | None, judge: Judge | None = None
    ) -> Outcome | None:
        if outcome == Outcome.PENDING:
            return self._target_outcome(head, judge) or outcome
        return outcome

    def _store_findings(
        self,
        head: PullHead,
        findings: Payload,
        *,
        live: bool,
        held: bool = False,
        decision: Decision | None = None,
        report: Report | None = None,
    ) -> None:
        if live:
            repo, pr, _ = key = _key(head)
            name = self._head_dir(key)
            directory = self._artifact_dir / "findings" / repo / str(pr) / name
        else:
            directory = self._dry_directory(head)
        if held:
            directory /= "held"
        if decision is not None:
            _write_file(
                directory / VERDICT_FILE,
                json.dumps(decision.to_json(), indent=2) + "\n",
            )
        _write_file(directory / "findings.json", json.dumps(findings, indent=2) + "\n")
        if report is not None:  # C11: a live review's files beside it
            for name, data in (
                ("notes.json", report.notes),
                ("e2e.json", report.e2e),
                (STOP, report.stop_record()),
                (BASE, report.base_record()),
            ):
                if data is not None:
                    _write_file(directory / name, json.dumps(data, indent=2) + "\n")
            if not held and report.e2e is not None:
                evidence = {
                    result.id: failed_case_methods(report, result)
                    for result in uncited_failures(report, findings)
                }
                _write_file(directory / UNCITED_CASES, json.dumps(evidence) + "\n")

    def _review_status(self, head: PullHead) -> Outcome | None:
        if not self.may_write(head.repo, head.number):
            if (self._dry_directory(head) / "review.json").is_file():
                return Outcome.ALREADY_PUBLISHED
            return None
        existing = self._reconcile(head, "review")
        if existing.item is not None:
            return Outcome.ALREADY_PUBLISHED
        if existing.pending:
            return Outcome.PENDING
        return None

    def review_status(self, head: PullHead, *, resume: bool = True) -> Outcome | None:
        """Whether this head's review is on GitHub, found by its own commit
        and marker. What became of the PR since (a newer head, a closure)
        never answers for a create in doubt (story 8.2 D4)."""
        with self._locked():
            outcome = self._review_status(head)
            if outcome == Outcome.PENDING:
                return outcome
            if resume:
                state = self._read_check_state(head, recover_id=True)
                if self._resume_finalization(head, state) == Outcome.PENDING:
                    return Outcome.PENDING
            return outcome

    def _guard_hits(
        self,
        findings: Payload,
        diff: Diff,
        secrets: Iterable[str],
        prose: dict[str, str] | None = None,
        published_titles: Collection[str] = (),
        copy: CopyCheck | None = None,
    ) -> bool:
        return guard_hits(
            self.cfg, findings, diff, secrets, prose, published_titles, copy
        )

    def _hold(self, head: PullHead, judge: Judge | None = None) -> Outcome:
        """A held result's end on GitHub: no verdict, and no reason given."""
        finished = self._finalize(head, None, Reason.RESULT_HELD, status=Status.HELD)
        return self._recheck_pending(head, finished, judge) or Outcome.HELD

    def _create_review(
        self,
        head: PullHead,
        render: Callable[[bool, bool], Payload],
        payload: Payload,
        *,
        newer: bool,
        judge: Judge | None,
        archive: Callable[[], None],
        mark_attempt: BeforeSend,
    ) -> Payload:
        """Send `payload`, rendered for `newer`. The target is judged again
        right before every send, a rate-limited one and the fallback without
        inline comments (GitHub's 422) included; when newer commits came or
        went since the rendering, `render(inline, newer)` says so."""
        archived = False

        def before_send() -> None:
            nonlocal archived
            if (now := self._assert_target(head, judge)) != newer:
                raise _NewerCommits(now)
            if not archived:
                archive()
                archived = True
            mark_attempt()

        inline = True
        while True:
            try:
                return self._writer.post(
                    self._remote_path(head, "review"),
                    payload,
                    before_send=before_send,
                )
            except _NewerCommits as change:
                newer = change.newer
            except GitHubError as error:
                if error.status != 422 or not inline:
                    raise
                inline = False
            payload = render(inline, newer)

    def _render(
        self,
        head: PullHead,
        findings: Payload,
        diff: Diff,
        *,
        report: Report | None,
        blockers: Collection[object],
        **kw: Any,
    ) -> Payload:
        """A live review (story 7.6), or the findings alone without one."""
        if report is not None:
            payload = render_live_review(
                report, findings, diff, org=self.cfg.github.org, **kw
            )
        else:
            payload = render_review(findings, diff, blockers=blockers, **kw)
        marker = review_marker(head.head_sha, self._rerun(head), sample=self._sample)
        return _with_review_marker(payload, head.head_sha, marker)

    def publish_review(
        self,
        head: PullHead,
        findings: Payload,
        *,
        secrets: Iterable[str],
        blockers: Collection[object] = (),
        done_by: str | None = None,
        decision: Decision | None = None,
        fan_out: bool = False,
        since: Since | None = None,
        report: Report | None = None,
        diff: Diff | None = None,
        judge: Judge | None = None,
    ) -> Outcome:
        """Publish the review of `findings` with `decision`, the stored
        verdict, when given; `fan_out` when the PR was reviewed area by area
        (story 3.1); `since` the previous review (story 3.3); `report` a
        live result (story 7.6), its prose and generated secrets guarded
        too (D8). `diff`: the reviewed commit's own changes, for the guard
        and the inline comments (story 8.2 D6); without it, the PR's file
        list, read between two checks that this head is the PR's. `judge`:
        the caller's whole judgement, asked again right before every send;
        when it accepts a newer head (D3), the review says so and has no
        inline comments."""
        if judge is not None and diff is None:
            raise ValueError("the PR's file list may be a newer head's")
        key = self._url_key(head)
        if not valid_findings(head, findings):
            return Outcome.INVALID

        with self._locked():
            try:
                newer = self._assert_target(head, judge)
            except _TargetChanged as change:
                return self._record_change(head, change)
            prior = self._review_status(head)
            if prior == Outcome.PENDING and (
                changed := self._target_outcome(head, judge)
            ):
                return changed
            state = self._read_check_state(head, recover_id=True)
            pending_finalization = (
                self._resume_finalization(head, state)
                if prior != Outcome.PENDING
                else None
            )
            previous = pending_finalization or prior
            live = self.may_write(head.repo, head.number)
            directory = self._dry_directory(head)
            if diff is None:
                path = f"{self._repo(head)}/pulls/{head.number}/files"
                diff = Diff.from_files(self._reader.paginate(path))
            archive = (
                self.published_findings(head.repo, head.number, since.head_sha)
                if since is not None
                and (since.full_reason is None or findings.get("previous"))
                else None
            )
            titles = (
                {item["title"] for item in archive["findings"]} if archive else set()
            )
            prose = None
            copy = None
            held = False
            if report is not None:
                prose = report.prose()
                copy = CopyCheck(self.cfg, report.collected.parent, head)
                if report.secrets is None:  # gate A1: fail closed
                    log.error("generated secrets unreadable: result held")
                    held = True
                else:
                    secrets = (*secrets, *report.secrets)
            held = held or self._guard_hits(
                findings, diff, secrets, prose, titles, copy
            )
            if held:
                self._store_findings(
                    head, findings, live=live, held=True, report=report
                )
            if previous == Outcome.PENDING:
                return self._target_outcome(head, judge) or previous
            if previous is not None:
                return previous
            if held:
                return self._hold(head, judge)

            if report is not None and archive is not None and since is not None:
                previous_dir = self._findings_directory_of(
                    _key_of(head.repo, head.number, since.head_sha)
                )
                since = replace(
                    since, cases=compare_cases(previous_dir, archive, report)
                )
            if archive is not None and since is not None:
                threads = self.inline_threads(head.repo, head.number, since.head_sha)
                since = replace(since, threads=threads)

            def render(inline: bool, newer: bool) -> Payload:
                """Every text that may be sent goes through the names check."""
                payload = self._render(
                    head,
                    findings,
                    diff,
                    blockers=blockers,
                    # the PR's diff is no longer this commit's (story 8.2 D3)
                    inline=inline and self._allow_inline and not newer,
                    done_by=done_by,
                    decision=decision,
                    fan_out=fan_out,
                    since=since,
                    report=report,
                    newer=newer,
                )
                if copy is not None and copy.holds(rendered_texts(payload)):
                    raise _Held
                return payload

            def hold() -> Outcome:
                self._store_findings(
                    head, findings, live=live, held=True, report=report
                )
                return self._hold(head, judge)

            def archive_findings() -> None:
                self._store_findings(
                    head, findings, live=live, decision=decision, report=report
                )

            try:
                payload = render(True, newer)
                if not live and (now := self._assert_target(head, judge)) != newer:
                    payload = render(True, now)
            except _TargetChanged as change:
                return self._record_change(head, change)
            except _Held:
                return hold()
            if not live:
                archive_findings()
                _write_file(directory / "review.md", payload["body"])
                _write_file(
                    directory / "review.json", json.dumps(payload, indent=2) + "\n"
                )
                return Outcome.PUBLISHED

            def create(mark_attempt: BeforeSend) -> Payload:
                return self._create_review(
                    head,
                    render,
                    payload,
                    newer=newer,
                    judge=judge,
                    archive=archive_findings,
                    mark_attempt=mark_attempt,
                )

            try:
                review, created = self._ensure(head, "review", create)
            except _TargetChanged as change:
                return self._record_change(head, change)
            except _Held:
                # GitHub refused each create, or none was sent: there is no
                # review to look for
                self._state.discard_pending_post(
                    *_key(head), "review", rerun=self._rerun(head)
                )
                return hold()
            if review is None:
                return self._target_outcome(head, judge) or Outcome.PENDING
            if not created:
                return Outcome.ALREADY_PUBLISHED
            if url := review.get("html_url"):
                self._review_urls[key] = url
            return Outcome.PUBLISHED

    def review_url(self, head: PullHead) -> str | None:
        return self._review_urls.get(self._url_key(head))
