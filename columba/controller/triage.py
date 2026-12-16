"""Size a PR from its changed files before dispatch can spend anything, plan
its fan-out into area reviews (story 3.1), and decide whether a new head is
reviewed from the delta since the last review (story 3.3)."""

from __future__ import annotations

import re
from collections import defaultdict
from collections.abc import Iterable
from dataclasses import asdict, dataclass, field
from decimal import ROUND_CEILING, Decimal
from os.path import commonprefix
from typing import Any

import httpx

from columba.config import Config
from columba.controller import delta as deltas
from columba.controller.eligibility import PullHead
from columba.controller.github import GitHub, GitHubError
from columba.controller.rules import agent_docs_changed

MAX_FILES = 3000
ROOT_AREA = "(root)"  # files at the repository root
MAX_TESTS_CHANGED = 50
# Story 5.4 D2: Python tests, and JavaScript tours under static/tests or a
# `tours` directory of static/src.
_TEST_PATHS = (
    re.compile(r"([^/]+)/tests/.*\.py"),
    re.compile(r"([^/]+)/static/tests/.*\.js"),
    re.compile(r"([^/]+)/static/src/(?:.*/)?tours/.*\.js"),
)
_TEST_STATUS = {"added": "added", "removed": "deleted"}  # any other: modified


class TriageIncomplete(RuntimeError):
    """`retryable`: GitHub could not be read, or not consistently; the next
    poll asks again (story 8.2 D10). Otherwise the PR is unsupported."""

    def __init__(self, reason: str, *, retryable: bool = False):
        super().__init__(reason)
        self.reason = reason
        self.retryable = retryable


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
    # Story 3.3: the previous published review's head; with `delta_files`
    # a delta review, with `full_reason` a full one that says why.
    previous_head: str | None = None
    full_reason: str | None = None
    delta_files: list[ChangedFile] | None = None
    delta_areas: list[str] = field(default_factory=list)
    # Areas the previous review left incomplete: reviewed afresh (D4).
    previously_incomplete: list[str] = field(default_factory=list)
    # Story 5.4 D2: the test files the PR changes, and how many were cut.
    tests_changed: list[dict[str, str]] = field(default_factory=list)
    tests_changed_more: int = 0
    # Story 7.2 D9: the previous published review was unfinished.
    previous_unfinished: bool = False

    def to_json(self) -> dict[str, Any]:
        data = {
            "files": _files_json(self.files),
            "changed_lines": self.changed_lines,
            "areas": [asdict(area) for area in self.areas],
            "estimate_usd": float(self.estimate_usd),
            "large": self.large,
            "fan_out": self.fan_out,
            "children": [asdict(child) for child in self.children],
            "agent_docs_changed": self.agent_docs_changed,
            "tests_changed": self.tests_changed,
        }
        if self.tests_changed_more:
            data["tests_changed_more"] = self.tests_changed_more
        if self.delta_files is not None and self.previous_head is not None:
            data["previous"] = {
                "head_sha": self.previous_head,
                "findings_path": deltas.PREVIOUS_FINDINGS,
            }
            if self.previous_unfinished:
                data["previous"]["unfinished"] = True
            data["delta"] = {
                "files": _files_json(self.delta_files),
                "changed_lines": sum(f.changed_lines for f in self.delta_files),
                "areas": self.delta_areas,
                "previously_incomplete": self.previously_incomplete,
            }
        elif self.previous_head is not None:
            data["full_review"] = {
                "since": self.previous_head,
                "reason": self.full_reason,
                "findings_path": deltas.PREVIOUS_FINDINGS,
            }
            if self.previous_unfinished:
                data["full_review"]["unfinished"] = True
        return data


def _files_json(files: list[ChangedFile]) -> list[dict[str, Any]]:
    listed = []
    for file in files:
        entry = asdict(file)
        if file.previous_path is None:
            del entry["previous_path"]
        listed.append(entry)
    return listed


def tests_changed(files: Iterable[ChangedFile]) -> list[dict[str, str]]:
    """Story 5.4 D2: the changed files that are tests or tours, with their
    module and `added`, `modified` or `deleted` (a rename is `modified`,
    with its `previous_path`)."""
    found = []
    for file in files:
        for pattern in _TEST_PATHS:
            if match := pattern.fullmatch(file.path):
                status = _TEST_STATUS.get(file.status, "modified")
                entry = {"path": file.path, "module": match[1], "status": status}
                if file.previous_path is not None:
                    entry["previous_path"] = file.previous_path
                found.append(entry)
                break
    return found


def _area_of(path: str) -> str:
    name, slash, _ = path.partition("/")
    return name if slash else ROOT_AREA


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


def _changed(file: dict[str, Any]) -> ChangedFile:
    return ChangedFile(
        file["filename"],
        file["status"],
        file["additions"],
        file["deletions"],
        file["previous_filename"] if file["status"] == "renamed" else None,
    )


def _review_plan(
    areas: list[Area], lines: int, cfg: Config
) -> tuple[bool, bool, list[Child]]:
    large = lines > cfg.review.large_change_lines
    fan_out = large or len(areas) >= cfg.review.fan_out_min_areas
    children = plan_children(areas, cfg.review.fan_out_min_lines) if fan_out else []
    return large, fan_out, children


def _estimate(
    lines: int, children: list[Child], cfg: Config, base_usd: float | None = None
) -> Decimal:
    """The base (spend.estimate_base_usd, or a delta's review.delta_base_usd,
    story 7.2 D9), the per-line price and the fan-out's children."""
    base = cfg.spend.estimate_base_usd if base_usd is None else base_usd
    return (
        Decimal(str(base))
        + Decimal(str(cfg.spend.estimate_per_line_usd)) * lines
        + Decimal(str(cfg.review.estimate_per_child_usd)) * len(children)
    )


def full_review(data: dict[str, Any], cfg: Config) -> dict[str, Any]:
    """Story 7.6 D11: a recorded triage as a full review of the same files
    (a rerun of a head published unfinished, Decisions Log 2026-12-03): no
    delta and no previous review, the review plan and the estimate of every
    area again."""
    full = {
        key: value
        for key, value in data.items()
        if key not in ("previous", "delta", "full_review")
    }
    areas = [
        Area(a["name"], list(a["files"]), a["changed_lines"]) for a in data["areas"]
    ]
    lines = data["changed_lines"]
    large, fan_out, children = _review_plan(areas, lines, cfg)
    estimate = _estimate(lines, children, cfg)
    full.update(
        large=large,
        fan_out=fan_out,
        children=[asdict(child) for child in children],
        estimate_usd=float(estimate.quantize(Decimal("0.01"), rounding=ROUND_CEILING)),
    )
    return full


def triage(
    files: Iterable[dict[str, Any]],
    cfg: Config,
    previous: deltas.Previous | None = None,
    compared: dict[str, dict[str, Any]] | str | None = None,
) -> Triage:
    """`previous` and `compared` (story 3.3): the previous published review
    and what `delta.compare` found since its head. The delta's files are the
    PR's files that the comparison also lists (D2)."""
    changes = sorted((_changed(file) for file in files), key=lambda f: f.path)
    groups: dict[str, list[ChangedFile]] = defaultdict(list)
    for file in changes:
        groups[_area_of(file.path)].append(file)
    areas = [
        Area(name, [file.path for file in group], sum(f.changed_lines for f in group))
        for name, group in sorted(groups.items())
    ]
    lines = sum(area.changed_lines for area in areas)
    delta: list[ChangedFile] | None = None
    delta_areas: list[str] = []
    incomplete: set[str] = set()
    reviewed = areas  # the areas the review looks at, for fan-out (3.3 D4)
    review_lines = lines
    if previous is not None and isinstance(compared, dict):
        delta = [
            _changed(compared[file.path]) for file in changes if file.path in compared
        ]
        by_area: dict[str, int] = defaultdict(int)
        for file in delta:
            by_area[_area_of(file.path)] += file.changed_lines
        delta_areas = sorted(by_area)
        incomplete = {
            area.name
            for area in areas
            if deltas.previous_status(previous.findings, area.name, area.files)
            != "reviewed"
        }
        reviewed = [
            area
            if area.name in incomplete
            else Area(area.name, area.files, by_area[area.name])
            for area in areas
            if area.name in by_area or area.name in incomplete
        ]
        review_lines = sum(file.changed_lines for file in delta)
    large, fan_out, children = _review_plan(reviewed, review_lines, cfg)
    tests = tests_changed(changes)
    if delta is None:
        estimate = _estimate(review_lines, children, cfg)
    else:
        # Story 7.2 D9 (C11): a delta session costs delta_base_usd plus the
        # delta's lines, capped at the full review of the same head; after
        # an unfinished review it gets the full estimate (and limits).
        _, _, full_children = _review_plan(areas, lines, cfg)
        full = _estimate(lines, full_children, cfg)
        if previous is not None and previous.unfinished:
            estimate = full
        else:
            delta_estimate = _estimate(
                review_lines, children, cfg, cfg.review.delta_base_usd
            )
            estimate = min(delta_estimate, full)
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
        previous_head=previous.head_sha if previous is not None else None,
        previous_unfinished=previous is not None and previous.unfinished,
        full_reason=compared if isinstance(compared, str) else None,
        delta_files=delta,
        delta_areas=delta_areas,
        previously_incomplete=sorted(incomplete),
        tests_changed=tests[:MAX_TESTS_CHANGED],
        tests_changed_more=max(0, len(tests) - MAX_TESTS_CHANGED),
    )


def fetch_triage(
    reader: GitHub,
    cfg: Config,
    head: PullHead,
    previous: deltas.Previous | None = None,
) -> Triage:
    """Read every page between two reads of the exact requested revision.
    With the PR's `previous` published review, compare its head with this
    one: delta or full (story 3.3 D2)."""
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
            compared = (
                deltas.compare(reader, cfg, head, previous.head_sha)
                if previous is not None
                else None
            )
            return triage(files, cfg, previous, compared)
        except (GitHubError, httpx.HTTPError):
            reason = "could not read the PR or its changed files"
        except (KeyError, TypeError, ValueError):
            reason = "PR revision changed or its changed file data was invalid"
    raise TriageIncomplete(reason, retryable=True)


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
