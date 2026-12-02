"""Phase A's instance inventory and multi-company hints (story 3.5), the
installed modules that depend on the changed ones and the PR's edits of
existing tours (story 5.4)."""

from __future__ import annotations

import ast
import logging
import re
import subprocess
from collections import defaultdict
from collections.abc import Mapping
from dataclasses import dataclass, field
from functools import partial
from pathlib import Path, PurePosixPath
from typing import Any

from columba.config import Config
from columba.controller import inventory, multi_company, stack, template
from columba.controller.eligibility import PullHead
from columba.controller.state import State

log = logging.getLogger(__name__)
_HUNK = re.compile(rb"^@@ -(\d+)(?:,\d+)? \+(\d+)(?:,\d+)? @@")
_UNKNOWN = "unknown"
MAX_DEPENDENTS = 40  # per changed module (story 5.4 D1)


def nordic_modules(cfg: Config) -> set[str] | None:
    """Nordic addon names and their manifest dependencies after a stack sync."""
    try:
        if stack.NORDIC not in stack.revisions(cfg):
            return None
        *shared, nordic = stack.nordic_addons_paths(cfg)
    except stack.StackError:
        return None
    roots = inventory.modules_at([nordic])
    if not roots:
        return None
    modules = inventory.modules_at(shared) | roots
    pending = list(roots)
    reached: set[str] = set()
    while pending:
        name = pending.pop()
        if name in reached:
            continue
        reached.add(name)
        path = modules.get(name)
        manifest = inventory.read_manifest(path) if path is not None else None
        depends = manifest.get("depends", ()) if manifest is not None else ()
        if isinstance(depends, (list, tuple)):
            pending.extend(
                dep
                for dep in depends
                if isinstance(dep, str) and inventory.MODULE.fullmatch(dep)
            )
    return reached


def _instance(
    changed: set[str], modules: list[str] | set[str] | None, source: str
) -> dict:
    return {
        "modules": sorted(changed.intersection(modules or ())),
        "source": source if modules is not None else _UNKNOWN,
    }


def context(
    cfg: Config,
    state: State | None,
    pull: PullHead,
    repo: Path,
    env: Mapping[str, str],
    triage: Mapping[str, Any] | None = None,
) -> dict:
    """Read the verified revisions from the controller's mirror, including on resume."""
    changed: set[str] = set()
    hints: list[dict] = []
    try:
        changed, hints = _review_diff(repo, pull, env)
    except (OSError, subprocess.SubprocessError, inventory.InventoryError):
        log.warning("review impact: could not read the PR diff")
    ch_pl = template.approved_inventory(state, cfg) if state is not None else None
    nordic = nordic_modules(cfg)
    dependents: dict[str, list[str]] | None = None
    more: dict[str, int] = {}
    if ch_pl is not None:
        try:
            graph = _manifest_depends(cfg, repo, env, pull.head_sha)
        except (OSError, subprocess.SubprocessError):
            log.warning("review impact: could not read the head's manifests")
            graph = _stack_depends(cfg)
        dependents, more = _dependents(changed, graph, set(ch_pl.modules))
    return {
        "instances": {
            "ch_pl": _instance(changed, ch_pl.modules if ch_pl else None, "template"),
            "nordic": _instance(changed, nordic, "manifests"),
        },
        "companies": ch_pl.companies if ch_pl else None,
        "mc_hints": hints,
        "dependents": dependents,
        "dependents_more": more,
        "tour_edits": tour_edits(repo, env, pull.base_sha, triage or {}),
    }


def _depends(manifest: Any) -> list[str]:
    depends = manifest.get("depends", ()) if isinstance(manifest, dict) else ()
    if not isinstance(depends, (list, tuple)):
        return []
    return [d for d in depends if isinstance(d, str) and inventory.MODULE.fullmatch(d)]


def _stack_depends(cfg: Config) -> dict[str, list[str]]:
    """Each module of the stack -> its manifest's `depends`."""
    found = inventory.modules_at(inventory._e2e_addons_roots(cfg.e2e.stack_dir))
    return {
        name: _depends(inventory.read_manifest(path)) for name, path in found.items()
    }


def _manifest_depends(
    cfg: Config, repo: Path, env: Mapping[str, str], head_sha: str
) -> dict[str, list[str]]:
    """The stack's manifests, those of the PR's repository at its head
    replacing the stack's copy."""
    graph = _stack_depends(cfg)
    head = _Tree(repo, env, head_sha)
    for module in sorted(head._modules):
        try:
            manifest = ast.literal_eval(
                head.source(f"{module}/__manifest__.py").decode("utf-8")
            )
        except (SyntaxError, ValueError, TypeError, RecursionError, MemoryError):
            manifest = None
        graph[module.name] = _depends(manifest)
    return graph


def _dependents(
    changed: set[str], graph: Mapping[str, list[str]], installed: set[str]
) -> tuple[dict[str, list[str]], dict[str, int]]:
    """Story 5.4 D1: for each changed module, the installed modules that
    depend on it through manifests, transitively; at most MAX_DEPENDENTS by
    name, the rest counted."""
    users: dict[str, set[str]] = defaultdict(set)
    for name, depends in graph.items():
        for dependency in depends:
            users[dependency].add(name)
    found: dict[str, list[str]] = {}
    more: dict[str, int] = {}
    for module in sorted(changed):
        reached: set[str] = set()
        pending = list(users.get(module, ()))
        while pending:
            name = pending.pop()
            if name in reached or name == module:
                continue
            reached.add(name)
            pending.extend(users.get(name, ()))
        names = sorted(reached & installed)
        found[module] = names[:MAX_DEPENDENTS]
        if len(names) > MAX_DEPENDENTS:
            more[module] = len(names) - MAX_DEPENDENTS
    return found, more


def tour_edits(
    repo: Path, env: Mapping[str, str], base_sha: str, triage: Mapping[str, Any]
) -> list[str]:
    """Story 5.4 D3: the changed or deleted tests whose version at `base_sha`
    defines a tour (JavaScript registered in `web_tour.tours`) or runs one
    (Python calling `start_tour(`)."""
    previous = {
        file.get("path"): file.get("previous_path")
        for file in triage.get("files") or ()
        if isinstance(file, dict)
    }
    edits = []
    for test in triage.get("tests_changed") or ():
        path = test.get("path") if isinstance(test, dict) else None
        if not isinstance(path, str) or test.get("status") not in (
            "modified",
            "deleted",
        ):
            continue
        at_base = previous.get(path) or path
        try:
            source = _git(repo, env, "cat-file", "blob", f"{base_sha}:{at_base}")
        except (OSError, subprocess.SubprocessError):
            continue  # not in the base
        if len(source) > inventory.MAX_TEST_FILE_BYTES:
            continue
        if (path.endswith(".js") and b"web_tour.tours" in source) or (
            path.endswith(".py") and b"start_tour(" in source
        ):
            edits.append(path)
    return edits


def _git(repo: Path, env: Mapping[str, str], *args: str) -> bytes:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        env=dict(env),
        capture_output=True,
        check=True,
        timeout=300,
    ).stdout


def _review_diff(
    repo: Path, pull: PullHead, env: Mapping[str, str]
) -> tuple[set[str], list[dict]]:
    paths = inventory.changed_paths(repo, pull.base_sha, pull.head_sha, env)
    if not paths:
        return set(), []
    ancestor = (
        _git(repo, env, "merge-base", pull.base_sha, pull.head_sha).strip().decode()
    )
    left, right = (_Tree(repo, env, sha) for sha in (ancestor, pull.head_sha))
    changed = {
        module.name
        for path in paths
        for tree in (left, right)
        if (module := tree.module(path)) is not None
    }
    patch = _git(
        repo,
        env,
        "diff",
        "--no-ext-diff",
        "--no-textconv",
        "--find-renames",
        "--no-color",
        "--submodule=short",
        "--raw",
        "-z",
        "--unified=0",
        ancestor,
        pull.head_sha,
        "--",
        "*.py",
        "*.xml",
    )
    hints: set[tuple[str, int, str]] = set()
    for old_path, new_path, lines in _changed_lines(patch):
        for path, tree, changed_lines in (
            (old_path, left, lines.old),
            (new_path, right, lines.new),
        ):
            if not changed_lines:
                continue
            source = tree.source(path)
            if path.endswith(".xml"):
                matches = multi_company.xml_hints(path, source, changed_lines)
            else:
                module = tree.module(path)
                peers = partial(tree.python_files, module)
                before = partial(left.python_files, module) if tree is right else None
                matches = multi_company.python_hints(
                    source, changed_lines, peers, before
                )
            hints.update((path, line, kind) for line, kind in matches)
    return changed, [
        {"path": path, "line": line, "kind": kind} for path, line, kind in sorted(hints)
    ]


@dataclass
class _Lines:
    old: set[int] = field(default_factory=set)
    new: set[int] = field(default_factory=set)


def _changed_lines(diff: bytes) -> list[tuple[str, str, _Lines]]:
    """Pair Git's raw, NUL-delimited paths with its patch sections in diff order."""
    raw, _, patch = diff.partition(b"\0\0")
    if not patch:
        return []
    records = iter(raw.decode("utf-8", "surrogateescape").split("\0"))
    paths = []
    for meta in records:
        old = next(records)
        new = next(records) if meta.rsplit(" ", 1)[-1].startswith(("R", "C")) else old
        paths.append((old, new))
    sections = (b"\n" + patch).split(b"\ndiff --git ")[1:]
    result = []
    for (old_path, new_path), section in zip(paths, sections, strict=True):
        lines = _Lines()
        old = new = 0
        for line in section.split(b"\n"):
            if header := _HUNK.match(line):
                old, new = (int(number) for number in header.groups())
            elif old and line.startswith(b"-"):
                lines.old.add(old)
                old += 1
            elif new and line.startswith(b"+"):
                lines.new.add(new)
                new += 1
            elif old and new and line.startswith(b" "):
                old += 1
                new += 1
        result.append((old_path, new_path, lines))
    return result


class _Tree:
    def __init__(self, repo: Path, env: Mapping[str, str], sha: str):
        self.repo = repo
        self.env = env
        self.files: dict[str, tuple[str, int]] = {}
        self._sources: dict[str, bytes] = {}
        self._modules: set[PurePosixPath] = set()
        for entry in _git(repo, env, "ls-tree", "-r", "-l", "-z", sha).split(b"\0"):
            meta, _, path = entry.partition(b"\t")
            if not meta.startswith((b"100644 ", b"100755 ")):
                continue
            _, _, oid, size = meta.split()
            name = path.decode("utf-8", "surrogateescape")
            self.files[name] = (oid.decode(), int(size))
            if path.endswith(b"/__manifest__.py"):
                directory = PurePosixPath(name).parent
                if inventory.MODULE.fullmatch(directory.name):
                    self._modules.add(directory)

    def module(self, path: str) -> PurePosixPath | None:
        return next(
            (
                parent
                for parent in PurePosixPath(path).parents
                if parent in self._modules
            ),
            None,
        )

    def source(self, path: str) -> bytes:
        if path not in self._sources:
            oid, size = self.files.get(path, ("", -1))
            self._sources[path] = (
                _git(self.repo, self.env, "cat-file", "blob", oid)
                if 0 <= size <= inventory.MAX_TEST_FILE_BYTES
                else b""
            )
        return self._sources[path]

    def python_files(self, module: PurePosixPath | None):
        if module is not None:
            prefix = f"{module}/"
            for path in self.files:
                if (
                    path.startswith(prefix)
                    and path.endswith(".py")
                    and self.module(path) == module
                ):
                    yield self.source(path)
