"""Story 7.6: a live review's collected files loaded and checked, outcomes
derived from Odoo's records, required checks and C9's verdict rule. Fixtures
built from the schema samples (tests/fixtures/e7/). No network."""

from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest

from columba.controller import report as reports
from columba.controller.render import (
    Reason,
    Verdict,
    decide_live,
    notes_only_findings,
)
from tests.conftest import orchestrator_instructions

FIXTURES = Path(__file__).parent / "fixtures" / "e7"
HEAD = "0123456789abcdef0123456789abcdef01234567"


class Collected:
    """A copy of a fixture review directory, editable file by file."""

    def __init__(self, tmp_path: Path, name: str = "complete"):
        self.root = tmp_path / name
        shutil.copytree(FIXTURES / name, self.root)
        self.dir = self.root / "collected"

    def read(self, name: str):
        return json.loads((self.dir / name).read_text())

    def write(self, name: str, data) -> None:
        path = self.dir / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(data))

    def edit(self, name: str, change) -> None:
        data = self.read(name)
        change(data)
        self.write(name, data)

    def lines(self, name: str) -> list[dict]:
        path = self.dir / name
        if not path.exists():
            return []
        return [json.loads(line) for line in path.read_text().splitlines() if line]

    def write_lines(self, name: str, records: list[dict]) -> None:
        path = self.dir / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("".join(json.dumps(r) + "\n" for r in records))

    def remove(self, name: str) -> None:
        (self.dir / name).unlink()

    def stop(self, stop: str | None, wrap_up: str | None = None) -> None:
        self.write(
            "stop.json",
            {"schema_version": 1, "stop": stop, "wrap_up": wrap_up, "minutes": 120},
        )

    def env(self, change) -> None:
        path = self.root / "env" / "env.json"
        data = json.loads(path.read_text())
        change(data)
        path.write_text(json.dumps(data))

    def only_module(self, module: str = "website_compassion") -> None:
        """The PR changes one module (the controller's own check, D4)."""

        def change(env):
            env["changed_modules"] = {module: env["changed_modules"][module]}

        self.env(change)

    def case(self, case_id: str, **fields) -> None:
        def change(e2e):
            for case in e2e["cases"]:
                if case["id"] == case_id:
                    case.update(fields)

        self.edit("e2e.json", change)

    def drop_case(self, case_id: str) -> None:
        def change(e2e):
            e2e["cases"] = [c for c in e2e["cases"] if c["id"] != case_id]

        self.edit("e2e.json", change)

        def unverify(findings):
            for item in findings["findings"]:
                item["verified"]["cases"] = [
                    c for c in item["verified"]["cases"] if c != case_id
                ]
                if (
                    item["verified"]["state"] == "reproduced"
                    and not item["verified"]["cases"]
                ):
                    item["verified"] = {"state": "read", "how": None, "cases": []}

        self.edit("findings.json", unverify)

    def no_must_fix(self) -> None:
        """No blocking finding: the verdict then rests on the E2E rule."""

        def change(findings):
            findings["findings"] = [
                f for f in findings["findings"] if f["level"] != "must_fix"
            ]
            findings["questions"] = []

        self.edit("findings.json", change)
        self.case("E2", finding=None)

    def tests(self, records: list[dict], attempt: int = 1) -> None:
        self.write_lines(f"a{attempt}/tests.jsonl", records)

    def retarget(self, sha: str) -> None:
        """The same result for another head."""
        for name in ("notes.json", "findings.json", "e2e.json"):
            if (self.dir / name).exists():
                self.edit(name, lambda data: data.update(head_sha=sha))

    def load(self):
        return reports.load(self.dir, reports.read_env(self.dir))


def invocation(
    id="T1",
    *,
    database="scratch",
    profile="pr",
    completion="completed",
    counts=None,
):
    return {
        "record": "invocation",
        "id": id,
        "database": database,
        "profile": profile,
        "shas": {"compassion-website": "a" * 40},
        "tags": "/website_compassion",
        "update": [],
        "install": ["website_compassion"],
        "phases": ["at_install", "post_install"],
        "exit_status": 0 if completion == "completed" else None,
        "completion": completion,
        "counts": counts or {"pass": 1, "fail": 0, "error": 0, "skipped": 0},
        "started_at": "2026-12-07T10:00:00.000+00:00",
        "finished_at": "2026-12-07T10:04:10.000+00:00",
        "log": "/review/evidence/odoo/3-test.log",
    }


def method(
    inv="T1",
    name="test_amount",
    outcome="pass",
    *,
    module="website_compassion",
    cls="TestCheckout",
    failure=None,
):
    record = {
        "record": "method",
        "invocation": inv,
        "module": module,
        "class": cls,
        "method": name,
        "phase": "post_install",
        "outcome": outcome,
        "duration_s": 0.5,
    }
    if outcome in ("fail", "error"):
        record["failure"] = failure or "AssertionError: <n> != <n>"
    return record


@pytest.fixture
def c(tmp_path):
    return Collected(tmp_path)


def decide(report):
    findings = report.findings or notes_only_findings(report, None)
    return decide_live(report, findings)


def reasons(decision) -> tuple:
    reason = decision.reason
    return reason if isinstance(reason, tuple) else (reason,)


# --- loading and coherence (D1, D2) ---------------------------------------------


def test_a_directory_with_notes_is_live_and_one_without_is_not(c, tmp_path):
    assert reports.is_live(c.dir)
    assert not reports.is_live(tmp_path)
    assert reports.collected_dir(None, c.root / "session") == c.dir
    assert reports.collected_dir(tmp_path, None) is None


def test_the_complete_fixture_loads_with_its_records(c):
    report = c.load()
    assert isinstance(report, reports.Report)
    assert not report.unfinished
    assert set(report.invocations) == {"T1"}
    assert [case.id for case in report.cases] == ["E1", "E2"]
    assert report.modules == ("account_compassion", "website_compassion")
    assert set(report.declared) == {"R1", "R2"}
    assert report.deploy_orders() == ["pr", "companions"]
    assert report.secrets == ("fixture-role-pw-1", "fixture-admin-pw-1")


def test_a_tests_file_of_more_than_20000_lines_is_read_whole(c):
    many = [method(name=f"test_{n}") for n in range(20_001)]
    c.tests([invocation(), *many, invocation("T2")])
    report = c.load()
    assert isinstance(report, reports.Report)
    assert set(report.invocations) == {"T1", "T2"}
    assert len(report.invocations["T1"].methods) == 20_001


def test_a_tests_file_over_the_bound_is_refused_not_cut(c, monkeypatch):
    c.tests([invocation(), method()])
    size = (c.dir / "a1" / "tests.jsonl").stat().st_size
    monkeypatch.setattr(reports, "TESTS_MAX_BYTES", size - 1)
    refused = c.load()
    assert isinstance(refused, reports.Refused)
    assert any("tests.jsonl: larger than" in p for p in refused.problems)


def test_an_invalid_file_without_a_stop_is_refused(c):
    c.edit("e2e.json", lambda e2e: e2e["cases"][0].update(kind="nonsense"))
    refused = c.load()
    assert isinstance(refused, reports.Refused)
    assert refused.outcome == "invalid_findings"


def test_test_refs_are_bound_to_invocations_without_a_stop(c):
    c.case("E1", test_refs=["T9"])
    refused = c.load()
    assert isinstance(refused, reports.Refused)
    assert any("test_refs" in p for p in refused.problems)


def test_at_a_stop_dangling_references_are_dropped_and_counted(c):
    c.stop("time_limit", "time")
    c.case("E1", test_refs=["T9", "T1/TestCheckout"])
    c.edit(
        "findings.json",
        lambda f: f["findings"][1]["verified"].update(cases=["E7"]),
    )
    report = c.load()
    assert isinstance(report, reports.Report)
    assert report.dropped == 2
    (e1,) = [case for case in report.cases if case.id == "E1"]
    assert e1.case["test_refs"] == ["T1/TestCheckout"]
    assert e1.outcome == "pass"


def test_a_test_case_left_without_reference_is_blocked(c):
    c.stop("budget", "final_due")
    c.case("E1", test_refs=["T9"])
    report = c.load()
    (e1,) = [case for case in report.cases if case.id == "E1"]
    assert (e1.outcome, e1.case["test_refs"], report.dropped) == ("blocked", [], 1)


def test_carried_references_name_the_earlier_attempt(c):
    """A resumed attempt that stops before its own first experiment still
    publishes the earlier findings, its references qualified."""
    shutil.copytree(c.dir / "a1", c.dir / "a2")
    c.tests([], attempt=2)
    c.edit("checkpoint.json", lambda m: m.update(attempt=2, carried_from=1))
    c.case("E1", test_refs=["a1:T1"])
    c.stop("session_failed")
    report = c.load()
    assert isinstance(report, reports.Report)
    assert set(report.invocations) == {"a1:T1"}
    assert report.dropped == 0
    assert report.cases[0].outcome == "pass"
    assert report.findings["findings"]


def test_an_unqualified_reference_to_an_earlier_attempt_is_refused(c):
    shutil.copytree(c.dir / "a1", c.dir / "a2")
    c.tests([], attempt=2)
    c.edit("checkpoint.json", lambda m: m.update(attempt=2, carried_from=1))
    assert isinstance(c.load(), reports.Refused)  # T1 is attempt 2's name


@pytest.mark.parametrize("name", ["stop.json", "env-status.json"])
def test_an_unreadable_controller_file_publishes_as_session_failed(c, name, caplog):
    c.write(name, {"schema_version": 1})
    report = c.load()
    assert isinstance(report, reports.Report)
    assert report.stop == "session_failed" and report.unfinished
    assert str(c.dir / name) in caplog.text


# --- outcomes from the records (D3) -------------------------------------------------


def test_completed_and_all_passed_is_a_pass(c):
    c.tests([invocation(), method(), method(name="test_skip", outcome="skipped")])
    (e1, _) = c.load().cases
    assert (e1.outcome, e1.derived) == ("pass", False)


def test_a_failed_method_fails_the_case_whatever_the_agent_said(c):
    c.tests([invocation(), method(), method(name="test_minimum", outcome="error")])
    (e1, _) = c.load().cases
    assert (e1.outcome, e1.agent_outcome, e1.derived) == ("fail", "pass", True)


@pytest.mark.parametrize("completion", ["interrupted", "timeout"])
def test_an_interrupted_invocation_blocks_the_case(c, completion):
    c.tests([invocation(completion=completion), method()])
    (e1, _) = c.load().cases
    assert (e1.outcome, e1.derived) == ("blocked", True)


def test_a_method_selector_reads_only_that_method(c):
    c.tests([invocation(), method(), method(name="test_minimum", outcome="fail")])
    c.case("E1", test_refs=["T1/TestCheckout.test_amount"])
    assert c.load().cases[0].outcome == "pass"
    c.case("E1", test_refs=["T1/TestCheckout"])
    assert c.load().cases[0].outcome == "fail"
    c.case("E1", test_refs=["T1/TestOther"])
    assert c.load().cases[0].outcome == "blocked"  # nothing it names ran


@pytest.mark.parametrize(
    "case",
    [
        {"database": "anon"},  # recorded on scratch
        {"code": "base"},  # recorded with the PR's code
        {"database": "anon", "code": "base"},  # Astra A2's claim
    ],
)
def test_a_reference_recorded_on_another_state_than_the_cases_proves_nothing(c, case):
    """Milestone 2 (V1): an invocation on another database or code profile
    than the case states is no pass, whatever its methods did."""
    c.tests([invocation(), method()])
    c.case("E1", **case)
    (e1, _) = c.load().cases
    assert (e1.outcome, e1.derived) == ("blocked", True)
    c.tests([invocation(), method(outcome="fail")])
    (e1, _) = c.load().cases
    assert e1.outcome == "blocked"  # nor a failure of this case


def test_a_case_whose_methods_all_skipped_is_not_a_pass(c):
    """Milestone 2 (V3, Opus O3): C7's pass needs a method that passed."""
    c.tests([invocation(), method(outcome="skipped")])
    (e1, _) = c.load().cases
    assert (e1.outcome, e1.derived) == ("blocked", True)
    c.tests([invocation(), method(), method(name="test_skip", outcome="skipped")])
    c.case("E1", test_refs=["T1/TestCheckout.test_skip"])
    assert c.load().cases[0].outcome == "blocked"
    c.case("E1", test_refs=["T1/TestCheckout"])
    assert c.load().cases[0].outcome == "pass"


def test_a_module_whose_methods_all_skipped_is_unresolved(c):
    """Milestone 2 (V3): the controller's module check needs a passed
    method of the module; all skipped is unresolved, no clean verdict."""
    complete_verdict(c)
    c.tests([invocation(), method(outcome="skipped")])
    c.drop_case("E1")
    c.case("E2", modules=["partner_compassion"])
    report = c.load()
    assert module_states(report) == {"website_compassion": "unresolved"}
    assert decide(report).verdict is None
    assert Reason.E2E_REQUIRED_CHECK_UNRESOLVED in reasons(decide(report))


def test_a_browser_case_that_reached_another_database_is_blocked(c):
    c.case("E2", reached={"database": "scratch", "website": "CH"})
    (_, e2) = c.load().cases
    assert (e2.outcome, e2.derived, e2.case["issue"]) == ("blocked", True, None)


# --- the verdict rule (D4, D5; C9's fixtures) ----------------------------------------


def test_a_must_fix_requests_changes_and_a_failure_caused_by_the_pr_is_a_fix(c):
    """Decisions Log 2026-12-09: the verdict follows the most severe
    finding; a case failing because of the PR gives a verdict whatever
    else is open, as before, now "Fixes recommended"."""
    assert decide(c.load()).verdict == Verdict.CHANGES_REQUESTED
    c.no_must_fix()
    c.only_module()
    assert decide(c.load()).verdict == Verdict.FIXES_RECOMMENDED  # E2, yes


def complete_verdict(c):
    """Suggestions only, E2 a passing browser case, one changed module:
    "No blocking issues" until a test changes one thing."""
    c.no_must_fix()
    c.edit(
        "findings.json",
        lambda f: f.update(
            findings=[i for i in f["findings"] if i["level"] == "suggestion"]
        ),
    )
    c.only_module()
    c.case("E2", outcome="pass", issue=None, caused_by_pr="unknown")
    c.edit("findings.json", lambda f: f["coverage"][0].update(status="reviewed"))


def should_fix(c):
    """A Should fix finding read from the code, citing no case."""

    def add(findings):
        findings["findings"].append(
            {
                "level": "should_fix",
                "title": "Missing translation wrapper",
                "path": "website_compassion/controllers/checkout.py",
                "line": 50,
                "what": "The message is a plain string.",
                "why": "User-facing strings are translated.",
                "fix": "Wrap it in _().",
                "verified": {"state": "read", "how": None, "cases": []},
            }
        )

    c.edit("findings.json", add)


def test_a_should_fix_only_recommends_fixes(c):
    complete_verdict(c)
    should_fix(c)
    assert decide(c.load()).verdict == Verdict.FIXES_RECOMMENDED


def test_a_should_fix_alone_does_not_override_an_open_check(c):
    """Like "No blocking issues", "Fixes recommended" from a finding read
    in the code needs every required check answered."""
    complete_verdict(c)
    should_fix(c)
    c.drop_case("E2")
    decision = decide(c.load())
    assert decision.verdict is None
    assert Reason.E2E_REQUIRED_CHECK_MISSING in reasons(decision)


def test_a_failure_caused_by_the_pr_no_finding_cites_counts_as_a_should_fix(c):
    complete_verdict(c)
    c.case("E2", outcome="fail", issue="wrong_result", caused_by_pr="yes")
    assert decide(c.load()).verdict == Verdict.FIXES_RECOMMENDED


def test_a_failure_caused_by_the_pr_cited_by_a_suggestion_follows_it(c):
    """A finding cites the case: its severity rules, here a suggestion."""
    complete_verdict(c)
    c.case("E2", outcome="fail", issue="wrong_result", caused_by_pr="yes")
    c.edit(
        "findings.json",
        lambda f: f["findings"][0].update(
            verified={"state": "reproduced", "how": "browser", "cases": ["E2"]}
        ),
    )
    assert decide(c.load()).verdict == Verdict.NO_BLOCKING_ISSUES


def test_the_complete_case_has_no_blocking_issues(c):
    complete_verdict(c)
    assert decide(c.load()).verdict == Verdict.NO_BLOCKING_ISSUES


def test_a_declared_check_whose_case_is_blocked_withholds_the_verdict(c):
    """A passing module test, the declared payment-flow check blocked."""
    complete_verdict(c)
    c.case("E2", outcome="blocked")
    decision = decide(c.load())
    assert decision.verdict is None
    assert reasons(decision) == (Reason.E2E_REQUIRED_CHECK_UNRESOLVED,)


def test_the_same_check_with_its_case_omitted_is_missing(c):
    complete_verdict(c)
    c.drop_case("E2")
    decision = decide(c.load())
    assert decision.verdict is None
    assert reasons(decision) == (Reason.E2E_REQUIRED_CHECK_MISSING,)


def test_a_check_dropped_from_the_notes_stays_required(c):
    complete_verdict(c)
    c.drop_case("E2")
    c.edit("notes.json", lambda n: n.update(required_checks=n["required_checks"][1:]))
    decision = decide(c.load())
    assert Reason.E2E_REQUIRED_CHECK_MISSING in reasons(decision)


def test_a_check_declared_only_in_the_last_notes_is_required(c):
    complete_verdict(c)
    c.write_lines("required.jsonl", c.lines("required.jsonl")[1:])  # R1 not kept
    c.drop_case("E2")
    report = c.load()
    assert "R1" in report.declared
    assert Reason.E2E_REQUIRED_CHECK_MISSING in reasons(decide(report))


def failing_tests(c, caused="no"):
    """E1 fails on T1's test_minimum, the agent says `caused`."""
    complete_verdict(c)
    failure = "AssertionError: amount <n> refused"
    c.tests(
        [
            invocation(),
            method(),
            method(name="test_minimum", outcome="fail", failure=failure),
        ]
    )
    c.case("E1", outcome="fail", issue="wrong_result", caused_by_pr=caused)
    return failure


def test_a_failure_the_base_shows_keeps_the_verdict(c):
    failure = failing_tests(c)
    records = c.lines("a1/tests.jsonl")
    records += [
        invocation("T2", profile="base"),
        method("T2", "test_minimum", "fail", failure=failure),
    ]
    c.tests(records)
    report = c.load()
    assert report.cases[0].cause == "no"
    assert decide(report).verdict == Verdict.NO_BLOCKING_ISSUES


def test_not_caused_by_the_pr_without_a_base_comparison_counts_as_unknown(c):
    failing_tests(c)
    report = c.load()
    assert report.cases[0].cause == "unknown"
    decision = decide(report)
    assert decision.verdict is None
    assert Reason.E2E_REQUIRED_CHECK_UNRESOLVED in reasons(decision)


@pytest.mark.parametrize(
    "base",
    [
        {"name": "test_amount"},  # another method
        {"failure": "AssertionError: another assertion"},
        {"database": "anon"},  # another database
        {"completion": "interrupted"},
    ],
)
def test_a_base_failure_of_another_method_clears_nothing(c, base):
    failure = failing_tests(c)
    records = c.lines("a1/tests.jsonl")
    records += [
        invocation(
            "T2",
            profile="base",
            database=base.get("database", "scratch"),
            completion=base.get("completion", "completed"),
        ),
        method(
            "T2",
            base.get("name", "test_minimum"),
            "fail",
            failure=base.get("failure", failure),
        ),
    ]
    c.tests(records)
    assert c.load().cases[0].cause == "unknown"


# --- story 8.6: failures the records show on the base too -----------------------

FALSY = (
    "AssertionError: False is not true : The ready"
    " \"odoo.isTourReady('{tour}')\" code was always falsy"
)
TIMEOUT = (
    "TimeoutError: Runtime.evaluate({{'expression': \"try {{"
    " odoo.isTourReady('{tour}') }} catch {{}}\", 'awaitPromise': True}})"
)
REFUSED = "AssertionError: amount <n> refused"


def two_revisions(c, pr, base, *, completion="completed", **case):
    """website_compassion's own tests at the PR (T1: a pass and the failures
    `pr`) and at the base (T2: `base`); each failure is (method, outcome,
    text). E1 cites T1; nothing else covers the module."""
    complete_verdict(c)
    c.drop_case("E2")
    records = [invocation(), method(), invocation("T2", profile="base")]
    records += [method("T1", n, o, failure=f) for n, o, f in pr]
    records += [method("T2", n, o, failure=f) for n, o, f in base]
    records[0]["completion"] = completion
    c.tests(records)
    fields = {"outcome": "fail", "issue": "crash", "caused_by_pr": "unknown"}
    c.case("E1", **fields | case)


def test_an_unknown_test_case_the_base_matches_is_not_the_prs(c):
    """D1: the reviewer left the cause open, the records settle it."""
    same = [("test_minimum", "fail", REFUSED), ("test_mail", "error", "KeyError: x")]
    two_revisions(c, same, same)
    report = c.load()
    assert report.cases[0].cause == "no"
    assert module_states(report) == {"website_compassion": "met"}


@pytest.mark.parametrize("caused", ["no", "unknown"])
def test_an_interrupted_run_never_gives_a_clean_verdict(c, caused):
    """Gate 8.6, finding 1: the completed run's failure shows on the base,
    but the other run the case cites stopped before its end."""
    one = [("test_minimum", "fail", REFUSED)]
    two_revisions(c, one, one, caused_by_pr=caused, test_refs=["T1", "T3"])
    c.tests(
        [
            *c.lines("a1/tests.jsonl"),
            invocation("T3", completion="interrupted"),
            method("T3", "test_mail"),
        ]
    )
    report = c.load()
    assert report.cases[0].cause == "unknown"
    assert decide(report).verdict is None


@pytest.mark.parametrize("caused", ["no", "unknown"])
@pytest.mark.parametrize(
    "case",
    [
        {"pr": [("test_minimum", "fail", REFUSED), ("test_mail", "fail", "E: y")]},
        {"completion": "interrupted"},  # some of its tests never ran
        {"code": "base", "test_refs": ["T2"]},  # the PR's code never ran
    ],
)
def test_a_test_case_the_base_matches_in_part_stays_unknown(c, case, caused):
    one = [("test_minimum", "fail", REFUSED)]
    fields = {"pr": one, "caused_by_pr": caused} | case
    two_revisions(c, fields.pop("pr"), one, **fields)
    report = c.load()
    assert report.cases[0].cause == "unknown"
    assert module_states(report) == {"website_compassion": "unresolved"}


def test_a_failure_on_the_base_too_needs_no_case_to_meet_the_modules_check(c):
    """D1: no case cites the suite's failure."""
    one = [("test_minimum", "fail", REFUSED)]
    two_revisions(c, one, one)
    c.case(
        "E1",
        outcome="pass",
        issue=None,
        test_refs=["T1/TestCheckout.test_amount"],
    )
    assert module_states(c.load()) == {"website_compassion": "met"}


def test_a_later_pass_never_clears_a_failure(c):
    two_revisions(c, [("test_minimum", "fail", REFUSED)], [])
    c.tests(
        [*c.lines("a1/tests.jsonl"), invocation("T3"), method("T3", "test_minimum")]
    )
    assert module_states(c.load()) == {"website_compassion": "unresolved"}


def test_an_unknown_case_keeps_open_only_the_module_it_leaves_unexplained(c):
    """D1 is per method: one case on two changed modules' suites."""
    one = [("test_minimum", "fail", REFUSED)]
    two_revisions(c, one, one)
    shutil.copy(FIXTURES / "complete" / "env" / "env.json", c.root / "env")
    other = method(name="test_invoice", outcome="fail", module="account_compassion")
    c.tests([*c.lines("a1/tests.jsonl"), other])
    c.case("E1", modules=["account_compassion", "website_compassion"])
    assert module_states(c.load()) == {
        "account_compassion": "unresolved",
        "website_compassion": "met",
    }
    # a module the PR does not change has no check of its own: both stay open
    c.only_module()
    c.case("E1", modules=["website_compassion"])
    assert module_states(c.load()) == {"website_compassion": "unresolved"}


@pytest.mark.parametrize(
    ("pr", "base", "cause"),
    [
        (("fail", FALSY, "shop"), ("error", TIMEOUT, "shop"), "no"),  # D2
        (("error", TIMEOUT, "shop"), ("fail", FALSY, "shop"), "no"),
        (("fail", FALSY, "shop"), ("error", TIMEOUT, "cart"), "unknown"),
        (("fail", FALSY, "shop"), ("fail", FALSY, "cart"), "unknown"),
        # gate 8.6, finding 2: a name recorded with its digits normalized
        (("fail", FALSY, "shop_v<n>"), ("error", TIMEOUT, "shop_v<n>"), "unknown"),
        (("fail", FALSY, "shop_v<n>"), ("fail", FALSY, "shop_v<n>"), "unknown"),
        (("fail", FALSY, "shop_v1"), ("error", TIMEOUT, "shop_v1"), "no"),
        (("fail", FALSY, "shop_v1"), ("error", TIMEOUT, "shop_v2"), "unknown"),
        (("fail", "E: {tour}", "shop"), ("error", "E: {tour}", "shop"), "unknown"),
        (
            ("fail", FALSY, "shop"),
            ("error", "TimeoutError: Page.navigate({tour})", "shop"),
            "unknown",
        ),
    ],
)
def test_a_tour_that_never_got_ready_fails_the_same_in_both_wordings(
    c, pr, base, cause
):
    def failure(record):
        outcome, text, tour = record
        return [("test_tour", outcome, text.format(tour=tour))]

    two_revisions(c, failure(pr), failure(base), caused_by_pr="no")
    assert c.load().cases[0].cause == cause


# --- story 8.6 D3: a check Columba's own environment keeps open ------------------


def blocked_on_the_copy(c, reason="base_step_failed"):
    """R2's only case is blocked on the copy, which failed for `reason`."""
    complete_verdict(c)
    c.edit(
        "env-status.json",
        lambda s: s["databases"]["anon"].update(state="failed", reason=reason),
    )
    c.case("E2", database="anon", outcome="blocked", issue=None)


def headline(report) -> str:
    from columba.controller.diff import Diff
    from columba.controller.render import render_live_review

    body = render_live_review(report, report.findings, Diff({}, ""))["body"]
    return body.split("\n")[0]


def test_a_check_our_environment_blocks_says_so_and_that_nothing_blocks(c):
    blocked_on_the_copy(c)
    report = c.load()
    assert reasons(decide(report)) == (Reason.E2E_REQUIRED_CHECK_ENVIRONMENT,)
    assert headline(report).endswith(
        ": a required check could not run because of Columba's test environment,"
        " not because of this PR. Nothing found blocks the merge."
    )


def test_a_stack_failure_on_scratch_holds_only_what_needed_scratch(c):
    """Gate 8.5, 1: scratch failed on the stack in an install at the PR while
    the copy was ready."""
    complete_verdict(c)

    def down(status):
        status["databases"]["anon"].update(state="ready", reason=None)
        status["databases"]["scratch"].update(state="failed", reason="stack_failed")

    c.edit("env-status.json", down)
    c.case("E2", database="scratch", outcome="blocked", issue=None)
    report = c.load()
    assert report.env_problem() is None
    assert reasons(decide(report)) == (Reason.E2E_REQUIRED_CHECK_ENVIRONMENT,)
    c.case("E2", database="anon", outcome="blocked", issue=None)
    assert Reason.E2E_REQUIRED_CHECK_UNRESOLVED in reasons(decide(c.load()))


def test_no_database_for_our_own_reasons_says_so(c):
    complete_verdict(c)
    c.drop_case("E2")
    c.tests([])
    c.case("E1", outcome="blocked", issue=None, kind="shell", test_refs=[])

    def down(status):
        for entry in status["databases"].values():
            entry.update(state="failed", reason="stack_failed")

    c.edit("env-status.json", down)
    report = c.load()
    assert set(reasons(decide(report))) == {
        Reason.E2E_STACK_FAILED,
        Reason.E2E_REQUIRED_CHECK_ENVIRONMENT,
    }
    assert headline(report).endswith("Nothing found blocks the merge.")


@pytest.mark.parametrize(
    "change",
    [
        lambda c: c.edit(  # the PR's own upgrade broke the database
            "env-status.json",
            lambda s: s["databases"]["anon"].update(reason="pr_step_failed"),
        ),
        lambda c: c.case("E2", database="scratch"),  # blocked on a ready database
        lambda c: c.case(  # a failure nobody explains, beside it
            "E1", outcome="fail", issue="crash", kind="shell", test_refs=[]
        ),
    ],
)
def test_the_environment_is_never_blamed_without_the_records(c, change):
    blocked_on_the_copy(c)
    change(c)
    report = c.load()
    assert Reason.E2E_REQUIRED_CHECK_UNRESOLVED in reasons(decide(report))
    assert "Nothing found blocks" not in headline(report)


def test_a_later_environment_failure_never_hides_an_unexplained_one(c):
    """Gate 8.6, finding 3: a suite failed, uncited, before scratch's
    rebuild failed on the stack."""
    complete_verdict(c)
    c.drop_case("E2")
    c.tests([invocation(), method(), method(name="test_minimum", outcome="fail")])
    c.case("E1", test_refs=["T1/TestCheckout.test_amount"])

    def down(status):
        for entry in status["databases"].values():
            entry.update(state="failed", reason="stack_failed")

    c.edit("env-status.json", down)
    report = c.load()
    assert module_states(report) == {"website_compassion": "unresolved"}
    assert Reason.E2E_REQUIRED_CHECK_UNRESOLVED in reasons(decide(report))
    assert "Nothing found blocks" not in headline(report)


def test_incomplete_coverage_beside_the_environment_claims_nothing(c):
    blocked_on_the_copy(c)
    c.edit("findings.json", lambda f: f["coverage"][0].update(status="partial"))
    line = headline(c.load())
    assert "Columba's test environment" in line
    assert "Nothing found blocks" not in line


def browser_failure(c, base):
    complete_verdict(c)
    c.case(
        "E2",
        outcome="fail",
        issue="wrong_result",
        caused_by_pr="no",
        failed_step=3,
        **({"base": base} if base else {}),
    )


def test_a_browser_failure_the_base_run_shows_keeps_the_verdict(c):
    browser_failure(
        c,
        {"outcome": "fail", "issue": "wrong_result", "failed_step": 3, "test_refs": []},
    )
    report = c.load()
    assert report.cases[1].cause == "no"
    assert decide(report).verdict == Verdict.NO_BLOCKING_ISSUES


@pytest.mark.parametrize(
    "base",
    [
        None,
        {"outcome": "fail", "issue": "crash", "failed_step": 3, "test_refs": []},
        {"outcome": "fail", "issue": "wrong_result", "failed_step": 2, "test_refs": []},
        {"outcome": "pass", "issue": None, "failed_step": None, "test_refs": []},
    ],
)
def test_a_base_run_of_another_step_or_issue_clears_nothing(c, base):
    browser_failure(c, base)
    report = c.load()
    assert report.cases[1].cause == "unknown"
    assert Reason.E2E_REQUIRED_CHECK_UNRESOLVED in reasons(decide(report))


def module_states(report) -> dict[str, str]:
    return {check.name: check.state for check in report.checks() if not check.declared}


def test_a_changed_module_with_neither_tests_nor_a_browser_case_is_missing(c):
    complete_verdict(c)
    shutil.copy(FIXTURES / "complete" / "env" / "env.json", c.root / "env")
    report = c.load()
    assert module_states(report) == {
        "account_compassion": "missing",
        "website_compassion": "met",
    }
    assert Reason.E2E_REQUIRED_CHECK_MISSING in reasons(decide(report))


def test_a_browser_case_meets_a_modules_check(c):
    c.case("E2", modules=["website_compassion", "account_compassion"])
    assert module_states(c.load())["account_compassion"] == "met"


def test_a_companion_read_only_has_no_controller_check(c):
    c.env(lambda env: env["companions"][0].update(eligibility="read_only"))
    assert module_states(c.load()) == {"website_compassion": "met"}


def test_an_upgrade_only_invocation_does_not_count(c):
    c.only_module()
    c.tests([invocation()])  # no method record at all
    c.case("E1", outcome="blocked")
    c.drop_case("E2")
    assert module_states(c.load()) == {"website_compassion": "missing"}


def test_tags_that_ran_another_module_do_not_count(c):
    c.only_module()
    c.tests([invocation(), method(module="partner_compassion")])
    c.drop_case("E2")
    assert module_states(c.load()) == {"website_compassion": "missing"}


def test_a_base_profile_invocation_does_not_count(c):
    c.only_module()
    c.tests([invocation(profile="base"), method()])
    c.drop_case("E2")
    assert module_states(c.load()) == {"website_compassion": "missing"}


def test_failed_module_methods_with_no_case_citing_them_are_unresolved(c):
    c.only_module()
    c.tests([invocation(), method(outcome="fail")])
    c.drop_case("E1")
    states = module_states(c.load())
    assert states == {"website_compassion": "unresolved"}


def test_failed_module_methods_cited_with_a_known_cause_are_met(c):
    c.only_module()
    c.tests([invocation(), method(outcome="fail")])
    c.case("E1", outcome="fail", issue="crash", caused_by_pr="yes")
    report = c.load()
    assert module_states(report) == {"website_compassion": "met"}
    assert decide(report).verdict == Verdict.CHANGES_REQUESTED


def test_no_database_ready_withholds_the_verdict(c):
    complete_verdict(c)

    def failed(status):
        status["databases"]["anon"] = {"state": "failed", "reason": "pr_step_failed"}
        status["databases"]["scratch"] = {"state": "failed", "reason": "stack_failed"}

    c.edit("env-status.json", failed)
    assert Reason.E2E_STACK_FAILED in reasons(decide(c.load()))
    c.edit(
        "env-status.json",
        lambda s: s["databases"]["scratch"].update(reason="pr_step_failed"),
    )
    assert Reason.E2E_ENV_FAILED in reasons(decide(c.load()))


def test_a_scratch_database_ready_is_enough(c):
    complete_verdict(c)
    c.edit(
        "env-status.json",
        lambda s: s["databases"]["anon"].update(state="unavailable"),
    )
    assert decide(c.load()).verdict == Verdict.NO_BLOCKING_ISSUES


# --- unfinished (D7) ------------------------------------------------------------------


def test_a_stop_withholds_the_verdict_unless_a_must_fix(c):
    complete_verdict(c)
    c.stop("time_limit", "time")
    decision = decide(c.load())
    assert (decision.verdict, reasons(decision)) == (None, (Reason.UNFINISHED,))


def test_a_signalled_wrap_up_is_unfinished_even_with_complete_files(c):
    complete_verdict(c)
    c.stop("budget", "final_due")
    report = c.load()
    assert report.kind == "full" and report.unfinished
    assert decide(report).verdict is None


def test_a_notes_only_checkpoint_has_no_finding_and_no_area_reviewed(tmp_path):
    report = Collected(tmp_path, "notes-only").load()
    assert isinstance(report, reports.Report)
    assert report.kind == "notes" and report.findings is None
    findings = notes_only_findings(report, {"areas": [{"name": "website_compassion"}]})
    assert findings["findings"] == []
    assert findings["coverage"] == [
        {"area": "website_compassion", "status": "not_reviewed"}
    ]
    decision = decide_live(report, findings)
    assert decision.verdict is None
    assert Reason.UNFINISHED in reasons(decision)


def test_a_static_checkpoint_loads_without_e2e(c):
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
    report = c.load()
    assert isinstance(report, reports.Report)
    assert report.kind == "static" and report.cases == []


def test_the_prose_and_stop_record(c):
    c.stop("runaway")
    report = c.load()
    prose = report.prose()
    assert prose["e2e.json/cases/0/checked"].startswith("Ran the module's tests")
    assert prose["notes.json/left/0/what"] == "The BLIK payment method"
    assert "e2e.json/head_sha" not in prose  # checked against the head
    assert report.stop_record() == {
        "schema_version": 1,
        "stop": "runaway",
        "wrap_up": None,
        "minutes": 120,
    }
    assert report.with_stop("funds").stop == "funds"


def test_head_sha_is_the_notes(c):
    assert c.load().head_sha == HEAD


# --- gate 7.6 fixes -----------------------------------------------------------------


@pytest.mark.parametrize(
    "content", [None, "not json", {"attempts": {"1": [""]}}, {"other": 1}]
)
def test_unusable_generated_secrets_are_none_never_empty(c, content):
    """A1: the guard then holds the result (fail closed)."""
    path = c.root / "generated-secrets.json"
    if content is None:
        path.unlink()
    else:
        path.write_text(content if isinstance(content, str) else json.dumps(content))
    assert c.load().secrets is None


def test_the_prose_is_the_files_as_collected(c):
    """A2: a string later dropped or filtered is still scanned."""
    c.stop("time_limit", "time")
    c.case("E1", test_refs=["T9"])
    report = c.load()
    assert report.cases[0].case["test_refs"] == []
    assert report.prose()["e2e.json/cases/0/test_refs/0"] == "T9"
    question = report.prose()["findings.json/questions/0/question"]
    assert question.startswith("Line 42 reads")


def test_a_module_failure_not_attributed_keeps_the_check_unresolved(c):
    """A3: two failed methods, the case selects only one."""
    c.only_module()
    failure = "AssertionError: amount <n> refused"
    c.tests(
        [
            invocation(),
            method(name="test_amount", outcome="fail", failure=failure),
            method(name="test_minimum", outcome="fail", failure=failure),
            invocation("T2", profile="base"),
            method("T2", "test_amount", "fail", failure=failure),
        ]
    )
    c.case(
        "E1",
        outcome="fail",
        issue="wrong_result",
        caused_by_pr="no",
        test_refs=["T1/TestCheckout.test_amount"],
    )
    c.drop_case("E2")
    report = c.load()
    assert report.cases[0].cause == "no"
    assert module_states(report) == {"website_compassion": "unresolved"}
    c.case("E1", test_refs=["T1/TestCheckout"])
    c.tests(
        c.lines("a1/tests.jsonl")
        + [method("T2", "test_minimum", "fail", failure=failure)]
    )
    assert module_states(c.load()) == {"website_compassion": "met"}


def test_a_failure_of_unknown_cause_beside_a_pass_keeps_the_check_unresolved(c):
    """O2: R1 answered by a pass and by a failure of unknown cause."""
    complete_verdict(c)

    def second(e2e):
        e2e["cases"].append(
            dict(
                e2e["cases"][1],
                id="E3",
                database="scratch",
                outcome="fail",
                issue="wrong_result",
                caused_by_pr="unknown",
                reached={"database": "scratch", "website": "CH"},
            )
        )

    c.edit("e2e.json", second)
    decision = decide(c.load())
    assert decision.verdict is None
    assert Reason.E2E_REQUIRED_CHECK_UNRESOLVED in reasons(decision)


def test_an_unfinished_review_without_a_must_fix_has_no_verdict(c):
    """A4, O3 (ADR 0011, D7): a case failing because of the PR does not
    request changes in an unfinished review."""
    c.no_must_fix()
    c.only_module()
    c.stop("time_limit", "time")
    report = c.load()
    assert report.cases[1].outcome == "fail"
    assert report.cases[1].case["caused_by_pr"] == "yes"
    decision = decide(report)
    assert decision.verdict is None
    assert Reason.UNFINISHED in reasons(decision)


def test_two_unknown_steps_never_match_the_base(c):
    """A5."""
    browser_failure(
        c,
        {
            "outcome": "fail",
            "issue": "wrong_result",
            "failed_step": None,
            "test_refs": [],
        },
    )
    c.case("E2", failed_step=None)
    assert c.load().cases[1].cause == "unknown"


def test_an_unreadable_env_json_withholds_the_verdict(c):
    """A6: no clean verdict without the module inventory."""
    complete_verdict(c)
    (c.root / "env" / "env.json").write_text("{")
    report = c.load()
    assert not report.modules_known and report.modules == ()
    decision = decide(report)
    assert decision.verdict is None
    assert Reason.MODULES_UNKNOWN in reasons(decision)


def test_a_malformed_required_check_in_the_notes_is_refused(c):
    """A7: no KeyError, an invalid result."""
    c.edit("notes.json", lambda n: n["required_checks"][0].pop("id"))
    refused = c.load()
    assert isinstance(refused, reports.Refused)
    assert refused.outcome == "invalid_findings"


def without_e2e(c, reason):
    """Story 7.2 gate A2: the minimal env.json and env-status.json of a
    review whose E2E could not run."""
    env = json.loads((c.root / "env" / "env.json").read_text())
    minimal = {
        "schema_version": 1,
        "review_id": env["review_id"],
        "attempt": 1,
        "replay": False,
        "e2e": reason,
        "changed_modules": {
            name: {**entry, "present_in": [], "installed_on_anon": False}
            for name, entry in env["changed_modules"].items()
        }
        | {
            "other_module": {
                "repo": "compassion-website",
                "present_in": [],
                "installed_on_anon": False,
            }
        },
        "companions": [],
    }
    (c.root / "env" / "env.json").write_text(json.dumps(minimal))

    def status(data):
        data["e2e"] = reason
        data["merge"] = "conflict" if reason == "merge_conflict" else "ok"
        data["databases"] = {
            name: {"state": "unavailable", "reason": None}
            for name in ("anon", "scratch")
        }

    c.edit("env-status.json", status)


def test_with_e2e_disabled_the_verdict_comes_from_the_findings(c):
    complete_verdict(c)
    without_e2e(c, "disabled")
    report = c.load()
    assert report.modules_known and report.modules == ()
    assert not [check for check in report.checks() if not check.declared]
    assert decide(report).verdict == Verdict.NO_BLOCKING_ISSUES
    from columba.controller.render import live_e2e_section

    text = "\n".join(live_e2e_section(report))
    assert "turned off in Columba's configuration" in text


def test_a_missing_stack_keeps_the_module_checks_and_the_verdict_back(c, tmp_path):
    """Milestone 2 (V2, Astra A3): a missing or half-synced stack is
    Columba's problem: the known module checks stay (unmet), the review
    says the stack is missing, never that no Odoo module changed, and
    "No blocking issues" is withheld; a must fix still requests changes."""
    complete_verdict(c)
    without_e2e(c, "no_stack")
    report = c.load()
    states = module_states(report)
    assert set(states) == {"other_module", "website_compassion"}
    assert states["other_module"] == "missing"
    decision = decide(report)
    assert decision.verdict is None
    assert Reason.E2E_NO_STACK in reasons(decision)
    from columba.controller.render import NO_STACK_TEXT, live_e2e_section

    text = "\n".join(live_e2e_section(report))
    assert NO_STACK_TEXT in text and "touches no Odoo module" not in text
    blocking = Collected(tmp_path / "b")
    without_e2e(blocking, "no_stack")
    assert decide(blocking.load()).verdict == Verdict.CHANGES_REQUESTED


def test_a_merge_conflict_withholds_no_blocking_issues_but_not_a_must_fix(c, tmp_path):
    complete_verdict(c)
    without_e2e(c, "merge_conflict")
    decision = decide(c.load())
    assert decision.verdict is None
    assert reasons(decision) == (Reason.E2E_MERGE_CONFLICT,)
    blocking = Collected(tmp_path / "b")
    without_e2e(blocking, "merge_conflict")
    assert decide(blocking.load()).verdict == Verdict.CHANGES_REQUESTED


def test_a_conflict_in_job_json_withholds_the_verdict_without_env_status(c):
    """Story 8.1 D4: an interrupted review has no env-status.json."""
    complete_verdict(c)
    job = {
        "base_ref": "18.0",
        "base_sha": "b" * 40,
        "merge_conflict": {"paths": ["a.py"], "count": 1},
    }
    (c.root / "job.json").write_text(json.dumps(job))
    assert Reason.E2E_MERGE_CONFLICT in reasons(decide(c.load()))


def test_a_schema_invalid_file_at_a_stop_is_refused_not_a_crash(tmp_path):
    """Story 7.5 (7.6 follow-up): _drop_dangling never sees a broken file."""
    import json as _json

    from columba import session
    from columba.controller import report as reports

    collected = tmp_path / "collected"
    collected.mkdir()
    samples = Path("columba/schemas")
    notes = _json.loads((samples / "notes-sample.json").read_text())
    (collected / session.NOTES).write_text(_json.dumps(notes))
    (collected / session.E2E).write_text(
        _json.dumps({"schema_version": 1, "head_sha": notes["head_sha"], "cases": [{}]})
    )
    (collected / "stop.json").write_text(
        _json.dumps(
            {
                "schema_version": 1,
                "stop": "budget",
                "wrap_up": "final_due",
                "minutes": 120,
            }
        )
    )
    loaded = reports.load(collected, None)
    assert isinstance(loaded, reports.Refused)
    assert any(p.startswith("e2e.json") for p in loaded.problems)


def test_the_orchestrator_is_told_a_case_cites_only_its_own_state():
    """Milestone 2 recheck: the prompt matches V1's rule."""
    prompt = orchestrator_instructions()
    text = " ".join(prompt.split())
    assert "name only invocations run on the case's own database" in text
    assert "never as a reference of the PR's case" in text


def test_one_findings_failure_never_combines_with_anothers_severity(c):
    """Astra gate, finding 1: a Suggestion cites the only failure the PR
    causes, a separate Should fix is read in the code, and R3 has no
    result: no verdict. Cited by the Should fix instead, the failure gives
    "Fixes recommended" despite R3."""
    complete_verdict(c)
    c.case("E2", outcome="fail", issue="wrong_result", caused_by_pr="yes")
    c.edit(
        "findings.json",
        lambda f: f["findings"][0].update(
            verified={"state": "reproduced", "how": "browser", "cases": ["E2"]}
        ),
    )
    should_fix(c)
    c.edit(
        "notes.json",
        lambda n: n["required_checks"].append(
            {
                "id": "R3",
                "modules": ["website_compassion"],
                "kind": "browser",
                "what": "The receipt.",
            }
        ),
    )
    decision = decide(c.load())
    assert decision.verdict is None
    assert Reason.E2E_REQUIRED_CHECK_MISSING in reasons(decision)

    def cite_from_the_should_fix(findings):
        findings["findings"][0]["verified"] = {
            "state": "read",
            "how": None,
            "cases": [],
        }
        findings["findings"][-1]["verified"] = {
            "state": "reproduced",
            "how": "browser",
            "cases": ["E2"],
        }

    c.edit("findings.json", cite_from_the_should_fix)
    assert decide(c.load()).verdict == Verdict.FIXES_RECOMMENDED
