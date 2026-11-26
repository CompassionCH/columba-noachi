"""Phase A's instance inventory and multi-company hints (story 3.5)."""

from __future__ import annotations

import logging
import re
import subprocess
from collections.abc import Mapping
from dataclasses import dataclass, field
from functools import partial
from pathlib import Path, PurePosixPath

from columba.config import Config
from columba.controller import inventory, multi_company, stack, template
from columba.controller.eligibility import PullHead
from columba.controller.state import State

log = logging.getLogger(__name__)
_HUNK = re.compile(rb"^@@ -(\d+)(?:,\d+)? \+(\d+)(?:,\d+)? @@")
_UNKNOWN = "unknown"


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
    return {
        "instances": {
            "ch_pl": _instance(changed, ch_pl.modules if ch_pl else None, "template"),
            "nordic": _instance(changed, nordic, "manifests"),
        },
        "companies": ch_pl.companies if ch_pl else None,
        "mc_hints": hints,
    }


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
