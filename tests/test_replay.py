"""Story 6.1: replay a past pull request at a chosen commit.

`review-local --sha` with the fakes review-local's tests use: GitHub is a
fake that records every request, the launch is a fake that writes the
frozen files. The launcher's own check of the commit runs real git.
"""

import dataclasses
import json
import shutil
from importlib.resources import files

import pytest

from columba import cli
from columba.controller import launcher
from columba.controller import replay as replays
from columba.controller.eligibility import PullHead
from columba.controller.launcher import PRMoved
from columba.controller.state import State
from tests.test_launcher import (
    TEAM_PATH,
    FakeTokens,
    NoContainers,
    add_job,
    app,  # noqa: F401 - a fixture, shadowed by its argument below
    git,
    local_jobs,
    review_mints,
)

SAMPLE = json.loads(
    files("columba.schemas").joinpath("findings-sample.json").read_text()
)
PR_PATH = "/repos/acme/site/pulls/7"
COMPARE = "/repos/acme/site/compare/"
OTHER_BASE = "b" * 40


@dataclasses.dataclass
class History:
    url: str
    base_sha: str  # on 18.0, where the PR branched
    tip_sha: str  # 18.0 now
    first_sha: str  # the PR's first commit: the one replayed
    head_sha: str  # the PR's last commit, refs/pull/7/head
    stray_sha: str  # in no PR


@pytest.fixture(scope="module")
def history(tmp_path_factory):
    root = tmp_path_factory.mktemp("replay")
    work, bare = root / "work", root / "site.git"
    git("init", "-q", "-b", "18.0", str(work))
    (work / "a.py").write_text("base\n")
    git("add", ".", cwd=work)
    git("commit", "-q", "-m", "base", cwd=work)
    base_sha = git("rev-parse", "HEAD", cwd=work)
    git("checkout", "-q", "-b", "feature", cwd=work)
    (work / "a.py").write_text("first\n")
    git("commit", "-q", "-am", "first", cwd=work)
    first_sha = git("rev-parse", "HEAD", cwd=work)
    (work / "a.py").write_text("second\n")
    git("commit", "-q", "-am", "second", cwd=work)
    head_sha = git("rev-parse", "HEAD", cwd=work)
    git("checkout", "-q", "18.0", cwd=work)
    (work / "b.py").write_text("later\n")
    git("add", ".", cwd=work)
    git("commit", "-q", "-m", "later on 18.0", cwd=work)
    tip_sha = git("rev-parse", "HEAD", cwd=work)
    git("checkout", "-q", "--orphan", "stray", cwd=work)
    git("commit", "-q", "-m", "stray", cwd=work)
    stray_sha = git("rev-parse", "HEAD", cwd=work)
    git("init", "-q", "--bare", str(bare))
    git("push", "-q", str(bare), "18.0:refs/heads/18.0", cwd=work)
    git("push", "-q", str(bare), "feature:refs/pull/7/head", cwd=work)
    return History(str(bare), base_sha, tip_sha, first_sha, head_sha, stray_sha)


@pytest.fixture
def config(cfg, tmp_path):
    return dataclasses.replace(cfg, state_dir=tmp_path / "state")


def merged_pr(history, **changes):
    pr = {
        "number": 7,
        "state": "closed",
        "merged": True,
        "draft": False,
        "title": "t",
        "user": {"login": "alice", "type": "User"},
        "head": {
            "sha": history.head_sha,
            "ref": "feature",
            "repo": {"full_name": "acme/site"},
        },
        "base": {"ref": "18.0", "sha": history.tip_sha},
        "changed_files": 1,
    }
    return pr | changes


def compared(merge_base, lines=10):
    return {
        "status": "ahead",
        "merge_base_commit": {"sha": merge_base},
        "files": [
            {
                "filename": "a.py",
                "status": "modified",
                "additions": lines,
                "deletions": 0,
                "patch": "@@ -1 +1 @@\n-base\n+first",
            }
        ],
    }


@pytest.fixture
def github(fake, history, monkeypatch):
    # review-local recovers abandoned claims first: never the real daemon
    monkeypatch.setattr(launcher, "Docker", NoContainers)
    fake.on("GET", PR_PATH, merged_pr(history))
    fake.on(
        "GET",
        PR_PATH + "/commits",
        [{"sha": history.first_sha}, {"sha": history.head_sha}],
    )
    fake.on("GET", TEAM_PATH, [{"login": "alice"}])
    fake.on("GET", f"{COMPARE}18.0...{history.first_sha}", compared(history.base_sha))
    return fake


class Launches:
    """Writes valid findings for the replayed commit and an E2E file."""

    def __init__(self, outcome="ok", **findings):
        self.calls = []
        self.outcome = outcome
        self.findings = findings

    def __call__(self, head, cfg, **kwargs):
        self.calls.append((head, kwargs))
        frozen = cfg.state_dir / "reviews/x/frozen"
        frozen.mkdir(parents=True, exist_ok=True)
        (frozen / "findings.json").write_text(
            json.dumps(dict(SAMPLE, head_sha=head.head_sha, **self.findings))
        )
        (frozen / "extra.json").write_text("{}")
        return launcher.RunResult(
            review_id="x",
            outcome=self.outcome,
            error=None,
            exit_code=0,
            frozen=launcher.Frozen(
                dir=frozen,
                files={"findings.json": frozen / "findings.json"},
                refused={},
                problems=(),
            ),
            session_dir=cfg.state_dir / "reviews/x/session",
            secrets=("sekret-proxy-token",),
        )


def replay(config, app, launches, sha, base_sha=None, tokens=None):  # noqa: F811
    return cli.cmd_review_local(
        config,
        7,
        None,
        app=app,
        tokens=tokens or FakeTokens(),
        launch_fn=launches,
        context7_key="c7",
        staging_fn=lambda cfg: None,
        sha=sha,
        base_sha=base_sha,
    )


def no_github_write(github):
    """Only reads and token mints: no comment, check or review."""
    assert {r.method for r in github.requests} <= {"GET", "POST"}
    assert all(
        r.url.path.endswith("/access_tokens")
        for r in github.requests
        if r.method == "POST"
    )


def test_a_merged_pr_replays_at_one_of_its_commits(
    history,
    config,
    app,  # noqa: F811
    github,
    capsys,
):
    launches = Launches()
    assert replay(config, app, launches, history.first_sha) == 0

    ((head, kwargs),) = launches.calls
    assert (head.head_sha, head.base_sha) == (history.first_sha, history.base_sha)
    assert kwargs["replay"] is True
    # D3: a full review of the files from the merge-base, never a delta
    assert [area["files"] for area in kwargs["triage"]["areas"]] == [["a.py"]]
    assert "previous" not in kwargs["triage"] and "delta" not in kwargs["triage"]
    (job,) = local_jobs(config)
    assert (job["mode"], job["state"]) == ("replay", "done")
    assert job["head_sha"] == history.first_sha
    assert job["budget_usd"] == 1.56  # D4: the claim's grant, 3x the estimate

    out = config.state_dir / "replay/site/7" / history.first_sha
    assert f"Replay written: {out}" in capsys.readouterr().out
    body = (out / "review.md").read_text()
    assert f"** on `{history.first_sha[:7]}`" in body.split("\n")[0]
    # D5: the inline comments' text is in the body, under its file:line
    assert "website_compassion/controllers/checkout.py:42" in body
    assert "The amount comes straight from the form" in body
    assert "Done by: " in body
    assert json.loads((out / "verdict.json").read_text())["verdict"]
    findings = json.loads((out / "findings.json").read_text())
    assert findings["head_sha"] == history.first_sha
    # story 3.1 D4: the coverage completed as a publication's
    assert "(root)" in {entry["area"] for entry in findings["coverage"]}
    assert (out / "extra.json").read_text() == "{}"
    no_github_write(github)


def test_a_merge_commit_merge_takes_the_base_github_recorded(
    history,
    config,
    app,  # noqa: F811
    github,
):
    """Once merged with a merge commit, 18.0 holds the commit itself."""
    github.on(
        "GET", f"{COMPARE}18.0...{history.first_sha}", compared(history.first_sha)
    )
    github.on(
        "GET",
        f"{COMPARE}{history.tip_sha}...{history.first_sha}",
        compared(history.base_sha),
    )
    launches = Launches()
    assert replay(config, app, launches, history.first_sha) == 0
    ((head, _),) = launches.calls
    assert head.base_sha == history.base_sha


def test_the_base_sha_given_reaches_the_hand_over(
    history,
    config,
    app,  # noqa: F811
    github,
):
    github.on(
        "GET", f"{COMPARE}{OTHER_BASE}...{history.first_sha}", compared(OTHER_BASE)
    )
    launches = Launches()
    assert replay(config, app, launches, history.first_sha, OTHER_BASE) == 0
    ((head, _),) = launches.calls
    assert head.base_sha == OTHER_BASE
    assert github.calls("GET", f"{COMPARE}18.0...{history.first_sha}") == []


@pytest.mark.parametrize(
    "case, reason",
    [
        ("not_in_pr", "is not one of the PR's commits"),
        ("outsider", "author mallory is not in the roster"),
        ("short_sha", "is not a full commit sha"),
        ("bad_base", "is not a full commit sha"),
        ("no_compare", "cannot compare"),
    ],
)
def test_a_replay_refused_issues_nothing_and_queues_nothing(
    history,
    config,
    app,  # noqa: F811
    github,
    capsys,
    case,
    reason,
):
    sha, base_sha = history.first_sha, None
    if case == "not_in_pr":
        sha = history.stray_sha
    elif case == "outsider":
        github.on(
            "GET",
            PR_PATH,
            merged_pr(history, user={"login": "mallory", "type": "User"}),
        )
    elif case == "short_sha":
        sha = history.first_sha[:10]
    elif case == "bad_base":
        base_sha = "HEAD~1"
    elif case == "no_compare":
        github.on("GET", f"{COMPARE}18.0...{history.first_sha}", 404)
    launches, tokens = Launches(), FakeTokens()
    assert replay(config, app, launches, sha, base_sha, tokens=tokens) == 2
    assert reason in capsys.readouterr().out
    assert launches.calls == [] and tokens.issued == [] and review_mints(app) == []
    assert local_jobs(config) == []
    db = State(config.db_path).db
    assert db.execute("SELECT count(*) FROM calls").fetchone()[0] == 0
    assert not (config.state_dir / "replay").exists()
    no_github_write(github)


def test_base_sha_needs_sha(capsys):
    with pytest.raises(SystemExit) as exit_:
        cli.main(["review-local", "--pr", "7", "--base-sha", OTHER_BASE])
    assert exit_.value.code == 2
    assert "--base-sha needs --sha" in capsys.readouterr().err


# The launcher accepts a commit of the PR's history only in a replay.


def replay_head(history, sha):
    return PullHead(
        repo="site",
        number=7,
        head_sha=sha,
        head_repo="acme/site",
        head_ref="feature",
        author="alice",
        author_is_bot=False,
        base="18.0",
        base_sha=history.base_sha,
        draft=False,
        labels=frozenset(),
        title="t",
        state="closed",
    )


def test_prepare_checks_out_a_past_commit_of_the_pr(history, config):
    dirs = launcher.prepare(
        replay_head(history, history.first_sha),
        config,
        "reader-token",
        remote_url=history.url,
        replay=True,
    )
    assert git("rev-parse", "HEAD", cwd=dirs.head) == history.first_sha
    assert git("rev-parse", "HEAD", cwd=dirs.base) == history.base_sha


def test_prepare_refuses_a_past_commit_outside_a_replay(history, config):
    with pytest.raises(PRMoved, match="moved"):
        launcher.prepare(
            replay_head(history, history.first_sha),
            config,
            "reader-token",
            remote_url=history.url,
        )


def test_prepare_refuses_a_replayed_commit_outside_the_pr(history, config):
    with pytest.raises(PRMoved, match="not in the PR's history"):
        launcher.prepare(
            replay_head(history, history.stray_sha),
            config,
            "reader-token",
            remote_url=history.url,
            replay=True,
        )


# Fix round: a replay leaves the controller's jobs alone, runs again, and
# goes through the publication guard.


def test_a_replay_supersedes_no_job_of_the_controller(
    history,
    config,
    app,  # noqa: F811
    github,
):
    add_job(config, pr=7, sha=history.head_sha)
    assert replay(config, app, Launches(), history.first_sha) == 0
    by_sha = {row["head_sha"]: row for row in local_jobs(config)}
    assert by_sha[history.head_sha]["state"] == "queued"
    assert by_sha[history.first_sha]["state"] == "done"


def test_a_commit_with_a_job_of_the_controller_is_not_replayed(
    history,
    config,
    app,  # noqa: F811
    github,
    capsys,
):
    add_job(config, pr=7, sha=history.first_sha)
    before = local_jobs(config)
    launches, tokens = Launches(), FakeTokens()
    assert replay(config, app, launches, history.first_sha, tokens=tokens) == 2
    assert "has a review job of its own" in capsys.readouterr().out
    assert launches.calls == [] and tokens.issued == [] and review_mints(app) == []
    assert local_jobs(config) == before
    no_github_write(github)


def test_a_failed_replay_runs_again(
    history,
    config,
    app,  # noqa: F811
    github,
    capsys,
):
    assert replay(config, app, Launches("error"), history.first_sha) == 4
    (failed,) = local_jobs(config)
    assert (failed["state"], failed["mode"]) == ("failed", "replay")

    launches = Launches()
    assert replay(config, app, launches, history.first_sha) == 0
    assert len(launches.calls) == 1
    (job,) = local_jobs(config)
    assert (job["id"], job["state"], job["mode"]) == (failed["id"], "done", "replay")
    assert job["review_id"] != failed["review_id"]
    assert "Replay written" in capsys.readouterr().out


def test_a_replay_the_guard_holds_gets_no_review_body(
    history,
    config,
    app,  # noqa: F811
    github,
    capsys,
):
    launches = Launches(summary="The token is sekret-proxy-token, as planned.")
    assert replay(config, app, launches, history.first_sha) == 0
    out = config.state_dir / "replay/site/7" / history.first_sha
    assert "Held by the publication guard" in capsys.readouterr().out
    assert not (out / "review.md").exists()
    assert json.loads((out / "verdict.json").read_text())["held"] is True
    no_github_write(github)


class LiveLaunches(Launches):
    """Story 7.6 D10: a live collected result, stopped as `stop` says."""

    def __init__(self, stop=None, outcome="ok"):
        super().__init__(outcome)
        self.stop = stop

    def __call__(self, head, cfg, **kwargs):
        from tests.test_report import FIXTURES

        self.calls.append((head, kwargs))
        root = cfg.state_dir / "reviews/x"
        shutil.copytree(FIXTURES / "complete", root, dirs_exist_ok=True)
        collected = root / "collected"
        for name in ("notes.json", "findings.json", "e2e.json"):
            path = collected / name
            path.write_text(
                json.dumps(dict(json.loads(path.read_text()), head_sha=head.head_sha))
            )
        (collected / "stop.json").write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "stop": self.stop,
                    "wrap_up": None,
                    "minutes": 120,
                }
            )
        )
        return launcher.RunResult(
            review_id="x",
            outcome=self.outcome,
            error=None if self.outcome == "ok" else self.outcome,
            exit_code=0,
            frozen=None,
            session_dir=root / "session",
            secrets=("sekret-proxy-token",),
        )


@pytest.mark.parametrize(
    ("stop", "outcome", "heading"),
    [
        (None, "ok", "Changes requested"),
        ("time_limit", "error", "Changes requested"),
    ],
)
def test_a_live_replay_writes_the_live_format(
    history,
    config,
    app,  # noqa: F811
    github,
    capsys,
    stop,
    outcome,
    heading,
):
    launches = LiveLaunches(stop, outcome)
    assert replay(config, app, launches, history.first_sha) == 0
    out = config.state_dir / "replay/site/7" / history.first_sha
    body = (out / "review.md").read_text()
    assert body.startswith(f"**{heading}** on `{history.first_sha[:7]}`")
    assert ("This review is unfinished." in body.split("\n")[0]) == bool(stop)
    assert "<summary>Agent details: " in body
    assert "Deploy orders tried:" in body
    assert (out / "notes.json").is_file() and (out / "stop.json").is_file()
    # milestone 2 E3: the attempt records the verdict rests on go with it
    for name in ("tests.jsonl", "db-history.jsonl", "env-setup.json"):
        assert (out / "a1" / name).is_file(), name
    assert (out / "e2e.json").is_file()
    no_github_write(github)


def test_a_replay_says_the_date_of_the_stack_it_saw(tmp_path):
    """Replay fidelity: the controller's line, before `Done by`, and the
    verdict say which stack date the replay used."""
    out = tmp_path / "out"
    body = "## Verdict\n\nfine\n\nDone by: Claude Opus 5.5 · high effort"
    when = "2026-11-10T12:00:00+00:00"
    replays.write(
        out, tmp_path / "none", body=body, findings={}, decision={}, stack_as_of=when
    )
    lines = (out / "review.md").read_text().splitlines()
    line = f"Stack as of {when}: each tree of the stack at its last commit"
    assert lines[-3].startswith(line)
    assert lines[-1].startswith("Done by:")
    assert json.loads((out / "verdict.json").read_text())["stack_as_of"] == when
    replays.write(out, tmp_path / "none", body=body, findings={}, decision={})
    assert "Stack as of" not in (out / "review.md").read_text()
    replays.write(
        out,
        tmp_path / "none",
        body=body,
        findings={},
        decision={},
        stack_as_of=when,
        odoo_pinned=True,
    )
    text = (out / "review.md").read_text()
    assert "before the reviewed commit, Odoo at its pin (today's, not dated)." in text
