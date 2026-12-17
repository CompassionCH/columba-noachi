from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest

from columba.config import RepoConfig
from columba.controller import publisher as publisher_module
from columba.controller.delta import Since
from columba.controller.diff import Diff
from columba.controller.eligibility import Launched, PullHead, recheck
from columba.controller.github import GitHub, GitHubApp, GitHubError, role_scopes
from columba.controller.publisher import Outcome, Publisher, guard_hits
from columba.controller.render import PauseReason, Reason, Status, Verdict
from columba.controller.sanitize import sanitize
from columba.controller.state import State
from tests.test_render import finding, result


@pytest.mark.parametrize(
    ("status", "retry_after", "delay"), [(403, "4", 4), (429, None, 60)]
)
def test_github_writes_are_paced_and_retry_once(fake, status, retry_after, delay):
    now = 0.0
    sent = []

    def sleep(seconds):
        nonlocal now
        now += seconds

    def response(request):
        sent.append((now, request.method, json.loads(request.content)))
        if len(sent) in (2, 3):
            headers = {"retry-after": retry_after} if retry_after else {}
            return httpx.Response(status, headers=headers, json={"message": "limited"})
        return {"id": 1}

    fake.on("POST", "/publication", response)
    fake.on("PATCH", "/publication", response)
    gh = GitHub(fake.http(), lambda: "fake", sleep=sleep, clock=lambda: now)
    assert gh.post("/publication", {"body": "create"}) == {"id": 1}
    with pytest.raises(GitHubError) as error:
        gh.patch("/publication", {"body": "update"})
    assert error.value.status == status
    assert sent == [
        (0, "POST", {"body": "create"}),
        (1, "PATCH", {"body": "update"}),
        (1 + delay, "PATCH", {"body": "update"}),
    ]


SHA = "a" * 40
BASE = "b" * 40
PR = "/repos/acme/site/pulls/1"
FILES = f"{PR}/files"
STARTED = "/repos/acme/site/issues/1/comments"
REVIEWS = f"{PR}/reviews"
CHECKS = "/repos/acme/site/check-runs"
CHECK_LIST = f"/repos/acme/site/commits/{SHA}/check-runs"
BOT = {"login": "columba[bot]", "type": "Bot"}
URL = "https://github.com/acme/site/pull/1#pullrequestreview-99"


class Clock:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


PAGE = ("Reading the changes (step 2 of 6), 8 min", "| Step | State | Time |")


def pr_data(number=1, sha=SHA, ref="18.0", state="open", **fields):
    return {
        "number": number,
        "head": {"sha": sha, "ref": "branch", "repo": {"full_name": "acme/site"}},
        "base": {"sha": BASE, "ref": ref},
        "user": {"login": "person", "type": "User"},
        "state": state,
        **fields,
    }


class Remote:
    """GitHub state survives swapping the publisher or its database."""

    def __init__(self, fake):
        self.fake = fake
        self.checks = []
        self.created = 40
        self.comments = {1: []}
        self.reviews = {1: []}
        self.add_pr(1)

        def checks(request):
            assert request.url.params["filter"] == "all"
            assert request.url.params["check_name"] == "Columba review"
            assert request.url.params["app_id"] == "42"
            return {"check_runs": self.checks}

        fake.on("GET", CHECK_LIST, checks)
        fake.on(
            "POST",
            CHECKS,
            lambda request: self.create(
                request, self.checks, CHECKS, {"app": {"id": 42}}
            ),
        )

    def add_pr(self, pr):
        self.comments.setdefault(pr, [])
        self.reviews.setdefault(pr, [])
        base = f"/repos/acme/site/pulls/{pr}"
        issue = f"/repos/acme/site/issues/{pr}/comments"
        self.fake.on("GET", base, pr_data(pr))
        self.fake.on("GET", f"{base}/files", [])
        self.fake.on("GET", issue, self.comments[pr])
        self.fake.on("GET", f"{base}/reviews", self.reviews[pr])
        self.fake.on(
            "POST",
            issue,
            lambda request: self.create(
                request,
                self.comments[pr],
                "/repos/acme/site/issues/comments",
                {"user": BOT},
            ),
        )
        self.fake.on(
            "POST",
            f"{base}/reviews",
            lambda request: self.create(
                request,
                self.reviews[pr],
                f"{base}/reviews",
                {"user": BOT, "state": "COMMENTED", "html_url": URL},
            ),
        )

    def create(self, request, collection, patch_base, extra):
        self.created += 1
        item = {"id": self.created, **json.loads(request.content), **extra}
        collection.append(item)

        def update(request):
            item.update(json.loads(request.content))
            return item

        self.fake.on("PATCH", f"{patch_base}/{self.created}", update)
        self.fake.on("GET", f"{patch_base}/{self.created}", item)
        if patch_base.endswith("/reviews"):
            self.fake.on(
                "GET",
                f"{patch_base}/{self.created}/comments",
                [
                    {
                        "id": 1000 * self.created + index,
                        "user": BOT,
                        "path": comment["path"],
                        "body": comment["body"],
                        "html_url": f"https://github.com/acme/site/pull/1"
                        f"#discussion_r{1000 * self.created + index}",
                    }
                    for index, comment in enumerate(item.get("comments", ()))
                ],
            )
        return item


@pytest.fixture
def setup(cfg, tmp_path, fake, rsa_key):
    cfg = replace(
        cfg,
        state_dir=tmp_path / "state",
        repos=(replace(cfg.repos[0], live_prs=(1,)), RepoConfig("other", ("18.0",))),
    )
    fake.on("GET", "/app", {"id": 42, "slug": "columba"})
    fake.on("GET", "/orgs/acme/installation", {"id": 7})
    fake.on(
        "POST",
        "/app/installations/7/access_tokens",
        {"token": "fake", "expires_at": "2099-01-01T00:00:00Z"},
    )
    return cfg, make_app(cfg, fake, rsa_key), Remote(fake)


def make_app(cfg, fake, rsa_key, clock=None):
    def sleep(seconds):
        if clock is not None:
            clock.now += seconds

    return GitHubApp(
        app_id=42,
        org=cfg.github.org,
        private_key=rsa_key[1],
        scopes=role_scopes(cfg),
        http=fake.http(),
        sleep=sleep,
        **({"monotonic": clock} if clock is not None else {}),
    )


def publisher(setup, mode="live", *, clock=None, state=None, sample=False):
    cfg, app, _ = setup
    cfg = replace(cfg, mode=mode)
    clock = clock or Clock()
    return Publisher(
        cfg,
        app,
        state
        or State(
            cfg.state_dir / "samples" / cfg.db_path.name if sample else cfg.db_path
        ),
        now=lambda: datetime.fromtimestamp(clock.now, UTC),
        sample=sample,
    )


def publication_requests(fake):
    return [
        request
        for request in fake.requests
        if request.method in {"POST", "PATCH", "PUT"}
        and request.url.path.startswith("/repos/")
    ]


@pytest.mark.parametrize("mode", ["dry-run", "replay", "live"])
@pytest.mark.parametrize(("repo", "number"), [("site", 1), ("site", 2), ("other", 1)])
def test_live_write_gate(setup, mode, repo, number):
    pub = publisher(setup, mode)
    assert pub.may_write(repo, number) == (
        mode == "live" and repo == "site" and number == 1
    )


@pytest.mark.parametrize("mode", ["dry-run", "live"])
def test_live_write_gate_with_live_prs_all(setup, mode):
    cfg, app, remote = setup
    cfg = replace(cfg, repos=(replace(cfg.repos[0], live_prs=None), cfg.repos[1]))
    pub = publisher((cfg, app, remote), mode)
    assert pub.may_write("site", 2) == (mode == "live")
    assert not pub.may_write("other", 2)


@pytest.mark.parametrize(
    ("mode", "number"), [("dry-run", 1), ("replay", 1), ("live", 2)]
)
def test_closed_gate_writes_equivalent_files(setup, fake, mode, number):
    cfg, _, remote = setup
    remote.add_pr(number)
    head = PullHead.from_api("site", pr_data(number))
    pub = publisher(setup, mode)
    pub.start(head, 2)
    pub.set_status(head, Status.RUNNING)
    pub.show_page(head, *PAGE)
    assert pub.publish_review(head, result(finding()), secrets=()) == Outcome.PUBLISHED
    pub.finish(head, Verdict.CHANGES_REQUESTED, None)
    pub.set_status(head, Status.DONE, verdict=Verdict.CHANGES_REQUESTED)

    directory = cfg.state_dir / "dry-run" / "site" / str(number) / SHA
    assert (
        (directory / "started.md")
        .read_text()
        .endswith(f"<!-- columba:started head={SHA} -->")
    )
    checks = [
        json.loads(line)
        for line in (directory / "check.jsonl").read_text().splitlines()
    ]
    assert [check["status"] for check in checks] == [
        "queued",
        "in_progress",
        "completed",
    ]
    request = json.loads((directory / "review.json").read_text())
    assert request["event"] == "COMMENT"
    assert request["commit_id"] == SHA
    assert (directory / "review.md").read_text() == request["body"]
    assert (directory / "findings.json").is_file()
    assert not publication_requests(fake)


def test_started_comment_is_edited_with_typed_templates(setup, fake):
    cfg, app, remote = setup
    cfg = replace(cfg, mode="live", spend=replace(cfg.spend, gate_ratio=0.375))
    pub = Publisher(cfg, app, State(cfg.db_path))
    head = PullHead.from_api("site", pr_data())
    pub.start(head, 5)
    marker = f"<!-- columba:started head={SHA} -->"
    assert remote.comments[1][0]["body"] == (
        f"Columba will review `aaaaaaa`. Position 5 in the queue.\n\n{marker}"
    )
    pub.set_status(head, "waiting_ok")
    assert remote.comments[1][0]["body"] == (
        "The review of `aaaaaaa` is estimated above 37.5% of the monthly budget, so it "
        "waits for an approver's OK. To approve, someone listed in "
        f"`github.gate_approvers` must comment `/columba go {SHA}` on this PR."
        f"\n\n{marker}"
    )
    pub.set_status(head, "e2e_blocked", reason=Reason.UNKNOWN_PUSHER)
    assert remote.comments[1][0]["body"] == (
        f"E2E tests are blocked for `aaaaaaa`: the pusher is unknown. "
        f"The code review goes on.\n\n{marker}"
    )
    for status, details in [
        ("superseded", {"new_sha": "Z" * 40}),
        ("e2e_blocked", {"reason": "agent output"}),
        ("done", {"verdict": "agent output"}),
        (
            "done",
            {"verdict": Verdict.CHANGES_REQUESTED, "review_url": "https://evil.test"},
        ),
    ]:
        with pytest.raises(ValueError):
            pub.set_status(head, status, **details)
    assert len(fake.calls("POST", STARTED)) == 1


def test_paused_uses_the_configured_runaway_factor_and_can_resume(setup, fake):
    """Story 1.5 AC5: the paused status, not final (resume is story 3.2)."""
    cfg, app, remote = setup
    cfg = replace(cfg, mode="live", spend=replace(cfg.spend, runaway_factor=2.5))
    pub = Publisher(cfg, app, State(cfg.db_path))
    head = PullHead.from_api("site", pr_data())
    pub.start(head, 1)
    marker = f"<!-- columba:started head={SHA} -->"
    pub.set_status(head, Status.PAUSED, pause=PauseReason.RUNAWAY)
    assert remote.comments[1][0]["body"] == (
        "Columba paused its review of `aaaaaaa`: its next model call could have "
        f"taken it past 2.5× its estimate. The work so far is kept.\n\n{marker}"
    )
    pub.set_status(head, "paused", pause="funds")
    assert "the room left in this month's budget" in remote.comments[1][0]["body"]
    with pytest.raises(ValueError):
        pub.set_status(head, Status.PAUSED, pause="agent output")
    pub.set_status(head, Status.RUNNING)
    assert remote.comments[1][0]["body"].startswith("Columba is reviewing")


def test_a_check_has_one_run_from_the_queue_to_its_verdict(setup, fake):
    _, _, remote = setup
    pub = publisher(setup)
    head = PullHead.from_api("site", pr_data())
    pub.start(head, 2)
    check = remote.checks[0]
    assert check["name"] == "Columba review"
    assert check["external_id"] == f"site#1@{SHA}"
    assert check["status"] == "queued"
    assert check["output"]["title"] == "Queued"
    assert check["output"]["summary"] == "Position 2 in the queue."

    pub.set_queue_position(head, 1)
    assert check["output"]["summary"] == "Position 1 in the queue."
    pub.show_page(head, *PAGE)
    assert check["status"] == "in_progress"
    assert (check["output"]["title"], check["output"]["summary"]) == PAGE
    pub.show_page(head, "Testing the changes (step 4 of 6), 27 min", "later")
    assert check["output"]["title"].startswith("Testing")
    pub.finish(head, None, Reason.PR_CLOSED)
    ended = {**check, "output": dict(check["output"])}
    assert (check["status"], check["conclusion"]) == ("completed", "neutral")
    assert check["output"]["title"] == "No verdict: PR closed"
    pub.show_page(head, *PAGE)
    pub.set_queue_position(head, 1)
    pub.finish(head, Verdict.NO_BLOCKING_ISSUES, None)
    assert check == ended
    assert len(fake.calls("PATCH", f"{CHECKS}/{check['id']}")) == 4
    assert len(fake.calls("POST", CHECKS)) == 1


# --- story 9.4: the page of a running review ------------------------------------


def hold_page(fake, path):
    """GitHub's answer to the next page update waits for `release`."""
    sent, release = threading.Event(), threading.Event()
    update = fake.routes["PATCH", path]

    def slow(request):
        if json.loads(request.content)["status"] == "in_progress":
            sent.set()
            assert release.wait(20)
        return update(request)

    fake.on("PATCH", path, slow)
    return sent, release


def test_a_page_stuck_at_github_holds_back_neither_the_review_nor_the_rest(setup, fake):
    """D7: the review is posted meanwhile; the verdict alone waits for the
    page's request to be over, so that it cannot land after it."""
    _, _, remote = setup
    pub = publisher(setup)
    head = PullHead.from_api("site", pr_data())
    pub.start(head, status=Status.RUNNING)
    check = remote.checks[0]
    sent, release = hold_page(fake, f"{CHECKS}/{check['id']}")
    with ThreadPoolExecutor(max_workers=1) as pool:
        late = pool.submit(pub.show_page, head, *PAGE)
        assert sent.wait(5)
        began = time.monotonic()
        publish = pub.publish_review(head, result(finding()), secrets=())
        assert publish == Outcome.PUBLISHED and len(remote.reviews[1]) == 1
        assert time.monotonic() - began < 2
        verdict = (head, Verdict.CHANGES_REQUESTED, None)
        assert pub.finalize(*verdict, status=Status.DONE) == Outcome.PENDING
        assert time.monotonic() - began < 5
        assert check["status"] == "in_progress"
        release.set()
        late.result(5)
        assert pub.finalize(*verdict, status=Status.DONE) is None
    assert (check["status"], check["conclusion"]) == ("completed", "failure")
    assert check["output"]["title"] == "Changes requested"


def test_a_page_without_an_answer_keeps_the_verdict_back(setup, fake, monkeypatch):
    """Its connection died after it was sent: GitHub may still land it."""
    monkeypatch.setattr(publisher_module, "PAGE_LOCK_SECONDS", 0.05)
    _, _, remote = setup
    pub = publisher(setup)
    head = PullHead.from_api("site", pr_data())
    pub.start(head, status=Status.RUNNING)
    check = remote.checks[0]
    path = f"{CHECKS}/{check['id']}"
    update = fake.routes["PATCH", path]
    verdict = (head, Verdict.NO_BLOCKING_ISSUES, None)
    waited = []

    def lost(request):
        fake.on("PATCH", path, update)
        raise httpx.ReadError("connection reset", request=request)

    def still_at_it(seconds):
        if seconds == publisher_module.GITHUB_REQUEST_SECONDS:
            waited.append(pub.finish(*verdict))
            assert check["status"] == "in_progress"

    fake.on("PATCH", path, lost)
    monkeypatch.setattr(publisher_module.time, "sleep", still_at_it)
    with pytest.raises(httpx.ReadError):
        pub.show_page(head, *PAGE)
    assert waited == [Outcome.PENDING]
    assert pub.finish(*verdict) is None
    assert (check["status"], check["conclusion"]) == ("completed", "success")


def test_a_page_never_follows_the_verdict_sent_while_it_read_the_check(setup, fake):
    _, _, remote = setup
    pub = publisher(setup)
    head = PullHead.from_api("site", pr_data())
    pub.start(head, status=Status.RUNNING)
    check = remote.checks[0]
    path = f"{CHECKS}/{check['id']}"
    read = fake.routes["GET", path]

    def finished_meanwhile(request):
        fake.on("GET", path, read)
        running = dict(check)
        pub.finish(head, Verdict.NO_BLOCKING_ISSUES, None)
        return running

    fake.on("GET", path, finished_meanwhile)
    pub.show_page(head, *PAGE)
    assert (check["status"], check["conclusion"]) == ("completed", "success")
    assert check["output"]["title"] == "No blocking issues"


def test_a_page_never_reopens_a_check_only_github_knows_ended(setup, fake, tmp_path):
    _, _, remote = setup
    head = PullHead.from_api("site", pr_data())
    first = publisher(setup)
    first.start(head, 1)
    first.finish(head, Verdict.CHANGES_REQUESTED, None)
    shutil.rmtree(setup[0].state_dir / "publication")  # the local record is lost
    fresh = publisher(setup, state=State(tmp_path / "new.sqlite"))
    fresh.start(head, status=Status.RUNNING)
    fresh.show_page(head, *PAGE)
    assert remote.checks[0]["status"] == "completed"
    assert remote.checks[0]["output"]["title"] == "Changes requested"


@pytest.mark.parametrize("status", [403, 429, 502])
def test_a_refused_page_raises_at_once_and_is_not_sent_again(
    setup, fake, rsa_key, status
):
    """The next page replaces it; waiting here would hold the page lock."""
    cfg, _, remote = setup
    clock = Clock()
    pub = publisher((cfg, make_app(cfg, fake, rsa_key, clock), remote))
    head = PullHead.from_api("site", pr_data())
    pub.start(head, status=Status.RUNNING)
    path = f"{CHECKS}/{remote.checks[0]['id']}"
    fake.on("PATCH", path, status)
    before = clock.now
    with pytest.raises(GitHubError):
        pub.show_page(head, *PAGE)
    assert len(fake.calls("PATCH", path)) == 1
    assert clock.now - before <= 1


def test_the_check_state_of_the_version_before_is_read(setup, fake):
    """It kept a progress deadline and event there."""
    cfg, _, remote = setup
    head = PullHead.from_api("site", pr_data())
    publisher(setup).start(head, status=Status.RUNNING)
    (path,) = (cfg.state_dir / "publication").rglob(".check-state.json")
    data = json.loads(path.read_text())
    path.write_text(json.dumps({**data, "last_progress": 12.5, "latest_event": "x"}))
    pub = publisher(setup)
    pub.show_page(head, *PAGE)
    assert remote.checks[0]["output"]["title"] == PAGE[0]
    assert not pub.shown_final("site", 1, SHA)


@pytest.mark.parametrize(
    ("changed", "expected", "message"),
    [
        ({"state": "closed"}, Outcome.CLOSED, "in the queue"),
        ({"sha": "c" * 40}, Outcome.SUPERSEDED, "A newer commit `ccccccc` replaced"),
        ({"ref": "17.0"}, Outcome.SUPERSEDED, "The target branch changed"),
    ],
)
def test_review_rechecks_pr_and_marks_the_old_head(
    setup, fake, changed, expected, message
):
    _, _, remote = setup
    pub = publisher(setup)
    head = PullHead.from_api("site", pr_data())
    pub.start(head, 1)
    fake.on("GET", PR, pr_data(**changed))

    assert pub.publish_review(head, result(finding()), secrets=()) == expected
    assert message in remote.comments[1][0]["body"]
    assert not fake.calls("POST", REVIEWS)


def test_pr_is_refetched_after_files_and_review_reconciliation(setup, fake):
    _, _, remote = setup
    pub = publisher(setup)
    head = PullHead.from_api("site", pr_data())
    pub.start(head, 1)

    def list_reviews(request):
        fake.on("GET", PR, pr_data(ref="17.0"))
        return []

    fake.on("GET", REVIEWS, list_reviews)
    assert pub.publish_review(head, result(finding()), secrets=()) == Outcome.SUPERSEDED
    assert "The target branch changed" in remote.comments[1][0]["body"]
    assert not fake.calls("POST", REVIEWS)


@pytest.mark.parametrize(
    ("key", "value", "patch", "secrets", "expected"),
    [
        ("why", "person@hidden.test", None, (), Outcome.HELD),
        ("why", "person@hidden.test", "-person@hidden.test", (), Outcome.PUBLISHED),
        ("why", "person@hidden.test", " person@hidden.test", (), Outcome.HELD),
        ("why", "person@example.com", None, (), Outcome.PUBLISHED),
        ("what", "ghs_testvalueonly", "+ghs_testvalueonly", (), Outcome.HELD),
        (
            "coverage_file",
            "some/exact synthetic secret.py",
            None,
            ("exact synthetic secret",),
            Outcome.HELD,
        ),
        ("why", "person[at](@)@hidden.test", None, (), Outcome.HELD),
    ],
)
def test_guard_runs_on_raw_results_before_publication(
    setup, fake, key, value, patch, secrets, expected
):
    cfg, _, remote = setup
    pub = publisher(setup)
    head = PullHead.from_api("site", pr_data())
    pub.start(head, 1)
    fake.on(
        "GET",
        FILES,
        [
            {
                "filename": "checkout.py",
                "patch": "@@ -40,2 +40,2 @@\n prior\n" + (patch or "") + "\n next",
            }
        ],
    )
    data = result(finding())
    if key == "coverage_file":
        data["coverage"][0]["files"] = [value]
    else:
        data["findings"][0][key] = value

    assert pub.publish_review(head, data, secrets=secrets) == expected
    if expected == Outcome.HELD:
        assert not fake.calls("POST", REVIEWS)
        assert "it contained personal data" in remote.comments[1][0]["body"]
        assert remote.checks[0]["conclusion"] == "neutral"
        assert remote.checks[0]["output"]["title"] == "No verdict: result held"
        copies = list(cfg.state_dir.rglob("findings.json"))
        assert len(copies) == 1 and json.loads(copies[0].read_text()) == data
        assert value not in json.dumps(publication_bodies(fake))
    else:
        assert len(fake.calls("POST", REVIEWS)) == 1


def publication_bodies(fake):
    return [json.loads(request.content) for request in publication_requests(fake)]


@pytest.mark.parametrize("identifier", ["reader@xn--bcher-kva.test", "0800 123 456"])
def test_review_holds_additional_identifier_forms_with_no_diff(setup, fake, identifier):
    head = PullHead.from_api("site", pr_data())
    pub = publisher(setup)
    pub.start(head, 1)

    assert (
        pub.publish_review(head, result(finding(why=identifier)), secrets=())
        == Outcome.HELD
    )
    assert not fake.calls("POST", REVIEWS)


@pytest.mark.parametrize("inline", [True, False], ids=["inline", "body-only"])
def test_guard_holds_a_review_if_joined_finding_prose_contains_private_data(
    setup, fake, inline
):
    _, _, remote = setup
    pub = publisher(setup)
    head = PullHead.from_api("site", pr_data())
    pub.start(head, 1)
    fake.on(
        "GET",
        FILES,
        [{"filename": "checkout.py", "patch": "@@ -41 +41,2 @@\n prior\n+next"}],
    )
    path = "checkout.py" if inline else "outside.py"
    data = result(
        finding(
            path=path, what="private [fixture](https://example.com)  ", why="  token"
        )
    )

    assert pub.publish_review(head, data, secrets=("private fixture token",)) == (
        Outcome.HELD
    )
    assert not fake.calls("POST", REVIEWS)
    assert remote.checks[0]["output"]["title"] == "No verdict: result held"


def test_review_uses_paginated_right_side_ranges_and_retries_422(setup, fake):
    _, _, remote = setup
    pub = publisher(setup)
    head = PullHead.from_api("site", pr_data())
    fake.on(
        "GET",
        FILES,
        lambda request: httpx.Response(
            200,
            headers={"link": '<https://api.github.com/second-page>; rel="next"'},
            json=[{"filename": "file.png"}],
        ),
    )
    fake.on(
        "GET",
        "/second-page",
        [{"filename": "checkout.py", "patch": "@@ -42 +42,2 @@\n prior\n+next"}],
    )
    attempts = []

    def create(request):
        attempts.append(json.loads(request.content))
        assert fake.requests[-2].url.path == PR
        if len(attempts) == 1:
            return httpx.Response(422, json={"message": "line cannot be resolved"})
        return remote.create(
            request,
            remote.reviews[1],
            REVIEWS,
            {
                "state": "COMMENTED",
                "user": BOT,
                "html_url": URL,
            },
        )

    fake.on("POST", REVIEWS, create)
    done_by = "Done by: Claude Sonnet 5.5, high effort, Claude Code 2.1.330, 0.08 $"
    assert pub.publish_review(
        head, result(finding(start_line=42, line=43)), secrets=(), done_by=done_by
    ) == (Outcome.PUBLISHED)
    assert [attempt["event"] for attempt in attempts] == ["COMMENT", "COMMENT"]
    assert [attempt["commit_id"] for attempt in attempts] == [SHA, SHA]
    assert attempts[0]["comments"] == [
        {
            "path": "checkout.py",
            "line": 43,
            "side": "RIGHT",
            "start_line": 42,
            "start_side": "RIGHT",
            "body": (
                "**Unvalidated amount** (must fix)\n\nWhat happened "
                "Why it matters\n\nFix: Validate the amount"
            ),
        }
    ]
    assert (
        "#### Must fix\n\n- Unvalidated amount (`checkout.py:42-43`)."
        in attempts[0]["body"]
    )
    assert "What happened" not in attempts[0]["body"]
    assert not attempts[1].get("comments")
    assert "Fix: Validate the amount" in attempts[1]["body"]
    assert all(attempt["body"].splitlines()[-3] == done_by for attempt in attempts)
    assert pub.review_url(head) == URL


def complete(pub, head):
    pub.finish(head, Verdict.CHANGES_REQUESTED, None)
    pub.set_status(
        head,
        Status.DONE,
        verdict=Verdict.CHANGES_REQUESTED,
        review_url=pub.review_url(head),
    )


def test_remote_objects_reused_with_empty_state_and_left_final(setup, fake, tmp_path):
    _, _, remote = setup
    head = PullHead.from_api("site", pr_data())
    original = publisher(setup)
    data = result(finding())
    original.start(head, 1)
    assert original.publish_review(head, data, secrets=()) == Outcome.PUBLISHED
    complete(original, head)
    bodies = publication_bodies(fake)
    fresh = publisher(setup, state=State(tmp_path / "new.sqlite"))

    fresh.start(head, 13)
    fresh.set_status(head, Status.RUNNING)
    fresh.show_page(head, *PAGE)
    assert fresh.publish_review(head, data, secrets=()) == Outcome.ALREADY_PUBLISHED
    fresh.finish(head, None, Reason.INVALID_RESULT)
    fresh.set_status(head, Status.HELD)
    assert publication_bodies(fake) == bodies
    assert remote.checks[0]["conclusion"] == "failure"
    assert remote.comments[1][0]["body"].endswith(
        f"The review: {URL}\n\n<!-- columba:started head={SHA} -->"
    )


@pytest.mark.parametrize("kind", ["started", "check", "review"])
def test_reconciles_crash_after_create_and_delayed_listings(setup, fake, kind):
    _, _, remote = setup
    head = PullHead.from_api("site", pr_data())
    data = result(finding())
    post_path, list_path = {
        "started": (STARTED, STARTED),
        "check": (CHECKS, CHECK_LIST),
        "review": (REVIEWS, REVIEWS),
    }[kind]
    create = fake.routes[("POST", post_path)]
    listing = fake.routes[("GET", list_path)]
    empty = {"check_runs": []} if kind == "check" else []

    def disconnected(request):
        create(request)
        fake.on("GET", list_path, empty)
        fake.on("POST", post_path, create)
        raise httpx.ReadError("lost after the server write", request=request)

    def next_attempt(pub):
        if kind == "review":
            return pub.publish_review(head, data, secrets=())
        return pub.start(head, 1)

    fake.on("POST", post_path, disconnected)
    with pytest.raises(httpx.ReadError):
        next_attempt(publisher(setup))
    assert next_attempt(publisher(setup)) == Outcome.PENDING
    assert next_attempt(publisher(setup)) == Outcome.PENDING
    fake.on("GET", list_path, listing)
    expected = Outcome.ALREADY_PUBLISHED if kind == "review" else None
    assert next_attempt(publisher(setup)) == expected
    assert len(fake.calls("POST", post_path)) == 1


def test_pending_can_retry_only_after_its_window_expires(setup, fake):
    _, _, remote = setup
    head = PullHead.from_api("site", pr_data())
    clock = Clock()
    fake.on("POST", REVIEWS, 503)
    with pytest.raises(GitHubError):
        publisher(setup, clock=clock).publish_review(
            head, result(finding()), secrets=()
        )
    clock.advance(600)
    pub = publisher(setup, clock=clock)
    assert pub.publish_review(head, result(finding()), secrets=()) == Outcome.PENDING
    assert len(fake.calls("POST", REVIEWS)) == 1
    fake.on(
        "POST",
        REVIEWS,
        lambda request: remote.create(
            request,
            remote.reviews[1],
            REVIEWS,
            {"user": BOT, "state": "COMMENTED"},
        ),
    )
    clock.advance(1)
    assert pub.publish_review(head, result(finding()), secrets=()) == Outcome.PUBLISHED
    assert len(fake.calls("POST", REVIEWS)) == 2
    assert len(remote.reviews[1]) == 1


def test_two_prs_on_one_commit_have_separate_check_runs(setup):
    cfg, app, remote = setup
    remote.add_pr(2)
    cfg = replace(cfg, repos=(replace(cfg.repos[0], live_prs=(1, 2)),), mode="live")
    pub = Publisher(cfg, app, State(cfg.db_path))
    for pr in (1, 2):
        pub.start(PullHead.from_api("site", pr_data(pr)), pr)
    assert [item["external_id"] for item in remote.checks] == [
        f"site#1@{SHA}",
        f"site#2@{SHA}",
    ]


def test_does_not_reconcile_objects_with_wrong_identity_or_marker(setup):
    _, _, remote = setup
    head = PullHead.from_api("site", pr_data())
    started = {"body": f"<!-- columba:started head={SHA} -->", "id": 1, "user": BOT}
    remote.comments[1].extend(
        [
            {**started, "user": {"type": "User", "login": "columba[bot]"}},
            {**started, "user": {"type": "Bot", "login": "other[bot]"}},
            {**started, "body": started["body"] + "\n"},
        ]
    )
    check = {"name": "Columba review", "external_id": f"site#1@{SHA}", "id": 2}
    remote.checks.extend(
        [
            {**check, "app": {"id": 9}},
            {**check, "name": "Other review", "app": {"id": 42}},
        ]
    )
    review = {
        "body": f"<!-- columba:head={SHA} -->",
        "id": 3,
        "user": BOT,
        "commit_id": SHA,
        "state": "COMMENTED",
    }
    remote.reviews[1].extend(
        [
            {**review, "state": "CHANGES_REQUESTED"},
            {**review, "commit_id": BASE},
            {**review, "user": {"type": "Bot", "login": "other[bot]"}},
        ]
    )

    pub = publisher(setup)
    pub.start(head, 1)
    assert pub.publish_review(head, result(finding()), secrets=()) == Outcome.PUBLISHED
    assert len(remote.comments[1]) == 4
    assert len(remote.checks) == 3
    assert len(remote.reviews[1]) == 4


def test_invalid_results_and_http_errors_keep_values_out_of_logs(setup, fake, caplog):
    head = PullHead.from_api("site", pr_data())
    sentinel = "PRIVATE-FINDINGS-SENTINEL"
    pub = publisher(setup)

    invalid = result(finding(level=sentinel))
    assert pub.publish_review(head, invalid, secrets=()) == Outcome.INVALID
    assert (
        pub.publish_review(head, result(finding(), head_sha=BASE), secrets=())
        == Outcome.INVALID
    )
    assert not publication_requests(fake)
    fake.on(
        "POST",
        REVIEWS,
        lambda request: httpx.Response(
            500, json={"message": "PRIVATE-GITHUB-SENTINEL"}
        ),
    )
    with pytest.raises(GitHubError, match="PRIVATE-GITHUB-SENTINEL"):
        pub.publish_review(head, result(finding(why=sentinel)), secrets=())
    assert "PRIVATE-FINDINGS-SENTINEL" not in caplog.text
    assert "PRIVATE-GITHUB-SENTINEL" not in caplog.text


def test_rate_limit_retry_rechecks_the_target_before_sending_again(setup, fake):
    cfg, _, remote = setup
    pub = publisher(setup)
    head = PullHead.from_api("site", pr_data())
    pub.start(head, 1)

    def limited(request):
        fake.on("GET", PR, pr_data(ref="17.0"))
        return httpx.Response(429, headers={"retry-after": "1"})

    fake.on("POST", REVIEWS, limited)
    assert pub.publish_review(head, result(finding()), secrets=()) == Outcome.SUPERSEDED
    assert len(fake.calls("POST", REVIEWS)) == 1
    state = State(cfg.db_path)
    with closing(state.db):
        assert state.get_post("site", 1, SHA, "review")["state"] == "pending"


@pytest.fixture
def publish_test(setup, fake, monkeypatch):
    from columba import cli

    cfg, app, _ = setup
    fake.on("GET", "/orgs/acme/teams/staff/members", [{"login": "person"}])
    monkeypatch.setattr(cli, "new_http_client", fake.http)
    monkeypatch.setattr(
        cli.GitHubApp, "from_config", classmethod(lambda cls, cfg, http: app)
    )

    def run(source, *, mode="live"):
        monkeypatch.setattr(
            cli.config_mod, "load", lambda path: replace(cfg, mode=mode)
        )
        return cli.main(["publish-test", "--pr", "1", "--findings", str(source)])

    return run


def test_cli_sample_dry_run_writes_body_only(setup, fake, publish_test):
    cfg, _, _ = setup
    fake.on(
        "GET",
        FILES,
        [
            {
                "filename": "website_compassion/controllers/checkout.py",
                "patch": "@@ -42 +42 @@\n-old\n+new",
            }
        ],
    )
    assert publish_test("sample", mode="dry-run") == 0
    assert not publication_requests(fake)
    directory = cfg.state_dir / "samples" / "dry-run" / "site" / "1" / SHA
    payload = json.loads((directory / "review.json").read_text())
    assert payload["commit_id"] == SHA
    assert not payload.get("comments")
    assert "in the queue" not in (directory / "started.md").read_text()
    history = [
        json.loads(line)
        for line in (directory / "check.jsonl").read_text().splitlines()
    ]
    assert [item["output"]["title"] for item in history] == [
        "Queued",
        "Changes requested",
    ]


def test_cli_sample_live_run_is_idempotent(setup, fake, publish_test):
    _, _, remote = setup
    assert publish_test("sample") == 0
    assert len(fake.calls("POST", STARTED)) == 1
    assert len(fake.calls("POST", CHECKS)) == 1
    assert len(fake.calls("POST", REVIEWS)) == 1
    assert remote.checks[0]["status"] == "completed"
    assert remote.checks[0]["conclusion"] == "failure"
    assert URL in remote.comments[1][0]["body"]
    before = publication_bodies(fake)
    assert publish_test("sample") == 0
    assert publication_bodies(fake) == before


def test_live_publication_ignores_sample_posts_and_local_state(setup, publish_test):
    _, _, remote = setup
    head = PullHead.from_api("site", pr_data())
    assert publish_test("sample") == 0
    assert remote.reviews[1][0]["body"].endswith(f"<!-- columba:head={SHA} sample -->")
    assert remote.checks[0]["external_id"] == f"site#1@{SHA}~sample"
    pub = publisher(setup)
    assert not pub.publication_attempted("site", 1, SHA)
    assert pub.review_status(head) is None
    assert pub.start(head, 1) is None
    assert pub.publish_review(head, result(finding()), secrets=()) == Outcome.PUBLISHED
    assert len(remote.reviews[1]) == len(remote.comments[1]) == len(remote.checks) == 2
    assert remote.reviews[1][1]["body"].endswith(f"<!-- columba:head={SHA} -->")
    assert remote.checks[1]["external_id"] == f"site#1@{SHA}"


def test_installed_wheel_publish_test_can_load_the_sample(tmp_path):
    repo = Path(__file__).resolve().parents[1]
    wheels = tmp_path / "wheels"
    target = tmp_path / "installed"
    subprocess.run(
        ["uv", "build", "--offline", "--wheel", "--out-dir", str(wheels)],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
    )
    (wheel,) = wheels.glob("columba-*.whl")
    subprocess.run(
        [
            "uv",
            "pip",
            "install",
            "--offline",
            "--no-deps",
            "--target",
            str(target),
            str(wheel),
        ],
        cwd=tmp_path,
        check=True,
        capture_output=True,
        text=True,
    )
    script = """
import runpy
import sys
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

from columba import cli, config
from columba.controller.github import GitHub
from tests.conftest import BASE_CONFIG, FakeGitHub
from tests.test_publisher import Remote, publication_requests

target = Path(sys.argv[1])
assert Path(cli.__file__).is_relative_to(target)
fake = FakeGitHub()
Remote(fake)
fake.on("GET", "/orgs/acme/teams/staff/members", [{"login": "person"}])
cfg = config.parse(BASE_CONFIG, secrets_dir=str(Path.cwd() / "synthetic-secrets"))
cli.config_mod.load = lambda path: replace(cfg, state_dir=Path.cwd() / "state")
cli.new_http_client = fake.http
cli.GitHubApp.from_config = lambda cfg, http: SimpleNamespace(
    client=lambda role, **kwargs: GitHub(http, lambda: "synthetic")
)
entrypoint = target / "bin" / "columba"
sys.argv = [str(entrypoint), "publish-test", "--pr", "1", "--findings", "sample"]
try:
    runpy.run_path(str(entrypoint), run_name="__main__")
except SystemExit as exit:
    assert exit.code == 0, exit.code
assert len(list((Path.cwd() / "state").rglob("review.json"))) == 1
assert not publication_requests(fake)
"""
    result = subprocess.run(
        [sys.executable, "-c", script, str(target)],
        cwd=tmp_path,
        env={**os.environ, "PYTHONPATH": os.pathsep.join(map(str, (target, repo)))},
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.parametrize(
    ("state", "status", "code", "comment", "title"),
    [
        (SHA, "reviewed", 0, "no blocking issues", "No blocking issues"),
        (
            SHA,
            "partial",
            0,
            "no verdict: coverage incomplete",
            "No verdict: coverage incomplete",
        ),
        (BASE, "reviewed", 1, "could not finish", "No verdict: invalid result"),
    ],
)
def test_cli_file_is_local_even_on_live_allowlist(
    setup, fake, tmp_path, publish_test, state, status, code, comment, title
):
    cfg, _, _ = setup
    data = tmp_path / "input.json"
    data.write_text(json.dumps(result(head_sha=state, status=status)))
    assert publish_test(data) == code
    assert not publication_requests(fake)
    directory = cfg.state_dir / "dry-run" / "site" / "1" / SHA
    assert comment in (directory / "started.md").read_text()
    check = json.loads((directory / "check.jsonl").read_text().splitlines()[-1])
    assert check["output"]["title"] == title
    assert (directory / "review.json").is_file() == (code == 0)


@pytest.mark.parametrize(
    ("pr", "roster", "reason"),
    [
        (pr_data(draft=True), [{"login": "person"}], "draft"),
        (pr_data(state="closed"), [{"login": "person"}], "PR is closed"),
        (pr_data(), [], "Roster is empty"),
        (pr_data(), 404, "Cannot read the roster"),
        (pr_data(), [{"login": "another"}], "not in the roster"),
    ],
)
def test_cli_refuses_before_writing(
    setup, fake, publish_test, capsys, pr, roster, reason
):
    cfg, _, _ = setup
    fake.on("GET", PR, pr)
    fake.on("GET", "/orgs/acme/teams/staff/members", roster)
    assert publish_test("sample") == 2
    assert reason in capsys.readouterr().out
    assert not cfg.state_dir.exists()
    assert not publication_requests(fake)


def test_cli_refuses_if_roster_read_disconnects(setup, fake, publish_test, capsys):
    cfg, _, _ = setup

    def disconnect(request):
        raise httpx.ReadError("transport sentinel", request=request)

    fake.on("GET", "/orgs/acme/teams/staff/members", disconnect)
    assert publish_test("sample") == 2
    assert "Cannot read the roster" in capsys.readouterr().out
    assert not cfg.state_dir.exists()
    assert not publication_requests(fake)


@pytest.mark.parametrize(
    ("changed", "check_title", "comment"),
    [
        ({"state": "closed"}, "No verdict: PR closed", "Columba is reviewing"),
        ({"sha": "c" * 40}, "No verdict: superseded", "A newer commit"),
        ({"ref": "17.0"}, "No verdict: superseded", "The target branch changed"),
    ],
)
def test_cli_finishes_when_the_pr_changes(
    setup, fake, publish_test, changed, check_title, comment
):
    _, _, remote = setup
    initial = iter([pr_data(), pr_data(**changed)])
    fake.on("GET", PR, lambda request: next(initial))
    assert publish_test("sample") == 0
    assert not fake.calls("POST", REVIEWS)
    assert remote.checks[0]["output"]["title"] == check_title
    assert remote.checks[0]["conclusion"] == "neutral"
    assert comment in remote.comments[1][0]["body"]


@pytest.mark.parametrize(
    ("changed", "reason", "comment"),
    [
        ({"state": "closed"}, Reason.PR_CLOSED, "Columba is reviewing"),
        ({"sha": "c" * 40}, Reason.SUPERSEDED, "A newer commit"),
        ({"ref": "17.0"}, Reason.SUPERSEDED, "The target branch changed"),
    ],
)
@pytest.mark.parametrize("lookup_fails", [False, True])
def test_cli_confirms_neutral_if_target_changes_before_first_review_post(
    setup, fake, publish_test, changed, reason, comment, lookup_fails
):
    cfg, _, remote = setup

    def move_target_on_final_listing(request):
        if fake.calls("GET", FILES):
            fake.on("GET", PR, pr_data(**changed))
            if lookup_fails:
                check_path = f"{CHECKS}/{remote.checks[0]['id']}"
                fake.on("GET", check_path, 503)
        return []

    fake.on("GET", REVIEWS, move_target_on_final_listing)
    code = publish_test("sample")
    assert not fake.calls("POST", REVIEWS)
    assert code == (3 if lookup_fails else 0)
    check = remote.checks[0]
    assert check["status"] == ("queued" if lookup_fails else "completed")
    state = State(cfg.state_dir / "samples" / cfg.db_path.name)
    with closing(state.db):
        assert state.get_post("site", 1, SHA, "review") is None
    assert remote.comments[1][0]["body"].startswith(comment)
    if lookup_fails:
        fake.on("GET", f"{CHECKS}/{check['id']}", check)
        head = PullHead.from_api("site", pr_data())
        assert publisher(setup, sample=True).finalize(head, None, reason) is None
    assert check["status"] == "completed"
    assert check["conclusion"] == "neutral"
    assert check["output"]["title"] == f"No verdict: {reason}"


def test_cli_does_not_echo_github_error_or_finalize_pending_review(
    setup, fake, publish_test, caplog, capsys
):
    _, _, remote = setup
    fake.on(
        "POST",
        REVIEWS,
        lambda request: httpx.Response(
            500, json={"message": "REMOTE-PRIVATE-SENTINEL"}
        ),
    )
    assert publish_test("sample") == 1
    assert "REMOTE-PRIVATE-SENTINEL" not in caplog.text
    assert "REMOTE-PRIVATE-SENTINEL" not in capsys.readouterr().out
    before = publication_bodies(fake)
    assert publish_test("sample") == 3
    assert publication_bodies(fake) == before
    assert remote.checks[0]["status"] == "queued"
    assert remote.comments[1][0]["body"].startswith("Columba is reviewing")


def test_pending_window_starts_again_at_a_lost_rate_limit_retry(setup, fake, rsa_key):
    cfg, _, remote = setup
    clock = Clock()
    setup = (cfg, make_app(cfg, fake, rsa_key, clock), remote)
    head = PullHead.from_api("site", pr_data())
    attempts = []

    def create(request):
        attempts.append(clock.now)
        if len(attempts) == 1:
            return httpx.Response(429, headers={"retry-after": "660"})
        item = remote.create(
            request,
            remote.reviews[1],
            REVIEWS,
            {"user": BOT, "state": "COMMENTED", "html_url": URL},
        )
        if len(attempts) == 2:
            fake.on("GET", REVIEWS, [])
            raise httpx.ReadError("lost after commit", request=request)
        return item

    fake.on("POST", REVIEWS, create)
    with pytest.raises(httpx.ReadError):
        publisher(setup, clock=clock).publish_review(
            head, result(finding()), secrets=()
        )
    assert attempts == [0, 660]

    restarted = publisher(setup, clock=clock)
    assert (
        restarted.publish_review(head, result(finding()), secrets=()) == Outcome.PENDING
    )
    assert len(fake.calls("POST", REVIEWS)) == 2
    assert len(remote.reviews[1]) == 1


@pytest.mark.parametrize("lost_response", [False, True])
def test_guard_hit_cannot_replace_published_or_unresolved_evidence(
    setup, fake, lost_response
):
    cfg, _, remote = setup
    head = PullHead.from_api("site", pr_data())
    pub = publisher(setup)
    pub.start(head, 1)
    original = result(finding(why="Original archive"))

    if lost_response:
        create = fake.routes["POST", REVIEWS]

        def disconnect_before_listing(request):
            create(request)
            fake.on("GET", REVIEWS, [])
            raise httpx.ReadError("lost after commit", request=request)

        fake.on("POST", REVIEWS, disconnect_before_listing)
        with pytest.raises(httpx.ReadError):
            pub.publish_review(head, original, secrets=())
    else:
        assert pub.publish_review(head, original, secrets=()) == Outcome.PUBLISHED

    before = publication_bodies(fake)
    new = result(finding(why="second@private.test"))
    expected = Outcome.PENDING if lost_response else Outcome.ALREADY_PUBLISHED
    assert publisher(setup).publish_review(head, new, secrets=()) == expected
    assert publication_bodies(fake) == before
    assert remote.checks[0]["status"] == "queued"
    archive = cfg.state_dir / "findings" / "site" / "1" / SHA
    assert json.loads((archive / "findings.json").read_text()) == original
    assert json.loads((archive / "held" / "findings.json").read_text()) == new


@pytest.mark.parametrize(
    "changed",
    [
        {"user": {"login": "columba[bot]", "type": "User"}},
        {"user": {"login": "another[bot]", "type": "Bot"}},
        {"body": "different marker"},
        {"state": "APPROVED"},
        {"commit_id": BASE},
        None,
    ],
)
def test_cached_review_is_verified_by_id_when_listing_does_not_match(
    setup, fake, changed
):
    _, _, remote = setup
    head = PullHead.from_api("site", pr_data())
    data = result(finding())
    assert publisher(setup).publish_review(head, data, secrets=()) == Outcome.PUBLISHED
    review = remote.reviews[1][0]
    direct = f"{REVIEWS}/{review['id']}"
    if changed is None:
        fake.on("GET", REVIEWS, [])
        expected = Outcome.ALREADY_PUBLISHED
    else:
        review.update(changed)
        expected = Outcome.PENDING

    assert publisher(setup).publish_review(head, data, secrets=()) == expected
    assert len(fake.calls("POST", REVIEWS)) == 1
    assert len(fake.calls("GET", direct)) == 1


def test_restarted_publisher_updates_known_check_missing_from_listing(setup, fake):
    _, _, remote = setup
    head = PullHead.from_api("site", pr_data())
    publisher(setup).start(head, 1)
    check = remote.checks[0]
    path = f"{CHECKS}/{check['id']}"
    fake.on("GET", CHECK_LIST, {"check_runs": []})

    publisher(setup).show_page(head, *PAGE)

    assert fake.calls("GET", path)
    assert check["status"] == "in_progress"
    assert check["output"]["title"] == PAGE[0]
    assert len(fake.calls("POST", CHECKS)) == 1


def test_confirmed_check_completion_survives_stale_github_reads(setup, fake):
    _, _, remote = setup
    head = PullHead.from_api("site", pr_data())
    original = publisher(setup)
    original.start(head, 1)
    check = remote.checks[0]
    path = f"{CHECKS}/{check['id']}"
    stale = check.copy()
    original.finish(head, Verdict.NO_BLOCKING_ISSUES, None)
    fake.on("GET", CHECK_LIST, {"check_runs": [stale]})
    fake.on("GET", path, stale)
    before = publication_bodies(fake)

    restarted = publisher(setup)
    restarted.show_page(head, *PAGE)
    restarted.set_queue_position(head, 2)
    restarted.finish(head, None, Reason.PR_CLOSED)

    assert publication_bodies(fake) == before
    assert check["status"] == "completed"
    assert check["conclusion"] == "success"


@pytest.mark.parametrize(
    ("verdict", "conclusion", "title"),
    [
        (Verdict.NO_BLOCKING_ISSUES, "success", "No blocking issues"),
        (Verdict.FIXES_RECOMMENDED, "neutral", "Fixes recommended"),
        (Verdict.CHANGES_REQUESTED, "failure", "Changes requested"),
    ],
)
def test_each_verdict_ends_the_check_with_its_conclusion(
    setup, verdict, conclusion, title
):
    """Decisions Log 2026-12-09: only a Must fix fails the check."""
    _, _, remote = setup
    head = PullHead.from_api("site", pr_data())
    pub = publisher(setup)
    pub.start(head, 1)
    pub.finish(head, verdict, None)
    check = remote.checks[0]
    assert (check["status"], check["conclusion"]) == ("completed", conclusion)
    assert check["output"]["title"] == title


def test_unconfirmed_check_finish_retries_its_original_payload(setup, fake):
    _, _, remote = setup
    head = PullHead.from_api("site", pr_data())
    original = publisher(setup)
    original.start(head, 1)
    check = remote.checks[0]
    path = f"{CHECKS}/{check['id']}"
    update = fake.routes["PATCH", path]
    fake.on("PATCH", path, check.copy())

    original.finish(head, Verdict.CHANGES_REQUESTED, None)
    assert check["status"] == "queued"
    fake.on("PATCH", path, update)

    restarted = publisher(setup)
    restarted.show_page(head, *PAGE)
    assert check["status"] == "queued"  # its end is owed, not a page
    restarted.set_queue_position(head, 1)
    assert check["status"] == "completed"
    assert check["conclusion"] == "failure"
    assert [
        json.loads(request.content)["status"] for request in fake.calls("PATCH", path)
    ] == ["completed", "completed"]


def test_independent_apps_share_one_second_publication_deadline(setup, fake, rsa_key):
    cfg, _, remote = setup
    clock = Clock()
    first_app = make_app(cfg, fake, rsa_key, clock)
    second_app = make_app(cfg, fake, rsa_key, clock)
    head = PullHead.from_api("site", pr_data())
    first = publisher((cfg, first_app, remote), clock=clock)
    second = publisher((cfg, second_app, remote), clock=clock)
    first.start(head, 1)
    path = f"/repos/acme/site/issues/comments/{remote.comments[1][0]['id']}"
    update = fake.routes["PATCH", path]
    seen = []

    def record(request):
        seen.append(clock.now)
        return update(request)

    fake.on("PATCH", path, record)
    first.set_status(head, Status.RUNNING)
    second.set_status(head, Status.WAITING_FUNDS)

    assert len(seen) == 2
    assert seen[1] - seen[0] >= 1


def test_cli_resumes_unconfirmed_check_completion_before_marking_done(
    setup, fake, publish_test
):
    _, _, remote = setup
    create = fake.routes["POST", REVIEWS]

    def review_then_check_disconnect(request):
        item = create(request)
        check = remote.checks[0]
        path = f"{CHECKS}/{check['id']}"
        direct = fake.routes["GET", path]

        def disconnect_once(request):
            fake.on("GET", path, direct)
            return httpx.Response(503)

        fake.on("GET", path, disconnect_once)
        return item

    fake.on("POST", REVIEWS, review_then_check_disconnect)
    assert publish_test("sample") == 3
    assert remote.checks[0]["status"] == "queued"
    assert remote.comments[1][0]["body"].startswith("Columba is reviewing")
    assert publish_test("sample") == 0
    assert remote.checks[0]["status"] == "completed"
    assert remote.checks[0]["conclusion"] == "failure"
    assert remote.comments[1][0]["body"].startswith("Columba finished reviewing")
    assert len(fake.calls("POST", REVIEWS)) == 1


@pytest.mark.parametrize(
    ("change", "expected"),
    [
        ({"state": "closed"}, Outcome.CLOSED),
        ({"sha": "c" * 40}, Outcome.SUPERSEDED),
        ({"ref": "17.0"}, Outcome.SUPERSEDED),
    ],
)
def test_pending_review_rechecks_target_and_keeps_its_reservation(
    setup, fake, change, expected
):
    """The comment does not say that the review stopped: it may be there
    (story 8.2 D4)."""
    _, _, remote = setup
    head = PullHead.from_api("site", pr_data())
    pub = publisher(setup)
    pub.start(head, 1)
    data = result(finding())
    fake.on("POST", REVIEWS, 503)
    with pytest.raises(GitHubError):
        pub.publish_review(head, data, secrets=())

    fake.on("GET", PR, pr_data(**change))
    assert publisher(setup).publish_review(head, data, secrets=()) == expected
    assert remote.comments[1][0]["body"].startswith("Columba will review")
    fake.on("GET", PR, pr_data())
    assert publisher(setup).publish_review(head, data, secrets=()) == Outcome.PENDING
    assert len(fake.calls("POST", REVIEWS)) == 1


def test_closed_target_is_recognized_when_review_listing_fails(setup, fake):
    head = PullHead.from_api("site", pr_data())
    fake.on("GET", PR, pr_data(state="closed"))
    fake.on("GET", REVIEWS, 503)

    assert (
        publisher(setup).publish_review(head, result(finding()), secrets=())
        == Outcome.CLOSED
    )
    assert not fake.calls("GET", REVIEWS)
    assert not fake.calls("POST", REVIEWS)


def test_a_closed_pr_never_answers_for_a_review_that_cannot_be_listed(setup, fake):
    """Story 8.2 D4: whether the review is there is asked of GitHub again."""
    head = PullHead.from_api("site", pr_data())
    fake.on("GET", PR, pr_data(state="closed"))
    fake.on("GET", REVIEWS, 503)

    with pytest.raises(GitHubError):
        publisher(setup).review_status(head)
    assert not publication_requests(fake)


def test_blocked_finish_reports_the_changed_target_and_keeps_the_review_pending(
    setup, fake
):
    _, _, remote = setup
    head = PullHead.from_api("site", pr_data())
    pub = publisher(setup)
    pub.start(head, 1)
    fake.on("POST", REVIEWS, 503)
    with pytest.raises(GitHubError):
        pub.publish_review(head, result(finding()), secrets=())
    fake.on("GET", PR, pr_data(ref="17.0"))

    assert pub.finish(head, None, Reason.SUPERSEDED) == Outcome.SUPERSEDED
    assert remote.checks[0]["status"] == "queued"
    assert remote.comments[1][0]["body"].startswith("Columba will review")
    fake.on("GET", PR, pr_data())
    assert pub.review_status(head) == Outcome.PENDING


@pytest.mark.parametrize(
    "invalid",
    ["wrong_head", "bad_json", "bad_schema"],
)
def test_cli_validates_file_before_existing_dry_review_shortcut(
    setup, fake, publish_test, tmp_path, invalid
):
    cfg, _, _ = setup
    source = tmp_path / "findings.json"
    source.write_text(json.dumps(result(finding())), encoding="utf-8")
    assert publish_test(source) == 0
    before = {
        path.relative_to(cfg.state_dir): path.read_bytes()
        for path in (cfg.state_dir / "dry-run").rglob("*")
        if path.is_file()
    }
    bad = {
        "wrong_head": json.dumps(result(finding(), head_sha=BASE)),
        "bad_json": "{",
        "bad_schema": json.dumps(result(finding(level="unknown"))),
    }
    source.write_text(bad[invalid], encoding="utf-8")

    assert publish_test(source) == 1
    after = {
        path.relative_to(cfg.state_dir): path.read_bytes()
        for path in (cfg.state_dir / "dry-run").rglob("*")
        if path.is_file()
    }
    assert after == before
    assert not publication_requests(fake)


@pytest.mark.parametrize("interleave_before", ["start", "set_status"])
def test_cli_rechecks_pending_before_an_overlapping_status(
    setup, fake, publish_test, monkeypatch, interleave_before
):
    head = PullHead.from_api("site", pr_data())
    clock = Clock()
    clock.now = datetime.now(UTC).timestamp()
    other = publisher(setup, clock=clock, sample=True)
    original = getattr(Publisher, interleave_before)
    snapshots = []

    def interleave(self, *args, **kwargs):
        fake.on("POST", REVIEWS, 503)
        with pytest.raises(GitHubError):
            other.publish_review(head, result(finding()), secrets=())
        snapshots.append(publication_bodies(fake))
        return original(self, *args, **kwargs)

    monkeypatch.setattr(Publisher, interleave_before, interleave)
    assert publish_test("sample") == 3
    assert len(snapshots) == 1
    assert publication_bodies(fake) == snapshots[0]


def test_cli_edits_verified_comment_even_when_listing_omits_it(
    setup, fake, publish_test
):
    _, _, remote = setup
    head = PullHead.from_api("site", pr_data())
    publisher(setup, sample=True).start(head, 1)
    comment = remote.comments[1][0]
    path = f"/repos/acme/site/issues/comments/{comment['id']}"
    fake.on("GET", STARTED, [])

    assert publish_test("sample") == 0
    assert fake.calls("GET", path)
    assert remote.checks[0]["status"] == "completed"
    assert comment["body"].startswith("Columba finished reviewing")
    assert len(fake.calls("POST", STARTED)) == 1
    before = publication_bodies(fake)
    fake.on("GET", STARTED, remote.comments[1])
    assert publish_test("sample") == 0
    assert publication_bodies(fake) == before


@pytest.mark.parametrize("committed", [False, True])
def test_cli_resumes_unconfirmed_final_comment_edit_without_reposting(
    setup, fake, publish_test, committed
):
    _, _, remote = setup
    head = PullHead.from_api("site", pr_data())
    publisher(setup, sample=True).start(head, 1)
    comment = remote.comments[1][0]
    path = f"/repos/acme/site/issues/comments/{comment['id']}"
    edit = fake.routes["PATCH", path]

    def lose_final_edit(request):
        if json.loads(request.content)["body"].startswith("Columba finished"):
            fake.on("PATCH", path, edit)
            if committed:
                edit(request)
            raise httpx.ReadError("lost final edit response", request=request)
        return edit(request)

    fake.on("PATCH", path, lose_final_edit)
    assert publish_test("sample") == 3
    assert remote.checks[0]["status"] == "completed"
    assert publish_test("sample") == 0
    assert comment["body"].startswith("Columba finished reviewing")
    assert len(fake.calls("POST", REVIEWS)) == 1
    assert len(fake.calls("PATCH", path)) == (2 if committed else 3)


def test_confirmed_final_comment_survives_stale_direct_read(setup, fake):
    _, _, remote = setup
    head = PullHead.from_api("site", pr_data())
    pub = publisher(setup)
    pub.start(head, 1)
    comment = remote.comments[1][0]
    stale = comment.copy()
    assert pub.publish_review(head, result(finding()), secrets=()) == Outcome.PUBLISHED
    assert (
        pub.finalize(
            head,
            Verdict.CHANGES_REQUESTED,
            None,
            status=Status.DONE,
            review_url=pub.review_url(head),
        )
        is None
    )

    path = f"/repos/acme/site/issues/comments/{comment['id']}"
    fake.on("GET", path, stale)
    before = publication_bodies(fake)
    publisher(setup).set_status(head, Status.RUNNING)
    assert publication_bodies(fake) == before
    assert comment["body"].startswith("Columba finished reviewing")


def test_no_page_while_a_review_is_being_posted(setup, fake):
    _, _, remote = setup
    head = PullHead.from_api("site", pr_data())
    pub = publisher(setup)
    pub.start(head, 1)
    pub.show_page(head, *PAGE)
    fake.on("POST", REVIEWS, 503)
    with pytest.raises(GitHubError):
        publisher(setup).publish_review(head, result(finding()), secrets=())
    before = publication_bodies(fake)
    pub.show_page(head, "Publishing the review (step 6 of 6), 30 min", "later")
    assert publication_bodies(fake) == before
    assert remote.checks[0]["output"]["title"] == PAGE[0]


# --- story 1.6: start in a given status, local accessors -----------------------


@pytest.mark.parametrize(
    ("status", "details", "text", "check"),
    [
        ("waiting_funds", {}, "Columba is waiting for budget", "queued"),
        ("waiting_ok", {}, "waits for an approver's OK", "queued"),
        ("running", {}, "Columba is reviewing", "in_progress"),
        ("paused", {"pause": PauseReason.INTERRUPTED}, "was interrupted", "queued"),
    ],
)
def test_start_creates_the_comment_directly_in_its_status(
    setup, fake, status, details, text, check
):
    _, _, remote = setup
    head = PullHead.from_api("site", pr_data())
    pub = publisher(setup)
    assert pub.start(head, status=status, **details) is None
    (comment,) = remote.comments[1]
    assert text in comment["body"]
    assert "queue" not in comment["body"]
    assert remote.checks[0]["status"] == check
    assert pub.has_started("site", 1, SHA)
    # an existing comment is left as it is: start only ensures it
    pub.start(head, 3)
    assert len(fake.calls("POST", STARTED)) == 1
    assert text in remote.comments[1][0]["body"]


def test_start_refuses_a_final_status_or_a_queue_without_position(setup):
    head = PullHead.from_api("site", pr_data())
    pub = publisher(setup)
    for kwargs in ({}, {"status": "done"}, {"status": "superseded"}):
        with pytest.raises(ValueError):
            pub.start(head, **kwargs)
    assert not pub.has_started("site", 1, SHA)


@pytest.mark.parametrize("mode", ["live", "dry-run"])
def test_local_accessors_answer_without_github(setup, fake, mode):
    head = PullHead.from_api("site", pr_data())
    pub = publisher(setup, mode)
    assert not pub.has_started("site", 1, SHA)
    assert not pub.comment_final("site", 1, SHA)
    assert pub.archived_findings(head) is None
    pub.start(head, 1)
    data = result(finding())
    assert pub.publish_review(head, data, secrets=()) == Outcome.PUBLISHED
    complete(pub, head)
    before = len(fake.requests)
    assert pub.has_started("site", 1, SHA)
    assert pub.comment_final("site", 1, SHA)
    assert pub.archived_findings(head) == data
    assert not pub.held_record(head)
    assert len(fake.requests) == before


def test_review_url_is_found_again_after_a_restart(setup, tmp_path):
    head = PullHead.from_api("site", pr_data())
    first = publisher(setup)
    first.start(head, 1)
    assert first.publish_review(head, result(finding()), secrets=()) == (
        Outcome.PUBLISHED
    )
    restarted = publisher(setup, state=State(tmp_path / "other.sqlite3"))
    assert restarted.review_url(head) is None
    assert restarted.published_review_url(head) == URL
    assert publisher(setup, "dry-run").published_review_url(head) is None


def test_held_record_is_seen(setup):
    head = PullHead.from_api("site", pr_data())
    pub = publisher(setup, "dry-run")
    pub.start(head, 1)
    held = result(finding(what="Call me at person@private.test"))
    assert pub.publish_review(head, held, secrets=()) == Outcome.HELD
    assert pub.held_record(head)
    assert pub.archived_findings(head) is None


# --- gate 1.6 r1 #8: the check follows the job state ---------------------------


def test_the_check_follows_each_waiting_running_and_paused_state(setup, fake):
    _, _, remote = setup
    head = PullHead.from_api("site", pr_data())
    pub = publisher(setup)
    pub.start(head, 2)

    def shown():
        check = remote.checks[0]
        return check["status"], check["output"]["title"], check["output"]["summary"]

    pub.set_check(head, Status.QUEUED, position=1)
    assert shown() == ("queued", "Queued", "Position 1 in the queue.")
    pub.set_check(head, Status.WAITING_FUNDS)
    assert shown()[:2] == ("queued", "Waiting for budget")
    pub.set_check(head, Status.WAITING_OK)
    assert shown() == (
        "queued",
        "Waiting for approval",
        "Waits for an approver's OK on this head.",
    )
    pub.set_check(head, Status.RUNNING)
    assert shown() == ("in_progress", "Running", "Review in progress.")
    pub.set_check(head, Status.PAUSED, pause=PauseReason.RUNAWAY)
    status, title, summary = shown()
    assert (status, title) == ("queued", "Paused")
    assert "could have taken it past 3× its estimate" in summary
    pub.set_check(head, Status.QUEUED, position=1)  # requeued
    assert shown()[1] == "Queued"


def test_an_unchanged_running_check_keeps_its_page(setup, fake):
    _, _, remote = setup
    head = PullHead.from_api("site", pr_data())
    pub = publisher(setup)
    pub.start(head, status=Status.RUNNING)
    pub.show_page(head, *PAGE)
    assert remote.checks[0]["output"]["title"] == PAGE[0]
    writes = len(publication_requests(fake))
    pub.set_check(head, Status.RUNNING)
    assert remote.checks[0]["output"]["title"] == PAGE[0]
    assert len(publication_requests(fake)) == writes


def test_set_check_writes_nothing_when_current_or_completed(setup, fake):
    head = PullHead.from_api("site", pr_data())
    pub = publisher(setup)
    pub.start(head, status=Status.WAITING_FUNDS)
    writes = len(publication_requests(fake))
    pub.set_check(head, Status.WAITING_FUNDS)
    assert len(publication_requests(fake)) == writes
    pub.finish(head, None, Reason.PR_CLOSED)
    writes = len(publication_requests(fake))
    pub.set_check(head, Status.QUEUED, position=1)
    assert len(publication_requests(fake)) == writes


def test_the_decision_is_archived_with_the_findings(setup, tmp_path):
    from columba.controller.render import Decision

    pub = publisher(setup)
    head = PullHead.from_api("site", pr_data())
    pub.start(head, 1)
    decision = Decision(None, Reason.E2E_ENV_FAILED)
    assert pub.archived_decision(head) is None
    assert (
        pub.publish_review(head, result(), secrets=(), decision=decision)
        == Outcome.PUBLISHED
    )
    assert pub.archived_decision(head) == decision


def test_the_check_title_carries_every_reason(setup):
    _, _, remote = setup
    pub = publisher(setup)
    head = PullHead.from_api("site", pr_data())
    pub.start(head, 1)
    both = (Reason.COVERAGE_INCOMPLETE, Reason.E2E_ENV_FAILED)
    pub.finalize(head, None, both, status=Status.DONE)
    assert remote.checks[0]["output"]["title"] == f"No verdict: {'; '.join(both)}"
    assert "; ".join(both) in remote.comments[1][0]["body"]


@pytest.mark.parametrize(("mode", "number"), [("dry-run", 1), ("live", 1)])
def test_published_findings_need_a_published_review(setup, fake, mode, number):
    """Story 3.3 D1: only a published review's archived findings count as
    the previous review; a held result or a head never published do not."""
    _, _, remote = setup
    remote.add_pr(number)
    head = PullHead.from_api("site", pr_data(number))
    pub = publisher(setup, mode)
    assert pub.published_findings("site", number, SHA) is None
    pub.start(head, 1)
    findings = result(finding())
    assert pub.publish_review(head, findings, secrets=()) == Outcome.PUBLISHED
    assert pub.published_findings("site", number, SHA) == findings
    assert pub.published_findings("site", number, "c" * 40) is None


def test_held_findings_are_not_a_published_review(setup, fake):
    head = PullHead.from_api("site", pr_data())
    pub = publisher(setup)
    pub.start(head, 1)
    held = result(finding(why="reader@xn--bcher-kva.test"))
    assert pub.publish_review(head, held, secrets=()) == Outcome.HELD
    assert pub.published_findings("site", 1, SHA) is None


@pytest.mark.parametrize("full", [None, "history_rewritten"])  # story 8.7 D4
@pytest.mark.parametrize(
    "field", ["fixed", "still_present", "summary", "path", "title", "reason"]
)
def test_delta_guard_exempts_verbatim_published_titles_only(setup, fake, field, full):
    _, _, remote = setup
    pub = publisher(setup)
    address = "reader@hidden.test"
    title = f"Hard-coded address {address}"
    fake.on(
        "GET",
        FILES,
        [{"filename": "checkout.py", "patch": f"@@ -0,0 +1 @@\n+{address}"}],
    )
    first = PullHead.from_api("site", pr_data())
    pub.start(first, 1)
    assert (
        pub.publish_review(first, result(finding(title=title)), secrets=())
        == Outcome.PUBLISHED
    )

    current = pr_data(sha="c" * 40)
    fake.on("GET", PR, current)
    fake.on("GET", FILES, [])
    new_head = PullHead.from_api("site", current)
    fake.on(
        "GET",
        f"/repos/acme/site/commits/{new_head.head_sha}/check-runs",
        {"check_runs": remote.checks},
    )
    pub.start(new_head, 1)
    previous = {
        "title": title,
        "status": field if field == "still_present" else "fixed",
    }
    data = result(
        schema_version=4,
        head_sha=new_head.head_sha,
        previous={"head_sha": SHA, "findings": [previous]},
    )
    match field:
        case "still_present":
            data["findings"] = [finding(title=title)]
        case "summary":
            data["summary"] = f"Earlier issue was {title}."
        case "path":
            previous["path"] = address
        case "reason":
            previous |= {"status": "declined", "reason": f"They use {address}"}
        case "title":
            data["findings"] = [finding(title=f" {title}")]
    outcome = pub.publish_review(new_head, data, secrets=(), since=Since(SHA, full))

    posts = fake.calls("POST", REVIEWS)
    if field in {"fixed", "still_present"}:
        assert outcome == Outcome.PUBLISHED
        assert len(posts) == 2
        body = json.loads(posts[-1].content)["body"]
        assert sanitize(title) in body
    else:
        assert outcome == Outcome.HELD
        assert len(posts) == 1


# --- story 7.6: a live result (D8, C11) -------------------------------------------


def _live_report(tmp_path, **stop):
    from tests.test_report import Collected

    c = Collected(tmp_path)
    c.retarget(SHA)
    if stop:
        c.stop(**stop)
    return c


@pytest.mark.parametrize("mode", ["dry-run", "live"])
def test_a_live_review_archives_notes_e2e_and_stop_beside_its_findings(
    setup, fake, tmp_path, mode
):
    _, _, remote = setup
    remote.add_pr(1)
    head = PullHead.from_api("site", pr_data())
    pub = publisher(setup, mode)
    pub.start(head, 1)
    c = _live_report(tmp_path, stop="budget", wrap_up="final_due")
    report = c.load()
    findings = report.findings
    assert pub.publish_review(head, findings, secrets=(), report=report) == (
        Outcome.PUBLISHED
    )
    archive = setup[0].state_dir / ("findings" if mode == "live" else "dry-run")
    archive = archive / "site" / "1" / SHA
    assert json.loads((archive / "notes.json").read_text()) == report.notes
    assert json.loads((archive / "e2e.json").read_text()) == report.e2e
    assert json.loads((archive / "stop.json").read_text())["stop"] == "budget"
    assert pub.archived_unfinished(head)  # a recovery keeps it reopenable
    body = (
        remote.reviews[1][0]["body"]
        if mode == "live"
        else (archive / "review.md").read_text()
    )
    assert body.startswith(
        "**Changes requested** on `aaaaaaa` (1 must fix, 1 should fix, 1"
        " suggestion). This review is unfinished."
    )
    assert "- The BLIK payment method. " in body.split("### Findings")[0]


def test_a_generated_secret_in_a_live_result_holds_it(setup, fake, tmp_path):
    _, _, remote = setup
    remote.add_pr(1)
    head = PullHead.from_api("site", pr_data())
    pub = publisher(setup)
    pub.start(head, 1)
    c = _live_report(tmp_path)
    c.case("E2", checked="Logged in with fixture-admin-pw-1 on the copy.")
    report = c.load()
    assert pub.publish_review(head, report.findings, secrets=(), report=report) == (
        Outcome.HELD
    )
    assert remote.reviews[1] == []
    assert pub.held_record(head)


@pytest.mark.parametrize("final_what", ["Verify the minimum amount.", None])
def test_required_check_uses_only_guarded_checkpoint_wording(
    setup, tmp_path, final_what
):
    _, _, remote = setup
    head = PullHead.from_api("site", pr_data())
    pub = publisher(setup)
    pub.start(head, 1)
    c = _live_report(tmp_path)
    c.drop_case("E2")
    records = c.lines("required.jsonl")
    records[0]["what"] = "Run the check for reader@hidden.test."
    c.write_lines("required.jsonl", records)
    notes = c.read("notes.json")
    if final_what is None:
        notes["required_checks"].pop(0)
    else:
        notes["required_checks"][0]["what"] = final_what
    c.write("notes.json", notes)

    report = c.load()
    assert pub.publish_review(head, report.findings, secrets=(), report=report) == (
        Outcome.PUBLISHED
    )
    body = remote.reviews[1][0]["body"]
    assert "hidden.test" not in body
    row = f"- Required check R1 has no result. {final_what or ''}".rstrip()
    assert f"{row}\n" in body


@pytest.mark.parametrize(
    ("source", "rerun", "delta_text"),
    [
        ("browser", "pass", "1 fixed"),
        ("browser", "fail", "1 still present"),
        ("browser", "blocked", "1 end-to-end failure unconfirmed"),
        ("legacy browser", "pass", "1 fixed"),
        ("module test", "pass", "1 fixed"),
        ("class selector", "pass", "1 end-to-end failure unconfirmed"),
        ("different module", "pass", "1 end-to-end failure unconfirmed"),
        ("ambiguous method", "pass", "1 end-to-end failure unconfirmed"),
        ("duplicate invocation", "pass", "1 end-to-end failure unconfirmed"),
        ("legacy test archive", "pass", "1 end-to-end failure unconfirmed"),
        ("both failed methods pass", "pass", "1 fixed"),
        ("one failed method passes", "pass", "1 end-to-end failure unconfirmed"),
        ("different selected method", "pass", "1 end-to-end failure unconfirmed"),
        ("duplicate prior case", "pass", "1 end-to-end failure unconfirmed"),
        ("duplicate current case", "pass", "1 end-to-end failure unconfirmed"),
        ("invocation only", "pass", "1 end-to-end failure unconfirmed"),
    ],
)
def test_a_case_only_should_fix_is_compared_on_the_next_head(
    setup, fake, tmp_path, source, rerun, delta_text
):
    from tests.test_report import invocation, method

    cfg, _, remote = setup
    pub = publisher(setup)
    first = PullHead.from_api("site", pr_data())
    pub.start(first, 1)
    c = _live_report(tmp_path)
    module_test = source not in ("browser", "legacy browser")
    two_failures = source in ("both failed methods pass", "one failed method passes")
    if module_test:
        refund_ref = {"invocation only": "T1", "class selector": "T1/TestCheckout"}.get(
            source, "T1/TestCheckout.test_refund"
        )
        c.drop_case("E2")
        refs = [refund_ref]
        records = [invocation(), method(name="test_refund", outcome="fail")]
        if two_failures:
            refs.append("T1/TestCheckout.test_charge")
            records.append(method(name="test_charge", outcome="fail"))
        c.case("E1", caused_by_pr="yes", test_refs=refs, title="Payment")
        if source in ("different selected method", "duplicate prior case"):
            sibling = (
                "test_charge"
                if source == "different selected method"
                else "test_refund"
            )
            c.edit(
                "e2e.json",
                lambda e: e["cases"].append(
                    dict(
                        e["cases"][0],
                        id="E3",
                        test_refs=[f"T2/TestCheckout.{sibling}"],
                        caused_by_pr="unknown",
                    )
                ),
            )
            records += [invocation("T2"), method("T2", name=sibling)]
        c.tests(records)
        case_id = "E1"
    else:
        c.case("E2", finding=None)
        case_id = "E2"
    c.edit("findings.json", lambda f: f.update(findings=[]))
    report = c.load()
    assert pub.publish_review(first, report.findings, secrets=(), report=report) == (
        Outcome.PUBLISHED
    )
    assert remote.reviews[1][0]["body"].splitlines()[0].endswith("(1 should fix).")
    uncited = cfg.state_dir / "findings" / "site" / "1" / SHA / "uncited-cases.json"
    if source == "legacy browser":
        uncited.unlink()
    elif source == "legacy test archive":
        uncited.write_text('["E1"]\n')

    current = pr_data(sha="c" * 40)
    fake.on("GET", PR, current)
    second = PullHead.from_api("site", current)
    fake.on(
        "GET",
        f"/repos/acme/site/commits/{second.head_sha}/check-runs",
        {"check_runs": remote.checks},
    )
    pub.start(second, 1)
    c.retarget(second.head_sha)
    c.case(
        case_id,
        id="E4",
        outcome=rerun,
        issue="wrong_result" if rerun == "fail" else None,
        caused_by_pr="yes" if rerun == "fail" else "unknown",
    )
    if module_test:
        c.drop_case("E3")
        selection = (
            "test_charge"
            if source in ("different selected method", "class selector")
            else "test_refund"
        )
        rerun_ref = {"invocation only": "T7", "class selector": "T7/TestCheckout"}.get(
            source, f"T7/TestCheckout.{selection}"
        )
        refs = [rerun_ref]
        module = (
            "other_module" if source == "different module" else "website_compassion"
        )
        records = [invocation("T7"), method("T7", name=selection, module=module)]
        if source == "ambiguous method":
            records.append(method("T7", name=selection, module="other_module"))
        if source == "duplicate invocation":
            records.append(invocation("T7"))
        if two_failures:
            refs.append("T7/TestCheckout.test_charge")
            module = "other_module" if source == "one failed method passes" else module
            records.append(method("T7", name="test_charge", module=module))
        c.case("E4", test_refs=refs)
        c.tests(records)
        if source == "duplicate current case":
            c.edit(
                "e2e.json",
                lambda e: e["cases"].append(dict(e["cases"][0], id="E5")),
            )
    c.edit(
        "findings.json", lambda f: f.update(previous={"head_sha": SHA, "findings": []})
    )
    report = c.load()
    assert (
        pub.publish_review(
            second, report.findings, secrets=(), report=report, since=Since(SHA)
        )
        == Outcome.PUBLISHED
    )
    delta_line = next(
        line
        for line in remote.reviews[1][-1]["body"].splitlines()
        if "Since the last review" in line
    )
    assert delta_text in delta_line


# --- story 8.6 D6: what really went inline ------------------------------------

HEADS = (SHA, "c" * 40, "d" * 40)


class Delta:
    """One PR reviewed head after head, every finding on a line of the diff."""

    def __init__(self, setup, fake):
        self.fake = fake
        self.cfg, _, self.remote = setup
        self.pub = publisher(setup)
        patch = "@@ -1 +1,60 @@\n prior\n" + "\n".join("+x" for _ in range(59))
        fake.on("GET", FILES, [{"filename": "checkout.py", "patch": patch}])

    def review(self, n, *findings, statuses=None):
        """Publish the review of head `n`, `statuses` the previous titles'."""
        sha = HEADS[n]
        data = pr_data(sha=sha)
        self.fake.on("GET", PR, data)
        path = f"/repos/acme/site/commits/{sha}/check-runs"
        self.fake.on("GET", path, {"check_runs": self.remote.checks})
        head = PullHead.from_api("site", data)
        self.pub.start(head, 1)
        found = {**result(*findings), "head_sha": sha}
        since = None
        if n:
            previous = [{"title": t, "status": s} for t, s in statuses.items()]
            found |= {
                "schema_version": 6,
                "previous": {"head_sha": HEADS[n - 1], "findings": previous},
            }
            since = Since(HEADS[n - 1])
        read = {"verified": {"state": "read", "how": None, "cases": []}}
        found["findings"] = [item | read if n else item for item in found["findings"]]
        outcome = self.pub.publish_review(head, found, secrets=(), since=since)
        return outcome, self.remote.reviews[1][-1]

    def record(self, n):
        path = self.cfg.state_dir / "findings/site/1" / HEADS[n] / "inline.json"
        return json.loads(path.read_text()) if path.is_file() else None


def still(*titles):
    return dict.fromkeys(titles, "still_present")


def test_a_finding_still_present_keeps_its_first_inline_comment(setup, fake):
    delta = Delta(setup, fake)
    amount, name = finding(), finding(title="Unchecked name", line=50)
    _, first = delta.review(0, amount, name)
    assert len(first["comments"]) == 2
    thread = f"https://github.com/acme/site/pull/1#discussion_r{first['id']}000"

    new = finding(title="Lost refund", line=44)
    statuses = {"Unvalidated amount": "still_present", "Unchecked name": "fixed"}
    _, second = delta.review(1, amount | {"line": 43}, new, statuses=statuses)
    (comment,) = second["comments"]
    assert comment["body"].startswith("**Lost refund** (")
    line = f"still present, [explained here]({thread}))."
    assert f"- Unvalidated amount (`checkout.py:43`, {line}\n" in second["body"]
    assert second["body"].count("Unvalidated amount") == 1
    assert "What happened" not in second["body"]
    assert "- Fixed: Unchecked name." in second["body"]
    assert [row["title"] for row in delta.record(0)] == [
        "Unvalidated amount",
        "Unchecked name",
    ]

    # two reviews later, the thread of the first one still serves
    _, third = delta.review(
        2, amount, new, statuses=still("Unvalidated amount", "Lost refund")
    )
    assert "comments" not in third
    assert line in third["body"] and third["body"].count("[explained here]") == 2
    assert {row["title"]: row["url"] for row in delta.record(1)} == {
        "Lost refund": f"https://github.com/acme/site/pull/1"
        f"#discussion_r{second['id']}000",
        "Unvalidated amount": thread,
    }


def test_a_review_that_fell_back_to_no_comments_has_no_thread(setup, fake):
    delta = Delta(setup, fake)
    sent = []

    def create(request):
        sent.append(json.loads(request.content))
        if len(sent) == 1:
            return httpx.Response(422, json={"message": "line cannot be resolved"})
        extra = {"user": BOT, "state": "COMMENTED", "html_url": URL}
        return delta.remote.create(request, delta.remote.reviews[1], REVIEWS, extra)

    fake.on("POST", REVIEWS, create)
    delta.review(0, finding())
    _, second = delta.review(1, finding(), statuses=still("Unvalidated amount"))
    assert delta.record(0) == []
    assert len(second["comments"]) == 1  # posted now, for the first time
    assert "- Unvalidated amount (`checkout.py:42`, still present).\n" in second["body"]


def test_a_create_that_ended_in_doubt_still_gives_its_threads(setup, fake):
    delta = Delta(setup, fake)

    def lost(request):
        extra = {"user": BOT, "state": "COMMENTED", "html_url": URL}
        delta.remote.create(request, delta.remote.reviews[1], REVIEWS, extra)
        raise httpx.ReadError("lost")

    fake.on("POST", REVIEWS, lost)
    with pytest.raises(httpx.ReadError):
        delta.review(0, finding())
    outcome, _ = delta.review(0, finding())
    assert outcome == Outcome.ALREADY_PUBLISHED
    delta.remote.add_pr(1)  # the plain create again
    Delta(setup, fake)
    _, second = delta.review(1, finding(), statuses=still("Unvalidated amount"))
    assert "comments" not in second and "[explained here]" in second["body"]


def test_an_answer_is_given_with_the_title_of_its_finding(setup, fake):
    """Story 8.7 D2: the thread of the first review still names the finding
    of the second, in the archive's words."""
    delta = Delta(setup, fake)
    title = "T" * 190  # shortened in the comment when space is short
    _, first = delta.review(0, finding(title=title))
    delta.review(1, finding(title=title), statuses=still(title))
    ours = {"id": first["id"] * 1000, "user": BOT, "path": "checkout.py"}
    reply = {
        "id": 7,
        "in_reply_to_id": ours["id"],
        "user": {"login": "person", "type": "User"},
        "body": "Not before January.",
        "created_at": "2026-12-09T13:57:00Z",
    }
    path = "/repos/acme/site/pulls/1/comments"
    fake.on("GET", path, [ours | {"body": "**An earlier title** (must fix)"}, reply])
    head = PullHead.from_api("site", pr_data(sha=HEADS[2]))
    (entry,) = delta.pub.answers(head, HEADS[1], frozenset({"person"}))
    assert entry["finding"] == title
    assert entry["answers"][0]["from"] == "the PR's author"
    fake.on("GET", path, 502)
    with pytest.raises(GitHubError):
        delta.pub.answers(head, HEADS[1], frozenset({"person"}))
    dry = publisher(setup, mode="dry-run")
    assert dry.answers(head, HEADS[1], frozenset({"person"})) == ()


def test_unreadable_comments_are_not_recorded_as_none(setup, fake):
    delta = Delta(setup, fake)
    _, first = delta.review(0, finding())
    path = f"{REVIEWS}/{first['id']}/comments"
    fake.on("GET", path, 502)
    _, second = delta.review(1, finding(), statuses=still("Unvalidated amount"))
    assert len(second["comments"]) == 1  # no confirmed thread
    assert delta.record(0) is None


def test_an_unreadable_older_review_keeps_the_threads_just_confirmed(setup, fake):
    """Gate 8.6, finding 4: three reviews, the first one's comments
    unreadable at the third."""
    delta = Delta(setup, fake)
    amount, new = finding(), finding(title="Lost refund", line=44)
    _, first = delta.review(0, amount)
    _, second = delta.review(1, amount, new, statuses=still("Unvalidated amount"))
    assert len(second["comments"]) == 1
    (delta.cfg.state_dir / "findings/site/1" / SHA / "inline.json").unlink()
    path = f"{REVIEWS}/{first['id']}/comments"
    fake.on("GET", path, 502)

    both = still("Unvalidated amount", "Lost refund")
    _, third = delta.review(2, amount, new, statuses=both)
    (comment,) = third["comments"]
    assert comment["body"].startswith("**Unvalidated amount** (")
    assert "- Lost refund (`checkout.py:44`, still present, [explained" in third["body"]
    assert delta.record(0) is None and delta.record(1) is None


def test_older_reviews_are_read_only_for_what_is_still_present(setup, fake):
    delta = Delta(setup, fake)
    amount, new = finding(), finding(title="Lost refund", line=44)
    _, first = delta.review(0, amount)
    delta.review(1, new, statuses={"Unvalidated amount": "fixed"})
    (delta.cfg.state_dir / "findings/site/1" / SHA / "inline.json").unlink()
    fake.on("GET", f"{REVIEWS}/{first['id']}/comments", 502)
    _, third = delta.review(2, new, statuses=still("Lost refund"))
    assert "comments" not in third
    assert [row["title"] for row in delta.record(1)] == ["Lost refund"]


def test_only_our_comment_with_the_findings_title_is_its_thread(setup, fake):
    delta = Delta(setup, fake)
    _, first = delta.review(0, finding(title="T" * 190))
    title = "T" * 190
    ours = {"user": BOT, "path": "checkout.py", "html_url": URL, "id": 1}
    comments = [
        ours | {"body": f"**{title}** (must fix)", "user": {"login": "x"}},
        ours | {"body": f"**{title}** (must fix)", "path": "other.py"},
        ours | {"body": "**Another** (must fix)"},
    ]
    path = f"{REVIEWS}/{first['id']}/comments"
    fake.on("GET", path, comments)
    assert delta.pub.inline_threads("site", 1, SHA) == ()
    (delta.cfg.state_dir / "findings/site/1" / SHA / "inline.json").unlink()
    # shortened to fit, and the wording before 2026-12-10
    for body in (f"**{'T' * 119}…** (must fix)", f"**Must fix: {title}**"):
        fake.on("GET", path, [*comments, ours | {"body": f"{body}\n\nWhat"}])
        (thread,) = delta.pub.inline_threads("site", 1, SHA)
        assert (thread.title, thread.level, thread.url) == (title, "must_fix", URL)
        (delta.cfg.state_dir / "findings/site/1" / SHA / "inline.json").unlink()


def test_a_finding_whose_level_changed_has_its_new_details_in_the_review(setup, fake):
    delta = Delta(setup, fake)
    delta.review(0, finding(level="suggestion"))
    _, second = delta.review(1, finding(), statuses=still("Unvalidated amount"))
    assert "comments" not in second
    assert "[explained here]" in second["body"]
    assert second["body"].count("What happened") == 1


# --- story 7.6 D11: a fresh review of an unfinished head ----------------------


def _job_row(cfg, reruns=0):
    state = State(cfg.db_path)
    with closing(state.db), state.db:
        state.db.execute(
            "INSERT INTO jobs (repo, pr, head_sha, base_sha, author, state,"
            " estimate_usd, changed_lines, triage_json, enqueued_at)"
            " VALUES ('site', 1, ?, ?, 'person', 'done', 1, 1, '{}', 'now')"
            " ON CONFLICT(repo, pr, head_sha) DO UPDATE SET reruns = ?",
            (SHA, BASE, reruns),
        )


def test_a_rerun_posts_anew_and_never_adopts_the_unfinished_review(setup, fake):
    cfg, _, remote = setup
    head = PullHead.from_api("site", pr_data())
    _job_row(cfg)
    first = publisher(setup)
    first.start(head, 1)
    assert first.publish_review(head, result(finding()), secrets=()) == (
        Outcome.PUBLISHED
    )
    first.finish(head, Verdict.CHANGES_REQUESTED, None)
    first.set_status(head, Status.DONE, verdict=Verdict.CHANGES_REQUESTED)
    assert remote.reviews[1][0]["body"].endswith(f"<!-- columba:head={SHA} -->")
    assert remote.checks[0]["external_id"] == f"site#1@{SHA}"

    _job_row(cfg, reruns=1)  # an approver's command reopened the head
    second = publisher(setup)  # also after a restart
    assert not second.has_started("site", 1, SHA)
    assert not second.publication_attempted("site", 1, SHA)
    assert second.published_findings("site", 1, SHA) is None
    second.start(head, 1)
    assert len(remote.comments[1]) == len(remote.checks) == 2
    assert remote.comments[1][1]["body"].endswith(
        f"<!-- columba:started head={SHA} rerun=1 -->"
    )
    assert remote.checks[1]["external_id"] == f"site#1@{SHA}~r1"
    assert second.publish_review(head, result(finding()), secrets=()) == (
        Outcome.PUBLISHED
    )
    assert len(remote.reviews[1]) == 2
    assert remote.reviews[1][1]["body"].endswith(f"<!-- columba:head={SHA} rerun=1 -->")
    # the rerun's own post is found again; nothing is posted twice
    third = publisher(setup)
    assert third.publish_review(head, result(finding()), secrets=()) == (
        Outcome.ALREADY_PUBLISHED
    )
    assert len(remote.reviews[1]) == 2
    # the first review keeps its own records
    assert (cfg.state_dir / "findings" / "site" / "1" / SHA).is_dir()
    assert (cfg.state_dir / "findings" / "site" / "1" / f"{SHA}~r1").is_dir()


def test_unreadable_generated_secrets_hold_a_live_result(setup, fake, tmp_path):
    """Gate A1: fail closed."""
    _, _, remote = setup
    remote.add_pr(1)
    head = PullHead.from_api("site", pr_data())
    pub = publisher(setup)
    pub.start(head, 1)
    c = _live_report(tmp_path)
    (c.root / "generated-secrets.json").unlink()
    report = c.load()
    assert pub.publish_review(head, report.findings, secrets=(), report=report) == (
        Outcome.HELD
    )
    assert remote.reviews[1] == []


@pytest.mark.parametrize("mode", ["dry-run", "live"])
@pytest.mark.parametrize(
    ("file", "change"),
    [
        (
            "findings.json",
            lambda f: f["findings"][0].update(why="Wrong for Zélie Quartenoud."),
        ),
        (
            "e2e.json",
            lambda e: e["cases"][0].update(checked="Logged in as Quartenoud\nZélie."),
        ),
        # only the rendered text reads as the name: its link is dropped
        (
            "findings.json",
            lambda f: f["findings"][0].update(
                why="Shown to [Zélie](https://example.org) Quartenoud."
            ),
        ),
    ],
)
def test_a_name_of_the_copy_holds_a_live_result(
    setup, fake, tmp_path, caplog, mode, file, change
):
    """Story 8.3: nothing on GitHub or in the log says what matched."""
    from columba.controller.environment import record_copy
    from tests.test_names import COPY, build

    cfg, _, remote = setup
    build(cfg)
    remote.add_pr(1)
    head = PullHead.from_api("site", pr_data())
    pub = publisher(setup, mode)
    pub.start(head, 1)
    c = _live_report(tmp_path)
    record_copy(c.root, 1, COPY)
    c.edit(file, change)
    report = c.load()
    assert pub.publish_review(head, report.findings, secrets=(), report=report) == (
        Outcome.HELD
    )
    assert pub.held_record(head)
    assert remote.reviews[1] == []
    written = json.dumps([remote.comments, remote.checks], ensure_ascii=False)
    for text in (written, caplog.text):
        assert "quartenoud" not in text.casefold()
    assert "names check: name of the copy in" in caplog.text


def test_the_review_rendered_again_after_a_422_is_checked(setup, fake, tmp_path):
    """Gate 8.3, finding 4: other words meet without the inline comments."""
    from columba.controller.environment import record_copy
    from tests.test_names import COPY, build

    cfg, _, remote = setup
    build(cfg)
    remote.add_pr(1)
    head = PullHead.from_api("site", pr_data())
    pub = publisher(setup)
    pub.start(head, 1)
    c = _live_report(tmp_path)
    record_copy(c.root, 1, COPY)
    report = c.load()
    render = pub._render

    def rendered(*args, inline, **kw):
        payload = render(*args, inline=inline, **kw)
        return payload if inline else payload | {"body": "Zélie\nQuartenoud"}

    pub._render = rendered
    fake.on("POST", REVIEWS, lambda _: httpx.Response(422, json={"message": "line"}))
    assert pub.publish_review(head, report.findings, secrets=(), report=report) == (
        Outcome.HELD
    )
    assert len(fake.calls("POST", REVIEWS)) == 1
    with closing(State(cfg.db_path).db) as db:  # the pending post is settled
        kinds = {row["kind"] for row in db.execute("SELECT kind FROM posts")}
    assert kinds == {"started", "check"}
    assert pub.held_record(head) and pub.review_status(head) is None
    assert remote.checks[0]["output"]["title"] == "No verdict: result held"


def test_a_published_title_is_still_checked_for_names(setup, tmp_path):
    """Story 8.3 D3: the other guards skip a previous finding's title."""
    from columba.controller.environment import record_copy
    from columba.controller.names import CopyCheck
    from tests.test_names import COPY, build

    cfg = setup[0]
    build(cfg)
    record_copy(tmp_path, 1, COPY)
    title = "Wrong for Zélie Quartenoud"
    found = result(finding(title=title))
    copy = CopyCheck(cfg, tmp_path, PullHead.from_api("site", pr_data()))
    diff = Diff.from_files([])
    assert not guard_hits(cfg, found, diff, (), published_titles={title})
    assert guard_hits(cfg, found, diff, (), published_titles={title}, copy=copy)


def test_a_secret_in_a_filtered_question_still_holds(setup, fake, tmp_path):
    """Gate A2: the guard scans the findings as collected, before the
    rules dropped a question."""
    _, _, remote = setup
    remote.add_pr(1)
    head = PullHead.from_api("site", pr_data())
    pub = publisher(setup)
    pub.start(head, 1)
    c = _live_report(tmp_path)
    c.edit(
        "findings.json",
        lambda f: f["questions"][0].update(question="Is fixture-role-pw-1 right?"),
    )
    report = c.load()
    filtered = dict(report.findings, questions=[])
    assert pub.publish_review(head, filtered, secrets=(), report=report) == (
        Outcome.HELD
    )


# --- story 8.2: a review published after newer commits -----------------------------

COMPARE = f"/repos/acme/site/compare/{SHA}...{'c' * 40}"
OWN_DIFF = Diff.from_files(
    [{"filename": "sale/a.py", "patch": "@@ -1 +1,9 @@\n" + "+x\n" * 9}]
)
NEWER_NOTE = " Newer commits exist; this review covers only `aaaaaaa`."


@pytest.fixture
def proven(fake):
    """Whatever head the PR has, its push is by the roster's `person`."""
    fake.on("GET", "/orgs/acme/teams/staff/members", [{"login": "person"}])

    def activity(request):
        answer = fake.routes["GET", PR]
        pull = answer
        return [
            {
                "activity_type": "push",
                "after": pull["head"]["sha"],
                "actor": {"login": "person"},
            }
        ]

    fake.on("GET", "/repos/acme/site/activity", activity)


def overtake(fake, **answer):
    fake.on("GET", PR, pr_data(sha="c" * 40))
    fake.on("GET", COMPARE, {"status": "ahead", **answer})


def judgement(pub, head, *, finish=True):
    """The worker's, of a review launched on a push by `person`."""
    launched = Launched("acme/site", "branch", "person") if finish else None
    return lambda: recheck(
        pub._reader,
        pub.cfg,
        pub.cfg.repos[0],
        head.number,
        head_sha=head.head_sha,
        base_ref=head.base,
        launched=launched,
    )


def publish_own(pub, head, *, finish=True):
    return pub.publish_review(
        head,
        result(finding(path="sale/a.py", line=3)),
        secrets=(),
        diff=OWN_DIFF,
        judge=judgement(pub, head, finish=finish),
    )


def sent(fake):
    return [json.loads(request.content) for request in fake.calls("POST", REVIEWS)]


def begun(setup):
    pub = publisher(setup)
    head = PullHead.from_api("site", pr_data())
    pub.start(head, 1)
    return pub, head


def test_the_current_head_keeps_its_inline_comments(setup, fake, proven):
    pub, head = begun(setup)
    assert publish_own(pub, head) == Outcome.PUBLISHED
    (payload,) = sent(fake)
    assert len(payload["comments"]) == 1 and NEWER_NOTE not in payload["body"]


@pytest.mark.parametrize("finish", [False, True])
def test_newer_commits_are_accepted_only_for_a_review_to_finish(
    setup, fake, proven, finish
):
    pub, head = begun(setup)
    overtake(fake)
    if not finish:
        assert publish_own(pub, head, finish=False) == Outcome.SUPERSEDED
        assert sent(fake) == []
        return
    assert publish_own(pub, head) == Outcome.PUBLISHED
    (payload,) = sent(fake)
    assert "comments" not in payload and payload["commit_id"] == SHA
    assert payload["body"].split("\n")[0].endswith(NEWER_NOTE)


@pytest.mark.parametrize("status", [429, 422])
def test_a_push_between_two_sends_is_said_by_the_second(setup, fake, proven, status):
    pub, head = begun(setup)
    create = fake.routes["POST", REVIEWS]

    def refuse_once(request):
        fake.on("POST", REVIEWS, create)
        overtake(fake)
        headers = {"retry-after": "1"} if status == 429 else {}
        return httpx.Response(status, headers=headers, json={"message": "no"})

    fake.on("POST", REVIEWS, refuse_once)
    assert publish_own(pub, head) == Outcome.PUBLISHED
    first, second = sent(fake)
    assert "comments" in first and NEWER_NOTE not in first["body"]
    assert "comments" not in second and NEWER_NOTE in second["body"]


def test_a_push_right_before_the_send_is_said(setup, fake, proven):
    pub, head = begun(setup)
    render = pub._render

    def rendered(*args, **kw):
        overtake(fake)  # rendered, then judged again
        return render(*args, **kw)

    pub._render = rendered
    assert publish_own(pub, head) == Outcome.PUBLISHED
    (payload,) = sent(fake)
    assert NEWER_NOTE in payload["body"] and "comments" not in payload


@pytest.mark.parametrize(
    ("change", "expected"),
    [("diverged", Outcome.SUPERSEDED), ("closed", Outcome.CLOSED)],
)
def test_a_rewrite_or_a_closure_between_two_sends_stops_the_second(
    setup, fake, proven, change, expected
):
    pub, head = begun(setup)

    def refuse(request):
        overtake(fake, status="diverged")
        if change == "closed":
            fake.on("GET", PR, pr_data(state="closed"))
        return httpx.Response(429, headers={"retry-after": "1"})

    fake.on("POST", REVIEWS, refuse)
    assert publish_own(pub, head) == expected
    assert len(sent(fake)) == 1


def test_an_unreadable_comparison_is_never_permission_to_publish(setup, fake, proven):
    pub, head = begun(setup)
    overtake(fake)
    fake.on("GET", COMPARE, 503)
    with pytest.raises(GitHubError):
        publish_own(pub, head)
    assert sent(fake) == []


def test_a_review_to_finish_needs_its_own_diff(setup):
    pub, head = begun(setup)
    with pytest.raises(ValueError, match="newer"):
        pub.publish_review(
            head, result(finding()), secrets=(), judge=judgement(pub, head)
        )


def test_a_check_alone_then_its_comment(setup, fake, proven):
    """D2: one check for the head's whole life, and a comment once it
    starts."""
    _, _, remote = setup
    pub = publisher(setup)
    head = PullHead.from_api("site", pr_data())
    at = {"starts_at": "2026-12-16T08:20:00+00:00"}
    assert pub.start(head, comment=False, **at) is None
    assert remote.comments[1] == [] and len(remote.checks) == 1
    assert "08:20 UTC" in remote.checks[0]["output"]["summary"]
    assert pub.has_check("site", 1, SHA) and not pub.has_started("site", 1, SHA)
    pub.set_status(head, "queued", position=2)
    pub.set_check(head, "queued", position=2)
    assert remote.comments[1] == []
    assert remote.checks[0]["output"]["summary"] == "Position 2 in the queue."
    pub.start(head, status="running")
    assert len(remote.comments[1]) == len(remote.checks) == 1
    assert not pub.shown_final("site", 1, SHA)


@pytest.mark.parametrize("mode", ["live", "dry-run"])
@pytest.mark.parametrize("when", ["before", "before the send", "after a 429"])
def test_the_text_for_newer_commits_is_checked_for_names_too(
    setup, fake, proven, tmp_path, mode, when
):
    """Story 8.3 over 8.2: other words meet without the inline comments,
    whenever the push is seen; nothing that holds a name is sent."""
    from columba.controller.environment import record_copy
    from tests.test_names import COPY, build

    if mode == "dry-run" and when == "after a 429":
        pytest.skip("a dry run sends nothing")
    cfg, _, remote = setup
    build(cfg)
    head = PullHead.from_api("site", pr_data())
    pub = publisher(setup, mode)
    pub.start(head, 1)
    c = _live_report(tmp_path)
    record_copy(c.root, 1, COPY)
    report = c.load()
    render = pub._render

    def rendered(*args, newer, **kw):
        payload = render(*args, newer=newer, **kw)
        if when == "before the send":
            overtake(fake)
        return payload | {"body": "Zélie\nQuartenoud"} if newer else payload

    pub._render = rendered
    if when == "before":
        overtake(fake)

    def limited(request):
        overtake(fake)
        return httpx.Response(429, headers={"retry-after": "1"})

    fake.on("POST", REVIEWS, limited)
    outcome = pub.publish_review(
        head,
        report.findings,
        secrets=(),
        report=report,
        diff=OWN_DIFF,
        judge=judgement(pub, head),
    )
    assert outcome == Outcome.HELD and pub.held_record(head)
    assert len(sent(fake)) == (1 if when == "after a 429" else 0)
    assert not pub.review_in_doubt("site", 1, SHA)


# --- story 9.1 D4: a head whose ended job is queued again ---------------------------


def cancel(pub, head):
    pub.finish(head, None, Reason.NOT_ELIGIBLE)
    pub.set_status(head, Status.CANCELLED, reason=Reason.NOT_ELIGIBLE)


def test_a_reopened_head_gets_a_new_check_and_its_comment_back(setup, tmp_path):
    """Twice, and after a restart: a completed check is never written again,
    nor taken for the new one in a listing."""
    _, _, remote = setup
    head = PullHead.from_api("site", pr_data())
    pub = publisher(setup)
    pub.start(head, status=Status.RUNNING)
    for times in (1, 2):
        cancel(pub, head)
        assert pub.shown_final("site", 1, SHA)
        pub.reopen(head)
        pub = publisher(setup)
        assert not pub.shown_final("site", 1, SHA)
        assert not pub.shown("site", 1, SHA, comment=False)
        pub.start(head, 3, comment=False)
        pub.set_status(head, Status.QUEUED, position=3)
        assert [check["status"] for check in remote.checks] == (
            ["completed"] * times + ["queued"]
        )
        (comment,) = remote.comments[1]
        assert comment["body"].startswith("Columba will review `aaaaaaa`. Position 3")
    pub.set_status(head, Status.RUNNING)
    complete(pub, head)
    assert [check["conclusion"] for check in remote.checks] == [
        "neutral",
        "neutral",
        "failure",
    ]
    assert remote.comments[1][0]["body"].startswith("Columba finished reviewing")
    before = list(remote.comments[1])
    pub.set_status(head, Status.QUEUED, position=1)  # final again
    assert remote.comments[1] == before


def test_a_head_reopened_before_its_check_ended_keeps_it(setup, fake):
    _, _, remote = setup
    head = PullHead.from_api("site", pr_data())
    pub = publisher(setup)
    pub.start(head, 1, comment=False)
    path = f"{CHECKS}/{remote.checks[0]['id']}"
    patch = fake.routes["PATCH", path]
    fake.on("PATCH", path, 503)
    cancel(pub, head)
    fake.on("PATCH", path, patch)
    pub.reopen(head)
    pub.start(head, 2, comment=False)
    pub.set_check(head, Status.QUEUED, position=2)
    (check,) = remote.checks
    assert check["status"] == "queued"
    assert check["output"]["summary"] == "Position 2 in the queue."


def test_a_reopened_head_starts_over_in_a_dry_run(setup, fake):
    cfg, _, _ = setup
    head = PullHead.from_api("site", pr_data())
    pub = publisher(setup, "dry-run")
    pub.start(head, status=Status.RUNNING)
    cancel(pub, head)
    pub.reopen(head)
    pub.start(head, 1, comment=False)
    pub.set_status(head, Status.QUEUED, position=1)
    directory = cfg.state_dir / "dry-run" / "site" / "1" / SHA
    (check,) = (directory / "check.jsonl").read_text().splitlines()
    assert json.loads(check)["status"] == "queued"
    assert "Position 1" in (directory / "started.md").read_text()
    assert not publication_requests(fake)
