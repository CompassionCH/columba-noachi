"""Story 2.8: the live session tests the PR merged into its base (D1-D3).

Git runs for real against a local bare repo; Docker is a fake.
"""

import dataclasses
import json
import shutil
import subprocess
from pathlib import Path

import pytest

from columba.controller import environment, launcher
from columba.controller.eligibility import PullHead
from columba.controller.launcher import LaunchError

RUNS = environment.E2EStart(
    environment.RUNS,
    template_usable=True,
    template_reason=None,
    dataset="fixture",
    template_age_days=1.0,
    template_oid=7,
)


def git(*args, cwd=None):
    return subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


def put(work: Path, files: dict[str, str]) -> None:
    for name, text in files.items():
        path = work / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    git("add", "-A", cwd=work)


def make_remote(tmp_path, *, base, later, pr):
    """18.0 at `base` then `later` on top (the PR is behind it); the PR
    branches from `base` and adds `pr`. base_sha is 18.0's tip."""
    work, bare = tmp_path / "work", tmp_path / "site.git"
    git("init", "-q", "-b", "18.0", str(work))
    put(work, base)
    git("commit", "-q", "-m", "base", cwd=work)
    fork = git("rev-parse", "HEAD", cwd=work)
    put(work, later)
    git("commit", "-q", "-m", "later on 18.0", cwd=work)
    base_sha = git("rev-parse", "HEAD", cwd=work)
    git("checkout", "-q", "-b", "feature", fork, cwd=work)
    put(work, pr)
    git("commit", "-q", "-m", "pr", cwd=work)
    head_sha = git("rev-parse", "HEAD", cwd=work)
    git("init", "-q", "--bare", str(bare))
    git("push", "-q", str(bare), "18.0:refs/heads/18.0", cwd=work)
    git("push", "-q", str(bare), "feature:refs/pull/7/head", cwd=work)
    head = PullHead(
        repo="site",
        number=7,
        head_sha=head_sha,
        head_repo="acme/site",
        head_ref="feature",
        author="alice",
        author_is_bot=False,
        base="18.0",
        base_sha=base_sha,
        draft=False,
        labels=frozenset(),
        title="t",
    )
    return str(bare), head


@pytest.fixture
def config(cfg, tmp_path):
    stack = tmp_path / "stack"
    (stack / "odoo").mkdir(parents=True)
    (stack / "revisions.json").write_text('{"odoo": "abc"}')
    e2e = dataclasses.replace(cfg.e2e, enabled=True, stack_dir=stack)
    return dataclasses.replace(cfg, state_dir=tmp_path / "state", e2e=e2e)


BASE = {"theme/__manifest__.py": "{'version': '18.0.1.0.11'}\n", "a.txt": "a\n"}
LATER = {
    "theme/__manifest__.py": "{'version': '18.0.1.0.12'}\n",
    "theme/models.py": "footer_company_name = 1\n",
}
CLEAN_PR = {"crm/__manifest__.py": "{'version': '18.0.1.0.1'}\n"}
CONFLICTING_PR = {"theme/__manifest__.py": "{'version': '18.0.1.0.99'}\n"}


def test_a_clean_merge_has_both_sides_and_leaves_base_and_head_alone(tmp_path, config):
    url, head = make_remote(tmp_path, base=BASE, later=LATER, pr=CLEAN_PR)
    dirs = launcher.prepare(head, config, "t", remote_url=url, e2e=RUNS)
    assert dirs.e2e == RUNS
    # Both sides: the base's newer module and the PR's change.
    assert (dirs.pr / "theme/models.py").read_text() == "footer_company_name = 1\n"
    assert "18.0.1.0.12" in (dirs.pr / "theme/__manifest__.py").read_text()
    assert (dirs.pr / "crm/__manifest__.py").is_file()
    parents = git("rev-list", "--parents", "-n", "1", "HEAD", cwd=dirs.pr).split()
    assert parents[1:] == [head.base_sha, head.head_sha]
    log = git("log", "-1", "--format=%an <%ae>|%cn <%ce>|%at|%ct", cwd=dirs.pr)
    stamp = git("log", "-1", "--format=%ct", head.head_sha, cwd=dirs.pr)
    who = "Columba <columba@users.noreply.github.com>"
    assert log == f"{who}|{who}|{stamp}|{stamp}"
    assert git("status", "--porcelain", cwd=dirs.pr) == ""
    # The review's other trees are unchanged: the base, and the head.
    assert git("rev-parse", "HEAD", cwd=dirs.base) == head.base_sha
    assert git("rev-parse", "HEAD", cwd=dirs.head) == head.head_sha
    assert not (dirs.head / "theme/models.py").exists()
    assert not (dirs.base / "crm").exists()
    # The inventory's diff still works in the merged clone.
    assert git("diff", "--name-only", f"{head.base_sha}...{head.head_sha}", cwd=dirs.pr)
    assert json.loads(dirs.job.read_text())["databases"] == ["anon", "scratch"]


def test_the_same_merge_gives_the_same_commit(tmp_path, config):
    url, head = make_remote(tmp_path, base=BASE, later=LATER, pr=CLEAN_PR)
    first = launcher.prepare(head, config, "t", remote_url=url, e2e=RUNS)
    second = launcher.prepare(head, config, "t", remote_url=url, e2e=RUNS)
    assert git("rev-parse", "HEAD", cwd=first.pr) == git(
        "rev-parse", "HEAD", cwd=second.pr
    )


def test_a_conflicting_pr_gets_merge_conflict_and_no_tree(tmp_path, config):
    url, head = make_remote(tmp_path, base=BASE, later=LATER, pr=CONFLICTING_PR)
    dirs = launcher.prepare(head, config, "t", remote_url=url, e2e=RUNS)
    assert not dirs.pr.exists()
    assert dirs.e2e.e2e == environment.MERGE_CONFLICT and not dirs.e2e.runs
    job = json.loads(dirs.job.read_text())
    assert job["databases"] == []
    # Story 8.1 D4: the paths, read before the merge was aborted.
    assert job["merge_conflict"] == {"paths": ["theme/__manifest__.py"], "count": 1}
    # The code review still gets its trees.
    assert git("rev-parse", "HEAD", cwd=dirs.head) == head.head_sha


def test_a_git_failure_that_is_no_conflict_stops_prepare(tmp_path, config, monkeypatch):
    url, head = make_remote(tmp_path, base=BASE, later=LATER, pr=CLEAN_PR)
    real = launcher._git

    def broken(args, **kwargs):
        if "merge" in args and "--abort" not in args:
            raise LaunchError("git merge failed")
        return real(args, **kwargs)

    monkeypatch.setattr(launcher, "_git", broken)
    with pytest.raises(LaunchError, match="merge"):
        launcher.prepare(head, config, "t", remote_url=url, e2e=RUNS)


def test_a_configured_merge_driver_is_refused_before_the_merge(tmp_path):
    marker = tmp_path / "merged-by-driver"
    script = tmp_path / "driver.sh"
    script.write_text(f"#!/bin/sh\ntouch {marker}\nexit 0\n")
    script.chmod(0o755)
    pr = {**CONFLICTING_PR, ".gitattributes": "*.py merge=evil\n"}
    later = {**LATER, ".gitattributes": "*.py merge=evil\n"}
    url, head = make_remote(tmp_path, base=BASE, later=later, pr=pr)
    repo = tmp_path / "pr"
    env = launcher._git_env(tmp_path)
    launcher._clone(Path(url), repo, head.base_sha, env)
    git("config", "merge.evil.driver", f"{script} %O %A %B", cwd=repo)
    with pytest.raises(LaunchError, match="merge driver"):
        launcher._merge(repo, head.head_sha, env)
    assert not marker.exists()
    assert git("rev-parse", "HEAD", cwd=repo) == head.base_sha


def test_the_driver_check_refuses_only_drivers(tmp_path):
    repo = tmp_path / "r"
    git("init", "-q", str(repo))
    env = launcher._git_env(tmp_path)
    launcher._refuse_drivers(repo, env)  # nothing configured
    git("config", "merge.conflictStyle", "diff3", cwd=repo)
    git("config", "merge.evil.name", "not a program", cwd=repo)
    launcher._refuse_drivers(repo, env)  # settings, but no driver
    git("config", "merge.evil.driver", "true", cwd=repo)
    with pytest.raises(LaunchError, match="merge driver"):
        launcher._refuse_drivers(repo, env)
    git("config", "--unset", "merge.evil.driver", cwd=repo)
    git("config", "filter.evil.smudge", "cat", cwd=repo)
    with pytest.raises(LaunchError, match="filter driver"):
        launcher._refuse_drivers(repo, env)


# --- story 8.1: the integrated tree without E2E, and bases that stay ---------------

NO_STACK = environment.E2EStart(environment.NO_STACK)


@pytest.mark.parametrize("e2e", [None, NO_STACK], ids=["disabled", "no_stack"])
def test_the_merge_is_there_without_e2e(tmp_path, config, e2e):
    url, head = make_remote(tmp_path, base=BASE, later=LATER, pr=CLEAN_PR)
    dirs = launcher.prepare(head, config, "t", remote_url=url, e2e=e2e)
    assert (dirs.pr / "theme/models.py").is_file()
    assert (dirs.pr / "crm/__manifest__.py").is_file()
    assert "merge_conflict" not in json.loads(dirs.job.read_text())


def test_only_the_first_conflicts_are_named(tmp_path, config):
    names = [f"m/{n:02}.txt" for n in range(25)]
    url, head = make_remote(
        tmp_path,
        base={name: "a\n" for name in names},
        later={name: "b\n" for name in names},
        pr={name: "c\n" for name in names},
    )
    dirs = launcher.prepare(head, config, "t", remote_url=url)
    conflict = json.loads(dirs.job.read_text())["merge_conflict"]
    assert conflict == {"paths": names[:20], "count": 25}


def rewrite_base(tmp_path, url):
    """18.0 force-pushed: the commit the review runs on is gone from it."""
    work = tmp_path / "work"
    git("checkout", "-q", "--orphan", "rewritten", cwd=work)
    git("commit", "-q", "-m", "rewritten", cwd=work)
    git("push", "-q", "-f", url, "rewritten:refs/heads/18.0", cwd=work)


def test_a_resume_keeps_a_base_its_branch_no_longer_holds(tmp_path, config):
    """D2, D7: pinned in the mirror, its objects survive a prune."""
    url, head = make_remote(tmp_path, base=BASE, later=LATER, pr=CLEAN_PR)
    first = launcher.prepare(head, config, "t", remote_url=url, e2e=RUNS)
    merged = git("rev-parse", "HEAD", cwd=first.pr)
    rewrite_base(tmp_path, url)
    with pytest.raises(launcher.PRMoved, match="base"):  # a fresh launch still stops
        launcher.prepare(head, config, "t", remote_url=url, e2e=RUNS)
    mirror = config.state_dir / "mirrors" / "site.git"
    git("gc", "--quiet", "--prune=now", cwd=mirror)
    dirs = launcher.reuse(
        head,
        config,
        "t",
        launcher.Resume(first.root, "sess-1"),
        review_id=first.review_id,
        remote_url=url,
        e2e=RUNS,
    )
    assert git("rev-parse", "HEAD", cwd=dirs.base) == head.base_sha
    assert git("rev-parse", "HEAD", cwd=dirs.pr) == merged


def test_pins_go_with_their_review_directory(tmp_path, config):
    url, head = make_remote(tmp_path, base=BASE, later=LATER, pr=CLEAN_PR)
    first = launcher.prepare(head, config, "t", remote_url=url)
    second = launcher.prepare(head, config, "t", remote_url=url)
    mirror = config.state_dir / "mirrors" / "site.git"

    def pins():
        refs = git("for-each-ref", "--format=%(refname)", launcher.PINS, cwd=mirror)
        return refs.splitlines()

    assert pins() == sorted(
        launcher._pin_ref(d.review_id, "base") for d in (first, second)
    )
    shutil.rmtree(first.root)  # retention
    third = launcher.prepare(head, config, "t", remote_url=url)
    assert pins() == sorted(
        launcher._pin_ref(d.review_id, "base") for d in (second, third)
    )


def test_the_reviewed_diff_is_the_commits_own(tmp_path, config):
    """Story 8.2 D6: after newer commits, from the mirror, without what the
    base branch holds, whatever the files' bytes."""
    url, head = make_remote(tmp_path, base=BASE, later=LATER, pr=CLEAN_PR)
    work = tmp_path / "work"
    (work / "latin.txt").write_bytes(b"caf\xe9\rx\n")
    git("add", "-A", cwd=work)
    git("commit", "-q", "-m", "bytes", cwd=work)
    reviewed = dataclasses.replace(head, head_sha=git("rev-parse", "HEAD", cwd=work))
    git("push", "-q", url, "feature:refs/pull/7/head", cwd=work)
    launcher.prepare(reviewed, config, "t", remote_url=url)
    put(work, {"newer.txt": "jane@private.test\n"})
    git("commit", "-q", "-m", "newer", cwd=work)
    newer = dataclasses.replace(head, head_sha=git("rev-parse", "HEAD", cwd=work))
    git("push", "-q", url, "feature:refs/pull/7/head", cwd=work)
    launcher.prepare(newer, config, "t", remote_url=url)
    diff = launcher.reviewed_diff(config, reviewed)
    assert set(diff.hunks) == {"crm/__manifest__.py", "latin.txt"}
    assert diff.commentable("latin.txt", 1) and not diff.commentable("latin.txt", 2)
    assert "jane@private.test" not in diff.text
    assert "jane@private.test" in launcher.reviewed_diff(config, newer).text
    with pytest.raises(LaunchError, match="diff"):
        launcher.reviewed_diff(config, dataclasses.replace(reviewed, head_sha="f" * 40))
