"""The trusted inventory (story 2.3 D4): modules and expected tour methods,
from the code only."""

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


def plan(*tours, browser=()):
    return {
        "schema_version": 1,
        "head_sha": HEAD,
        "tours": [
            {"id": f"T{i}", "test": t, "why": "x"} for i, t in enumerate(tours, 1)
        ],
        "browser": list(browser),
        "not_tested": [],
    }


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
    assert inv.has_modules


def test_a_symlinked_module_is_not_a_module(tmp_path):
    base, head, elsewhere = tmp_path / "base", tmp_path / "head", tmp_path / "x"
    write(elsewhere, MANIFEST)
    head.mkdir()
    base.mkdir()
    (head / "linked").symlink_to(elsewhere)
    inv = inventory.build(
        plan(), ["linked/__manifest__.py"], base=base, head=head, stack=None
    )
    assert not inv.has_modules


TOUR = """
import unittest
from odoo.tests import HttpCase, tagged


class Common(HttpCase):
    def test_inherited(self):
        pass

    def helper(self):
        pass


@tagged("post_install", "-at_install")
class TestFlow(Common):
    def test_one(self):
        self.start_tour("/", "one")

    @unittest.skip("flaky")
    def test_skipped(self):
        pass

    @unittest.skipIf(True, "never")
    def test_skip_if(self):
        pass

    @unittest.skipIf(SOME_FLAG, "maybe")
    def test_maybe(self):
        pass


@unittest.skip("whole class")
class TestOff(HttpCase):
    def test_a(self):
        pass
"""


def cases(inv):
    return {c["id"]: c["status"] for c in inv.cases}


def test_tour_class_in_the_base_with_inherited_and_skipped_methods(tmp_path):
    base, head = tmp_path / "base", tmp_path / "head"
    write(base, module("web_x", {"tests/test_tour.py": TOUR}))
    # The PR un-skips a method: the base still decides.
    write(
        head,
        module(
            "web_x", {"tests/test_tour.py": TOUR.replace('@unittest.skip("flaky")', "")}
        ),
    )
    inv = inventory.build(
        plan("/web_x:TestFlow", "/web_x:TestOff"),
        [],
        base=base,
        head=head,
        stack=None,
    )
    assert cases(inv) == {
        "T1.test_one": "expected",
        "T1.test_skipped": "skipped_in_base",
        "T1.test_skip_if": "skipped_in_base",
        "T1.test_maybe": "expected",
        "T1.test_inherited": "expected",
        "T2.test_a": "skipped_in_base",
    }
    assert inv.tours[0] == {
        "plan_id": "T1",
        "test": "/web_x:TestFlow",
        "module": "web_x",
        "class": "TestFlow",
        "method": None,
        "source": "base",
        "file": "web_x/tests/test_tour.py",
        "js_files": [],
    }


def test_one_named_method(tmp_path):
    base, head = tmp_path / "base", tmp_path / "head"
    write(base, module("web_x", {"tests/test_tour.py": TOUR}))
    write(head, module("web_x", {"tests/test_tour.py": TOUR}))
    inv = inventory.build(
        plan("/web_x:TestFlow.test_skipped", "/web_x:TestFlow.test_new"),
        [],
        base=base,
        head=head,
        stack=None,
    )
    assert cases(inv) == {
        "T1.test_skipped": "skipped_in_base",
        "T2.test_new": "expected",  # not in the class: the run reports it missing
    }


def test_a_new_tour_class_is_read_from_the_head(tmp_path):
    base, head = tmp_path / "base", tmp_path / "head"
    write(base, module("web_x"))
    new = "class TestNew(HttpCase):\n    @skip('x')\n    def test_new(self): pass\n"
    write(head, module("web_x", {"tests/sub/test_new.py": new}))
    inv = inventory.build(plan("/web_x:TestNew"), [], base=base, head=head, stack=None)
    # A skip only the head adds is not a skip in the base.
    assert cases(inv) == {"T1.test_new": "expected"}
    assert inv.tours[0]["source"] == "head"


def test_a_module_outside_the_pr_repo_is_read_from_the_stack(tmp_path):
    base, head, stack = tmp_path / "base", tmp_path / "head", tmp_path / "stack"
    base.mkdir()
    head.mkdir()
    write(
        stack / "addons-compassion-switzerland" / "website-compassion",
        module("my_compassion", {"tests/test_contact.py": TOUR}),
    )
    write(stack / "odoo" / "addons", module("web", {"tests/test_js.py": TOUR}))
    inv = inventory.build(
        plan("/my_compassion:TestOff", "/web:TestOff"),
        [],
        base=base,
        head=head,
        stack=stack,
    )
    assert cases(inv) == {
        "T1.test_a": "skipped_in_base",
        "T2.test_a": "skipped_in_base",
    }
    assert [t["source"] for t in inv.tours] == ["stack", "stack"]


def test_class_not_found_is_the_plan_case_alone(tmp_path):
    base, head = tmp_path / "base", tmp_path / "head"
    write(base, module("web_x", {"tests/test_tour.py": TOUR, "tests/bad.py": "def ("}))
    write(head, module("web_x"))
    inv = inventory.build(
        plan("/web_x:TestMissing", "/nowhere:TestFlow"),
        [],
        base=base,
        head=head,
        stack=tmp_path / "no-stack",
    )
    assert cases(inv) == {"T1": "not_found", "T2": "not_found"}
    assert inv.cases[0] == {
        "id": "T1",
        "plan_id": "T1",
        "method": None,
        "status": "not_found",
    }
    assert inv.tours[1]["source"] is None


def test_expected_json_has_the_readme_shape(tmp_path):
    base, head = tmp_path / "base", tmp_path / "head"
    write(base, module("web_x", {"tests/test_tour.py": TOUR}))
    write(head, module("web_x", {"tests/test_tour.py": TOUR}))
    inv = inventory.build(
        plan("/web_x:TestOff", "/web_x:TestMissing"),
        ["web_x/models.py"],
        base=base,
        head=head,
        stack=None,
    )
    assert inv.to_json() == {
        "schema_version": 2,
        "head_sha": HEAD,
        "upgrade": ["web_x"],
        "install": [],
        "catch_up": [],
        "not_installed": [],
        "missing_in_stack": [],
        "tours": {"T1": {"test_a": "skipped_in_base"}, "T2": {}},
        "tour_files": {
            "T1": {"file": "web_x/tests/test_tour.py", "js_files": [], "source": "base"}
        },
    }


def test_expected_json_with_nothing_planned(tmp_path):
    inv = inventory.build(plan(), [], base=tmp_path, head=tmp_path, stack=None)
    assert inv.to_json() == {
        "schema_version": 2,
        "head_sha": HEAD,
        "upgrade": [],
        "install": [],
        "catch_up": [],
        "not_installed": [],
        "missing_in_stack": [],
        "tours": {},
        "tour_files": {},
    }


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
    assert inv.to_json()["not_installed"] == ["site_off"]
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


# Story 5.4 D4: each tour's files

TOUR_TEST = """
from odoo.tests import HttpCase


class Common(HttpCase):
    def _go(self):
        self.start_tour("/", tour_name="shared_steps", login="admin")


class TestFlow(Common):
    def test_flow(self):
        self.start_tour("/shop", "flow", login="admin")
        self.start_tour("/", name)  # not a literal: ignored

    def test_unregistered(self):
        self.start_tour("/", "nobody_registers_me")
"""

FLOW_JS = """
import {registry} from "@web/core/registry";
registry
    .category("web_tour.tours")
    .add("flow", {steps: () => []});
"""
SHARED_JS = "registry.category('web_tour.tours').add(`shared_steps`, {});\n"
OTHER_JS = 'registry.category("web_tour.tours").add("flow_other", {});\n'
NOT_A_TOUR = 'registry.category("actions").add("flow", {});\n'


def test_tour_files_per_source_with_the_js_that_registers_its_tours(tmp_path):
    base, head, stack = tmp_path / "base", tmp_path / "head", tmp_path / "stack"
    in_base = module(
        "web_x",
        {
            "tests/test_flow.py": TOUR_TEST,
            "static/tests/tours/flow.js": FLOW_JS,
            "static/src/js/tours/shared.js": SHARED_JS,
            "static/tests/tours/other.js": OTHER_JS,
            "static/src/js/action.js": NOT_A_TOUR,
        },
    )
    write(base, in_base)
    new_test = TOUR_TEST.replace("TestFlow", "TestNew")
    write(head, {**in_base, "web_x/tests/test_new.py": new_test})
    write(
        stack,
        {
            f"odoo/addons/{k}": v
            for k, v in module("web_y", {"tests/test_flow.py": TOUR_TEST}).items()
        },
    )
    inv = inventory.build(
        plan("/web_x:TestFlow", "/web_x:TestNew.test_flow", "/web_y:TestFlow", "/x:N"),
        [],
        base=base,
        head=head,
        stack=stack,
    )
    assert inv.to_json()["tour_files"] == {
        "T1": {
            "file": "web_x/tests/test_flow.py",
            "js_files": [
                "web_x/static/src/js/tours/shared.js",
                "web_x/static/tests/tours/flow.js",
            ],
            "source": "base",
        },
        "T2": {
            "file": "web_x/tests/test_new.py",
            "js_files": [
                "web_x/static/src/js/tours/shared.js",
                "web_x/static/tests/tours/flow.js",
            ],
            "source": "pr",
        },
        "T3": {"file": None, "js_files": [], "source": "stack"},
    }


def test_a_tour_no_js_file_registers_gives_no_js_file(tmp_path):
    test = (
        "class TestOnly(HttpCase):\n"
        "    def test_a(self):\n"
        '        self.start_tour("/", "ghost")\n'
    )
    write(tmp_path, module("web_x", {"tests/test_a.py": test, "static/a.js": FLOW_JS}))
    inv = inventory.build(
        plan("/web_x:TestOnly"), [], base=tmp_path, head=tmp_path, stack=None
    )
    assert inv.to_json()["tour_files"] == {
        "T1": {"file": "web_x/tests/test_a.py", "js_files": [], "source": "base"}
    }


def test_a_linked_static_directory_is_not_read(tmp_path):
    outside = tmp_path / "outside"
    write(outside, {"tours/flow.js": FLOW_JS})
    test = (
        "class TestOnly(HttpCase):\n"
        "    def test_a(self):\n"
        '        self.start_tour("/", "flow")\n'
    )
    root = tmp_path / "repo"
    write(root, module("web_x", {"tests/test_a.py": test}))
    (root / "web_x" / "static").symlink_to(outside)
    inv = inventory.build(plan("/web_x:TestOnly"), [], base=root, head=root, stack=None)
    assert inv.to_json()["tour_files"]["T1"]["js_files"] == []
