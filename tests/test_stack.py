from __future__ import annotations

import json
import subprocess
from dataclasses import replace
from pathlib import Path

import pytest

from columba.controller import stack
from columba.controller.stack import StackError

BASE_MODULES = """\
[submodule "web"]
\tpath = web
\turl = https://github.com/OCA/web
[submodule "compassion-website"]
\tpath = compassion-website
\turl = https://github.com/acme/site.git
[submodule "paid-addons"]
\tpath = paid-addons
\turl = git@github.com:acme/paid-addons.git
"""
SWISS_MODULES = """\
[submodule "hr"]
\tpath = hr
\turl = git@github.com:OCA/hr.git
[submodule "site-copy"]
\tpath = nested/site
\turl = ../site
"""


@pytest.fixture
def stack_cfg(cfg, tmp_path):
    root = tmp_path / "stack"
    for parent, text in zip(stack.PARENTS, (BASE_MODULES, SWISS_MODULES), strict=True):
        (root / parent).mkdir(parents=True)
        (root / parent / ".gitmodules").write_text(text)
    return replace(cfg, e2e=replace(cfg.e2e, stack_dir=root))


def test_addons_path_lists_odoo_then_every_submodule_in_order(stack_cfg):
    assert stack.addons_path(stack_cfg, "").split(",") == [
        "/stack/odoo/addons",
        "/stack/addons-compassion-base/web",
        "/stack/addons-compassion-base/compassion-website",
        "/stack/addons-compassion-base/paid-addons",
        "/stack/addons-compassion-switzerland/hr",
        "/stack/addons-compassion-switzerland/nested/site",
    ]


def test_addons_path_replaces_the_pr_repo_https_and_relative(stack_cfg):
    # org "acme" (conftest): "site" is pinned over HTTPS in one parent and
    # relative to the parent in the other; both become the PR's head.
    entries = stack.addons_path(stack_cfg, "site").split(",")
    assert entries.count("/review/pr") == 2
    assert "/stack/addons-compassion-base/compassion-website" not in entries
    assert "/stack/addons-compassion-base/web" in entries


def test_addons_path_replaces_an_ssh_remote(stack_cfg):
    entries = stack.addons_path(stack_cfg, "paid-addons").split(",")
    assert entries[3] == "/review/pr"
    assert "/stack/addons-compassion-base/paid-addons" not in entries


def test_addons_path_never_matches_another_owner(stack_cfg):
    # OCA/hr and OCA/web are not the org's repos.
    with pytest.raises(StackError, match="not a submodule"):
        stack.addons_path(stack_cfg, "hr")


def test_pr_in_stack_names_every_pinned_copy_of_the_prs_repo(stack_cfg):
    root = stack_cfg.e2e.stack_dir.resolve()
    assert stack.pr_in_stack(stack_cfg, "site") == (
        root / "addons-compassion-base" / "compassion-website",
        root / "addons-compassion-switzerland" / "nested" / "site",
    )
    assert stack.pr_in_stack(stack_cfg, "hr") == ()


def test_addons_path_needs_a_synced_stack(cfg, tmp_path):
    cfg = replace(cfg, e2e=replace(cfg.e2e, stack_dir=tmp_path / "none"))
    with pytest.raises(StackError, match="stack sync"):
        stack.addons_path(cfg, "")


def _git(*args: str, cwd: Path) -> str:
    return subprocess.run(
        ["git", *args], cwd=cwd, check=True, capture_output=True, text=True
    ).stdout.strip()


def _repo(path: Path) -> None:
    path.mkdir(parents=True)
    _git("init", "--quiet", cwd=path)
    _git("config", "user.email", "t@example.com", cwd=path)
    _git("config", "user.name", "t", cwd=path)


def _commit(path: Path) -> str:
    _git("commit", "--quiet", "--allow-empty", "-m", "c", cwd=path)
    return _git("rev-parse", "HEAD", cwd=path)


def test_read_revisions_records_trees_and_pinned_submodules(tmp_path):
    root = tmp_path / "stack"
    _repo(root / "odoo")
    odoo_sha = _commit(root / "odoo")
    _repo(root / stack.NORDIC)
    nordic_sha = _commit(root / stack.NORDIC)
    pins = {}
    for parent in stack.PARENTS:
        _repo(root / parent)
        sub = f"{parent[-4:]}-sub"
        pins[f"{parent}/{sub}"] = sha = "ab" * 20
        _git(
            "update-index",
            "--add",
            "--cacheinfo",
            f"160000,{sha},{sub}",
            cwd=root / parent,
        )
        (root / parent / "README").write_text("x")
        _git("add", "README", cwd=root / parent)
        pins[parent] = _commit(root / parent)

    def git(args):
        return subprocess.run(
            ["git", *args], check=True, capture_output=True, text=True
        ).stdout.strip()

    assert stack.read_revisions(root, git) == {
        "odoo": odoo_sha,
        stack.NORDIC: nordic_sha,
        **pins,
    }


def test_revisions_reads_the_recorded_file(cfg, tmp_path):
    cfg = replace(cfg, e2e=replace(cfg.e2e, stack_dir=tmp_path))
    (tmp_path / "revisions.json").write_text(json.dumps({"odoo": "a" * 40}))
    assert stack.revisions(cfg) == {"odoo": "a" * 40}
    (tmp_path / "revisions.json").write_text("[1]")
    with pytest.raises(StackError):
        stack.revisions(cfg)


def test_auth_env_sends_the_token_to_the_org_only_and_not_in_argv():
    env = stack._auth_env({"GIT_CONFIG_COUNT": "0"}, "acme", "ghs_secret")
    entries = dict(stack._config_entries(env))
    header = entries.pop("http.https://github.com/acme/.extraHeader")
    assert header.startswith("Authorization: Basic ")
    assert "ghs_secret" not in header  # base64, as git sends it
    assert entries == {
        "credential.helper": "",
        "url.https://github.com/.insteadOf": "git@github.com:",
    }


class FakeApp:
    def __init__(self):
        self.minted: list[dict] = []
        self.revoked: list[str] = []

    def mint(self, scope):
        self.minted.append(scope)
        return "ghs_token"

    def revoke(self, token):
        self.revoked.append(token)


def test_sync_revokes_its_token_when_git_fails(cfg, tmp_path, monkeypatch):
    cfg = replace(
        cfg,
        e2e=replace(cfg.e2e, stack_dir=tmp_path / "stack"),
        state_dir=tmp_path / "var",
    )
    calls = []

    def run_git(env):
        assert "ghs_token" not in " ".join(env.values())  # base64 only

        def git(args):
            calls.append(args)
            assert not any("ghs_token" in a for a in args)
            raise StackError("git clone failed")

        return git

    monkeypatch.setattr(stack, "_run_git", run_git)
    (tmp_path / "stack").mkdir()
    (tmp_path / "stack" / "revisions.json").write_text('{"odoo": "old"}')
    app = FakeApp()
    with pytest.raises(StackError):
        stack.sync(cfg, app, on_step=lambda _: None)
    assert app.revoked == ["ghs_token"]
    # a failed sync leaves no revisions: revisions() then raises
    with pytest.raises(StackError):
        stack.revisions(cfg)
    scope = app.minted[0]
    assert scope["permissions"] == {"contents": "read", "metadata": "read"}
    assert calls[0][:2] == ["clone", "--quiet"]
    assert "https://github.com/odoo/odoo.git" in calls[0]
