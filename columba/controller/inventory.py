"""The trusted inventory (story 2.3 D4): what phase B upgrades and runs.

Computed by the controller on the host, from the code only, before any
database exists: the modules the PR changes (to upgrade, or to install when
the base has no such module) and, for each tour the frozen plan names, the
test methods expected to run. Tour classes are read with `ast`, never
imported. Only the base, the read-only head (`pr/`) and the stack are read:
never `head/`, which the container could change.

`expected.json` (written to `handover/` and `frozen/`; README, "2.3 -> 2.6"):

    {"schema_version": 1, "head_sha": "<40 hex>",
     "upgrade": ["website_crm_request"], "install": [],
     "tours": {"T1": {"test_contact_us": "expected",
                      "test_old": "skipped_in_base"},
               "T2": {}}}

Every planned tour ID is a key of `tours`; `{}` means the class was not
found (the case `T2` alone, expected `missing`). A method is `expected`, or
`skipped_in_base` when the base skips it by decorator (it does not count
against the verdict). A module outside the PR's repo is read from the
stack, which follows the base branch: its skips count as the base's.
"""

from __future__ import annotations

import ast
import os
import re
import stat
import subprocess
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

MODULE = re.compile(r"^[a-z0-9_]{1,80}$")
METHOD = re.compile(r"^test_[A-Za-z0-9_]{1,80}$")
SELECTOR = re.compile(
    r"^/([a-z0-9_]{1,80}):([A-Za-z_][A-Za-z0-9_]{0,80})(?:\.(test_[A-Za-z0-9_]{1,80}))?$"
)
MAX_TEST_FILE_BYTES = 1024 * 1024
MAX_TEST_FILES = 300  # per module
MAX_TOUR_CASES = 190  # cases.schema.json allows 200 cases, browser ones included
EXPECTED, SKIPPED_IN_BASE, NOT_FOUND = "expected", "skipped_in_base", "not_found"


class InventoryError(RuntimeError):
    pass


@dataclass
class Inventory:
    head_sha: str
    upgrade: list[str] = field(default_factory=list)
    install: list[str] = field(default_factory=list)
    tours: list[dict[str, Any]] = field(default_factory=list)
    cases: list[dict[str, Any]] = field(default_factory=list)

    @property
    def has_modules(self) -> bool:
        return bool(self.upgrade or self.install)

    def to_json(self) -> dict[str, Any]:
        tours: dict[str, dict[str, str]] = {t["plan_id"]: {} for t in self.tours}
        for case in self.cases:
            if case["status"] != NOT_FOUND:
                tours[case["plan_id"]][case["method"]] = case["status"]
        return {
            "schema_version": 1,
            "head_sha": self.head_sha,
            "upgrade": self.upgrade,
            "install": self.install,
            "tours": tours,
        }


def changed_paths(
    repo: Path, base_sha: str, head_sha: str, env: Mapping[str, str]
) -> list[str]:
    """Paths the PR changes, `git diff base...head`, renames as a delete and
    an add. No external diff or text conversion runs."""
    try:
        done = subprocess.run(
            [
                "git",
                "-C",
                str(repo),
                "diff",
                "--no-ext-diff",
                "--no-textconv",
                "--no-renames",
                "--name-only",
                "-z",
                f"{base_sha}...{head_sha}",
                "--",
            ],
            capture_output=True,
            timeout=300,
            env=dict(env),
            check=True,
        )
    except (OSError, subprocess.SubprocessError) as e:
        raise InventoryError("git diff failed") from e
    return [p for p in done.stdout.decode("utf-8", "surrogateescape").split("\0") if p]


def build(
    plan: Mapping[str, Any],
    changed: list[str],
    *,
    base: Path,
    head: Path,
    stack: Path | None,
    in_pr_repo: bool = True,
) -> Inventory:
    """The inventory for a frozen plan. `base` and `head` are checkouts of
    the PR's repo; `stack` the read-only Odoo stack."""
    inventory = Inventory(head_sha=str(plan.get("head_sha", "")))
    tops = sorted({p.split("/", 1)[0] for p in changed if "/" in p})
    for name in tops:
        if not MODULE.fullmatch(name) or not _is_module(head / name):
            continue  # not a module, or one the PR removes
        if _is_module(base / name):
            inventory.upgrade.append(name)
        else:
            inventory.install.append(name)
    for tour in plan.get("tours") or ():
        _plan_tour(inventory, tour, base=base, head=head, stack=stack)
    return inventory


def _plan_tour(
    inventory: Inventory,
    tour: Mapping[str, Any],
    *,
    base: Path,
    head: Path,
    stack: Path | None,
) -> None:
    plan_id, selector = str(tour["id"]), str(tour["test"])
    match = SELECTOR.fullmatch(selector)
    entry: dict[str, Any] = {
        "plan_id": plan_id,
        "test": selector,
        "module": None,
        "class": None,
        "method": None,
        "source": None,
    }
    inventory.tours.append(entry)
    if match is None:
        _not_found(inventory, plan_id)
        return
    module, cls, method = match.groups()
    entry.update(module=module, **{"class": cls}, method=method)
    found = None
    if _is_module(base / module) or _is_module(head / module):
        # The PR's repo: the base decides, a new class is read from the head.
        for source, root in (("base", base), ("head", head)):
            methods = _class_methods(root / module, cls)
            if methods is not None:
                found = source, methods
                break
    elif stack is not None:
        where = _stack_module(stack, module)
        if where is not None:
            methods = _class_methods(where, cls)
            if methods is not None:
                found = "stack", methods
    if found is None:
        _not_found(inventory, plan_id)
        return
    source, methods = found
    entry["source"] = source
    if method is not None:
        # Only the named method; one the class lacks will be reported missing.
        skipped = source != "head" and methods.get(method, False)
        methods = {method: skipped}
    elif not methods:
        _not_found(inventory, plan_id)
        return
    for name, skipped in methods.items():
        if len(inventory.cases) >= MAX_TOUR_CASES:
            break
        status = SKIPPED_IN_BASE if skipped and source != "head" else EXPECTED
        inventory.cases.append(
            {
                "id": f"{plan_id}.{name}",
                "plan_id": plan_id,
                "method": name,
                "status": status,
            }
        )


def _not_found(inventory: Inventory, plan_id: str) -> None:
    inventory.cases.append(
        {"id": plan_id, "plan_id": plan_id, "method": None, "status": NOT_FOUND}
    )


def _is_dir(path: Path) -> bool:
    try:
        return stat.S_ISDIR(os.lstat(path).st_mode)
    except OSError:
        return False


def _is_file(path: Path) -> bool:
    try:
        return stat.S_ISREG(os.lstat(path).st_mode)
    except OSError:
        return False


def _is_module(path: Path) -> bool:
    """A real directory (never a link: a PR may commit one) with a manifest."""
    return _is_dir(path) and _is_file(path / "__manifest__.py")


def _stack_module(stack: Path, module: str) -> Path | None:
    """Where the stack holds a module: Odoo's own addons, or one submodule of
    a parent addons repo (`<parent>/<submodule>/<module>`)."""
    candidates = [
        stack / "odoo" / "addons" / module,
        stack / "odoo" / "odoo" / "addons" / module,
    ]
    try:
        parents = sorted(p for p in stack.iterdir() if p.name != "odoo" and _is_dir(p))
    except OSError:
        parents = []
    for parent in parents:
        try:
            subs = sorted(s for s in parent.iterdir() if _is_dir(s))
        except OSError:
            continue
        candidates += [s / module for s in subs]
    return next((c for c in candidates if _is_module(c)), None)


def _class_methods(module_dir: Path, cls: str) -> dict[str, bool] | None:
    """The class's test methods (own and inherited from classes of the same
    module) -> skipped by decorator; None when the module has no such class."""
    classes = _test_classes(module_dir / "tests")
    if cls not in classes:
        return None
    return _methods(cls, classes, set())


def _test_classes(tests: Path) -> dict[str, ast.ClassDef]:
    classes: dict[str, ast.ClassDef] = {}
    if not _is_dir(tests):
        return classes
    files: list[str] = []
    for top, dirs, names in os.walk(tests, followlinks=False):
        dirs.sort()
        files += [os.path.join(top, n) for n in sorted(names) if n.endswith(".py")]
    for path in files[:MAX_TEST_FILES]:
        tree = _parse(Path(path))
        if tree is None:
            continue
        for node in tree.body:
            if isinstance(node, ast.ClassDef):
                classes.setdefault(node.name, node)
    return classes


def _parse(path: Path) -> ast.Module | None:
    if not _is_file(path):
        return None
    try:
        if os.lstat(path).st_size > MAX_TEST_FILE_BYTES:
            return None
        return ast.parse(path.read_bytes(), filename=path.name)
    except (OSError, SyntaxError, ValueError, RecursionError, MemoryError):
        return None


def _methods(
    name: str, classes: dict[str, ast.ClassDef], seen: set[str]
) -> dict[str, bool]:
    seen.add(name)
    node = classes[name]
    class_skipped = _skips(node.decorator_list)
    found: dict[str, bool] = {}
    for item in node.body:
        if isinstance(
            item, ast.FunctionDef | ast.AsyncFunctionDef
        ) and METHOD.fullmatch(item.name):
            found.setdefault(item.name, class_skipped or _skips(item.decorator_list))
    for base in node.bases:
        base_name = _name(base)
        if base_name in classes and base_name not in seen:
            for method, skipped in _methods(base_name, classes, seen).items():
                found.setdefault(method, skipped or class_skipped)
    return found


def _name(node: ast.expr) -> str | None:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return node.attr
    return None


def _skips(decorators: list[ast.expr]) -> bool:
    """`skip(...)`, `skipIf(True, ...)` or `skipUnless(False, ...)`, bare or
    through `unittest.`: only what is certain without running code."""
    for decorator in decorators:
        call = decorator if isinstance(decorator, ast.Call) else None
        name = _name(call.func if call else decorator)
        if name == "skip":
            return True
        if call is None or not call.args or not isinstance(call.args[0], ast.Constant):
            continue
        if name == "skipIf" and call.args[0].value is True:
            return True
        if name == "skipUnless" and call.args[0].value is False:
            return True
    return False
