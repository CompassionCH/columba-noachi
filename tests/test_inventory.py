"""The trusted inventory (story 2.3 D4): modules and expected tour methods,
from the code only."""

import os
import subprocess
from pathlib import Path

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
        "schema_version": 1,
        "head_sha": HEAD,
        "upgrade": ["web_x"],
        "install": [],
        "tours": {"T1": {"test_a": "skipped_in_base"}, "T2": {}},
    }


def test_expected_json_with_nothing_planned(tmp_path):
    inv = inventory.build(plan(), [], base=tmp_path, head=tmp_path, stack=None)
    assert inv.to_json() == {
        "schema_version": 1,
        "head_sha": HEAD,
        "upgrade": [],
        "install": [],
        "tours": {},
    }
