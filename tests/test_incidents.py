"""Story 8.5: Columba's own environment problems, told once each to people."""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest

from columba import schemas
from columba.controller import incidents, money
from columba.controller.github import GitHub
from columba.controller.incidents import Incident
from columba.controller.money import AlertOutcome, IssueAlertSink, LocalAlertSink
from columba.controller.state import State
from tests.test_money import BOT, ISSUES, Issues, alert_rows, issue_of

RID = "site-1-aaaaaaa-20261209T135738Z-0a1b2c3d"
# The first live week's record, 11 reviews out of 13: the copy failed at the
# base while scratch was ready. Written before story 8.5: no step, no module.
BASE_FAILED = {
    "schema_version": 1,
    "e2e": "runs",
    "merge": "ok",
    "template_age_days": 28.1,
    "databases": {
        "anon": {"state": "failed", "reason": "base_step_failed"},
        "scratch": {"state": "ready", "reason": None},
    },
    "copy_state": {"site_mod": {"state": "behind", "basis": ["versions", "probe"]}},
    "companions": [],
}


def status(anon=None, scratch=None, **changes):
    data = json.loads(json.dumps({**BASE_FAILED, **changes}))
    for name, entry in (("anon", anon), ("scratch", scratch)):
        if entry is not None:
            data["databases"][name] = dict(entry)
    schemas.validate_env_status(data)
    return data


def test_a_failed_base_step_is_an_incident_though_scratch_was_ready():
    (old,) = incidents.of_environment(status(), RID)
    assert old.key == "anon-bring-up"
    failed = BASE_FAILED["databases"]["anon"]
    (found,) = incidents.of_environment(
        status(anon={**failed, "step": "catch_up", "module": "site_mod"}), RID
    )
    assert found.key == "anon-catch-up"
    assert found.title == (
        "the production copy does not come up (catch-up to the base branch failed)"
    )
    assert "`catch_up`" in found.text and "`site_mod`" in found.text
    assert RID in found.text


READY = {"state": "ready", "reason": None}


@pytest.mark.parametrize(
    ("changes", "keys"),
    [
        (
            {
                "anon": READY,
                "scratch": {
                    "state": "failed",
                    "reason": "stack_failed",
                    "step": "install",
                    "module": None,
                },
            },
            ["scratch-install"],
        ),
        (
            {"anon": {"state": "unavailable", "reason": "template_too_old"}},
            ["anon-template"],
        ),
        ({"e2e": "no_stack"}, ["stack-missing"]),
        # the PR's own failure, and what is expected
        ({"anon": {"state": "failed", "reason": "pr_step_failed"}}, []),
        ({"anon": {"state": "data_only", "reason": "ahead"}}, []),
        ({"anon": {"state": "data_only", "reason": "replay"}}, []),
        ({"anon": {"state": "empty", "reason": None}}, []),
        ({"e2e": "merge_conflict"}, []),
        ({"e2e": "disabled"}, []),
    ],
)
def test_what_is_an_incident(changes, keys):
    found = incidents.of_environment(status(**changes), RID)
    assert [i.key for i in found] == keys


# --- D7: an incident's life ---------------------------------------------------------

ONE = Incident("anon-catch-up", "the copy does not come up", "Step: `catch_up`")
MARKER = "<!-- columba:alert incident anon-catch-up -->"


@pytest.fixture
def state(cfg):
    state = State(cfg.db_path)
    yield state
    state.db.close()


@pytest.fixture
def cfg(cfg, tmp_path):
    return replace(cfg, state_dir=tmp_path / "state", mode="live")


@pytest.fixture
def opened(cfg, state, fake, monkeypatch):
    """Reports ONE through the issue sink, on the fake alerts repo."""
    client = GitHub(fake.http(), lambda: "tok", sleep=lambda s: None)
    sink = IssueAlertSink(cfg, state, client, bot_login=BOT)
    monkeypatch.setattr(money, "alert_sink", lambda *args: sink)
    return lambda: incidents.report(cfg, state, None, ONE)


def test_one_issue_while_it_is_open_and_another_after_it_was_closed(
    fake, state, opened
):
    issues = Issues(fake)
    assert opened() == AlertOutcome.RAISED
    (issue,) = issues.items
    assert issue["title"] == "Columba: the copy does not come up"
    assert issue["body"].splitlines()[-1] == MARKER
    assert [opened() for _ in range(3)] == [AlertOutcome.ALREADY] * 3
    issue["state"] = "closed"
    assert opened() == AlertOutcome.RAISED
    assert opened() == AlertOutcome.ALREADY
    assert len(issues.items) == 2
    assert alert_rows(state) == [("incident", "anon-catch-up", "done", 101)]


def test_a_create_in_doubt_is_looked_up_before_a_second_one(fake, state, opened):
    issues = Issues(fake)
    issues.post_status = 502
    assert opened() == AlertOutcome.PENDING
    issues.post_status = None
    issues.items.append(issue_of(55, f"it was created\n{MARKER}"))
    assert opened() == AlertOutcome.ALREADY
    assert len(fake.calls("POST", ISSUES)) == 1
    assert alert_rows(state) == [("incident", "anon-catch-up", "done", 55)]


def test_a_create_in_doubt_that_created_nothing_is_sent_again(fake, opened):
    issues = Issues(fake)
    issues.post_status = 502
    assert opened() == AlertOutcome.PENDING
    issues.post_status = None
    assert opened() == AlertOutcome.RAISED
    assert len(issues.items) == 1


def test_an_unreadable_alerts_repo_creates_nothing(fake, opened):
    issues = Issues(fake)
    assert opened() == AlertOutcome.RAISED
    fake.on("GET", f"{ISSUES}/100", 500)
    fake.on("GET", ISSUES, 500)
    assert opened() == AlertOutcome.FAILED
    assert len(issues.items) == 1


def test_a_deleted_issue_is_not_open(fake, opened):
    issues = Issues(fake)
    assert opened() == AlertOutcome.RAISED
    issues.items.clear()
    fake.on("GET", f"{ISSUES}/100", 404)
    assert opened() == AlertOutcome.RAISED


def test_outside_live_mode_the_file_is_the_incident(cfg, state):
    cfg = replace(cfg, mode="dry-run")
    path = cfg.state_dir / "alerts" / "anon-catch-up-incident.md"
    assert isinstance(money.alert_sink(cfg, state, None), LocalAlertSink)
    assert incidents.report(cfg, state, None, ONE) == AlertOutcome.RAISED
    assert "`catch_up`" in path.read_text()
    assert incidents.report(cfg, state, None, ONE) == AlertOutcome.ALREADY
    path.unlink()
    assert incidents.report(cfg, state, None, ONE) == AlertOutcome.RAISED


def test_a_key_that_could_break_the_marker_is_refused(cfg, state):
    with pytest.raises(ValueError, match="key"):
        incidents.report(cfg, state, None, Incident("a --> b", "t", "x"))


def test_how_long_a_step_has_been_failing_survives_a_restart(tmp_path):
    path, start = tmp_path / "failing.json", datetime(2026, 12, 16, tzinfo=UTC)
    failing = incidents.Failing(path)
    assert failing.failed("stack sync", start) == timedelta(0)
    later = incidents.Failing(path)
    assert later.failed("stack sync", start + timedelta(hours=30)).days == 1
    assert later.failed("image build", start) == timedelta(0)
    later.worked("stack sync")
    again = start + timedelta(days=9)
    assert later.failed("stack sync", again) == timedelta(0)
