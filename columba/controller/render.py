"""Controller-owned templates for started comments and COMMENT reviews."""

from __future__ import annotations

import json
import math
import re
from collections.abc import Callable, Collection, Iterable
from dataclasses import dataclass
from enum import StrEnum
from functools import partial
from itertools import chain
from typing import Any

from columba.contexts import LABELS as CONTEXT_LABELS
from columba.controller.delta import (
    DELTA_TOO_LARGE,
    HISTORY_REWRITTEN,
    PREVIOUS_UNAVAILABLE,
    Since,
)
from columba.controller.diff import Diff
from columba.controller.e2e import CASES_INCOMPLETE, E2E, Case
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
    # FR8, story 2.6: E2E enabled but it did not fully run.
    E2E_TEMPLATE_MISSING = (
        "the end-to-end tests did not run (no test database is ready)"
    )
    E2E_TEMPLATE_TOO_OLD = (
        "the end-to-end tests did not run (the test database is too old)"
    )
    E2E_FINDINGS_INVALID = (
        "the end-to-end tests did not run (the code review's result was invalid)"
    )
    E2E_PLAN_INVALID = "the end-to-end tests did not run (the test plan was invalid)"
    E2E_HANDOVER_FAILED = (
        "the end-to-end tests did not run (Columba could not prepare the test database)"
    )
    # Story 2.7 D5: the environment's failure, not the PR's.
    E2E_CATCH_UP_FAILED = (
        "the test copy could not be brought up to the 18.0 branch before testing"
        " (not caused by this PR)"
    )
    E2E_UPGRADE_FAILED = (
        "the end-to-end tests did not run (the PR's modules failed to upgrade)"
    )
    E2E_UPGRADE_TIMEOUT = (
        "the end-to-end tests did not run (the upgrade of the PR's modules timed out)"
    )
    E2E_SERVER_FAILED = (
        "the end-to-end tests did not run (the Odoo server did not start)"
    )
    # Story 2.8 D6, D7: the server for the browser checks, after the tours.
    E2E_BROWSER_SERVER_FAILED = (
        "the browser checks did not run (the Odoo server did not start)"
    )
    E2E_SERVER_ERROR = (
        "the browser checks did not run (Odoo started but answered errors on"
        " every page)"
    )
    E2E_PHASE_B_TIMEOUT = "the end-to-end tests did not finish (they ran out of time)"
    E2E_PHASE_B_INTERRUPTED = (
        "the end-to-end tests did not finish (they were interrupted)"
    )
    E2E_RESULTS_INVALID = (
        "the end-to-end results were refused (they did not match the test plan)"
    )
    E2E_CASES_INCOMPLETE = "some end-to-end tests did not run"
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


# Why E2E kept a review from a verdict (E2E.incomplete()), in plain words.
E2E_REASONS = {
    "template_missing": Reason.E2E_TEMPLATE_MISSING,
    "template_too_old": Reason.E2E_TEMPLATE_TOO_OLD,
    "findings_invalid": Reason.E2E_FINDINGS_INVALID,
    "plan_invalid": Reason.E2E_PLAN_INVALID,
    "handover_failed": Reason.E2E_HANDOVER_FAILED,
    "catch_up_failed": Reason.E2E_CATCH_UP_FAILED,
    "upgrade_failed": Reason.E2E_UPGRADE_FAILED,
    "upgrade_timeout": Reason.E2E_UPGRADE_TIMEOUT,
    "server_failed": Reason.E2E_SERVER_FAILED,
    "server_error": Reason.E2E_SERVER_ERROR,
    "phase_b_timeout": Reason.E2E_PHASE_B_TIMEOUT,
    "phase_b_interrupted": Reason.E2E_PHASE_B_INTERRUPTED,
    "results_invalid": Reason.E2E_RESULTS_INVALID,
    CASES_INCOMPLETE: Reason.E2E_CASES_INCOMPLETE,
    # E7 (story 7.6); the keys above go with the two-phase path (7.8).
    "env_failed": Reason.E2E_ENV_FAILED,
    "stack_failed": Reason.E2E_STACK_FAILED,
    "required_check_missing": Reason.E2E_REQUIRED_CHECK_MISSING,
    "required_check_unresolved": Reason.E2E_REQUIRED_CHECK_UNRESOLVED,
}


def e2e_reason(e2e: E2E, key: str) -> Reason:
    """Why E2E did not fully run, in plain words. When the tours ran and
    only the server for the browser checks failed, the browser checks did
    not run, not the end-to-end tests (story 2.8 D7)."""
    if key == "server_failed" and e2e.tours_ran:
        return Reason.E2E_BROWSER_SERVER_FAILED
    return E2E_REASONS[key]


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


def verdict(findings: dict[str, Any], blockers: Collection[object]) -> Verdict | None:
    if any(item["level"] == "must_fix" for item in findings["findings"]):
        return Verdict.CHANGES_REQUESTED
    if blockers or any(area["status"] != "reviewed" for area in findings["coverage"]):
        return None
    return Verdict.NO_BLOCKING_ISSUES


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


def decide(
    findings: dict[str, Any], blockers: Collection[object] = (), e2e: E2E | None = None
) -> Decision:
    """FR8: changes requested on a must-fix finding or a failed case; no
    verdict when the code review gives none or E2E did not fully run."""
    if e2e is not None and e2e.failed:
        return Decision(Verdict.CHANGES_REQUESTED)
    found = verdict(findings, blockers)
    if found == Verdict.CHANGES_REQUESTED:
        return Decision(found)
    reasons = [] if found is not None else [verdict_reason(blockers)]
    if e2e is not None and (missing := e2e.incomplete()) is not None:
        reasons.append(e2e_reason(e2e, missing))
    if not reasons:
        return Decision(found)
    return Decision(None, reasons[0] if len(reasons) == 1 else tuple(reasons))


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


def started_marker(sha: str, rerun: int = 0) -> str:
    return f"<!-- columba:started head={sha}{_rerun_suffix(rerun)} -->"


def review_marker(sha: str, rerun: int = 0) -> str:
    return f"<!-- columba:head={sha}{_rerun_suffix(rerun)} -->"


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
    return f"{body}\n\n{started_marker(sha, rerun)}"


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
    previous = (findings.get("previous") or {}).get("findings", [])
    counts = ", ".join(
        f"{sum(item['status'] == status for item in previous)} {words}"
        for status, words, _ in PREVIOUS_STATUSES
    )
    line = f"**Since the last review ({sha}):** {counts}."
    if rechecked := findings.get("rechecked"):
        names = ", ".join(_fit(name, 120) for name in rechecked[:20])
        more = f" and {len(rechecked) - 20} more" if len(rechecked) > 20 else ""
        line += f" Re-checked in full: {names}{more}."
    labels = {status: label for status, _, label in PREVIOUS_STATUSES}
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


def _human_review(
    findings: dict[str, Any], no_verdict: Reasons | None, *, limit: int | None = None
) -> list[str]:
    heading = "**Human review needed before merge:**"
    reasons = findings.get("human_needed", [])
    questions = findings.get("questions", [])
    total = len(reasons) + len(questions)
    extra = (
        f"Columba could not reach a verdict: {reason_text(no_verdict)}"
        if no_verdict
        else ""
    )
    rows = chain(
        (_fit(item["reason"], 1500) for item in reasons),
        (
            f"{_location(item, 120)}: {_fit(item['question'], 1500)}"
            for item in questions
        ),
    )
    lines = []
    remaining = None if limit is None else limit - _wire_size(extra)
    for index, reason in enumerate(rows):
        if remaining is not None:
            remaining -= _wire_size(reason)
            if remaining < 0:
                lines.append(f"{total - index} more reasons omitted.")
                break
        lines.append(reason)
    if extra:
        lines.append(extra)
    if not lines:
        return []
    if len(lines) == 1:
        return [f"{heading} {lines[0]}", ""]
    return [heading, *(f"- {reason}" for reason in lines), ""]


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
PR_TEST_WORDS = {"added": "added by this PR", "changed": "changed by this PR"}
# Story 5.5 D3: why a case's company context did not run, controller text.
CONTEXT_STATUS_WORDS = {
    "company_not_found": "the company for this context was not found on the copy",
    "failed": "the company contexts could not be set up on the copy",
}
NORDIC_UNTESTED = "Nordic: untested (no Nordic test database)."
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
UPGRADE_NOT_DONE = {
    "failed": "the upgrade failed",
    "timeout": "the upgrade timed out",
}
E2E_CASES_LIMIT = 12_000
NOT_APPLICABLE_TEXT = (
    "Not applicable: the change touches no Odoo module and needs no browser check."
)
NOT_INSTALLED_TEXT = (
    "Not applicable: the modules this PR changes are not installed on this copy"
    " of production, so not tested here"
)
# Story 7.2 gate A6: E2E is off in Columba's configuration.
E2E_DISABLED_TEXT = "The end-to-end tests are turned off in Columba's configuration."
# Story 2.8 D3: the PR's state, not the environment's.
MERGE_CONFLICT_TEXT = (
    "The end-to-end tests did not run (this PR does not merge cleanly into {base};"
    " merge or rebase it and push)."
)
# The stack follows this branch (config `e2e.stack_branch`).
STACK_BRANCH = "18.0"
CATCH_UP_INLINE = 5  # more names than this go in a collapsed list
CATCH_UP_LISTED = 100


def _sentence(text: str) -> str:
    return f"{text[:1].upper()}{text[1:]}."


def _age(days: float | None) -> str:
    if days is None:
        return ""
    if days < 1:
        return " (less than a day old)"
    whole = round(days)
    return f" ({whole} day{'s' if whole != 1 else ''} old)"


def _data_line(e2e: E2E) -> str:
    if e2e.dataset == "fixture":
        line = "On a fixture database (fresh install, no production data)"
    else:
        line = f"On an anonymized copy of production{_age(e2e.age_days)}"
    line += f", with this PR's code (`{e2e.head_sha[:7]}`)"
    if e2e.base_ref and e2e.base_sha:  # story 2.8 D5: the merge was tested
        line += f" merged into {code_span(e2e.base_ref)} at `{e2e.base_sha[:7]}`"
    done = e2e.upgrade == "ok"
    for label, modules in (
        ("modules upgraded" if done else "modules to upgrade", e2e.upgraded),
        ("modules installed" if done else "modules to install", e2e.installed),
    ):
        if modules:
            line += f"; {label}: " + ", ".join(code_span(name) for name in modules)
    if not done and (e2e.upgraded or e2e.installed):
        line += f" ({UPGRADE_NOT_DONE.get(e2e.upgrade, 'the upgrade did not run')})"
    if e2e.caught_up:
        label = (
            f"first brought up to the {STACK_BRANCH} branch"
            if e2e.catch_up == "ok"
            else f"to bring up to the {STACK_BRANCH} branch first"
        )
        line += f"; {label}: "
        if len(e2e.caught_up) > CATCH_UP_INLINE:
            line += f"{len(e2e.caught_up)} modules"
        else:
            line += ", ".join(code_span(name) for name in e2e.caught_up)
    if e2e.not_installed:
        line += "; not installed on this copy of production, not tested: "
        line += ", ".join(code_span(name) for name in e2e.not_installed)
    return line + "."


def _caught_up_list(e2e: E2E) -> list[str]:
    """The modules brought up to the stack, collapsed, when there are many."""
    names = e2e.caught_up
    if len(names) <= CATCH_UP_INLINE:
        return []
    shown = ", ".join(code_span(name) for name in names[:CATCH_UP_LISTED])
    if len(names) > CATCH_UP_LISTED:
        shown += f" and {len(names) - CATCH_UP_LISTED} more"
    if e2e.catch_up == "ok":
        title = f"Modules brought up to the {STACK_BRANCH} branch"
    elif e2e.catch_up in ("failed", "timeout"):  # story 2.8 D7
        title = f"Modules that could not be brought up to the {STACK_BRANCH} branch"
    else:
        title = f"Modules to bring up to the {STACK_BRANCH} branch first"
    return [
        "",
        f"<details><summary>{title}</summary>",
        "",
        shown,
        "",
        "</details>",
        "",
    ]


def _case_line(case: Case) -> str:
    mark = OUTCOME_MARKS.get(case.outcome, "–")
    tour = case.layer == "tour"
    name = code_span(case.name) if tour else _fit(case.name, 120)
    detail = OUTCOME_WORDS[case.outcome]
    if case.not_found:
        detail += " (the test class was not found)"
    elif case.skipped_in_base:
        detail += " (already skipped on the base branch)"
    if case.failed_step is not None and case.step_text is not None:
        detail += f" at step {case.failed_step}, {_fit(case.step_text, 120)}"
    if case.issue in ISSUE_WORDS:
        detail += f" ({ISSUE_WORDS[case.issue]})"
    if case.context_status in CONTEXT_STATUS_WORDS:  # story 5.5 D3
        detail += f" ({CONTEXT_STATUS_WORDS[case.context_status]})"
    if case.duration_s is not None:
        detail += f" · {duration_text(case.duration_s)}"
    if case.pr_test in PR_TEST_WORDS:  # story 5.4 D5
        detail += f" · {PR_TEST_WORDS[case.pr_test]}"
    label = (
        f" ({CONTEXT_LABELS[case.context]})" if case.context in CONTEXT_LABELS else ""
    )
    return f"- {mark} {case.plan_id}{label} {name}: {detail}"


def _contexts_line(e2e: E2E) -> list[str]:
    """Story 5.5 D6: the company contexts that ran, and Nordic untested."""
    names = [CONTEXT_LABELS[c] for c in e2e.contexts if c in CONTEXT_LABELS]
    if not names:
        return []
    return [f"Company contexts tested: {'; '.join(names)}. {NORDIC_UNTESTED}"]


def e2e_section(e2e: E2E | None) -> list[str]:
    """D3: what ran, on which data, and what came out; nothing when E2E is
    off. Names come from the trusted inputs (columba.controller.e2e)."""
    if e2e is None or not e2e.enabled:
        return []
    lines = ["", "### End-to-end tests", ""]
    if e2e.not_applicable == "modules_not_installed":
        names = ", ".join(code_span(name) for name in e2e.not_installed)
        lines.append(NOT_INSTALLED_TEXT + (f": {names}." if names else "."))
    elif e2e.not_applicable == "merge_conflict":
        base = code_span(e2e.base_ref) if e2e.base_ref else "its base branch"
        lines.append(MERGE_CONFLICT_TEXT.format(base=base))
    elif e2e.not_applicable:
        lines.append(NOT_APPLICABLE_TEXT)
    else:
        if e2e.ran or e2e.cases:
            lines.append(_data_line(e2e))
            lines.extend(_contexts_line(e2e))
            lines.extend(_caught_up_list(e2e))
        if e2e.blocked:
            lines.append(_sentence(e2e_reason(e2e, e2e.blocked)))
        if e2e.cases:
            lines.append("")
        remaining = E2E_CASES_LIMIT
        for index, case in enumerate(e2e.cases):
            line = _case_line(case)
            remaining -= _wire_size(line)
            if remaining < 0:
                lines.append(f"- {len(e2e.cases) - index} more cases omitted.")
                break
            lines.append(line)
    if e2e.not_tested:
        lines.extend(("", "Still for a human tester:"))
        lines.extend(
            f"- {_fit(what, 200)} — {_fit(why, 300)}" for what, why in e2e.not_tested
        )
    return lines


@dataclass(frozen=True)
class _Limits:
    location: int | None
    detail: int | None
    inline: int
    suggestions: bool = True
    should_details: bool = True


def _assemble(
    findings: dict[str, Any],
    diff: Diff,
    common: list[str],
    optional: list[str],
    limits: _Limits,
) -> dict[str, Any]:
    lines = common.copy()
    comments = []
    if findings["findings"]:
        lines.append("")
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
            elif detail:
                for paragraph in _details(item, limits.detail):
                    lines.extend(("", f"  {paragraph}"))
            elif level == "should_fix":
                omitted_should_details += 1
            else:
                omitted_must_details += 1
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
    e2e: E2E | None = None,
    decision: Decision | None = None,
    fan_out: bool = False,
    since: Since | None = None,
) -> dict[str, Any]:
    """`fan_out`: the PR was reviewed area by area; the coverage then lists
    every area (story 3.1). `since`: the previous review, for a delta or a
    full review that says why (story 3.3)."""
    sha = findings["head_sha"]
    if decision is None:
        decision = decide(findings, blockers, e2e)
    reason = decision.reason
    label = verdict_title(decision.verdict, reason)
    summary = _fit(findings["summary"], 3000, lambda value: sanitize(value, block=True))
    headline = [
        f"**Columba review of `{sha[:7]}`: {label}**",
        "",
        *_since(findings, since),
    ]
    common = [*headline, *_human_review(findings, reason), summary]
    optional = [
        *_impact(findings),
        *_coverage(findings, fan_out),
        *e2e_section(e2e),
        "",
        *([done_by] if done_by else []),
        review_marker(sha),
    ]

    inline_limit = INLINE_LIMIT if inline else 0
    compact = _Limits(120, 0, 0, suggestions=False, should_details=False)
    for limits in (
        _Limits(None, None, inline_limit),
        _Limits(120, 600, inline_limit),
        _Limits(120, 160, inline_limit),
        _Limits(120, 80, inline_limit, suggestions=False),
        _Limits(120, 80, inline_limit, suggestions=False, should_details=False),
        _Limits(120, 50, inline_limit // 2, suggestions=False, should_details=False),
        _Limits(120, 20, inline_limit // 5, suggestions=False, should_details=False),
        compact,
    ):
        payload = _assemble(findings, diff, common, optional, limits)
        if _wire_size(payload) < REQUEST_LIMIT:
            return payload

    common = [*headline, *_human_review(findings, reason, limit=2400), summary]
    payload = _assemble(findings, diff, common, optional, compact)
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
CHECK_STATE_WORDS = {"missing": "no result", "unresolved": "no clear result"}
PROGRESS_WORDS = {"done": "done", "partial": "partial", "started": "started"}
NOTES_ONLY_SUMMARY = (
    "The review stopped before it wrote its findings: what it investigated"
    " and what is left follow."
)


def decide_live(report: Any, findings: dict[str, Any]) -> Decision:
    """D5, C9's rule for a live review. `report` is a `report.Report`,
    `findings` the findings as they publish (coverage completed)."""
    if any(item["level"] == "must_fix" for item in findings["findings"]):
        return Decision(Verdict.CHANGES_REQUESTED)
    # ADR 0011, D7: an unfinished review has no verdict unless a Must fix,
    # so a case failing because of the PR requests changes only when the
    # review finished.
    if not report.unfinished and any(
        case.outcome == "fail" and case.case["caused_by_pr"] == "yes"
        for case in report.cases
    ):
        return Decision(Verdict.CHANGES_REQUESTED)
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
    if (problem := report.env_problem()) is not None:
        reasons.append(E2E_REASONS[problem])
    states = {check.state for check in report.checks()}
    if "missing" in states:
        reasons.append(Reason.E2E_REQUIRED_CHECK_MISSING)
    if "unresolved" in states:
        reasons.append(Reason.E2E_REQUIRED_CHECK_UNRESOLVED)
    if not reasons:
        return Decision(Verdict.NO_BLOCKING_ISSUES)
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


def _live_case_line(result: Any) -> str:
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
    return (
        f"- {mark} {case['id']} · {where} · {title}: {detail}. "
        f"{_fit(case['checked'], 500)}"
    )


def _checks_line(report: Any) -> list[str]:
    open_checks = [
        f"{check.name if check.declared else code_span(check.name)}"
        f" ({CHECK_STATE_WORDS[check.state]})"
        for check in report.checks()
        if check.state != "met"
    ]
    if not open_checks:
        return []
    return [f"Required checks without a clear result: {', '.join(open_checks)}."]


def live_e2e_section(report: Any, *, org: str = "CompassionCH") -> list[str]:
    """D6: the E2E section of a live review, controller text around the
    agent's cases."""
    lines = ["", "### End-to-end tests", ""]
    status = report.env_status
    if status is not None and status["e2e"] == "merge_conflict":
        lines.append(MERGE_CONFLICT_TEXT.format(base="its base branch"))
    elif status is not None and status["e2e"] == "no_stack":
        lines.append(NOT_APPLICABLE_TEXT)
    elif status is not None and status["e2e"] == "disabled":
        lines.append(E2E_DISABLED_TEXT)
    lines.append(f"With this PR's code (`{report.head_sha[:7]}`).")
    lines += _environment_lines(report)
    if problem := report.env_problem():
        lines.append(_sentence(E2E_REASON_TEXTS[problem]))
    lines += _companion_lines(report, org)
    if report.dropped:
        lines.append(DROPPED_TEXT.format(n=report.dropped))
    lines += _checks_line(report)
    lines.append("")
    if report.e2e is None or not report.cases:
        lines.append(NO_CASE_YET)
    remaining = E2E_CASES_LIMIT
    for index, result in enumerate(report.cases):
        line = _live_case_line(result)
        remaining -= _wire_size(line)
        if remaining < 0:
            lines.append(f"- {len(report.cases) - index} more cases omitted.")
            break
        lines.append(line)
    not_tested = (report.e2e or {}).get("not_tested", ())
    if not_tested:
        lines.extend(("", "Still for a human tester:"))
        lines.extend(
            f"- {_fit(item['what'], 200)} — {_fit(item['why'], 300)}"
            for item in not_tested
        )
    return lines


def unfinished(report: Any) -> tuple[list[str], list[str]]:
    """D7: the unfinished review's head (its heading and stop text) and its
    notes ("What was investigated", "What is left"). Empty for a complete
    review."""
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
    left = _optional(
        "What is left",
        notes["left"],
        lambda item: f"- {_fit(item['what'], 300)} — {_fit(item['why'], 300)}",
    )
    return head, [*investigated, *left]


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
    head, notes = unfinished(report)
    if report.unfinished:
        label = UNFINISHED_HEADING
        if decision.verdict is not None:
            label += f" · {verdict_title(decision.verdict)}"
    else:
        label = verdict_title(decision.verdict, reason)
    summary = _fit(findings["summary"], 3000, lambda value: sanitize(value, block=True))
    headline = [
        f"**Columba review of `{sha[:7]}`: {label}**",
        "",
        *head,
        *_since(findings, since),
    ]
    common = [*headline, *_human_review(findings, reason), summary]
    optional = [
        *notes,
        *_impact(findings),
        *_coverage(findings, fan_out),
        *live_e2e_section(report, org=org),
        "",
        *([done_by] if done_by else []),
        review_marker(sha),
    ]
    inline_limit = INLINE_LIMIT if inline else 0
    compact = _Limits(120, 0, 0, suggestions=False, should_details=False)
    for limits in (
        _Limits(None, None, inline_limit),
        _Limits(120, 600, inline_limit),
        _Limits(120, 160, inline_limit),
        _Limits(120, 80, inline_limit, suggestions=False),
        _Limits(120, 50, inline_limit // 2, suggestions=False, should_details=False),
        compact,
    ):
        payload = _assemble(findings, diff, common, optional, limits)
        if _wire_size(payload) < REQUEST_LIMIT:
            return payload
    common = [*headline, *_human_review(findings, reason, limit=2400), summary]
    payload = _assemble(findings, diff, common, optional, compact)
    if _wire_size(payload) < REQUEST_LIMIT:
        return payload
    raise ValueError("review exceeds the publication size limit")
