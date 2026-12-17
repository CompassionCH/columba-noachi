"""Story 9.3: the sign of life the controller leaves, and the outside check
that reads it."""

from __future__ import annotations

import json
import subprocess
import sys
import threading
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest
import yaml

from columba import last_poll
from columba.controller import incidents
from tests.test_publisher import make_app

ROOT = Path(__file__).parent.parent
WORKFLOW = ROOT / ".github" / "workflows" / "outside-check.yml"
NOW = datetime(2026, 12, 17, 10, 0, tzinfo=UTC)
PATH = "/repos/acme/columba/issues"
APP = {"login": "columba-noachi[bot]", "type": "Bot"}
ACTIONS = {"login": "github-actions[bot]", "type": "Bot"}
PERSON = {"login": "mallory", "type": "User"}
OTHER = {"login": "another-app[bot]", "type": "Bot"}


class Repo:
    """The issues of Columba's repository, as both sides see them."""

    def __init__(self):
        self.issues: list[dict] = []
        self.writes: list[tuple[str, str]] = []
        self.user = ACTIONS  # whose token writes

    def request(self, method: str, path: str, body: dict | None = None):
        parts = urlsplit(path)
        if method == "GET":
            query = parse_qs(parts.query)
            assert parts.path == PATH and query["state"] == ["all"]
            size, page = int(query["per_page"][0]), int(query["page"][0])
            newest_first = self.issues[::-1]
            return newest_first[(page - 1) * size : page * size]
        self.writes.append((method, parts.path))
        if method == "POST":
            assert parts.path == PATH
            return self.add(user=self.user, **body)
        assert method == "PATCH"
        number = int(parts.path.removeprefix(f"{PATH}/"))
        self.issues[number - 1].update(body)
        return self.issues[number - 1]

    def add(self, body: str, *, user=APP, **fields) -> dict:
        issue = {
            "number": len(self.issues) + 1,
            "state": "open",
            "user": user,
            "body": body,
            **fields,
        }
        self.issues.append(issue)
        return issue

    def alerts(self, state="open") -> list[dict]:
        return [
            i
            for i in self.issues
            if i["state"] == state and last_poll.ALERT_MARKER in i["body"]
        ]


@pytest.fixture
def repo():
    return Repo()


def check(repo, now=NOW):
    return last_poll.check(repo.request, "acme/columba", now)


def sign(repo, age: timedelta, **fields):
    return repo.add(last_poll.sign(NOW - age), **fields)


# --- the outside check --------------------------------------------------------------


def test_a_recent_poll_changes_nothing(repo):
    sign(repo, timedelta(hours=2))
    check(repo)
    assert repo.writes == []


def test_a_late_poll_opens_one_issue_and_its_return_closes_it(repo):
    life = sign(repo, timedelta(hours=2, minutes=1))
    check(repo)
    (alert,) = repo.alerts()
    assert "`2026-12-17 07:59 UTC`" in alert["body"]
    assert last_poll.RUNBOOK in alert["body"]
    check(repo, NOW + timedelta(hours=1))
    check(repo, NOW + timedelta(hours=2))
    assert len(repo.writes) == 1  # quiet while it is open
    life["body"] = last_poll.sign(NOW + timedelta(hours=3))
    check(repo, NOW + timedelta(hours=3))
    assert repo.alerts() == [] and repo.alerts("closed") == [alert]
    check(repo, NOW + timedelta(hours=4))
    assert len(repo.writes) == 2
    check(repo, NOW + timedelta(hours=9))  # it stops again
    assert len(repo.alerts()) == 1 and len(repo.issues) == 3


@pytest.mark.parametrize(
    "fields",
    [
        None,  # no issue at all
        {"body": f"somebody rewrote it\n\n{last_poll.SIGN_MARKER}"},
        {"user": PERSON},  # anyone may open an issue once the repo is public
        {"user": OTHER},
        {"user": ACTIONS},
        {"pull_request": {"url": "x"}},
        {"body": last_poll.sign(NOW) + "\nmore text"},
    ],
    ids=[
        "none",
        "no-time",
        "a-person's",
        "another-app's",
        "a-workflow's",
        "a-pr",
        "marker-not-last",
    ],
)
def test_a_sign_of_life_that_cannot_be_found_is_an_alert(repo, fields):
    if fields is not None:
        sign(repo, timedelta(0))
        repo.issues[0].update(fields)
    check(repo)
    (alert,) = repo.alerts()
    assert "could not be found" in alert["body"]
    assert "`2026-12-17 10:00 UTC`" in alert["body"]
    check(repo)
    assert len(repo.alerts()) == 1


@pytest.mark.parametrize("user", [OTHER, APP, PERSON], ids=["bot", "app", "person"])
def test_only_the_workflows_own_issue_is_the_alert(repo, user):
    """Another's open issue neither silences the alert nor is closed."""
    life = sign(repo, timedelta(hours=3))
    other = repo.add(f"text\n\n{last_poll.ALERT_MARKER}", user=user)
    check(repo)
    (alert,) = [i for i in repo.alerts() if i is not other]
    assert alert["user"] == ACTIONS
    life["body"] = last_poll.sign(NOW)
    check(repo)
    assert alert["state"] == "closed" and other["state"] == "open"


def test_the_sign_is_found_closed_and_on_any_page(repo):
    sign(repo, timedelta(minutes=5), state="closed")
    for _ in range(250):
        repo.add("another issue")
    check(repo)
    assert repo.writes == []


def test_the_newest_of_two_signs_counts(repo):
    sign(repo, timedelta(minutes=5))
    sign(repo, timedelta(days=3))
    check(repo)
    assert repo.writes == []


def test_a_listing_that_fails_opens_nothing(repo):
    def broken(method, path, body=None):
        assert method == "GET"
        raise OSError("GitHub does not answer")

    with pytest.raises(OSError):
        last_poll.check(broken, "acme/columba", NOW)


# --- the workflow's command, as the runner runs it ------------------------------------


@pytest.fixture
def server(repo):
    """The fake repository over HTTP, for the command's own client."""

    class Handler(BaseHTTPRequestHandler):
        def answer(self):
            assert self.headers["Authorization"] == "Bearer run-token"
            length = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(length)) if length else None
            data = json.dumps(repo.request(self.command, self.path, body)).encode()
            self.send_response(201 if self.command == "POST" else 200)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        do_GET = do_POST = do_PATCH = answer

        def log_message(self, *args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_port}"
    server.shutdown()
    server.server_close()


def test_the_command_needs_only_pythons_standard_library(repo, server):
    life = repo.add(last_poll.sign(datetime.now(UTC) - timedelta(hours=3)))

    def run():
        subprocess.run(
            [sys.executable, "-S", "-m", "columba.last_poll"],  # no site-packages
            cwd=ROOT,
            env={
                "GITHUB_API_URL": server,
                "GITHUB_REPOSITORY": "acme/columba",
                "GH_TOKEN": "run-token",
            },
            check=True,
            timeout=30,
        )

    run()
    assert len(repo.alerts()) == 1
    life["body"] = last_poll.sign(datetime.now(UTC))
    run()
    assert repo.alerts() == []


def test_the_workflow_has_the_least_permissions_and_keeps_itself_enabled():
    workflow = yaml.safe_load(WORKFLOW.read_text())
    assert workflow["permissions"] == {
        "contents": "read",
        "issues": "write",
        "actions": "write",
    }
    (job,) = workflow["jobs"].values()
    assert "permissions" not in job and "secrets." not in WORKFLOW.read_text()
    commands = [step["run"] for step in job["steps"] if "run" in step]
    assert commands[0] == "python3 -m columba.last_poll"
    assert f"actions/workflows/{WORKFLOW.name}/enable" in commands[1]


def test_the_runbook_has_the_section_the_issues_link_to():
    page, anchor = last_poll.RUNBOOK.split("#")
    assert page.endswith("/docs/operations.md")
    headings = [
        line.lstrip("# ").lower().replace(" ", "-")
        for line in (ROOT / "docs" / "operations.md").read_text().splitlines()
        if line.startswith("#")
    ]
    assert anchor in headings


# --- the controller's side ------------------------------------------------------------


@pytest.fixture
def leave(cfg, fake, rsa_key, repo):
    """Leaves a sign of life as the App, on the same fake repository."""
    repo.user = APP

    def listed(request):
        return [i for i in repo.issues[::-1] if request.url.params["state"] == "all"]

    def patch(request):
        return repo.request("PATCH", request.url.path, json.loads(request.content))

    def post(request):
        issue = repo.request("POST", PATH, json.loads(request.content))
        fake.on("PATCH", f"{PATH}/{issue['number']}", patch)
        return issue

    fake.on("GET", PATH, listed)
    fake.on("POST", PATH, post)
    fake.on("GET", "/app", {"id": 42, "slug": "columba-noachi"})
    fake.on("GET", "/orgs/acme/installation", {"id": 7})
    fake.on("POST", "/app/installations/7/access_tokens", TOKEN)
    app = make_app(cfg, fake, rsa_key)
    return lambda when: incidents.sign_of_life(cfg, app, when)


TOKEN = {"token": "tok", "expires_at": "2099-01-01T00:00:00Z"}


def test_the_controller_keeps_one_issue_that_the_check_reads(repo, leave):
    leave(NOW)
    (issue,) = repo.issues
    assert issue["title"] == "Columba: last poll"
    assert "`2026-12-17 10:00 UTC`" in issue["body"]
    assert last_poll.RUNBOOK in issue["body"]
    later = NOW + timedelta(hours=5)
    leave(later)
    assert len(repo.issues) == 1 and last_poll.time_of(issue["body"]) == later
    writes = len(repo.writes)
    check(repo, later)
    assert len(repo.writes) == writes


def test_a_restarted_controller_reads_when_it_last_wrote(repo, leave):
    """It knows no number and no time: both are in the issue."""
    leave(NOW)
    leave(NOW + timedelta(minutes=29))
    assert len(repo.writes) == 1
    leave(NOW + timedelta(minutes=30))
    assert repo.writes[1:] == [("PATCH", f"{PATH}/1")]


@pytest.mark.parametrize("age", [timedelta(minutes=5), timedelta(days=1)])
def test_the_controller_leaves_another_apps_issue_alone(repo, leave, age):
    """Neither taken for its own recent sign of life, nor written over."""
    theirs = sign(repo, age, user=OTHER)
    body = theirs["body"]
    leave(NOW)
    assert theirs["body"] == body
    (ours,) = [i for i in repo.issues if i is not theirs]
    assert ours["user"] == APP and last_poll.time_of(ours["body"]) == NOW


def test_a_sign_whose_time_was_lost_is_written_again(repo, leave):
    leave(NOW)
    repo.issues[0]["body"] = f"oops\n\n{last_poll.SIGN_MARKER}"
    leave(NOW + timedelta(minutes=1))
    assert len(repo.issues) == 1
    assert last_poll.time_of(repo.issues[0]["body"]) == NOW + timedelta(minutes=1)
