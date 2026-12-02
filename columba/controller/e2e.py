"""Check phase B's results against the trusted inputs (story 2.6, D1).

The controller trusts three frozen files: `e2e.json` (what happened, written
by the controller), `e2e-plan.json` (phase A's plan, frozen before any
database existed) and `expected.json` (the inventory the controller computed
from the code). `cases.json` comes from a directory the container could
write, so it is checked against them, and every name the review shows
(modules, tour selectors and methods, browser titles and steps) is taken from
the trusted files, never from `cases.json`.

`expected.json` (written by the hand-over, story 2.3):

    {"upgrade": ["website_crm_request"], "install": [],
     "catch_up": ["hr_switzerland"], "not_installed": [],
     "missing_in_stack": [],
     "tours": {"T1": {"test_contact_us": "expected",
                      "test_old_flow": "skipped_in_base"},
               "T2": {}}}

One entry per planned tour: its expected methods, each `expected` or
`skipped_in_base`; an empty object when the class was not found (the case is
then `T<n>` alone, expected `missing`). The three lists of story 2.7 (the
modules first brought up to the stack, the PR's modules production has not
installed, the installed modules the stack lacks) may be absent.
`schema_version` and `head_sha` may be present; a `head_sha` must be the
reviewed head. Version 2 (story 5.4) adds `tour_files`, each found tour's
`file`, `js_files` and `source`: with the triage's `tests_changed`, it marks
the tour cases that come from a test the PR adds or changes. A version 1
inventory has none, and a malformed `tour_files` is ignored.

Story 5.5 adds `contexts` (contract C4): for each plan item that asked for
company contexts, the runs the hand-over kept and why it dropped the
others. Case IDs are expanded only from it (`B1@pl_only`), as the runner
does; an item absent from it runs once with no context.
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from columba import contexts as company
from columba.schemas import SchemaError, error_paths, validate_e2e_plan

log = logging.getLogger(__name__)

E2E_FILE = "e2e.json"
PLAN_FILE = "e2e-plan.json"
EXPECTED_FILE = "expected.json"
CASES_FILE = "cases.json"
MAX_FILE = 1024 * 1024

BLOCKED = (
    "template_missing",
    "template_too_old",
    "findings_invalid",
    "plan_invalid",
    "handover_failed",
    "catch_up_failed",
    "upgrade_failed",
    "upgrade_timeout",
    "server_failed",
    "server_error",
    "phase_b_timeout",
    "phase_b_interrupted",
    "results_invalid",
)
# Blocked before phase B ran: no results to read.
BLOCKED_BEFORE_RUN = frozenset(
    {
        "template_missing",
        "template_too_old",
        "findings_invalid",
        "plan_invalid",
        "handover_failed",
    }
)
# merge_conflict (story 2.8 D3): the PR does not merge cleanly into its
# base, so phase B did not run; the PR's state, no verdict change.
NOT_APPLICABLE = ("no_module_no_case", "modules_not_installed", "merge_conflict")
CATCH_UP_LISTS = ("catch_up", "not_installed", "missing_in_stack")
DATASETS = ("anonymized", "fixture")
# Why the E2E part keeps a review from a verdict: a `blocked` value or this.
CASES_INCOMPLETE = "cases_incomplete"

_MODULE = re.compile(r"[a-z0-9_]{1,80}")
_METHOD = re.compile(r"test_[A-Za-z0-9_]{1,80}")
_TOUR_ID = re.compile(r"T[0-9]{1,2}")
_SHA = re.compile(r"[0-9a-f]{40}")
_BASE_REF = re.compile(r"[A-Za-z0-9._/-]{1,100}")


@dataclass(frozen=True)
class Case:
    """One row of the E2E section. Every name comes from the trusted inputs;
    `cases.json` gives only the outcome, the step number, the issue and the
    duration."""

    plan_id: str
    layer: str  # tour | browser
    name: str  # a tour's selector with its method, or a browser check's title
    outcome: str  # pass | fail | missing | blocked | skipped | not_run
    skipped_in_base: bool = False
    not_found: bool = False  # a planned tour class the inventory did not find
    failed_step: int | None = None
    step_text: str | None = None  # the plan's text of failed_step
    issue: str | None = None
    duration_s: float | None = None
    # story 5.4 D5: the tour comes from a test this PR adds or changes
    pr_test: str | None = None  # added | changed
    # story 5.5: the company context of the run, and its setup status when
    # it was not set up (company_not_found | failed)
    context: str | None = None
    context_status: str | None = None


@dataclass(frozen=True)
class E2E:
    """The E2E part of one review, checked."""

    enabled: bool
    head_sha: str
    dataset: str | None = None
    age_days: float | None = None
    blocked: str | None = None
    not_applicable: str | None = None
    # story 2.8: the base the PR was merged into for phase B (e2e.json)
    base_ref: str | None = None
    base_sha: str | None = None
    upgraded: tuple[str, ...] = ()
    installed: tuple[str, ...] = ()
    # story 2.7: brought up to the stack first; the PR's modules not
    # installed in production; installed modules the stack lacks
    caught_up: tuple[str, ...] = ()
    not_installed: tuple[str, ...] = ()
    missing_in_stack: tuple[str, ...] = ()
    catch_up: str | None = None  # setup.catch_up from cases.json
    upgrade: str | None = None  # setup.upgrade from cases.json
    server: str | None = None  # setup.server from cases.json (or error, 2.8)
    cases: tuple[Case, ...] = ()
    # story 5.5 D6: the company contexts in which a case actually ran
    contexts: tuple[str, ...] = ()
    ran: bool = False  # cases.json was read, checked and used
    not_tested: tuple[tuple[str, str], ...] = ()
    # the plan's prose by field path, for the publication guard
    prose: dict[str, str] = field(default_factory=dict)

    @property
    def failed(self) -> bool:
        return any(case.outcome == "fail" for case in self.cases)

    @property
    def tours_ran(self) -> bool:
        """A tour case has a result (story 2.8 D7)."""
        return any(
            case.layer == "tour" and case.outcome in ("pass", "fail")
            for case in self.cases
        )

    def incomplete(self) -> str | None:
        """Why E2E did not fully run (FR8): a `blocked` value,
        `catch_up_failed`, `upgrade_failed`, `upgrade_timeout`,
        `server_failed` or `server_error` from the setup,
        `cases_incomplete`, or None when it ran or does not apply."""
        if not self.enabled or self.not_applicable:
            return None
        if self.blocked:
            return self.blocked
        # A catch-up planned but not reported ok (failed, or skipped by an
        # image older than story 2.7) leaves the clone behind the stack.
        if self.catch_up in ("failed", "timeout") or (
            self.caught_up and self.catch_up != "ok"
        ):
            return "catch_up_failed"
        if self.upgrade != "ok":
            return "upgrade_timeout" if self.upgrade == "timeout" else "upgrade_failed"
        if self.server == "error":
            return "server_error"
        if self.server != "ok":
            return "server_failed"
        if any(
            case.outcome in ("missing", "blocked", "skipped", "not_run")
            and not case.skipped_in_base
            for case in self.cases
        ):
            return CASES_INCOMPLETE
        return None


class _Missing:
    pass


MISSING = _Missing()


def _read(path: Path) -> Any:
    """The parsed file, MISSING when absent, None when unreadable."""
    try:
        if path.stat().st_size > MAX_FILE:
            return None
        return json.loads(path.read_bytes())
    except FileNotFoundError:
        return MISSING
    except (OSError, ValueError, RecursionError):
        return None


def _plan(frozen: Path, head_sha: str) -> dict[str, Any] | None:
    plan = _read(frozen / PLAN_FILE)
    try:
        validate_e2e_plan(plan)
    except (SchemaError, RecursionError):
        return None
    return plan if plan["head_sha"] == head_sha else None


def _prose(plan: dict[str, Any]) -> dict[str, str]:
    prose = {}
    for index, tour in enumerate(plan["tours"]):
        prose[f"plan/tours/{index}/why"] = tour["why"]
    for index, check in enumerate(plan["browser"]):
        prose[f"plan/browser/{index}/title"] = check["title"]
        prose[f"plan/browser/{index}/why"] = check["why"]
        for number, step in enumerate(check["steps"]):
            prose[f"plan/browser/{index}/steps/{number}"] = step
    for index, item in enumerate(plan["not_tested"]):
        prose[f"plan/not_tested/{index}/what"] = item["what"]
        prose[f"plan/not_tested/{index}/why"] = item["why"]
    return prose


def _status(data: Any) -> dict[str, Any] | None:
    if not isinstance(data, dict) or not isinstance(data.get("enabled"), bool):
        return None
    if not data["enabled"]:
        return data
    age = data.get("template_age_days")
    base_ref, base_sha = data.get("base_ref"), data.get("base_sha")
    if (
        (base_ref is None) != (base_sha is None)
        or (base_ref is not None and not _text_match(_BASE_REF, base_ref))
        or (base_sha is not None and not _text_match(_SHA, base_sha))
        or data.get("dataset") not in (*DATASETS, None)
        or data.get("blocked") not in (*BLOCKED, None)
        or data.get("not_applicable") not in (*NOT_APPLICABLE, None)
        or (
            age is not None
            and (isinstance(age, bool) or not isinstance(age, int | float) or age < 0)
        )
    ):
        return None
    return data


def _text_match(pattern: re.Pattern[str], value: Any) -> bool:
    return isinstance(value, str) and pattern.fullmatch(value) is not None


def _expected(data: Any, head_sha: str, plan: dict[str, Any]) -> dict[str, Any] | None:
    """The inventory, or None if it is not one (it is the controller's own
    file: a bad one is a bug, and the results are not trusted)."""
    if not isinstance(data, dict):
        return None
    if "head_sha" in data and data["head_sha"] != head_sha:
        return None
    modules = [data.get("upgrade"), data.get("install")]
    modules += [data.get(key, []) for key in CATCH_UP_LISTS]
    if not all(
        isinstance(names, list)
        and all(isinstance(n, str) and _MODULE.fullmatch(n) for n in names)
        for names in modules
    ):
        return None
    tours = data.get("tours")
    planned = {tour["id"] for tour in plan["tours"]}
    if not isinstance(tours, dict) or not set(tours) <= planned:
        return None
    for methods in tours.values():
        if not isinstance(methods, dict) or not all(
            isinstance(m, str)
            and _METHOD.fullmatch(m)
            and status in ("expected", "skipped_in_base")
            for m, status in methods.items()
        ):
            return None
    if "contexts" in data and not _contexts_map(data["contexts"], plan):
        return None
    return data


def _contexts_map(data: Any, plan: dict[str, Any]) -> bool:
    """Story 5.5 D7: one entry per planned item, its kept runs unique and
    from the enum (tours: both_* only), its dropped contexts with a reason."""
    if not isinstance(data, dict):
        return False
    tours = {tour["id"] for tour in plan["tours"]}
    planned = tours | {check["id"] for check in plan["browser"]}
    for plan_id, entry in data.items():
        if plan_id not in planned or not isinstance(entry, dict):
            return False
        allowed = company.TOUR_CONTEXTS if plan_id in tours else company.CONTEXTS
        runs, dropped = entry.get("runs"), entry.get("dropped")
        if (
            not isinstance(runs, list)
            or len(set(runs)) != len(runs)
            or not all(isinstance(c, str) and c in allowed for c in runs)
            or not isinstance(dropped, dict)
            or not all(
                c in company.CONTEXTS and reason in company.DROPPED
                for c, reason in dropped.items()
            )
        ):
            return False
    return True


def _selector(test: str, method: str | None) -> str:
    if method is None or "." in test.split(":", 1)[1]:
        return test
    return f"{test}.{method}"


def _pr_test(files: Any, tests_changed: set[str]) -> str | None:
    """Story 5.4 D5: `added` when the tour's class exists only in the PR's
    head, `changed` when its file or one of its JavaScript files is among
    the tests the PR changes (deleted included)."""
    if not isinstance(files, dict):
        return None
    if files.get("source") == "pr":
        return "added"
    paths = [files.get("file")]
    if isinstance(files.get("js_files"), list):
        paths += files["js_files"]
    if any(isinstance(path, str) and path in tests_changed for path in paths):
        return "changed"
    return None


def _tests_changed(triage_tests: Any) -> set[str]:
    if not isinstance(triage_tests, list):
        return set()
    # A renamed test counts by its new and its old path: `tour_files` may
    # be read from the base, before the rename.
    return {
        path
        for test in triage_tests
        if isinstance(test, dict)
        for path in (test.get("path"), test.get("previous_path"))
        if isinstance(path, str)
    }


def _slots(
    plan: dict[str, Any],
    expected: dict[str, Any],
    tests_changed: set[str] = frozenset(),
) -> dict[str, dict]:
    """Every case the review expects, by case ID, in plan order."""
    slots: dict[str, dict] = {}
    tour_files = expected.get("tour_files")
    if not isinstance(tour_files, dict):
        tour_files = {}
    for tour in plan["tours"]:
        pr_test = _pr_test(tour_files.get(tour["id"]), tests_changed)
        methods = expected["tours"].get(tour["id"], {})
        runs = company.runs(expected, tour["id"])
        if not methods:
            for context in runs:
                slots[company.case_id(tour["id"], context)] = {
                    "plan_id": tour["id"],
                    "layer": "tour",
                    "name": tour["test"],
                    "not_found": True,
                    "context": context,
                }
        for method, status in methods.items():
            for context in runs:
                slots[company.case_id(f"{tour['id']}.{method}", context)] = {
                    "plan_id": tour["id"],
                    "layer": "tour",
                    "name": _selector(tour["test"], method),
                    "skipped_in_base": status == "skipped_in_base",
                    "pr_test": pr_test,
                    "context": context,
                }
    for check in plan["browser"]:
        for context in company.runs(expected, check["id"]):
            slots[company.case_id(check["id"], context)] = {
                "plan_id": check["id"],
                "layer": "browser",
                "name": check["title"],
                "steps": check["steps"],
                "context": context,
            }
    return slots


def check_cases(
    cases: Any,
    *,
    head_sha: str,
    dataset: str | None,
    slots: dict[str, dict],
) -> list[str]:
    """D1: every problem of `cases.json`, as field paths and words, never a
    value from the file."""
    paths = error_paths("cases", cases)
    if paths:
        return [f"{path}: does not match the schema" for path in paths]
    problems = []
    if cases["head_sha"] != head_sha:
        problems.append("head_sha: not the reviewed head")
    if cases["dataset"] != dataset:
        problems.append("dataset: not the template's")
    # A failed catch-up blocks every case, a tour class not found included.
    catch_up_failed = cases["setup"].get("catch_up") in ("failed", "timeout")
    not_found_outcomes = ("missing", "blocked") if catch_up_failed else ("missing",)
    statuses = cases["setup"].get("contexts") or {}
    seen: set[str] = set()
    for index, case in enumerate(cases["cases"]):
        where = f"cases/{index}"
        if case["id"] in seen:
            problems.append(f"{where}/id: duplicate")
            continue
        seen.add(case["id"])
        slot = slots.get(case["id"])
        if slot is None:
            problems.append(f"{where}/id: not an expected or planned case")
            continue
        if case["plan_id"] != slot["plan_id"]:
            problems.append(f"{where}/plan_id: not the case's plan entry")
        if case["layer"] != slot["layer"]:
            problems.append(f"{where}/layer: not the planned layer")
        if case.get("context") != slot.get("context"):
            problems.append(f"{where}/context: not the case's run")
        elif (
            slot.get("context")
            and statuses.get(slot["context"], "ok") != "ok"
            and case["outcome"] in ("pass", "fail")
        ):
            problems.append(f"{where}/outcome: its context was not set up")
        if slot.get("not_found") and case["outcome"] not in not_found_outcomes:
            problems.append(f"{where}/outcome: the class was not found, not missing")
        step = _int(case.get("failed_step"))
        if step is not None and step > len(slot.get("steps", ())):
            problems.append(f"{where}/failed_step: beyond the planned steps")
    return problems


def _int(value: Any) -> int | None:
    """A schema-checked integer as an int (JSON allows 3.0 for 3)."""
    return None if value is None else int(value)


def _rows(
    slots: dict[str, dict],
    cases: list[dict],
    missing: str = "missing",
    statuses: dict[str, str] | None = None,
) -> tuple[Case, ...]:
    """One row per expected case; `missing` is the outcome of a case
    `cases` does not report; `statuses` is `setup.contexts`."""
    by_id = {case["id"]: case for case in cases}
    statuses = statuses or {}
    rows = []
    for case_id, slot in slots.items():
        context = slot.get("context")
        status = statuses.get(context) if context else None
        found = by_id.get(case_id, {})
        step = _int(found.get("failed_step"))
        steps = slot.get("steps", ())
        rows.append(
            Case(
                plan_id=slot["plan_id"],
                layer=slot["layer"],
                name=slot["name"],
                outcome=found.get("outcome", missing),
                skipped_in_base=slot.get("skipped_in_base", False),
                not_found=slot.get("not_found", False),
                failed_step=step,
                step_text=steps[step - 1]
                if step and slot["layer"] == "browser"
                else None,
                issue=found.get("issue") if slot["layer"] == "browser" else None,
                duration_s=found.get("duration_s"),
                pr_test=slot.get("pr_test"),
                context=context,
                context_status=status if status not in (None, "ok") else None,
            )
        )
    return tuple(rows)


def _ran_contexts(rows: tuple[Case, ...]) -> tuple[str, ...]:
    """D6: the contexts in which a case actually ran (passed, failed, or a
    browser check blocked at a recorded step), in enum order."""
    ran = {
        case.context
        for case in rows
        if case.outcome in ("pass", "fail")
        or (case.layer == "browser" and case.outcome == "blocked" and case.failed_step)
    }
    return tuple(c for c in company.CONTEXTS if c in ran)


def load(frozen: Path, head_sha: str, tests_changed: Any = None) -> E2E:
    """The checked E2E part of a review from its frozen files. No `e2e.json`:
    E2E was off (an E1 review). `tests_changed` is the triage's list of the
    tests the PR changes (story 5.4 D2)."""
    raw = _read(frozen / E2E_FILE)
    if raw is MISSING:
        return E2E(enabled=False, head_sha=head_sha)
    status = _status(raw)
    if status is None:
        log.warning("E2E status invalid: %s", E2E_FILE)
        return E2E(enabled=True, head_sha=head_sha, blocked="results_invalid")
    if not status["enabled"]:
        return E2E(enabled=False, head_sha=head_sha)

    plan = _plan(frozen, head_sha)
    base = {
        "enabled": True,
        "head_sha": head_sha,
        "dataset": status.get("dataset"),
        "age_days": status.get("template_age_days"),
        "blocked": status.get("blocked"),
        "not_applicable": status.get("not_applicable"),
        "base_ref": status.get("base_ref"),
        "base_sha": status.get("base_sha"),
    }
    if plan is not None:
        base["not_tested"] = tuple(
            (item["what"], item["why"]) for item in plan["not_tested"]
        )
        base["prose"] = _prose(plan)
    if base["not_applicable"] == "modules_not_installed" and plan is not None:
        expected = _expected(_read(frozen / EXPECTED_FILE), head_sha, plan)
        if expected is not None:
            base["not_installed"] = tuple(expected.get("not_installed", ()))
    if base["not_applicable"] or base["blocked"] in BLOCKED_BEFORE_RUN:
        return E2E(**base)
    if plan is None:
        log.warning("E2E plan invalid: %s", PLAN_FILE)
        return E2E(**{**base, "blocked": base["blocked"] or "plan_invalid"})

    def invalid(problems: list[str]) -> E2E:
        log.warning("E2E results invalid: %s", "; ".join(problems))
        return E2E(**{**base, "blocked": base["blocked"] or "results_invalid"})

    expected = _expected(_read(frozen / EXPECTED_FILE), head_sha, plan)
    if expected is None:
        return invalid([f"{EXPECTED_FILE}: not an inventory"])
    base["upgraded"] = tuple(expected["upgrade"])
    base["installed"] = tuple(expected["install"])
    base["caught_up"] = tuple(expected.get("catch_up", ()))
    base["not_installed"] = tuple(expected.get("not_installed", ()))
    base["missing_in_stack"] = tuple(expected.get("missing_in_stack", ()))
    cases = _read(frozen / CASES_FILE)
    slots = _slots(plan, expected, _tests_changed(tests_changed))
    if cases is MISSING and base["blocked"]:
        # stopped before phase B wrote its results: show what did not run
        return E2E(**base, cases=_rows(slots, [], missing="not_run"))
    if cases is MISSING or cases is None:
        return invalid([f"{CASES_FILE}: missing or not JSON"])
    problems = check_cases(
        cases, head_sha=head_sha, dataset=base["dataset"], slots=slots
    )
    if problems:
        return invalid(problems)
    statuses = cases["setup"].get("contexts") or {}
    rows = _rows(slots, cases["cases"], statuses=statuses)
    return E2E(
        **base,
        catch_up=cases["setup"].get("catch_up"),
        upgrade=cases["setup"]["upgrade"],
        server=cases["setup"]["server"],
        cases=rows,
        contexts=_ran_contexts(rows),
        ran=True,
    )
