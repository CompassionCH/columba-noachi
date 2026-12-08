"""Story 7.6 D6, D7: a live review rendered, complete or unfinished, from
the collected fixture directories (tests/fixtures/e7/). The rendered
`review.md` of each is kept in tests/fixtures/e7/expected/ for reading;
`COLUMBA_UPDATE_GOLDEN=1 uv run pytest tests/test_unfinished.py` rewrites
them."""

from __future__ import annotations

import os

import pytest

from columba.controller.diff import Diff
from columba.controller.render import (
    NO_CASE_YET,
    decide_live,
    live_e2e_section,
    notes_only_findings,
    render_live_review,
)
from columba.session import STOP_REASONS, UNFINISHED_HEADING, stop_text
from tests.test_report import FIXTURES, Collected, invocation, method

EXPECTED = FIXTURES / "expected"
TRIAGE = {"areas": [{"name": "website_compassion", "files": []}]}


def body(report, triage=None) -> str:
    findings = report.findings or notes_only_findings(report, triage)
    return render_live_review(report, findings, Diff.from_files([]), inline=False)[
        "body"
    ]


def golden(name: str, text: str) -> None:
    path = EXPECTED / f"{name}.md"
    if os.environ.get("COLUMBA_UPDATE_GOLDEN"):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text + "\n")
    assert path.read_text() == text + "\n"


@pytest.fixture
def c(tmp_path):
    return Collected(tmp_path)


def test_the_complete_review(c):
    text = body(c.load())
    assert text.startswith("**Columba review of `0123456`: Changes requested**")
    assert UNFINISHED_HEADING not in text
    golden("complete", text)


@pytest.mark.parametrize("stop", STOP_REASONS)
def test_each_stop_reason_has_its_heading_and_text(c, stop):
    c.stop(stop, "time" if stop == "time_limit" else None)
    text = body(c.load())
    assert text.startswith(
        f"**Columba review of `0123456`: {UNFINISHED_HEADING} · Changes requested**"
    )
    assert f"**{UNFINISHED_HEADING}.** {stop_text(stop, 120)}" in text
    assert "### What was investigated" in text and "### What is left" in text
    golden(f"unfinished-{stop}", text)


def test_an_unfinished_review_has_no_verdict_without_a_must_fix(c):
    c.no_must_fix()
    c.case("E2", outcome="blocked", issue=None, caused_by_pr="unknown")
    c.stop("time_limit", "time")
    text = body(c.load())
    assert text.startswith(f"**Columba review of `0123456`: {UNFINISHED_HEADING}**")
    assert "Columba could not reach a verdict:" in text
    assert "the review is unfinished" in text


def test_the_notes_only_review(tmp_path):
    report = Collected(tmp_path, "notes-only").load()
    text = body(report, TRIAGE)
    assert "| website\\_compassion | not_reviewed |" in text
    assert NO_CASE_YET in text
    assert "- **" not in text  # no finding
    golden("notes-only", text)


def test_a_static_checkpoint_says_no_case_ran_yet(c):
    c.remove("e2e.json")
    c.edit(
        "findings.json",
        lambda f: [
            i["verified"].update(state="read", how=None, cases=[])
            for i in f["findings"]
        ],
    )
    c.edit("checkpoint.json", lambda m: m.update(kind="static"))
    c.stop("session_failed")
    text = body(c.load())
    assert NO_CASE_YET in text
    assert "Must fix" in text


def test_dropped_references_have_one_controller_line(c):
    c.stop("time_limit", "time")
    c.case("E1", test_refs=["T7", "T9"])
    text = "\n".join(live_e2e_section(c.load()))
    assert (
        "2 references to test runs or cases that did not finish were dropped." in text
    )
    assert "- – E1 · module tests on the scratch database" in text  # blocked


# --- D6: the environment, copy-state, companion and deploy-order lines ----------


def section(c) -> str:
    return "\n".join(live_e2e_section(c.load(), org="CompassionCH"))


def test_the_environment_line(c):
    def status(s):
        s["databases"]["scratch"] = {"state": "failed", "reason": "stack_failed"}
        s["databases"]["anon"] = {"state": "data_only", "reason": "ahead"}

    c.edit("env-status.json", status)
    text = section(c)
    assert (
        "Databases: the anonymized copy: queried only, never served (26 days old),"
        " it already holds a later version of a changed module; the scratch"
        " database: could not be brought up, the scratch database could not be"
        " installed at the stack's pins (a stack problem, not this pull"
        " request's)." in text
    )
    assert "The scratch database could not be installed: a module" in text


def test_the_copy_state_lines(c):
    c.edit(
        "env-status.json",
        lambda s: s["copy_state"].update(
            website_compassion={"state": "ahead", "basis": ["versions"]}
        ),
    )
    text = section(c)
    assert (
        "The test copy already holds `website_compassion` at a later version than"
        " this PR: its upgrade path was tested on a fresh database only." in text
    )
    assert (
        "Whether the test copy already holds `account_compassion`'s change is"
        " unknown." in text
    )


def test_the_companion_lines(c):
    def companions(s):
        base = s["companions"][0]
        s["companions"] = [
            base,
            {
                **base,
                "repo": "tools",
                "number": 31,
                "eligibility": "read_only",
                "reason": "outside_roster",
            },
            {
                **base,
                "repo": "x",
                "number": 5,
                "head_sha": None,
                "github_state": None,
                "eligibility": "not_readable",
                "reason": "app_not_installed",
            },
        ]

    c.edit("env-status.json", companions)
    text = section(c)
    accounting = "CompassionCH/compassion-accounting#298 (open on GitHub)"
    assert f"Reviewed with {accounting} at `bbbbbbb`." in text
    assert (
        "CompassionCH/tools#31 (open on GitHub) was read only: "
        "its author is not on the roster." in text
    )
    assert "CompassionCH/x#5 was not readable." in text


def test_the_deploy_orders_tried(c):
    assert "Deploy orders tried: this pull request first; companions first." in (
        section(c)
    )
    c.write_lines("a1/db-history.jsonl", c.lines("a1/db-history.jsonl")[:4])
    assert "Deploy orders" not in section(c)


def test_a_case_line_says_the_cause_and_a_derived_outcome(c):
    c.tests([invocation(), method(outcome="fail")])
    text = section(c)
    assert (
        "- ✗ E1 · module tests on the scratch database, code `pr` ·"
        " website\\_compassion's own tests: failed, cause unknown (outcome from"
        " the test records)." in text
    )
    assert (
        "both companies, Switzerland active · A negative amount posted past the"
        " browser's check: failed (wrong result), caused by this pull request." in text
    )
    assert "AssertionError" not in text  # a failure is compared, never shown


def test_the_merge_conflict_and_no_stack_texts(c):
    c.edit("env-status.json", lambda s: s.update(e2e="merge_conflict"))
    assert "does not merge cleanly" in section(c)
    c.edit("env-status.json", lambda s: s.update(e2e="no_stack"))
    text = section(c)  # milestone 2 (V2): the missing stack, Columba's problem
    assert "Odoo stack is missing or incomplete" in text
    assert "Not applicable" not in text


def test_the_stored_decision_is_used(c):
    report = c.load()
    findings = report.findings
    decision = decide_live(report, findings)
    payload = render_live_review(
        report, findings, Diff.from_files([]), decision=decision
    )
    assert "Changes requested" in payload["body"]


def test_the_required_checks_line_names_each_open_check_once(c):
    """E7 acceptance: an open declared `test` check covers its modules' own
    checks, and only a check with no result at all says so."""
    c.edit(
        "notes.json",
        lambda n: n["required_checks"].append(
            {
                "id": "R3",
                "modules": ["account_compassion"],
                "kind": "test",
                "what": "The accounting tests pass at the PR's code.",
            }
        ),
    )
    text = section(c)
    assert "Required checks without a clear result: R3 (no result)." in text
    assert "`account_compassion`" not in text.split("Required checks")[1]


def test_a_module_check_is_worded_as_its_module_tests(c):
    text = section(c)
    assert (
        "Required checks without a clear result: the module tests of"
        " `account_compassion` (no result)." in text
    )
