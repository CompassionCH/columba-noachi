import pytest

from columba.controller.eligibility import (
    Ancestry,
    Launched,
    PullHead,
    ancestry,
    push_proof,
    recheck,
)
from columba.controller.github import GitHub
from columba.controller.poller import poll_once
from columba.controller.state import State
from tests.test_poller import pr, roster

HEAD = "h" * 40
ROSTER = frozenset({"alice", "bob"})
ACTIVITY = "/repos/acme/site/activity"


def activity(kind, actor, after, before="0" * 40):
    return {
        "activity_type": kind,
        "actor": {"login": actor} if actor else None,
        "after": after,
        "before": before,
    }


def head(**changes):
    fields = dict(
        repo="site",
        number=1,
        head_sha=HEAD,
        head_repo="acme/site",
        head_ref="feature",
        author="alice",
        author_is_bot=False,
        base="18.0",
        base_sha="f" * 40,
        draft=False,
        labels=frozenset(),
        title="t",
    )
    return PullHead(**(fields | changes))


@pytest.fixture
def gh(fake):
    return GitHub(fake.http(), lambda: "tok")


def test_push_by_a_roster_member_allows_e2e(fake, gh):
    fake.on("GET", ACTIVITY, [activity("push", "Bob", HEAD)])
    proof = push_proof(gh, head(), ROSTER)
    assert proof.ok and proof.reason == "pushed by Bob"
    (request,) = fake.calls("GET", ACTIVITY)
    assert request.url.params["ref"] == "refs/heads/feature"


def test_branch_creation_counts_as_a_push(fake, gh):
    fake.on("GET", ACTIVITY, [activity("branch_creation", "alice", HEAD)])
    assert push_proof(gh, head(), ROSTER).ok


def test_head_force_pushed_by_a_non_employee_blocks_e2e(fake, gh):
    # An outsider force-pushes onto an employee's branch: the author is in
    # the roster, but the code that would run is the outsider's.
    fake.on(
        "GET",
        ACTIVITY,
        [activity("force_push", "mallory", HEAD), activity("push", "alice", "a" * 40)],
    )
    proof = push_proof(gh, head(), ROSTER)
    assert not proof.ok
    assert proof.reason == "pushed by mallory, who is not in the roster"


def test_a_bot_push_is_not_a_roster_push(fake, gh):
    fake.on("GET", ACTIVITY, [activity("push", "helper-bot[bot]", HEAD)])
    assert not push_proof(gh, head(), ROSTER).ok


def test_latest_push_must_be_this_head(fake, gh):
    fake.on("GET", ACTIVITY, [activity("push", "alice", "n" * 40)])
    proof = push_proof(gh, head(), ROSTER)
    assert not proof.ok and proof.reason == "the latest push is not this head"


def test_non_push_activity_is_skipped(fake, gh):
    fake.on(
        "GET",
        ACTIVITY,
        [activity("pr_merge", "mallory", "m" * 40), activity("push", "alice", HEAD)],
    )
    assert push_proof(gh, head(), ROSTER).ok


@pytest.mark.parametrize(
    ("activities", "reason"),
    [
        ([], "no push found for this branch"),
        ([activity("push", None, HEAD)], "the pusher is unknown"),
    ],
)
def test_missing_evidence_fails_closed(fake, gh, activities, reason):
    fake.on("GET", ACTIVITY, activities)
    proof = push_proof(gh, head(), ROSTER)
    assert not proof.ok and proof.reason == reason


def test_unreadable_history_fails_closed(fake, gh):
    # e.g. a fork outside the App's installation
    proof = push_proof(gh, head(head_repo="mallory/site"), ROSTER)
    assert not proof.ok and proof.reason == "push history unreadable (404)"


def test_deleted_head_repo_fails_closed(fake, gh):
    proof = push_proof(gh, head(head_repo=None), ROSTER)
    assert not proof.ok
    assert not fake.requests


def test_poll_checks_push_proof_for_eligible_heads_only(cfg, fake, gh):
    roster(fake, "alice")
    fake.on("GET", "/repos/acme/site/pulls", [pr(1, "alice"), pr(2, "mallory")])
    fake.on("GET", ACTIVITY, [activity("push", "alice", f"{1:040d}")])
    verdicts = {v.head.number: v for v in poll_once(cfg, gh, State(":memory:"))}
    assert verdicts[1].proof.ok
    assert verdicts[2].proof is None
    assert len(fake.calls("GET", ACTIVITY)) == 1


# --- gate 1.6 r1 #4: a read error that may pass is not a completed check -------


@pytest.mark.parametrize(
    ("status", "retryable"),
    [(503, True), (502, True), (429, True), (404, False), (403, False)],
)
def test_a_transient_history_read_is_retryable_and_a_refusal_is_not(
    fake, gh, status, retryable
):
    fake.on("GET", ACTIVITY, status)
    proof = push_proof(gh, head(), ROSTER)
    assert not proof.ok and proof.retryable == retryable
    assert proof.reason == f"push history unreadable ({status})"


def test_a_rate_limited_history_read_is_retryable(fake, gh):
    import httpx

    fake.on(
        "GET",
        ACTIVITY,
        lambda r: httpx.Response(403, json={"message": "API rate limit exceeded"}),
    )
    assert push_proof(gh, head(), ROSTER).retryable


def test_a_connection_error_reads_as_retryable(gh, fake):
    import httpx

    def broken(request):
        raise httpx.ConnectError("down")

    fake.on("GET", ACTIVITY, broken)
    proof = push_proof(gh, head(), ROSTER)
    assert not proof.ok and proof.retryable


def test_a_completed_check_is_never_retryable(fake, gh):
    fake.on("GET", ACTIVITY, [activity("push", "mallory", HEAD)])
    assert not push_proof(gh, head(), ROSTER).retryable


def test_recheck_tells_a_retryable_proof_read_apart(fake, gh, cfg):
    pr_path = "/repos/acme/site/pulls/1"
    fake.on(
        "GET",
        pr_path,
        {
            "number": 1,
            "state": "open",
            "user": {"login": "alice", "type": "User"},
            "head": {"sha": HEAD, "ref": "feature", "repo": {"full_name": "acme/site"}},
            "base": {"sha": "f" * 40, "ref": "18.0"},
        },
    )
    fake.on("GET", ACTIVITY, 503)
    fresh = recheck(gh, cfg, cfg.repos[0], 1, head_sha=HEAD, roster=ROSTER)
    assert fresh.kind == "unreadable"
    fake.on("GET", ACTIVITY, [activity("push", "mallory", HEAD)])
    fresh = recheck(gh, cfg, cfg.repos[0], 1, head_sha=HEAD, roster=ROSTER)
    assert fresh.kind == "no_proof"


# --- story 8.2 -----------------------------------------------------------------


def test_the_proof_keeps_who_pushed_and_when(fake, gh):
    push = {**activity("force_push", "Bob", HEAD), "timestamp": "2026-12-16T08:00:00Z"}
    fake.on("GET", ACTIVITY, [push])
    proof = push_proof(gh, head(), ROSTER)
    assert (proof.pusher, proof.pushed_at) == ("Bob", "2026-12-16T08:00:00Z")


@pytest.mark.parametrize(
    ("answer", "expected"),
    [
        ({"status": "ahead", "files": [{}] * 300}, Ancestry.DESCENDANT),
        ({"status": "diverged"}, Ancestry.REWRITTEN),
        ({"status": "behind"}, Ancestry.REWRITTEN),
        (404, Ancestry.REWRITTEN),  # no common ancestor
        (503, Ancestry.UNREADABLE),
        (403, Ancestry.UNREADABLE),
        ({"message": "odd"}, Ancestry.UNREADABLE),
        ([], Ancestry.UNREADABLE),
    ],
)
def test_the_reviewed_head_is_judged_against_the_current_one(
    fake, gh, cfg, answer, expected
):
    fake.on("GET", f"/repos/acme/site/compare/{'a' * 40}...{'b' * 40}", answer)
    assert ancestry(gh, cfg, "site", "a" * 40, "b" * 40) == expected
    assert ancestry(gh, cfg, "site", "a" * 40, "a" * 40) == Ancestry.IDENTICAL


@pytest.mark.parametrize("field", ["head_repo", "head_ref"])
def test_a_newer_head_on_another_branch_is_no_descendant(fake, gh, cfg, field):
    launched = {"head_repo": "acme/site", "head_ref": "feature", "pushed_by": "alice"}
    data = {
        "number": 1,
        "state": "open",
        "user": {"login": "alice", "type": "User"},
        "head": {"sha": HEAD, "ref": "feature", "repo": {"full_name": "acme/site"}},
        "base": {"sha": "f" * 40, "ref": "18.0"},
    }
    fake.on("GET", "/repos/acme/site/pulls/1", data)
    fake.on("GET", f"/repos/acme/site/compare/old...{HEAD}", {"status": "ahead"})
    fake.on("GET", ACTIVITY, [activity("push", "bob", HEAD)])

    def judged(**changes):
        return recheck(
            gh,
            cfg,
            cfg.repos[0],
            1,
            head_sha="old",
            roster=ROSTER,
            launched=Launched(**(launched | changes)),
        ).kind

    assert judged() == "ok"
    assert judged(**{field: "other"}) == "moved"
