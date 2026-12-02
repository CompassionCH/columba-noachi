"""The trusted inventory (story 2.3 D4): what phase B upgrades and runs.

Computed by the controller on the host, from the code only, before any
database exists: the modules the PR changes (to upgrade, or to install when
the base has no such module) and, for each tour the frozen plan names, the
test methods expected to run. Tour classes are read with `ast`, never
imported. Only the base, the read-only tree (`pr/`: the PR merged into its
base, story 2.8) and the stack are read: never `head/`, which the container
could change.

`expected.json` (written to `handover/` and `frozen/`; README, "2.3 -> 2.6"):

    {"schema_version": 1, "head_sha": "<40 hex>",
     "upgrade": ["website_crm_request"], "install": [],
     "tours": {"T1": {"test_contact_us": "expected",
                      "test_old": "skipped_in_base"},
               "T2": {}}}

Story 2.7 adds three lists, filled at the hand-over from what the clone
has installed (`catch_up`): `catch_up`, the installed modules the stack
(the base branch) has in a higher version, which phase B upgrades first;
`not_installed`, the PR's modules production has not installed (neither
upgraded nor installed); `missing_in_stack`, installed modules the stack
does not hold (reported only).

Every planned tour ID is a key of `tours`; `{}` means the class was not
found (the case `T2` alone, expected `missing`). A method is `expected`, or
`skipped_in_base` when the base skips it by decorator (it does not count
against the verdict). A module outside the PR's repo is read from the
stack, which follows the base branch: its skips count as the base's.

Version 2 (story 5.4 D4, README E5 contract C2) adds `tour_files`: for each
found tour, the file that defines its class and the JavaScript files of the
same module that register the tours its methods start, with where the class
was read (`base`, `pr` when only the head has it, or `stack`; a stack class
gives no paths):

    "tour_files": {"T1": {"file": "my_site/tests/test_flow.py",
                          "js_files": ["my_site/static/tests/tours/flow.js"],
                          "source": "base"}}
"""

from __future__ import annotations

import ast
import os
import re
import stat
import subprocess
from collections.abc import Iterable, Mapping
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
MAX_JS_FILES = 2000  # per module, read for tour registrations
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
    catch_up: list[str] = field(default_factory=list)
    not_installed: list[str] = field(default_factory=list)
    missing_in_stack: list[str] = field(default_factory=list)

    @property
    def has_modules(self) -> bool:
        return bool(self.upgrade or self.install)

    def to_json(self) -> dict[str, Any]:
        tours: dict[str, dict[str, str]] = {t["plan_id"]: {} for t in self.tours}
        for case in self.cases:
            if case["status"] != NOT_FOUND:
                tours[case["plan_id"]][case["method"]] = case["status"]
        tour_files = {
            t["plan_id"]: {
                "file": t.get("file"),
                "js_files": t.get("js_files", []),
                "source": "pr" if t["source"] == "head" else t["source"],
            }
            for t in self.tours
            if t["source"] is not None and tours.get(t["plan_id"])
        }
        return {
            "schema_version": 2,
            "head_sha": self.head_sha,
            "upgrade": self.upgrade,
            "install": self.install,
            "catch_up": self.catch_up,
            "not_installed": self.not_installed,
            "missing_in_stack": self.missing_in_stack,
            "tours": tours,
            "tour_files": tour_files,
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


def catch_up(
    inventory: Inventory,
    installed: Mapping[str, str | None],
    *,
    base: Path,
    stack: Path | None,
    series: str,
    pr_in_stack: tuple[Path, ...] = (),
) -> None:
    """Story 2.7 D1, D2: what the next deployment of the base branch would
    upgrade, from production's installed modules and their `latest_version`
    (`installed`) and the manifests of the stack, the PR's repo read at its
    base only (the PR's own change is not part of the catch-up; the stack's
    pinned copy of that repo, `pr_in_stack`, is not what Odoo sees)."""
    inventory.not_installed = [m for m in inventory.upgrade if m not in installed]
    inventory.upgrade = [m for m in inventory.upgrade if m in installed]
    pr_modules = {*inventory.upgrade, *inventory.install, *inventory.not_installed}
    where = _stack_modules(stack, skip=pr_in_stack) if stack is not None else {}
    for name in sorted(installed):
        if name in pr_modules or not MODULE.fullmatch(name):
            continue
        module_dir = base / name if _is_module(base / name) else where.get(name)
        if module_dir is None:
            inventory.missing_in_stack.append(name)
            continue
        version = manifest_version(module_dir, series)
        if version is not None and parse_version(version) > parse_version(
            installed[name] or ""
        ):
            inventory.catch_up.append(name)


def _stack_modules(stack: Path, skip: tuple[Path, ...] = ()) -> dict[str, Path]:
    """Every module of the stack by name, first found wins (the order of
    `_stack_module`)."""
    return modules_at(path for path in _e2e_addons_roots(stack) if path not in skip)


def _e2e_addons_roots(stack: Path) -> list[Path]:
    roots = [stack / "odoo" / "addons", stack / "odoo" / "odoo" / "addons"]
    try:
        parents = sorted(
            p
            for p in stack.iterdir()
            if p.name not in ("odoo", "compassion-nordic") and _is_dir(p)
        )
    except OSError:
        parents = []
    for parent in parents:
        try:
            roots += sorted(s for s in parent.iterdir() if _is_dir(s))
        except OSError:
            continue
    return roots


def modules_at(roots: Iterable[Path]) -> dict[str, Path]:
    """Module directories immediately under the given addons paths."""
    found: dict[str, Path] = {}
    for root in roots:
        if not _is_dir(root):
            continue
        try:
            children = sorted(root.iterdir())
        except OSError:
            continue
        for child in children:
            if (
                child.name not in found
                and MODULE.fullmatch(child.name)
                and _is_module(child)
            ):
                found[child.name] = child
    return found


def manifest_version(module_dir: Path, series: str) -> str | None:
    """The manifest's version as Odoo stores it (`adapt_version`: the
    series prefixed when absent, `1.0` by default); None if unreadable."""
    manifest = read_manifest(module_dir)
    if manifest is None:
        return None
    version = manifest.get("version", "1.0")
    if not isinstance(version, str):
        return None
    if version == series or not version.startswith(series + "."):
        version = f"{series}.{version}"
    return version


def read_manifest(module_dir: Path) -> dict | None:
    path = module_dir / "__manifest__.py"
    try:
        if not _is_file(path) or os.lstat(path).st_size > MAX_TEST_FILE_BYTES:
            return None
        manifest = ast.literal_eval(path.read_text(encoding="utf-8"))
    except (OSError, SyntaxError, ValueError, TypeError, RecursionError, MemoryError):
        return None
    return manifest if isinstance(manifest, dict) else None


_VERSION_PART = re.compile(r"(\d+ | [a-z]+ | \.| -)", re.VERBOSE)
_VERSION_REPLACE = {
    "pre": "c",
    "preview": "c",
    "-": "final-",
    "_": "final-",
    "rc": "c",
    "dev": "@",
    "saas": "",
    "~": "",
}


def parse_version(s: str) -> tuple[str, ...]:
    """`odoo.tools.parse_version`: a sortable key, `2.4.0` equal to `2.4`."""

    def pieces():
        for raw in _VERSION_PART.split((s or "0.1").lower()):
            part = _VERSION_REPLACE.get(raw, raw)
            if part and part != ".":
                yield part.zfill(8) if part[:1] in "0123456789" else "*" + part
        yield "*final"

    parts: list[str] = []
    for part in pieces():
        if part.startswith("*"):
            if part < "*final":
                while parts and parts[-1] == "*final-":
                    parts.pop()
            while parts and parts[-1] == "00000000":
                parts.pop()
        parts.append(part)
    return tuple(parts)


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
            info = _class_methods(root / module, cls)
            if info is not None:
                found = source, info
                # Story 5.4 D4: paths relative to the PR's repository.
                entry["file"] = info.file.relative_to(root).as_posix()
                entry["js_files"] = [
                    js.relative_to(root).as_posix()
                    for js in _tour_js(root / module, info.tours)
                ]
                break
    elif stack is not None:
        where = _stack_module(stack, module)
        if where is not None:
            info = _class_methods(where, cls)
            if info is not None:
                found = "stack", info
                entry["file"], entry["js_files"] = None, []
    if found is None:
        _not_found(inventory, plan_id)
        return
    source, info = found
    methods = info.methods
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
    candidates = (root / module for root in _e2e_addons_roots(stack))
    return next((c for c in candidates if _is_module(c)), None)


@dataclass(frozen=True)
class _ClassInfo:
    methods: dict[str, bool]  # test method -> skipped by decorator
    file: Path  # the file that defines the class
    tours: list[str]  # tour names its methods pass to start_tour (literals)


def _class_methods(module_dir: Path, cls: str) -> _ClassInfo | None:
    """The class's test methods (own and inherited from classes of the same
    module) -> skipped by decorator, its file and the tours it starts; None
    when the module has no such class."""
    files: dict[str, Path] = {}
    classes = _test_classes(module_dir / "tests", files)
    if cls not in classes:
        return None
    return _ClassInfo(
        _methods(cls, classes, set()), files[cls], _tour_names(cls, classes, set())
    )


def _tour_names(
    name: str, classes: dict[str, ast.ClassDef], seen: set[str]
) -> list[str]:
    """String literals passed as the tour name to `start_tour(` in the class
    and its bases of the same module: the second argument or `tour_name=`."""
    seen.add(name)
    found: list[str] = []
    for node in ast.walk(classes[name]):
        if not isinstance(node, ast.Call) or _name(node.func) != "start_tour":
            continue
        args = [
            *node.args[1:2],
            *(k.value for k in node.keywords if k.arg == "tour_name"),
        ]
        found += [
            a.value
            for a in args
            if isinstance(a, ast.Constant) and isinstance(a.value, str)
        ]
    for base in classes[name].bases:
        base_name = _name(base)
        if base_name in classes and base_name not in seen:
            found += _tour_names(base_name, classes, seen)
    return list(dict.fromkeys(found))


def _tour_js(module_dir: Path, names: list[str]) -> list[Path]:
    """The module's JavaScript files that register one of `names` in
    `web_tour.tours`, in path order."""
    # A PR may commit a link for the module or its static directory.
    if not names or not _is_dir(module_dir) or not _is_dir(module_dir / "static"):
        return []
    added = re.compile(
        r"\.add\(\s*(['\"`])(" + "|".join(re.escape(n) for n in names) + r")\1"
    )
    files: list[str] = []
    for top, dirs, found in os.walk(module_dir / "static", followlinks=False):
        dirs.sort()
        files += [os.path.join(top, n) for n in sorted(found) if n.endswith(".js")]
    registering = []
    for name in files[:MAX_JS_FILES]:
        path = Path(name)
        try:
            if not _is_file(path) or os.lstat(path).st_size > MAX_TEST_FILE_BYTES:
                continue
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        if "web_tour.tours" in text and added.search(text):
            registering.append(path)
    return registering


def _test_classes(
    tests: Path, where: dict[str, Path] | None = None
) -> dict[str, ast.ClassDef]:
    """Top-level classes of the module's tests by name; `where`, when given,
    gets the file that defines each."""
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
            if isinstance(node, ast.ClassDef) and node.name not in classes:
                classes[node.name] = node
                if where is not None:
                    where[node.name] = Path(path)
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
