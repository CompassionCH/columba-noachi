"""Publish one set of controller-owned GitHub objects per pull request head."""

from __future__ import annotations

import fcntl
import json
import logging
import re
import time
from collections.abc import Callable, Collection, Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from functools import cached_property, partial
from pathlib import Path
from tempfile import NamedTemporaryFile
from threading import Timer
from typing import Any, Literal

import httpx

from columba.config import Config, GuardConfig
from columba.controller.diff import Diff
from columba.controller.eligibility import PullHead
from columba.controller.github import GitHubApp, GitHubError, Role
from columba.controller.guard import scan
from columba.controller.render import (
    SHA,
    Reason,
    Status,
    Verdict,
    render_review,
    review_marker,
    started_body,
    started_is_final,
    started_marker,
    verdict_title,
)
from columba.controller.sanitize import plain_text, sanitize
from columba.controller.state import State
from columba.schemas import SchemaError, validate_findings

log = logging.getLogger(__name__)

CHECK_NAME = "Columba review"
PENDING_WINDOW = timedelta(minutes=10)
PROGRESS_INTERVAL = 10.0
REPO_NAME = re.compile(r"[A-Za-z0-9_.-]+")
Kind = Literal["started", "check", "review"]
HeadKey = tuple[str, int, str]
Payload = dict[str, Any]
CallLater = Callable[[float, Callable[[], None]], Callable[[], None]]


class Outcome(StrEnum):
    PUBLISHED = "published"
    ALREADY_PUBLISHED = "already_published"
    PENDING = "pending"
    INVALID = "invalid"
    CLOSED = "closed"
    SUPERSEDED = "superseded"
    HELD = "held"


class _TargetChanged(Exception):
    def __init__(self, outcome: Outcome, new_sha: str | None = None):
        self.outcome = outcome
        self.new_sha = new_sha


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
        not (char.isalpha() or char.isdigit() or char in " -:,.()/") for char in label
    ):
        return None
    if sanitize(label) != label or scan(
        {"step": label},
        diff_text=diff_text,
        secrets=secrets,
        allowed_email_domains=allowed_email_domains,
    ):
        return None
    return label


def _now() -> datetime:
    return datetime.now(UTC)


def _call_later(delay: float, callback: Callable[[], None]) -> Callable[[], None]:
    timer = Timer(delay, callback)
    timer.daemon = True
    timer.start()
    return timer.cancel


def _key(head: PullHead) -> HeadKey:
    if (
        not REPO_NAME.fullmatch(head.repo)
        or head.repo in {".", ".."}
        or type(head.number) is not int
        or head.number < 1
        or not SHA.fullmatch(head.head_sha)
    ):
        raise ValueError("invalid publication head")
    return (head.repo, head.number, head.head_sha)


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


def _check_queued(position: int) -> Payload:
    if type(position) is not int or position < 1:
        raise ValueError("queue position must be a positive integer")
    return _check_update("queued", "Queued", f"Position {position} in the queue.")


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
    last_sent: float | None = None
    latest: str | None = None
    cancel: Callable[[], None] | None = None
    finished: bool = False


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
    ):
        self.cfg = cfg
        self._app = app
        self._reader = app.client(Role.READER)
        self._writer = app.client(Role.PUBLISHER)
        self._state = state
        self._now = now
        self._monotonic = monotonic
        self._call_later = call_later
        self._allow_inline = allow_inline
        self._progress: dict[HeadKey, _Progress] = {}
        self._own_writes: dict[tuple[HeadKey, Kind], Payload] = {}
        self._review_urls: dict[HeadKey, str] = {}

    def may_write(self, repo: str, pr: int) -> bool:
        return self.cfg.mode == "live" and any(
            watched.name == repo and pr in watched.live_prs
            for watched in self.cfg.repos
        )

    @contextmanager
    def _locked(self) -> Iterator[None]:
        self.cfg.state_dir.mkdir(parents=True, exist_ok=True)
        with (self.cfg.state_dir / "publisher.lock").open("a") as lock:
            # Each thread/process opens its own descriptor. Closing releases the lock.
            fcntl.flock(lock, fcntl.LOCK_EX)
            yield

    def _dry_directory(self, head: PullHead) -> Path:
        repo, pr, sha = _key(head)
        return self.cfg.state_dir / "dry-run" / repo / str(pr) / sha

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

    @staticmethod
    def _external_id(head: PullHead) -> str:
        return f"{head.repo}#{head.number}@{head.head_sha}"

    @cached_property
    def _identity(self) -> tuple[int, str]:
        info = self._app.app_info()
        return info["id"], f"{info['slug']}[bot]"

    def _remote_object(self, head: PullHead, kind: Kind) -> Payload | None:
        app_id, login = self._identity
        if kind == "check":
            checks = self._writer.paginate(
                f"{self._repo(head)}/commits/{head.head_sha}/check-runs",
                {"check_name": CHECK_NAME, "app_id": app_id, "filter": "all"},
                key="check_runs",
            )
            return next(
                (
                    item
                    for item in checks
                    if item.get("name") == CHECK_NAME
                    and (item.get("app") or {}).get("id") == app_id
                    and item.get("external_id") == self._external_id(head)
                ),
                None,
            )

        marker = (
            started_marker(head.head_sha)
            if kind == "started"
            else review_marker(head.head_sha)
        )
        for item in self._reader.paginate(self._remote_path(head, kind)):
            user = item.get("user") or {}
            if (
                user.get("type") == "Bot"
                and user.get("login") == login
                and (item.get("body") or "").endswith(marker)
                and (
                    kind == "started"
                    or (
                        item.get("commit_id") == head.head_sha
                        and item.get("state") == "COMMENTED"
                    )
                )
            ):
                return item
        return None

    def _ensure(
        self,
        head: PullHead,
        kind: Kind,
        create: Callable[[], Payload],
    ) -> tuple[Payload | None, bool]:
        """Reconcile a possible remote create under the publisher lock."""
        key = _key(head)
        row = self._state.get_post(*key, kind)
        if row is None:
            self._state.save_post(*key, kind, None, self._now())

        existing = self._remote_object(head, kind)
        if existing is not None:
            self._state.save_post(*key, kind, existing["id"], self._now())
            return existing, False

        if row is not None:
            if row["state"] == "done":
                return {"id": row["github_id"]}, False
            if (
                self._now() - datetime.fromisoformat(row["updated_at"])
                <= PENDING_WINDOW
            ):
                return None, False
            self._state.save_post(*key, kind, None, self._now())

        item = create()
        self._state.save_post(*key, kind, item["id"], self._now())
        if kind != "review":
            self._own_writes[(key, kind)] = item
        return item, True

    def start(self, head: PullHead, position: int) -> Outcome | None:
        key = _key(head)
        body = started_body(
            head.head_sha,
            Status.QUEUED,
            gate_ratio=self.cfg.spend.gate_ratio,
            position=position,
        )
        payload = {
            "name": CHECK_NAME,
            "head_sha": head.head_sha,
            "external_id": self._external_id(head),
            "started_at": self._now().isoformat(),
            **_check_queued(position),
        }
        with self._locked():
            if self.may_write(head.repo, head.number):
                for kind, data in (("started", {"body": body}), ("check", payload)):
                    path = self._remote_path(head, kind)
                    item, _ = self._ensure(
                        head, kind, partial(self._writer.post, path, data)
                    )
                    if item is None:
                        return Outcome.PENDING
            else:
                directory = self._dry_directory(head)
                for path, content in (
                    (directory / "started.md", body),
                    (directory / "check.jsonl", json.dumps(payload) + "\n"),
                ):
                    if not path.exists():
                        _write_file(path, content)
            self._progress.setdefault(key, _Progress())
        return None

    def _write_status(self, head: PullHead, key: HeadKey, body: str) -> None:
        if self.may_write(head.repo, head.number):
            cached = self._own_writes.get((key, "started"))
            if cached and started_is_final(cached["body"]):
                return
            comment = self._remote_object(head, "started") or cached
            if (
                comment is None
                or started_is_final(comment["body"])
                or body == comment["body"]
            ):
                return
            path = f"{self._repo(head)}/issues/comments/{comment['id']}"
            item = self._writer.patch(path, {"body": body})
            self._own_writes[(key, "started")] = item
        else:
            path = self._dry_directory(head) / "started.md"
            if path.is_file():
                current = path.read_text(encoding="utf-8")
                if body != current and not started_is_final(current):
                    _write_file(path, body)

    def _set_status(self, head: PullHead, status: Status, **details: Any) -> None:
        body = started_body(
            head.head_sha, status, gate_ratio=self.cfg.spend.gate_ratio, **details
        )
        self._write_status(head, _key(head), body)

    def set_status(self, head: PullHead, status: Status, **details: Any) -> None:
        with self._locked():
            self._set_status(head, status, **details)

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

    def _update_check(self, head: PullHead, payload: Payload) -> bool:
        if self.may_write(head.repo, head.number):
            key = (_key(head), "check")
            cached = self._own_writes.get(key)
            if cached and cached["status"] == "completed":
                return False
            check = self._remote_object(head, "check") or cached
            if check is None or not self._should_update(check, payload):
                return False
            path = f"{self._remote_path(head, 'check')}/{check['id']}"
            self._own_writes[key] = self._writer.patch(path, payload)
        else:
            path = self._dry_directory(head) / "check.jsonl"
            if not path.is_file():
                return False
            history = path.read_text(encoding="utf-8")
            if not self._should_update(json.loads(history.splitlines()[-1]), payload):
                return False
            _write_file(path, history + json.dumps(payload) + "\n")
        return True

    def set_queue_position(self, head: PullHead, n: int) -> None:
        _key(head)
        with self._locked():
            self._update_check(head, _check_queued(n))

    def _flush_progress(self, head: PullHead, slot: _Progress) -> None:
        if slot.finished or slot.latest is None or slot.cancel is not None:
            return
        remaining = 0.0
        if slot.last_sent is not None:
            remaining = PROGRESS_INTERVAL - (self._monotonic() - slot.last_sent)
        if remaining > 0:
            slot.cancel = self._call_later(
                remaining, lambda: self._timed_progress(head, slot)
            )
            return
        title = slot.latest
        slot.latest = None
        if self._update_check(
            head, _check_update("in_progress", title, "Review in progress.")
        ):
            slot.last_sent = self._monotonic()

    def _timed_progress(self, head: PullHead, slot: _Progress) -> None:
        try:
            with self._locked():
                slot.cancel = None
                self._flush_progress(head, slot)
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
            slot = self._progress.setdefault(key, _Progress())
            if not slot.finished:
                slot.latest = label
                self._flush_progress(head, slot)

    def _finish(
        self, head: PullHead, verdict: Verdict | None, reason: Reason | None
    ) -> None:
        slot = self._progress.setdefault(_key(head), _Progress())
        title = verdict_title(verdict, reason)
        conclusion = {
            Verdict.NO_BLOCKING_ISSUES: "success",
            Verdict.CHANGES_REQUESTED: "failure",
            None: "neutral",
        }[verdict]
        self._clear_progress(slot)
        self._update_check(
            head, {**_check_update("completed", title, title), "conclusion": conclusion}
        )
        slot.finished = True

    def finish(
        self, head: PullHead, verdict: Verdict | None, reason: Reason | None
    ) -> None:
        with self._locked():
            self._finish(head, verdict, reason)

    @staticmethod
    def _clear_progress(slot: _Progress) -> None:
        if slot.cancel is not None:
            slot.cancel()
            slot.cancel = None
        slot.latest = None

    def cancel_progress(self, head: PullHead) -> None:
        with self._locked():
            if slot := self._progress.get(_key(head)):
                self._clear_progress(slot)

    def _assert_target(self, head: PullHead) -> None:
        pr = self._reader.get(f"{self._repo(head)}/pulls/{head.number}")
        if pr["state"] != "open":
            raise _TargetChanged(Outcome.CLOSED)
        new_sha = pr["head"]["sha"]
        if new_sha != head.head_sha:
            raise _TargetChanged(Outcome.SUPERSEDED, new_sha)
        if pr["base"]["sha"] != head.base_sha:
            raise _TargetChanged(Outcome.SUPERSEDED)

    def _record_change(self, head: PullHead, change: _TargetChanged) -> Outcome:
        if change.outcome == Outcome.SUPERSEDED:
            if change.new_sha is None:
                self._set_status(head, Status.BASE_CHANGED)
            else:
                self._set_status(head, Status.SUPERSEDED, new_sha=change.new_sha)
        return change.outcome

    def _target_outcome(self, head: PullHead) -> Outcome | None:
        try:
            self._assert_target(head)
        except _TargetChanged as change:
            return self._record_change(head, change)
        return None

    def _store_findings(self, head: PullHead, findings: Payload, *, live: bool) -> None:
        if live:
            repo, pr, sha = _key(head)
            directory = self.cfg.state_dir / "findings" / repo / str(pr) / sha
        else:
            directory = self._dry_directory(head)
        _write_file(directory / "findings.json", json.dumps(findings, indent=2) + "\n")

    def _guard_hits(
        self, findings: Payload, diff: Diff, secrets: Iterable[str]
    ) -> bool:
        fields = dict(_model_fields(findings))
        fields.pop("head_sha", None)
        normalized = {}
        for path, raw in fields.items():
            value = plain_text(raw)
            if value != raw:
                normalized[path] = value
        secret_values = tuple(secrets)
        return any(
            scan(
                values,
                diff_text=diff.text,
                secrets=secret_values,
                allowed_email_domains=self.cfg.guard.allowed_email_domains,
            )
            for values in (fields, normalized)
        )

    def _create_review(
        self,
        head: PullHead,
        *,
        findings: Payload,
        diff: Diff,
        blockers: Collection[object],
        payload: Payload,
    ) -> Payload:
        post = partial(
            self._writer.post,
            self._remote_path(head, "review"),
            before_send=partial(self._assert_target, head),
        )

        try:
            return post(payload)
        except GitHubError as error:
            if error.status != 422:
                raise
        return post(render_review(findings, diff, blockers=blockers, inline=False))

    def publish_review(
        self,
        head: PullHead,
        findings: Payload,
        *,
        secrets: Iterable[str],
        blockers: Collection[object] = (),
    ) -> Outcome:
        key = _key(head)
        try:
            validate_findings(findings)
        except SchemaError:
            log.warning("Invalid findings schema")
            return Outcome.INVALID
        if findings["head_sha"] != head.head_sha:
            log.warning("Findings do not match field head_sha")
            return Outcome.INVALID

        with self._locked():
            if outcome := self._target_outcome(head):
                return outcome
            live = self.may_write(head.repo, head.number)
            directory = self._dry_directory(head)
            if not live and (directory / "review.json").is_file():
                return Outcome.ALREADY_PUBLISHED
            diff = Diff.from_files(
                self._reader.paginate(f"{self._repo(head)}/pulls/{head.number}/files")
            )
            if self._guard_hits(findings, diff, secrets):
                self._store_findings(head, findings, live=live)
                self._set_status(head, Status.HELD)
                self._finish(head, None, Reason.RESULT_HELD)
                return Outcome.HELD

            payload = render_review(
                findings, diff, blockers=blockers, inline=self._allow_inline
            )
            if not live:
                if outcome := self._target_outcome(head):
                    return outcome
                self._store_findings(head, findings, live=False)
                _write_file(directory / "review.md", payload["body"])
                _write_file(
                    directory / "review.json", json.dumps(payload, indent=2) + "\n"
                )
                return Outcome.PUBLISHED

            def create() -> Payload:
                self._store_findings(head, findings, live=True)
                return self._create_review(
                    head,
                    findings=findings,
                    diff=diff,
                    blockers=blockers,
                    payload=payload,
                )

            try:
                review, created = self._ensure(head, "review", create)
            except _TargetChanged as change:
                self._state.discard_pending_post(*key, "review")
                return self._record_change(head, change)
            if review is None:
                return Outcome.PENDING
            if not created:
                return Outcome.ALREADY_PUBLISHED
            if url := review.get("html_url"):
                self._review_urls[key] = url
            return Outcome.PUBLISHED

    def review_url(self, head: PullHead) -> str | None:
        return self._review_urls.get(_key(head))
