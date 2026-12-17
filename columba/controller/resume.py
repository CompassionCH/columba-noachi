"""Resuming an interrupted review (story 3.2).

A review whose controller stopped after it had spent is PAUSED
(`queue.recover`, "interrupted after spending"). The scheduler claims it
again like any job, within the money it was already given: same review id,
same `budget_usd` ceiling, a fresh proxy credential for the same ledger
account (`TokenStore.rotate`). A review stopped by its money latch is never
resumed (D1).

Where it resumes from is read here, from the review directory of its last
launch (`jobs.review_dir`), and only when that directory was laid out for
the job's review base and head (D4, story 8.1 D2):

- `live` (story 7.5 D7): a live session's directory: its collected result
  is published, or its session resumed in a next attempt, or its last
  checkpoint published as unfinished;
- `start`: the review again, in a new directory (D5.3).
"""

from __future__ import annotations

import json
import re
import sqlite3
from dataclasses import dataclass
from decimal import ROUND_CEILING, Decimal
from pathlib import Path
from typing import Any

from columba.config import Config
from columba.controller import launcher, report
from columba.controller.jobs import Job
from columba.controller.ledger import (
    MICRO,
    final_reserve_usd,
    held_usd,
    usd,
    worst_case_usd,
)

# How a claim resumes (`jobs.resume_from`).
PUBLISH, SESSION, START = "publish", "session", "start"
# Where the checkpoint is.
LIVE = "live"  # story 7.5: a live session's review directory
# Controller reasons (never model text).
BUDGET_USED = "budget_used"
RESUME_LIMIT = "resume_limit"

# One worst-case call (design §5), as the proxy reserves it before it
# forwards a call: a request of this size at the 1-hour cache-write price
# plus Claude Code's 128k output tokens, at the review's model. A remainder
# below it would be refused on its first call and latch the review.
CALL_BODY_BYTES = 200_000
CALL_MAX_TOKENS = 128_000

_SESSION_ID = re.compile(r"[A-Za-z0-9_-]{1,100}")


@dataclass(frozen=True)
class Checkpoint:
    kind: str  # live | start
    # With `live` (story 7.5 D7): the run was collected (`collected/` holds
    # its result: publish it), the session's transcript is on disk (it can
    # resume), the newest attempt has a checkpoint (it can publish as
    # unfinished, stop `interrupted`).
    collected: bool = False
    session: bool = False
    checkpoint: bool = False


START_OVER = Checkpoint(START)


def valid_session_id(value: Any) -> str | None:
    """A session id the runner reported, if it has a session id's shape."""
    return value if isinstance(value, str) and _SESSION_ID.fullmatch(value) else None


def review_root(job: Job, cfg: Config) -> Path | None:
    """The job's recorded review directory, if it is one of Columba's."""
    if not job.review_dir:
        return None
    reviews = (cfg.state_dir.resolve() / "reviews").resolve()
    root = Path(job.review_dir)
    if root.is_symlink() or not root.is_dir() or root.resolve().parent != reviews:
        return None
    return root.resolve()


def recorded_job(root: Path) -> dict[str, Any] | None:
    """`job.json` of the last launch (controller-written, never mounted
    writable)."""
    try:
        data = json.loads((root / "job.json").read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError):
        return None
    return data if isinstance(data, dict) else None


def checkpoint(job: Job, cfg: Config) -> Checkpoint:
    """Where the interrupted review of `job` resumes from (D4, D5). A
    directory that cannot be read is no checkpoint."""
    try:
        return _checkpoint(job, cfg)
    except OSError:
        return START_OVER


def _checkpoint(job: Job, cfg: Config) -> Checkpoint:
    root = review_root(job, cfg)
    recorded = recorded_job(root) if root is not None else None
    if (
        root is None
        or recorded is None
        or recorded.get("review_id") != job.review_id
        # the base its first attempt ran on, whatever the branch became
        or recorded.get("base_sha") != job.review_base
        or recorded.get("head_sha") != job.head_sha
    ):
        return START_OVER  # no checkpoint, or one for another base or head
    if "attempt" in recorded:
        return _live(job, cfg, root, recorded)
    return START_OVER  # not a live session's directory


def _live(job: Job, cfg: Config, root: Path, recorded: dict[str, Any]) -> Checkpoint:
    """Story 7.5 D7: where a live session's review stands."""
    from columba import session as names

    attempt = recorded.get("attempt")
    if not isinstance(attempt, int) or isinstance(attempt, bool) or attempt < 1:
        return START_OVER
    session = valid_session_id(job.session_id)
    return Checkpoint(
        LIVE,
        collected=_regular(root / "collected" / names.NOTES) and not _stopped(root),
        session=session is not None and transcript(root, session) is not None,
        # gate 7.5 A3: what collection would take, live files included
        checkpoint=launcher.live_checkpoint(cfg, root, job.review_id) is not None,
    )


def _stopped(root: Path) -> bool:
    """Story 9.1 D4: whether Columba itself stopped the run that was
    collected (the PR became a draft, its head was replaced) before its final
    turn. Such a review comes back to go on, not to publish what it had; one
    in its final turn has had its time or its money (ADR 0011)."""
    try:
        data = json.loads((root / "collected" / report.STOP).read_text("utf-8"))
    except (OSError, ValueError, RecursionError):
        return False
    return (
        isinstance(data, dict)
        and data.get("stop") == "stopped"
        and data.get("wrap_up") is None
    )


def transcript(root: Path, session_id: str) -> Path | None:
    """The session's transcript under the review's CLAUDE_CONFIG_DIR."""
    projects = root / "session" / "claude" / "projects"
    if valid_session_id(session_id) is None or not projects.is_dir():
        return None
    for path in projects.glob(f"*/{session_id}.jsonl"):
        if _regular(path):
            return path
    return None


def _regular(path: Path) -> bool:
    return path.is_file() and not path.is_symlink()


def one_call_usd(cfg: Config) -> Decimal:
    """The least a resume needs left: one worst-case call (D2)."""
    if not cfg.prices.models:
        return Decimal(0)
    return worst_case_usd(
        cfg.review.model,
        body_bytes=CALL_BODY_BYTES,
        max_tokens=CALL_MAX_TOKENS,
        web_search_uses=0,
        prices=cfg.prices,
    ).quantize(MICRO, rounding=ROUND_CEILING)


def live_resume_usd(db: sqlite3.Connection, cfg: Config, job: Job) -> Decimal:
    """D7: what a live session needs left to resume: one worst-case call
    plus its final reserve."""
    if job.review_id is None or not cfg.prices.models:
        return one_call_usd(cfg)
    return one_call_usd(cfg) + final_reserve_usd(
        db, job.review_id, cfg.review, cfg.prices
    )


def remainder_usd(db: sqlite3.Connection, job: Job) -> Decimal:
    """The unspent part of the review's ceiling: its budget minus what its
    calls hold (settled, incomplete, and reservations in flight)."""
    if job.review_id is None or job.budget_usd is None:
        return Decimal(0)
    return usd(job.budget_usd) - held_usd(db, job.review_id)
