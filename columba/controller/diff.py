"""Right-side positions and identifier evidence from GitHub PR file patches."""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

HUNK = re.compile(r"^@@ -[0-9]+(?:,([0-9]+))? \+([0-9]+)(?:,([0-9]+))? @@")


@dataclass(frozen=True)
class Diff:
    hunks: dict[str, tuple[range, ...]]
    text: str

    @classmethod
    def from_git(cls, output: str) -> Diff:
        """From `git diff --no-prefix` (story 8.2 D6). A line of content
        starts with a space, a sign or a backslash, so a line that starts
        with `diff --git ` always opens a file."""
        files = []
        for section in re.split(r"^diff --git ", output, flags=re.MULTILINE)[1:]:
            header, at, hunks = section.partition("\n@@ ")
            name = re.search(r"^\+\+\+ (.*?)\t?$", header, re.MULTILINE)
            if at and name is not None:
                files.append({"filename": name[1], "patch": f"@@ {hunks}"})
        return cls.from_files(files)

    @classmethod
    def from_files(cls, files: Iterable[dict[str, Any]]) -> Diff:
        hunks = {}
        changed = []
        for file in files:
            ranges = []
            old_left = right_left = first = right = 0
            for line in (file.get("patch") or "").split("\n"):
                header = HUNK.match(line)
                if header:
                    if first < right:
                        ranges.append(range(first, right))
                    old_count, start, right_count = header.groups()
                    old_left = int(old_count or "1")
                    right_left = int(right_count or "1")
                    first = right = int(start)
                elif line.startswith("-") and old_left:
                    old_left -= 1
                    changed.append(line[1:])
                elif line.startswith("+") and right_left:
                    right_left -= 1
                    right += 1
                    changed.append(line[1:])
                elif line.startswith(" ") and old_left and right_left:
                    old_left -= 1
                    right_left -= 1
                    right += 1
            if first < right:
                ranges.append(range(first, right))
            if ranges:
                hunks[file["filename"]] = tuple(ranges)
        return cls(hunks, "\n".join(changed))

    def commentable(
        self, path: str | None, line: int | None, start_line: int | None = None
    ) -> bool:
        if path is None or line is None:
            return False
        first = line if start_line is None else start_line
        return first <= line and any(
            first in hunk and line in hunk for hunk in self.hunks.get(path, ())
        )
