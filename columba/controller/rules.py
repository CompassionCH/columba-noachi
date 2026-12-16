"""Rules from the base branch, questions that point at code and the
controller's human-needed reasons (story 3.4).

Everything here is controller text: reasons are fixed strings, filled only
with paths from the PR's file list.
"""

from __future__ import annotations

import re
import subprocess
from collections.abc import Callable, Iterable, Mapping
from functools import cache
from pathlib import Path
from typing import Any

from columba.config import HumanNeededRule

ROOT_AREA = "(root)"  # the triage's area for files at the repository root

AGENT_DOC_NAMES = ("AGENTS.md", "CLAUDE.md", ".cursorrules")
# Repo-wide agent docs at the base (D1), besides the names above at the root
# and in each changed module.
_REPO_DOCS = ("docs/adr/**", "docs/**/rules*.md", "CONTRIBUTING.md")
# Files of that kind a PR may change: the names above at any depth, the repo
# docs, and anything under a Claude Code directory.
_CHANGED_KINDS = (
    *(f"**/{name}" for name in AGENT_DOC_NAMES),
    *_REPO_DOCS,
    "**/.claude/**",
)

AGENT_DOCS_REASON = "The PR changes the repo's agent instructions: {paths}."
TOUR_EDITS_REASON = (  # story 5.4 D3
    "The pull request changes the steps of an existing tour test ({paths})."
    " A tour that passes may no longer test what it did."
)
_REASON_MAX = 1000  # findings.schema.json, human_needed[].reason
_TOUCHES = re.compile(r"The PR changes ([^.]+)\.")  # a critical path's reason


@cache
def _glob(pattern: str) -> re.Pattern[str]:
    """A path glob: `**/` is any number of directories (none included), `**`
    anything, `*` and `?` stay within one path segment."""
    out = []
    i = 0
    while i < len(pattern):
        if pattern.startswith("**/", i):
            out.append("(?:.*/)?")
            i += 3
        elif pattern.startswith("**", i):
            out.append(".*")
            i += 2
        elif pattern[i] == "*":
            out.append("[^/]*")
            i += 1
        elif pattern[i] == "?":
            out.append("[^/]")
            i += 1
        else:
            out.append(re.escape(pattern[i]))
            i += 1
    return re.compile("".join(out))


def glob_match(path: str, pattern: str) -> bool:
    return _glob(pattern).fullmatch(path) is not None


def agent_docs(base_paths: Iterable[str], areas: Iterable[str]) -> list[str]:
    """D1: the agent docs a reviewer reads, among the files of the base tree:
    the agent doc names at the root and in each changed module, the ADRs,
    the docs' rules files and CONTRIBUTING.md."""
    patterns = [*AGENT_DOC_NAMES, *_REPO_DOCS]
    in_modules = {
        f"{area}/{name}"
        for area in areas
        if area != ROOT_AREA
        for name in AGENT_DOC_NAMES
    }
    return sorted(
        path
        for path in set(base_paths)
        if path in in_modules or any(glob_match(path, p) for p in patterns)
    )


def agent_docs_changed(paths: Iterable[str]) -> list[str]:
    """D1: the changed files that are agent instructions of the repo."""
    return sorted(
        path
        for path in set(paths)
        if any(glob_match(path, pattern) for pattern in _CHANGED_KINDS)
    )


def _changed_paths(triage: Mapping[str, Any]) -> list[str]:
    paths = []
    for file in triage.get("files", ()):
        paths.append(file["path"])
        if file.get("previous_path"):
            paths.append(file["previous_path"])
    return paths


def _paths_reason(template: str, paths: list[str]) -> str:
    """The paths in code spans, as many as fit the schema's reason length."""

    def text(shown: list[str]) -> str:
        rest = len(paths) - len(shown)
        return template.format(
            paths=", ".join(shown + ([f"{rest} more"] if rest else []))
        )

    shown: list[str] = []
    for path in paths:
        trial = [*shown, "`" + path.replace("`", "") + "`"]
        if len(text(trial)) > _REASON_MAX:
            break
        shown = trial
    return text(shown)


def _critical_paths(
    triage: Mapping[str, Any], rules: Iterable[HumanNeededRule]
) -> list[str]:
    """D4: the reasons of the config's paths this change touches, each
    once."""
    paths = _changed_paths(triage)
    return list(
        dict.fromkeys(
            rule.reason
            for rule in rules
            if any(glob_match(path, rule.pattern) for path in paths)
        )
    )


def _one_line(reasons: list[str]) -> str:
    """Story 8.6 D5: "The PR changes X, Y and Z.", then any reason worded
    another way, as many as fit the schema's reason length."""
    touched = [m[1] for r in reasons if (m := _TOUCHES.fullmatch(r))]
    others = [r for r in reasons if not _TOUCHES.fullmatch(r)]
    parts = []
    if touched:
        listed = " and ".join(filter(None, (", ".join(touched[:-1]), touched[-1])))
        parts.append(f"The PR changes {listed}.")
    line = ""
    for part in [*parts, *others]:
        longer = f"{line} {part}".strip()
        if len(longer) <= _REASON_MAX:
            line = longer
    return line or reasons[0]


def controller_reasons(
    triage: Mapping[str, Any], rules: Iterable[HumanNeededRule]
) -> list[str]:
    """D1 and D4: the controller's human-needed reasons for this change, in
    a fixed order, each once: changed agent docs, edited tours (story 5.4
    D3, `tour_edits` from the recorded `job.json`), then one line for the
    config's paths (story 8.6 D5)."""
    reasons = []
    changed_docs = triage.get("agent_docs_changed") or []
    if changed_docs:
        reasons.append(_paths_reason(AGENT_DOCS_REASON, list(changed_docs)))
    tour_edits = triage.get("tour_edits") or []
    if tour_edits:
        reasons.append(_paths_reason(TOUR_EDITS_REASON, list(tour_edits)))
    if touched := _critical_paths(triage, rules):
        reasons.append(_one_line(touched))
    return reasons


def add_human_needed(
    findings: dict[str, Any],
    triage: Mapping[str, Any],
    rules: Iterable[HumanNeededRule],
) -> dict[str, Any]:
    """The controller's reasons first, then the model's; a model reason that
    repeats one is kept once. Returns `findings` or a copy."""
    rules = list(rules)
    added = controller_reasons(triage, rules)
    if not added:
        return findings
    known = {*added, *_critical_paths(triage, rules)}
    model = [
        item for item in findings.get("human_needed", []) if item["reason"] not in known
    ]
    return {
        **findings,
        "human_needed": [{"reason": r, "kind": "decision"} for r in added] + model,
    }


LineCount = Callable[[str, str], int | None]  # (rev, path) -> lines, or None


def check_questions(
    findings: dict[str, Any],
    triage: Mapping[str, Any],
    lines: LineCount,
    *,
    base_sha: str,
    head_sha: str,
) -> tuple[dict[str, Any], int]:
    """D3: keep a question only if its path is a file of the PR's diff (at
    the head) or of the base tree, and its line is within that file. Returns
    the findings (`findings` or a copy without the others) and how many were
    dropped; a drop never changes the coverage or the verdict."""
    questions = findings.get("questions")
    if not questions:
        return findings, 0
    in_diff = set(_changed_paths(triage))
    kept = []
    for question in questions:
        path, line = question.get("path"), question.get("line")
        if not isinstance(path, str) or type(line) is not int or line < 1:
            continue
        revs = [head_sha, base_sha] if path in in_diff else [base_sha]
        if any(
            (count := lines(rev, path)) is not None and line <= count for rev in revs
        ):
            kept.append(question)
    dropped = len(questions) - len(kept)
    if not dropped:
        return findings, 0
    return {**findings, "questions": kept}, dropped


_UNSAFE_PATH = re.compile(r"(^|/)\.\.?(/|$)|^/|//|[\0\n]")


def git_line_count(repo: Path, env: Mapping[str, str]) -> LineCount:
    """Lines of `path` at `rev`, read from the git objects of `repo` (the
    base checkout: read-only to the review, holding both revisions); None
    when the file does not exist there."""

    def count(rev: str, path: str) -> int | None:
        if (
            not path
            or _UNSAFE_PATH.search(path)
            or not re.fullmatch(r"[0-9a-f]{40}", rev)
        ):
            return None
        try:
            done = subprocess.run(
                ["git", "-C", str(repo), "cat-file", "blob", f"{rev}:{path}"],
                capture_output=True,
                timeout=60,
                env=dict(env),
                check=True,
            )
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired, OSError):
            return None
        data = done.stdout
        return data.count(b"\n") + (1 if data and not data.endswith(b"\n") else 0)

    return count
