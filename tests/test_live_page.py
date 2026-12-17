"""Story 9.4: the facts of a running review, gathered from the state and from
the review's directory, and the thread that shows them."""

from __future__ import annotations

import json
import logging
import sqlite3
import threading
import time
from contextlib import closing
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import httpx
import pytest

from columba import phases, session
from columba.controller import launcher, live_page, resume, steps
from columba.controller.github import GitHubError
from columba.controller.jobs import load_job
from columba.controller.live_page import LivePage
from columba.controller.state import State
from tests.odoo_env_fakes import sample_env

CLAIMED = datetime(2026, 12, 17, 14, 30, 25, tzinfo=UTC)
SHA = "a" * 40


def after(minutes: float) -> str:
    when = CLAIMED + timedelta(minutes=minutes)
    return when.isoformat(timespec="milliseconds")


def method(module, name, outcome="pass", **fields):
    return {
        "record": "method",
        "invocation": "T1",
        "module": module,
        "class": "TestPay",
        "method": name,
        "phase": "post_install",
        "outcome": outcome,
        "duration_s": 0.1,
        "failure": "KeyError: 'x'" if outcome in ("fail", "error") else None,
        **fields,
    }


class World:
    """One claimed review: its state, its directory and its page."""

    def __init__(self, cfg, tmp_path):
        self.cfg = replace(cfg, state_dir=tmp_path / "state")
        self.state = State(self.cfg.db_path)
        self.add_job(470, "running", CLAIMED, None, review_id="r-470")
        self.claim = load_job(self.state, 1)
        self.root = tmp_path / "review"
        self.out = self.root / "attempts" / "1" / "out"
        self.out.mkdir(parents=True)
        (self.root / "env").mkdir()
        (self.root / "job.json").write_text(json.dumps({"attempt": 1}))
        self.minutes = 0.0
        self.shown: list[tuple[str, str]] = []
        self.page = self.new_page()

    def new_page(self, show=None, **claim):
        return LivePage(
            self.cfg,
            replace(self.claim, **claim),
            None,
            show or (lambda head, *page: self.shown.append(page)),
            now=lambda: CLAIMED + timedelta(minutes=self.minutes),
            clock=lambda: self.minutes * 60,
        )

    def add_job(self, pr, state, started, finished, *, repo="site", **fields):
        row = {
            "repo": repo, "pr": pr, "head_sha": SHA, "base_sha": SHA,
            "author": "person", "state": state, "estimate_usd": 1.0,
            "changed_lines": 3, "triage_json": "{}",
            "enqueued_at": started.isoformat(), "started_at": started.isoformat(),
            "finished_at": finished and finished.isoformat(), **fields,
        }  # fmt: skip
        with self.state.db:
            self.state.db.execute(
                f"INSERT INTO jobs ({', '.join(row)})"
                f" VALUES ({', '.join('?' * len(row))})",
                tuple(row.values()),
            )

    def phase(self, name, start, end=None):
        phases.record(
            self.state.db,
            "r-470",
            phases.Event(name, after(start), None if end is None else after(end)),
        )

    def step(self, name, start, end=None, outcome="ok", case_id="scratch"):
        event = phases.Event(name, after(start), case_id=case_id)
        phases.append(self.out, event)
        if end is not None:
            phases.append(
                self.out,
                replace(event, finished_at=after(end), outcome=outcome),
            )

    def env(self, changed, *, attempt=1, e2e="runs"):
        data = sample_env()
        if e2e != "runs":
            keys = ("schema_version", "review_id", "replay", "companions")
            data = {key: data[key] for key in keys}
        data |= {"attempt": attempt, "e2e": e2e}
        data["changed_modules"] = {
            module: {"repo": repo, "present_in": ["pr"], "installed_on_anon": False}
            for module, repo in changed.items()
        }
        (self.root / "env" / "env.json").write_text(json.dumps(data))

    def tests(self, module, count, outcome="pass", first=1):
        with (self.out / session.TESTS).open("a") as f:
            for n in range(first, first + count):
                f.write(json.dumps(method(module, f"test_{n}", outcome)) + "\n")

    def call(self, start, end=None):
        with self.state.db:
            self.state.db.execute(
                "INSERT INTO calls (review_id, endpoint, state, started_at,"
                " finished_at) VALUES ('r-470', '/v1/messages', 'pending', ?, ?)",
                (after(start), None if end is None else after(end)),
            )

    def at(self, minutes):
        """What the page says then."""
        self.minutes = minutes
        return steps.page(self.page.facts(), self.page._now())


@pytest.fixture
def world(cfg, tmp_path):
    world = World(cfg, tmp_path)
    yield world
    world.state.db.close()


def test_the_facts_come_from_the_records(world):
    """#470 in short, from the rows and the files the review leaves."""
    page = world.page
    world.phase("queue", -20, 0)
    world.phase("prepare", 0.1, 0.3)
    world.phase("environment", 0.3)
    page.follow(world.root)
    assert world.at(4).news == (steps.Step.PREPARE, "preparing the databases")
    world.state.db.execute("DELETE FROM phases WHERE phase = 'environment'")
    world.phase("environment", 0.3, 6.5)
    world.phase("review", 6.5)
    world.step("reading", 6.6, case_id=None)
    world.step("catch_up", 6.6, case_id="anon")
    page.say("reading the diff")
    assert world.at(7).news[1] == (
        "reading the diff, meanwhile bringing the copy up to date"
    )
    assert world.at(8.5).news[0] == steps.Step.READ
    phases.append(world.out, phases.Event("reading", after(6.6), after(8.6), "ok"))
    assert world.at(9).news[0] == steps.Step.SET_UP
    phases.append(
        world.out,
        phases.Event("catch_up", after(6.6), after(12), "ok", "anon"),
    )
    world.step("test", 23, 24, case_id="T1")
    world.tests("my_compassion", 2)
    world.tests("my_compassion", 3, "skipped")
    world.tests("partner_compassion", 4)
    runs = world.at(26)
    assert runs.title == "Testing the changes (step 4 of 6), 26 min"
    assert runs.news[1] == "running tests, 6 run so far"  # env.json not read yet
    # only the PR's own repository: a companion may be a private one
    world.env({"my_compassion": "site", "partner_compassion": "accounting"})
    assert world.at(26).news[1] == (
        "running tests, 6 run so far in `my_compassion` and other modules"
    )
    assert "| Read the changes | done | 2 min |" in world.at(26).summary
    world.tests("my_compassion", 1, first=9)
    assert "7 run so far" in world.at(26).news[1]


def test_only_valid_records_of_tests_that_ran_count(world):
    """A bad line costs itself only."""
    world.page.follow(world.root)
    lines = [
        method("my_compassion", "test_a"),
        method("my_compassion", "test_b", "error"),
        method("my_compassion", "test_c", "skipped"),
        method("my_compassion", None, "error"),  # its setUpClass failed
        method("my_compassion", "test_d", "invented"),
        {"record": "method", "module": "my_compassion", "method": "test_e"},
        method("my_compassion", "test_f", failure="x" * 9000),
        method("../../etc", "test_g"),
    ]
    with (world.out / session.TESTS).open("w") as f:
        f.write("[" * 50_000 + "\n")
        f.writelines(json.dumps(line) + "\n" for line in lines)
        f.write(json.dumps(method("my_compassion", "test_h")) + "\n")
    assert world.page.facts().tests == {"my_compassion": 3}


def test_without_a_database_the_page_has_four_steps(world):
    world.phase("review", 1)
    world.page.follow(world.root)
    changed = {"my_compassion": "site"}
    world.env(changed, attempt=2, e2e="no_stack")  # not this attempt's
    assert "of 6" in world.at(2).title
    world.env(changed, e2e="no_stack")
    world.page.say("reviewing my_compassion")
    page = world.at(3)
    assert page.title == "Reading the changes (step 2 of 4), 3 min"
    assert page.news[1] == "reviewing `my_compassion`"


def test_the_last_activity_is_the_last_call_or_step(world):
    world.phase("review", 1)
    world.page.follow(world.root)
    assert "Last activity: 14:31 UTC." in world.at(5).summary
    world.call(2, 3)
    assert "Last activity: 14:33 UTC." in world.at(5).summary
    world.call(4)  # still running
    assert "Last activity: 14:34 UTC." in world.at(9).summary
    world.step("install", 10)
    assert "Last activity: 14:42 UTC." in world.at(12).summary


def test_only_this_claims_phases_count(world):
    """A resumed review keeps its id: the first attempt's rows stay."""
    world.phase("environment", -60, -55)
    world.phase("review", -55, -10)
    world.phase("publish", -10, -9)
    world.page = world.new_page(resumes=1)
    page = world.at(1)
    assert page.title.startswith("Preparing the code and databases (step 1 of 6)")
    assert "This is attempt 2" in page.summary
    world.page = world.new_page(resumes=1, resume_from=resume.PUBLISH)
    assert world.at(1).news == (steps.Step.PUBLISH, "posting the review")


# --- D9 -------------------------------------------------------------------------


def published(world, pr, minutes, *, post="done", **fields):
    started = CLAIMED - timedelta(days=30 - pr)
    finished = started + timedelta(minutes=minutes)
    world.add_job(pr, fields.pop("state", "done"), started, finished, **fields)
    with world.state.db:
        world.state.db.execute(
            "INSERT INTO posts (repo, pr, head_sha, kind, state, created_at,"
            " updated_at, rerun) VALUES (?, ?, ?, 'review', ?, '', '', 0)",
            (fields.get("repo", "site"), pr, SHA, post),
        )


def test_how_long_the_repositorys_last_published_reviews_took(world):
    for pr, minutes in enumerate((90, 91, 23, 40, 12, 35), start=1):
        published(world, pr, minutes)
    for pr in (11, 12, 13):
        published(world, pr, 5, repo="other")
    published(world, 14, 2, resumes=1)
    published(world, 15, 3, post="pending")
    published(world, 16, 4, state="failed")
    assert live_page.usual(world.state.db, "site") == (23 * 60, 90 * 60)
    for pr, minutes in enumerate((30, 31, 32, 33, 34, 35, 36), start=20):
        published(world, pr, minutes)
    # the last ten: 40, 12, 35 and the seven; without 12 and 40
    assert live_page.usual(world.state.db, "site") == (30 * 60, 36 * 60)
    assert live_page.usual(world.state.db, "other") is None  # fewer than 5
    assert "Recent reviews took 30 to 36 min once started." in world.at(1).summary


# --- D4, D5, D6: nothing the container wrote is on the page -------------------------


def test_nothing_the_container_plants_reaches_the_page(world):
    secret = "PLANTED sk-ant-secret Jane Doe"
    page = world.page
    page.follow(world.root)
    world.phase("review", 1)
    world.step("reading", 1, 2, case_id=None)
    world.step("install", 3, 8, "failed")
    world.tests("sale_private", 2, "fail")
    world.tests(secret, 1, "error")
    world.tests("../../etc/passwd", 1)
    lines = [
        json.dumps({"phase": secret, "started_at": after(4)}),
        json.dumps({"phase": "test", "started_at": after(4), "case_id": secret}),
        json.dumps({"phase": "test", "started_at": secret}),
        json.dumps({"phase": "test", "started_at": after(4), "note": secret}),
        json.dumps({"phase": "publish", "started_at": after(4)}),
        json.dumps({"phase": "wait_tasks", "started_at": after(4)}),
        '{"phase": "test", "started_at": "' + "9" * 600 + '"}',
        "[" * 50_000,
        secret,
    ]
    with (world.out / phases.EVENTS_FILE).open("a") as f:
        f.write("\n".join(lines) + "\n")
    with (world.out / session.TESTS).open("a") as f:
        f.write("[" * 50_000 + f'\n"{secret}"\n[]\n{{"record": "method"}}\n')
    for step in (secret, "reviewing sale_private", "reviewing " + secret):
        if label := launcher.progress_label(step, areas=("sale_private", "(root)")):
            page.say(label)
    shown = world.at(9)
    text = shown.title + shown.summary
    for planted in ("PLANTED", "secret", "Jane", "sale_private", "passwd", "/", "999"):
        assert planted not in text.replace("|---|---|---|", ""), planted
    assert "fail" not in text and "error" not in text
    assert shown.title == "Setting up the test databases (step 3 of 6), 9 min"
    # a link, a FIFO and files too large are no facts at all
    (world.out / phases.EVENTS_FILE).unlink()
    (world.out / phases.EVENTS_FILE).symlink_to(world.root / "job.json")
    (world.out / session.TESTS).write_bytes(b"\n" * (9 * 1024 * 1024))
    facts = page.facts()
    assert (facts.steps, facts.tests) == ([], {})


# --- the thread -----------------------------------------------------------------


def test_a_page_is_shown_on_news_and_every_minute(world):
    page = world.page
    page.follow(world.root)
    world.phase("review", 0.1)
    shown = world.shown
    page.round()
    assert len(shown) == 1
    world.minutes = 0.5
    page.round()
    assert len(shown) == 1  # nothing new: not even sent
    page.say("reading the diff")
    page.round()
    assert len(shown) == 2 and "reading the diff" in shown[-1][1]
    world.minutes = 1.4
    page.round()
    assert len(shown) == 2
    world.minutes = 1.6
    page.round()
    assert len(shown) == 3


def test_a_busy_database_or_github_skips_an_update_and_says_so(
    world, caplog, monkeypatch
):
    """D7, D10. The database is asked for a moment only."""
    monkeypatch.setattr(live_page, "LOOK_SECONDS", 0.01)
    monkeypatch.setattr(live_page, "EVERY_SECONDS", 0.01)
    monkeypatch.setattr(live_page, "STOP_READ_TIMEOUT_SECONDS", 0.05)
    errors = [GitHubError(502, "PATCH", "/x"), httpx.ConnectError("no route")]
    done = threading.Event()

    def show(head, title, summary):
        if errors:
            raise errors.pop(0)
        done.set()

    with closing(sqlite3.connect(world.cfg.db_path)) as other:
        other.execute("BEGIN EXCLUSIVE")
        with world.new_page(show):
            time.sleep(0.2)
            assert not done.is_set()
            other.rollback()
            assert done.wait(5)
    text = caplog.text
    assert "page was not updated (OperationalError)" in text
    assert "page was not updated (GitHubError 502)" in text
    assert "page was not updated (ConnectError)" in text
    assert "no route" not in text


def test_the_worker_never_waits_for_a_page(world, monkeypatch):
    monkeypatch.setattr(live_page, "CLOSE_SECONDS", 0.1)
    sent, release = threading.Event(), threading.Event()

    def stuck(head, title, summary):
        sent.set()
        release.wait(20)

    page = world.new_page(stuck)
    try:
        with page:
            assert sent.wait(5)
            began = time.monotonic()
            for _ in range(1000):
                page.say("running the modules' tests")
            page.follow(world.root)
            assert time.monotonic() - began < 0.5
        assert time.monotonic() - began < 1  # nor at the end of the claim
    finally:
        release.set()


def test_the_page_ends_with_the_claim(world, monkeypatch, caplog):
    caplog.set_level(logging.WARNING)
    monkeypatch.setattr(live_page, "LOOK_SECONDS", 0.01)
    with world.page as page:
        for _ in range(500):
            if world.shown:
                break
            time.sleep(0.01)
    assert world.shown and not page._thread.is_alive()
    assert caplog.text == ""
