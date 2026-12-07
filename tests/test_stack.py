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


# --- E7 contract C6: profiles and the companion layout -------------------------


@pytest.mark.parametrize(
    "name, pr_tree, companion_tree",
    [
        ("pr", "/review/pr", "/review/companions/paid-addons/merged"),
        ("pr-only", "/review/pr", "/review/companions/paid-addons/base"),
        ("companions-only", "/review/base", "/review/companions/paid-addons/merged"),
        ("base", "/review/base", "/review/companions/paid-addons/base"),
    ],
)
def test_each_profile_puts_the_pr_and_companion_trees_in_place(
    stack_cfg, name, pr_tree, companion_tree
):
    profile = stack.profile(name, "site", ["paid-addons"])
    entries = stack.addons_path(stack_cfg, profile).split(",")
    assert entries == [
        "/stack/odoo/addons",
        "/stack/addons-compassion-base/web",
        pr_tree,
        companion_tree,
        "/stack/addons-compassion-switzerland/hr",
        pr_tree,
    ]


def test_a_profile_without_companions_leaves_every_other_repo_at_its_pin(
    stack_cfg,
):
    entries = stack.addons_path(stack_cfg, stack.profile("base", "site")).split(",")
    assert entries.count("/review/base") == 2
    assert "/stack/addons-compassion-base/paid-addons" in entries


def test_the_pr_profile_matches_the_legacy_repo_argument(stack_cfg):
    assert stack.addons_path(stack_cfg, stack.profile("pr", "site")) == (
        stack.addons_path(stack_cfg, "site")
    )


def test_a_companion_outside_the_stack_is_refused(stack_cfg):
    # tools is never on the addons path: story 7.3 never passes it.
    profile = stack.profile("pr", "site", ["tools"])
    with pytest.raises(StackError, match="tools is not a submodule"):
        stack.addons_path(stack_cfg, profile)


@pytest.mark.parametrize(
    "call",
    [
        lambda: stack.profile("head", "site"),
        lambda: stack.profile("pr", "site", ["site"]),
        lambda: stack.companion_tree("..", "base"),
        lambda: stack.companion_tree("tools", "pr"),
        lambda: stack.companion_tree("a/b", "head"),
    ],
)
def test_unknown_profiles_and_trees_are_refused(call):
    with pytest.raises(ValueError):
        call()


def test_companion_layout():
    assert [stack.companion_tree("tools", t) for t in ("head", "base", "merged")] == [
        "/review/companions/tools/head",
        "/review/companions/tools/base",
        "/review/companions/tools/merged",
    ]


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


@pytest.fixture
def sync_stack(cfg, tmp_path, monkeypatch):
    state = tmp_path / "var"
    state.mkdir()
    cfg = replace(
        cfg, state_dir=state, e2e=replace(cfg.e2e, stack_dir=tmp_path / "stack")
    )
    upstream = tmp_path / "upstream"
    _repo(upstream)
    _git("symbolic-ref", "HEAD", f"refs/heads/{cfg.e2e.stack_branch}", cwd=upstream)
    pin = _commit(upstream)
    head = _commit(upstream)
    real_run_git = stack._run_git

    def use_local_git(*, reject_pin=False):
        git_calls = []

        def run_git(env):
            git = real_run_git(env)

            def local_git(args):
                git_calls.append(args)
                if reject_pin and args[2:3] == ["fetch"] and args[-1] == pin:
                    raise StackError("git fetch failed")
                return git(
                    [
                        upstream.as_uri()
                        if arg.startswith("https://github.com/")
                        else arg
                        for arg in args
                    ]
                )

            return local_git

        monkeypatch.setattr(stack, "_run_git", run_git)
        return cfg, pin, head, git_calls

    return use_local_git


def test_sync_fetches_the_odoo_pin_and_checks_it_out_detached(sync_stack):
    cfg, pin, head, git_calls = sync_stack()
    (cfg.state_dir / "stack-pins.yaml").write_text(f"odoo: {pin}\n")
    root = cfg.e2e.stack_dir

    stack.sync(cfg, FakeApp())

    assert stack.revisions(cfg) == {
        "odoo": pin,
        stack.NORDIC: head,
        **dict.fromkeys(stack.PARENTS, head),
    }
    assert json.loads((root / stack.REVISIONS).read_text())["odoo_source"] == "pinned"
    assert _git("rev-parse", "HEAD", cwd=root / "odoo") == pin
    assert _git("rev-parse", "--abbrev-ref", "HEAD", cwd=root / "odoo") == "HEAD"
    assert [
        "-C",
        str(root / "odoo"),
        "fetch",
        "--quiet",
        "--no-tags",
        "--depth",
        "1",
        "origin",
        pin,
    ] in git_calls


@pytest.mark.parametrize("existing_checkout", [False, True])
def test_sync_fetches_the_branch_when_the_odoo_sha_fetch_is_refused(
    sync_stack, existing_checkout
):
    cfg, pin, head, git_calls = sync_stack(reject_pin=True)
    app = FakeApp()
    revisions_path = cfg.e2e.stack_dir / stack.REVISIONS
    if existing_checkout:
        stack.sync(cfg, app)
        assert stack.revisions(cfg)["odoo"] == head
        assert json.loads(revisions_path.read_text())["odoo_source"] == "branch"

    pins = cfg.state_dir / "stack-pins.yaml"
    pins.write_text(f"odoo: {pin.upper()}\n")
    stack.sync(cfg, app)
    assert stack.revisions(cfg)["odoo"] == pin
    assert json.loads(revisions_path.read_text())["odoo_source"] == "pinned"
    odoo_fetches = [
        args[3:]
        for args in git_calls
        if args[:3] == ["-C", str(cfg.e2e.stack_dir / "odoo"), "fetch"]
    ]
    direct, fallback = odoo_fetches
    assert direct[-1] == pin
    assert fallback[-1] == f"refs/heads/{cfg.e2e.stack_branch}"
    assert ("--unshallow" in fallback) == existing_checkout

    pins.unlink()
    stack.sync(cfg, app)
    assert stack.revisions(cfg)["odoo"] == head
    assert json.loads(revisions_path.read_text())["odoo_source"] == "branch"


@pytest.mark.parametrize(
    ("contents", "error"),
    [
        ("odoo: deadbeef\n", "stack-pins.yaml requires a full 40-character"),
        (f"odoo: {'z' * 40}\n", "stack-pins.yaml requires a full 40-character"),
        ("other: no-odoo-pin\n", "stack-pins.yaml requires a full 40-character"),
        ("odoo: [\n", "cannot read stack-pins.yaml"),
    ],
)
def test_sync_rejects_an_invalid_pins_file_before_changing_the_stack(
    stack_cfg, tmp_path, contents, error
):
    state = tmp_path / "var"
    state.mkdir()
    cfg = replace(stack_cfg, state_dir=state)
    (state / "stack-pins.yaml").write_text(contents)
    revisions = cfg.e2e.stack_dir / "revisions.json"
    revisions.write_text('{"odoo": "old"}')
    app = FakeApp()

    with pytest.raises(StackError, match=error):
        stack.sync(cfg, app)

    assert stack.revisions(cfg) == {"odoo": "old"}
    assert app.minted == []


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
