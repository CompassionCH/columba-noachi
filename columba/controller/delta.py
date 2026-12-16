"""A new head reviewed from what changed since the last review (story 3.3).

The previous review is the last published one of the same PR (D1). Triage
compares its head with the new one (D2): a head whose history contains the
previous head gets a delta review, any other a full one with the reason.
After the run, areas the delta leaves alone keep the previous review's
`reviewed` (D4b)."""

from __future__ import annotations

import json
from collections import Counter, defaultdict
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from columba.config import Config
from columba.controller.eligibility import PullHead, transient
from columba.controller.github import GitHub, GitHubError
from columba.schemas import validate_e2e

if TYPE_CHECKING:
    from columba.controller.publisher import Publisher
    from columba.controller.report import CaseResult, Report
    from columba.controller.state import State

# Where the container reads the previous review's findings (D3).
PREVIOUS_DIR = "/review/previous"
PREVIOUS_FINDINGS = f"{PREVIOUS_DIR}/findings.json"
UNCITED_CASES = "uncited-cases.json"
METHOD_FAILURES = ("fail", "error")

# Why a head with a previous review is reviewed in full (D2).
HISTORY_REWRITTEN = "history_rewritten"  # diverged or behind: a force-push
PREVIOUS_UNAVAILABLE = "previous_unavailable"  # the compare could not be read
# GitHub lists at most 300 files in a comparison: past that the delta is not
# known file by file.
DELTA_TOO_LARGE = "delta_too_large"
COMPARE_FILE_LIMIT = 300


@dataclass(frozen=True)
class Previous:
    """The previous published review of a PR: its head and archived findings."""

    head_sha: str
    findings: dict[str, Any]
    # Story 7.2 D9 (C11): its archive's `stop.json` names a stop (7.6
    # writes it there), or its `base.json` a conflict (story 8.1): the delta
    # then gets the full estimate and limits.
    unfinished: bool = False


def rerun_of(state: State | None, repo: str, pr: int, sha: str) -> int:
    """The head's current rerun (`Publisher.rerun`): its job's `reruns`, 0
    without a job or a state."""
    if state is None:
        return 0
    row = state.db.execute(
        "SELECT reruns FROM jobs WHERE repo = ? AND pr = ? AND head_sha = ?",
        (repo, pr, sha),
    ).fetchone()
    return int(row[0]) if row is not None and row[0] is not None else 0


def archive_dir(
    cfg: Config, repo: str, pr: int, sha: str, state: State | None = None
) -> Path:
    """Where the publisher archives a head's published files
    (`Publisher._findings_directory_of`): live PRs under `findings/`, the
    others under `dry-run/`, in `<sha>~r<n>` for the head's rerun n (story
    7.6 D11; gate O3)."""
    live = cfg.mode == "live" and cfg.live_pr(repo, pr)
    root = cfg.state_dir / ("findings" if live else "dry-run")
    rerun = rerun_of(state, repo, pr, sha)
    return root / repo / str(pr) / (f"{sha}~r{rerun}" if rerun else sha)


def archived_stop(directory: Path) -> bool:
    """True when the archive's `stop.json` names a stop or a signalled
    wrap-up (unfinished, as `Publisher.archived_unfinished`)."""
    try:
        data = json.loads((directory / "stop.json").read_bytes())
    except (OSError, ValueError, RecursionError):
        return False
    return isinstance(data, dict) and (
        data.get("stop") is not None or data.get("wrap_up") is not None
    )


def archived_conflict(directory: Path) -> bool:
    """Story 8.1 D9: True when the archived review's head did not merge into
    its base (`base.json`): it read the code without testing it."""
    try:
        data = json.loads((directory / "base.json").read_bytes())
    except (OSError, ValueError, RecursionError):
        return False
    return isinstance(data, dict) and bool(data.get("conflict_count"))


def previous_files(
    cfg: Config, repo: str, pr: int, sha: str, state: State | None = None
) -> dict[str, dict[str, Any]]:
    """The previous published review's `notes.json` and `e2e.json` beside
    its archived findings (7.6 archives them), each a JSON object; a file
    the previous review did not have is left out."""
    directory = archive_dir(cfg, repo, pr, sha, state)
    found = {}
    for name in ("notes.json", "e2e.json"):
        path = directory / name
        if path.is_symlink() or not path.is_file():
            continue
        try:
            data = json.loads(path.read_bytes())
        except (OSError, ValueError, RecursionError):
            continue
        if isinstance(data, dict):
            found[name] = data
    return found


def previous_review(
    state: State, publisher: Publisher, head: PullHead
) -> Previous | None:
    """D1: the last head of the same PR, other than `head`, whose job is done
    with a published review (any verdict), with its archived findings. One
    whose head conflicted with its base counts as unfinished: this head gets
    the checks it could not run (story 8.1 D4, D9)."""
    for sha, findings in _published(state, publisher, head):
        directory = archive_dir(publisher.cfg, head.repo, head.number, sha, state)
        return Previous(
            sha, findings, archived_stop(directory) or archived_conflict(directory)
        )
    return None


def _published(
    state: State, publisher: Publisher, head: PullHead
) -> Iterator[tuple[str, dict[str, Any]]]:
    """The PR's published reviews of other heads, newest first."""
    rows = state.db.execute(
        "SELECT head_sha FROM jobs WHERE repo = ? AND pr = ? AND state = 'done'"
        " AND head_sha != ? ORDER BY finished_at DESC, id DESC",
        (head.repo, head.number, head.head_sha),
    ).fetchall()
    for (sha,) in rows:
        findings = publisher.published_findings(head.repo, head.number, sha)
        if findings is not None:
            yield sha, findings


def declined(
    state: State, publisher: Publisher, head: PullHead
) -> tuple[dict[str, Any], ...]:
    """Story 8.7 D3: what earlier reviews of the PR recorded as declined,
    with the reason, unless a later one raised it again. The previous
    findings do not say it: a declined one is in them once."""
    raised: set[str] = set()
    found: dict[str, dict[str, Any]] = {}
    for _, findings in _published(state, publisher, head):
        raised |= {item["title"] for item in findings["findings"]}
        for item in (findings.get("previous") or {}).get("findings", ()):
            title = item["title"]
            if item["status"] == "declined" and title not in raised:
                entry = {key: item.get(key) for key in ("title", "path", "reason")}
                found.setdefault(title, entry)
    return tuple(found.values())


def compare(
    reader: GitHub, cfg: Config, head: PullHead, previous_sha: str
) -> dict[str, dict[str, Any]] | str:
    """D2: the files changed from `previous_sha` to the head, by path, when
    the head's history contains the previous head; otherwise why the review
    is a full one. A read that failed for a reason that may pass is raised:
    the triage is tried again, never settled as a full review (story 8.2
    D10)."""
    path = (
        f"/repos/{cfg.github.org}/{head.repo}/compare/{previous_sha}...{head.head_sha}"
    )
    try:
        data = reader.get(path)
        status = data["status"]
        files = data["files"] if status == "ahead" else []
        listed = {file["filename"]: file for file in files}
        for file in files:
            if file["status"] == "renamed":
                str(file["previous_filename"])
            if type(file["additions"]) is not int or type(file["deletions"]) is not int:
                raise TypeError("invalid line counts")
    except GitHubError as error:
        if transient(error):
            raise
        return PREVIOUS_UNAVAILABLE
    except (KeyError, TypeError):
        return PREVIOUS_UNAVAILABLE
    if status != "ahead":
        return HISTORY_REWRITTEN
    if len(files) >= COMPARE_FILE_LIMIT:
        return DELTA_TOO_LARGE
    return listed


def previous_status(
    findings: dict[str, Any], name: str, files: Iterable[str]
) -> str | None:
    """The status the previous review gave an area: the worst of the
    coverage entries that name it (`area` or a group's `areas`) or list one
    of its files. None when no entry covers it."""
    files = set(files)
    rank = {"reviewed": 0, "partial": 1, "not_reviewed": 2}
    found = None
    for entry in findings.get("coverage", ()):
        names = {entry["area"], *entry.get("areas", ())}
        if name in names or not files.isdisjoint(entry.get("files", ())):
            status = entry["status"]
            if found is None or rank[status] > rank[found]:
                found = status
    return found


def unchanged_note(previous_sha: str) -> str:
    """D4b's controller text for a carried area."""
    return f"unchanged since {previous_sha[:7]}"


def carry_coverage(
    findings: dict[str, Any], triage: dict[str, Any], previous: dict[str, Any]
) -> dict[str, Any]:
    """D4b: in a delta review, a triage area the agent did not report, that
    the delta does not touch and that the previous review marked `reviewed`,
    is carried as `reviewed` with the controller's note. Other unreported
    areas are left to `complete_coverage`. Returns `findings` or a copy."""
    delta = triage.get("delta")
    if not isinstance(delta, dict):
        return findings
    touched = set(delta.get("areas", ()))
    names: set[str] = set()
    files: set[str] = set()
    for entry in findings["coverage"]:
        names.add(entry["area"])
        names.update(entry.get("areas", ()))
        files.update(entry.get("files", ()))
    note = unchanged_note(previous["head_sha"])
    carried = [
        {"area": area["name"][:200], "status": "reviewed", "note": note}
        for area in triage.get("areas", ())
        if area["name"] not in touched
        and area["name"] not in names
        and files.isdisjoint(area["files"])
        and previous_status(previous, area["name"], area["files"]) == "reviewed"
    ]
    if not carried:
        return findings
    return {**findings, "coverage": [*findings["coverage"], *carried]}


@dataclass(frozen=True)
class Thread:
    """A finding's inline comment confirmed on GitHub (story 8.6 D6)."""

    title: str  # the finding's, as archived
    path: str
    level: str  # as the comment says it
    comment_id: int
    url: str


@dataclass(frozen=True)
class Since:
    """What the review says about the previous one (D6): a delta review
    since `head_sha`, or a full one with `full_reason`, which reports on the
    previous findings too (story 8.7 D4)."""

    head_sha: str
    full_reason: str | None = None
    cases: tuple[tuple[str, str], ...] = ()  # prior case ID and delta status
    threads: tuple[Thread, ...] = ()  # the previous findings' inline comments


def failed_case_methods(report: Report, result: CaseResult) -> list[str] | None:
    """Archive the failed identities, [] for a methodless case, or None."""
    outcomes = report.case_method_outcomes(result)
    if outcomes is None:
        return None
    failed = sorted(
        method for method, outcome in outcomes.items() if outcome in METHOD_FAILURES
    )
    if result.case["kind"] == "test" or result.case["test_refs"]:
        return failed or None
    return []


def _case_status(result: CaseResult, current: Report, failed: Any) -> str:
    outcomes = current.case_method_outcomes(result)
    if outcomes is None or not isinstance(failed, list):
        return "unconfirmed"
    if result.case["kind"] == "test" or result.case["test_refs"]:
        if not failed or not all(isinstance(method, str) for method in failed):
            return "unconfirmed"
        rerun = [outcomes.get(method) for method in failed]
        if None in rerun:
            return "unconfirmed"
        if result.outcome == "pass" and all(outcome == "pass" for outcome in rerun):
            return "fixed"
        if (
            result.outcome == "fail"
            and result.cause == "yes"
            and any(outcome in METHOD_FAILURES for outcome in rerun)
        ):
            return "still_present"
        return "unconfirmed"
    if not failed:
        if result.outcome == "pass":
            return "fixed"
        if result.outcome == "fail" and result.cause == "yes":
            return "still_present"
    return "unconfirmed"


def compare_cases(
    directory: Path, archive: dict[str, Any], current: Report
) -> tuple[tuple[str, str], ...]:
    """Compare published case-only failures with the same checks on the new head."""
    try:
        e2e = json.loads((directory / "e2e.json").read_bytes())
        validate_e2e(e2e)
    except (OSError, ValueError, RecursionError):
        return ()
    if e2e["head_sha"] != archive["head_sha"]:
        return ()
    try:
        evidence = json.loads((directory / UNCITED_CASES).read_bytes())
        # Archives written before method evidence contain only a list of IDs.
        if not isinstance(evidence, (dict, list)):
            return ()
        ids = set(evidence)
    except FileNotFoundError:
        # Older archives kept only the agent's outcomes. Test records are
        # needed to confirm a module test failure. Browser reach is recorded.
        cited = {
            case_id
            for finding in archive["findings"]
            for case_id in (finding.get("verified") or {}).get("cases", ())
        }
        evidence = None
        ids = {
            case["id"]
            for case in e2e["cases"]
            if case["id"] not in cited
            and case["kind"] != "test"
            and case["outcome"] == "fail"
            and case["caused_by_pr"] == "yes"
            and (
                case["kind"] != "browser"
                or (case.get("reached") or {}).get("database") == case["database"]
            )
        }
    except (OSError, TypeError, ValueError, RecursionError):
        return ()

    def key(case: dict[str, Any]) -> tuple | None:
        # Case and invocation IDs are local to a review. Compare the
        # class and method selectors. The archive cannot establish what
        # a bare invocation reference selected.
        selectors = tuple(sorted(ref.partition("/")[2] for ref in case["test_refs"]))
        if "" in selectors:
            return None
        return (
            case["title"],
            case["kind"],
            case["database"],
            case["code"],
            case["context"],
            tuple(sorted(case["modules"])),
            selectors,
        )

    previous = [case for case in e2e["cases"] if case["id"] in ids]
    counts = Counter(key(case) for case in e2e["cases"])
    reruns = defaultdict(list)
    for result in current.cases:
        reruns[key(result.case)].append(result)
    rows = []
    for case in previous:
        match = key(case)
        status = "unconfirmed"
        if match is not None and counts[match] == 1 and len(reruns[match]) == 1:
            (result,) = reruns[match]
            failed = evidence.get(case["id"]) if isinstance(evidence, dict) else []
            status = _case_status(result, current, failed)
        rows.append((case["id"], status))
    return tuple(rows)


def since(triage: dict[str, Any] | None) -> Since | None:
    """The previous review a job's triage names, if any."""
    triage = triage or {}
    previous = triage.get("previous")
    if isinstance(previous, dict) and isinstance(previous.get("head_sha"), str):
        return Since(previous["head_sha"])
    full = triage.get("full_review")
    if isinstance(full, dict) and isinstance(full.get("since"), str):
        return Since(full["since"], str(full.get("reason") or HISTORY_REWRITTEN))
    return None
