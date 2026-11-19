"""Size a PR from its changed files before dispatch can spend anything."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable
from dataclasses import asdict, dataclass
from decimal import ROUND_CEILING, Decimal
from typing import Any

import httpx

from columba.config import Config
from columba.controller.eligibility import PullHead
from columba.controller.github import GitHub, GitHubError

MAX_FILES = 3000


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
class Triage:
    files: list[ChangedFile]
    changed_lines: int
    areas: list[Area]
    estimate_usd: Decimal
    large: bool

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
        }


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
        groups[name if slash else "(root)"].append(file)
    areas = [
        Area(name, [file.path for file in group], sum(f.changed_lines for f in group))
        for name, group in sorted(groups.items())
    ]
    lines = sum(area.changed_lines for area in areas)
    estimate = Decimal(str(cfg.spend.estimate_base_usd)) + (
        Decimal(str(cfg.spend.estimate_per_line_usd)) * lines
    )
    return Triage(
        changes,
        lines,
        areas,
        estimate.quantize(Decimal("0.01"), rounding=ROUND_CEILING),
        lines > cfg.review.large_change_lines,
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
