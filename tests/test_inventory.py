"""The trusted inventory (story 2.3 D4, 2.7): the modules the PR changes and
the catch-up, from the code only."""

import os
import subprocess
from pathlib import Path

import pytest

from columba.controller import inventory

HEAD = "a" * 40


def write(root: Path, files: dict[str, str]) -> None:
    for name, text in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)


def git(*args, cwd):
    return subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


def plan():
    return {"head_sha": HEAD}


MANIFEST = {"__manifest__.py": "{'name': 'x'}\n"}


def module(name, files=None):
    return {f"{name}/{k}": v for k, v in {**MANIFEST, **(files or {})}.items()}


def test_changed_paths_from_git_diff_three_dots(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    git("init", "-q", "-b", "18.0", cwd=repo)
    write(repo, {**module("kept"), **module("gone"), "README": "x"})
    git("add", ".", cwd=repo)
    git("commit", "-q", "-m", "base", cwd=repo)
    base = git("rev-parse", "HEAD", cwd=repo)
    git("checkout", "-q", "-b", "pr", cwd=repo)
    write(repo, {"kept/models/a.py": "x = 1\n"})
    git("mv", "gone", "moved", cwd=repo)
    git("add", ".", cwd=repo)
    git("commit", "-q", "-m", "pr", cwd=repo)
    head = git("rev-parse", "HEAD", cwd=repo)
    # A later commit on the base is not part of the PR (three dots).
    git("checkout", "-q", "18.0", cwd=repo)
    write(repo, {"other/x.py": "y\n"})
    git("add", ".", cwd=repo)
    git("commit", "-q", "-m", "later", cwd=repo)
    env = {"PATH": os.environ["PATH"], "GIT_CONFIG_NOSYSTEM": "1"}
    changed = inventory.changed_paths(repo, base, head, env)
    assert sorted(changed) == [
        "gone/__manifest__.py",
        "kept/models/a.py",
        "moved/__manifest__.py",
    ]


def test_modules_added_changed_removed_nested_and_not_a_module(tmp_path):
    base, head = tmp_path / "base", tmp_path / "head"
    write(base, {**module("changed"), **module("removed"), "tools/x.py": "1"})
    write(
        head,
        {
            **module("changed", {"deep/nested/file.xml": "<x/>"}),
            **module("added"),
            "tools/x.py": "2",
            "top.txt": "x",
        },
    )
    changed = [
        "changed/deep/nested/file.xml",
        "added/__manifest__.py",
        "removed/__manifest__.py",
        "tools/x.py",
        "top.txt",
        "Bad-Name/__manifest__.py",
    ]
    inv = inventory.build(plan(), changed, base=base, head=head, stack=None)
    assert inv.upgrade == ["changed"]
    assert inv.install == ["added"]


def test_a_symlinked_module_is_not_a_module(tmp_path):
    base, head, elsewhere = tmp_path / "base", tmp_path / "head", tmp_path / "x"
    write(elsewhere, MANIFEST)
    head.mkdir()
    base.mkdir()
    (head / "linked").symlink_to(elsewhere)
    inv = inventory.build(
        plan(), ["linked/__manifest__.py"], base=base, head=head, stack=None
    )
    assert inv.upgrade == inv.install == []


# Story 2.7 D1, D2: the catch-up list


def versioned(name, version=None):
    text = "{'name': 'x'}\n" if version is None else f"{{'version': '{version}'}}\n"
    return {f"{name}/__manifest__.py": text}


@pytest.fixture
def tree(tmp_path):
    """A stack (Odoo's addons, base's and one parent repo's submodule) and
    the PR repo's base and head."""
    stack, base, head = tmp_path / "stack", tmp_path / "base", tmp_path / "head"
    write(stack / "odoo" / "addons", versioned("web", "18.0.1.0"))
    write(stack / "odoo" / "odoo" / "addons", versioned("base", "1.3"))
    sub = stack / "addons-compassion-switzerland" / "hr"
    write(sub, {**versioned("hr_switzerland", "18.0.1.2.0"), **versioned("hr_x")})
    write(sub, versioned("hr_older", "18.0.1.0.0"))
    # The PR repo as the stack holds it: a newer version than its base.
    site = stack / "addons-compassion-switzerland" / "site"
    write(site, {**versioned("site_a", "18.0.9.0"), **versioned("site_pr", "9.0")})
    write(base, {**versioned("site_a", "18.0.1.1"), **versioned("site_pr", "1.0")})
    write(base, versioned("site_off", "1.0"))
    write(head, {**versioned("site_a", "18.0.1.1"), **versioned("site_pr", "2.0")})
    write(head, {**versioned("site_off", "1.1"), **versioned("site_new")})
    return stack, base, head


def catch_up(tree, installed, changed=("site_pr/x.py",)):
    stack, base, head = tree
    inv = inventory.build(plan(), list(changed), base=base, head=head, stack=stack)
    inventory.catch_up(inv, installed, base=base, stack=stack, series="18.0")
    return inv


def test_catch_up_takes_the_installed_modules_behind_the_stack(tree):
    inv = catch_up(
        tree,
        {
            "web": "18.0.1.0",  # equal
            "base": "18.0.1.2",  # stack 1.3, prefixed with the series
            "hr_switzerland": "18.0.1.0.3",  # behind
            "hr_older": "18.0.1.0.1",  # ahead of the stack: never downgraded
            "hr_x": "18.0.0.9",  # no version in the manifest: 18.0.1.0
            "site_a": "18.0.1.0",  # the PR's repo, read at its base: 1.1
            "site_pr": "18.0.0.5",  # the PR's own module: upgraded by itself
        },
    )
    assert inv.catch_up == ["base", "hr_switzerland", "hr_x", "site_a"]
    assert inv.upgrade == ["site_pr"]
    assert inv.not_installed == inv.missing_in_stack == []


def test_the_base_version_of_the_prs_repo_not_the_stacks(tree):
    inv = catch_up(tree, {"site_a": "18.0.1.1", "site_pr": "18.0.1.0"})
    assert inv.catch_up == []  # the stack has 9.0, the base 1.1: up to date


def test_the_stacks_copy_of_the_prs_repo_is_never_read(tree):
    # site_gone is in the stack's pinned copy of the PR's repo, not in its
    # base: Odoo sees only the base (or the head), so it is missing.
    stack, base, head = tree
    site = stack / "addons-compassion-switzerland" / "site"
    write(site, versioned("site_gone", "18.0.5.0"))
    inv = inventory.build(plan(), ["site_pr/x.py"], base=base, head=head, stack=stack)
    installed = {"site_gone": "18.0.1.0", "site_pr": "18.0.1.0"}
    inventory.catch_up(
        inv, installed, base=base, stack=stack, series="18.0", pr_in_stack=(site,)
    )
    assert inv.missing_in_stack == ["site_gone"] and inv.catch_up == []


def test_installed_modules_missing_from_the_stack(tree):
    inv = catch_up(tree, {"site_pr": "18.0.1.0", "gone_module": "18.0.1.0"})
    assert inv.missing_in_stack == ["gone_module"]
    assert inv.catch_up == []


def test_a_module_production_has_not_installed(tree):
    changed = ("site_pr/x.py", "site_off/x.py", "site_new/__manifest__.py")
    inv = catch_up(tree, {"site_pr": "18.0.1.0"}, changed)
    assert inv.upgrade == ["site_pr"]
    assert inv.not_installed == ["site_off"]
    assert inv.install == ["site_new"]  # new in the PR: still installed
    assert "site_off" not in inv.catch_up


def test_an_unset_latest_version_is_behind(tree):
    assert catch_up(tree, {"hr_x": None, "site_pr": "1"}).catch_up == ["hr_x"]


@pytest.mark.parametrize(
    ("low", "high"),
    [
        ("18.0.1.0.3", "18.0.1.2.0"),
        ("18.0.1.9", "18.0.1.10"),
        ("18.0.2.0-rc1", "18.0.2.0"),
        ("", "18.0.1.0"),
    ],
)
def test_versions_compare_the_way_odoo_does(low, high):
    assert inventory.parse_version(low) < inventory.parse_version(high)


def test_trailing_zeros_do_not_count():
    assert inventory.parse_version("18.0.1.0") == inventory.parse_version("18.0.1")
