"""Story 7.3: companion PRs.

GitHub is the fake of conftest; each companion repo is a local bare
repository standing in for GitHub's, with its base branch and its pull ref.
The launcher's hardened git path runs for real.
"""

from __future__ import annotations

import dataclasses
import json
import os
import subprocess
from datetime import UTC, datetime
from importlib.resources import files
from pathlib import Path

import pytest

from columba import cli, session
from columba.controller import companions, launcher, replay
from columba.controller.companions import CompanionSet, Search, find
from columba.controller.eligibility import PullHead
from columba.controller.github import GitHub, Role, role_scopes
from columba.schemas import validate_env

ROSTER = frozenset({"alice", "bob"})
T0 = datetime(2026, 11, 2, 15, 0, tzinfo=UTC)


def at(minutes: int) -> datetime:
    return T0.replace(minute=minutes)


def git(*args, cwd=None, when: datetime | None = None):
    env = {**os.environ, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}
    if when is not None:
        stamp = f"{int(when.timestamp())} +0000"
        env |= {"GIT_AUTHOR_DATE": stamp, "GIT_COMMITTER_DATE": stamp}
    out = subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
        text=True,
        env=env,
    )
    return out.stdout.strip()


@dataclasses.dataclass
class Repo:
    name: str
    number: int
    url: str
    base_sha: str  # where the PR branched, on 18.0
    tip_sha: str  # 18.0 now: the base GitHub gives the PR
    first_sha: str  # the PR's first commit, at 15:05
    head_sha: str  # its last commit, at 15:20: refs/pull/<n>/head


def make_repo(root: Path, name: str, number: int, *, conflict=False) -> Repo:
    work, bare = root / name, root / f"{name}.git"
    git("init", "-q", "-b", "18.0", str(work))
    (work / "a.txt").write_text(f"base of {name}\n")
    git("add", ".", cwd=work)
    git("commit", "-q", "-m", "base", cwd=work, when=at(0))
    base_sha = git("rev-parse", "HEAD", cwd=work)
    if conflict:
        (work / "a.txt").write_text("base moved on\n")
    else:
        (work / "b.txt").write_text("later\n")
    git("add", ".", cwd=work)
    git("commit", "-q", "-m", "later on 18.0", cwd=work, when=at(1))
    tip_sha = git("rev-parse", "HEAD", cwd=work)
    git("checkout", "-q", "-b", "feature", base_sha, cwd=work)
    (work / "a.txt").write_text(f"first of {name}\n")
    git("commit", "-q", "-am", "first", cwd=work, when=at(5))
    first_sha = git("rev-parse", "HEAD", cwd=work)
    (work / "a.txt").write_text(f"second of {name}\n")
    git("commit", "-q", "-am", "second", cwd=work, when=at(20))
    head_sha = git("rev-parse", "HEAD", cwd=work)
    git("init", "-q", "--bare", str(bare))
    git("push", "-q", str(bare), "18.0:refs/heads/18.0", cwd=work)
    git("push", "-q", str(bare), f"feature:refs/pull/{number}/head", cwd=work)
    return Repo(name, number, str(bare), base_sha, tip_sha, first_sha, head_sha)


@pytest.fixture(scope="module")
def repos(tmp_path_factory):
    root = tmp_path_factory.mktemp("companions")
    return {
        "accounting": make_repo(root, "accounting", 298),
        "tools": make_repo(root, "tools", 31),
        "clash": make_repo(root, "clash", 5, conflict=True),
    }


@pytest.fixture
def config(cfg, tmp_path, repos, monkeypatch):
    """`accounting` and `clash` are in the stack, `tools` is not."""
    stack = tmp_path / "stack"
    parent = stack / "addons-compassion-base"
    parent.mkdir(parents=True)
    (parent / ".gitmodules").write_text(
        '[submodule "accounting"]\n\tpath = accounting\n'
        "\turl = https://github.com/acme/accounting.git\n"
        '[submodule "clash"]\n\tpath = clash\n\turl = ../clash.git\n'
    )
    urls = {name: repo.url for name, repo in repos.items()}
    monkeypatch.setattr(companions, "remote_url", lambda org, repo: urls[repo])
    review = dataclasses.replace(
        cfg.review, read_repos=("accounting", "tools", "clash", "empty")
    )
    return dataclasses.replace(
        cfg,
        state_dir=tmp_path / "state",
        review=review,
        e2e=dataclasses.replace(cfg.e2e, stack_dir=stack),
    )


@pytest.fixture
def gh(fake):
    return GitHub(fake.http(), lambda: "tok")


def head(**changes) -> PullHead:
    fields = dict(
        repo="site",
        number=442,
        head_sha="c" * 40,
        head_repo="acme/site",
        head_ref="feature",
        author="alice",
        author_is_bot=False,
        base="18.0",
        base_sha="d" * 40,
        draft=False,
        labels=frozenset(),
        title="t",
    )
    return PullHead(**(fields | changes))


def pull_json(
    repo: Repo,
    *,
    author="alice",
    state="open",
    ref="feature",
    base="18.0",
    merged_at=None,
):
    return {
        "number": repo.number,
        "head": {
            "sha": repo.head_sha,
            "ref": ref,
            "repo": {"full_name": f"acme/{repo.name}"},
        },
        "user": {"login": author, "type": "User"},
        "base": {"ref": base, "sha": repo.tip_sha},
        "merged_at": merged_at,
        "draft": False,
        "title": "t",
        "state": state,
    }


def commits_json(repo: Repo):
    def entry(sha, minute):
        date = at(minute).isoformat().replace("+00:00", "Z")
        return {"sha": sha, "commit": {"committer": {"date": date}}}

    return [entry(repo.first_sha, 5), entry(repo.head_sha, 20)]


def serve(fake, repo: Repo, *, pusher="bob", **pull):
    path = f"/repos/acme/{repo.name}"
    fake.on("GET", f"{path}/pulls/{repo.number}", pull_json(repo, **pull))
    fake.on("GET", f"{path}/pulls/{repo.number}/commits", commits_json(repo))
    fake.on(
        "GET",
        f"{path}/activity",
        [
            {
                "activity_type": "push",
                "actor": {"login": pusher},
                "after": repo.head_sha,
                "before": "0" * 40,
            }
        ],
    )


def no_branch_matches(fake, *names):
    for name in names:
        fake.on("GET", f"/repos/acme/{name}/pulls", [])


def run_find(gh, config, body, **kwargs):
    kwargs.setdefault("roster", ROSTER)
    return find(gh, config, head(), body, token="t", **kwargs)


# --- D1: finding them -----------------------------------------------------------


def test_body_links_take_both_forms_of_the_org_only():
    body = (
        "Ships with ACME/accounting#298 and "
        "https://github.com/acme/tools/pull/31.\n"
        "Not other/accounting#1, https://github.com/other/x/pull/2, "
        "nor xacme/y#3. Depends on #440, depends on #441."
    )
    assert companions.body_links(body, "acme") == [("accounting", 298), ("tools", 31)]
    assert companions.depends_on(body) == (440, 441)


def test_depends_on_is_recorded_never_checked_out(gh, fake, config):
    no_branch_matches(fake, "accounting", "tools", "clash", "empty")
    found = run_find(gh, config, "Depends on #440")
    assert found.companions == () and found.depends_on == (440,)
    assert not fake.calls("GET", "/repos/acme/site/pulls/440")


def test_at_most_max_companions_one_per_repo_never_the_own_repo(gh, fake, config):
    body = " ".join(f"acme/r{i}#1 acme/r{i}#2" for i in range(6)) + " acme/site#9"
    found = run_find(gh, config, body)
    assert [(c.repo, c.number) for c in found.companions] == [
        ("r0", 1),
        ("r1", 1),
        ("r2", 1),
        ("r3", 1),
    ]
    assert config.review.max_companions == 4


def test_a_repo_not_in_read_repos_is_not_readable_and_nothing_fetched(gh, fake, config):
    no_branch_matches(fake, "accounting", "tools", "clash", "empty")
    found = run_find(gh, config, "acme/elsewhere#3")
    (c,) = found.companions
    assert (c.eligibility, c.reason, c.head_sha, c.trial_merge_ok) == (
        "not_readable",
        "app_not_installed",
        None,
        None,
    )
    assert not [r for r in fake.requests if "elsewhere" in r.url.path]
    assert not (config.state_dir / "mirrors" / "elsewhere.git").exists()


def test_a_bad_repo_name_is_refused_before_any_git_call(config, tmp_path):
    with pytest.raises(launcher.LaunchError):
        companions._mirror(tmp_path, "..")
    with pytest.raises(ValueError):
        companions._host(tmp_path, "a/b", "head")


def test_same_branch_live_takes_open_prs_only(gh, fake, config, repos):
    acc, tools = repos["accounting"], repos["tools"]
    serve(fake, acc)
    fake.on("GET", "/repos/acme/accounting/pulls", [pull_json(acc)])
    fake.on("GET", "/repos/acme/tools/pulls", [pull_json(tools, state="closed")])
    no_branch_matches(fake, "clash", "empty")

    found = run_find(gh, config, "")

    assert [(c.repo, c.found_by) for c in found.companions] == [
        ("accounting", "same_branch")
    ]
    (listing,) = fake.calls("GET", "/repos/acme/accounting/pulls")
    assert listing.url.params["head"] == "acme:feature"
    assert listing.url.params["state"] == "all"


def test_same_branch_replay_takes_a_pr_with_a_commit_by_then(gh, fake, config, repos):
    acc, tools = repos["accounting"], repos["tools"]
    serve(fake, acc, state="closed")
    serve(fake, tools)
    fake.on("GET", "/repos/acme/accounting/pulls", [pull_json(acc, state="closed")])
    later = dict(commits_json(tools)[1], sha=tools.head_sha)
    fake.on("GET", "/repos/acme/tools/pulls", [pull_json(tools)])
    fake.on("GET", "/repos/acme/tools/pulls/31/commits", [later])  # 15:20 only
    no_branch_matches(fake, "clash", "empty")

    found = run_find(gh, config, "", replay_date=at(10))

    assert [c.repo for c in found.companions] == ["accounting"]


def test_live_skips_a_linked_pr_that_is_not_open(gh, fake, config, repos):
    serve(fake, repos["accounting"], state="closed")
    no_branch_matches(fake, "accounting", "tools", "clash", "empty")
    assert run_find(gh, config, "acme/accounting#298").companions == ()


def test_replay_skips_a_linked_pr_merged_by_then(gh, fake, config, repos):
    merged = at(8).isoformat().replace("+00:00", "Z")
    serve(fake, repos["accounting"], state="closed", merged_at=merged)
    no_branch_matches(fake, "accounting", "tools", "clash", "empty")
    body = "acme/accounting#298"
    assert run_find(gh, config, body, replay_date=at(10)).companions == ()
    (c,) = run_find(gh, config, body, replay_date=at(7)).companions
    assert c.head_sha == repos["accounting"].first_sha


def test_a_link_to_an_issue_leaves_the_repo_to_the_same_branch_search(
    gh, fake, config, repos
):
    acc = repos["accounting"]
    serve(fake, acc)
    fake.on("GET", "/repos/acme/accounting/pulls/2100", 404)  # an issue
    fake.on("GET", "/repos/acme/accounting/pulls", [pull_json(acc)])
    no_branch_matches(fake, "tools", "clash", "empty")
    config = dataclasses.replace(
        config, review=dataclasses.replace(config.review, max_companions=1)
    )

    found = run_find(gh, config, "Fixes acme/accounting#2100")

    assert [(c.repo, c.number, c.found_by) for c in found.companions] == [
        ("accounting", 298, "same_branch")
    ]


def test_a_companion_on_another_branch_is_read_only(gh, fake, config, repos):
    acc = repos["accounting"]
    git(f"--git-dir={acc.url}", "update-ref", "refs/heads/14.0", acc.tip_sha)
    serve(fake, acc, base="14.0")
    no_branch_matches(fake, "tools", "clash", "empty")
    found = run_find(gh, config, "acme/accounting#298")
    (c,) = found.companions
    assert (c.eligibility, c.reason) == ("read_only", "other_branch")
    assert found.runnable() == []


def test_a_fork_branch_name_is_not_searched(gh, fake, config):
    find(gh, config, head(head_repo="someone/site"), "", roster=ROSTER, token="t")
    assert not fake.requests


# --- D2, D3: which commit, eligibility --------------------------------------------


def test_the_replay_matching_commit_is_the_last_dated_by_then(repos):
    commits = commits_json(repos["accounting"])
    acc = repos["accounting"]
    assert replay.matching_commit(commits, at(4)) is None
    assert replay.matching_commit(commits, at(5)) == acc.first_sha
    assert replay.matching_commit(commits, at(19)) == acc.first_sha
    assert replay.matching_commit(commits, at(20)) == acc.head_sha


def test_live_with_a_push_proof_runs_merged_in_the_stack(gh, fake, config, repos):
    acc = repos["accounting"]
    serve(fake, acc)
    no_branch_matches(fake, "tools", "clash", "empty")

    found = run_find(gh, config, "acme/accounting#298")

    (c,) = found.companions
    assert (c.head_sha, c.base_sha) == (acc.head_sha, acc.tip_sha)
    assert (c.eligibility, c.reason, c.trial_merge_ok, c.in_stack, c.found_by) == (
        "run",
        None,
        True,
        True,
        "body_link",
    )
    assert c.github_state == "open"
    assert found.runnable() == ["accounting"]
    assert fake.calls("GET", "/repos/acme/accounting/activity")


def test_live_without_a_push_proof_is_read_only(gh, fake, config, repos):
    serve(fake, repos["accounting"], pusher="mallory")
    no_branch_matches(fake, "tools", "clash", "empty")
    (c,) = run_find(gh, config, "acme/accounting#298").companions
    assert (c.eligibility, c.reason, c.trial_merge_ok) == (
        "read_only",
        "no_push_proof",
        True,
    )


def test_an_author_outside_the_roster_is_read_only(gh, fake, config, repos):
    serve(fake, repos["accounting"], author="mallory")
    no_branch_matches(fake, "tools", "clash", "empty")
    found = run_find(gh, config, "acme/accounting#298")
    (c,) = found.companions
    assert (c.eligibility, c.reason) == ("read_only", "outside_roster")
    assert found.runnable() == []


def test_replay_takes_the_matching_commit_without_a_push_proof(gh, fake, config, repos):
    acc = repos["accounting"]
    serve(fake, acc, pusher="mallory", state="closed")
    no_branch_matches(fake, "tools", "clash", "empty")

    found = run_find(gh, config, "acme/accounting#298", replay_date=at(10))

    (c,) = found.companions
    assert (c.head_sha, c.base_sha, c.eligibility) == (
        acc.first_sha,
        acc.base_sha,
        "run",
    )
    assert c.github_state == "open"  # closed now, open at the reviewed date
    assert not fake.calls("GET", "/repos/acme/accounting/activity")


def test_github_state_is_the_prs_own_not_the_trial_merges():
    """Lesson of the E7 acceptance: a clean trial merge was read as "merged
    on GitHub". The GitHub state is a field of its own, as of the review."""
    stamp = at(30).isoformat()
    merged = {"state": "closed", "merged_at": stamp, "closed_at": stamp}
    closed = {"state": "closed", "merged_at": None, "closed_at": stamp}
    assert companions.github_state({"state": "open"}, None) == "open"
    assert companions.github_state(merged, None) == "merged"
    assert companions.github_state(closed, None) == "closed"
    assert companions.github_state(merged, at(10)) == "open"
    assert companions.github_state(merged, at(40)) == "merged"
    assert companions.github_state(closed, at(40)) == "closed"


def test_replay_d2_refuses_a_commit_of_another_pr(repos):
    acc, tools = repos["accounting"], repos["tools"]
    pull = PullHead.from_api("accounting", pull_json(acc))
    commits = commits_json(acc)
    allow = ()
    assert replay.companion_refusal(pull, acc.first_sha, commits, ROSTER, allow) is None
    assert (
        replay.companion_refusal(pull, tools.first_sha, commits, ROSTER, allow)
        == "not_own_commit"
    )
    outsider = dataclasses.replace(pull, author="mallory")
    assert (
        replay.companion_refusal(outsider, acc.first_sha, commits, ROSTER, allow)
        == "outside_roster"
    )


def test_a_merge_conflict_is_read_only_without_merged(
    gh, fake, config, repos, tmp_path
):
    serve(fake, repos["clash"])
    no_branch_matches(fake, "accounting", "tools", "empty")
    found = run_find(gh, config, "acme/clash#5")
    (c,) = found.companions
    assert (c.eligibility, c.reason, c.trial_merge_ok, c.merged_sha) == (
        "read_only",
        "merge_conflict",
        False,
        None,
    )
    dest = tmp_path / "companions"
    found.checkout(dest, git_env=launcher._git_env(config.state_dir.resolve()))
    assert sorted(p.name for p in (dest / "clash").iterdir()) == ["base", "head"]
    assert found.runnable() == []


def test_a_repo_outside_the_stack_runs_as_a_script_only(
    gh, fake, config, repos, tmp_path
):
    tools = repos["tools"]
    serve(fake, tools)
    no_branch_matches(fake, "accounting", "clash", "empty")
    found = run_find(gh, config, "https://github.com/acme/tools/pull/31")
    (c,) = found.companions
    assert (c.eligibility, c.reason, c.in_stack, c.trial_merge_ok) == (
        "run",
        "outside_stack",
        False,
        None,  # no trial merge was tried: not a conflict
    )
    assert found.runnable() == []
    dest = tmp_path / "companions"
    found.checkout(dest, git_env=launcher._git_env(config.state_dir.resolve()))
    assert sorted(p.name for p in (dest / "tools").iterdir()) == ["base", "head"]
    assert (dest / "tools" / "head" / "a.txt").read_text() == "second of tools\n"
    assert (dest / "tools" / "base" / "a.txt").read_text() == "base of tools\n"


# --- D4, D6: checkout, trees, pins ------------------------------------------------


def test_checkout_and_the_profiles_trees_use_the_companions_own_base(
    gh, fake, config, repos, tmp_path
):
    acc = repos["accounting"]
    serve(fake, acc)
    no_branch_matches(fake, "tools", "clash", "empty")
    found = run_find(gh, config, "acme/accounting#298")
    dest = tmp_path / "companions"

    found.checkout(dest, git_env=launcher._git_env(config.state_dir.resolve()))

    merged = dest / "accounting" / "merged"
    assert (merged / "a.txt").read_text() == "second of accounting\n"
    assert (merged / "b.txt").read_text() == "later\n"  # from its own base
    base = dest / "accounting" / "base"
    assert (base / "a.txt").read_text() == "base of accounting\n"
    assert not (dest / "accounting" / "head" / "b.txt").exists()
    (c,) = found.companions
    assert git("rev-parse", "HEAD", cwd=merged) == c.merged_sha
    trees = found.trees("site", "p" * 40, "q" * 40)
    assert set(trees) == set(session.PROFILES)
    assert trees["pr"] == {"site": "p" * 40, "accounting": c.merged_sha}
    assert trees["pr-only"] == {"site": "p" * 40, "accounting": acc.tip_sha}
    assert trees["companions-only"] == {"site": "q" * 40, "accounting": c.merged_sha}
    assert trees["base"] == {"site": "q" * 40, "accounting": acc.tip_sha}


def test_to_json_is_env_jsons_and_pins_the_merged_sha(gh, fake, config, repos):
    serve(fake, repos["accounting"])
    no_branch_matches(fake, "tools", "clash", "empty")
    found = run_find(gh, config, "acme/accounting#298 acme/elsewhere#1")

    sample = json.loads(
        files("columba.schemas").joinpath("env-sample.json").read_text()
    )
    validate_env(sample | {"companions": found.to_json()})
    pinned, unread = found.to_json(pinned=True)
    assert pinned["merged_sha"] == found.companions[0].merged_sha
    assert unread["merged_sha"] is None


def test_pinned_shas_are_reused_on_resume_without_a_search(
    gh, fake, config, repos, tmp_path
):
    acc = repos["accounting"]
    serve(fake, acc)
    no_branch_matches(fake, "tools", "clash", "empty")
    first = run_find(gh, config, "acme/accounting#298 acme/elsewhere#1")
    pinned = first.to_json(pinned=True)
    # the PR moved on GitHub since: the resume keeps the pinned commit
    moved = pull_json(acc) | {"head": pull_json(acc)["head"] | {"sha": "e" * 40}}
    fake.on("GET", "/repos/acme/accounting/pulls/298", moved)
    fake.requests.clear()

    again = find(
        gh, config, head(), "anything", roster=ROSTER, pinned=pinned, token="t"
    )

    assert again.companions == first.companions
    searched = [r.url.path for r in fake.requests]
    assert searched == ["/repos/acme/accounting/pulls/298"]
    dest = tmp_path / "companions"
    again.checkout(dest, git_env=launcher._git_env(config.state_dir.resolve()))
    merged = dest / "accounting" / "merged"
    assert git("rev-parse", "HEAD", cwd=merged) == first.companions[0].merged_sha


def test_a_companion_runs_on_its_branchs_tip_and_a_resume_keeps_it(
    gh, fake, config, repos, tmp_path, monkeypatch
):
    """Story 8.1 D6, D7: the branch is then rewritten and the PR force-pushed;
    the resume takes the two commits the review pinned."""
    acc = make_repo(tmp_path, "accounting", 298)
    monkeypatch.setattr(
        "columba.controller.companions.remote_url", lambda org, repo: acc.url
    )
    serve(fake, acc)
    no_branch_matches(fake, "tools", "clash", "empty")
    first = run_find(gh, config, "acme/accounting#298", review_id="r-1")
    (companion,) = first.companions
    assert companion.base_sha == acc.tip_sha  # not the base GitHub records
    work = tmp_path / "accounting-work"
    work.mkdir()
    git("init", "-q", "-b", "rewritten", cwd=work)
    git("commit", "-q", "--allow-empty", "-m", "rewritten", cwd=work)
    for ref in ("refs/heads/18.0", "refs/pull/298/head"):
        git("push", "-q", "-f", acc.url, f"rewritten:{ref}", cwd=work)
    again = run_find(
        gh, config, "x", review_id="r-1", pinned=first.to_json(pinned=True)
    )
    assert again.companions == first.companions
    with pytest.raises(launcher.PRMoved):  # another review pinned nothing
        run_find(gh, config, "x", review_id="r-2", pinned=first.to_json(pinned=True))


def test_a_pinned_replay_commit_of_another_pr_is_refused(gh, fake, config, repos):
    acc, tools = repos["accounting"], repos["tools"]
    serve(fake, acc)
    entry = {
        "repo": "accounting",
        "number": 298,
        "head_sha": tools.first_sha,
        "base_sha": acc.base_sha,
        "github_state": "open",
        "trial_merge_ok": False,
        "merged_sha": None,
        "eligibility": "run",
        "reason": None,
        "in_stack": True,
        "found_by": "body_link",
    }
    found = find(
        gh,
        config,
        head(),
        "",
        roster=ROSTER,
        pinned=[entry],
        replay_date=at(10),
        token="t",
    )
    (c,) = found.companions
    assert (c.eligibility, c.reason, c.head_sha) == (
        "read_only",
        "not_own_commit",
        None,
    )


def test_an_invalid_pin_is_refused(gh, config):
    with pytest.raises(launcher.LaunchError):
        find(gh, config, head(), "", roster=ROSTER, pinned=[{"repo": "../x"}])


# --- D5: read scope, check-setup; the launcher ------------------------------------


def test_the_reader_reads_the_read_repos_too(config):
    assert role_scopes(config)[Role.READER]["repositories"] == [
        "site",
        "accounting",
        "tools",
        "clash",
        "empty",
    ]


def test_check_setup_names_read_repos_the_app_is_not_installed_on(config):
    ok, text = cli._check_read_repos(config, {"site", "accounting", "clash"})
    assert not ok and text.endswith(": tools, empty")
    assert cli._check_read_repos(config, {"accounting", "tools", "clash", "empty"})[0]


def test_prepare_checks_out_and_pins_the_companions(gh, fake, config, repos, tmp_path):
    from tests.test_launcher import make_remote

    acc = repos["accounting"]
    serve(fake, acc)
    no_branch_matches(fake, "tools", "clash", "empty")
    bare, pr = make_remote(tmp_path, {"x.txt": "base\n"}, {"x.txt": "pr\n"})
    search = Search(gh, "acme/accounting#298\nDepends on #440", ROSTER)

    dirs = launcher.prepare(
        pr, config, "t", remote_url=str(bare), triage={}, companion_search=search
    )

    job = json.loads(dirs.job.read_text())
    (pinned,) = job["companions"]
    assert pinned["head_sha"] == acc.head_sha and pinned["merged_sha"]
    assert job["triage"]["depends_on"] == [440]
    assert (dirs.companions / "accounting" / "merged" / "a.txt").is_file()
    assert isinstance(dirs.companion_set, CompanionSet)
    assert launcher.job_companions(dirs) == job["companions"]


def test_a_review_that_starts_over_takes_its_pinned_companions(
    gh, fake, config, tmp_path, monkeypatch
):
    """Gate 8.1, finding 1: the companion is pushed to between two attempts
    of one review; the second, in a new directory, gets the first's code."""
    from tests.test_launcher import make_remote

    acc = make_repo(tmp_path, "accounting", 298)
    monkeypatch.setattr(
        "columba.controller.companions.remote_url", lambda org, repo: acc.url
    )
    serve(fake, acc)
    no_branch_matches(fake, "tools", "clash", "empty")
    root = tmp_path / "pr"
    root.mkdir()
    bare, pr = make_remote(root, {"x.txt": "base\n"}, {"x.txt": "pr\n"})

    def attempt(**kwargs):
        dirs = launcher.prepare(
            pr,
            config,
            "t",
            remote_url=str(bare),
            review_id="r-1",
            companion_search=Search(gh, "acme/accounting#298", ROSTER),
            **kwargs,
        )
        return dirs, launcher.job_companions(dirs)

    first, pins = attempt()
    work = tmp_path / "pushed"
    git("clone", "-q", acc.url, str(work))
    git("fetch", "-q", "origin", "refs/pull/298/head", cwd=work)
    git("checkout", "-q", "FETCH_HEAD", cwd=work)
    (work / "a.txt").write_text("pushed since\n")
    git("commit", "-q", "-am", "pushed since", cwd=work)
    pushed = git("rev-parse", "HEAD", cwd=work)
    git("push", "-q", acc.url, "HEAD:refs/pull/298/head", cwd=work)
    serve(fake, dataclasses.replace(acc, head_sha=pushed))

    second, again = attempt(companion_pins=pins)
    assert second.root != first.root and again == pins
    merged = second.companions / "accounting" / "merged"
    assert git("rev-parse", "HEAD", cwd=merged) == pins[0]["merged_sha"]
    _, searched = attempt()  # what the second attempt did before
    assert searched[0]["head_sha"] == pushed
