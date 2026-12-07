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


# --- story 7.2: copy state, the schema probe's columns, rehearsal -------------

# What a stored field becomes in PostgreSQL (information_schema's data_type),
# Odoo 18. A translated Char/Text/Html and a company-dependent field are
# jsonb; a Binary or Image is an attachment unless `attachment=False`.
_COLUMN_TYPES = {
    "Char": "character varying",
    "Selection": "character varying",
    "Reference": "character varying",
    "Text": "text",
    "Html": "text",
    "Integer": "integer",
    "Many2one": "integer",
    "Many2oneReference": "integer",
    "Monetary": "numeric",
    "Boolean": "boolean",
    "Date": "date",
    "Datetime": "timestamp without time zone",
    "Json": "jsonb",
    "Properties": "jsonb",
    "PropertiesDefinition": "jsonb",
    "Binary": "bytea",
    "Image": "bytea",
}
_NO_COLUMN = ("One2many", "Many2many")
_TRANSLATABLE = ("Char", "Text", "Html")
PROBE_WHY = ("added", "retyped", "company_dependent", "migration")
REHEARSAL_REASONS = ("migrations", "field_type", "company_dependent", "init_hook")
MAX_PROBE_COLUMNS = 200
_IDENT = re.compile(r"^[a-z0-9_]{1,100}$")
_MODEL = re.compile(r"^[a-z0-9_.]{1,100}$")


@dataclass(frozen=True)
class FieldInfo:
    """A field as one class body declares it, read with `ast`."""

    model: str
    table: str
    kind: str  # fields.<kind>
    stored: bool
    column_type: str | None  # the PostgreSQL type, None when unknown
    company_dependent: bool


@dataclass(frozen=True)
class ProbeColumn:
    """One column of env.json `probe_columns` (C3), with the shapes the
    copy-state probe expects at the base and at the PR (not in env.json)."""

    module: str
    model: str
    field: str
    table: str
    column: str
    why: str  # PROBE_WHY
    base_type: str | None = None  # None: absent at the base (or unknown)
    pr_type: str | None = None

    def to_json(self) -> dict[str, str]:
        return {
            "module": self.module,
            "model": self.model,
            "field": self.field,
            "table": self.table,
            "column": self.column,
            "why": self.why,
        }


def changed_modules(changed: Iterable[str], tree: Path) -> list[str]:
    """The module directories of `tree` that the changed paths touch."""
    tops = sorted({p.split("/", 1)[0] for p in changed if "/" in p})
    return [m for m in tops if MODULE.fullmatch(m) and _is_module(tree / m)]


def _const(node: ast.expr | None) -> Any:
    return node.value if isinstance(node, ast.Constant) else None


def _class_fields(cls: ast.ClassDef) -> list[tuple[str, FieldInfo]]:
    """The fields one model class declares, with its model and table."""
    name = inherit = table = None
    assigns: list[tuple[str, ast.Call]] = []
    for node in cls.body:
        if not isinstance(node, ast.Assign) or len(node.targets) != 1:
            continue
        target = node.targets[0]
        if not isinstance(target, ast.Name):
            continue
        if target.id == "_name":
            name = _const(node.value)
        elif target.id == "_inherit":
            value = node.value
            if isinstance(value, ast.List | ast.Tuple) and len(value.elts) == 1:
                value = value.elts[0]
            inherit = _const(value)
        elif target.id == "_table":
            table = _const(node.value)
        elif (
            isinstance(node.value, ast.Call)
            and isinstance(node.value.func, ast.Attribute)
            and isinstance(node.value.func.value, ast.Name)
            and node.value.func.value.id == "fields"
        ):
            assigns.append((target.id, node.value))
    model = name if isinstance(name, str) else inherit
    if not isinstance(model, str) or not _MODEL.fullmatch(model):
        return []
    if not isinstance(table, str) or not _IDENT.fullmatch(table):
        table = model.replace(".", "_")
    found = []
    for field_name, call in assigns:
        if not _IDENT.fullmatch(field_name):
            continue
        kind = call.func.attr  # type: ignore[union-attr]
        kw = {k.arg: k.value for k in call.keywords if k.arg is not None}
        store = _const(kw.get("store"))
        computed = "compute" in kw or "related" in kw
        attachment = _const(kw.get("attachment"))
        cd = _const(kw.get("company_dependent")) is True
        stored = (
            kind not in _NO_COLUMN
            and (store is True or (not computed and store is not False) or cd)
            and not (kind in ("Binary", "Image") and attachment is not False)
        )
        column_type = _COLUMN_TYPES.get(kind)
        if kind == "Float":
            column_type = "numeric" if "digits" in kw else "double precision"
        translate = kw.get("translate")
        if (
            kind in _TRANSLATABLE
            and translate is not None
            and _const(translate) is not False
        ):
            column_type = "jsonb"
        if cd:
            column_type = "jsonb"
        found.append(
            (field_name, FieldInfo(model, table, kind, stored, column_type, cd))
        )
    return found


def model_fields(
    tree: Path, paths: Iterable[str]
) -> dict[tuple[str, str, str], FieldInfo]:
    """(module, model, field) -> FieldInfo over the Python files `paths`
    of `tree` (outside tests/ and migrations/)."""
    found: dict[tuple[str, str, str], FieldInfo] = {}
    for path in paths:
        parts = path.split("/")
        if (
            len(parts) < 2
            or not path.endswith(".py")
            or not MODULE.fullmatch(parts[0])
            or "tests" in parts[1:-1]
            or "migrations" in parts[1:-1]
        ):
            continue
        tree_module = _parse(tree / path)
        if tree_module is None:
            continue
        for node in ast.walk(tree_module):
            if isinstance(node, ast.ClassDef):
                for field_name, info in _class_fields(node):
                    found[(parts[0], info.model, field_name)] = info
    return found


def field_columns(changed: Iterable[str], base: Path, head: Path) -> list[ProbeColumn]:
    """D4b: the stored fields the change adds, retypes or makes
    company-dependent, read from the changed Python files at the base and
    at the head."""
    changed = list(changed)
    before = model_fields(base, changed)
    after = model_fields(head, changed)
    columns = []
    for (module, model, name), info in sorted(after.items()):
        if not info.stored:
            continue
        old = before.get((module, model, name))
        if old is None or not old.stored:
            why = "added"
        elif info.company_dependent and not old.company_dependent:
            why = "company_dependent"
        elif info.kind != old.kind or info.column_type != old.column_type:
            why = "retyped"
        else:
            continue
        columns.append(
            ProbeColumn(
                module,
                model,
                name,
                info.table,
                name,
                why,
                base_type=old.column_type if old is not None and old.stored else None,
                pr_type=info.column_type,
            )
        )
    return columns


_SQL_ALTER = re.compile(
    r"ALTER\s+TABLE\s+(?:ONLY\s+)?(?:IF\s+EXISTS\s+)?\"?(\w+)\"?\s+"
    r"(?:ADD|ALTER|DROP|RENAME)\s+(?:COLUMN\s+)?(?:IF\s+(?:NOT\s+)?EXISTS\s+)?\"?(\w+)\"?",
    re.IGNORECASE,
)
_SQL_UPDATE = re.compile(
    r"UPDATE\s+\"?(\w+)\"?\s+(?:AS\s+)?(?:\w+\s+)?SET\s+\"?(\w+)\"?\s*=", re.IGNORECASE
)
_COLUMN_EXISTS = re.compile(
    r"column_exists\(\s*[\w.]+\s*,\s*['\"](\w+)['\"]\s*,\s*['\"](\w+)['\"]"
)
_TABLE_TUPLES = re.compile(
    r"(?:rename_columns|copy_columns)\(\s*[\w.]+\s*,\s*\{(.*?)\}\s*\)", re.DOTALL
)
_TABLE_ENTRY = re.compile(r"['\"](\w+)['\"]\s*:\s*\[(.*?)\]", re.DOTALL)
_PAIR = re.compile(r"\(\s*['\"](\w+)['\"]\s*,\s*(?:['\"](\w+)['\"]|None)")
_ADD_FIELDS = re.compile(r"add_fields\(\s*[\w.]+\s*,\s*\[(.*?)\]\s*\)", re.DOTALL)
_ADD_FIELD = re.compile(
    r"\(\s*['\"](\w+)['\"]\s*,\s*['\"]([\w.]+)['\"]\s*,\s*(?:['\"](\w+)['\"]|False|None)"
)
_SQL_WORDS = {"set", "where", "from", "type", "column", "constraint", "default"}


def migration_columns(changed: Iterable[str], head: Path) -> list[ProbeColumn]:
    """D4b: the columns the changed `migrations/` scripts name in SQL or
    through openupgrade helpers, read at the head (never run)."""
    found: dict[tuple[str, str], ProbeColumn] = {}

    def add(module: str, table: str, column: str, model: str | None = None) -> None:
        table, column = table.lower(), column.lower()
        if (
            not _IDENT.fullmatch(table)
            or not _IDENT.fullmatch(column)
            or column in _SQL_WORDS
        ):
            return
        model = model if model and _MODEL.fullmatch(model) else table.replace("_", ".")
        found.setdefault(
            (table, column),
            ProbeColumn(module, model, column, table, column, "migration"),
        )

    for path in sorted(set(changed)):
        parts = path.split("/")
        if (
            len(parts) < 3
            or not MODULE.fullmatch(parts[0])
            or parts[1] != "migrations"
            or not path.endswith((".py", ".sql"))
        ):
            continue
        file = head / path
        try:
            if not _is_file(file) or os.lstat(file).st_size > MAX_TEST_FILE_BYTES:
                continue
            text = file.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        module = parts[0]
        for pattern in (_SQL_ALTER, _SQL_UPDATE, _COLUMN_EXISTS):
            for table, column in pattern.findall(text):
                add(module, table, column)
        for block in _TABLE_TUPLES.findall(text):
            for table, pairs in _TABLE_ENTRY.findall(block):
                for old, new in _PAIR.findall(pairs):
                    add(module, table, old)
                    if new:
                        add(module, table, new)
        for block in _ADD_FIELDS.findall(text):
            for field_name, model, table in _ADD_FIELD.findall(block):
                add(module, table or model.replace(".", "_"), field_name, model)
    return list(found.values())


def probe_columns(changed: Iterable[str], base: Path, head: Path) -> list[ProbeColumn]:
    """D4b: field columns first, then the migrations' (one entry per
    table and column), at most MAX_PROBE_COLUMNS."""
    changed = list(changed)
    columns = field_columns(changed, base, head)
    seen = {(c.table, c.column) for c in columns}
    for column in migration_columns(changed, head):
        if (column.table, column.column) not in seen:
            seen.add((column.table, column.column))
            columns.append(column)
    return columns[:MAX_PROBE_COLUMNS]


def rehearsal_needed(
    changed: Iterable[str], base: Path, head: Path, columns: Iterable[ProbeColumn]
) -> list[str]:
    """D5: why the PR's upgrade path deserves a rehearsal on `scratch`, in
    REHEARSAL_REASONS order; empty when it does not."""
    changed = list(changed)
    reasons = set()
    for path in changed:
        parts = path.split("/")
        if (
            len(parts) >= 3
            and MODULE.fullmatch(parts[0])
            and parts[1] == "migrations"
            and _is_file(head / path)
        ):
            reasons.add("migrations")
    for column in columns:
        if column.why == "retyped":
            reasons.add("field_type")
        elif column.why == "company_dependent":
            reasons.add("company_dependent")
    for module in changed_modules(changed, head):
        after = read_manifest(head / module) or {}
        before = read_manifest(base / module) or {}
        for hook in ("pre_init_hook", "post_init_hook"):
            if after.get(hook) and after.get(hook) != before.get(hook):
                reasons.add("init_hook")
    return [r for r in REHEARSAL_REASONS if r in reasons]


def probe_verdict(
    columns: Iterable[ProbeColumn], shapes: Mapping[tuple[str, str], Any]
) -> str | None:
    """The schema probe on one database for one module's columns: `pr`
    when every column with an expectation has the PR's shape, `base` when
    every one has the base's, `mixed` otherwise; None without a column to
    judge (a migration's column has no expectation)."""
    verdicts = set()
    for column in columns:
        shape = shapes.get((column.table, column.column))
        found = getattr(shape, "type", None)
        if column.why == "added":
            pr = found is not None and (
                column.pr_type is None or found == column.pr_type
            )
            base = found is None
        elif column.why in ("retyped", "company_dependent"):
            if found is None or column.pr_type is None:
                verdicts.add("mixed")
                continue
            pr = found == column.pr_type
            base = found != column.pr_type and (
                column.base_type is None or found == column.base_type
            )
        else:
            continue
        verdicts.add("pr" if pr else "base" if base else "mixed")
    if not verdicts:
        return None
    return verdicts.pop() if len(verdicts) == 1 else "mixed"


def copy_state(
    *,
    installed: str | None,
    is_installed: bool,
    base_version: str | None,
    head_version: str | None,
    probe: str | None = None,
    pin: str | None = None,
) -> dict[str, Any]:
    """D4: where `anon`'s copy stands for one changed module, with what it
    rests on. `installed`: the module's `latest_version` on `anon`;
    `probe`: `probe_verdict()`; `pin`: `ahead` when production's recorded
    pin holds the PR's head, `behind` when it is at or before the base,
    None when no pin was recorded (it then plays no part)."""
    versions = {
        "installed_version": installed,
        "base_version": base_version,
        "head_version": head_version,
    }
    if not is_installed:
        return {"state": "not_installed", "basis": [], **versions}
    pv = parse_version
    bumped = head_version is not None and (
        base_version is None or pv(head_version) > pv(base_version)
    )
    v_ahead = bumped and pv(installed or "") >= pv(head_version or "")
    v_behind = head_version is not None and pv(installed or "") < pv(head_version)
    probed = ["probe"] if probe is not None else []
    # Mixed evidence is unknown (gate A3): mixed shapes, a probe that
    # contradicts the versions in either direction, or a pin that
    # contradicts both.
    if (
        probe == "mixed"
        or (probe == "pr" and v_behind)
        or (probe == "base" and v_ahead)
    ):
        return {"state": "unknown", "basis": ["versions", "probe"], **versions}
    if probe == "base" and pin == "ahead":  # a pin against the base's shape
        return {
            "state": "unknown",
            "basis": ["versions", "probe", "pin"],
            **versions,
        }
    if probe == "pr" or v_ahead or (pin == "ahead" and not v_behind):
        if pin == "behind":
            return {
                "state": "unknown",
                "basis": ["versions", *probed, "pin"],
                **versions,
            }
        basis = [
            *probed,
            *(["versions"] if v_ahead else []),
            *(["pin"] if pin == "ahead" else []),
        ]
        return {"state": "ahead", "basis": basis, **versions}
    # behind needs D4's base-shape evidence, never a version bump alone
    if probe == "base" and v_behind:
        basis = ["versions", "probe", *(["pin"] if pin == "behind" else [])]
        return {"state": "behind", "basis": basis, **versions}
    basis = ["versions", *probed, *(["pin"] if pin else [])]
    return {"state": "unknown", "basis": basis, **versions}
