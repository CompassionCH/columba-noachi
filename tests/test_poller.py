from dataclasses import replace
from types import SimpleNamespace

import httpx
import pytest

from columba import cli
from columba.controller.eligibility import RosterUnreadable
from columba.controller.github import GitHub
from columba.controller.poller import poll_once
from columba.controller.state import State


def pr(number, author, *, sha=None, base="18.0", draft=False, bot=False, labels=()):
    return {
        "number": number,
        "title": f"PR {number}",
        "draft": draft,
        "labels": [{"name": name} for name in labels],
        "head": {
            "sha": sha or f"{number:040d}",
            "ref": f"branch-{number}",
            "repo": {"full_name": "acme/site"},
        },
        "base": {"ref": base, "sha": "f" * 40},
        "user": {"login": author, "type": "Bot" if bot else "User"},
    }


@pytest.fixture
def reader(fake):
    return GitHub(fake.http(), lambda: "tok")


@pytest.fixture
def state():
    return State(":memory:")


def roster(fake, *logins):
    fake.on("GET", "/orgs/acme/teams/staff/members", [{"login": x} for x in logins])


def verdicts_by_number(cfg, reader, state):
    return {v.head.number: v for v in poll_once(cfg, reader, state)}


def test_eligibility_rules(cfg, fake, reader, state):
    roster(fake, "Alice")
    fake.on(
        "GET",
        "/repos/acme/site/pulls",
        [
            pr(1, "alice"),  # member (logins ignore case)
            pr(2, "mallory"),  # outsider
            pr(3, "alice", draft=True),
            pr(4, "alice", base="17.0"),
            pr(5, "dependabot[bot]", bot=True),  # bot, not allowlisted
            pr(6, "helper-bot[bot]", bot=True),  # allowlisted bot
        ],
    )
    v = verdicts_by_number(cfg, reader, state)
    assert v[1].refusal is None and v[1].new
    assert v[2].refusal == "author mallory is not in the roster"
    assert v[3].refusal == "draft"
    assert v[4].refusal == "base 17.0 is not an approved branch"
    assert v[5].refusal == "bot dependabot[bot] is not allowlisted"
    assert v[6].refusal is None
    assert not any(v[n].new for n in (2, 3, 4, 5))


def test_a_head_is_new_once_and_a_new_push_is_new_again(cfg, fake, reader, state):
    roster(fake, "alice")
    fake.on("GET", "/repos/acme/site/pulls", [pr(1, "alice", sha="a" * 40)])
    assert verdicts_by_number(cfg, reader, state)[1].new
    assert not verdicts_by_number(cfg, reader, state)[1].new
    fake.on("GET", "/repos/acme/site/pulls", [pr(1, "alice", sha="b" * 40)])
    assert verdicts_by_number(cfg, reader, state)[1].new


def test_draft_becoming_ready_is_picked_up(cfg, fake, reader, state):
    roster(fake, "alice")
    fake.on("GET", "/repos/acme/site/pulls", [pr(1, "alice", draft=True)])
    assert not verdicts_by_number(cfg, reader, state)[1].new
    fake.on("GET", "/repos/acme/site/pulls", [pr(1, "alice")])
    assert verdicts_by_number(cfg, reader, state)[1].new


def test_a_draft_is_eligible_with_one_of_its_repos_labels(cfg, fake, reader, state):
    """Story 9.1 D1: every other condition still holds."""
    roster(fake, "alice")
    on_stage = {"draft": True, "labels": ["bug", "on-stage"]}
    fake.on(
        "GET",
        "/repos/acme/site/pulls",
        [
            pr(1, "alice", **on_stage),
            pr(2, "alice", draft=True, labels=["stage-required"]),
            pr(3, "mallory", **on_stage),
            pr(4, "alice", base="17.0", **on_stage),
        ],
    )
    assert verdicts_by_number(cfg, reader, state)[1].refusal == "draft"  # no label set
    cfg = replace(cfg, repos=(replace(cfg.repos[0], draft_labels=("on-stage",)),))
    v = verdicts_by_number(cfg, reader, state)
    assert v[1].refusal is None and v[1].new
    assert v[2].refusal == "draft"
    assert v[3].refusal == "author mallory is not in the roster"
    assert v[4].refusal == "base 17.0 is not an approved branch"


@pytest.mark.parametrize("status", [403, 404])
def test_unreadable_roster_means_nothing_happens(cfg, fake, reader, state, status):
    fake.on("GET", "/orgs/acme/teams/staff/members", status)
    fake.on("GET", "/repos/acme/site/pulls", [pr(1, "alice")])
    with pytest.raises(RosterUnreadable):
        poll_once(cfg, reader, state)
    assert not fake.calls("GET", "/repos/acme/site/pulls")
    assert state.db.execute("SELECT count(*) FROM heads").fetchone()[0] == 0
    assert state.last_successful_poll() is None


def test_empty_roster_counts_as_unreadable(cfg, fake, reader, state):
    roster(fake)
    with pytest.raises(RosterUnreadable):
        poll_once(cfg, reader, state)


def test_successful_poll_is_recorded(cfg, fake, reader, state):
    roster(fake, "alice")
    fake.on("GET", "/repos/acme/site/pulls", [])
    poll_once(cfg, reader, state)
    assert state.last_successful_poll() is not None


@pytest.mark.parametrize(
    "body_kind", ["invalid JSON", "JSON string", "invalid message"]
)
def test_malformed_github_error_body_never_reaches_the_poll_record_or_logs(
    cfg, fake, reader, state, monkeypatch, caplog, body_kind
):
    roster(fake, "alice")
    path = "/repos/acme/site/pulls"
    marker = "synthetic-private-marker"
    bodies = {
        "invalid JSON": {"content": f"bad json {marker}"},
        "JSON string": {"json": marker},
        "invalid message": {"json": {"message": {"value": marker}}},
    }
    fake.on("GET", path, lambda request: httpx.Response(503, **bodies[body_kind]))
    monkeypatch.setattr(
        cli.GitHubApp,
        "from_config",
        lambda *_: SimpleNamespace(client=lambda _: reader),
    )
    monkeypatch.setattr(cli, "State", lambda _: state)

    assert cli.cmd_poll(cfg, once=True) == 1
    record = state.db.execute("SELECT ok, error FROM polls").fetchone()
    diagnostic = f"GitHub GET {path} -> 503"
    assert tuple(record) == (0, diagnostic)
    assert diagnostic in caplog.text
    assert marker not in caplog.text
