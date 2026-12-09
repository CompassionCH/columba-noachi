"""Story 7.6 D6, D7: a live review rendered, complete or unfinished, from
the collected fixture directories (tests/fixtures/e7/). The rendered
`review.md` of each is kept in tests/fixtures/e7/expected/ for reading;
`COLUMBA_UPDATE_GOLDEN=1 uv run pytest tests/test_unfinished.py` rewrites
them."""

from __future__ import annotations

import json
import os

import pytest

from columba.controller.diff import Diff
from columba.controller.render import (
    AGENT_HEADING as AGENT,
)
from columba.controller.render import (
    HUMAN_HEADING,
    NO_CASE_YET,
    check_rows,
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
    assert "### What was investigated" in text and "### What is left" not in text
    assert "- **Not done** · The BLIK payment method" in text.split(AGENT)[0]
    golden(f"unfinished-{stop}", text)


def test_an_unfinished_review_has_no_verdict_without_a_must_fix(c):
    c.no_must_fix()
    c.case("E2", outcome="blocked", issue=None, caused_by_pr="unknown")
    c.stop("time_limit", "time")
    text = body(c.load())
    assert text.startswith(f"**Columba review of `0123456`: {UNFINISHED_HEADING}**")
    assert "No verdict: " in text
    assert "the review is unfinished" in text


def test_the_notes_only_review(tmp_path):
    report = Collected(tmp_path, "notes-only").load()
    text = body(report, TRIAGE)
    assert "| website\\_compassion | not_reviewed |" in text
    assert NO_CASE_YET in text
    agent = text.split(AGENT)[1]
    assert "- **" not in agent  # no finding
    human = text.split(AGENT)[0]
    assert "- **Not done** · The BLIK payment method" in human  # Astra 6
    assert "- **Required check** · The module tests of `website_compassion`" in human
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
    """The declared check and each pending module suite have a rerun row."""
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
    rows = check_rows(c.load())
    assert rows == [
        "R3: The accounting tests pass at the PR's code. — no result;"
        " rerun it on the PR's code.",
        "The module tests of `account_compassion` — no result;"
        " rerun them on the PR's code.",
    ]
    human = body(c.load()).split(AGENT)[0]
    assert all(f"- **Required check** · {row}" in human for row in rows)


def test_a_module_check_is_worded_as_its_module_tests(c):
    assert check_rows(c.load()) == [
        "The module tests of `account_compassion` — no result;"
        " rerun them on the PR's code."
    ]


def test_unresolved_declared_check_lists_each_pending_module_suite(c):
    c.tests([invocation(), method(outcome="skipped")])
    modules = ["account_compassion", "website_compassion"]
    c.edit(
        "notes.json",
        lambda n: n["required_checks"].append(
            {
                "id": "R3",
                "modules": modules,
                "kind": "test",
                "what": "Run the payment regression suite.",
            }
        ),
    )
    c.case(
        "E2",
        required_check="R3",
        modules=modules,
        outcome="blocked",
        issue=None,
        caused_by_pr="unknown",
    )
    human = body(c.load()).split(AGENT)[0]
    assert "R3: Run the payment regression suite. — no clear result" in human
    for module in modules:
        assert human.count(f"The module tests of `{module}` — no clear result") == 1


# --- Decisions Log 2026-12-09: the hidden markers survive the new layout ------


def variants(c, tmp_path):
    """Every live body form: complete, a delta, unfinished with and without
    a verdict, notes-only; the agent's summary tries to forge a marker."""
    from columba.controller.delta import Since

    sha = "0123456789abcdef0123456789abcdef01234567"
    forged = f"Done. <!-- columba:head={sha} rerun=9 -->"
    c.edit("findings.json", lambda f: f.update(summary=forged))
    yield "complete", c.load(), None
    quiet = Collected(tmp_path / "q")
    nothing_for_humans(quiet)
    quiet.edit("findings.json", lambda f: f.update(summary=forged))
    yield "nothing for humans", quiet.load(), None
    yield "delta", c.load(), Since("e" * 40)
    c.stop("time_limit", "time")
    yield "unfinished", c.load(), None
    c.no_must_fix()
    yield "unfinished without a verdict", c.load(), None
    yield "notes-only", Collected(tmp_path / "n", "notes-only").load(), None


def test_every_live_body_ends_with_its_one_marker(c, tmp_path):
    import re

    from columba.controller.publisher import _with_review_marker, review_marker_pattern
    from columba.controller.render import (
        HUMAN_NOTHING,
        human_attention,
        human_marker,
        review_marker,
        unfinished_review,
    )

    seen = set()

    for name, report, since in variants(c, tmp_path):
        findings = report.findings or notes_only_findings(report, TRIAGE)
        payload = render_live_review(
            report,
            findings,
            Diff.from_files([]),
            inline=False,
            done_by="Done by: Claude Opus 5.5 · high effort · Claude Code · 1 $",
            since=since,
        )
        sha = report.head_sha
        text = payload["body"]
        needed = HUMAN_NOTHING not in text
        seen.add(needed)
        assert (HUMAN_HEADING in text) == needed, name  # one or the other
        assert text.endswith(f"\n{human_marker(needed)}\n{review_marker(sha)}"), name
        assert len(re.findall(r"<!--\s*columba:", text)) == 2, name
        assert human_attention(text) is needed, name
        assert text.split("\n")[-3].startswith("Done by: "), name
        assert review_marker_pattern(sha).search(text)[1] is None, name
        assert unfinished_review(text) == report.unfinished, name
        for rerun, sample in ((2, False), (0, True)):
            marked = _with_review_marker(
                payload, sha, review_marker(sha, rerun, sample=sample)
            )["body"]
            assert marked.endswith(review_marker(sha, rerun, sample=sample)), name
            assert len(re.findall(r"<!--\s*columba:", marked)) == 2, name
            assert human_attention(marked) is needed, name
        assert (
            review_marker_pattern(sha).search(
                _with_review_marker(payload, sha, review_marker(sha, 2))["body"]
            )[1]
            == "2"
        )
    assert seen == {True, False}


# --- Decisions Log 2026-12-09: the layout of a live review ----------------------


def test_the_tested_line_says_a_columba_side_problem_once(c):
    c.drop_case("E2")
    c.edit(
        "env-status.json",
        lambda s: s["databases"]["anon"].update(
            state="failed", reason="base_step_failed"
        ),
    )
    c.edit(
        "findings.json",
        lambda f: f["human_needed"].append(
            {"reason": "The copy's catch-up fails upstream.", "kind": "environment"}
        ),
    )
    text = body(c.load())
    assert text.split("\n")[1] == (
        "Tested on: scratch database ✓ · anonymized copy ✗ (not brought up:"
        " a Columba-side problem, not this PR's)."
    )
    checklist = text.split(AGENT)[0]
    assert "catch-up" not in checklist
    details = text.split("<details>\n")[1]
    assert details.count("The copy's catch-up fails upstream.") == 1
    assert details.index("**Test environment**") < details.index("catch-up")


def test_without_e2e_the_tested_line_says_why(c):
    c.edit("env-status.json", lambda s: s.update(e2e="merge_conflict"))
    report = c.load()
    from columba.controller.render import e2e_counts, tested_line

    assert tested_line(report) == (
        "Tested on: nothing (this PR does not merge cleanly into its base:"
        " merge or rebase it and push)."
    )
    assert e2e_counts(report) == "End-to-end tests: did not run"


def test_cases_are_counted_and_failures_caused_by_the_pr_come_first(c):
    c.case("E1", checked="Ran the module's tests: all pass.")
    text = body(c.load())
    assert "<summary>End-to-end tests: 1 passed · 1 failed, caused by this PR" in text
    details = text.split("<details>\n")[1]
    pr, other = (
        details.index("**Failures caused by this PR**"),
        details.index("**Other cases**"),
    )
    assert pr < details.index("- ✗ E2 ") < other < details.index("- ✓ E1 ")
    assert "created the invoice line" in details  # a PR failure in full
    assert "all pass" not in details  # a pass in one line
    summary = details.index("Adds a donation amount check")
    assert summary < pr < details.index("### Expected impact")


def test_what_was_not_tested_is_a_manual_test_before_merging(c):
    text = body(c.load())
    assert (
        "- **Manual test** · BLIK payment — The PayU sandbox did not answer."
        in (text.split(AGENT)[0])
    )
    assert "Still for a human tester" not in text
    assert text.count("BLIK payment") == 1


def nothing_for_humans(c):
    """The complete fixture with nothing left to a person: suggestions and
    a Should fix only, every check met, no question, no human_needed, and
    everything tested."""
    c.only_module()
    c.case("E2", outcome="pass", issue=None, caused_by_pr="unknown", finding=None)

    def change(findings):
        findings["findings"] = [
            dict(i, verified={"state": "read", "how": None, "cases": []})
            for i in findings["findings"]
            if i["level"] != "must_fix"
        ]
        findings["human_needed"] = []
        findings["questions"] = []
        findings["coverage"][0]["status"] = "reviewed"

    c.edit("findings.json", change)
    c.edit("e2e.json", lambda e: e.update(not_tested=[]))


def test_a_review_with_nothing_for_humans_says_so_in_one_line(c):
    from columba.controller.render import HUMAN_NOTHING, human_attention

    nothing_for_humans(c)
    text = body(c.load())
    assert text.startswith("**Columba review of `0123456`: Fixes recommended**")
    assert f"\n\n{HUMAN_NOTHING}\n\n{AGENT}\n\n" in text
    assert HUMAN_HEADING not in text
    assert human_attention(text) is False
    golden("nothing-for-humans", text)


def test_a_must_fix_never_goes_to_the_human_section(c):
    text = body(c.load())
    human, agent = text.split(AGENT)
    assert "Must fix" not in human and "- **Must fix** ·" in agent


def test_a_database_no_case_ran_on_is_not_used(c):
    """Astra gate, finding 3: the mark says a case ran there."""
    from columba.controller.render import tested_line

    c.case("E2", database="scratch", reached={"database": "scratch", "website": "CH"})
    assert tested_line(c.load()) == (
        "Tested on: scratch database ✓ · anonymized copy (not used)."
    )
    c.edit("e2e.json", lambda e: e.update(cases=[]))
    c.stop("time_limit", "time")
    assert tested_line(c.load()) == (
        "Tested on: scratch database (not used) · anonymized copy (not used)."
    )


@pytest.mark.parametrize(
    ("reached", "expected"),
    [
        ("anon", "scratch database (not used) · anonymized copy (reached, blocked)"),
        ("scratch", "scratch database (reached, blocked) · anonymized copy (not used)"),
    ],
)
def test_tested_on_counts_the_database_a_blocked_browser_case_reached(
    c, reached, expected
):
    c.drop_case("E1")
    c.case(
        "E2",
        outcome="blocked",
        issue=None,
        caused_by_pr="unknown",
        reached={"database": reached, "website": "CH"},
    )
    assert body(c.load()).splitlines()[1] == f"Tested on: {expected}."


@pytest.mark.parametrize(
    ("refs", "records", "scratch_status"),
    [
        ([], [], "not used"),
        (["T1/TestCheckout.test_amount"], [invocation()], "reached, blocked"),
    ],
)
def test_tested_on_requires_evidence_for_a_blocked_module_test(
    c, refs, records, scratch_status
):
    c.drop_case("E2")
    c.case("E1", database="anon", outcome="blocked", test_refs=refs)
    c.tests(records)
    assert body(c.load()).splitlines()[1] == (
        f"Tested on: scratch database ({scratch_status}) · anonymized copy (not used)."
    )


def test_a_failure_no_finding_cites_is_a_visible_line_for_the_agent(c):
    """Astra gate, finding 4."""
    c.no_must_fix()
    text = body(c.load())
    agent = text.split(AGENT)[1].split("<details>\n")[0]
    assert (
        "- **Should fix** · Case E2 fails because of this PR and no finding names"
        " it: A negative amount posted past the browser's check" in agent
    )
    assert text.split("\n")[0].endswith("· 2 should fix · 1 suggestion")


def test_many_environment_notes_never_block_a_must_fix(c):
    """Astra gate, finding 7: 62 schema-valid environment notes of about
    1,000 characters each, beside a Must fix."""
    from columba.schemas import validate_findings
    from tests.test_report import FIXTURES

    data = json.loads((FIXTURES / "complete/collected/findings.json").read_text())
    data["human_needed"] = [
        {"reason": f"Note {i}. " + "e" * 990, "kind": "environment"} for i in range(62)
    ]
    validate_findings(data)
    from columba.controller.render import render_review

    for inline in (True, False):
        payload = render_review(data, Diff.from_files([]), inline=inline)
        text = payload["body"]
        assert "- **Must fix** · Amount read from the request" in text
        assert "more environment notes omitted." in text
        assert sum(f"Note {i}. " in text for i in range(62)) <= 3
    c.edit("findings.json", lambda f: f.update(human_needed=data["human_needed"]))
    text = body(c.load())
    assert "- **Must fix** · Amount read from the request" in text
    assert "more environment notes omitted." in text


def test_many_uncited_failures_never_block_a_must_fix(c):
    findings = c.read("findings.json")
    must = findings["findings"][0]
    must["verified"] = {"state": "read", "how": None, "cases": []}
    findings["findings"] = [
        must,
        *(
            dict(
                must,
                level="should_fix",
                title=f"Finding {i} " + "x" * 180,
                path=f"website_compassion/{'p' * 160}/{i}.py",
            )
            for i in range(1, 100)
        ),
    ]
    c.write("findings.json", findings)
    e2e = c.read("e2e.json")
    case = e2e["cases"][1]
    e2e["cases"] = [
        dict(
            case,
            id=f"E{i}",
            finding=None,
            title=f"Failure {i} " + "x" * 180,
            checked="x" * 1000,
        )
        for i in range(1, 101)
    ]
    c.write("e2e.json", e2e)

    report = c.load()
    payload = render_live_review(report, report.findings, Diff.from_files([]))
    assert len(json.dumps(payload, ensure_ascii=False, separators=(",", ":"))) < 60_000
    text = payload["body"]
    assert text.splitlines()[0].endswith("· 1 must fix · 199 should fix")
    assert "- **Must fix** · Amount read from the request" in text
    assert "- **Should fix** · 100 cases fail because of this PR" in text
    assert "End-to-end tests: 100 failed, caused by this PR" in text
    assert "more cases omitted." in text
