"""Story 7.9 (FR39): old review directories go, what jobs need stays.

The launcher writes each review under `state_dir/reviews/`; FR39 keeps a
review for `retention_days`. A sweep deletes the direct subdirectories of
that folder older than `retention_days` that no unfinished job needs.
Only those direct subdirectories are candidates: files and symbolic links
are never followed or deleted, and nothing outside the folder can be.
"""

from __future__ import annotations

import logging
import os
import shutil
import sqlite3
import time
from pathlib import Path

log = logging.getLogger(__name__)

DAY_SECONDS = 86_400.0

# The job states that end a job: after them its review directory is needed
# by no one (FR39 keeps it for `retention_days` and then deletes it).
ENDED_STATES = ("done", "superseded", "cancelled", "failed")


def age_days(path: Path, now: float) -> float:
    """Days since the newest mtime among `path` and its direct entries
    (os.lstat, never following a link)."""
    newest = os.lstat(path).st_mtime
    with os.scandir(path) as entries:
        for entry in entries:
            newest = max(newest, entry.stat(follow_symlinks=False).st_mtime)
    return (now - newest) / DAY_SECONDS


def expired(
    reviews: Path, keep: set[Path], retention_days: int, now: float
) -> list[Path]:
    """The direct subdirectories of `reviews` (not links) older than
    `retention_days` and not in `keep` (resolved paths), sorted by name."""
    if not reviews.is_dir():
        return []
    found: list[Path] = []
    for entry in os.scandir(reviews):
        if not entry.is_dir(follow_symlinks=False):
            continue  # a file or a link is never a candidate
        path = Path(entry.path)
        if path.resolve() in keep:
            continue
        try:
            old = age_days(path, now) > retention_days
        except OSError:
            continue  # unreadable now: the next sweep asks again
        if old:
            found.append(path)
    return sorted(found, key=lambda p: p.name)


def sweep(
    reviews: Path,
    keep: set[Path],
    retention_days: int,
    now: float | None = None,
) -> list[Path]:
    """Delete `expired(...)` with shutil.rmtree, each in its own
    try/except OSError (a failure is logged by name and skipped); return
    the deleted paths. `now` defaults to time.time()."""
    if now is None:
        now = time.time()
    deleted: list[Path] = []
    for path in expired(reviews, keep, retention_days, now):
        try:
            shutil.rmtree(path)
        except OSError as error:
            log.warning(
                "retention: %s not deleted (%s)", path.name, type(error).__name__
            )
            continue
        deleted.append(path)
    return deleted


def keep_dirs(db: sqlite3.Connection) -> set[Path]:
    """Resolved `jobs.review_dir` of every job whose state is not
    'done', 'superseded', 'cancelled' or 'failed'."""
    rows = db.execute(
        "SELECT review_dir FROM jobs WHERE state NOT IN (?, ?, ?, ?)",
        ENDED_STATES,
    ).fetchall()
    return {Path(row[0]).resolve() for row in rows if row[0]}
