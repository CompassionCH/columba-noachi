"""Story 1.6: the controller loop, against a fake GitHub and a fake launcher.
No Docker, no network, never GitHub or Anthropic."""

from __future__ import annotations

import dataclasses
import json
import logging
import re
import shutil
import signal
import sqlite3
import threading
import time
from contextlib import closing
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest

from columba import cli, last_poll, phases
from columba.config import ProxyConfig, RepoConfig
from columba.controller import incidents, launcher, live_page, proxy, stats
from columba.controller import publisher as publisher_module
from columba.controller.diff import Diff
from columba.controller.eligibility import PullHead
from columba.controller.github import GitHubApp, role_scopes
from columba.controller.jobs import REPLAY, Job, JobState, load_jobs
from columba.controller.ledger import Ledger, TokenStore, Usage
from columba.controller.loop import (
    ADOPTED,
    NO_POLL,
    UNFINISHED,
    Controller,
    Poll,
    listed,
)
from columba.controller.loop import (
    INVALID_FINDINGS as INVALID,
)
from columba.controller.publisher import Publisher
from columba.controller.queue import Queue, Scheduler
from columba.controller.render import review_marker
from columba.controller.state import State
from columba.controller.triage import triage
from columba.session import stop_text
from tests.test_proxy import FAKE_KEY
from tests.test_publisher import make_app
from tests.test_render import finding, result

SHA = "a" * 40
NEW = "c" * 40
BASE = "b" * 40  # the base GitHub records for each PR
TIP = "9" * 40  # the base branch as it is now
REPO = "/repos/acme/site"
URL = "https://github.com/acme/site/pull/{n}#pullrequestreview-{id}"
BOT = {"login": "columba[bot]", "type": "Bot"}


class Killed(BaseException):
    """A simulated kill: escapes every `except Exception`."""


# --- the fake GitHub -------------------------------------------------------------


class World:
    """PRs, roster, push activity and the App's objects, kept across restarts."""

    def __init__(self, fake):
        self.fake = fake
        self.prs: dict[int, dict] = {}
        self.pusher: dict[int, str | None] = {}
        self.comments: dict[int, list] = {}
        self.reviews: dict[int, list] = {}
        self.threads: dict[int, list] = {}  # review comments, replies included
        self.checks: list[dict] = []
        self.created = 100
        self.fail_review_posts = 0
        self.fail_activity = 0
        self.unreachable_activity: set[int] = set()
        self.pushed: dict[int, str] = {}  # when, as GitHub's activity says it
        self.history: dict[int, list[str]] = {}
        self.tips = {"18.0": TIP, "17.0": "8" * 40}
        for branch in self.tips:
            fake.on("GET", f"{REPO}/git/ref/heads/{branch}", self.tip)
        fake.on("GET", "/app", {"id": 42, "slug": "columba"})
        fake.on("GET", "/orgs/acme/installation", {"id": 7})
        fake.on(
            "POST",
            "/app/installations/7/access_tokens",
            {"token": "fake", "expires_at": "2099-01-01T00:00:00Z"},
        )
        fake.on("GET", "/orgs/acme/teams/staff/members", [{"login": "person"}])
        fake.on("GET", f"{REPO}/pulls", lambda r: self.open_prs())
        fake.on("GET", f"{REPO}/activity", self.activity)
        fake.on(
            "POST",
            f"{REPO}/check-runs",
            lambda r: self.create(r, self.checks, f"{REPO}/check-runs", app=True),
        )

    def tip(self, request):
        return {"object": {"sha": self.tips[request.url.path.rsplit("/", 1)[1]]}}

    def open_prs(self):
        return [pr for pr in self.prs.values() if pr["state"] == "open"]

    def add(self, n: int, sha: str = SHA, **fields) -> None:
        self.comments.setdefault(n, [])
        self.reviews.setdefault(n, [])
        self.pusher.setdefault(n, "person")
        self.prs[n] = {
            "number": n,
            "title": f"PR {n}",
            "state": "open",
            "draft": False,
            "labels": [],
            "user": {"login": "person", "type": "User"},
            "head": {
                "sha": sha,
                "ref": f"branch-{n}",
                "repo": {"full_name": "acme/site"},
            },
            "base": {"sha": BASE, "ref": "18.0"},
            "changed_files": 1,
            **fields,
        }
        base = f"{REPO}/pulls/{n}"
        issue = f"{REPO}/issues/{n}/comments"
        self.fake.on("GET", base, lambda r: self.prs[n])
        self.fake.on(
            "GET",
            f"{base}/files",
            [
                {
                    "filename": "a.py",
                    "status": "modified",
                    "additions": 3,
                    "deletions": 0,
                }
            ],
        )
        self.fake.on("GET", issue, lambda r: list(self.comments[n]))
        self.fake.on("GET", f"{base}/reviews", lambda r: list(self.reviews[n]))
        self.threads.setdefault(n, [])
        self.fake.on("GET", f"{base}/comments", lambda r: list(self.threads[n]))
        self.fake.on(
            "POST",
            issue,
            lambda r: self.create(r, self.comments[n], f"{REPO}/issues/comments"),
        )
        self.fake.on("POST", f"{base}/reviews", lambda r: self.post_review(r, n))
        self.watch_sha(sha)

    def move(self, n: int, sha: str) -> None:
        self.prs[n]["head"]["sha"] = sha
        self.watch_sha(sha)

    def push(self, n: int, sha: str, when: datetime, *, rewrite=False) -> None:
        """A push at `when`, on top of the branch's commits or in place of
        them, with the comparisons GitHub then gives."""
        before = self.history.setdefault(n, [self.prs[n]["head"]["sha"]])
        status = "diverged" if rewrite else "ahead"
        files = [{"filename": "a.py", "status": "modified"}]
        files[0] |= {"additions": 1, "deletions": 0}
        for old in before:
            answer = {"status": status, "files": files}
            self.fake.on("GET", f"{REPO}/compare/{old}...{sha}", answer)
        before.append(sha)
        self.move(n, sha)
        self.pushed[n] = when.isoformat().replace("+00:00", "Z")

    def watch_sha(self, sha: str) -> None:
        def listing(request):
            wanted = [c for c in self.checks if c["head_sha"] == sha]
            return {"check_runs": wanted}

        self.fake.on("GET", f"{REPO}/commits/{sha}/check-runs", listing)

    def activity(self, request):
        n = int(request.url.params["ref"].removeprefix("refs/heads/branch-"))
        if n in self.unreachable_activity:
            raise httpx.ConnectError("connection refused")
        if self.fail_activity:
            self.fail_activity -= 1
            return httpx.Response(503, json={"message": "unavailable"})
        ref = request.url.params["ref"].removeprefix("refs/heads/branch-")
        n = int(ref)
        pusher = self.pusher.get(n)
        if pusher is None:
            return []
        return [
            {
                "activity_type": "push",
                "after": self.prs[n]["head"]["sha"],
                "actor": {"login": pusher},
                "timestamp": self.pushed.get(n),
            }
        ]

    def post_review(self, request, n):
        if self.fail_review_posts:
            self.fail_review_posts -= 1
            return httpx.Response(502, json={"message": "bad gateway"})
        url = URL.format(n=n, id=self.created + 1)
        return self.create(
            request,
            self.reviews[n],
            f"{REPO}/pulls/{n}/reviews",
            state="COMMENTED",
            html_url=url,
        )

    def create(self, request, collection, patch_base, *, app=False, **extra):
        self.created += 1
        item = {"id": self.created, **json.loads(request.content), **extra}
        item["user" if not app else "app"] = BOT if not app else {"id": 42}
        collection.append(item)

        def update(request):
            item.update(json.loads(request.content))
            return item

        self.fake.on("PATCH", f"{patch_base}/{self.created}", update)
        self.fake.on("GET", f"{patch_base}/{self.created}", lambda r: item)
        return item

    def writes(self) -> list[httpx.Request]:
        return [
            r
            for r in self.fake.requests
            if r.method in ("POST", "PATCH") and r.url.path.startswith(REPO)
        ]

    def body(self, n: int) -> str:
        (comment,) = self.comments[n]
        return comment["body"]

    def check(self, sha: str = SHA) -> dict:
        (check,) = [c for c in self.checks if c["head_sha"] == sha]
        return check


# --- the fake launcher -----------------------------------------------------------


class Launches:
    """A fake `launcher.launch`: issues the claim's proxy token as the real one
    does, optionally spends, latches or blocks, and returns a frozen result."""

    def __init__(self, tmp_path, *, outcome="ok", findings=None, cleanup=()):
        self.tmp_path = tmp_path
        self.outcome = outcome
        self.findings = findings
        self.run_record = None
        self.extra: dict[str, object] = {}  # more frozen files
        self.cleanup = cleanup
        self.calls: list[dict] = []
        self.entered = threading.Event()
        self.release: threading.Event | None = None
        self.during = None  # called inside the run, with the claim's kwargs
        self.spend = False
        self.latch = False
        self.lock = threading.Lock()
        self.running = 0
        self.most = 0

    def __call__(self, head, cfg, **kw):
        with self.lock:
            self.calls.append({"head": head, **kw})
            self.running += 1
            self.most = max(self.most, self.running)
        try:
            review_id = kw["review_id"]
            kw["tokens"].issue(
                review_id, budget_usd=float(kw["budget_usd"]), ttl_seconds=600
            )
            kw["on_progress"]("reading the diff")
            kw["on_progress"]("raw agent words about a secret")
            state = State(cfg.db_path)
            with closing(state.db):
                if self.spend or self.latch:
                    with state.db:
                        state.db.execute(
                            "INSERT INTO calls (review_id, endpoint, state,"
                            " started_at, cost_usd) VALUES (?, '/v1/messages',"
                            " 'settled', ?, 0.1)",
                            (review_id, datetime.now(UTC).isoformat()),
                        )
                if self.latch:
                    TokenStore(state).mark_exhausted(review_id)
            self.entered.set()
            if self.release is not None:
                assert self.release.wait(10)
            if self.during is not None:
                self.during(kw)
            frozen_dir = self.tmp_path / "frozen" / review_id
            frozen_dir.mkdir(parents=True, exist_ok=True)  # a resumed review
            path = frozen_dir / "findings.json"
            data = self.findings or result(finding())
            path.write_text(json.dumps({**data, "head_sha": head.head_sha}))
            files = {"findings.json": path}
            if self.run_record is not None:
                run_path = frozen_dir / "run.json"
                run_path.write_text(json.dumps(self.run_record))
                files["run.json"] = run_path
            for name, data in self.extra.items():
                (frozen_dir / name).write_text(json.dumps(data))
            frozen = launcher.Frozen(frozen_dir, files, {}, ())
            kw["tokens"].revoke(review_id)
            stopped = kw["should_stop"]()
            outcome = self.outcome
            if stopped and outcome == "ok":
                outcome = "stopped"
            return launcher.RunResult(
                review_id,
                outcome,
                stopped if outcome == "stopped" else None,
                0,
                frozen,
                self.tmp_path / "session",
                self.cleanup,
                secrets=("sekret-proxy-token",),
            )
        finally:
            with self.lock:
                self.running -= 1


class OrphanPg:
    """Columba's PostgreSQL for the orphan sweep (story 2.3 D8)."""

    def __init__(self, reachable=True, orphans=()):
        self.answers = reachable
        self.orphans = list(orphans)
        self.running = None
        self.dropped = []

    def reachable(self):
        return self.answers

    def orphan_review_dbs(self, running):
        self.running = set(running)
        return self.orphans

    def drop_clone(self, name):
        self.dropped.append(name)


class FakeProxy:
    started = 0

    def __init__(self, cfg):
        pass

    def start(self):
        FakeProxy.started += 1

    def stop(self):
        pass


class NoContainers:
    def find(self, review_id):
        return []

    def state(self, cid):
        return launcher.GONE


class DaemonDown:
    """Recovery's Docker: the daemon does not answer."""

    def find(self, review_id):
        return None

    def state(self, cid):
        return launcher.UNKNOWN


class Clock:
    """Monotonic time for the worker's retries and the publisher's window."""

    def __init__(self):
        self.now = 0.0

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds

    def utc(self):
        return datetime.fromtimestamp(1_800_000_000 + self.now, UTC)


# --- fixtures -----------------------------------------------------------------------


@pytest.fixture
def world(fake, monkeypatch):
    monkeypatch.setattr(launcher, "Docker", NoContainers)
    return World(fake)


@pytest.fixture
def base_cfg(cfg, tmp_path):
    return replace(
        cfg,
        mode="live",
        state_dir=tmp_path / "state",
        repos=(RepoConfig("site", ("18.0",), live_prs=(1, 2, 3)),),
        # story 8.2's quiet time has its own tests
        review=replace(cfg.review, settle_minutes=0),
    )


class Harness:
    def __init__(self, cfg, fake, rsa_key, tmp_path, world):
        self.cfg = cfg
        self.app = make_app(cfg, fake, rsa_key)
        self.tmp_path = tmp_path
        self.world = world
        self.clock = Clock()
        self.launches = Launches(tmp_path)
        self.stale = lambda cfg: False
        self.built: list = []

    def controller(self, **kwargs) -> Controller:
        kwargs.setdefault("launch", self.launches)
        kwargs.setdefault("proxy_factory", FakeProxy)
        # no launch cloned a mirror: the reviewed commit changes nothing
        kwargs.setdefault("reviewed_diff", lambda cfg, head: Diff.from_files(()))
        kwargs.setdefault("postgres_factory", lambda cfg: OrphanPg(reachable=False))
        return Controller(
            self.cfg,
            self.app,
            image_is_stale=lambda cfg: self.stale(cfg),
            build_image=lambda cfg: self.built.append(cfg),
            publisher_factory=lambda state: Publisher(
                self.cfg, self.app, state, now=self.clock.utc
            ),
            monotonic=self.clock.monotonic,
            sleep=self.clock.sleep,
            **kwargs,
        )

    def started(self, **kwargs) -> Controller:
        controller = self.controller(**kwargs)
        assert controller.start()
        return controller

    def jobs(self):
        state = State(self.cfg.db_path)
        with closing(state.db):
            return load_jobs(state)

    def job(self, pr, sha=SHA):
        (job,) = [j for j in self.jobs() if (j.pr, j.head_sha) == (pr, sha)]
        return job


@pytest.fixture
def h(base_cfg, fake, rsa_key, tmp_path, world):
    return Harness(base_cfg, fake, rsa_key, tmp_path, world)


def cycle(controller: Controller) -> Poll:
    """One iteration, then wait for the reviews it started and show what
    they became, as `run --once` does."""
    poll = controller.iteration()
    controller.scheduler.wait()
    controller.reconcile()
    controller.display(poll)
    return poll


# --- D5: the one go-live rule -------------------------------------------------------


def test_only_listed_prs_are_live(base_cfg):
    assert listed(base_cfg, "site", 1)
    assert not listed(base_cfg, "site", 9)
    assert not listed(base_cfg, "elsewhere", 1)


def test_live_prs_all_covers_every_pr_of_its_repo(base_cfg):
    cfg = replace(base_cfg, repos=(RepoConfig("site", ("18.0",), live_prs=None),))
    assert listed(cfg, "site", 9)
    assert not listed(cfg, "elsewhere", 9)


def go_live(h):
    h.cfg = replace(h.cfg, repos=(RepoConfig("site", ("18.0",), live_prs=None),))


def two_branches(h):
    h.cfg = replace(h.cfg, repos=(replace(h.cfg.repos[0], base_branches=BRANCHES),))


BRANCHES = ("18.0", "17.0")


def test_after_go_live_an_unlisted_eligible_pr_gets_a_job(h):
    go_live(h)
    h.world.add(9)
    c = h.started()
    try:
        poll = c.poll()
        assert h.job(9).state == JobState.QUEUED
        assert poll.creatable == {("site", 9, SHA)}
    finally:
        c.close()


@pytest.mark.parametrize(
    "change", [{"draft": True}, {"pusher": "mallory"}], ids=["draft", "no-proof"]
)
def test_after_go_live_a_draft_or_a_non_roster_push_gets_no_job(h, change):
    go_live(h)
    h.world.add(9)
    if "pusher" in change:
        h.world.pusher[9] = change["pusher"]
    else:
        h.world.prs[9].update(change)
    c = h.started()
    try:
        poll = c.poll()
        assert h.jobs() == [] and poll.creatable == frozenset()
    finally:
        c.close()


# --- go-live: a head already reviewed on GitHub is adopted -----------------------


def posted_review(n, body, sha=SHA, rid=900):
    return {
        "id": rid,
        "user": BOT,
        "state": "COMMENTED",
        "commit_id": sha,
        "body": body,
        "html_url": URL.format(n=n, id=rid),
    }


FINISHED = (
    f"**Columba review of `aaaaaaa`: No issues found**\n\nok\n\n{review_marker(SHA)}"
)


def test_a_head_reviewed_elsewhere_is_adopted_without_launch_spend_or_post(h, caplog):
    caplog.set_level(logging.INFO)
    h.world.add(1)
    h.world.reviews[1].append(posted_review(1, FINISHED))
    c = h.started()
    try:
        poll = cycle(c)
        job = h.job(1)
        assert (job.state, job.reason) == (JobState.DONE, ADOPTED)
        assert job.review_id is None and job.estimate_usd == 0
        assert job.reruns == 0
        assert c.state.get_post("site", 1, SHA, "review")["github_id"] == 900
        assert poll.creatable == frozenset()
        assert h.launches.calls == [] and h.world.writes() == []
        assert ADOPTED in caplog.text
        cycle(c)  # seen again: one row, still nothing posted
        assert len(h.jobs()) == 1 and h.world.writes() == []
    finally:
        c.close()


@pytest.mark.parametrize(
    "body",
    [
        f"Columba is reviewing `aaaaaaa`.\n\n{review_marker(SHA)}~",
        f"**Columba review of `aaaaaaa`: No issues found**\n\n{review_marker(NEW)}",
        f"**Columba review of `aaaaaaa`: No issues found**\n\n"
        f"<!-- columba:head={SHA} sample -->",
    ],
    ids=["no-marker", "other-head", "sample"],
)
def test_a_head_without_a_finished_review_of_it_is_not_adopted(h, body):
    h.world.add(1)
    h.world.reviews[1].append(posted_review(1, body))
    c = h.started()
    try:
        poll = c.poll()
        assert h.job(1).state == JobState.QUEUED
        assert poll.creatable == {("site", 1, SHA)}
    finally:
        c.close()


def test_an_unfinished_review_queues_a_rerun_that_publishes_under_a_new_marker(h):
    h.world.add(1)
    unfinished = FINISHED.replace("No issues found", "Unfinished review")
    h.world.reviews[1].append(posted_review(1, unfinished))
    c = h.started()
    try:
        assert c.poll().creatable == {("site", 1, SHA)}
        job = h.job(1)
        assert (job.state, job.reruns) == (JobState.QUEUED, 1)
        cycle(c)
        assert h.world.reviews[1][-1]["body"].endswith(review_marker(SHA, 1))
        assert len(h.world.reviews[1]) == 2
    finally:
        c.close()


@pytest.mark.parametrize("finished", [(1,), (1, 2)])
def test_fresh_state_adopts_the_highest_finished_rerun(h, fake, finished):
    h.world.add(1)
    for rerun in (3, 1, 0, 2):
        body = FINISHED.replace(review_marker(SHA), review_marker(SHA, rerun))
        if rerun not in finished:
            body = body.replace("No issues found", "Unfinished review")
        h.world.reviews[1].append(posted_review(1, body, rid=900 + rerun))
    path = f"{REPO}/pulls/1/reviews"
    fake.on(
        "GET",
        path,
        lambda request: httpx.Response(
            200,
            json=h.world.reviews[1][:1],
            headers={"Link": '<https://api.github.com/review-page-2>; rel="next"'},
        ),
    )
    fake.on("GET", "/review-page-2", h.world.reviews[1][1:])
    rerun = max(finished)
    c = h.started()
    try:
        assert c.poll().creatable == frozenset()
        job = h.job(1)
        assert (job.state, job.reruns) == (JobState.DONE, rerun)
        post = c.state.get_post("site", 1, SHA, "review", rerun=rerun)
        assert post["github_id"] == 900 + rerun
        assert c.state.get_post("site", 1, SHA, "review") is None
        head = PullHead.from_api("site", h.world.prs[1])
        assert c.publisher.published_review_url(head) == URL.format(n=1, id=900 + rerun)
        assert h.world.writes() == []
    finally:
        c.close()


def test_a_review_by_someone_else_is_not_adopted(h):
    h.world.add(1)
    review = posted_review(1, FINISHED)
    review["user"] = {"login": "person", "type": "User"}
    h.world.reviews[1].append(review)
    c = h.started()
    try:
        c.poll()
        assert h.job(1).state == JobState.QUEUED
    finally:
        c.close()


def test_a_failed_lookup_makes_no_job_until_the_next_poll(h, fake):
    h.world.add(1)
    fake.on("GET", f"{REPO}/pulls/1/reviews", 502)
    c = h.started()
    try:
        poll = c.poll()
        assert h.jobs() == [] and poll.creatable == frozenset()
        fake.on("GET", f"{REPO}/pulls/1/reviews", lambda r: list(h.world.reviews[1]))
        c.poll()
        assert h.job(1).state == JobState.QUEUED
    finally:
        c.close()


def test_a_failed_lookup_still_supersedes_the_older_head(h, fake):
    h.world.add(1)
    c = h.started()
    try:
        c.poll()
        assert h.job(1).state == JobState.QUEUED
        h.world.move(1, NEW)
        fake.on("GET", f"{REPO}/pulls/1/reviews", 502)
        c.poll()
        assert h.job(1).state == JobState.SUPERSEDED
    finally:
        c.close()


def test_a_head_with_a_job_is_not_looked_up_again(h, fake):
    h.world.add(1)
    c = h.started()
    try:
        c.poll()
        h.world.reviews[1].append(posted_review(1, FINISHED))
        c.poll()
        assert h.job(1).state == JobState.QUEUED
    finally:
        c.close()


def test_adoption_supersedes_older_work_of_the_pr(h):
    h.world.add(1)
    c = h.started()
    try:
        c.poll()
        h.world.move(1, NEW)
        body = FINISHED.replace(review_marker(SHA), review_marker(NEW))
        h.world.reviews[1].append(posted_review(1, body, sha=NEW))
        c.poll()
        assert h.job(1).state == JobState.SUPERSEDED
        assert (h.job(1, NEW).state, h.job(1, NEW).reason) == (JobState.DONE, ADOPTED)
    finally:
        c.close()


def test_the_controller_never_claims_a_replay(h):
    """Story 6.1: a replay is review-local's, even of a listed PR."""
    job = Job(
        id=1,
        repo="site",
        pr=1,
        head_sha=SHA,
        base_sha="e" * 40,
        author="alice",
        state=JobState.QUEUED,
        reason=None,
        estimate_usd=0.5,
        changed_lines=1,
        triage={},
        review_id=None,
        enqueued_at="2026-12-01T10:00:00+00:00",
        started_at=None,
        finished_at=None,
    )
    controller = h.controller()
    assert controller._claimable(job)
    assert not controller._claimable(replace(job, mode=REPLAY))


# --- AC1: command and process ---------------------------------------------------------


def test_run_once_reviews_a_listed_pr_end_to_end(h, caplog):
    caplog.set_level(logging.INFO)
    h.world.add(1)
    assert h.controller().run(once=True) == 0
    job = h.job(1)
    assert job.state == JobState.DONE
    (review,) = h.world.reviews[1]
    assert review["event"] == "COMMENT" and review["commit_id"] == SHA
    body = h.world.body(1)
    assert body.startswith("Columba finished reviewing `aaaaaaa`: changes requested.")
    assert review["html_url"] in body
    check = h.world.check()
    assert (check["status"], check["conclusion"]) == ("completed", "failure")
    lines = [r.getMessage() for r in caplog.records if " -> " in r.getMessage()]
    assert lines == [
        f"job {job.id} site#1 aaaaaaa -> queued",
        f"job {job.id} site#1 aaaaaaa -> running",
        f"job {job.id} site#1 aaaaaaa -> done",
    ]
    assert "sekret" not in caplog.text and "raw agent words" not in caplog.text
    assert "raw agent words" not in json.dumps(check)


def eventually(check, seconds=10):
    end = time.monotonic() + seconds
    while not (found := check()):
        assert time.monotonic() < end
        time.sleep(0.01)
    return found


def test_a_running_review_shows_its_steps_on_its_check(h, monkeypatch):
    """Story 9.4: from the claim's start, and what the agent reports since."""
    monkeypatch.setattr(live_page, "LOOK_SECONDS", 0.01)
    h.world.add(1)
    seen = []

    def during(kw):
        title = eventually(lambda: h.world.check()["output"]["title"])
        eventually(lambda: "step 1 of 6" in h.world.check()["output"]["title"])
        root = h.tmp_path / "review"
        (root / "attempts" / "1" / "out").mkdir(parents=True)
        (root / "job.json").write_text('{"attempt": 1}')
        kw["on_review_dir"](root)
        phases.record(
            kw["state"].db, kw["review_id"], phases.Event("review", phases.now())
        )
        kw["on_progress"]("reading the diff")
        kw["on_progress"]("raw agent words about a secret")
        eventually(lambda: "reading the diff" in h.world.check()["output"]["summary"])
        seen.append((title, dict(h.world.check()["output"])))

    h.launches.during = during
    assert h.controller().run(once=True) == 0
    ((_, output),) = seen
    assert output["title"] == "Reading the changes (step 2 of 6), under 1 min"
    assert "secret" not in output["summary"]
    assert h.job(1).review_dir == str(h.tmp_path / "review")
    check = h.world.check()
    assert (check["status"], check["output"]["title"]) == (
        "completed",
        "Changes requested",
    )


def test_a_page_stuck_at_github_never_replaces_the_verdict(h, fake, monkeypatch):
    """Story 9.4 D7: the review is posted and its slot freed meanwhile; the
    verdict follows once the page's request is over."""
    monkeypatch.setattr(publisher_module, "PAGE_LOCK_SECONDS", 0.05)
    monkeypatch.setattr(live_page, "CLOSE_SECONDS", 0.05)
    monkeypatch.setattr(live_page, "LOOK_SECONDS", 0.01)
    monkeypatch.setattr(live_page, "EVERY_SECONDS", 0.01)
    h.world.add(1)
    sent, release = threading.Event(), threading.Event()
    launch = h.launches

    def launch_with_a_stuck_page(head, cfg, **kw):
        path = f"{REPO}/check-runs/{h.world.check()['id']}"
        update = fake.routes["PATCH", path]

        def slow(request):
            if json.loads(request.content)["status"] == "in_progress":
                sent.set()
                assert release.wait(30)
            return update(request)

        fake.on("PATCH", path, slow)
        assert sent.wait(10)
        return launch(head, cfg, **kw)

    c = h.started(launch=launch_with_a_stuck_page)
    try:
        c.iteration()
        c.scheduler.wait()
        assert len(h.world.reviews[1]) == 1
        assert h.job(1).state == JobState.DONE
        assert h.world.check()["status"] == "in_progress"
        release.set()
        eventually(lambda: "step" in h.world.check()["output"]["title"])
        c.reconcile()
        time.sleep(0.1)
        check = h.world.check()
        assert (check["status"], check["output"]["title"]) == (
            "completed",
            "Changes requested",
        )
        assert "changes requested" in h.world.body(1)
    finally:
        release.set()
        c.close()


def test_run_once_returns_only_after_its_reviews_ended(h):
    h.world.add(1)
    h.launches.release = threading.Event()
    threading.Timer(0.3, h.launches.release.set).start()
    began = time.monotonic()
    assert h.controller().run(once=True) == 0
    assert time.monotonic() - began >= 0.3
    assert h.job(1).state == JobState.DONE


def real_proxy(h, tmp_path):
    """A config the real metering proxy starts with: a key file, prices and
    an ephemeral port."""
    from tests.test_proxy import make_cfg

    secrets = tmp_path / "secrets"
    secrets.mkdir(exist_ok=True)
    (secrets / "anthropic.key").write_text(FAKE_KEY)
    (secrets / "anthropic.key").chmod(0o600)
    (tmp_path / "p").mkdir(exist_ok=True)
    prices = make_cfg(tmp_path / "p", "https://api.anthropic.com").prices
    h.cfg = replace(
        h.cfg, secrets_dir=secrets, prices=prices, proxy=ProxyConfig(listen_port=0)
    )


def test_the_proxy_thread_serves_on_an_ephemeral_port_and_stops_at_exit(h, tmp_path):
    real_proxy(h, tmp_path)
    served = []

    def factory(cfg):
        served.append(proxy.ProxyThread(cfg))
        return served[-1]

    controller = h.controller(proxy_factory=factory)
    assert controller.start()
    try:
        (thread,) = served
        assert thread.port > 0 and thread.thread.is_alive()
        response = httpx.post(f"http://127.0.0.1:{thread.port}/v1/messages")
        assert response.status_code == 401  # the proxy answers: no token
    finally:
        controller.close()
    assert not thread.thread.is_alive()


def _calls(cfg):
    state = State(cfg.db_path)
    with closing(state.db):
        return [tuple(r) for r in state.db.execute("SELECT id, state FROM calls")]


def test_a_held_scheduler_lease_exits_non_zero_having_written_nothing(h):
    h.world.add(1)
    holder = Scheduler(
        h.cfg.db_path,
        h.cfg,
        approval=lambda job: True,
        month_position=lambda *a: None,
        decide=lambda *a, **k: None,
        start=lambda *a: None,
    )
    holder.acquire()
    FakeProxy.started = 0
    try:
        assert h.controller().run(once=True) == 1
    finally:
        holder.close()
    assert FakeProxy.started == 0
    assert not h.cfg.db_path.exists()
    assert h.world.writes() == []


def test_a_held_proxy_lock_exits_non_zero_having_written_nothing(h, tmp_path):
    h.world.add(1)
    state = State(h.cfg.db_path)
    with state.db:
        state.db.execute(
            "INSERT INTO calls (review_id, endpoint, state, started_at,"
            " reserved_usd) VALUES ('r', '/v1/messages', 'pending', 'x', 1)"
        )
    real_proxy(h, tmp_path)
    lock = proxy._DatabaseLock(proxy.lock_path(h.cfg.db_path))
    lock.acquire()  # another proxy serves this database
    try:
        assert h.controller(proxy_factory=proxy.ProxyThread).run(once=True) == 1
    finally:
        lock.release()
        state.db.close()
    assert h.jobs() == []
    assert _calls(h.cfg) == [(1, "pending")]
    assert h.world.writes() == []
    # the lease was released: a later start works
    assert h.controller().run(once=True) == 0


def test_cli_run_once_and_the_first_signal_stops_gracefully(base_cfg):
    class Fake:
        def __init__(self):
            self.stopping = threading.Event()

        def request_stop(self):
            self.stopping.set()

        def run(self, *, once):
            assert once
            signal.raise_signal(signal.SIGINT)  # handled, not KeyboardInterrupt
            assert self.stopping.is_set()
            return 0

    previous = signal.getsignal(signal.SIGINT)
    assert cli.cmd_run(base_cfg, True, controller=Fake()) == 0
    assert signal.getsignal(signal.SIGINT) is previous


def test_cli_parses_run(monkeypatch, tmp_path):
    seen = []
    monkeypatch.setattr(cli, "cmd_run", lambda cfg, once: seen.append(once) or 0)
    monkeypatch.setattr(cli.config_mod, "load", lambda path: None)
    assert cli.main(["run", "--once"]) == 0
    assert cli.main(["run"]) == 0
    assert seen == [True, False]


def test_shutdown_lets_the_running_review_publish(h):
    h.world.add(1)
    h.launches.release = threading.Event()
    controller = h.controller()

    def stop_soon():
        assert h.launches.entered.wait(5)
        controller.request_stop()
        h.launches.release.set()

    threading.Thread(target=stop_soon).start()
    h.cfg = replace(h.cfg, poll_interval_seconds=0)
    assert controller.run() == 0
    assert h.job(1).state == JobState.DONE
    assert len(h.world.reviews[1]) == 1


# --- AC2: poll to queue -------------------------------------------------------------


def test_an_eligible_proven_listed_head_is_queued(h):
    h.world.add(1)
    c = h.started()
    try:
        poll = c.poll()
        assert (h.job(1).state, h.job(1).estimate_usd) == (JobState.QUEUED, 0.51)
        assert poll.creatable == {("site", 1, SHA)}
    finally:
        c.close()


def test_no_push_proof_no_job(h):
    h.world.add(1)
    h.world.pusher[1] = "mallory"
    c = h.started()
    try:
        poll = c.poll()
        assert h.jobs() == [] and poll.creatable == frozenset()
    finally:
        c.close()


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        ({"draft": True}, "draft"),
        ({"user": {"login": "mallory", "type": "User"}}, "not in the roster"),
        ({"state": "closed"}, "PR closed"),
    ],
)
def test_refused_or_closed_prs_have_their_jobs_cancelled(h, change, reason):
    h.world.add(1)
    c = h.started()
    try:
        c.poll()
        h.world.prs[1].update(change)
        c.poll()
        job = h.job(1)
        assert job.state == JobState.CANCELLED and reason in job.reason
    finally:
        c.close()


def test_a_new_head_without_proof_supersedes_the_older_job(h):
    h.world.add(1)
    c = h.started()
    try:
        c.poll()
        h.world.move(1, NEW)
        h.world.pusher[1] = None
        c.poll()
        old = h.job(1)
        assert (old.state, old.superseded_by) == (JobState.SUPERSEDED, NEW)
        assert len(h.jobs()) == 1
    finally:
        c.close()


def test_a_failed_poll_changes_no_job_but_the_other_steps_run(h, fake):
    h.world.add(1)
    h.world.add(2)
    c = h.started()
    try:
        c.poll()
        h.world.prs[2]["state"] = "closed"
        h.world.add(3)
        fake.on("GET", "/orgs/acme/teams/staff/members", 500)
        ran = []
        c.scheduler.tick = lambda: ran.append("tick")
        c.display = lambda poll: ran.append(("display", poll.ok))
        c.alert = lambda: ran.append("alert")
        c.refresh_image = lambda: ran.append("image")
        c.refresh_stack = lambda: ran.append("stack")
        c.refresh_plugins = lambda: ran.append("plugins")
        c.iteration()
        assert ran == ["image", "stack", "plugins", "tick", ("display", False), "alert"]
        assert [(j.pr, j.state) for j in h.jobs()] == [
            (1, JobState.QUEUED),
            (2, JobState.QUEUED),
        ]
    finally:
        c.close()


def test_an_unlisted_pr_gets_no_job_and_an_old_one_is_cancelled(h, fake):
    h.world.add(1)
    h.world.add(9)
    state = State(h.cfg.db_path)
    with closing(state.db):
        from columba.controller.eligibility import PullHead

        head = PullHead.from_api("site", h.world.prs[9])
        Queue(state).enqueue(head, triage([], h.cfg))  # an earlier review-local
    c = h.started()
    try:
        # never claimed, even when the poll fails and cannot cancel it
        fake.on("GET", "/orgs/acme/teams/staff/members", 500)
        cycle(c)
        assert h.job(9).state == JobState.QUEUED
        assert h.launches.calls == []
        fake.on("GET", "/orgs/acme/teams/staff/members", [{"login": "person"}])
        c.poll()
        unlisted = h.job(9)
        assert (unlisted.state, unlisted.reason) == (
            JobState.CANCELLED,
            "not in live_prs",
        )
        assert [j.pr for j in h.jobs()] == [9, 1]
        assert h.world.comments[9] == []
    finally:
        c.close()


def test_a_pr_with_too_many_files_is_queued_failed(h):
    h.world.add(1, changed_files=3001)
    c = h.started()
    try:
        c.poll()
        job = h.job(1)
        assert job.state == JobState.FAILED and "3,000-file limit" in job.reason
    finally:
        c.close()


def test_a_triage_that_could_not_read_github_is_tried_again(h, fake, caplog):
    h.world.add(1)
    files = fake.routes["GET", f"{REPO}/pulls/1/files"]
    fake.on("GET", f"{REPO}/pulls/1/files", 500)
    c = h.started()
    try:
        assert c.poll().creatable == frozenset()
        assert h.jobs() == []  # story 8.2 D10: left to the next polls
        assert "could not read" in caplog.text
        fake.on("GET", f"{REPO}/pulls/1/files", files)
        cycle(c)
        assert h.job(1).state == JobState.DONE and len(h.world.reviews[1]) == 1
    finally:
        c.close()


# --- AC3: the worker ------------------------------------------------------------------


@pytest.mark.parametrize(
    ("change", "state", "reason"),
    [
        ({"head": "moved"}, JobState.QUEUED, "the PR head moved"),
        ({"state": "closed"}, JobState.CANCELLED, "PR closed"),
        ({"draft": True}, JobState.CANCELLED, "draft"),
        ({"pusher": "mallory"}, JobState.CANCELLED, "no push proof"),
        ({"unreadable": True}, JobState.QUEUED, "GitHub unreadable"),
    ],
)
def test_the_pre_launch_recheck_issues_nothing(h, fake, change, state, reason):
    h.world.add(1)
    c = h.started()
    try:
        c.poll()
        if change.get("head"):
            h.world.prs[1]["head"] = {**h.world.prs[1]["head"], "sha": NEW}
        elif "pusher" in change:
            h.world.pusher[1] = change["pusher"]
        elif change.get("unreadable"):
            fake.on("GET", f"{REPO}/pulls/1", 502)
        else:
            h.world.prs[1].update(change)
        c.scheduler.tick()
        c.scheduler.wait()
        job = h.job(1)
        assert job.state == state and reason in job.reason
        assert (job.review_id, job.budget_usd) == (None, None) or (
            job.state == JobState.CANCELLED
        )
        assert h.launches.calls == []
        assert c.scheduler.active() == 0
    finally:
        c.close()


def test_odd_github_data_before_launch_requeues_and_frees_the_slot(h, fake):
    h.world.add(1)
    c = h.started()
    try:
        c.poll()
        fake.on("GET", f"{REPO}/pulls/1", {"number": 1})  # no head, no base
        c.scheduler.tick()
        c.scheduler.wait()
        job = h.job(1)
        assert (job.state, job.reason) == (JobState.QUEUED, "pre-launch check failed")
        assert h.launches.calls == [] and c.scheduler.active() == 0
    finally:
        c.close()


def test_a_github_failure_while_starting_requeues(h, fake):
    h.world.add(1)
    c = h.started()
    try:
        c.poll()
        fake.on("POST", f"{REPO}/issues/1/comments", 500)
        c.scheduler.tick()
        c.scheduler.wait()
        job = h.job(1)
        assert (job.state, job.review_id) == (JobState.QUEUED, None)
        assert h.launches.calls == []
    finally:
        c.close()


def test_the_launch_gets_the_claim_and_only_fixed_labels(h):
    h.world.add(1)
    c = h.started()
    try:
        cycle(c)
        (call,) = h.launches.calls
        job = h.job(1)
        assert call["review_id"] == job.review_id
        assert float(call["budget_usd"]) == job.budget_usd == 1.53
        assert call["triage"]["changed_lines"] == 3
        assert call["should_stop"]() is None
        state = State(h.cfg.db_path)
        with closing(state.db):
            assert TokenStore(state).budget_usd(job.review_id) == 1.53
    finally:
        c.close()


def test_the_staging_proxy_reaches_the_launch_and_stops_at_close(h):
    """Story 5.2 D1: served beside the metering proxy; off is None."""

    class Served:
        stopped = False

        def stop(self):
            Served.stopped = True

    served = Served()
    h.world.add(1)
    c = h.started(staging_factory=lambda cfg: served)
    try:
        cycle(c)
        (call,) = h.launches.calls
        assert call["staging"] is served
    finally:
        c.close()
    assert Served.stopped and c.staging is None


def test_without_staging_yaml_reviews_launch_with_no_staging(h):
    h.world.add(1)
    c = h.started()  # the real factory: the test's secrets hold no staging.yaml
    try:
        cycle(c)
        (call,) = h.launches.calls
        assert call["staging"] is None
    finally:
        c.close()


def test_a_latched_review_with_outcome_ok_pauses_and_publishes_nothing(h):
    h.world.add(1)
    h.launches.latch = True
    c = h.started()
    try:
        cycle(c)
        job = h.job(1)
        assert job.state == JobState.PAUSED
        assert h.world.reviews[1] == []
        assert "its next model call could have taken it past 3×" in h.world.body(1)
        cycle(c)  # no second budget
        assert len(h.launches.calls) == 1 and h.job(1).state == JobState.PAUSED
    finally:
        c.close()


def test_the_launch_gets_the_state_for_timing_and_e2e(h):
    h.world.add(1)
    c = h.started()
    try:
        cycle(c)
        (call,) = h.launches.calls
        assert isinstance(call["state"], State)
    finally:
        c.close()


@pytest.mark.parametrize("enabled", [True, False])
def test_orphan_clones_are_dropped_at_start_e2e_enabled_or_not(h, enabled):
    h.cfg = dataclasses.replace(
        h.cfg, e2e=dataclasses.replace(h.cfg.e2e, enabled=enabled)
    )
    orphans = OrphanPg(orphans=["cr_0123456789abcdef"])
    c = h.started(postgres_factory=lambda cfg: orphans)
    try:
        assert orphans.dropped == ["cr_0123456789abcdef"]
        assert orphans.running == set()
    finally:
        c.close()


def test_an_unreachable_postgres_skips_the_sweep(h):
    orphans = OrphanPg(reachable=False, orphans=["cr_0123456789abcdef"])
    c = h.started(postgres_factory=lambda cfg: orphans)
    try:
        assert orphans.dropped == [] and orphans.running is None
    finally:
        c.close()


def test_unresolved_cleanup_with_outcome_ok_publishes_nothing(h, monkeypatch):
    h.world.add(1)
    h.launches.cleanup = ("container_not_removed",)
    c = h.started()
    try:
        cycle(c)
        job = h.job(1)
        assert (job.state, job.reason) == (JobState.RUNNING, "cleanup unresolved")
        assert h.world.reviews[1] == []
        monkeypatch.setattr(launcher, "Docker", DaemonDown)
        cycle(c)
        assert len(h.launches.calls) == 1
        assert h.job(1).state == JobState.RUNNING
    finally:
        c.close()


@pytest.mark.parametrize(
    ("outcome", "title"),
    [
        ("error", "No verdict: review failed"),
        ("invalid_findings", "No verdict: invalid result"),
    ],
)
def test_a_failed_run_ends_failed_and_neutral(h, outcome, title):
    h.world.add(1)
    h.launches.outcome = outcome
    c = h.started()
    try:
        cycle(c)
        assert h.job(1).state == JobState.FAILED
        assert h.world.reviews[1] == []
        check = h.world.check()
        assert (check["conclusion"], check["output"]["title"]) == ("neutral", title)
        assert h.world.body(1).startswith("Columba could not finish reviewing")
    finally:
        c.close()


def test_a_newer_head_during_the_run_supersedes_it(h):
    h.world.add(1)
    c = h.started()
    h.launches.during = lambda kw: (h.world.move(1, NEW), c.poll())
    try:
        cycle(c)
        old = h.job(1)
        assert (old.state, old.superseded_by) == (JobState.SUPERSEDED, NEW)
        assert h.world.reviews[1] == []
        c.display(NO_POLL)
        assert h.world.comments[1][0]["body"].startswith(
            "A newer commit `ccccccc` replaced `aaaaaaa`"
        )
    finally:
        c.close()


@pytest.mark.parametrize(
    ("change", "state", "shown"),
    [
        ("pusher", JobState.FAILED, "no push proof"),
        ("head", JobState.SUPERSEDED, "newer head"),
        ("closed", JobState.CANCELLED, "PR closed"),
    ],
)
def test_the_pre_publication_recheck_publishes_nothing(h, change, state, shown):
    h.world.add(1)

    def during(kw):
        if change == "pusher":
            h.world.pusher[1] = "mallory"
        elif change == "head":
            h.world.move(1, NEW)
        else:
            h.world.prs[1]["state"] = "closed"

    h.launches.during = during
    c = h.started()
    try:
        cycle(c)
        job = h.job(1)
        assert job.state == state and shown in job.reason
        assert h.world.reviews[1] == []
    finally:
        c.close()


def test_a_publication_that_fails_then_succeeds_in_the_window(h):
    h.world.add(1)
    h.world.fail_review_posts = 1  # uncertain: the publisher waits its window
    c = h.started()
    try:
        cycle(c)
        assert h.job(1).state == JobState.DONE
        assert len(h.world.reviews[1]) == 1
        assert 10 * 60 <= h.clock.now <= 15 * 60
        assert h.world.body(1).startswith("Columba finished reviewing")
    finally:
        c.close()


def test_a_publication_out_of_window_fails_then_reconciles(h, fake):
    h.world.add(1)
    h.world.fail_review_posts = 100
    c = h.started()
    try:
        cycle(c)
        job = h.job(1)
        assert (job.state, job.reason) == (JobState.FAILED, "publication failed")
        assert h.clock.now <= 15 * 60
        assert c.scheduler.active() == 0
        # the review shows up later (GitHub had created it): done, finalized
        h.world.reviews[1].append(
            {
                "id": 999,
                "user": BOT,
                "state": "COMMENTED",
                "commit_id": SHA,
                "body": f"x\n<!-- columba:head={SHA} -->",
                "html_url": URL.format(n=1, id=999),
            }
        )
        fake.on("GET", f"{REPO}/pulls/1/reviews/999", h.world.reviews[1][0])
        c.iteration()
        assert h.job(1).state == JobState.DONE
        assert URL.format(n=1, id=999) in h.world.body(1)
        assert h.world.check()["conclusion"] == "failure"
    finally:
        c.close()


def test_a_publication_that_never_happened_ends_failed_once_certain(h):
    h.world.add(1)
    h.world.fail_review_posts = 100
    c = h.started()
    try:
        cycle(c)
        assert "Columba is reviewing" in h.world.body(1)  # the create is in doubt
        h.clock.now += 11 * 60  # the publisher's window for a create in doubt
        cycle(c)
        job = h.job(1)
        assert (job.state, job.reason) == (JobState.FAILED, "publication failed")
        assert h.world.body(1).startswith("Columba could not finish reviewing")
        check = h.world.check()
        assert check["output"]["title"] == "No verdict: publication failed"
        assert len(h.launches.calls) == 1
    finally:
        c.close()


def test_a_held_result_ends_done_and_held(h):
    h.world.add(1)
    h.launches.findings = result(finding(what="Mail person@private.test"))
    c = h.started()
    try:
        cycle(c)
        assert h.job(1).state == JobState.DONE
        assert h.world.reviews[1] == []
        assert h.world.body(1).startswith("Columba did not publish its result")
    finally:
        c.close()


def test_dry_run_publishes_a_listed_pr_to_local_files(h):
    h.cfg = replace(h.cfg, mode="dry-run")
    h.world.add(1)
    assert h.controller().run(once=True) == 0
    assert h.job(1).state == JobState.DONE
    directory = h.cfg.state_dir / "dry-run" / "site" / "1" / SHA
    assert (directory / "review.json").is_file()
    assert (directory / "started.md").read_text().startswith("Columba finished")
    assert h.world.writes() == []


def test_review_format_story_describes_the_human_review_callout_and_attribution():
    root = Path(__file__).resolve().parents[1]
    story = (root / "docs/stories/1.7-review-format.md").read_text()
    assert "No human review needed before merge." in story
    assert "Done by: Claude Sonnet 5.5, high effort, Claude Code" in story


@pytest.mark.parametrize("mode", ["live", "dry-run"])
@pytest.mark.parametrize(
    ("calls", "metadata", "expected"),
    [
        (
            [("claude-sonnet-5-5", "settled", 0.08)],
            {"effort": "low", "claude_code_version": "2.1.330"},
            "Claude Sonnet 5.5, low effort, Claude Code 2.1.330, 0.08 $",
        ),
        (
            [
                ("claude-sonnet-5-5", "settled", 0.02),
                ("claude-haiku-5-5", "settled", 0.01),
                ("claude-opus-5-5-20261123", "settled", 0.06),
                ("claude-sonnet-5-5", "settled", 0.01),
            ],
            {"effort": "xhigh", "claude_code_version": "2.1.330"},
            "Claude Sonnet 5.5 + Claude Opus 5.5, xhigh effort, Claude Code 2.1.330"
            ", 0.10 $",
        ),
        ([], None, "sonnet, medium effort, Claude Code, 0.00 $"),
        (
            [("alternate-model", "settled", 0.003)],
            {"effort": "max"},
            "alternate-model, max effort, Claude Code, under 0.01 $",
        ),
        (
            [
                ("claude-opus-5-5", "settled", 0.08),
                ("claude-haiku-5-5", "incomplete", 0.023),
            ],
            {"effort": "high", "claude_code_version": "2.1.330"},
            "Claude Opus 5.5, high effort, Claude Code 2.1.330, at most 0.11 $",
        ),
        (
            [("claude-haiku-5-5", "incomplete", 0)],
            {},
            "sonnet, medium effort, Claude Code, at most 0.00 $",
        ),
        (
            [
                ("claude-sonnet-5-5", "settled", 0.08),
                ("sekret-proxy-token", "incomplete", 0.01),
                ("untrusted\nmetadata", "settled", 0),
            ],
            {"effort": "arbitrary text", "claude_code_version": "2.1.330\nuntrusted"},
            "Claude Sonnet 5.5, medium effort, Claude Code, at most 0.09 $",
        ),
    ],
)
def test_published_review_credits_its_metered_calls_and_recorded_run(
    h, mode, calls, metadata, expected
):
    h.cfg = replace(h.cfg, mode=mode, review=replace(h.cfg.review, effort="medium"))
    if metadata is not None:
        h.launches.run_record = {
            "model": "unrelated-model",
            "total_cost_usd": 99,
            **metadata,
        }
    h.world.add(1)

    def record_calls(launch):
        state = State(h.cfg.db_path)
        with closing(state.db):
            ledger = Ledger(state)
            rows = [("another-review", "other", "settled", 10)]
            rows.extend((launch["review_id"], *call) for call in calls)
            for review_id, model, status, amount in rows:
                call = ledger.start_call(review_id, "/v1/messages")
                if status == "incomplete":
                    ledger.reserve(call, amount)
                ledger.settle(
                    call,
                    state=status,
                    http_status=200,
                    model=model,
                    request_id=None,
                    usage=Usage(),
                    cost_usd=amount if status == "settled" else 0,
                )

    h.launches.during = record_calls
    assert h.controller().run(once=True) == 0
    if mode == "dry-run":
        directory = h.cfg.state_dir / "dry-run" / "site" / "1" / SHA
        body = (directory / "review.md").read_text()
        assert json.loads((directory / "review.json").read_text())["body"] == body
    else:
        (review,) = h.world.reviews[1]
        body = review["body"]
    done_by, human, marker = body.splitlines()[-3:]
    assert human == "<!-- columba:human=no -->"
    assert marker == f"<!-- columba:head={SHA} -->"
    # D5 (story 2.6): the wall time from claim to publication ends the line
    assert re.fullmatch(re.escape(f"Done by: {expected}, ") + r"[0-9]+ s", done_by)


@pytest.mark.parametrize("confirmed", [True, False], ids=["confirmed", "fallback"])
def test_done_by_credits_only_models_confirmed_by_a_settled_response(h, confirmed):
    h.world.add(1)

    def record_calls(launch):
        state = State(h.cfg.db_path)
        with closing(state.db):
            ledger = Ledger(state)
            calls = [
                ("opus", None, 400, "settled", 0),
                ("unconfirmed-model", None, 200, "settled", 0),
                ("opus", "claude-opus-5-5", 200, "incomplete", 0.01),
            ]
            if confirmed:
                calls.insert(0, ("sonnet", "claude-sonnet-5-5", 200, "settled", 0.08))
            for requested, provider_model, http_status, call_state, cost in calls:
                call = ledger.start_call(
                    launch["review_id"], "/v1/messages", model=requested
                )
                ledger.settle(
                    call,
                    state=call_state,
                    http_status=http_status,
                    model=provider_model,
                    request_id=None,
                    usage=Usage(),
                    cost_usd=cost,
                )

    h.launches.during = record_calls
    assert h.controller().run(once=True) == 0

    (review,) = h.world.reviews[1]
    expected = "Claude Sonnet 5.5" if confirmed else "sonnet"
    assert review["body"].splitlines()[-3].startswith(f"Done by: {expected}, ")


def test_done_by_includes_a_reservation_still_pending_at_publication(h):
    h.world.add(1)
    pending = []

    def reserve_call(launch):
        state = State(h.cfg.db_path)
        with closing(state.db):
            ledger = Ledger(state)
            call = ledger.start_call(
                launch["review_id"], "/v1/messages", model="unconfirmed-model"
            )
            ledger.reserve(call, 0.12)
            pending.append(call)

    h.launches.during = reserve_call
    assert h.controller().run(once=True) == 0
    (review,) = h.world.reviews[1]
    assert (
        review["body"]
        .splitlines()[-3]
        .startswith("Done by: sonnet, high effort, Claude Code, at most 0.12 $, ")
    )

    state = State(h.cfg.db_path)
    with closing(state.db):
        ledger = Ledger(state)
        (call,) = pending
        assert ledger.settle(
            call,
            state="settled",
            http_status=200,
            model="claude-sonnet-5-5",
            request_id=None,
            usage=Usage(),
            cost_usd=0.08,
        )


def test_a_launch_error_before_issuance_frees_the_slot(h):
    h.world.add(1)

    def broken(head, cfg, **kw):
        error = launcher.LaunchError("git fetch failed")
        error.before_issuance = True
        raise error

    c = h.started(launch=broken)
    try:
        cycle(c)
        job = h.job(1)
        assert (job.state, job.reason) == (JobState.FAILED, "git fetch failed")
        assert c.scheduler.active() == 0
    finally:
        c.close()


# --- AC4: the durable status display ----------------------------------------------


def set_job(h, pr, **fields):
    state = State(h.cfg.db_path)
    with closing(state.db), state.db:
        names = ", ".join(f"{k} = ?" for k in fields)
        state.db.execute(
            f"UPDATE jobs SET {names} WHERE pr = ?", (*fields.values(), pr)
        )


@pytest.mark.parametrize(
    ("fields", "text", "check_title"),
    [
        ({}, None, "Queued"),
        ({"state": "waiting_funds"}, None, "Waiting for budget"),
        ({"state": "waiting_ok"}, "waits for an approver's OK", "Waiting for approval"),
        (
            {"state": "paused", "review_id": "r-1", "budget_usd": 1.5},
            None,
            "Paused",
        ),
    ],
)
def test_a_waiting_job_has_its_check_and_a_comment_only_for_an_approver(
    h, fields, text, check_title
):
    h.world.add(1)
    c = h.started()
    try:
        c.poll()
        if fields:
            set_job(h, 1, **fields)
        poll = Poll(True, {}, frozenset({("site", 1, SHA)}))
        c.display(poll)
        if text is None:
            assert h.world.comments[1] == []
        else:
            assert text in h.world.body(1)
        assert h.world.check()["output"]["title"] == check_title
    finally:
        c.close()


def test_nothing_is_created_without_this_iterations_proof(h):
    h.world.add(1)
    c = h.started()
    try:
        c.poll()
        c.display(NO_POLL)
        assert h.world.comments[1] == [] and h.world.checks == []
    finally:
        c.close()


def begun(c, pr=1, sha=SHA):
    """The head's comment and check, as when its review starts."""
    head = PullHead.from_api("site", c.reader.get(f"{REPO}/pulls/{pr}"))
    assert c.publisher.start(replace(head, head_sha=sha), status="running") is None


def shown(h, c, pr=1):
    c.reconcile()  # as in every iteration: reconciliation, then display
    c.display(NO_POLL)
    return h.world.comments[pr][0]["body"]


def test_every_state_is_shown_and_a_missed_transition_is_corrected(h):
    h.world.add(1)
    c = h.started()
    try:
        c.poll()
        begun(c)
        assert "Position 1" in shown(h, c)
        set_job(h, 1, state="waiting_funds")  # a transition without a display
        assert "waiting for budget" in shown(h, c)
        set_job(h, 1, state="waiting_ok")
        assert "waits for an approver's OK" in shown(h, c)
        set_job(h, 1, state="running")
        assert "Columba is reviewing" in shown(h, c)
        set_job(h, 1, state="paused", review_id="r-1", budget_usd=1.53)
        assert "interrupted" in shown(h, c)
        state = State(h.cfg.db_path)
        with closing(state.db):
            TokenStore(state).issue("r-1", budget_usd=1.53, ttl_seconds=60)
            TokenStore(state).mark_exhausted("r-1")
        assert "taken it past 3×" in shown(h, c)
        set_job(h, 1, state="failed", reason="docker_start_failed")
        assert shown(h, c).startswith("Columba could not finish reviewing")
        assert h.world.check()["output"]["title"] == "No verdict: review failed"
    finally:
        c.close()


@pytest.mark.parametrize(
    ("fields", "text"),
    [
        ({"state": "superseded", "superseded_by": NEW}, "A newer commit `ccccccc`"),
        ({"state": "superseded", "superseded_by": None}, "The target branch changed"),
        (
            {"state": "cancelled", "reason": "PR closed"},
            "stopped reviewing `aaaaaaa`: PR",
        ),
        ({"state": "cancelled", "reason": "draft"}, "no longer eligible"),
    ],
)
def test_an_ended_job_shows_its_end_once(h, fields, text):
    h.world.add(1)
    c = h.started()
    try:
        c.poll()
        begun(c)
        set_job(h, 1, **fields)
        assert text in shown(h, c)
        assert h.world.check()["status"] == "completed"
        before = len(h.world.fake.requests)
        c.display(NO_POLL)  # final: no GitHub read at all
        assert len(h.world.fake.requests) == before
    finally:
        c.close()


@pytest.mark.parametrize(
    ("fields", "title"),
    [
        ({"state": "superseded", "superseded_by": NEW}, "No verdict: superseded"),
        ({"state": "cancelled", "reason": "PR closed"}, "No verdict: PR closed"),
        ({"state": "failed", "reason": "x"}, "No verdict: review failed"),
    ],
)
@pytest.mark.parametrize("restarted", [False, True])
def test_a_check_without_a_comment_ends_with_its_job(h, fields, title, restarted):
    """Story 8.2 D2: also when GitHub refused the first try, and after a
    restart; no comment is made for it."""
    h.world.add(1)
    c = h.started()
    try:
        c.display(c.poll())
        number = h.world.check()["id"]
        patch = h.world.fake.routes["PATCH", f"{REPO}/check-runs/{number}"]
        h.world.fake.on("PATCH", f"{REPO}/check-runs/{number}", 503)
        set_job(h, 1, **fields)
        c.display(NO_POLL)
        assert h.world.check()["status"] == "queued"
        h.world.fake.on("PATCH", f"{REPO}/check-runs/{number}", patch)
        if restarted:
            c = restart(h, c)
        c.display(NO_POLL)
        assert h.world.check()["status"] == "completed"
        assert h.world.check()["output"]["title"] == title
        before = len(h.world.fake.requests)
        c.display(NO_POLL)
        assert len(h.world.fake.requests) == before
        assert h.world.comments[1] == []
    finally:
        c.close()


def test_iterations_without_change_write_nothing(h):
    h.world.add(1)
    c = h.started()
    try:
        c.poll()
        set_job(h, 1, state="waiting_funds", reason="no room")
        c.display(Poll(True, {}, frozenset({("site", 1, SHA)})))
        writes = len(h.world.writes())
        for _ in range(3):
            c.display(NO_POLL)
        assert len(h.world.writes()) == writes
    finally:
        c.close()


def test_a_position_change_updates_the_check(h):
    h.world.add(1)
    h.world.add(2, sha="d" * 40)
    c = h.started()
    try:
        c.poll()
        c.display(Poll(True, {}, frozenset({("site", 1, SHA), ("site", 2, "d" * 40)})))
        assert h.world.check("d" * 40)["output"]["summary"] == (
            "Position 2 in the queue."
        )
        set_job(h, 1, state="waiting_funds")
        c.display(NO_POLL)
        assert h.world.check("d" * 40)["output"]["summary"] == (
            "Position 1 in the queue."
        )
    finally:
        c.close()


# --- AC5: restart safety ------------------------------------------------------------

# simulated kills end their worker thread with an exception, by design
kills = pytest.mark.filterwarnings(
    "ignore::pytest.PytestUnhandledThreadExceptionWarning"
)


def restart(h, c):
    c.close()
    return h.started()


def objects(h, pr=1):
    return (len(h.world.comments[pr]), len(h.world.checks), len(h.world.reviews[pr]))


@kills
def test_killed_during_the_run_after_a_call_resumes_the_same_review(h):
    """Story 3.2: paused as interrupted, then claimed again on the next
    tick: same review id, same ceiling, one ledger account, one review."""
    h.world.add(1)
    h.launches.spend = True

    def kill(kw):
        raise Killed

    h.launches.during = kill
    c = h.started()
    cycle(c)
    first = h.job(1)
    assert first.state == JobState.RUNNING
    c = restart(h, c)
    try:
        job = h.job(1)
        assert (job.state, job.reason) == (
            JobState.PAUSED,
            "interrupted after spending",
        )
        assert "the review was interrupted" in h.world.body(1)
        shown = []
        h.launches.during = lambda kw: shown.append(h.world.body(1))
        cycle(c)
        assert len(h.launches.calls) == 2
        second = h.launches.calls[1]
        assert second["review_id"] == first.review_id
        assert float(second["budget_usd"]) == first.budget_usd  # no second budget
        assert second["resume"] is None  # no checkpoint: phase A again
        assert shown == [
            "Columba is reviewing `aaaaaaa`. Resumed (attempt 2). The Columba"
            " review check shows the current step.\n\n"
            f"<!-- columba:started head={SHA} -->"
        ]
        job = h.job(1)
        assert (job.state, job.review_id, job.resumes) == (
            JobState.DONE,
            first.review_id,
            1,
        )
        cycle(c)
        assert len(h.launches.calls) == 2
        assert objects(h) == (1, 1, 1)
        state = State(h.cfg.db_path)
        with closing(state.db):
            rows = state.db.execute("SELECT review_id FROM proxy_tokens").fetchall()
            assert [tuple(r) for r in rows] == [(first.review_id,)]
            report = stats.review_report(state.db, first.review_id)
        assert report[0].endswith(", 2 attempts")
        assert [line.split()[0] for line in report[2:-1]].count("resume") == 1
    finally:
        c.close()


def checkpointed(h, kw, head, *, session=None):
    """What a real launch leaves when the controller dies mid-session: its
    live review directory (story 7.5), recorded through `on_review_dir`,
    with its job.json."""
    root = h.cfg.state_dir.resolve() / "reviews" / f"{kw['review_id']}-x"
    (root / "attempts" / "1" / "out").mkdir(parents=True)
    (root / "session").mkdir()
    recorded = {
        "review_id": kw["review_id"],
        "base_sha": head.base_sha,
        "head_sha": head.head_sha,
        "attempt": 1,
    }
    (root / "job.json").write_text(json.dumps(recorded))
    kw["on_review_dir"](root)
    if session is not None:
        kw["on_session"](session)
    return root


@kills
def test_a_recorded_session_is_resumed_with_its_directory(h):
    h.world.add(1)
    h.launches.spend = True
    session = "11111111-2222-3333-4444-555555555555"

    def die_mid_review(kw):
        head = h.launches.calls[-1]["head"]
        root = checkpointed(h, kw, head, session=session)
        transcripts = root / "session" / "claude" / "projects" / "-review"
        transcripts.mkdir(parents=True)
        (transcripts / f"{session}.jsonl").write_text("{}\n")
        raise Killed

    h.launches.during = die_mid_review
    c = h.started()
    cycle(c)
    first = h.job(1)
    assert first.session_id == session
    c = restart(h, c)
    try:
        h.launches.during = None
        cycle(c)
        second = h.launches.calls[1]
        assert second["resume"] == launcher.Resume(Path(first.review_dir), session)
        assert h.job(1).state == JobState.DONE
        assert len(h.world.reviews[1]) == 1
    finally:
        c.close()


@kills
def test_killed_before_any_spend_runs_again_with_one_of_each(h):
    h.world.add(1)

    def kill(kw):
        raise Killed

    h.launches.during = kill
    c = h.started()
    cycle(c)
    h.launches.during = None
    c = restart(h, c)
    try:
        assert h.job(1).state == JobState.QUEUED
        cycle(c)
        assert h.job(1).state == JobState.DONE
        assert objects(h) == (1, 1, 1)
    finally:
        c.close()


@kills
def test_killed_after_the_review_was_posted_ends_done_after_restart(h, monkeypatch):
    h.world.add(1)
    h.launches.spend = True
    real = Scheduler._finish

    def killed(self, queue, claim, result=None, **kw):
        raise Killed

    monkeypatch.setattr(Scheduler, "_finish", killed)
    # the kill lands before finalization too
    monkeypatch.setattr(
        Publisher, "finalize", lambda self, *a, **k: (_ for _ in ()).throw(Killed())
    )
    c = h.started()
    cycle(c)
    assert h.job(1).state == JobState.RUNNING
    assert len(h.world.reviews[1]) == 1
    monkeypatch.setattr(Scheduler, "_finish", real)
    monkeypatch.undo()
    monkeypatch.setattr(launcher, "Docker", NoContainers)
    c = restart(h, c)
    try:
        job = h.job(1)
        assert job.state == JobState.DONE
        body = h.world.body(1)
        assert body.startswith(
            "Columba finished reviewing `aaaaaaa`: changes requested"
        )
        assert h.world.reviews[1][0]["html_url"] in body
        assert h.world.check()["conclusion"] == "failure"
        cycle(c)
        assert objects(h) == (1, 1, 1)
        assert len(h.launches.calls) == 1
    finally:
        c.close()


@kills
def test_an_uncertain_review_create_waits_for_a_later_iteration(h, monkeypatch):
    h.world.add(1)
    h.launches.spend = True
    h.world.fail_review_posts = 1

    def killed_while_waiting(self, *a, **k):
        raise Killed  # killed during the worker's retry wait

    c = h.started()
    monkeypatch.setattr(h.clock, "sleep", killed_while_waiting)
    c.sleep = h.clock.sleep
    cycle(c)
    monkeypatch.undo()
    monkeypatch.setattr(launcher, "Docker", NoContainers)
    c = restart(h, c)
    try:
        assert h.job(1).state == JobState.PAUSED  # create uncertain: wait
        assert h.world.reviews[1] == []
        h.world.reviews[1].append(
            {
                "id": 555,
                "user": BOT,
                "state": "COMMENTED",
                "commit_id": SHA,
                "body": f"x\n<!-- columba:head={SHA} -->",
                "html_url": URL.format(n=1, id=555),
            }
        )
        h.world.fake.on("GET", f"{REPO}/pulls/1/reviews/555", h.world.reviews[1][0])
        cycle(c)  # a later iteration, no restart
        assert h.job(1).state == JobState.DONE
        assert h.world.body(1).startswith("Columba finished reviewing")
        assert len(h.world.reviews[1]) == 1
    finally:
        c.close()


@kills
def test_a_held_record_found_after_a_restart_ends_held(h, monkeypatch):
    h.world.add(1)
    h.launches.spend = True
    h.launches.findings = result(finding(what="Mail person@private.test"))
    monkeypatch.setattr(
        Publisher, "_finalize", lambda self, *a, **k: (_ for _ in ()).throw(Killed())
    )
    c = h.started()
    cycle(c)
    monkeypatch.undo()
    monkeypatch.setattr(launcher, "Docker", NoContainers)
    c = restart(h, c)
    try:
        job = h.job(1)
        assert (job.state, job.reason) == (JobState.DONE, "result held")
        assert h.world.body(1).startswith("Columba did not publish its result")
        assert h.world.reviews[1] == []
    finally:
        c.close()


# --- AC6: concurrency -------------------------------------------------------------


@pytest.mark.parametrize("concurrency", [1, 2])
def test_reviews_run_side_by_side_up_to_the_concurrency(h, concurrency):
    h.cfg = replace(h.cfg, concurrency=concurrency)
    for n, sha in ((1, SHA), (2, "d" * 40), (3, "e" * 40)):
        h.world.add(n, sha=sha)
    h.launches.release = threading.Event()
    c = h.started()
    try:
        c.iteration()
        deadline = time.monotonic() + 5
        while len(h.launches.calls) < concurrency and time.monotonic() < deadline:
            time.sleep(0.01)
        time.sleep(0.1)
        assert len(h.launches.calls) == concurrency
        waiting = 3 - concurrency
        assert h.world.comments[3] == []  # only its check, until it starts
        assert h.world.check("e" * 40)["output"]["summary"] == (
            f"Position {waiting} in the queue."
        )
        h.launches.release.set()
        c.scheduler.wait()
        for _ in range(3):
            cycle(c)
        assert [j.state for j in h.jobs()] == [JobState.DONE] * 3
        assert h.launches.most == concurrency
    finally:
        h.launches.release.set()
        c.close()


# --- D3.2: the image ------------------------------------------------------------------


def test_a_stale_image_is_rebuilt_when_idle_and_a_failure_waits_an_hour(h):
    c = h.started()
    try:
        h.stale = lambda cfg: True
        c.iteration()
        assert len(h.built) == 1

        def broken(cfg):
            raise OSError("docker gone")

        c.build_image = broken
        c.iteration()
        c.build_image = lambda cfg: h.built.append(cfg)
        c.iteration()
        assert len(h.built) == 1  # not before an hour
        h.clock.now += 3601
        c.iteration()
        assert len(h.built) == 2
    finally:
        c.close()


# --- story 8.5: the stack, and incidents -----------------------------------------


class Alerts:
    """The issues of the alerts repo."""

    def __init__(self, fake):
        self.opened: list[dict] = []
        path = "/repos/acme/columba/issues"
        fake.on("GET", path, self.list)
        fake.on("POST", path, self.create)
        self.fake, self.path = fake, path

    def list(self, request):
        every = request.url.params["state"] == "all"
        return [i for i in self.opened if every or i["state"] == "open"]

    def create(self, request):
        issue = {
            "number": len(self.opened) + 1,
            "state": "open",
            "user": BOT,
            **json.loads(request.content),
        }
        if issue["title"] == last_poll.TITLE:  # story 9.3: its own tests below
            return httpx.Response(201, json=issue)
        self.opened.append(issue)
        self.fake.on("GET", f"{self.path}/{issue['number']}", lambda r: issue)
        return httpx.Response(201, json=issue)

    def titles(self):
        return [issue["title"] for issue in self.opened]


class Syncs:
    """A fake `stack.sync`: `error` makes it fail."""

    def __init__(self, h):
        self.h, self.calls, self.error = h, 0, None
        self.stale = True
        h.cfg = replace(h.cfg, e2e=replace(h.cfg.e2e, enabled=True))

    def started(self, **kwargs):
        return self.h.started(
            sync_stack=self, stack_is_stale=lambda cfg: self.stale, **kwargs
        )

    def __call__(self, cfg, app, *, on_step):
        self.calls += 1
        if self.error is not None:
            raise self.error
        self.stale = False


def test_a_stale_stack_is_synced_before_anything_is_claimed(h):
    h.world.add(1)
    syncs = Syncs(h)
    synced_first = []
    h.launches.during = lambda kw: synced_first.append(syncs.calls)
    c = syncs.started()
    try:
        cycle(c)
        assert synced_first == [1]
        cycle(c)
        assert syncs.calls == 1
    finally:
        c.close()


def test_no_stack_sync_while_a_review_runs_or_without_e2e(h):
    h.world.add(1)
    syncs = Syncs(h)
    syncs.stale = False
    h.launches.release = threading.Event()
    c = syncs.started()
    try:
        c.iteration()
        assert h.launches.entered.wait(10)
        syncs.stale = True
        c.iteration()
        assert syncs.calls == 0
        h.launches.release.set()
        c.scheduler.wait()
        c.cfg = replace(c.cfg, e2e=replace(c.cfg.e2e, enabled=False))
        c.refresh_stack()
        assert syncs.calls == 0
    finally:
        h.launches.release.set()
        c.close()


def test_a_failed_sync_waits_an_hour_and_is_told_after_a_day(h, fake):
    from columba.controller.stack import StackError, StackInUse

    alerts, syncs = Alerts(fake), Syncs(h)
    syncs.error = StackInUse("in use")
    c = syncs.started(now=h.clock.utc)
    try:
        c.iteration()
        c.iteration()
        assert syncs.calls == 2  # in use is no failure: asked again at once
        syncs.error = StackError("git fetch failed")
        c.iteration()
        c.iteration()
        assert syncs.calls == 3
        h.clock.now += 3601
        c.iteration()
        assert syncs.calls == 4 and alerts.opened == []
    finally:
        c.close()
    c = syncs.started(now=h.clock.utc)  # a restart does not start the day again
    try:
        for _ in range(3):
            h.clock.now += 12 * 3600
            c.iteration()
        assert alerts.titles() == ["Columba: the stack sync has been failing for a day"]
    finally:
        c.close()


def test_the_rules_plugins_are_synced_before_anything_is_claimed(h, monkeypatch):
    """Story 9.2 D1: with the stack's rules; a failure does not stop reviews."""
    from columba.controller.stack import StackError

    synced, at_launch = [], []

    def sync(cfg):
        synced.append(cfg.review.plugins)
        raise StackError("git clone failed")

    monkeypatch.setattr("columba.controller.plugins.sync", sync)
    review = replace(h.cfg.review, plugins=("code-rules",))
    h.cfg = replace(h.cfg, review=review)
    h.launches.during = lambda kw: at_launch.append(len(synced))
    h.world.add(1)
    c = h.started()
    try:
        cycle(c)
        cycle(c)
        assert synced == [("code-rules",)] and at_launch == [1]
    finally:
        c.close()


def test_an_image_build_failing_for_a_day_is_told(h, fake):
    alerts = Alerts(fake)
    h.stale = lambda cfg: True
    c = h.started(now=h.clock.utc)

    def broken(cfg):
        raise OSError("docker gone")

    c.build_image = broken
    try:
        c.iteration()
        h.clock.now += 25 * 3600
        c.iteration()
        assert alerts.titles() == [
            "Columba: the image build has been failing for a day"
        ]
    finally:
        c.close()


def base_step_failed(h):
    """What the launcher leaves for a review whose copy failed at the base
    while scratch was ready (the first live week's record)."""
    from tests.test_incidents import BASE_FAILED

    data = json.loads(json.dumps(BASE_FAILED))
    data["databases"]["anon"] |= {"step": "catch_up", "module": "site_mod"}
    collected = h.tmp_path / "collected"
    collected.mkdir(exist_ok=True)
    (collected / "env-status.json").write_text(json.dumps(data))


def test_a_failed_base_step_opens_one_issue_for_every_review_it_hits(h, fake):
    alerts = Alerts(fake)
    h.launches.during = lambda kw: base_step_failed(h)
    h.world.add(1)
    h.world.add(2, NEW)
    c = h.started()
    try:
        for _ in range(3):
            cycle(c)
        assert [h.job(1).state, h.job(2, NEW).state] == [JobState.DONE] * 2
        (issue,) = alerts.opened
        assert "`catch_up`" in issue["body"] and "`site_mod`" in issue["body"]
        issue["state"] = "closed"
        h.world.move(1, "d" * 40)
        cycle(c)
        assert len(alerts.opened) == 2
    finally:
        c.close()


def test_a_stopped_review_raises_nothing(h, fake):
    alerts = Alerts(fake)
    h.launches.during = lambda kw: base_step_failed(h)
    h.launches.outcome = "stopped"
    h.world.add(1)
    c = h.started()
    try:
        cycle(c)
        assert len(h.launches.calls) == 1 and alerts.opened == []
    finally:
        c.close()


@pytest.mark.parametrize("when", ["preparing", "finished", "closed"])
def test_a_review_cancelled_meanwhile_raises_nothing(h, fake, when):
    """Gate 8.5, 3: cancelled while its environment was prepared, or after
    its container finished; `closed`: the PR's closing is first seen by the
    check before publication."""
    alerts = Alerts(fake)

    def cancel():
        h.world.prs[1]["state"] = "closed"
        if when != "closed":
            state = State(h.cfg.db_path)
            with closing(state.db):
                Queue(state).cancel_pr("site", 1, "PR closed")

    def launch(head, cfg, **kw):
        if when == "preparing":
            cancel()
            raise launcher.EnvironmentFailed("environment failed (PgError)")
        result = h.launches(head, cfg, **kw)
        assert result.outcome == "ok"
        base_step_failed(h)
        cancel()
        return result

    h.world.add(1)
    c = h.started(launch=launch)
    try:
        cycle(c)
        assert h.world.reviews[1] == [] and alerts.opened == []
    finally:
        c.close()


def test_an_environment_that_cannot_be_prepared_is_told(h, fake):
    alerts = Alerts(fake)

    def launch(head, cfg, **kw):
        raise launcher.EnvironmentFailed("environment failed (PgError)")

    h.world.add(1)
    c = h.started(launch=launch)
    try:
        cycle(c)
        (issue,) = alerts.opened
        assert "environment failed (PgError)" in issue["body"]
    finally:
        c.close()


def test_an_alerts_repo_that_fails_never_stops_the_review(h, fake):
    fake.on("GET", "/repos/acme/columba/issues", 500)
    h.launches.during = lambda kw: base_step_failed(h)
    h.world.add(1)
    c = h.started()
    try:
        cycle(c)
        assert h.job(1).state == JobState.DONE
    finally:
        c.close()


# --- story 9.3: the sign of life ----------------------------------------------------


def signs_at(monkeypatch):
    """The times at which the controller leaves a sign of life."""
    times = []
    monkeypatch.setattr(
        incidents, "sign_of_life", lambda cfg, app, polled_at: times.append(polled_at)
    )
    return times


def test_a_sign_of_life_at_most_every_half_hour(h, monkeypatch):
    times = signs_at(monkeypatch)
    c = h.started(now=h.clock.utc)
    try:
        start = h.clock.utc()
        for _ in range(31):  # an hour of polls
            c.iteration()
            h.clock.now += 120
    finally:
        c.close()
    assert [t - start for t in times] == [timedelta(minutes=m) for m in (0, 30, 60)]


def test_no_sign_of_life_after_a_failed_poll_or_outside_live_mode(h, fake, monkeypatch):
    times = signs_at(monkeypatch)
    c = h.started()
    try:
        pulls = fake.routes[("GET", f"{REPO}/pulls")]
        fake.on("GET", f"{REPO}/pulls", 500)
        assert not c.iteration().ok
        c.close()
        assert times == []
        fake.on("GET", f"{REPO}/pulls", pulls)
        c = h.started()
        assert c.iteration().ok
    finally:
        c.close()
    assert len(times) == 1
    h.cfg = replace(h.cfg, mode="dry-run")
    c = h.started()
    try:
        assert c.iteration().ok
    finally:
        c.close()
    assert len(times) == 1


def test_a_sign_of_life_that_cannot_be_written_never_stops_the_poll(h, fake, caplog):
    """GitHub refuses it: logged, tried again half an hour later only."""
    issues = "/repos/acme/columba/issues"
    fake.on("GET", issues, [])
    fake.on("POST", issues, 500)
    h.world.add(1)
    c = h.started()
    try:
        poll = cycle(c)
        assert poll.ok and h.job(1).state == JobState.DONE
        c.signing.join(10)
        assert "sign of life failed: GitHub HTTP 500" in caplog.text
        c.iteration()
        c.signing.join(10)
        assert len(fake.calls("POST", issues)) == 1
        h.clock.now += 30 * 60
        c.iteration()
        c.signing.join(10)
        assert len(fake.calls("POST", issues)) == 2
    finally:
        c.close()


@pytest.mark.parametrize("held", ["slow", "rate limited"])
def test_a_held_up_sign_of_life_delays_neither_polls_nor_reviews(
    h, fake, rsa_key, held
):
    """GitHub does not answer it, or tells it to wait a minute: the polls, the
    review and its publication go on meanwhile, and no second one starts."""
    issues = "/repos/acme/columba/issues"
    waiting, release = threading.Event(), threading.Event()

    def wait():
        waiting.set()
        assert release.wait(20), "nothing went on meanwhile"

    def create(request):
        if held == "slow":
            wait()
        return httpx.Response(429, json={"message": "wait"})

    fake.on("GET", issues, [])
    fake.on("POST", issues, create)
    h.app = GitHubApp(
        app_id=42,
        org="acme",
        private_key=rsa_key[1],
        scopes=role_scopes(h.cfg),
        http=fake.http(),
        sleep=lambda seconds: wait() if seconds >= 60 else None,
    )
    h.world.add(1)
    c = h.started()
    try:
        assert cycle(c).ok
        assert waiting.wait(5) and not release.is_set()
        assert len(h.world.reviews[1]) == 1 and h.job(1).state == JobState.DONE
        h.clock.now += 31 * 60
        h.world.add(2, NEW)
        assert cycle(c).ok
        assert len(h.world.reviews[2]) == 1
        assert len(fake.calls("POST", issues)) == 1 and c.signing.is_alive()
    finally:
        release.set()
        c.close()


def test_the_spend_alert_runs_every_iteration_even_with_an_empty_queue(h, fake):
    alerts = Alerts(fake)
    state = State(h.cfg.db_path)
    with closing(state.db), state.db:
        state.db.execute(
            "INSERT INTO calls (review_id, endpoint, state, started_at, cost_usd)"
            " VALUES ('r', '/v1/messages', 'settled', ?, 190)",
            (datetime.now(UTC).isoformat(),),
        )
    c = h.started()
    try:
        c.iteration()
        c.iteration()
        assert len(alerts.opened) == 1 and "75%" in alerts.titles()[0]
        assert not (h.cfg.state_dir / "alerts").exists()
    finally:
        c.close()


def test_the_worker_keeps_no_connection_across_threads(h):
    """Gate: sqlite3 connections never cross threads (D6)."""
    h.world.add(1)
    h.launches.during = lambda kw: [kw["should_stop"]() for _ in range(3)]
    c = h.started()
    try:
        cycle(c)
        assert h.job(1).state == JobState.DONE
    except sqlite3.ProgrammingError:  # pragma: no cover
        pytest.fail("a connection crossed threads")
    finally:
        c.close()


def test_readme_documents_the_controller():
    root = Path(__file__).resolve().parents[1]
    assert "docs/operations.md" in (root / "README.md").read_text()
    text = (root / "docs" / "operations.md").read_text()
    section = text.split("## Run the controller", 1)[1].split("\n## ", 1)[0]
    for needle in ("columba run", "--once", "live_prs", "SIGTERM", "dry-run", "alerts"):
        assert needle in section, needle


# --- gate 1.6 r1 -----------------------------------------------------------------


def test_gate_4_a_transient_proof_read_before_launch_requeues(h):
    h.world.add(1)
    c = h.started()
    try:
        c.poll()
        h.world.fail_activity = 1
        c.scheduler.tick()
        c.scheduler.wait()
        job = h.job(1)
        assert (job.state, job.review_id) == (JobState.QUEUED, None)
        assert h.launches.calls == []
    finally:
        c.close()


def test_gate_4_a_transient_proof_read_after_a_spent_launch_is_retried(h):
    h.world.add(1)
    h.launches.spend = True
    h.launches.during = lambda kw: setattr(h.world, "fail_activity", 1)
    c = h.started()
    try:
        cycle(c)
        assert h.job(1).state == JobState.DONE
        assert len(h.world.reviews[1]) == 1
        assert h.clock.now > 0  # it waited, then proved the head again
    finally:
        c.close()


def test_gate_4_a_retried_proof_must_still_hold(h):
    h.world.add(1)
    h.launches.spend = True

    def during(kw):
        h.world.fail_activity = 1
        h.world.pusher[1] = "mallory"  # the next, completed check fails

    h.launches.during = during
    c = h.started()
    try:
        cycle(c)
        job = h.job(1)
        assert job.state == JobState.FAILED and "mallory" in job.reason
        assert h.world.reviews[1] == []
    finally:
        c.close()


def test_gate_6_a_sigterm_during_the_approval_read_starts_no_review(h, fake):
    h.cfg = replace(h.cfg, github=replace(h.cfg.github, gate_approvers=("Noe",)))
    h.world.add(1)
    signalled = []

    def comments(request):
        if not signalled:  # the scheduler's approval read comes first
            signalled.append(True)
            signal.raise_signal(signal.SIGTERM)  # through cmd_run's handler
        return list(h.world.comments[1])

    fake.on("GET", f"{REPO}/issues/1/comments", comments)
    assert cli.cmd_run(h.cfg, True, controller=h.controller()) == 0
    assert signalled and h.launches.calls == []
    job = h.job(1)
    assert (job.state, job.review_id) == (JobState.QUEUED, None)


def test_gate_8_the_check_follows_the_job_state(h):
    h.world.add(1)
    c = h.started()
    try:
        c.poll()
        c.display(Poll(True, {}, frozenset({("site", 1, SHA)})))
        assert h.world.check()["output"]["title"] == "Queued"

        def title():
            c.display(NO_POLL)
            return h.world.check()["status"], h.world.check()["output"]["title"]

        set_job(h, 1, state="waiting_funds")
        assert title() == ("queued", "Waiting for budget")
        set_job(h, 1, state="waiting_ok")
        assert title() == ("queued", "Waiting for approval")
        set_job(h, 1, state="running", review_id="r-1", budget_usd=1.53)
        assert title() == ("in_progress", "Running")
        # the worker's page on the check
        h.world.check()["output"] = {"title": "Testing the changes", "summary": "x"}
        writes = len(h.world.writes())
        assert title() == ("in_progress", "Testing the changes")  # kept
        assert len(h.world.writes()) == writes
        set_job(h, 1, state="paused")
        assert title() == ("queued", "Paused")
        assert "interrupted" in h.world.check()["output"]["summary"]
        # a page that lands after its review stopped: the next round corrects it
        h.world.check().update(status="in_progress", output={"title": "Testing"})
        assert title() == ("queued", "Paused")
    finally:
        c.close()


def _visible_review(h, n=1, review_id=999):
    review = {
        "id": review_id,
        "user": BOT,
        "state": "COMMENTED",
        "commit_id": SHA,
        "body": f"x\n<!-- columba:head={SHA} -->",
        "html_url": URL.format(n=n, id=review_id),
    }
    h.world.reviews[n].append(review)
    h.world.fake.on("GET", f"{REPO}/pulls/{n}/reviews/{review_id}", review)


@kills
def test_gate_1_a_crash_after_finalization_still_ends_done(h, monkeypatch):
    h.world.add(1)
    h.launches.spend = True

    def killed(self, *a, **k):
        raise Killed

    monkeypatch.setattr(Scheduler, "_finish", killed)
    c = h.started()
    cycle(c)
    monkeypatch.undo()
    monkeypatch.setattr(launcher, "Docker", NoContainers)
    assert h.job(1).state == JobState.RUNNING
    assert h.world.body(1).startswith("Columba finished reviewing")  # final
    c = restart(h, c)
    try:
        cycle(c)
        assert h.job(1).state == JobState.DONE
        assert objects(h) == (1, 1, 1)
    finally:
        c.close()


@kills
def test_gate_2_a_read_error_at_startup_keeps_the_reconciliation(h, fake, monkeypatch):
    h.world.add(1)
    h.launches.spend = True
    monkeypatch.setattr(
        Publisher, "finalize", lambda self, *a, **k: (_ for _ in ()).throw(Killed())
    )
    c = h.started()
    cycle(c)
    monkeypatch.undo()
    monkeypatch.setattr(launcher, "Docker", NoContainers)
    assert len(h.world.reviews[1]) == 1
    c.close()
    fake.on("GET", f"{REPO}/pulls/1", 503)  # the startup read fails
    c = h.started()
    try:
        assert h.job(1).state == JobState.PAUSED
        fake.on("GET", f"{REPO}/pulls/1", lambda r: h.world.prs[1])
        cycle(c)
        cycle(c)
        assert h.job(1).state == JobState.DONE
        assert h.world.body(1).startswith("Columba finished reviewing")
        assert objects(h) == (1, 1, 1)
    finally:
        c.close()


def test_gate_3_a_held_result_never_shows_a_verdict(h, monkeypatch):
    h.world.add(1)
    h.launches.findings = result(finding(what="Mail person@private.test"))
    real = Publisher._save_check_state
    failed = []

    def flaky(self, head, state):
        if self.held_record(head) and not failed:
            failed.append(True)
            raise OSError("disk hiccup")
        return real(self, head, state)

    monkeypatch.setattr(Publisher, "_save_check_state", flaky)
    c = h.started()
    try:
        cycle(c)
        assert failed
        assert h.job(1).state == JobState.DONE
        assert h.world.reviews[1] == []
        assert h.world.body(1).startswith("Columba did not publish its result")
        check = h.world.check()
        assert (check["conclusion"], check["output"]["title"]) == (
            "neutral",
            "No verdict: result held",
        )
    finally:
        c.close()


def test_gate_5_a_cleanup_warning_does_not_stop_the_reconciliation(h):
    h.world.add(1)
    h.world.fail_review_posts = 100
    h.launches.cleanup = ("github_token_not_revoked",)
    c = h.started()
    try:
        cycle(c)
        job = h.job(1)
        assert job.state == JobState.FAILED
        assert job.reason.startswith("publication failed")
        assert "github token expires on its own" in job.reason
        _visible_review(h)
        cycle(c)
        assert h.job(1).state == JobState.DONE
        assert URL.format(n=1, id=999) in h.world.body(1)
    finally:
        c.close()


def test_gate_3_a_hold_waits_for_a_review_create_in_doubt(h):
    h.world.add(1)
    h.world.fail_review_posts = 100
    c = h.started()
    try:
        cycle(c)  # the window ends with the last create still in doubt
        head = c._head(h.job(1), NO_POLL, {})
        c.publisher._store_findings(head, result(finding()), live=True, held=True)
        cycle(c)
        assert h.job(1).state == JobState.FAILED  # in doubt: not decided yet
        assert "Columba is reviewing" in h.world.body(1)
        h.clock.now += 11 * 60  # the doubt ends: no review
        cycle(c)
        job = h.job(1)
        assert (job.state, job.reason) == (JobState.DONE, "result held")
        assert h.world.body(1).startswith("Columba did not publish its result")
        assert h.world.check()["conclusion"] == "neutral"
        assert h.world.reviews[1] == []
    finally:
        c.close()


# --- gate 1.6 r2: a transient proof read fails the whole poll ------------------


def test_gate_r2_a_transient_proof_read_fails_the_poll_and_changes_nothing(h):
    h.world.add(1)
    c = h.started()
    try:
        assert c.poll().ok
        assert h.job(1).state == JobState.QUEUED
        h.world.prs[1]["state"] = "closed"  # would cancel its job
        h.world.add(2, sha="d" * 40)  # valid proof: would get a job
        h.world.add(3, sha="e" * 40)
        h.world.unreachable_activity.add(3)
        before = h.jobs()
        poll = c.poll()
        assert not poll.ok and poll.creatable == frozenset()
        assert h.jobs() == before
        state = State(h.cfg.db_path)
        with closing(state.db):
            row = state.db.execute(
                "SELECT ok, error FROM polls ORDER BY id DESC LIMIT 1"
            ).fetchone()
        assert row["ok"] == 0 and "push history unreadable" in row["error"]
    finally:
        c.close()


# --- story 2.6: the phase timing ---------------------------------------------------


def test_phase_rows_and_the_wall_time(h):
    h.world.add(1)
    assert h.controller().run(once=True) == 0
    job = h.job(1)
    state = State(h.cfg.db_path)
    with closing(state.db):
        found = state.db.execute(
            "SELECT phase, started_at, finished_at, outcome FROM phases"
            " WHERE review_id = ? ORDER BY id",
            (job.review_id,),
        ).fetchall()
    assert [(row[0], row[3]) for row in found] == [
        ("queue", "ok"),
        ("check", "ok"),
        ("publish", "ok"),
    ]
    assert (found[0][1], found[0][2]) == (job.enqueued_at, job.started_at)
    (review,) = h.world.reviews[1]
    assert re.search(r", [0-9]+ s$", review["body"].splitlines()[-3])


@kills
def test_a_restart_finalizes_with_the_stored_verdict(h, monkeypatch):
    h.world.add(1)
    h.launches.spend = True
    h.launches.findings = result(finding())  # stored: changes requested
    real = Scheduler._finish

    def killed(self, queue, claim, result=None, **kw):
        raise Killed

    monkeypatch.setattr(Scheduler, "_finish", killed)
    monkeypatch.setattr(
        Publisher, "finalize", lambda self, *a, **k: (_ for _ in ()).throw(Killed())
    )
    c = h.started()
    cycle(c)
    assert h.job(1).state == JobState.RUNNING
    assert len(h.world.reviews[1]) == 1
    monkeypatch.setattr(Scheduler, "_finish", real)
    monkeypatch.undo()
    monkeypatch.setattr(launcher, "Docker", NoContainers)
    c = restart(h, c)
    try:
        assert h.job(1).state == JobState.DONE
        assert h.world.body(1).startswith(
            "Columba finished reviewing `aaaaaaa`: changes requested"
        )
        assert h.world.check()["conclusion"] == "failure"
    finally:
        c.close()


@kills
def test_an_archive_without_a_stored_verdict_keeps_its_old_conclusion(h, monkeypatch):
    """Astra gate, finding 2: an archive made before verdicts were stored
    is finalized by the rule it was posted under, so a Should fix only,
    fully covered review stays "No blocking issues"."""
    h.world.add(1)
    h.launches.spend = True
    h.launches.findings = result(
        finding(level="should_fix"),
        coverage=[{"area": "(root)", "status": "reviewed"}],
    )
    real = Scheduler._finish

    def killed(self, queue, claim, result=None, **kw):
        raise Killed

    monkeypatch.setattr(Scheduler, "_finish", killed)
    monkeypatch.setattr(
        Publisher, "finalize", lambda self, *a, **k: (_ for _ in ()).throw(Killed())
    )
    c = h.started()
    cycle(c)
    assert len(h.world.reviews[1]) == 1
    stored = [*h.tmp_path.rglob("verdict.json"), *h.cfg.state_dir.rglob("verdict.json")]
    assert stored
    for path in stored:
        path.unlink(missing_ok=True)
    monkeypatch.setattr(Scheduler, "_finish", real)
    monkeypatch.undo()
    monkeypatch.setattr(launcher, "Docker", NoContainers)
    c = restart(h, c)
    try:
        assert h.job(1).state == JobState.DONE
        assert h.world.body(1).startswith(
            "Columba finished reviewing `aaaaaaa`: no blocking issues"
        )
        assert h.world.check()["conclusion"] == "success"
    finally:
        c.close()


def test_a_failed_publication_closes_the_publish_phase_failed(h, monkeypatch):
    from columba.controller.publisher import Outcome

    monkeypatch.setattr(
        Publisher, "publish_review", lambda self, *a, **k: Outcome.INVALID
    )
    h.world.add(1)
    assert h.controller().run(once=True) == 0
    job = h.job(1)
    assert job.state == JobState.FAILED
    state = State(h.cfg.db_path)
    with closing(state.db):
        found = dict(
            state.db.execute(
                "SELECT phase, outcome FROM phases WHERE review_id = ?",
                (job.review_id,),
            ).fetchall()
        )
    assert found["publish"] == "failed" and found["check"] == "ok"


# --- story 3.1: coverage completed from the triage, fan-out rendering -------------


def test_a_triage_area_the_review_left_out_is_published_as_not_reviewed(h):
    h.world.add(1)  # one changed file, a.py: the area (root)
    h.launches.findings = result()  # no finding; its coverage names "checkout"
    assert h.controller().run(once=True) == 0
    (review,) = h.world.reviews[1]
    body = review["body"]
    assert body.startswith("**No verdict** on `aaaaaaa`: coverage incomplete.")
    assert "| (root) | not_reviewed | not reported by the review |" in body
    assert "| checkout |" not in body  # no fan-out: incomplete areas only
    archived = h.cfg.state_dir / "findings" / "site" / "1" / SHA / "findings.json"
    assert json.loads(archived.read_text())["coverage"][-1]["area"] == "(root)"


def test_a_fanned_out_review_publishes_coverage_for_every_area(h):
    h.world.add(1, changed_files=3)
    files = [
        {"filename": f"{name}/x.py", "status": "added", "additions": 40, "deletions": 0}
        for name in ("crm", "sale", "stock")
    ]
    h.world.fake.on("GET", f"{REPO}/pulls/1/files", files)
    h.launches.findings = result(
        coverage=[
            {"area": "crm", "status": "reviewed"},
            {"area": "sale", "status": "reviewed"},
            {"area": "stock", "status": "reviewed"},
        ]
    )
    assert h.controller().run(once=True) == 0
    assert h.job(1).triage["fan_out"] is True
    assert len(h.launches.calls[0]["triage"]["children"]) == 3
    (review,) = h.world.reviews[1]
    body = review["body"]
    assert body.startswith("**No blocking issues** on `aaaaaaa`.")
    for name in ("crm", "sale", "stock"):
        assert f"| {name} | reviewed |" in body


# --- story 3.4: controller reasons and questions ---------------------------------


def test_critical_paths_and_changed_agent_docs_ask_for_a_human(h):
    h.world.add(1, changed_files=2)
    files = [
        {"filename": name, "status": "modified", "additions": 2, "deletions": 0}
        for name in ("AGENTS.md", "crm/security/ir.model.access.csv")
    ]
    h.world.fake.on("GET", f"{REPO}/pulls/1/files", files)
    h.launches.findings = result(
        coverage=[
            {"area": "(root)", "status": "reviewed"},
            {"area": "crm", "status": "reviewed"},
        ],
        human_needed=[{"reason": "Confirm who may read claims.", "kind": "decision"}],
    )
    assert h.controller().run(once=True) == 0
    assert h.job(1).triage["agent_docs_changed"] == ["AGENTS.md"]
    (review,) = h.world.reviews[1]
    headline, body = review["body"].split("\n\n", 1)
    assert headline == "**No blocking issues** on `aaaaaaa`."
    assert body.startswith(
        "### Human review needed before merge\n\n"
        "- The PR changes the repo's agent instructions: `AGENTS.md`.\n"
        "- The PR changes access rules.\n"
        "- Confirm who may read claims.\n"
    )


def test_a_recorded_tour_edit_asks_for_a_human_after_the_agent_docs(h):
    """Story 5.4 D3: `tour_edits` is read from the review's recorded
    job.json (the queue row does not have it)."""
    h.world.add(1, changed_files=2)
    files = [
        {"filename": name, "status": "modified", "additions": 2, "deletions": 0}
        for name in ("AGENTS.md", "site/static/tests/tours/flow.js")
    ]
    h.world.fake.on("GET", f"{REPO}/pulls/1/files", files)
    h.launches.findings = result(
        coverage=[
            {"area": "(root)", "status": "reviewed"},
            {"area": "site", "status": "reviewed"},
        ]
    )
    # The fake launcher freezes into <tmp>/frozen/<review id>: its parent
    # stands for the review directory.
    (h.tmp_path / "frozen").mkdir()
    (h.tmp_path / "frozen" / "job.json").write_text(
        json.dumps({"triage": {"tour_edits": ["site/static/tests/tours/flow.js"]}})
    )
    assert h.controller().run(once=True) == 0
    assert "tour_edits" not in h.job(1).triage
    assert h.job(1).triage["tests_changed"] == [
        {
            "path": "site/static/tests/tours/flow.js",
            "module": "site",
            "status": "modified",
        }
    ]
    (review,) = h.world.reviews[1]
    _, body = review["body"].split("\n\n", 1)
    assert body.startswith(
        "### Human review needed before merge\n\n"
        "- The PR changes the repo's agent instructions: `AGENTS.md`.\n"
        "- The pull request changes the steps of an existing tour"
        " test (`site/static/tests/tours/flow.js`). A tour that passes may no"
        " longer test what it did.\n"
    )


def test_a_question_that_points_nowhere_is_dropped_and_logged(h, caplog):
    h.world.add(1)  # a.py
    h.launches.findings = result(
        coverage=[{"area": "(root)", "status": "reviewed"}],
        questions=[{"path": "a.py", "line": 999, "question": "Who owns it?"}],
    )
    with caplog.at_level(logging.WARNING, logger="columba.controller.loop"):
        assert h.controller().run(once=True) == 0
    (review,) = h.world.reviews[1]
    body = review["body"]
    assert "Who owns it?" not in body
    assert "No human review needed before merge." in body
    assert "### Coverage" not in body
    assert body.startswith("**No blocking issues** on `aaaaaaa`.")
    assert "dropped 1 question(s) that name no line" in caplog.text


# --- story 3.3: a new head reviewed from the delta ---------------------------------


@pytest.mark.parametrize("omit_status", [False, True])
def test_a_second_head_is_launched_as_a_delta_with_the_first_findings(h, omit_status):
    """Two heads in a row: the second's triage compares with the first,
    prices the delta, mounts the first's archived findings and publishes
    what became of them; the area the delta left alone keeps its review."""
    h.world.add(1, changed_files=2)
    files = [
        {"filename": name, "status": "modified", "additions": 40, "deletions": 0}
        for name in ("crm/b.py", "sale/a.py")
    ]
    h.world.fake.on("GET", f"{REPO}/pulls/1/files", files)
    amount = finding(path="sale/a.py", line=3, area="sale")
    wrapper = finding(title="Missing translation", path="crm/b.py", line=5)
    h.launches.findings = result(
        amount,
        wrapper,
        coverage=[
            {"area": "crm", "status": "reviewed"},
            {"area": "sale", "status": "reviewed"},
        ],
    )
    c = h.started()
    try:
        cycle(c)
        first = h.job(1)
        assert first.state == JobState.DONE and "previous" not in first.triage

        h.world.move(1, NEW)
        compare = {
            "status": "ahead",
            "files": [
                {"filename": n, "status": "modified", "additions": 4, "deletions": 1}
                for n in ("sale/a.py", "base_only/merged.py")
            ],
        }
        h.world.fake.on("GET", f"{REPO}/compare/{SHA}...{NEW}", compare)
        h.launches.findings = result(
            {**wrapper, "line": 6},
            schema_version=4,
            coverage=[{"area": "sale", "status": "reviewed"}],
            previous={
                "head_sha": SHA,
                "findings": [
                    {"title": amount["title"], "path": "sale/a.py", "status": "fixed"},
                    {
                        "title": "Missing translation",
                        "path": "crm/b.py",
                        "status": "still_present",
                    },
                ],
            },
            rechecked=["sale"],
        )
        if omit_status:
            h.launches.findings["previous"]["findings"].pop()
            h.launches.findings["findings"].clear()
        cycle(c)
    finally:
        c.close()
    second = h.job(1, NEW)
    if omit_status:
        assert second.state == JobState.FAILED
        assert len(h.world.reviews[1]) == 1
        assert not (h.tmp_path / "frozen" / second.review_id / "verdict.json").exists()
        return
    assert second.state == JobState.DONE
    assert second.triage["previous"]["head_sha"] == SHA
    assert [f["path"] for f in second.triage["delta"]["files"]] == ["sale/a.py"]
    assert second.estimate_usd == first.estimate_usd == 0.66  # full review cap
    call = h.launches.calls[1]
    assert call["triage"]["previous"]["findings_path"] == (
        "/review/previous/findings.json"
    )
    archive = h.cfg.state_dir / "findings" / "site" / "1"
    assert call["previous_findings"] == json.loads(
        (archive / SHA / "findings.json").read_text()
    )
    assert "previous_findings" not in h.launches.calls[0] or (
        h.launches.calls[0]["previous_findings"] is None
    )
    body = h.world.reviews[1][1]["body"]
    assert (
        "Since the last review of `aaaaaaa`: 1 fixed, 1 still present,"
        " 0 no longer applicable. Re-checked in full: sale."
    ) in body
    carried = json.loads((archive / NEW / "findings.json").read_text())["coverage"]
    assert carried[-1] == {
        "area": "crm",
        "status": "reviewed",
        "note": "unchanged since aaaaaaa",
    }


@pytest.mark.parametrize("prior_status", ["reviewed", "partial"])
def test_an_empty_delta_completes_coverage_before_the_verdict(h, prior_status):
    h.world.add(1)
    h.launches.findings = result(coverage=[{"area": "(root)", "status": prior_status}])
    c = h.started()
    try:
        cycle(c)
        h.world.move(1, NEW)
        h.world.fake.on(
            "GET", f"{REPO}/compare/{SHA}...{NEW}", {"status": "ahead", "files": []}
        )
        h.launches.findings = result(
            schema_version=4, coverage=[], previous={"head_sha": SHA, "findings": []}
        )
        cycle(c)
    finally:
        c.close()

    assert h.job(1, NEW).state == JobState.DONE
    headline = h.world.reviews[1][1]["body"].splitlines()[0]
    archive = h.cfg.state_dir / "findings" / "site" / "1" / NEW / "findings.json"
    (coverage,) = json.loads(archive.read_text())["coverage"]
    assert coverage["area"] == "(root)"
    if prior_status == "reviewed":
        assert coverage["status"] == "reviewed"
        assert coverage["note"] == "unchanged since aaaaaaa"
        assert "No blocking issues" in headline
    else:
        assert coverage["status"] == "not_reviewed"
        assert "No verdict** on `ccccccc`: coverage incomplete" in headline


def test_a_rewritten_history_gets_a_full_review_that_says_so(h):
    h.world.add(1)
    h.launches.findings = result(coverage=[{"area": "(root)", "status": "reviewed"}])
    c = h.started()
    try:
        cycle(c)
        h.world.move(1, NEW)
        h.world.fake.on(
            "GET", f"{REPO}/compare/{SHA}...{NEW}", {"status": "diverged", "files": []}
        )
        h.launches.findings |= {
            "schema_version": 4,
            "previous": {"head_sha": SHA, "findings": []},
        }
        cycle(c)
    finally:
        c.close()
    job = h.job(1, NEW)
    assert job.triage["full_review"]["reason"] == "history_rewritten"
    assert h.launches.calls[1]["previous_findings"]["head_sha"] == SHA
    body = h.world.reviews[1][1]["body"]
    assert body.splitlines()[2] == (
        "Reviewed in full because the branch history was rewritten since `aaaaaaa`."
        " Since that review: 0 fixed, 0 still present, 0 no longer applicable."
    )


# --- story 8.7: the description, the answers and the previous findings --------------


def _answer(h, body="Accepted: we deploy at night."):
    """A thread of Columba's on PR 1, and a colleague's reply to it."""
    h.world.threads[1] = [
        {"id": 5, "user": BOT, "path": "a.py", "body": "**Lost session** (x)"},
        {
            "id": 6,
            "in_reply_to_id": 5,
            "user": {"login": "person", "type": "User"},
            "body": body,
            "created_at": "2026-12-09T13:57:00Z",
        },
    ]


def _given(h, kw):
    """What `launcher.prepare()` writes of the inputs, where the fake
    launch's frozen results have their review directory."""
    root = h.tmp_path / "frozen"
    (root / "previous").mkdir(parents=True, exist_ok=True)
    answers = json.dumps(kw["inputs"].answers)
    (root / "previous" / "answers.json").write_text(answers)
    (root / "job.json").write_text("{}")


def _rewritten(h, level, *, answered=True, answer=_answer):
    """A published review with one finding, then a rebase whose review
    declines it."""
    lost = finding(title="Lost session", path="a.py", line=2, level=level)
    covered = [{"area": "(root)", "status": "reviewed"}]
    h.world.add(1, body="Stage runs `.39`.")
    h.launches.findings = result(lost, coverage=covered)
    h.launches.during = lambda kw: _given(h, kw)
    c = h.started()
    try:
        cycle(c)
        if answered:
            answer(h)
        h.world.move(1, NEW)
        compare = {"status": "diverged", "files": []}
        h.world.fake.on("GET", f"{REPO}/compare/{SHA}...{NEW}", compare)
        status = {"status": "declined", "reason": "The deploy is at night"}
        previous = [{"title": "Lost session", "path": "a.py", **status}]
        h.launches.findings = result(
            schema_version=4,
            coverage=covered,
            previous={"head_sha": SHA, "findings": previous},
        )
        cycle(c)
    finally:
        c.close()
    return h.job(1, NEW)


def test_after_a_rebase_a_trade_off_is_declined_once(h):
    assert _rewritten(h, "should_fix").state == JobState.DONE
    first, second = (call["inputs"] for call in h.launches.calls)
    assert first.description == second.description == "Stage runs `.39`."
    assert first.answers == () and first.declined == ()
    (entry,) = second.answers
    assert entry["answers"][0]["text"] == "Accepted: we deploy at night."
    body = h.world.reviews[1][1]["body"]
    assert "**No blocking issues**" in body.splitlines()[0]
    assert "- Declined: Lost session (`a.py`). The deploy is at night.\n" in body
    assert "Accepted: we deploy" not in body

    # the review after it is told, though its previous findings do not say so
    h.world.move(1, NEWER)
    compare = {"status": "ahead", "files": []}
    h.world.fake.on("GET", f"{REPO}/compare/{NEW}...{NEWER}", compare)
    assert h.controller().run(once=True) == 0
    assert h.launches.calls[2]["previous_findings"]["findings"] == []
    assert h.launches.calls[2]["inputs"].declined == (
        {
            "title": "Lost session",
            "path": "a.py",
            "reason": "The deploy is at night",
        },
    )


def test_an_answer_to_one_finding_does_not_decline_another(h):
    """Gate 8.7, 1."""

    def elsewhere(h):
        _answer(h)
        h.world.threads[1][0]["body"] = "**Another finding** (should fix)"

    job = _rewritten(h, "should_fix", answer=elsewhere)
    assert (job.state, job.reason) == (JobState.FAILED, INVALID)
    (entry,) = h.launches.calls[1]["inputs"].answers
    assert "finding" not in entry


@pytest.mark.parametrize(
    ("level", "answered"), [("must_fix", True), ("should_fix", False)]
)
def test_no_answer_clears_a_must_fix_and_nothing_declines_without_one(
    h, level, answered
):
    job = _rewritten(h, level, answered=answered)
    assert (job.state, job.reason) == (JobState.FAILED, INVALID)
    assert len(h.world.reviews[1]) == 1


@kills
def test_a_review_that_starts_over_keeps_what_it_was_given(h):
    """D2: edits and answers after the first launch do not change it."""
    from columba.controller.inputs import Inputs

    h.world.add(1, body="At first.")
    h.launches.spend = True
    given = {"description": "At first.", "declined": [{"title": "D"}]}
    answers = [{"finding": "T", "path": None, "answers": []}]

    def kill(kw):
        assert kw["inputs"].description == "At first."
        root = h.cfg.state_dir.resolve() / "reviews" / "r-x"
        (root / "previous").mkdir(parents=True)
        (root / "previous" / "answers.json").write_text(json.dumps(answers))
        job = {"review_id": kw["review_id"], "base_sha": TIP, "head_sha": SHA}
        (root / "job.json").write_text(json.dumps(job | given))
        kw["on_review_dir"](root)
        raise Killed

    h.launches.during = kill
    c = h.started()
    cycle(c)
    h.world.prs[1]["body"] = "Changed."
    _answer(h)
    h.launches.during = None
    c = restart(h, c)
    try:
        cycle(c)
    finally:
        c.close()
    assert h.launches.calls[1]["resume"] is None
    assert h.launches.calls[1]["inputs"] == Inputs(
        "At first.", tuple(answers), ({"title": "D"},)
    )


# --- story 7.6: a live result (D9) --------------------------------------------------


def live_launch(h, *, stop=None, wrap_up=None, notes=True):
    """The fake launch, its result a live collected directory (C8)."""
    from tests.test_report import FIXTURES

    def launch(head, cfg, **kw):
        ran = h.launches(head, cfg, **kw)
        collected = ran.frozen.dir
        source = FIXTURES / "complete" / "collected"
        for path in source.rglob("*"):
            if path.is_file():
                target = collected / path.relative_to(source)
                target.parent.mkdir(parents=True, exist_ok=True)
                text = path.read_text().replace(
                    "0123456789abcdef" * 2 + "01234567", head.head_sha
                )
                target.write_text(text)
        (collected / "stop.json").write_text(
            json.dumps(
                {"schema_version": 1, "stop": stop, "wrap_up": wrap_up, "minutes": 120}
            )
        )
        (collected.parent / "generated-secrets.json").write_text(
            json.dumps(
                {"attempts": {"1": ["fixture-role-pw-1"]}, "copies": {"1": None}}
            )
        )
        if not notes:
            (collected / "notes.json").unlink()
        return ran

    return launch


def test_a_live_result_publishes_and_stores_its_verdict(h):
    h.world.add(1)
    c = h.started(launch=live_launch(h))
    try:
        cycle(c)
        job = h.job(1)
        assert (job.state, job.reason) == (JobState.DONE, None)
        (review,) = h.world.reviews[1]
        assert review["body"].startswith("**Changes requested** on `aaaaaaa`")
        assert "<summary>Agent details: " in review["body"]
        verdict = h.tmp_path / "frozen" / job.review_id / "verdict.json"
        assert json.loads(verdict.read_text())["verdict"] == "changes_requested"
    finally:
        c.close()


@pytest.mark.parametrize("stop", ["time_limit", "session_failed"])
def test_a_stopped_live_result_publishes_unfinished(h, stop):
    h.world.add(1)
    c = h.started(launch=live_launch(h, stop=stop))
    try:
        cycle(c)
        assert (h.job(1).state, h.job(1).reason) == (JobState.DONE, UNFINISHED)
        assert h.job(1).published_unfinished  # milestone 2, V4
        (review,) = h.world.reviews[1]
        assert "This review is unfinished." in review["body"].split("\n")[0]
    finally:
        c.close()


def test_a_latched_live_run_with_a_checkpoint_publishes_unfinished(h):
    h.world.add(1)
    h.launches.latch = True
    c = h.started(launch=live_launch(h))
    try:
        cycle(c)
        assert (h.job(1).state, h.job(1).reason) == (JobState.DONE, UNFINISHED)
        (review,) = h.world.reviews[1]
        assert (
            "This review is unfinished. The review reached its spending limit."
            in (review["body"].split("\n")[0])
        )
    finally:
        c.close()


def test_a_latched_run_without_any_checkpoint_pauses(h):
    h.world.add(1)
    h.launches.latch = True
    c = h.started(launch=live_launch(h, notes=False))
    try:
        cycle(c)
        assert h.job(1).state == JobState.PAUSED
        assert h.world.reviews[1] == []
        assert "Columba paused its review" in h.world.body(1)
    finally:
        c.close()


def test_a_superseded_live_review_publishes_nothing(h):
    h.world.add(1)
    c = h.started(launch=live_launch(h, stop="time_limit"))
    h.launches.during = lambda kw: (h.world.move(1, NEW), c.poll())
    try:
        cycle(c)
        assert h.job(1).state == JobState.SUPERSEDED
        assert h.world.reviews[1] == []
    finally:
        c.close()


def test_an_incoherent_live_result_without_a_stop_is_invalid(h):
    def broken(head, cfg, **kw):
        ran = live_launch(h)(head, cfg, **kw)
        e2e = ran.frozen.dir / "e2e.json"
        data = json.loads(e2e.read_text())
        data["cases"][0]["test_refs"] = ["T9"]
        e2e.write_text(json.dumps(data))
        return ran

    h.world.add(1)
    c = h.started(launch=broken)
    try:
        cycle(c)
        assert (h.job(1).state, h.job(1).reason) == (JobState.FAILED, INVALID)
        assert h.world.reviews[1] == []
    finally:
        c.close()


def test_publish_only_recovery_publishes_the_collected_result(h):
    """D9: an already collected live result publishes without a model
    call."""
    from columba.controller import resume as resumes
    from tests.test_report import Collected

    h.world.add(1)
    c = h.started()
    try:
        c.poll()
        begun(c)  # by the attempt that was interrupted
        root = h.cfg.state_dir.resolve() / "reviews" / "r-1-x"
        root.parent.mkdir(parents=True)
        collected = Collected(h.tmp_path, "complete")
        collected.retarget(SHA)
        collected.stop("interrupted")
        collected.root.rename(root)
        set_job(
            h,
            1,
            state="paused",
            review_id="r-1",
            budget_usd=1.5,
            review_dir=str(root),
        )
        c.scheduler.checkpoint = lambda job: resumes.Checkpoint(
            resumes.LIVE, collected=True
        )
        cycle(c)
        assert h.launches.calls == []
        job = h.job(1)
        assert (job.state, job.resume_from, job.reason) == (
            JobState.DONE,
            "publish",
            UNFINISHED,
        )
        (review,) = h.world.reviews[1]
        assert stop_text("interrupted", 120) in review["body"]
    finally:
        c.close()


# --- story 7.6 D11: a fresh review of an unfinished head ----------------------


def _go(n: int, created_at: str, sha: str = SHA) -> dict:
    return {
        "id": n,
        "node_id": f"IC_{n}",
        "body": f"/columba go {sha}",
        "user": {"login": "Approver", "type": "User"},
        "created_at": created_at,
    }


def _graphql(h):
    def answer(request):
        wanted = json.loads(request.content)["variables"]["id"]
        for comment in h.world.comments[1]:
            if comment.get("node_id") == wanted:
                return {
                    "data": {
                        "node": {
                            "body": comment["body"],
                            "lastEditedAt": None,
                            "author": {"login": comment["user"]["login"]},
                        }
                    }
                }
        return {"data": {"node": None}}

    h.world.fake.on("POST", "/graphql", answer)


AFTER = "2027-02-01T00:00:00Z"  # the fake clock publishes in January 2027


def test_a_go_command_reviews_an_unfinished_head_afresh_once(h):
    from columba.controller.loop import UNFINISHED

    h.cfg = replace(h.cfg, github=replace(h.cfg.github, gate_approvers=("approver",)))
    _graphql(h)
    h.world.add(1)
    assert h.controller().run(once=True) == 0
    assert len(h.world.reviews[1]) == 1
    set_job(h, 1, reason=UNFINISHED, published_unfinished=1)  # published unfinished
    # a command older than the publication does nothing
    h.world.comments[1].append(_go(5, "2026-01-01T00:00:00Z"))
    assert h.controller().run(once=True) == 0
    assert (h.job(1).state, h.job(1).reruns) == (JobState.DONE, 0)

    h.world.comments[1].append(_go(900, AFTER))
    assert h.controller().run(once=True) == 0
    job = h.job(1)
    assert (job.state, job.reruns, job.rerun_comment_id) == (JobState.DONE, 1, 900)
    first, second = h.world.reviews[1]
    assert first["body"].endswith(f"<!-- columba:head={SHA} -->")
    assert second["body"].endswith(f"<!-- columba:head={SHA} rerun=1 -->")
    assert [c["external_id"] for c in h.world.checks] == [
        f"site#1@{SHA}",
        f"site#1@{SHA}~r1",
    ]
    # the same comment polled again, and a restart: no further review
    set_job(h, 1, reason=UNFINISHED, published_unfinished=1)
    for _ in range(2):
        assert h.controller().run(once=True) == 0
    assert len(h.world.reviews[1]) == 2
    # a second command after the rerun's publication: one more review
    h.world.comments[1].append(_go(901, "2027-03-01T00:00:00Z"))
    assert h.controller().run(once=True) == 0
    assert len(h.world.reviews[1]) == 3 and h.job(1).reruns == 2


@pytest.mark.parametrize(
    "reason",
    [
        "published unfinished; github token expires on its own",
        "finalization pending",
    ],
)
def test_a_rerun_reads_the_flag_not_the_reasons_text(h, reason):
    """Milestone 2 (V4, Opus O4): a review published unfinished whose
    job's reason carries a cleanup warning, or ended with its finalization
    pending, is still reopened by an approver's command."""
    h.cfg = replace(h.cfg, github=replace(h.cfg.github, gate_approvers=("approver",)))
    _graphql(h)
    h.world.add(1)
    assert h.controller().run(once=True) == 0
    set_job(h, 1, reason=reason, published_unfinished=1)
    h.world.comments[1].append(_go(900, AFTER))
    assert h.controller().run(once=True) == 0
    assert h.job(1).reruns == 1 and len(h.world.reviews[1]) == 2


def test_a_go_command_on_a_complete_head_does_nothing(h):
    h.cfg = replace(h.cfg, github=replace(h.cfg.github, gate_approvers=("approver",)))
    _graphql(h)
    h.world.add(1)
    assert h.controller().run(once=True) == 0
    h.world.comments[1].append(_go(900, AFTER))
    assert h.controller().run(once=True) == 0
    assert h.job(1).reruns == 0 and len(h.world.reviews[1]) == 1


def test_a_rerun_is_a_full_review_never_a_delta(h):
    """Decisions Log 2026-12-03: `/columba go <sha>` on an unfinished head
    is a fresh full review: no delta, no previous review, a full
    estimate."""
    from columba.controller.loop import UNFINISHED

    h.cfg = replace(h.cfg, github=replace(h.cfg.github, gate_approvers=("approver",)))
    _graphql(h)
    h.world.add(1)
    assert h.controller().run(once=True) == 0
    full = h.job(1).triage
    delta = {
        **full,
        "estimate_usd": 0.01,
        "previous": {"head_sha": NEW, "findings_path": "/review/previous"},
        "delta": {
            "files": [],
            "changed_lines": 0,
            "areas": [],
            "previously_incomplete": [],
        },
    }
    set_job(
        h,
        1,
        reason=UNFINISHED,
        published_unfinished=1,
        triage_json=json.dumps(delta),
        estimate_usd=0.01,
    )
    h.world.comments[1].append(_go(900, AFTER))
    assert h.controller().run(once=True) == 0
    job = h.job(1)
    assert job.reruns == 1 and len(h.world.reviews[1]) == 2
    sent = h.launches.calls[-1]["triage"]
    assert "previous" not in sent and "delta" not in sent
    # nor the answers to the previous findings (story 8.7)
    assert h.launches.calls[-1]["previous_findings"] is None
    given = h.launches.calls[-1]["inputs"]
    assert given.answers == () and given.declined == ()
    assert job.estimate_usd == full["estimate_usd"] == sent["estimate_usd"]


def test_a_rerun_stays_a_full_review_when_the_pr_is_retargeted(h, monkeypatch):
    """Gate O1: a queued rerun re-triaged for another target branch reads no
    previous review, so it never turns into a delta."""
    from columba.controller import delta as deltas

    two_branches(h)

    h.world.add(1)
    assert h.controller().run(once=True) == 0
    set_job(h, 1, state="queued", reruns=1, reason=None)

    def forbidden(*args):
        raise AssertionError("a rerun read a previous review")

    monkeypatch.setattr(deltas, "previous_review", forbidden)
    h.world.prs[1]["base"] = {"sha": "d" * 40, "ref": "17.0"}
    c = h.started()
    try:
        c.poll()
        job = h.job(1)
        assert job.base_sha == "d" * 40
        assert "previous" not in job.triage and "delta" not in job.triage
    finally:
        c.close()


# --- story 7.5 D6: the final reserve reached in a grant cut by the month ----------


@pytest.mark.parametrize(("cut", "text"), [(False, "used its budget"), (True, "month")])
def test_a_budget_stop_says_funds_when_the_month_cut_the_grant(
    h, monkeypatch, cut, text
):
    from columba.controller import loop as loops
    from columba.controller.render import PauseReason

    reason = PauseReason.FUNDS if cut else PauseReason.RUNAWAY
    monkeypatch.setattr(loops.money, "pause_reason", lambda job, cfg: reason)
    h.world.add(1)
    c = h.started(launch=live_launch(h, stop="budget", wrap_up="final_due"))
    try:
        cycle(c)
        (review,) = h.world.reviews[1]
        assert "This review is unfinished." in review["body"].split("\n")[0]
        assert text in review["body"]
    finally:
        c.close()


# --- story 8.1: the review's base is the base branch's tip at its first claim -------


def advance(h, tip="7" * 40, recorded="d" * 40, n=1):
    """The base branch gets a commit; GitHub may record a newer base too."""
    h.world.tips["18.0"] = tip
    h.world.prs[n]["base"] = {"sha": recorded, "ref": "18.0"}


def test_the_review_runs_on_the_tip_of_the_base_branch(h):
    h.world.add(1)
    c = h.started()
    try:
        cycle(c)
        job = h.job(1)
        assert (job.base_sha, job.base_ref, job.review_base) == (BASE, "18.0", TIP)
        assert h.launches.calls[0]["head"].base_sha == TIP
        assert len(h.world.reviews[1]) == 1
    finally:
        c.close()


def test_a_base_that_advances_while_the_job_waits_keeps_its_place(h):
    h.world.add(1)
    c = h.started()
    try:
        c.poll()
        before = h.job(1)
        advance(h)
        c.poll()
        assert h.job(1) == before
        cycle(c)
        assert h.launches.calls[0]["head"].base_sha == "7" * 40  # read at the claim
        assert h.job(1).state == JobState.DONE
    finally:
        c.close()


def test_a_base_that_advances_during_the_run_stops_and_blocks_nothing(h):
    h.world.add(1)
    h.launches.during = lambda kw: (advance(h), c.poll())
    c = h.started()
    try:
        cycle(c)
        job = h.job(1)
        assert (job.state, job.review_base) == (JobState.DONE, TIP)
        assert len(h.launches.calls) == len(h.world.reviews[1]) == 1
        cycle(c)
        assert len(h.launches.calls) == 1
    finally:
        c.close()


def test_a_base_that_advances_before_the_review_is_sent_blocks_nothing(h):
    h.world.add(1)
    h.launches.during = lambda kw: advance(h)  # no poll sees it
    c = h.started()
    try:
        cycle(c)
        assert h.job(1).state == JobState.DONE and len(h.world.reviews[1]) == 1
    finally:
        c.close()


def test_a_pr_retargeted_during_the_run_is_reviewed_again_on_the_new_branch(h):
    two_branches(h)
    h.world.add(1)

    def retarget(kw):
        h.launches.during = None
        h.world.prs[1]["base"] = {"sha": BASE, "ref": "17.0"}
        c.poll()

    h.launches.during = retarget
    c = h.started()
    try:
        cycle(c)
        assert h.world.reviews[1] == []
        cycle(c)
        job = h.job(1)
        assert (job.state, job.base_ref) == (JobState.DONE, "17.0")
        assert [call["head"].base_sha for call in h.launches.calls] == [
            TIP,
            h.world.tips["17.0"],
        ]
        assert len(h.world.reviews[1]) == 1
    finally:
        c.close()


def test_a_tip_that_cannot_be_read_issues_nothing_and_waits(h, fake):
    h.world.add(1)
    fake.on("GET", f"{REPO}/git/ref/heads/18.0", 503)
    c = h.started()
    try:
        cycle(c)
        assert h.launches.calls == [] and h.job(1).state == JobState.QUEUED
        fake.on("GET", f"{REPO}/git/ref/heads/18.0", h.world.tip)
        cycle(c)
        assert h.job(1).state == JobState.DONE
    finally:
        c.close()


@kills
def test_a_resumed_review_keeps_the_base_of_its_first_attempt(h):
    h.world.add(1)
    h.launches.spend = True
    session = "11111111-2222-3333-4444-555555555555"

    def die(kw):
        root = checkpointed(h, kw, h.launches.calls[-1]["head"], session=session)
        transcripts = root / "session" / "claude" / "projects" / "-review"
        transcripts.mkdir(parents=True)
        (transcripts / f"{session}.jsonl").write_text("{}\n")
        raise Killed

    h.launches.during = die
    c = h.started()
    cycle(c)
    c = restart(h, c)
    try:
        h.launches.during = None
        advance(h)
        cycle(c)
        first, second = h.launches.calls
        assert second["resume"] is not None  # the same session, not a new start
        assert first["head"].base_sha == second["head"].base_sha == TIP
        assert h.job(1).state == JobState.DONE
    finally:
        c.close()


@kills
@pytest.mark.parametrize("retargeted", [False, True])
def test_a_review_that_starts_over_keeps_its_companions(h, retargeted):
    """Gate 8.1, finding 1: it spent, and left no transcript nor checkpoint.
    On another target branch it is another review: searched again."""
    two_branches(h)
    h.world.add(1)
    h.launches.spend = True
    pins = [{"repo": "tools", "number": 3, "head_sha": "a" * 40}]

    def die(kw):
        root = checkpointed(h, kw, h.launches.calls[-1]["head"])
        job = json.loads((root / "job.json").read_text())
        (root / "job.json").write_text(json.dumps({**job, "companions": pins}))
        raise Killed

    h.launches.during = die
    c = h.started()
    cycle(c)
    c = restart(h, c)
    try:
        h.launches.during = None
        if retargeted:
            h.world.prs[1]["base"] = {"sha": BASE, "ref": "17.0"}
        cycle(c)
        first, second = h.launches.calls
        assert first["companion_pins"] is None
        assert second["review_id"] == first["review_id"] and second["resume"] is None
        assert second["companion_pins"] == (None if retargeted else pins)
        assert (second["last_launch"] is None) == retargeted  # its rules plugins
    finally:
        c.close()


def test_a_bought_rerun_reads_the_tip_again(h):
    h.cfg = replace(h.cfg, github=replace(h.cfg.github, gate_approvers=("approver",)))
    _graphql(h)
    h.world.add(1)
    assert h.controller().run(once=True) == 0
    set_job(h, 1, reason=UNFINISHED, published_unfinished=1)
    advance(h)
    h.world.comments[1].append(_go(900, AFTER))
    assert h.controller().run(once=True) == 0
    assert [call["head"].base_sha for call in h.launches.calls] == [TIP, "7" * 40]


def conflicting_launch(h):
    """A live result whose checkout said that the head does not merge."""
    live = live_launch(h)

    def launch(head, cfg, **kw):
        ran = live(head, cfg, **kw)
        job = {
            "base_ref": head.base,
            "base_sha": head.base_sha,
            "merge_conflict": {"paths": ["crm/a.py", "crm/b.py"], "count": 2},
        }
        (ran.frozen.dir.parent / "job.json").write_text(json.dumps(job))
        return ran

    return launch


def test_a_conflict_is_said_first_and_the_next_head_gets_the_full_review(h):
    """D4, D9: the review names the files, its archive remembers the
    conflict, and the next delta is estimated and limited as after an
    unfinished review, after a restart too. A rerun cannot be bought."""
    h.world.add(1)
    c = h.started(launch=conflicting_launch(h))
    cycle(c)
    (review,) = h.world.reviews[1]
    lines = review["body"].split("\n")
    assert lines[2].startswith(
        "This PR conflicts with `18.0` at `9999999` in `crm/a.py` and `crm/b.py`."
    )
    assert not h.job(1).published_unfinished
    c = restart(h, c)
    try:
        h.world.move(1, NEW)
        compare = {"status": "ahead", "files": []}
        h.world.fake.on("GET", f"{REPO}/compare/{SHA}...{NEW}", compare)
        c.poll()
        assert h.job(1, NEW).triage["previous"]["unfinished"] is True
        assert h.job(1, NEW).estimate_usd == h.job(1).estimate_usd
    finally:
        c.close()


# --- story 8.2: when a review starts, and what finishes ---------------------------

NEWER = "e" * 40


class Day:
    """The controller on a fake clock: one review runs until `finish()` or
    until it is asked to stop, and iterations are minutes apart."""

    def __init__(self, h, *, settle=20, **kwargs):
        self.h = h
        review = replace(h.cfg.review, settle_minutes=settle)
        h.cfg = replace(h.cfg, review=review)
        self.kwargs = {"now": h.clock.utc, **kwargs}
        self.ended = threading.Event()
        self.dies = False
        self.entered: set[str] = set()
        self.starts: dict[str, float] = {}  # head, minute
        h.launches.during = self.run
        self.c = h.started(**self.kwargs)

    def run(self, kw):
        head = self.h.launches.calls[-1]["head"]
        self.starts[head.head_sha] = self.minute
        self.entered.add(kw["review_id"])
        while not self.ended.wait(0.005):
            if kw["should_stop"]():
                return
        if self.dies:
            raise Killed

    @property
    def minute(self) -> float:
        return self.h.clock.now / 60

    def push(self, sha, n=1, **kwargs):
        self.h.world.push(n, sha, self.h.clock.utc(), **kwargs)

    def to(self, minute):
        """Iterate every two minutes up to `minute`."""
        while self.minute < minute:
            self.h.clock.now = min(self.h.clock.now + 120, minute * 60)
            self.look()

    def look(self):
        """One iteration, and what it started or stopped."""
        launched = len(self.h.launches.calls)
        self.c.iteration()
        deadline = time.monotonic() + 5
        while True:
            jobs = [j for j in self.h.jobs() if j.state == JobState.RUNNING]
            if any(j.stop_reason or j.resume_from == "publish" for j in jobs):
                self.c.scheduler.wait()  # it ends by itself
                self.c.reconcile()
                self.c.display(NO_POLL)
                break
            if all(j.review_id in self.entered for j in jobs):
                break
            assert time.monotonic() < deadline
            time.sleep(0.005)
        return len(self.h.launches.calls) - launched

    def finish(self):
        """The running review ends and publishes."""
        self.ended.set()
        self.c.scheduler.wait()
        self.ended.clear()

    def restart(self):
        """The controller dies with its review, and starts again."""
        self.dies = True
        self.finish()
        self.dies = False
        self.c.close()
        self.c = self.h.started(**self.kwargs)

    def close(self):
        self.ended.set()
        self.c.close()


@pytest.fixture
def day(h):
    days = []

    def start(**kwargs):
        days.append(Day(h, **kwargs))
        return days[-1]

    yield start
    for one in days:
        one.close()


def test_a_head_starts_once_its_branch_was_quiet(h, day):
    """D1, D2: until then only its check says when."""
    d = day()
    h.world.add(1)
    d.push(SHA)
    d.look()
    check = h.world.check()
    assert check["status"] == "queued"
    assert check["output"] == {
        "title": "Waiting for a quiet branch",
        "summary": "The review can start at 08:20 UTC unless something is pushed"
        " before then.",
    }
    d.to(19)
    assert h.launches.calls == [] and h.world.comments[1] == []
    d.to(20)
    assert len(h.launches.calls) == 1
    assert h.world.body(1).startswith("Columba is reviewing")
    assert h.world.check()["status"] == "in_progress"


def test_a_pr_marked_ready_long_after_its_push_starts_at_once(h, day):
    d = day()
    h.world.add(1, draft=True)
    d.push(SHA)
    d.to(60)
    assert h.jobs() == []
    h.world.prs[1]["draft"] = False
    assert d.look() == 1


def test_a_push_without_a_time_counts_from_its_first_observation_once(h, day):
    d = day()
    h.world.add(1)
    d.look()
    d.to(18)
    assert h.launches.calls == []
    d.to(20)
    assert len(h.launches.calls) == 1


def test_a_settling_head_does_not_hold_back_one_that_may_start(h, day):
    d = day()
    h.world.add(1)
    h.world.add(2, sha="d" * 40)
    d.push("d" * 40, n=2)
    h.clock.now += 30 * 60
    d.push(SHA)
    d.look()
    assert [call["head"].number for call in h.launches.calls] == [2]
    assert h.job(1).state == JobState.QUEUED


def test_the_pushes_of_one_pr_give_one_review(h, day):
    """The simulated week's PR: pushes at 0, 6, 25 and 47 minutes. Today's
    rule would start four reviews and stop three."""
    d = day()
    h.world.add(1)
    shas = [SHA, "c" * 40, "d" * 40, "e" * 40]
    for minute, sha in zip((0, 6, 25, 47), shas, strict=True):
        d.to(minute)
        d.push(sha)
        d.look()
    d.to(70)
    h.clock.now += 45 * 60
    d.finish()
    d.look()
    # the third ran for two minutes when the fourth came, and stopped
    assert d.starts == {shas[2]: 45, shas[3]: 67}
    assert [j.state for j in h.jobs()] == [JobState.SUPERSEDED] * 3 + [JobState.DONE]
    (review,) = h.world.reviews[1]
    assert review["commit_id"] == shas[3]
    assert "Newer commits exist" not in review["body"]
    bodies = [comment["body"] for comment in h.world.comments[1]]
    assert len(bodies) == 2  # one per review that started, none deleted
    assert bodies[0].startswith("A newer commit `eeeeeee` replaced `ddddddd`")
    assert bodies[1].startswith("Columba finished reviewing `eeeeeee`")
    assert [c["status"] for c in h.world.checks] == ["completed"] * 4


def running(h, day, *, minutes, **kwargs):
    """A review of SHA that has run for `minutes`."""
    h.world.add(1)
    h.world.pushed[1] = "2020-01-01T00:00:00Z"
    h.launches.spend = True
    d = day(**kwargs)
    assert d.look() == 1
    d.to(d.minute + minutes)
    return d


def test_a_review_that_ran_long_enough_finishes_for_its_own_commit(h, day):
    """D3, D7, D11: it says that newer commits exist, without inline
    comments; the newer head waits for it, then is a delta on it."""
    diff = Diff.from_files(
        [{"filename": "sale/a.py", "patch": "@@ -1 +1,9 @@\n" + "+x\n" * 9}]
    )
    h.launches.findings = result(finding(path="sale/a.py", line=3))
    d = running(h, day, minutes=12, reviewed_diff=lambda cfg, head: diff)
    d.push(NEW)
    d.look()
    d.push(NEWER)
    d.look()
    assert h.job(1).state == JobState.RUNNING and h.job(1).overtaken_by == NEWER
    assert h.job(1, NEW).state == JobState.SUPERSEDED  # queued heads, as before
    before = h.job(1, NEWER)
    assert before.state == JobState.QUEUED and "previous" not in before.triage
    d.to(d.minute + 30)  # runnable by now
    assert len(h.launches.calls) == 1
    d.finish()
    (review,) = h.world.reviews[1]
    assert review["commit_id"] == SHA and "comments" not in review
    assert (
        review["body"]
        .split("\n")[0]
        .endswith(" Newer commits exist; this review covers only `aaaaaaa`.")
    )
    assert h.world.comments[1][0]["body"].startswith("Columba finished reviewing")
    assert h.world.check(NEWER)["status"] == "queued"  # no verdict copied
    h.launches.findings = None
    h.launches.during = None
    assert h.job(1).state == JobState.DONE
    cycle(d.c)
    after = h.job(1, NEWER)
    assert after.triage["previous"]["head_sha"] == SHA
    assert h.launches.calls[1]["previous_findings"]["head_sha"] == SHA


def test_the_next_head_is_never_admitted_on_an_outdated_triage(h, day, fake):
    """D7: the review ends after the poll; a later poll that cannot read
    GitHub keeps the head waiting too."""
    d = running(h, day, minutes=12)
    d.push(NEW)
    d.to(d.minute + 30)
    d.finish()
    d.c.scheduler.tick()  # no poll since
    assert len(h.launches.calls) == 1
    files = fake.routes["GET", f"{REPO}/pulls/1/files"]
    fake.on("GET", f"{REPO}/pulls/1/files", 503)
    d.look()
    assert len(h.launches.calls) == 1 and h.job(1, NEW).state == JobState.QUEUED
    fake.on("GET", f"{REPO}/pulls/1/files", files)
    d.look()
    assert len(h.launches.calls) == 2


def test_the_next_head_waits_whatever_slot_is_free(h, day):
    h.cfg = replace(h.cfg, concurrency=2)
    d = running(h, day, minutes=12)
    d.push(NEW)
    d.to(d.minute + 30)
    assert len(h.launches.calls) == 1


@pytest.mark.parametrize(
    ("minutes", "change", "state"),
    [
        (4, "push", JobState.SUPERSEDED),
        (12, "rewrite", JobState.SUPERSEDED),
        (12, "orphan", JobState.SUPERSEDED),
        (12, "closed", JobState.CANCELLED),
        (12, "draft", JobState.CANCELLED),
        (12, "overtaken then closed", JobState.CANCELLED),
        (12, "overtaken then draft", JobState.CANCELLED),
        (12, "overtaken then rewrite", JobState.SUPERSEDED),
    ],
)
def test_a_review_still_stops(h, day, fake, minutes, change, state):
    d = running(h, day, minutes=minutes)
    if change.startswith("overtaken then "):
        d.push(NEWER)
        d.look()
        assert h.job(1).state == JobState.RUNNING
        change = change.removeprefix("overtaken then ")
    if change == "closed":
        h.world.prs[1]["state"] = "closed"
    elif change == "draft":
        h.world.prs[1]["draft"] = True
    else:
        d.push(NEW, rewrite=change == "rewrite")
        if change == "orphan":  # no common ancestor: GitHub answers 404
            fake.on("GET", f"{REPO}/compare/{SHA}...{NEW}", 404)
    d.look()
    assert h.job(1).state == state
    assert h.world.reviews[1] == []


@pytest.mark.parametrize(
    ("change", "state"),
    [
        ("push", JobState.DONE),
        ("rewrite", JobState.SUPERSEDED),
        ("closed", JobState.CANCELLED),
        ("unproven", JobState.FAILED),
        ("retargeted", JobState.SUPERSEDED),
    ],
)
def test_a_change_after_the_last_poll_is_judged_before_publishing(
    h, day, change, state
):
    """The review that was thrown away complete for a push 44 seconds
    before its end is now published."""
    two_branches(h)
    d = running(h, day, minutes=30)
    if change == "closed":
        h.world.prs[1]["state"] = "closed"
    else:
        d.push(NEW, rewrite=change == "rewrite")
    if change == "unproven":  # D5: the current head needs its own proof
        h.world.pusher[1] = "mallory"
    elif change == "retargeted":
        h.world.prs[1]["base"] = {"sha": BASE, "ref": "17.0"}
    d.finish()
    assert h.job(1).state == state
    assert len(h.world.reviews[1]) == (1 if change == "push" else 0)


def test_an_overtaken_review_needs_its_own_pusher_still_on_the_roster(h, day, fake):
    """D5: pushed and launched by one person, overtaken by another."""
    fake.on(
        "GET", "/orgs/acme/teams/staff/members", [{"login": "person"}, {"login": "two"}]
    )
    h.world.pusher[1] = "two"
    d = running(h, day, minutes=12)
    assert h.job(1).pushed_by == "two"
    h.world.pusher[1] = "person"
    d.push(NEW)
    d.look()
    fake.on("GET", "/orgs/acme/teams/staff/members", [{"login": "person"}])
    d.finish()
    assert (h.job(1).state, h.job(1).reason) == (
        JobState.CANCELLED,
        "the pusher left the roster",
    )
    assert h.world.reviews[1] == []


def test_a_comparison_that_cannot_be_read_stops_nothing_and_publishes_nothing(
    h, day, fake
):
    d = running(h, day, minutes=12)
    d.push(NEW)
    route = ("GET", f"{REPO}/compare/{SHA}...{NEW}")
    readable = fake.routes[route]
    asked = []

    def compare(request):
        asked.append(len(h.world.reviews[1]))
        return readable if len(asked) > 3 else httpx.Response(503, json={})

    fake.on(*route, compare)
    d.look()
    assert h.job(1).state == JobState.RUNNING and h.job(1).overtaken_by is None
    d.finish()
    assert h.job(1).state == JobState.DONE and len(h.world.reviews[1]) == 1
    assert asked[:4] == [0, 0, 0, 0]


def test_an_identifier_of_the_newer_head_is_no_exemption_for_the_guard(h, day, fake):
    """D6: the PR's file list has it, the reviewed commit does not."""
    h.launches.findings = result(finding(what="Mail jane@private.test about it."))
    d = running(h, day, minutes=12)
    d.push(NEW)
    files = fake.routes["GET", f"{REPO}/pulls/1/files"]
    patch = "@@ -0,0 +1 @@\n+jane@private.test"
    fake.on("GET", f"{REPO}/pulls/1/files", [{**files[0], "patch": patch}])
    d.finish()
    assert (h.job(1).state, h.job(1).reason) == (JobState.DONE, "result held")
    assert h.world.reviews[1] == []


def leave_result(h, *, collected=True):
    """What the review that runs now leaves on disk when its controller
    dies: its directory, with its collected result or only its session."""
    from tests.test_report import Collected

    job = h.job(1)
    root = h.cfg.state_dir.resolve() / "reviews" / f"{job.review_id}-x"
    root.parent.mkdir(parents=True, exist_ok=True)
    live = Collected(h.tmp_path / "left", "complete")
    live.retarget(SHA)
    live.root.rename(root)
    recorded = {
        "review_id": job.review_id,
        "base_ref": "18.0",
        "base_sha": job.review_base,
        "head_sha": SHA,
        "attempt": 1,
    }
    (root / "job.json").write_text(json.dumps(recorded))
    if not collected:
        for path in (root / "collected").iterdir():
            shutil.rmtree(path) if path.is_dir() else path.unlink()
    set_job_of(h, SHA, review_dir=str(root))


def set_job_of(h, sha, **fields):
    state = State(h.cfg.db_path)
    with closing(state.db), state.db:
        names = ", ".join(f"{k} = ?" for k in fields)
        state.db.execute(
            f"UPDATE jobs SET {names} WHERE head_sha = ?", (*fields.values(), sha)
        )


@kills
@pytest.mark.parametrize("seen", [False, True], ids=["pushed while down", "seen"])
def test_after_a_restart_an_overtaken_result_is_published_without_a_launch(
    h, day, monkeypatch, seen
):
    """D8, D12: no exact head, no credential, no session."""
    d = running(h, day, minutes=30)
    leave_result(h)
    if seen:
        d.push(NEW)
        d.look()
    d.restart()
    if not seen:
        d.push(NEW)

    def refused(*args, **kwargs):
        raise AssertionError("the publication prepared a launch")

    monkeypatch.setattr(launcher, "companion_search", refused)
    d.look()
    d.c.scheduler.wait()
    assert len(h.launches.calls) == 1
    job = h.job(1)
    assert (job.state, job.resume_from) == (JobState.DONE, "publish")
    (review,) = h.world.reviews[1]
    assert review["commit_id"] == SHA and "comments" not in review
    assert "Newer commits exist" in review["body"].split("\n")[0]


@kills
def test_after_a_restart_an_overtaken_session_is_never_resumed(h, day):
    """D8: also when the poll fails, so that only the tick sees it."""
    d = running(h, day, minutes=30)
    leave_result(h, collected=False)
    d.push(NEW)
    d.look()
    d.restart()
    assert h.job(1).state == JobState.PAUSED
    h.world.fail_activity = 1
    d.look()
    assert (h.job(1).state, h.job(1).superseded_by) == (JobState.SUPERSEDED, NEW)
    assert len(h.launches.calls) == 1 and h.world.reviews[1] == []


@kills
@pytest.mark.parametrize("posted", [False, True])
def test_a_restart_during_the_send_publishes_the_overtaken_review_once(
    h, day, monkeypatch, posted
):
    """The controller dies while the review is sent, after a push: whether
    GitHub has it is asked by its own commit, and it is there once."""
    d = running(h, day, minutes=30)
    leave_result(h)
    d.push(NEW)
    d.look()
    send = h.world.fake.routes["POST", f"{REPO}/pulls/1/reviews"]

    def die(request):
        if posted:
            send(request)
        raise Killed

    h.world.fake.on("POST", f"{REPO}/pulls/1/reviews", die)
    d.finish()
    assert h.job(1).state == JobState.RUNNING
    h.world.fake.on("POST", f"{REPO}/pulls/1/reviews", send)
    d.c.close()
    d.c = h.started(**d.kwargs)
    d.look()
    d.c.scheduler.wait()
    if not posted:
        # in doubt for the publisher's window: the newer head waits too
        assert h.job(1).state == JobState.PAUSED
        assert len(h.launches.calls) == 1
        d.to(d.minute + 14)
        d.c.scheduler.wait()
    assert h.job(1).state == JobState.DONE
    assert len(h.world.reviews[1]) == 1


def test_an_ambiguous_create_after_a_push_is_found_by_its_commit(h, day):
    """D4, D11: lost after GitHub made it. The newer head is not admitted
    while it is in doubt, and the comment never says the review stopped."""
    d = running(h, day, minutes=30)
    d.push(NEW)
    d.look()
    send = h.world.fake.routes["POST", f"{REPO}/pulls/1/reviews"]
    reviews = h.world.fake.routes["GET", f"{REPO}/pulls/1/reviews"]

    def lost(request):
        send(request)
        h.world.fake.on("GET", f"{REPO}/pulls/1/reviews", 503)
        raise httpx.ReadError("lost", request=request)

    h.world.fake.on("POST", f"{REPO}/pulls/1/reviews", lost)
    d.finish()  # in doubt for the whole publication window
    assert h.job(1).state == JobState.FAILED
    d.to(d.minute + 10)
    assert len(h.launches.calls) == 1 and h.job(1, NEW).state == JobState.QUEUED
    assert "stopped" not in h.world.comments[1][0]["body"]
    h.world.fake.on("GET", f"{REPO}/pulls/1/reviews", reviews)
    d.look()
    assert h.job(1).state == JobState.DONE and len(h.world.reviews[1]) == 1
    assert h.world.comments[1][0]["body"].startswith("Columba finished reviewing")
    d.look()
    assert h.launches.calls[1]["previous_findings"]["head_sha"] == SHA


@kills
def test_a_resumed_publication_in_doubt_is_reconciled_in_the_same_process(h, day):
    """The reconciliation had answered "nothing sent" for the paused review;
    its publication is a new question (D11 waits for the answer)."""
    d = running(h, day, minutes=30)
    leave_result(h)
    d.push(NEW)
    d.look()
    d.restart()
    send = h.world.fake.routes["POST", f"{REPO}/pulls/1/reviews"]
    reviews = h.world.fake.routes["GET", f"{REPO}/pulls/1/reviews"]

    def lost(request):
        send(request)
        h.world.fake.on("GET", f"{REPO}/pulls/1/reviews", 503)
        raise httpx.ReadError("lost", request=request)

    h.world.fake.on("POST", f"{REPO}/pulls/1/reviews", lost)
    d.look()
    d.c.scheduler.wait()
    assert h.job(1).state == JobState.FAILED
    d.to(d.minute + 30)
    assert len(h.launches.calls) == 1
    h.world.fake.on("GET", f"{REPO}/pulls/1/reviews", reviews)
    d.look()
    assert h.job(1).state == JobState.DONE and len(h.world.reviews[1]) == 1


@kills
@pytest.mark.parametrize("pushed", [False, True])
def test_a_checkpoint_never_collected_gives_way_to_newer_commits(h, day, pushed):
    """D8: the poll fails, so that the publication sees the push first."""
    from columba.controller import resume as resumes
    from tests.test_launcher import write_live

    d = running(h, day, minutes=30)
    leave_result(h, collected=False)
    out = Path(h.job(1).review_dir) / "attempts" / "1" / "out"
    out.mkdir(parents=True)
    write_live(out, SHA)
    d.restart()
    d.c.scheduler.checkpoint = lambda job: resumes.Checkpoint(
        resumes.LIVE, checkpoint=True
    )
    if pushed:
        d.push(NEW)
    h.world.fail_activity = 1
    d.look()
    d.c.scheduler.wait()
    job = h.job(1)
    assert job.resume_from == "publish" and len(h.launches.calls) == 1
    assert job.state == (JobState.SUPERSEDED if pushed else JobState.DONE)
    assert len(h.world.reviews[1]) == (0 if pushed else 1)


def test_a_retargeted_pr_whose_triage_fails_is_tried_again(h, fake):
    """D10: not a final failure for the new branch."""
    two_branches(h)
    h.world.add(1)
    c = h.started()
    try:
        c.poll()
        h.world.prs[1]["base"] = {"sha": BASE, "ref": "17.0"}
        files = fake.routes["GET", f"{REPO}/pulls/1/files"]
        fake.on("GET", f"{REPO}/pulls/1/files", 503)
        c.poll()
        assert h.job(1).state == JobState.QUEUED
        fake.on("GET", f"{REPO}/pulls/1/files", files)
        cycle(c)
        assert (h.job(1).state, h.job(1).base_ref) == (JobState.DONE, "17.0")
    finally:
        c.close()


def test_a_branch_put_back_on_the_reviewed_head_is_no_newer_commit(h, day):
    d = running(h, day, minutes=12)
    d.push(NEW)
    d.look()
    assert h.job(1).overtaken_by == NEW
    h.world.move(1, SHA)
    d.look()
    assert h.job(1).overtaken_by is None
    d.finish()
    (review,) = h.world.reviews[1]
    assert "Newer commits" not in review["body"]


def test_a_lost_slot_is_freed_only_by_a_confirmed_cleanup(h, day, monkeypatch, fake):
    """D9: retried on every iteration, told in one issue after 30 minutes
    (sent later when GitHub refuses it), and the collected review is then
    published."""
    alerts = Alerts(fake)
    d = running(h, day, minutes=12)
    leave_result(h)
    h.launches.cleanup = ("container_not_removed",)
    monkeypatch.setattr(launcher, "Docker", DaemonDown)
    monkeypatch.setattr(launcher, "CLEANUP_PAUSE_SECONDS", 0)
    d.finish()
    h.world.add(2, sha="d" * 40)
    h.world.pushed[2] = "2020-01-01T00:00:00Z"
    d.to(d.minute + 28)
    assert alerts.opened == []
    fake.on("GET", alerts.path, 503)
    d.to(d.minute + 10)
    fake.on("GET", alerts.path, alerts.list)
    d.to(d.minute + 60)
    assert alerts.titles() == ["Columba: a review slot is stuck"]
    assert "site#1" in alerts.opened[0]["body"]
    assert len(h.launches.calls) == 1 and h.job(1).state == JobState.RUNNING
    monkeypatch.setattr(launcher, "Docker", NoContainers)
    h.launches.cleanup = ()
    d.look()
    d.c.scheduler.wait()
    assert h.job(1).state == JobState.DONE and len(h.world.reviews[1]) == 1


def test_a_launch_that_always_fails_after_issuance_ends_failed(h):
    """D9: its slot is recovered on the next iteration, not at the next
    restart; the worker's retry limit still bounds it."""
    launched = []

    def broken(head, cfg, **kw):
        launched.append(kw["review_id"])
        raise launcher.LaunchError("docker create failed")

    h.world.add(1)
    h.world.pushed[1] = "2020-01-01T00:00:00Z"
    c = h.started(launch=broken)
    try:
        for _ in range(6):
            cycle(c)
        job = h.job(1)
        assert (job.state, job.worker_retries) == (JobState.FAILED, 2)
        assert len(launched) == 3
    finally:
        c.close()


# --- gate 8.2 -------------------------------------------------------------------------


@pytest.mark.parametrize("status", [422, 429])
@pytest.mark.parametrize(
    ("change", "state", "reason"),
    [
        ("outsider", JobState.FAILED, "no push proof"),
        ("draft", JobState.CANCELLED, "draft"),
        ("pusher left", JobState.CANCELLED, "the pusher left the roster"),
        ("author left", JobState.CANCELLED, "is not in the roster"),
    ],
)
def test_every_send_repeats_the_whole_judgement(
    h, day, fake, status, change, state, reason
):
    """Finding 1: between the worker's recheck and the second send."""
    team = "/orgs/acme/teams/staff/members"
    fake.on("GET", team, [{"login": "person"}, {"login": "two"}, {"login": "three"}])
    h.world.pusher[1] = "two"
    d = running(h, day, minutes=12)
    create = fake.routes["POST", f"{REPO}/pulls/1/reviews"]

    def refuse_once(request):
        fake.on("POST", f"{REPO}/pulls/1/reviews", create)
        h.world.pusher[1] = "mallory" if change == "outsider" else "three"
        d.push(NEW)
        if change == "draft":
            h.world.prs[1]["draft"] = True
        elif change == "pusher left":
            fake.on("GET", team, [{"login": "person"}, {"login": "three"}])
        elif change == "author left":
            fake.on("GET", team, [{"login": "two"}, {"login": "three"}])
        headers = {"retry-after": "1"} if status == 429 else {}
        return httpx.Response(status, headers=headers, json={"message": "no"})

    fake.on("POST", f"{REPO}/pulls/1/reviews", refuse_once)
    d.finish()
    assert h.world.reviews[1] == []
    assert h.job(1).state == state and reason in h.job(1).reason


def test_a_comparison_that_may_pass_never_buys_a_full_review(h, day, fake):
    """Finding 3: a 503 while the next head is triaged again."""
    d = running(h, day, minutes=12)
    d.push(NEW)
    d.to(d.minute + 30)
    d.finish()
    route = ("GET", f"{REPO}/compare/{SHA}...{NEW}")
    compare = fake.routes[route]
    fake.on(*route, 503)
    d.look()
    assert len(h.launches.calls) == 1 and "full_review" not in h.job(1, NEW).triage
    fake.on(*route, compare)
    d.look()
    assert h.launches.calls[1]["triage"]["previous"]["head_sha"] == SHA


@pytest.mark.parametrize(
    ("change", "state"),
    [("outsider", JobState.SUPERSEDED), ("lagging", JobState.RUNNING)],
)
def test_only_a_definite_lack_of_proof_stops_a_started_review(h, day, change, state):
    """Finding 5: it could never be published. An activity that does not
    show the push yet may still prove it."""
    d = running(h, day, minutes=12)
    d.push(NEW)
    if change == "outsider":
        h.world.pusher[1] = "mallory"
    else:
        h.world.pusher[1] = None  # no push listed yet
    d.look()
    assert h.job(1).state == state


@pytest.mark.parametrize("approval", [False, True])
def test_a_check_or_comment_that_could_not_be_created_is_created_later(
    h, fake, approval
):
    """Finding 6: once the publisher's window says that the create is not
    there."""
    h.world.add(1)
    c = h.started(now=h.clock.utc)
    try:
        path = f"{REPO}/issues/1/comments" if approval else f"{REPO}/check-runs"
        create = fake.routes["POST", path]
        fake.on("POST", path, 503)
        poll = c.poll()
        if approval:
            set_job(h, 1, state="waiting_ok")
        c.display(poll)
        fake.on("POST", path, create)
        made = h.world.comments[1] if approval else h.world.checks
        c.display(c.poll())
        assert made == []  # in doubt
        h.clock.now += 11 * 60
        c.display(c.poll())
        c.display(c.poll())
        assert len(made) == len(h.world.checks) == 1
    finally:
        c.close()


def test_a_rewrite_right_before_the_send_ends_the_check_too(h, day, fake):
    """Finding 7: after the worker's recheck, so that the publisher sees it
    first."""
    d = running(h, day, minutes=12)
    reviews = fake.routes["GET", f"{REPO}/pulls/1/reviews"]

    def list_reviews(request):
        if h.world.prs[1]["head"]["sha"] == SHA:
            d.push(NEW, rewrite=True)
        return reviews(request)

    fake.on("GET", f"{REPO}/pulls/1/reviews", list_reviews)
    d.finish()
    assert h.job(1).state == JobState.SUPERSEDED and h.world.reviews[1] == []
    d.look()
    assert h.world.body(1).startswith("A newer commit `ccccccc` replaced")
    assert h.world.check()["status"] == "completed"
    assert h.world.check()["output"]["title"] == "No verdict: superseded"


# --- story 9.1: the drafts that are on stage --------------------------------------


def on_stage(h):
    """`draft_labels: [on-stage]` on the repo."""
    site = replace(h.cfg.repos[0], draft_labels=("on-stage",))
    h.cfg = replace(h.cfg, repos=(site,))


def label(h, *names, n=1):
    h.world.prs[n]["labels"] = [{"name": name} for name in names]


def draft(h, value=True):
    h.world.prs[1]["draft"] = value


def test_a_labelled_draft_is_reviewed(h):
    on_stage(h)
    h.world.add(1, draft=True)
    label(h, "on-stage")
    c = h.started()
    try:
        cycle(c)
        assert h.job(1).state == JobState.DONE
        assert len(h.world.reviews[1]) == 1
    finally:
        c.close()


@pytest.mark.parametrize("labels", [(), ("stage-required",)])
def test_a_draft_without_the_label_gets_no_job(h, labels):
    on_stage(h)
    h.world.add(1, draft=True)
    label(h, *labels)
    c = h.started()
    try:
        cycle(c)
        assert h.jobs() == [] and h.world.writes() == []
    finally:
        c.close()


def test_a_label_set_long_after_the_push_starts_at_once(h, day):
    """D5: and one set before the branch was quiet waits for it."""
    on_stage(h)
    d = day()
    h.world.add(1, draft=True)
    d.push(SHA)
    d.to(60)
    assert h.jobs() == []
    label(h, "on-stage")
    assert d.look() == 1
    d.finish()
    d.push(NEW)
    d.look()
    assert h.world.check(NEW)["output"]["title"] == "Waiting for a quiet branch"
    d.to(d.minute + 19)
    assert len(h.launches.calls) == 1
    d.to(d.minute + 1)
    assert len(h.launches.calls) == 2


@pytest.mark.parametrize("when", ["poll", "launch", "publication"])
def test_a_draft_that_loses_the_label_is_refused(h, day, when):
    """D2: the same judgement wherever it is made."""
    on_stage(h)
    d = day()
    h.world.add(1, draft=True)
    h.world.pushed[1] = "2020-01-01T00:00:00Z"
    label(h, "on-stage")
    if when == "launch":
        d.c.poll()
        label(h)
        d.c.scheduler.tick()
        d.c.scheduler.wait()
        assert h.launches.calls == []
    else:
        assert d.look() == 1
        label(h, "stage-required")
        if when == "poll":
            d.look()
        else:
            d.finish()
    assert (h.job(1).state, h.job(1).reason) == (JobState.CANCELLED, "draft")
    assert h.world.reviews[1] == []


def test_ready_on_a_reviewed_head_starts_nothing(h):
    """D3: then new commits get their delta review."""
    on_stage(h)
    h.world.add(1, draft=True)
    label(h, "on-stage")
    c = h.started()
    try:
        cycle(c)
        draft(h, False)
        cycle(c)
        assert len(h.launches.calls) == len(h.world.reviews[1]) == 1
        h.world.push(1, NEW, h.clock.utc())
        cycle(c)
        assert h.launches.calls[1]["previous_findings"]["head_sha"] == SHA
    finally:
        c.close()


@pytest.mark.parametrize("labelled", [False, True])
def test_a_draft_again_with_the_label_stops_nothing(h, day, labelled):
    """D3: the label may come before or with the change."""
    on_stage(h)
    d = day()
    h.world.add(1)
    if labelled:
        label(h, "on-stage")
    d.push(SHA)
    d.look()
    label(h, "on-stage")
    draft(h)
    d.look()
    assert h.job(1).state == JobState.QUEUED
    d.to(20)
    draft(h, False)
    d.look()
    draft(h)
    d.look()
    assert h.job(1).state == JobState.RUNNING
    d.finish()
    assert h.job(1).state == JobState.DONE
    assert len(h.launches.calls) == len(h.world.reviews[1]) == 1
    assert len(h.world.checks) == len(h.world.comments[1]) == 1


def test_a_head_cancelled_as_a_draft_is_reviewed_once_labelled(h, day):
    """D4, as it happened: ready for 14 minutes, then a draft again, labelled
    later on the same head. Its job and its check are those an earlier
    version left."""
    on_stage(h)
    d = day()
    h.world.add(1, draft=True)
    d.push(SHA)
    d.to(4)
    draft(h, False)
    d.look()
    assert h.job(1).state == JobState.QUEUED
    d.to(18)
    draft(h)
    d.look()
    assert (h.job(1).state, h.job(1).reason) == (JobState.CANCELLED, "draft")
    old = h.world.check()
    assert old["output"]["title"] == "No verdict: the PR is no longer eligible"
    (path,) = h.cfg.state_dir.rglob(".check-state.json")
    # as the version that ran then wrote it, and can read it again
    assert not {"ended_checks", "reopened"} & json.loads(path.read_text()).keys()
    d.c.close()
    d.c = h.started(**d.kwargs)
    d.to(60)
    assert h.launches.calls == [] and len(h.world.checks) == 1

    label(h, "stage-required", "on-stage")
    assert d.look() == 1
    assert len(h.world.checks) == 2 and h.world.checks[0] is old
    assert h.world.checks[1]["status"] == "in_progress"
    d.finish()
    d.look()
    assert h.job(1).state == JobState.DONE
    assert len(h.world.reviews[1]) == 1
    assert h.world.checks[1]["output"]["title"] == "Changes requested"
    assert h.world.body(1).startswith("Columba finished reviewing")
    d.look()
    assert len(h.launches.calls) == 1 and len(h.world.checks) == 2


def test_a_head_back_before_its_quiet_time_says_when_it_starts(h, day):
    on_stage(h)
    d = day()
    h.world.add(1)
    d.push(SHA)
    d.look()
    draft(h)
    d.look()  # the job and its check end
    d.look()
    label(h, "on-stage")
    d.look()
    assert h.launches.calls == [] and h.job(1).state == JobState.QUEUED
    assert [c["status"] for c in h.world.checks] == ["completed", "queued"]
    assert h.world.checks[1]["output"]["title"] == "Waiting for a quiet branch"
    assert h.world.comments[1] == []
    draft(h)
    label(h)
    d.look()  # it ends again
    assert [c["status"] for c in h.world.checks] == ["completed"] * 2


def test_a_review_stopped_as_a_draft_goes_on_once_labelled(h, day):
    """D4: with the money it was given, and its comment says so."""
    on_stage(h)
    d = running(h, day, minutes=12)
    first = h.job(1).review_id
    draft(h)
    d.look()
    d.look()
    assert h.job(1).state == JobState.CANCELLED
    assert h.world.body(1).startswith("Columba stopped reviewing")
    d.entered.clear()  # the same review id enters again
    label(h, "on-stage")
    assert d.look() == 1
    assert (h.job(1).state, h.job(1).review_id) == (JobState.RUNNING, first)
    assert h.world.body(1).startswith(
        "Columba is reviewing `aaaaaaa`. Resumed (attempt 2)."
    )
    assert h.world.checks[-1]["status"] == "in_progress"
    d.finish()
    assert h.job(1).state == JobState.DONE and len(h.world.reviews[1]) == 1
    assert h.world.body(1).startswith("Columba finished reviewing")
    assert h.world.checks[-1]["output"]["title"] == "Changes requested"


@pytest.mark.parametrize(
    ("stop", "wrap_up"), [(None, None), ("stopped", "time")], ids=["ended", "final"]
)
def test_a_returning_result_is_published_with_its_own_check(h, day, stop, wrap_up):
    """D4: the label went after the review had its result, or in its final
    turn. Nothing is launched again, and no text says that Columba stopped."""
    on_stage(h)
    d = running(h, day, minutes=30)
    leave_result(h)
    record = {"schema_version": 1, "stop": stop, "wrap_up": wrap_up, "minutes": 120}
    (Path(h.job(1).review_dir) / "collected" / "stop.json").write_text(
        json.dumps(record)
    )
    draft(h)
    d.look()
    d.look()
    assert h.job(1).state == JobState.CANCELLED
    assert h.world.body(1).startswith("Columba stopped reviewing")
    during = []
    send = h.world.fake.routes["POST", f"{REPO}/pulls/1/reviews"]

    def watched(request):
        during.append((len(h.world.checks), h.world.body(1)))
        return send(request)

    h.world.fake.on("POST", f"{REPO}/pulls/1/reviews", watched)
    label(h, "on-stage")
    assert d.look() == 0
    d.c.scheduler.wait()
    d.look()
    assert (h.job(1).state, h.job(1).resume_from) == (JobState.DONE, "publish")
    assert len(h.world.reviews[1]) == 1
    ((checks, body),) = during
    assert checks == 2 and body.startswith("Columba is reviewing `aaaaaaa`.")
    assert [c["status"] for c in h.world.checks] == ["completed"] * 2
    assert "eligible" not in h.world.checks[1]["output"]["title"]
    assert h.world.body(1).startswith("Columba finished reviewing")


def test_a_result_whose_label_went_again_gets_no_check(h, day):
    """The eligibility recheck comes first."""
    on_stage(h)
    d = running(h, day, minutes=30)
    leave_result(h)
    draft(h)
    d.look()
    d.look()
    label(h, "on-stage")
    d.c.poll()
    label(h)
    d.c.scheduler.tick()
    d.c.scheduler.wait()
    d.c.reconcile()
    d.c.display(NO_POLL)
    assert (h.job(1).state, h.job(1).reason) == (JobState.CANCELLED, "draft")
    assert len(h.world.checks) == 1 and h.world.reviews[1] == []
    assert h.world.body(1).startswith("Columba stopped reviewing")


def test_a_check_whose_end_is_unknown_is_read_before_the_head_comes_back(h, day, fake):
    """D4: GitHub ended the check, but its answer and the next reads were
    lost. The head waits for a read, then gets a new check."""
    on_stage(h)
    d = day()
    h.world.add(1)
    d.push(SHA)
    d.look()
    path = f"{REPO}/check-runs/{h.world.check()['id']}"
    update, read = fake.routes["PATCH", path], fake.routes["GET", path]

    def lost(request):
        update(request)
        fake.on("GET", path, 503)
        raise httpx.ReadError("lost", request=request)

    fake.on("PATCH", path, lost)
    draft(h)
    d.look()
    assert h.world.check()["status"] == "completed"
    label(h, "on-stage")
    d.to(30)
    assert h.job(1).state == JobState.CANCELLED and h.launches.calls == []
    fake.on("GET", path, read)
    d.look()
    assert h.job(1).state == JobState.RUNNING
    d.finish()
    assert [c["output"]["title"] for c in h.world.checks] == [
        "No verdict: the PR is no longer eligible",
        "Changes requested",
    ]
