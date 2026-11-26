"""Story 2.8: phase B tests the PR merged into its base (D1-D3).

Git runs for real against a local bare repo; Docker is a fake.
"""

import dataclasses
import json
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from columba.controller import handover, launcher
from columba.controller.eligibility import PullHead
from columba.controller.launcher import LaunchError
from tests.test_handover import FakePg, deps, status
from tests.test_launcher import Clock, FakeDocker, FakeTokens, app, mounts  # noqa: F401

RUNS = handover.E2EStart(
    enabled=True, runs=True, dataset="fixture", template_age_days=1.0, template_oid=7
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
    # Phase A's trees are unchanged: the base, and the head.
    assert git("rev-parse", "HEAD", cwd=dirs.base) == head.base_sha
    assert git("rev-parse", "HEAD", cwd=dirs.head) == head.head_sha
    assert not (dirs.head / "theme/models.py").exists()
    assert not (dirs.base / "crm").exists()
    # The inventory's diff still works in the merged clone.
    assert git("diff", "--name-only", f"{head.base_sha}...{head.head_sha}", cwd=dirs.pr)
    assert json.loads(dirs.job.read_text())["e2e"] is True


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
    assert dirs.e2e.enabled and not dirs.e2e.runs
    assert dirs.e2e.not_applicable == "merge_conflict"
    assert dirs.e2e.template_oid is None
    assert not dirs.handover.exists() and not dirs.evidence.exists()
    assert "e2e" not in json.loads(dirs.job.read_text())
    # Phase A still gets its trees.
    assert git("rev-parse", "HEAD", cwd=dirs.head) == head.head_sha
    assert handover.e2e_json(dirs.e2e, base_ref="18.0", base_sha=head.base_sha) == {
        "enabled": True,
        "dataset": "fixture",
        "blocked": None,
        "not_applicable": "merge_conflict",
        "template_age_days": 1.0,
        "base_ref": "18.0",
        "base_sha": head.base_sha,
    }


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


def test_a_conflicting_pr_runs_its_code_review_and_records_the_outcome(
    tmp_path,
    config,
    app,  # noqa: F811
):
    url, head = make_remote(tmp_path, base=BASE, later=LATER, pr=CONFLICTING_PR)
    tokens = FakeTokens()
    docker = FakeDocker()
    sample = json.loads(
        (
            Path(launcher.__file__).parents[1] / "schemas/findings-sample.json"
        ).read_text()
    )

    def start(cid, log=None):
        out = Path(mounts(docker.args)["/review/out"][0])
        findings = {**sample, "head_sha": head.head_sha}
        docker.steps = [
            lambda: (out / "findings.json").write_text(json.dumps(findings))
        ]
        return FakeDocker.start(docker, cid, log)

    docker.start = start
    pg = FakePg([])
    result = launcher.launch(
        head,
        config,
        app=app,
        tokens=tokens,
        reader_token="reader",
        context7_key="c7",
        on_progress=lambda s: None,
        docker=docker,
        remote_url=url,
        clock=Clock(),
        sleep=lambda s: None,
        state=SimpleNamespace(db=None),
        e2e_deps=deps(pg, status()),
    )
    assert result.outcome == "ok" and not result.handed_over
    e2e = json.loads(result.frozen.files["e2e.json"].read_text())
    assert e2e == {
        "enabled": True,
        "dataset": "anonymized",
        "blocked": None,
        "not_applicable": "merge_conflict",
        "template_age_days": 3.2,
        "base_ref": "18.0",
        "base_sha": head.base_sha,
    }
    found = mounts(docker.args)
    assert "/review/pr" not in found and "/review/handover" not in found
    assert pg.created == []
    assert tokens.issued[0][2] == (config.review.timeout_minutes + 15) * 60
