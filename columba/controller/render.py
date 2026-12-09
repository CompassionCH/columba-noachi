"""Controller-owned templates for started comments and COMMENT reviews."""

from __future__ import annotations

import json
import math
import re
from collections.abc import Callable, Collection, Iterable
from dataclasses import dataclass
from enum import StrEnum
from functools import partial
from typing import Any

from columba.contexts import LABELS as CONTEXT_LABELS
from columba.controller.delta import (
    DELTA_TOO_LARGE,
    HISTORY_REWRITTEN,
    PREVIOUS_UNAVAILABLE,
    Since,
)
from columba.controller.diff import Diff
from columba.controller.sanitize import code_span, sanitize
from columba.controller.triage import ROOT_AREA
from columba.session import E2E_REASON_TEXTS, UNFINISHED_HEADING, stop_text

REVIEW_EVENT = "COMMENT"
REQUEST_LIMIT = 60_000
INLINE_LIMIT = 50
SHA = re.compile(r"[0-9a-fA-F]{40}")
REVIEW_URL = re.compile(r"https://github\.com/[A-Za-z0-9._/#%+?=-]+")
_CLAUDE_MODEL = re.compile(r"claude-([a-z]+)-([0-9]+)-([0-9]+)(?:-.+)?")

LEVELS = (
    ("must_fix", "Must fix"),
    ("should_fix", "Should fix"),
    ("suggestion", "Suggestion"),
)


class Verdict(StrEnum):
    CHANGES_REQUESTED = "changes_requested"
    FIXES_RECOMMENDED = "fixes_recommended"  # Decisions Log 2026-12-09
    NO_BLOCKING_ISSUES = "no_blocking_issues"


class Reason(StrEnum):
    RESULT_HELD = "result held"
    PR_CLOSED = "PR closed"
    SUPERSEDED = "superseded"
    INVALID_RESULT = "invalid result"
    COVERAGE_INCOMPLETE = "coverage incomplete"
    REQUIRED_CHECKS_INCOMPLETE = "required checks incomplete"
    HEAD_REPO_MISSING = "the head repository no longer exists"
    PUSH_HISTORY_UNREADABLE = "push history unreadable"
    NO_PUSH = "no push found for this branch"
    HEAD_MISMATCH = "the latest push is not this head"
    UNKNOWN_PUSHER = "the pusher is unknown"
    PUSHER_NOT_IN_ROSTER = "the pusher is not in the roster"
    NOT_ELIGIBLE = "the PR is no longer eligible"  # draft, base or author
    REVIEW_FAILED = "review failed"
    PUBLICATION_FAILED = "publication failed"
    # E7 (story 7.6): the live session's reasons, session.E2E_REASON_TEXTS.
    UNFINISHED = "the review is unfinished"
    MODULES_UNKNOWN = "the modules this PR changes could not be read"
    E2E_ENV_FAILED = E2E_REASON_TEXTS["env_failed"]
    E2E_STACK_FAILED = E2E_REASON_TEXTS["stack_failed"]
    E2E_REQUIRED_CHECK_MISSING = E2E_REASON_TEXTS["required_check_missing"]
    E2E_REQUIRED_CHECK_UNRESOLVED = E2E_REASON_TEXTS["required_check_unresolved"]
    # Story 7.2 gate A2: a live review whose PR does not merge into its base.
    E2E_MERGE_CONFLICT = (
        "the end-to-end tests did not run (this PR does not merge cleanly into"
        " its base)"
    )
    # Milestone 2 (V2): Columba's Odoo stack is missing or half synced.
    E2E_NO_STACK = (
        "the end-to-end tests did not run (Columba's Odoo stack is missing or"
        " incomplete)"
    )


# Why E2E keeps a live review from a verdict (C9, `Report.env_problem()`).
E2E_REASONS = {
    "env_failed": Reason.E2E_ENV_FAILED,
    "stack_failed": Reason.E2E_STACK_FAILED,
    "required_check_missing": Reason.E2E_REQUIRED_CHECK_MISSING,
    "required_check_unresolved": Reason.E2E_REQUIRED_CHECK_UNRESOLVED,
}


class PauseReason(StrEnum):
    """Why the runaway guard stopped a review (FR35, story 1.5)."""

    FUNDS = "funds"  # its grant was limited by the month's room
    RUNAWAY = "runaway"  # its grant was the full runaway factor
    INTERRUPTED = "interrupted"  # Columba stopped while it ran, after spending
    # Story 3.2: interrupted, and too little of its budget is left to resume
    BUDGET_USED = "budget_used"


PAUSE_TEXT = {
    PauseReason.FUNDS: (
        "its next model call could have gone past the room left in this month's budget"
    ),
    PauseReason.RUNAWAY: "its next model call could have taken it past {factor}× "
    "its estimate",
    PauseReason.INTERRUPTED: "the review was interrupted when Columba stopped",
    PauseReason.BUDGET_USED: (
        "the review was interrupted when Columba stopped, and too little of its "
        "budget is left to resume it"
    ),
}


def pause_text(pause: PauseReason | str | None, runaway_factor: float | None) -> str:
    """Why a review is paused, in the controller's words (no model text)."""
    why = PAUSE_TEXT[PauseReason(pause)]
    if pause == PauseReason.RUNAWAY:
        # the config's own rule: a finite number, at least 1
        if (
            isinstance(runaway_factor, bool)
            or not isinstance(runaway_factor, int | float)
            or not math.isfinite(runaway_factor)
            or runaway_factor < 1
        ):
            raise ValueError("the runaway factor must be a finite number >= 1")
        why = why.format(factor=_short_number(runaway_factor))
    return why


def _short_number(value: float) -> str:
    return f"{value:.4f}".rstrip("0").rstrip(".")


class Status(StrEnum):
    QUEUED = "queued"
    RUNNING = "running"
    WAITING_FUNDS = "waiting_funds"
    WAITING_OK = "waiting_ok"
    E2E_BLOCKED = "e2e_blocked"
    CANCELLED = "cancelled"  # the PR closed or is no longer eligible
    PAUSED = "paused"  # FR35; resumable (story 3.2), so not final
    SUPERSEDED = "superseded"
    BASE_CHANGED = "base_changed"
    HELD = "held"
    DONE = "done"
    FAILED = "failed"


def _levels(findings: dict[str, Any]) -> set[str]:
    return {item["level"] for item in findings["findings"]}


def _by_severity(levels: Collection[str]) -> Verdict:
    """Decisions Log 2026-12-09: the verdict follows the most severe
    finding (Must fix, Should fix, else none or suggestions only)."""
    if "must_fix" in levels:
        return Verdict.CHANGES_REQUESTED
    if "should_fix" in levels:
        return Verdict.FIXES_RECOMMENDED
    return Verdict.NO_BLOCKING_ISSUES


def verdict(findings: dict[str, Any], blockers: Collection[object]) -> Verdict | None:
    levels = _levels(findings)
    if "must_fix" in levels:
        return Verdict.CHANGES_REQUESTED
    if blockers or any(area["status"] != "reviewed" for area in findings["coverage"]):
        return None
    return _by_severity(levels)


def verdict_reason(blockers: Collection[object]) -> Reason:
    return Reason.REQUIRED_CHECKS_INCOMPLETE if blockers else Reason.COVERAGE_INCOMPLETE


@dataclass(frozen=True)
class Decision:
    """A review's verdict, or its absence and why. Computed once, stored
    with the job's frozen results, and used for every later post (D2)."""

    verdict: Verdict | None
    reason: Reasons | None = None  # every reason there is no verdict

    def to_json(self) -> dict[str, Any]:
        reason: Any = self.reason
        if isinstance(reason, tuple):
            reason = [str(item) for item in reason]
        elif reason is not None:
            reason = str(reason)
        verdict = None if self.verdict is None else str(self.verdict)
        return {"verdict": verdict, "reason": reason}

    @classmethod
    def from_json(cls, data: Any) -> Decision | None:
        """The stored decision, or None if it is not one."""
        try:
            raw = data["reason"]
            if isinstance(raw, list):
                reason: Reasons | None = tuple(Reason(item) for item in raw)
                if len(reason) < 2:
                    return None
            else:
                reason = None if raw is None else Reason(raw)
            found = cls(
                None if data["verdict"] is None else Verdict(data["verdict"]), reason
            )
        except (TypeError, KeyError, ValueError):
            return None
        return found if (found.verdict is None) != (found.reason is None) else None


def decide(findings: dict[str, Any], blockers: Collection[object] = ()) -> Decision:
    """FR8: the verdict follows the most severe finding; no verdict when
    the code review is incomplete and has no Must fix. A live review's
    verdict is `decide_live`'s."""
    found = verdict(findings, blockers)
    if found is None:
        return Decision(None, verdict_reason(blockers))
    return Decision(found)


def decide_legacy(findings: dict[str, Any]) -> Decision:
    """The rule before 2026-12-09, for an archive with no stored verdict
    (made before story 2.6): a review already posted keeps the conclusion
    it was posted with (Astra gate, finding 2). Changes requested on a Must
    fix, no verdict on incomplete coverage, else no blocking issues."""
    if "must_fix" in _levels(findings):
        return Decision(Verdict.CHANGES_REQUESTED)
    if any(area["status"] != "reviewed" for area in findings["coverage"]):
        return Decision(None, Reason.COVERAGE_INCOMPLETE)
    return Decision(Verdict.NO_BLOCKING_ISSUES)


Reasons = Reason | tuple[Reason, ...]


def reason_text(reason: Reasons) -> str:
    """One reason, or several joined (story 2.6: coverage and E2E)."""
    if isinstance(reason, tuple):
        if not reason:
            raise ValueError("a controller reason is required")
        return "; ".join(str(Reason(item)) for item in reason)
    return str(Reason(reason))


def verdict_title(result: Verdict | None, reason: Reasons | None = None) -> str:
    match result:
        case Verdict.CHANGES_REQUESTED:
            return "Changes requested"
        case Verdict.FIXES_RECOMMENDED:
            return "Fixes recommended"
        case Verdict.NO_BLOCKING_ISSUES:
            return "No blocking issues"
        case None if reason is not None:
            return f"No verdict: {reason_text(reason)}"
        case _:
            raise ValueError("a verdict or a controller reason is required")


def _rerun_suffix(rerun: int) -> str:
    """Story 7.6 D11: rerun n >= 1 of a head is part of every remote key."""
    if type(rerun) is not int or rerun < 0:
        raise ValueError("a rerun is a non-negative integer")
    return f" rerun={rerun}" if rerun else ""


def started_marker(sha: str, rerun: int = 0, *, sample: bool = False) -> str:
    suffix = " sample" if sample else _rerun_suffix(rerun)
    return f"<!-- columba:started head={sha}{suffix} -->"


def review_marker(sha: str, rerun: int = 0, *, sample: bool = False) -> str:
    suffix = " sample" if sample else _rerun_suffix(rerun)
    return f"<!-- columba:head={sha}{suffix} -->"


def unfinished_review(body: str) -> bool:
    """Whether a posted review's headline (`render_review`) says it is
    unfinished."""
    headline = body.split("\n", 1)[0]
    return headline.startswith("**Columba review of ") and (
        f": {UNFINISHED_HEADING}" in headline
    )


def _model_name(model: str) -> str:
    match = _CLAUDE_MODEL.fullmatch(model)
    if match is None:
        return model
    family, major, minor = match.groups()
    return f"Claude {family.capitalize()} {major}.{minor}"


def done_by_line(
    models: Iterable[str],
    effort: str,
    version: str | None,
    cost: str,
    wall: str | None = None,
) -> str:
    names = _fit(" + ".join(_model_name(model) for model in models), 2000)
    harness = f"Claude Code {version}" if version else "Claude Code"
    line = f"Done by: {names} · {effort} effort · {harness} · {cost}"
    return f"{line} · {wall}" if wall else line


def duration_text(seconds: float) -> str:
    """41 s, 1 min 35 s, 14 min, 1 h 5 min."""
    whole = round(seconds)
    if whole < 60:
        return f"{max(whole, 0)} s"
    minutes, rest = divmod(whole, 60)
    if minutes < 10:
        return f"{minutes} min {rest} s" if rest else f"{minutes} min"
    minutes = round(seconds / 60)
    if minutes < 60:
        return f"{minutes} min"
    hours, minutes = divmod(minutes, 60)
    return f"{hours} h {minutes} min" if minutes else f"{hours} h"


def started_is_final(body: str) -> bool:
    return body.startswith(
        (
            "A newer commit ",
            "The base branch moved ",
            "Columba did not publish ",
            "Columba finished reviewing ",
            "Columba could not finish ",
            "Columba stopped reviewing ",
        )
    )


def started_body(
    sha: str,
    status: Status,
    *,
    gate_ratio: float,
    position: int | None = None,
    reason: Reasons | None = None,
    new_sha: str | None = None,
    verdict: Verdict | None = None,
    review_url: str | None = None,
    pause: PauseReason | None = None,
    runaway_factor: float | None = None,
    attempt: int | None = None,
    rerun: int = 0,
    sample: bool = False,
) -> str:
    short = f"`{sha[:7]}`"
    match Status(status):
        case Status.QUEUED:
            if type(position) is not int or position < 1:
                raise ValueError("queue position must be a positive integer")
            body = (
                f"Columba started reviewing {short}. "
                f"Waiting in the queue (position {position})."
            )
        case Status.RUNNING:
            # story 3.2 D7: a resumed review says which attempt is running
            resumed = ""
            if attempt is not None:
                if type(attempt) is not int or attempt < 2:
                    raise ValueError("a resumed attempt is 2 or more")
                resumed = f"Resumed (attempt {attempt}). "
            body = (
                f"Columba is reviewing {short}. {resumed}"
                "The Columba review check shows the current step."
            )
        case Status.WAITING_FUNDS:
            body = (
                f"Columba is waiting for budget to review {short}. "
                "It resumes on its own."
            )
        case Status.WAITING_OK:
            percentage = f"{gate_ratio:.4%}".removesuffix("%").rstrip("0").rstrip(".")
            body = (
                f"The review of {short} is estimated above {percentage}% "
                "of the monthly budget, so it waits for an approver's OK. "
                "To approve, someone listed in `github.gate_approvers` must "
                f"comment `/columba go {sha}` on this PR."
            )
        case Status.E2E_BLOCKED:
            body = (
                f"E2E tests are blocked for {short}: {Reason(reason)}. "
                "The code review goes on."
            )
        case Status.PAUSED:
            why = pause_text(pause, runaway_factor)
            body = (
                f"Columba paused its review of {short}: {why}. The work so far is kept."
            )
        case Status.SUPERSEDED:
            if not isinstance(new_sha, str) or not SHA.fullmatch(new_sha):
                raise ValueError("the new head must be a 40-character hex SHA")
            body = (
                f"A newer commit `{new_sha[:7]}` replaced {short}; this review stopped."
            )
        case Status.BASE_CHANGED:
            body = (
                f"The base branch moved since {short} was queued; this review stopped."
            )
        case Status.CANCELLED:
            if Reason(reason) not in (Reason.PR_CLOSED, Reason.NOT_ELIGIBLE):
                raise ValueError("a cancellation needs a closed or refusal reason")
            body = f"Columba stopped reviewing {short}: {Reason(reason)}."
        case Status.HELD:
            body = (
                f"Columba did not publish its result for {short}: "
                "it contained personal data."
            )
        case Status.DONE:
            label = verdict_title(verdict, reason)
            body = (
                f"Columba finished reviewing {short}: {label[:1].lower()}{label[1:]}."
            )
            if review_url is not None:
                if not isinstance(review_url, str) or not REVIEW_URL.fullmatch(
                    review_url
                ):
                    raise ValueError("a GitHub review URL is required")
                body += f" The review: {review_url}"
        case Status.FAILED:
            body = f"Columba could not finish reviewing {short}."
    return f"{body}\n\n{started_marker(sha, rerun, sample=sample)}"


def _wire_size(value: Any) -> int:
    return len(json.dumps(value, ensure_ascii=False, separators=(",", ":")))


def _fit(value: str, limit: int | None, render: Callable[[str], str] = sanitize) -> str:
    full = render(value)
    if limit is None or _wire_size(full) - 2 <= limit:
        return full
    best = render("…")
    low, high = 0, len(value) - 1
    while low <= high:
        middle = (low + high) // 2
        candidate = render(value[:middle].rstrip() + "…")
        if _wire_size(candidate) - 2 <= limit:
            best = candidate
            low = middle + 1
        else:
            high = middle - 1
    return best


def _location(item: dict[str, Any], limit: int | None) -> str:
    path = item.get("path")
    if not path:
        return "PR"
    line = item.get("line")
    start = item.get("start_line")
    suffix = f":{line}" if line else ""
    if start and line and start != line:
        suffix = f":{start}-{line}"

    def with_line(value: str) -> str:
        return code_span(value + suffix)

    if limit is not None and _wire_size(with_line("…")) - 2 > limit:
        return _fit(path + suffix, limit, code_span)
    return _fit(path, limit, with_line)


def finding_paragraph(item: dict[str, Any], render: Callable[[str], str]) -> str:
    return f"{render(item['what'])} {render(item['why'])}"


def _details(item: dict[str, Any], limit: int | None) -> tuple[str, str]:
    return (
        finding_paragraph(item, partial(_fit, limit=limit)),
        f"**Fix:** {_fit(item['fix'], limit)}",
    )


def _coverage_row(
    area: dict[str, Any], *, files: bool = True, note: bool = True
) -> str:
    """One coverage row; `files` and `note` False leave only name and status."""
    table_text = partial(sanitize, table=True)
    name = area["area"]
    if (grouped := area.get("areas")) and grouped != [name]:
        name += f" ({', '.join(grouped)})"
    paths = area.get("files", []) if files else []
    listed = [
        _fit(file, 100, lambda value: code_span(value, table=True))
        for file in paths[:8]
    ]
    if len(paths) > len(listed):
        listed.append(f"{len(paths) - len(listed)} more files")
    text = _fit(area.get("note", ""), 240, table_text) if note else ""
    contents = ", ".join(listed)
    if text:
        contents += (" — " if contents else "") + text
    return f"| {_fit(name, 120, table_text)} | {area['status']} | {contents} |"


CROSS_AREA = "cross-area"  # a finding's area from the cross-area pass (story 3.1)
COVERAGE_HEADER = ("| Area | Status | Files |", "|---|---|---|")
COVERAGE_INLINE = 5  # more coverage rows than this are collapsed (story 3.1)
COVERAGE_ALLOWANCE = 2400
_STATUS_RANK = {"reviewed": 0, "partial": 1, "not_reviewed": 2}


def _coverage_table(rows: list[dict[str, Any]]) -> list[str]:
    """Every row's name and status first; files and notes in what is left
    of the allowance, incomplete areas first (story 3.1)."""
    if not rows:
        return []
    bare = [_coverage_row(row, files=False, note=False) for row in rows]
    left = COVERAGE_ALLOWANCE - sum(_wire_size(line) for line in bare)
    if left < 0:  # too many areas even for names alone
        row = partial(_coverage_row, files=False, note=False)
        return _optional("Coverage", rows, row, header=COVERAGE_HEADER)
    lines = bare.copy()
    for index in sorted(
        range(len(rows)), key=lambda i: rows[i]["status"] == "reviewed"
    ):
        for files in (True, False):
            line = _coverage_row(rows[index], files=files)
            extra = _wire_size(line) - _wire_size(bare[index])
            if extra <= left:
                lines[index] = line
                left -= extra
                break
    return ["", "### Coverage", *COVERAGE_HEADER, *lines]


def _area_files(name: str, files: list[str]) -> list[str]:
    if name == ROOT_AREA:
        return [file for file in files if "/" not in file]
    return [file for file in files if file.startswith(f"{name}/")]


def _per_area(coverage: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """One row per area: a group entry gives each of its `areas` its status,
    files and note, and its other areas' rows point to the first area's note
    only while that row still shows it; an area named twice keeps its least
    complete status."""
    rows: dict[str, dict[str, Any]] = {}
    # (area, row) per area of a grouped entry whose note is worth pointing at
    noted_groups: list[list[tuple[str, dict[str, Any]]]] = []
    for entry in coverage:
        grouped = entry.get("areas")
        members: list[tuple[str, dict[str, Any]]] = []
        for name in grouped or [entry["area"]]:
            row = {"area": name, "status": entry["status"]}
            files = entry.get("files", [])
            if grouped:
                files = _area_files(name, files)
            if files:
                row["files"] = files
            if entry.get("note"):
                row["note"] = entry["note"]
            members.append((name, row))
            prior = rows.get(name)
            if prior is None or (
                _STATUS_RANK[row["status"]] > _STATUS_RANK[prior["status"]]
            ):
                rows[name] = row
        if grouped and len(grouped) > 1 and entry.get("note"):
            noted_groups.append(members)
    for members in noted_groups:
        (first_name, first_row), others = members[0], members[1:]
        if rows.get(first_name) is not first_row:
            continue  # another entry took the first area's row over
        pointer = f"Same note as `{first_name}`."
        for name, row in others:
            if rows.get(name) is row:
                row["note"] = pointer
    return list(rows.values())


def _coverage(findings: dict[str, Any], fan_out: bool) -> list[str]:
    """Incomplete areas only; every area, one row each, when the PR fanned
    out (story 3.1 D5), collapsed when there are more than COVERAGE_INLINE."""
    coverage = findings["coverage"]
    if not fan_out:
        return _coverage_table(
            [area for area in coverage if area["status"] != "reviewed"]
        )
    rows = _per_area(coverage)
    lines = _coverage_table(rows)
    if len(rows) <= COVERAGE_INLINE:
        return lines
    reviewed = sum(row["status"] == "reviewed" for row in rows)
    title = f"{reviewed} of {len(rows)} areas reviewed"
    heading, table = lines[:2], lines[2:]
    return [
        *heading,
        f"<details><summary>{title}</summary>",
        "",
        *table,
        "",
        "</details>",
    ]


PREVIOUS_STATUSES = (
    ("fixed", "fixed", "Fixed"),
    ("still_present", "still present", "Still present"),
    ("not_applicable", "no longer applicable", "No longer applicable"),
)


def _impact(findings: dict[str, Any]) -> list[str]:
    entries = findings.get("impact")
    if not entries:
        return []
    instances = {"ch_pl": "Switzerland–Poland", "nordic": "Nordic"}
    expected = {
        "affected": "Affected",
        "not_affected": "Not affected",
        "unknown": "Unknown",
    }
    lines = [
        "",
        "### Expected impact (untested)",
        "",
        "| Instance | Expected | Why |",
        "|---|---|---|",
    ]
    for item in entries:
        why = _fit(item["why"], 500, partial(sanitize, table=True))
        lines.append(
            f"| {instances[item['instance']]} | {expected[item['expected']]} | {why} |"
        )
    return lines


PREVIOUS_INLINE = 5  # more previous findings than this are collapsed (3.3 D6)
PREVIOUS_ALLOWANCE = 2400
FULL_REVIEW_TEXT = {  # controller text (story 3.3 D6)
    HISTORY_REWRITTEN: "the branch history was rewritten since {sha}",
    PREVIOUS_UNAVAILABLE: "the comparison with {sha} could not be read",
    DELTA_TOO_LARGE: "too many files changed since {sha} for a delta review",
}


def _since(findings: dict[str, Any], since: Since | None) -> list[str]:
    """Story 3.3 D6: what became of the previous review's findings, or why
    this head got a full review."""
    if since is None:
        return []
    sha = code_span(since.head_sha[:7])
    if since.full_reason is not None:
        text = FULL_REVIEW_TEXT.get(
            since.full_reason, FULL_REVIEW_TEXT[HISTORY_REWRITTEN]
        )
        return [f"Full review: {text.format(sha=sha)}.", ""]
    previous = [
        *((findings.get("previous") or {}).get("findings") or ()),
        *(
            {"title": f"End-to-end case {case_id}", "status": status}
            for case_id, status in since.cases
        ),
    ]
    counts = ", ".join(
        f"{sum(item['status'] == status for item in previous)} {words}"
        for status, words, _ in PREVIOUS_STATUSES
    )
    line = f"**Since the last review ({sha}):** {counts}."
    unconfirmed = sum(status == "unconfirmed" for _, status in since.cases)
    if unconfirmed:
        noun = "failure" if unconfirmed == 1 else "failures"
        line += f" {unconfirmed} end-to-end {noun} unconfirmed."
    if rechecked := findings.get("rechecked"):
        names = ", ".join(_fit(name, 120) for name in rechecked[:20])
        more = f" and {len(rechecked) - 20} more" if len(rechecked) > 20 else ""
        line += f" Re-checked in full: {names}{more}."
    labels = {status: label for status, _, label in PREVIOUS_STATUSES}
    labels["unconfirmed"] = "Unconfirmed"
    rows = []
    remaining = PREVIOUS_ALLOWANCE
    for index, item in enumerate(previous):
        row = f"- {labels[item['status']]} · {_fit(item['title'], 120)}"
        if item.get("path"):
            row += f" ({_fit(item['path'], 120, code_span)})"
        remaining -= _wire_size(row)
        if remaining < 0:
            rows.append(f"- {len(previous) - index} more omitted.")
            break
        rows.append(row)
    if not rows:
        return [line, ""]
    if len(previous) <= PREVIOUS_INLINE:
        return [line, *rows, ""]
    title = f"{len(previous)} previous findings"
    return [
        line,
        f"<details><summary>{title}</summary>",
        "",
        *rows,
        "",
        "</details>",
        "",
    ]


# Decisions Log 2026-12-09: the review has a section for people, apart
# from what the author's agent acts on. "Needs human attention" holds only
# what an agent cannot do, each item tagged by where it comes from: the
# reviewer's `human_needed` (by its `kind`) and `questions`, e2e.json's
# `not_tested`, the required checks without a clear result, and an
# unfinished review's notes `left`. Code findings never go there.
HUMAN_HEADING = "### Needs human attention"
HUMAN_NOTHING = "**Needs human attention:** nothing."
AGENT_HEADING = "### For the author's agent"
HUMAN_TAGS = (
    ("decision", "Decision"),
    ("deploy", "Deploy"),
    ("manual_test", "Manual test"),
    ("check", "Required check"),
    ("left", "Not done"),
)
ENVIRONMENT_ALLOWANCE = 2400  # all environment notes together
# Results written before `human_needed[].kind` existed: the reviewer's own
# lead-in says what an item is. Only these few forms are recognized, and
# an environment lead-in counts only for a statement: an item that also
# asks someone to act stays for a person, as a deploy step.
_LEGACY_ENVIRONMENT = re.compile(
    r"deployment condition of the review\b|environment, not (?:the|this)\b", re.I
)
_LEGACY_DEPLOY = re.compile(r"deploy(?:ment)?(?: note| step)?\s*:\s*", re.I)
_ASKS = re.compile(
    r"(?:^|\n|[,.;:!?—]\s+)\s*"
    r"(?:(?:before|after)\s+(?:the\s+)?(?:merg(?:e|ing)|deploy(?:ment|ing)?)\s+)?"
    r"(?:please|check|confirm|make sure|ensure|verify|validate|review|test|"
    r"run|re-?run|deploy|upgrade|restart|update|apply|wait|hold|merge|rebase|"
    r"coordinate|do not|don't|(?:can|could|would) you)\b"
    r"|\b(?:should|must|needs? to|has to|have to|required to)\b",
    re.I,
)


def human_kind(item: dict[str, Any]) -> str:
    """decision, deploy or environment: the item's `kind`, or for a result
    written before it, its lead-in."""
    kind = item.get("kind")
    if kind in ("decision", "deploy", "environment"):
        return kind
    text = item["reason"]
    if match := _LEGACY_ENVIRONMENT.match(text):
        return "deploy" if _ASKS.search(text[match.end() :]) else "environment"
    return "deploy" if _LEGACY_DEPLOY.match(text) else "decision"


def _human_text(item: dict[str, Any]) -> str:
    text = item["reason"]
    if human_kind(item) == "deploy" and (match := _LEGACY_DEPLOY.match(text)):
        rest = text[match.end() :]
        text = rest[:1].upper() + rest[1:] if rest else text
    return text


def environment_notes(findings: dict[str, Any]) -> list[str]:
    """The reviewer's notes on Columba's test environment, kept out of the
    human section and shown once with the environment's details, within
    one shared allowance."""
    items = [
        item
        for item in findings.get("human_needed", [])
        if human_kind(item) == "environment"
    ]
    rows: list[str] = []
    remaining = ENVIRONMENT_ALLOWANCE
    for index, item in enumerate(items):
        row = f"- {_fit(item['reason'], 1000)}"
        remaining -= _wire_size(row)
        if remaining < 0:
            rows.append(f"- {len(items) - index} more environment notes omitted.")
            break
        rows.append(row)
    return rows


def _environment_part(notes: list[str]) -> list[str]:
    return ["", "**Test environment**", "", *notes] if notes else []


@dataclass(frozen=True)
class HumanItems:
    """What only a person can do, by tag (`HUMAN_TAGS`)."""

    rows: tuple[tuple[str, str], ...]

    @property
    def needed(self) -> bool:
        return bool(self.rows)


def human_items(
    findings: dict[str, Any],
    *,
    not_tested: Iterable[dict[str, Any]] = (),
    checks: Iterable[str] = (),
    left: Iterable[dict[str, Any]] = (),
) -> HumanItems:
    items: dict[str, list[str]] = {tag: [] for tag, _ in HUMAN_TAGS}
    for item in findings.get("human_needed", []):
        kind = human_kind(item)
        if kind != "environment":
            items[kind].append(_fit(_human_text(item), 1000))
    items["decision"].extend(
        f"{_location(item, 120)}: {_fit(item['question'], 1000)}"
        for item in findings.get("questions", [])
    )
    items["manual_test"].extend(
        f"{_fit(item['what'], 200)} — {_fit(item['why'], 300)}" for item in not_tested
    )
    items["check"].extend(checks)
    items["left"].extend(
        f"{_fit(item['what'], 300)} — {_fit(item['why'], 300)}" for item in left
    )
    return HumanItems(
        tuple((label, text) for tag, label in HUMAN_TAGS for text in items[tag])
    )


def human_marker(needed: bool) -> str:
    """Whether the review needs a person; before the head marker, which
    ends the body (`publisher.review_marker_pattern`)."""
    return f"<!-- columba:human={'yes' if needed else 'no'} -->"


_HUMAN_MARKER = re.compile(r"^<!-- columba:human=(yes|no) -->$", re.MULTILINE)


def human_attention(body: str) -> bool | None:
    """What a posted review's marker says: whether it needs a person; None
    for a review posted before the marker."""
    found = _HUMAN_MARKER.findall(body)
    return None if not found else found[-1] == "yes"


def _human_section(items: HumanItems, *, limit: int | None = None) -> list[str]:
    """The section for people, one line per item; a single line when
    nothing needs a person."""
    if not items.needed:
        return [HUMAN_NOTHING, ""]
    rows = [f"- **{label}** · {text}" for label, text in items.rows]
    lines = [HUMAN_HEADING, ""]
    remaining = limit
    for index, row in enumerate(rows):
        if remaining is not None:
            remaining -= _wire_size(row)
            if remaining < 0:
                lines.append(f"- {len(rows) - index} more items omitted.")
                break
        lines.append(row)
    return [*lines, ""]


def _optional(
    title: str,
    items: list[dict[str, Any]],
    row: Callable[[dict[str, Any]], str],
    *,
    header: Iterable[str] = (),
) -> list[str]:
    if not items:
        return []
    rows = ["", f"### {title}", *header]
    remaining = 2400
    for index, item in enumerate(items):
        line = row(item)
        remaining -= _wire_size(line)
        if remaining < 0:
            rows.extend(("", f"{len(items) - index} entries omitted."))
            break
        rows.append(line)
    return rows


OUTCOME_MARKS = {"pass": "✓", "fail": "✗"}
OUTCOME_WORDS = {
    "pass": "passed",
    "fail": "failed",
    "missing": "missing",
    "blocked": "blocked",
    "skipped": "skipped",
    "not_run": "not run",
}
ISSUE_WORDS = {
    "crash": "server error",
    "wrong_result": "wrong result",
    "stuck": "could not go on",
    "layout": "broken page",
    "console_error": "JavaScript errors",
    "access": "access problem",
    "slow": "too slow",
    "other": "other problem",
}
E2E_CASES_LIMIT = 12_000
COMPACT_CASES_LIMIT = 2400
# Milestone 2 (V2): the stack is missing or half synced, a Columba problem.
NO_STACK_TEXT = (
    "The end-to-end tests did not run: Columba's Odoo stack is missing or"
    " incomplete (a problem on Columba's side, not this pull request's)."
)
# Story 7.2 gate A6: E2E is off in Columba's configuration.
E2E_DISABLED_TEXT = "The end-to-end tests are turned off in Columba's configuration."
# Story 2.8 D3: the PR's state, not the environment's.
MERGE_CONFLICT_TEXT = (
    "The end-to-end tests did not run (this PR does not merge cleanly into {base};"
    " merge or rebase it and push)."
)


def _sentence(text: str) -> str:
    return f"{text[:1].upper()}{text[1:]}."


def _age(days: float | None) -> str:
    if days is None:
        return ""
    if days < 1:
        return " (less than a day old)"
    whole = round(days)
    return f" ({whole} day{'s' if whole != 1 else ''} old)"


DETAILS_SUMMARY = "Details and fix"


def severity_counts(items: Iterable[dict[str, Any]], extra_should: int = 0) -> str:
    """ "1 must fix · 2 suggestions": the findings per severity, for the
    verdict line, `extra_should` failing cases no finding cites counted as
    Should fix; empty without findings."""
    levels = [item["level"] for item in items] + ["should_fix"] * extra_should
    parts = []
    for level, singular, plural in (
        ("must_fix", "must fix", "must fix"),
        ("should_fix", "should fix", "should fix"),
        ("suggestion", "suggestion", "suggestions"),
    ):
        if count := levels.count(level):
            parts.append(f"{count} {singular if count == 1 else plural}")
    return " · ".join(parts)


def _verdict_line(
    sha: str, label: str, findings: dict[str, Any], extra_should: int = 0
) -> str:
    """The headline: `unfinished_review` and the publisher read its first
    part, `**Columba review of `<sha7>`: <label>**`."""
    line = f"**Columba review of `{sha[:7]}`: {label}**"
    if counts := severity_counts(findings["findings"], extra_should):
        line += f" · {counts}"
    return line


def _collapsed(summary: str, body: list[str]) -> list[str]:
    """One collapsed block; its body's Markdown renders (a blank line after
    the summary)."""
    if not body:
        return []
    return [
        "",
        "<details>",
        f"<summary>{summary}</summary>",
        "",
        *body,
        "",
        "</details>",
    ]


def _summary(findings: dict[str, Any]) -> str:
    return _fit(findings["summary"], 3000, lambda value: sanitize(value, block=True))


@dataclass(frozen=True)
class _Limits:
    location: int | None
    detail: int | None
    inline: int
    suggestions: bool = True
    should_details: bool = True


COMPACT = _Limits(120, 0, 0, suggestions=False, should_details=False)


def _assemble(
    findings: dict[str, Any],
    diff: Diff,
    common: list[str],
    optional: list[str],
    limits: _Limits,
    extra: Iterable[str] = (),
) -> dict[str, Any]:
    """`extra`: lines after the findings (a failing case no finding
    cites)."""
    lines = common.copy()
    comments = []
    omitted_suggestions = omitted_should_details = omitted_must_details = 0
    for level, label in LEVELS:
        items = [item for item in findings["findings"] if item["level"] == level]
        if not items:
            continue
        if level == "suggestion" and not limits.suggestions:
            omitted_suggestions = len(items)
            continue
        for item in items:
            title = _fit(item["title"], limits.location)
            if item.get("area") == CROSS_AREA:
                title = f"Cross-area · {title}"
            lines.append(
                f"- **{label}** · {title} ({_location(item, limits.location)})"
            )
            detail = limits.detail != 0 and (
                level != "should_fix" or limits.should_details
            )
            path, line, start = item["path"], item.get("line"), item.get("start_line")
            if (
                detail
                and len(comments) < limits.inline
                and diff.commentable(path, line, start)
            ):
                body = "\n\n".join(
                    (f"**{label}: {title}**", *_details(item, limits.detail))
                )
                comment = {"path": path, "line": line, "side": "RIGHT", "body": body}
                if start is not None and start != line:
                    comment.update(start_line=start, start_side="RIGHT")
                comments.append(comment)
            elif detail:  # not on a line of the diff: collapsed under its line
                lines.extend(("", f"  <details><summary>{DETAILS_SUMMARY}</summary>"))
                for paragraph in _details(item, limits.detail):
                    lines.extend(("", f"  {paragraph}"))
                lines.extend(("", "  </details>"))
            elif level == "should_fix":
                omitted_should_details += 1
            else:
                omitted_must_details += 1
    lines.extend(extra)
    if limits.detail is not None:
        lines.extend(("", "Details shortened to fit GitHub's size limit."))
    for count, label in (
        (omitted_suggestions, "suggestions"),
        (omitted_should_details, "should-fix details"),
        (omitted_must_details, "must-fix details"),
    ):
        if count:
            lines.append(f"- {count} {label} omitted.")
    lines.extend(optional)
    # one blank line between blocks: a block left out leaves no gap
    lines = [line for i, line in enumerate(lines) if line or (i and lines[i - 1] != "")]
    sha = findings["head_sha"]
    payload = {"event": REVIEW_EVENT, "commit_id": sha, "body": "\n".join(lines)}
    if comments:
        payload["comments"] = comments
    return payload


def render_review(
    findings: dict[str, Any],
    diff: Diff,
    *,
    blockers: Collection[object] = (),
    inline: bool = True,
    done_by: str | None = None,
    decision: Decision | None = None,
    fan_out: bool = False,
    since: Since | None = None,
) -> dict[str, Any]:
    """`fan_out`: the PR was reviewed area by area; the coverage then lists
    every area (story 3.1). `since`: the previous review, for a delta or a
    full review that says why (story 3.3)."""
    sha = findings["head_sha"]
    if decision is None:
        decision = decide(findings, blockers)
    label = verdict_title(decision.verdict, decision.reason)
    headline = [_verdict_line(sha, label, findings), "", *_since(findings, since)]
    impact = _impact(findings)
    notes = environment_notes(findings)

    def optional(environment: bool, compact: bool) -> list[str]:
        return [
            *_coverage(findings, fan_out),
            *_collapsed(
                "Summary and expected impact" if impact else "Summary",
                [
                    _summary(findings),
                    *impact,
                    *(_environment_part(notes) if environment else ()),
                ],
            ),
        ]

    i = INLINE_LIMIT if inline else 0
    steps = (
        _Limits(None, None, i),
        _Limits(120, 600, i),
        _Limits(120, 160, i),
        _Limits(120, 80, i, suggestions=False),
        _Limits(120, 80, i, suggestions=False, should_details=False),
        _Limits(120, 50, i // 2, suggestions=False, should_details=False),
        _Limits(120, 20, i // 5, suggestions=False, should_details=False),
        COMPACT,
    )
    return _fitted(
        findings,
        diff,
        headline=headline,
        human=human_items(findings),
        optional=optional,
        footer=[*([done_by] if done_by else [])],
        steps=steps,
    )


def _fitted(
    findings: dict[str, Any],
    diff: Diff,
    *,
    headline: list[str],
    human: HumanItems,
    optional: Callable[[bool, bool], list[str]],
    footer: list[str],
    steps: tuple[_Limits, ...],
    extra: Callable[[bool], list[str]] | None = None,
) -> dict[str, Any]:
    """The body under GitHub's size limit: the full form first, then the
    environment notes cut (Astra gate, finding 7), then shorter and fewer
    finding and case details, then the human section's overflow cut."""
    sha = findings["head_sha"]
    marks = [human_marker(human.needed), review_marker(sha)]

    def build(limits: _Limits, environment: bool, limit: int | None):
        common = [*headline, *_human_section(human, limit=limit), AGENT_HEADING, ""]
        compact = limits == COMPACT
        tail = [*optional(environment, compact), "", *footer, *marks]
        return _assemble(
            findings, diff, common, tail, limits, extra(compact) if extra else ()
        )

    tries = [(steps[0], True, None), *((step, False, None) for step in steps)]
    tries.append((COMPACT, False, 2400))
    for limits, environment, limit in tries:
        payload = build(limits, environment, limit)
        if _wire_size(payload) < REQUEST_LIMIT:
            return payload
    # At most 100 rows, each with two 120-character fields, plus fixed sections.
    raise ValueError("review exceeds the publication size limit")


# --- E7: a live review (story 7.6) ----------------------------------------------
#
# Controller text around the agent's: every sentence below is the
# controller's; the agent's titles, `checked`, notes and not_tested go
# through `_fit` (sanitized) and reach GitHub only past the publication
# guard. A method record's `failure` is never rendered (ADR 0006).

DATABASE_NAMES = {"anon": "the anonymized copy", "scratch": "the scratch database"}
DATABASE_STATE_WORDS = {
    "ready": "ready",
    "data_only": "queried only, never served",
    "empty": "not installed",
    "failed": "could not be brought up",
    "unavailable": "unavailable",
}
DATABASE_REASON_WORDS = {
    "template_missing": "the anonymized template is missing",
    "template_too_old": "the anonymized template is too old",
    "ahead": "it already holds a later version of a changed module",
    "replay": "a replay only queries it",
    "base_step_failed": "it could not be brought up to the base branch",
    "pr_step_failed": "this pull request's upgrade or install failed",
    "stack_failed": (
        "the scratch database could not be installed at the stack's pins"
        " (a stack problem, not this pull request's)"
    ),
}
COPY_STATE_TEXT = {
    "ahead": (
        "The test copy already holds {module} at a later version than this PR:"
        " its upgrade path was tested on a fresh database only."
    ),
    "unknown": "Whether the test copy already holds {module}'s change is unknown.",
}
COMPANION_REASON_WORDS = {
    "outside_roster": "its author is not on the roster",
    "no_push_proof": "no push by a roster member was found on its head",
    "not_own_commit": "the commit is not one of that pull request's own",
    "merge_conflict": "it does not merge cleanly into its base",
    "app_not_installed": "Columba cannot read its repository",
    "outside_stack": "its repository is not part of the Odoo stack",
}
GITHUB_STATE_WORDS = {
    "open": "open on GitHub",
    "merged": "merged on GitHub",
    "closed": "closed on GitHub without a merge",
}
DEPLOY_ORDER_WORDS = {"pr": "this pull request first", "companions": "companions first"}
CASE_KIND_WORDS = {
    "test": "module tests",
    "browser": "browser check",
    "shell": "Odoo shell",
    "script": "script",
    "upgrade": "upgrade",
    "deploy_order": "deployment order",
}
CAUSE_WORDS = {
    "yes": "caused by this pull request",
    "no": "not caused by this pull request (shown on the base)",
    "unknown": "cause unknown",
}
DERIVED_TEXT = "outcome from the test records"
DROPPED_TEXT = "{n} references to test runs or cases that did not finish were dropped."
NO_CASE_YET = "No end-to-end case ran yet."
NO_RESULT_WORDS = "no result"
PROGRESS_WORDS = {"done": "done", "partial": "partial", "started": "started"}
NOTES_ONLY_SUMMARY = (
    "The review stopped before it wrote its findings. What it investigated"
    " follows; what is left is listed under Needs human attention."
)


_LEVEL_RANK = {"suggestion": 0, "should_fix": 1, "must_fix": 2}


def pr_failures(report: Any) -> list[Any]:
    """The cases failing because of the PR."""
    return [
        result
        for result in report.cases
        if result.outcome == "fail" and result.case["caused_by_pr"] == "yes"
    ]


def _citing(case_id: str, findings: dict[str, Any]) -> list[dict[str, Any]]:
    return [
        item
        for item in findings["findings"]
        if case_id in ((item.get("verified") or {}).get("cases") or ())
    ]


def case_severity(case_id: str, findings: dict[str, Any]) -> str:
    """The most severe finding citing the case; Should fix when none does."""
    levels = [item["level"] for item in _citing(case_id, findings)]
    return max(levels, key=_LEVEL_RANK.__getitem__) if levels else "should_fix"


def uncited_failures(report: Any, findings: dict[str, Any]) -> list[Any]:
    """Cases failing because of the PR that no finding cites: each shows
    as a Should fix line among the findings (Astra gate, finding 4)."""
    return [r for r in pr_failures(report) if not _citing(r.id, findings)]


def decide_live(report: Any, findings: dict[str, Any]) -> Decision:
    """D5, C9's rule for a live review. `report` is a `report.Report`,
    `findings` the findings as they publish (coverage completed).

    Decisions Log 2026-12-09: the verdict follows the most severe finding,
    and a case failing because of the PR takes the severity of the most
    severe finding that cites it, Should fix when none does. A Must fix
    gives "Changes requested" whatever else is open; in a finished review,
    a case failing because of the PR whose own severity is Should fix gives
    "Fixes recommended" whatever else is open, as it gave a verdict before.
    Anything else needs every reason below cleared (Astra gate, finding 1:
    one finding's failure never combines with another's severity)."""
    levels = _levels(findings)
    if "must_fix" in levels:
        return Decision(Verdict.CHANGES_REQUESTED)
    # ADR 0011, D7: an unfinished review has no verdict unless a Must fix,
    # so a case failing because of the PR counts only when the review
    # finished.
    failing = [] if report.unfinished else pr_failures(report)
    proven = {case_severity(result.id, findings) for result in failing}
    if "should_fix" in proven:
        return Decision(Verdict.FIXES_RECOMMENDED)
    levels |= proven
    reasons: list[Reason] = []
    if any(area["status"] != "reviewed" for area in findings["coverage"]):
        reasons.append(Reason.COVERAGE_INCOMPLETE)
    if report.unfinished:
        reasons.append(Reason.UNFINISHED)
    if not report.modules_known:  # gate A6: no clean verdict without them
        reasons.append(Reason.MODULES_UNKNOWN)
    status = report.env_status
    if status is not None and status["e2e"] == "merge_conflict":
        reasons.append(Reason.E2E_MERGE_CONFLICT)  # story 7.2 gate A2
    if status is not None and status["e2e"] == "no_stack":
        reasons.append(Reason.E2E_NO_STACK)  # milestone 2, V2
    if (problem := report.env_problem()) is not None:
        reasons.append(E2E_REASONS[problem])
    states = {check.state for check in report.checks()}
    if "missing" in states:
        reasons.append(Reason.E2E_REQUIRED_CHECK_MISSING)
    if "unresolved" in states:
        reasons.append(Reason.E2E_REQUIRED_CHECK_UNRESOLVED)
    if not reasons:
        return Decision(_by_severity(levels))
    return Decision(None, reasons[0] if len(reasons) == 1 else tuple(reasons))


def _environment_lines(report: Any) -> list[str]:
    status = report.env_status
    if status is None:
        return []
    parts = []
    for name, (state, reason) in report.database_states().items():
        text = f"{DATABASE_NAMES[name]}: {DATABASE_STATE_WORDS[state]}"
        if name == "anon" and status["template_age_days"] is not None:
            text += f"{_age(status['template_age_days'])}"
        if reason in DATABASE_REASON_WORDS:
            text += f", {DATABASE_REASON_WORDS[reason]}"
        parts.append(text)
    lines = [f"Databases: {'; '.join(parts)}."] if parts else []
    for module, entry in sorted(status["copy_state"].items()):
        if entry["state"] in COPY_STATE_TEXT:
            text = COPY_STATE_TEXT[entry["state"]]
            lines.append(text.format(module=code_span(module)))
    return lines


def _companion_lines(report: Any, org: str) -> list[str]:
    status = report.env_status
    lines = []
    for companion in (status or {}).get("companions", ()):
        name = f"{org}/{companion['repo']}#{companion['number']}"
        if state := GITHUB_STATE_WORDS.get(companion.get("github_state")):
            name += f" ({state})"
        match companion["eligibility"]:
            case "run":
                line = f"Reviewed with {name}"
                if companion["head_sha"]:
                    line += f" at `{companion['head_sha'][:7]}`"
            case "read_only":
                why = COMPANION_REASON_WORDS.get(companion["reason"])
                line = f"{name} was read only" + (f": {why}" if why else "")
            case _:
                line = f"{name} was not readable"
        lines.append(line + ".")
    if orders := report.deploy_orders():
        words = "; ".join(DEPLOY_ORDER_WORDS[first] for first in orders)
        lines.append(f"Deploy orders tried: {words}.")
    return lines


def _live_case_line(result: Any, *, short: bool = False) -> str:
    """A case, in full (its title, outcome and what was checked, step by
    step); `short`: a case that leaves nothing to fix in this PR, its
    `checked` shortened, and left out for a pass."""
    case = result.case
    mark = OUTCOME_MARKS.get(case["outcome"], "–")
    where = f"{CASE_KIND_WORDS[case['kind']]} on {DATABASE_NAMES[case['database']]}"
    where += f", code `{case['code']}`"
    if case["context"] in CONTEXT_LABELS:
        where += f", {CONTEXT_LABELS[case['context']]}"
    detail = OUTCOME_WORDS[case["outcome"]]
    if case["outcome"] == "fail":
        if case.get("failed_step") is not None:
            detail += f" at step {case['failed_step']}"
        if case["issue"] in ISSUE_WORDS:
            detail += f" ({ISSUE_WORDS[case['issue']]})"
        detail += f", {CAUSE_WORDS[result.cause]}"
    if result.derived:
        detail += f" ({DERIVED_TEXT})"
    title = _fit(case["title"], 200)
    line = f"- {mark} {case['id']} · {where} · {title}: {detail}."
    if short and case["outcome"] == "pass":
        return line
    return f"{line} {_fit(case['checked'], SHORT_CHECKED if short else 500)}"


SHORT_CHECKED = 240
CASE_GROUPS = (  # Decisions Log 2026-12-09: what needs the PR fixed first
    ("pr", "Failures caused by this PR"),
    ("unknown", "Failures of unknown cause"),
    ("other", "Other cases"),
)


def _case_group(result: Any) -> str:
    if result.outcome == "fail" and result.cause in ("yes", "unknown"):
        return "pr" if result.cause == "yes" else "unknown"
    return "other"


def e2e_counts(report: Any) -> str:
    """The collapsed block's summary: "End-to-end tests: 4 passed · 2
    failed, caused by this PR · 1 blocked"."""
    status = report.env_status
    if status is not None and status["e2e"] != "runs":
        return "End-to-end tests: did not run"
    counted: dict[str, int] = {}
    for result in report.cases:
        if result.outcome == "fail":
            key = f"failed, {CAUSE_COUNT_WORDS[result.cause]}"
        else:
            key = OUTCOME_WORDS[result.outcome]
        counted[key] = counted.get(key, 0) + 1
    if not counted:
        return "End-to-end tests: no case ran"
    order = [
        "passed",
        *(f"failed, {CAUSE_COUNT_WORDS[c]}" for c in ("yes", "unknown", "no")),
        *(OUTCOME_WORDS[o] for o in ("blocked", "skipped", "not_run", "missing")),
    ]
    parts = [f"{counted[key]} {key}" for key in order if key in counted]
    return f"End-to-end tests: {' · '.join(parts)}"


CAUSE_COUNT_WORDS = {
    "yes": "caused by this PR",
    "unknown": "cause unknown",
    "no": "not caused by this PR",
}
TESTED_DATABASES = {"scratch": "scratch database", "anon": "anonymized copy"}
_OUTSIDE = "a Columba-side problem, not this PR's"
TESTED_WHY = {
    "template_missing": f"no anonymized template: {_OUTSIDE}",
    "template_too_old": f"its template is too old: {_OUTSIDE}",
    "base_step_failed": f"not brought up: {_OUTSIDE}",
    "stack_failed": "not installed at the stack's pins: a stack problem, not this PR's",
    "pr_step_failed": "this PR's upgrade or install failed",
    "ahead": "it already holds a later version of a changed module",
    "replay": "a replay only queries it",
}
TESTED_NOTHING = {
    "merge_conflict": (
        "this PR does not merge cleanly into its base: merge or rebase it and push"
    ),
    "no_stack": f"Columba's Odoo stack is missing or incomplete: {_OUTSIDE}",
    "disabled": "the end-to-end tests are turned off in Columba's configuration",
}


def tested_line(report: Any) -> str | None:
    """Decisions Log 2026-12-09: one line on what the tests ran on, where
    a problem of Columba's environment is said once."""
    status = report.env_status
    if status is None:
        return None
    if status["e2e"] in TESTED_NOTHING:
        return f"Tested on: nothing ({TESTED_NOTHING[status['e2e']]})."
    states = report.database_states()
    # Astra gate, finding 3: a mark for a case that ran, not for readiness
    ran = {r.case["database"] for r in report.cases if r.outcome in ("pass", "fail")}
    parts = []
    for name in sorted(states, key=lambda n: (n != "scratch", n)):
        state, reason = states[name]
        text = TESTED_DATABASES.get(name, name)
        if state in ("ready", "data_only") and name not in ran:
            parts.append(f"{text} (not used)")
        elif state == "ready":
            parts.append(f"{text} ✓")
        elif state == "data_only":
            parts.append(f"{text} ✓ (queried only, never served)")
        else:
            why = TESTED_WHY.get(reason) or DATABASE_STATE_WORDS[state]
            parts.append(f"{text} ✗ ({why})")
    return f"Tested on: {' · '.join(parts)}." if parts else None


def check_rows(report: Any) -> list[str]:
    """The required checks without a clear result, for the human section:
    each named, with what to rerun (Astra gate, finding 4)."""
    pending = [check for check in report.checks() if check.state != "met"]
    # The publication guard scans checkpoint prose. The append-only log
    # keeps the requirement even if its description changes or is removed.
    descriptions = {
        check["id"]: check["what"]
        for check in report.notes.get("required_checks") or ()
    }
    covered = {
        module
        for check in pending
        if check.declared and report.declared[check.name].get("kind") == "test"
        for module in report.declared[check.name].get("modules") or ()
    }
    rows = []
    for check in pending:
        state = NO_RESULT_WORDS if check.state == "missing" else "no clear result"
        if check.declared:
            what = descriptions.get(check.name)
            text = f"{check.name}" + (f": {_fit(what, 300)}" if what else "")
            rows.append(f"{text} — {state}; rerun it on the PR's code.")
        elif check.name not in covered:
            rows.append(
                f"The module tests of {code_span(check.name)} — {state};"
                " rerun them on the PR's code."
            )
    return rows


def live_e2e_section(
    report: Any,
    *,
    org: str = "CompassionCH",
    notes: Iterable[str] = (),
    case_limit: int = E2E_CASES_LIMIT,
) -> list[str]:
    """D6, Decisions Log 2026-12-09: the end-to-end cases, failures caused
    by the PR first and in full, then the test environment's details
    (`notes`: the reviewer's own notes on it). What was not tested and the
    required checks without a clear result go to the human section."""
    lines: list[str] = []
    if report.e2e is None or not report.cases:
        lines.extend((NO_CASE_YET, ""))
    remaining = case_limit
    omitted = 0
    for group, heading in CASE_GROUPS:
        members = [r for r in report.cases if _case_group(r) == group]
        if not members:
            continue
        rows = []
        for result in members:
            line = _live_case_line(result, short=group == "other")
            remaining -= _wire_size(line)
            if remaining < 0:
                omitted += 1
                continue
            rows.append(line)
        if rows:
            lines.extend((f"**{heading}**", "", *rows, ""))
    if omitted:
        lines.extend((f"- {omitted} more cases omitted.", ""))
    lines.extend(("**Test environment**", ""))
    status = report.env_status
    if status is not None and status["e2e"] == "merge_conflict":
        lines.append(MERGE_CONFLICT_TEXT.format(base="its base branch"))
    elif status is not None and status["e2e"] == "no_stack":
        lines.append(NO_STACK_TEXT)
    elif status is not None and status["e2e"] == "disabled":
        lines.append(E2E_DISABLED_TEXT)
    lines.append(f"With this PR's code (`{report.head_sha[:7]}`).")
    lines += _environment_lines(report)
    if problem := report.env_problem():
        lines.append(_sentence(E2E_REASON_TEXTS[problem]))
    lines += _companion_lines(report, org)
    if report.dropped:
        lines.append(DROPPED_TEXT.format(n=report.dropped))
    if notes := list(notes):
        lines.extend(("", *notes))
    return lines


def unfinished(report: Any) -> tuple[list[str], list[str]]:
    """D7: the unfinished review's head (its heading and stop text) and
    what it investigated. Empty for a complete review. What is left goes to
    the human section (Astra gate, finding 6)."""
    if not report.unfinished:
        return [], []
    head = [
        f"**{UNFINISHED_HEADING}.** "
        + stop_text(report.stop or "session_failed", report.minutes),
        "",
    ]
    notes = report.notes
    investigated = _optional(
        "What was investigated",
        notes["investigated"],
        lambda item: (
            f"- {_fit(item['topic'], 200)} ({PROGRESS_WORDS[item['progress']]}):"
            f" {_fit(item['did'], 500)}"
        ),
    )
    return head, investigated


def notes_only_findings(report: Any, triage: dict[str, Any] | None) -> dict[str, Any]:
    """D7: a notes-only checkpoint publishes no finding and every area not
    reviewed."""
    areas = [area["name"] for area in (triage or {}).get("areas", ())]
    return {
        "schema_version": 6,
        "head_sha": report.head_sha,
        "summary": NOTES_ONLY_SUMMARY,
        "findings": [],
        "coverage": [
            {"area": name[:200], "status": "not_reviewed"}
            for name in areas or [ROOT_AREA]
        ],
    }


def render_live_review(
    report: Any,
    findings: dict[str, Any],
    diff: Diff,
    *,
    inline: bool = True,
    done_by: str | None = None,
    decision: Decision | None = None,
    fan_out: bool = False,
    since: Since | None = None,
    org: str = "CompassionCH",
) -> dict[str, Any]:
    """A live review (complete or unfinished, D6 and D7), sized like
    `render_review`."""
    sha = findings["head_sha"]
    if decision is None:
        decision = decide_live(report, findings)
    reason = decision.reason
    head, investigated = unfinished(report)
    if report.unfinished:
        label = UNFINISHED_HEADING
        if decision.verdict is not None:
            label += f" · {verdict_title(decision.verdict)}"
        elif reason is not None:  # the headline names no reason here
            head.extend((f"No verdict: {reason_text(reason)}.", ""))
    else:
        label = verdict_title(decision.verdict, reason)
    tested = tested_line(report)
    uncited = uncited_failures(report, findings)
    headline = [
        _verdict_line(sha, label, findings, len(uncited)),
        *([tested] if tested else []),
        "",
        *head,
        *_since(findings, since),
    ]
    human = human_items(
        findings,
        not_tested=(report.e2e or {}).get("not_tested", ()),
        checks=check_rows(report),
        left=report.notes["left"] if report.unfinished else (),
    )
    failure_rows = [
        f"- **Should fix** · Case {result.id} fails because of this PR and no"
        f" finding names it: {_fit(result.case['title'], 120)} (its steps are in"
        " the end-to-end block below)"
        for result in uncited
    ]
    notes = environment_notes(findings)

    def extra(compact: bool) -> list[str]:
        if compact and len(uncited) > 1:
            return [
                f"- **Should fix** · {len(uncited)} cases fail because of this PR"
                " and have no corresponding finding. See End-to-end tests below."
            ]
        return failure_rows

    def optional(environment: bool, compact: bool) -> list[str]:
        details = [
            _summary(findings),
            *investigated,
            "",
            *live_e2e_section(
                report,
                org=org,
                notes=notes if environment else (),
                case_limit=COMPACT_CASES_LIMIT if compact else E2E_CASES_LIMIT,
            ),
            *_impact(findings),
        ]
        return [*_coverage(findings, fan_out), *_collapsed(e2e_counts(report), details)]

    i = INLINE_LIMIT if inline else 0
    steps = (
        _Limits(None, None, i),
        _Limits(120, 600, i),
        _Limits(120, 160, i),
        _Limits(120, 80, i, suggestions=False),
        _Limits(120, 50, i // 2, suggestions=False, should_details=False),
        COMPACT,
    )
    return _fitted(
        findings,
        diff,
        headline=headline,
        human=human,
        optional=optional,
        footer=[*([done_by] if done_by else [])],
        steps=steps,
        extra=extra,
    )
