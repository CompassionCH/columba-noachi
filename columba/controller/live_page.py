"""The thread that keeps the page of a running review on its check (story
9.4): it gathers the facts of one claim, `steps.page` words them, and the
publisher sends them.

It runs beside the review from the claim's start to its end. The worker only
hands it what it learns (`say`, `follow`), so neither a slow GitHub nor a busy
database ever holds back the supervision or the publication; a round that
fails is logged and the next one shows a newer page. It reads the state on a
connection of its own, for a moment, and never writes it. What the container
wrote is read like its other result files, and only as phase names, times,
counts and the gate's state.
"""

from __future__ import annotations

import json
import logging
import sqlite3
import threading
import time
from collections import Counter
from collections.abc import Callable
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from columba import checkpoint as cp
from columba import phases, session
from columba.config import Config
from columba.controller import launcher, resume, steps
from columba.controller.eligibility import PullHead
from columba.controller.github import GitHubError
from columba.controller.jobs import Job
from columba.controller.state import STOP_READ_TIMEOUT_SECONDS

log = logging.getLogger(__name__)

# How soon a new step is shown: at most one update each time, however fast the
# container's files change, stays far below GitHub's limits.
LOOK_SECONDS = 15.0
EVERY_SECONDS = 60.0  # how often the times move on, and the wait after a failure
CLOSE_SECONDS = 2.0  # how long the end of the claim waits for the thread
RECENT_REVIEWS, ENOUGH_REVIEWS = 10, 5
# A step's isolation after its own time limit.
STEP_MARGIN = timedelta(minutes=5)

Show = Callable[[PullHead, str, str], None]


class LivePage:
    """One claim's page; `with` it, the thread runs."""

    def __init__(
        self,
        cfg: Config,
        claim: Job,
        head: PullHead,
        show: Show,
        *,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
        clock: Callable[[], float] = time.monotonic,
    ):
        assert claim.review_id is not None and claim.started_at is not None
        self.cfg, self.claim, self.head = cfg, claim, head
        self.review_id = claim.review_id
        self.started = datetime.fromisoformat(claim.started_at)
        self._show = show
        self._now, self._clock = now, clock
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._main, name="page", daemon=True)
        self._labels: list[tuple[datetime, str]] = []
        self._root: Path | None = None
        self._gate: datetime | None = None
        self._tests: tuple[object, dict[str, int]] = (None, {})
        self._usual: tuple[float, float] | None = None
        self._usual_read = False
        self._shown: object = None  # the news of the page on the check
        self._due = 0.0

    # --- the worker's side: it never waits -----------------------------------------

    def say(self, label: str) -> None:
        """A label of `launcher.progress_label`, as the agent reports it."""
        self._labels.append((self._now(), label))

    def follow(self, root: Path) -> None:
        """The review's directory, once this launch has laid it out."""
        self._root = root

    def __enter__(self) -> LivePage:
        self._thread.start()
        return self

    def __exit__(self, *exc: object) -> None:
        self._stop.set()
        self._thread.join(CLOSE_SECONDS)

    # --- the thread ----------------------------------------------------------------

    def _main(self) -> None:
        wait = 0.0
        while not self._stop.wait(wait):
            wait = LOOK_SECONDS
            try:
                self.round()
            except Exception as error:  # noqa: BLE001 - the review goes on
                wait = EVERY_SECONDS
                code = f" {error.status}" if isinstance(error, GitHubError) else ""
                log.warning(
                    "review %s: the check's page was not updated (%s%s)",
                    self.review_id,
                    type(error).__name__,
                    code,
                )

    def round(self) -> None:
        """Show the page when its step changed, or every EVERY_SECONDS."""
        page = steps.page(self.facts(), self._now())
        if page.news == self._shown and self._clock() < self._due:
            return
        self._show(self.head, page.title, page.summary)
        self._shown, self._due = page.news, self._clock() + EVERY_SECONDS

    # --- the facts -----------------------------------------------------------------

    def facts(self) -> steps.Facts:
        e2e = self.cfg.e2e
        limits = (
            e2e.catch_up_timeout_minutes,
            e2e.upgrade_timeout_minutes,
            e2e.install_timeout_minutes,
        )
        return steps.Facts(
            started=self.started,
            labels=tuple(self._labels),
            attempt=self.claim.resumes + 1,
            longest_step=timedelta(minutes=max(limits)) + STEP_MARGIN,
            **self._recorded(),
            **self._written(),
        )

    def _recorded(self) -> dict[str, Any]:
        """What the state says: the controller's phases, the last model call,
        how long recent reviews took."""
        uri = self.cfg.db_path.absolute().as_uri() + "?mode=ro"
        with closing(
            sqlite3.connect(uri, uri=True, timeout=STOP_READ_TIMEOUT_SECONDS)
        ) as db:
            rows = db.execute(
                "SELECT phase, started_at, finished_at FROM phases"
                " WHERE review_id = ? ORDER BY id",
                (self.review_id,),
            ).fetchall()
            calls = db.execute(
                "SELECT max(started_at), max(finished_at) FROM calls"
                " WHERE review_id = ?",
                (self.review_id,),
            ).fetchone()
            if not self._usual_read:
                self._usual = usual(db, self.claim.repo)
                self._usual_read = True
        found = [
            steps.Span.of(phases.Event(*row))
            for row in rows
            if row[0] in phases.CONTROLLER_PHASES
        ]
        if self.claim.resume_from == resume.PUBLISH:  # nothing runs before it
            found.append(steps.Span("publish", self.started))
        return {
            "phases": [span for span in found if span.start >= self.started],
            "last_call": max(
                (datetime.fromisoformat(when) for when in calls if when), default=None
            ),
            "usual": self._usual,
        }

    def _written(self) -> dict[str, Any]:
        """What the review's directory says. Only env.json is the
        controller's; the rest is the container's."""
        if self._root is None:
            return {}
        dirs = launcher.live_dirs(
            launcher.ReviewDirs(self.review_id, self._root, self.head, self.cfg)
        )
        facts: dict[str, Any] = {
            "steps": [
                steps.Span.of(event) for event in launcher.container_events(dirs.out)[0]
            ],
            "gate": self._gate_opened(dirs.out),
            "tests": self._tests_run(dirs.out),
        }
        env = launcher.env_data(dirs)
        if env is not None and env["attempt"] == dirs.attempt:
            facts["e2e"] = env.get("e2e", "runs") == "runs"
            facts["modules"] = frozenset(
                module
                for module, entry in env["changed_modules"].items()
                if entry["repo"] == self.claim.repo and session.MODULE.fullmatch(module)
            )
        return facts

    def _gate_opened(self, out: Path) -> datetime | None:
        """When the static gate opened: the time of the first checkpoint seen
        that opens it."""
        if self._gate is None and (path := session.current_checkpoint(out)):
            raw, _ = cp.read_bytes(path, session.CHECKPOINT_META, cp.MAX_BYTES)
            try:
                meta = json.loads(raw or b"{}")
                if meta["kind"] in ("static", "full"):
                    self._gate = now = self._now()
                    taken = datetime.fromisoformat(meta["taken_at"])
                    self._gate = min(now, taken)
            except (ValueError, KeyError, TypeError, RecursionError):
                pass  # not written yet, or not the watcher's
        return self._gate

    def _tests_run(self, out: Path) -> dict[str, int]:
        """The tests recorded so far, skipped ones left out, per module. Read
        again only when the file has changed."""
        try:
            info = (out / session.TESTS).lstat()
        except OSError:
            return {}
        version = (out, info.st_size, info.st_mtime_ns)
        if self._tests[0] != version:
            raw, _ = cp.read_bytes(out, session.TESTS, cp.JSONL_MAX_BYTES)
            self._tests = (version, dict(count_tests(raw or b"")))
        return self._tests[1]


def count_tests(raw: bytes) -> Counter[str]:
    found: Counter[str] = Counter()
    for line in raw.splitlines():
        try:
            record = json.loads(line)
        except (ValueError, RecursionError):
            continue
        if (
            isinstance(record, dict)
            and record.get("record") == "method"
            and isinstance(record.get("method"), str)
            and isinstance(record.get("module"), str)
            and record.get("outcome") != "skipped"
        ):
            found[record["module"]] += 1
    return found


def usual(db: sqlite3.Connection, repo: str) -> tuple[float, float] | None:
    """How long the repository's last published reviews took from their claim
    to their end, in seconds, without the fastest and the slowest. A resumed
    one is left out: its claim is only its last attempt's."""
    rows = db.execute(
        "SELECT j.started_at, j.finished_at FROM jobs j JOIN posts p"
        " ON p.repo = j.repo AND p.pr = j.pr AND p.head_sha = j.head_sha"
        " AND p.rerun = j.reruns AND p.kind = 'review' AND p.state = 'done'"
        " WHERE j.repo = ? AND j.state = 'done' AND j.resumes = 0"
        " AND j.started_at IS NOT NULL AND j.finished_at IS NOT NULL"
        " ORDER BY j.finished_at DESC LIMIT ?",
        (repo, RECENT_REVIEWS),
    ).fetchall()
    if len(rows) < ENOUGH_REVIEWS:
        return None
    times = sorted(
        (datetime.fromisoformat(end) - datetime.fromisoformat(start)).total_seconds()
        for start, end in rows
    )
    return times[1], times[-2]
