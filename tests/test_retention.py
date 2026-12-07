"""Story 7.9 (FR39): the retention sweep, on tmp_path with a fixed clock.

No Docker, no network, no database file: `os.utime` sets the ages and
every call passes the same fixed `now`."""

from __future__ import annotations

import os
import shutil
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from columba.controller import retention
from columba.controller.loop import Controller
from columba.controller.state import State

DAY = 86_400.0
NOW = datetime(2026, 1, 15, 12, tzinfo=UTC).timestamp()


def aged(path: Path, days: float) -> Path:
    """`path` with the mtime of `days` days before NOW (links untouched)."""
    old = NOW - days * DAY
    os.utime(path, (old, old), follow_symlinks=False)
    return path


def make_dir(reviews: Path, name: str, days: float) -> Path:
    d = reviews / name
    d.mkdir(parents=True)
    return aged(d, days)


# --- age_days and expired --------------------------------------------------------


def test_age_uses_the_newest_direct_entry(tmp_path):
    d = tmp_path / "d"
    d.mkdir()
    f = d / "f"
    f.write_text("x")
    aged(f, 10)
    aged(d, 400)  # the directory itself stays 400 days old
    assert retention.age_days(d, NOW) == pytest.approx(10.0, abs=0.01)


def test_expired_lists_only_old_directories_sorted(tmp_path):
    reviews = tmp_path / "reviews"
    old_a = make_dir(reviews, "a-old", 400)
    old_b = make_dir(reviews, "b-old", 366)
    make_dir(reviews, "c-new", 10)
    assert retention.expired(reviews, set(), 365, NOW) == [old_a, old_b]


def test_kept_directories_are_never_expired(tmp_path):
    reviews = tmp_path / "reviews"
    kept = make_dir(reviews, "kept", 400)
    assert retention.expired(reviews, {kept.resolve()}, 365, NOW) == []


def test_files_and_links_are_never_candidates(tmp_path):
    reviews = tmp_path / "reviews"
    gone = make_dir(reviews, "gone", 400)
    old_file = reviews / "file"
    old_file.write_text("x")
    aged(old_file, 400)
    outside = make_dir(tmp_path / "outside", "target", 400)
    aged(outside, 400)
    link = reviews / "link"
    link.symlink_to(outside)
    aged(link, 400)
    assert retention.expired(reviews, set(), 365, NOW) == [gone]
    assert retention.sweep(reviews, set(), 365, NOW) == [gone]
    assert outside.is_dir()  # the link's target survives
    assert old_file.is_file()


# --- sweep -----------------------------------------------------------------------


def test_sweep_deletes_and_returns_what_it_deleted(tmp_path):
    reviews = tmp_path / "reviews"
    a = make_dir(reviews, "a", 400)
    b = make_dir(reviews, "b", 366)
    fresh = make_dir(reviews, "c", 10)
    assert retention.sweep(reviews, set(), 365, NOW) == [a, b]
    assert not a.exists() and not b.exists()
    assert fresh.is_dir()


def test_sweep_skips_a_directory_it_cannot_delete(tmp_path, monkeypatch):
    reviews = tmp_path / "reviews"
    bad = make_dir(reviews, "bad", 400)
    good = make_dir(reviews, "good", 400)
    real_rmtree = shutil.rmtree

    def rmtree(path, *args, **kw):
        if Path(path) == bad:
            raise OSError("still in use")
        return real_rmtree(path, *args, **kw)

    monkeypatch.setattr(shutil, "rmtree", rmtree)
    assert retention.sweep(reviews, set(), 365, NOW) == [good]
    assert bad.is_dir()
    assert not good.exists()


# --- keep_dirs -------------------------------------------------------------------


def insert_job(state: State, pr: int, state_name: str, review_dir: str) -> None:
    state.db.execute(
        "INSERT INTO jobs (repo, pr, head_sha, base_sha, author, state,"
        " reason, estimate_usd, changed_lines, triage_json, enqueued_at,"
        " review_dir) VALUES ('site', ?, ?, ?, 'person', ?, NULL, 1.0, 1,"
        " '{}', '2026-01-01T00:00:00+00:00', ?)",
        (pr, f"{pr:040x}", "b" * 40, state_name, review_dir),
    )


def test_keep_dirs_reads_unfinished_jobs(tmp_path):
    state = State(":memory:")
    dirs: dict[str, Path] = {}
    for pr, state_name in enumerate(("running", "paused", "done", "failed"), 1):
        d = tmp_path / state_name
        d.mkdir()
        dirs[state_name] = d
        insert_job(state, pr, state_name, str(d))
    # an unfinished job without a review directory holds nothing
    insert_job(state, 99, "queued", "")
    assert retention.keep_dirs(state.db) == {
        dirs["running"].resolve(),
        dirs["paused"].resolve(),
    }


# --- the loop: at most one sweep per UTC day (D3) ----------------------------------


class StubApp:
    """No GitHub: every other iteration step fails harmlessly under _step."""

    def client(self, role, **kw):
        return None


def test_loop_sweeps_once_per_day(cfg, tmp_path, monkeypatch):
    cfg = replace(cfg, state_dir=tmp_path / "state")
    day = [datetime(2026, 1, 15, 8, tzinfo=UTC)]
    controller = Controller(
        cfg, StubApp(), now=lambda: day[0], image_is_stale=lambda cfg: False
    )
    controller._state = State(":memory:")
    swept: list[float] = []

    def fake_sweep(reviews, keep, retention_days, now=None):
        assert reviews == (tmp_path / "state").resolve() / "reviews"
        assert keep == set()
        assert retention_days == 365
        swept.append(now)
        return []

    monkeypatch.setattr(retention, "sweep", fake_sweep)
    controller.iteration()
    controller.iteration()
    assert len(swept) == 1
    assert swept[0] == pytest.approx(day[0].timestamp())
    day[0] += timedelta(days=1)
    controller.iteration()
    assert len(swept) == 2
