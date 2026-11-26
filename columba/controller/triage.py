"""Size a PR from its changed files before dispatch can spend anything, and
plan its fan-out into area reviews (story 3.1)."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable
from dataclasses import asdict, dataclass, field
from decimal import ROUND_CEILING, Decimal
from os.path import commonprefix
from typing import Any

import httpx

from columba.config import Config
from columba.controller.eligibility import PullHead
from columba.controller.github import GitHub, GitHubError
from columba.controller.rules import agent_docs_changed

MAX_FILES = 3000
ROOT_AREA = "(root)"  # files at the repository root


class TriageIncomplete(RuntimeError):
    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


@dataclass(frozen=True)
class ChangedFile:
    path: str
    status: str
    additions: int
    deletions: int
    previous_path: str | None = None

    @property
    def changed_lines(self) -> int:
        return self.additions + self.deletions


@dataclass(frozen=True)
class Area:
    name: str
    files: list[str]
    changed_lines: int


@dataclass(frozen=True)
class Child:
    """The areas one code-reviewer subagent reviews when the PR fans out."""

    areas: list[str]
    changed_lines: int


@dataclass(frozen=True)
class Triage:
    files: list[ChangedFile]
    changed_lines: int
    areas: list[Area]
    estimate_usd: Decimal
    large: bool
    fan_out: bool = False
    children: list[Child] = field(default_factory=list)
    # Changed files that are the repo's agent instructions (story 3.4 D1).
    agent_docs_changed: list[str] = field(default_factory=list)

    def to_json(self) -> dict[str, Any]:
        files = []
        for file in self.files:
            entry = asdict(file)
            if file.previous_path is None:
                del entry["previous_path"]
            files.append(entry)
        return {
            "files": files,
            "changed_lines": self.changed_lines,
            "areas": [asdict(area) for area in self.areas],
            "estimate_usd": float(self.estimate_usd),
            "large": self.large,
            "fan_out": self.fan_out,
            "children": [asdict(child) for child in self.children],
            "agent_docs_changed": self.agent_docs_changed,
        }


def _similarity(left: str, right: str) -> int:
    """How close two areas are by path: their common name prefix."""
    names = ["" if name == ROOT_AREA else name for name in (left, right)]
    return len(commonprefix(names))


def plan_children(areas: list[Area], min_lines: int) -> list[Child]:
    """One child per area, except that an area (or a group) under `min_lines`
    changed lines joins its nearest neighbour by path, in path order, until
    every child has `min_lines` or only one is left."""
    groups = [[area] for area in areas]

    def lines(group: list[Area]) -> int:
        return sum(area.changed_lines for area in group)

    while len(groups) > 1:
        small = [i for i, group in enumerate(groups) if lines(group) < min_lines]
        if not small:
            break
        i = min(small, key=lambda index: (lines(groups[index]), index))
        neighbours = []
        if i > 0:
            score = _similarity(groups[i - 1][-1].name, groups[i][0].name)
            neighbours.append((-score, lines(groups[i - 1]), i - 1))
        if i + 1 < len(groups):
            score = _similarity(groups[i][-1].name, groups[i + 1][0].name)
            neighbours.append((-score, lines(groups[i + 1]), i + 1))
        j = min(neighbours)[2]
        low, high = sorted((i, j))
        groups[low : high + 1] = [groups[low] + groups[high]]
    return [Child([area.name for area in group], lines(group)) for group in groups]


def triage(files: Iterable[dict[str, Any]], cfg: Config) -> Triage:
    changes = sorted(
        (
            ChangedFile(
                file["filename"],
                file["status"],
                file["additions"],
                file["deletions"],
                file["previous_filename"] if file["status"] == "renamed" else None,
            )
            for file in files
        ),
        key=lambda file: file.path,
    )
    groups: dict[str, list[ChangedFile]] = defaultdict(list)
    for file in changes:
        name, slash, _ = file.path.partition("/")
        groups[name if slash else ROOT_AREA].append(file)
    areas = [
        Area(name, [file.path for file in group], sum(f.changed_lines for f in group))
        for name, group in sorted(groups.items())
    ]
    lines = sum(area.changed_lines for area in areas)
    large = lines > cfg.review.large_change_lines
    fan_out = large or len(areas) >= cfg.review.fan_out_min_areas
    children = plan_children(areas, cfg.review.fan_out_min_lines) if fan_out else []
    estimate = (
        Decimal(str(cfg.spend.estimate_base_usd))
        + Decimal(str(cfg.spend.estimate_per_line_usd)) * lines
        + Decimal(str(cfg.review.estimate_per_child_usd)) * len(children)
    )
    return Triage(
        changes,
        lines,
        areas,
        estimate.quantize(Decimal("0.01"), rounding=ROUND_CEILING),
        large,
        fan_out,
        children,
        agent_docs_changed(
            path
            for file in changes
            for path in (file.path, file.previous_path)
            if path is not None
        ),
    )


def fetch_triage(reader: GitHub, cfg: Config, head: PullHead) -> Triage:
    """Read every page between two reads of the exact requested revision."""
    path = f"/repos/{cfg.github.org}/{head.repo}/pulls/{head.number}"

    def exact_count() -> int:
        pr = reader.get(path)
        if pr["head"]["sha"] != head.head_sha or pr["base"]["sha"] != head.base_sha:
            raise ValueError("PR head or base changed")
        count = pr["changed_files"]
        if type(count) is not int or count < 0:
            raise ValueError("invalid changed_files count")
        return count

    for _ in range(2):
        try:
            expected = exact_count()
            if expected > MAX_FILES:
                raise TriageIncomplete(f"PR exceeds the {MAX_FILES:,}-file limit")
            files = list(reader.paginate(f"{path}/files"))
            if exact_count() != expected or len(files) != expected:
                reason = "changed file count did not match the PR"
                continue
            if len({file["filename"] for file in files}) != expected:
                reason = "changed file pages contained overlapping paths"
                continue
            return triage(files, cfg)
        except (GitHubError, httpx.HTTPError):
            reason = "could not read the PR or its changed files"
        except (KeyError, TypeError, ValueError):
            reason = "PR revision changed or its changed file data was invalid"
    raise TriageIncomplete(reason)


NOT_REPORTED = "not reported by the review"  # controller text (story 3.1 D4)


def complete_coverage(
    findings: dict[str, Any], triage: dict[str, Any]
) -> dict[str, Any]:
    """Every triage area in `coverage` (story 3.1 D4). An area counts as
    reported when an entry names it (`area`, or a group's `areas`); when the
    PR did not fan out, also when an entry lists one of its files. Any other
    is added as not reviewed, with the controller's note. Returns
    `findings`, or a copy with the added entries."""
    by_files = triage.get("fan_out") is not True
    names: set[str] = set()
    files: set[str] = set()
    for entry in findings["coverage"]:
        names.add(entry["area"])
        names.update(entry.get("areas", ()))
        if by_files:
            files.update(entry.get("files", ()))
    missing = [
        area["name"]
        for area in triage.get("areas", ())
        if area["name"] not in names and files.isdisjoint(area["files"])
    ]
    if not missing:
        return findings
    added = [
        {"area": name[:200], "status": "not_reviewed", "note": NOT_REPORTED}
        for name in missing
    ]
    return {**findings, "coverage": [*findings["coverage"], *added]}
