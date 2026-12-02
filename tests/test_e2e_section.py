"""Story 2.6: the E2E results check (D1), the verdict (D2) and the section (D3)."""

from __future__ import annotations

import copy
import json
import logging
from importlib import resources

import pytest

from columba.controller import e2e
from columba.controller.diff import Diff
from columba.controller.render import (
    E2E_REASONS,
    Decision,
    Reason,
    Status,
    Verdict,
    decide,
    duration_text,
    render_review,
    started_body,
)
from tests.test_render import SHA, finding, result


def sample(name):
    text = resources.files("columba.schemas").joinpath(f"{name}-sample.json")
    return json.loads(text.read_text())


def plan():
    data = sample("e2e-plan")
    data["head_sha"] = SHA
    return data


def cases(*overrides, setup=None):
    data = sample("cases")
    data["head_sha"] = SHA
    if setup:
        data["setup"].update(setup)
    for index, fields in overrides:
        data["cases"][index].update(fields)
    return data


EXPECTED = {
    "upgrade": ["website_crm_request"],
    "install": [],
    "tours": {"T1": {"test_contact_us": "expected"}},
}
STATUS = {
    "enabled": True,
    "dataset": "anonymized",
    "blocked": None,
    "not_applicable": None,
    "template_age_days": 3.2,
}


def frozen(tmp_path, *, status=STATUS, plan_data=None, expected=EXPECTED, found=None):
    """A frozen directory as 2.3 leaves it; None leaves a file out."""
    directory = tmp_path / "frozen"
    directory.mkdir(exist_ok=True)
    files = {
        "e2e.json": status,
        "e2e-plan.json": plan() if plan_data is None else plan_data,
        "expected.json": expected,
        "cases.json": cases() if found is None else found,
    }
    for name, data in files.items():
        path = directory / name
        if data is ...:
            path.unlink(missing_ok=True)
        else:
            path.write_text(json.dumps(data))
    return directory


def load(tmp_path, **kw):
    return e2e.load(frozen(tmp_path, **kw), SHA)


def section(checked, findings=None):
    body = render_review(findings or result(), Diff({}, ""), e2e=checked)["body"]
    start = body.find("### End-to-end tests")
    return body[start:].split("\n\n<!--")[0] if start >= 0 else None


# --- D1: the check --------------------------------------------------------------------


def test_the_samples_check_and_names_come_from_the_trusted_inputs(tmp_path):
    checked = load(tmp_path)
    assert checked.ran and checked.blocked is None
    assert [(c.plan_id, c.name, c.outcome) for c in checked.cases] == [
        ("T1", "/my_compassion:TestContactUs.test_contact_us", "pass"),
        ("B1", "A visitor cannot choose who handles a contact request", "fail"),
    ]
    browser = checked.cases[1]
    assert (
        browser.step_text
        == "check the new request's responsible user in the back office"
    )
    assert browser.issue == "access"


@pytest.mark.parametrize(
    ("change", "problem"),
    [
        (
            lambda c: c["cases"].append({**c["cases"][1], "id": "B7", "plan_id": "B7"}),
            "cases/2/id: not an expected or planned case",
        ),
        (
            lambda c: c["cases"].append(copy.deepcopy(c["cases"][0])),
            "cases/2/id: duplicate",
        ),
        (
            lambda c: c["cases"][0].update(id="T1.test_other"),
            "cases/0/id: not an expected",
        ),
        (lambda c: c.update(head_sha="b" * 40), "head_sha: not the reviewed head"),
        (lambda c: c.update(dataset="fixture"), "dataset: not the template's"),
        (lambda c: c["cases"][1].update(failed_step=4), "cases/1/failed_step: beyond"),
        (
            lambda c: c["cases"][1].update(layer="tour"),
            "cases/1/layer: not the planned layer",
        ),
        (lambda c: c["cases"][0].update(plan_id="T2"), "cases/0/plan_id"),
        (
            lambda c: c["cases"][0].update(outcome="secret@example.com"),
            "cases/0/outcome: does not match the schema",
        ),
    ],
)
def test_invalid_cases_block_with_field_paths_never_values(
    tmp_path, caplog, change, problem
):
    data = cases()
    change(data)
    with caplog.at_level(logging.WARNING):
        checked = load(tmp_path, found=data)
    assert checked.blocked == "results_invalid" and not checked.cases
    assert problem in caplog.text
    assert "secret@example.com" not in caplog.text
    assert decide(result(), (), checked) == Decision(None, Reason.E2E_RESULTS_INVALID)


def test_an_expected_case_absent_from_cases_is_missing(tmp_path):
    data = cases()
    del data["cases"][0]
    checked = load(tmp_path, found=data)
    assert checked.cases[0].outcome == "missing"
    assert checked.incomplete() == e2e.CASES_INCOMPLETE


def test_a_bad_inventory_or_no_cases_file_refuses_the_results(tmp_path):
    assert load(tmp_path, expected={"upgrade": "x"}).blocked == "results_invalid"
    bad_tour = {**EXPECTED, "tours": {"T9": {}}}
    assert load(tmp_path, expected=bad_tour).blocked == "results_invalid"
    assert load(tmp_path, found=...).blocked == "results_invalid"


def test_no_status_file_is_an_e1_review_and_disabled_says_so(tmp_path):
    assert not load(tmp_path, status=...).enabled
    assert not load(tmp_path, status={"enabled": False}).enabled
    assert load(tmp_path, status={"enabled": "yes"}).blocked == "results_invalid"


def test_an_invalid_plan_blocks(tmp_path):
    bad = plan()
    bad["head_sha"] = "b" * 40
    checked = load(tmp_path, plan_data=bad)
    assert checked.blocked == "plan_invalid" and not checked.not_tested


# --- D2: the verdict ------------------------------------------------------------------


def checked_with(tmp_path, *overrides, **kw):
    return load(tmp_path, found=cases(*overrides, **kw))


ALL_PASS = ((1, {"outcome": "pass", "failed_step": None, "issue": None}),)


@pytest.mark.parametrize(
    ("findings", "overrides", "setup", "expected"),
    [
        (result(), ALL_PASS, None, Decision(Verdict.NO_BLOCKING_ISSUES)),
        (result(finding()), ALL_PASS, None, Decision(Verdict.CHANGES_REQUESTED)),
        (result(), (), None, Decision(Verdict.CHANGES_REQUESTED)),  # B1 fails
        (
            result(status="partial"),
            (),
            None,
            Decision(Verdict.CHANGES_REQUESTED),  # a fail beats incomplete coverage
        ),
        (
            result(status="partial"),
            ALL_PASS,
            None,
            Decision(None, Reason.COVERAGE_INCOMPLETE),
        ),
        (
            result(),
            ((0, {"outcome": "skipped"}), *ALL_PASS),
            None,
            Decision(None, Reason.E2E_CASES_INCOMPLETE),
        ),
        (
            result(),
            ((0, {"outcome": "blocked"}), *ALL_PASS),
            None,
            Decision(None, Reason.E2E_CASES_INCOMPLETE),
        ),
        (
            result(),
            ALL_PASS,
            {"server": "failed"},
            # story 2.8 D7: the tour ran, only the browser checks did not
            Decision(None, Reason.E2E_BROWSER_SERVER_FAILED),
        ),
        (
            result(),
            ((0, {"outcome": "skipped"}), *ALL_PASS),
            {"server": "failed"},
            Decision(None, Reason.E2E_SERVER_FAILED),
        ),
        (
            result(),
            ALL_PASS,
            {"server": "error"},
            Decision(None, Reason.E2E_SERVER_ERROR),
        ),
        (
            result(),
            ALL_PASS,
            {"upgrade": "timeout"},
            Decision(None, Reason.E2E_UPGRADE_TIMEOUT),
        ),
        (
            result(),
            ALL_PASS,
            {"upgrade": "not_run"},
            Decision(None, Reason.E2E_UPGRADE_FAILED),
        ),
    ],
)
def test_verdict_table(tmp_path, findings, overrides, setup, expected):
    assert decide(findings, (), checked_with(tmp_path, *overrides, setup=setup)) == (
        expected
    )


def test_skipped_in_base_does_not_count(tmp_path):
    expected = {**EXPECTED, "tours": {"T1": {"test_contact_us": "skipped_in_base"}}}
    checked = load(
        tmp_path,
        expected=expected,
        found=cases((0, {"outcome": "skipped"}), *ALL_PASS),
    )
    assert decide(result(), (), checked) == Decision(Verdict.NO_BLOCKING_ISSUES)


@pytest.mark.parametrize("blocked", e2e.BLOCKED)
def test_each_blocked_reason_gives_no_verdict_and_says_why(tmp_path, blocked):
    checked = load(tmp_path, status={**STATUS, "blocked": blocked}, found=...)
    decision = decide(result(), (), checked)
    assert decision == Decision(None, E2E_REASONS[blocked])
    body = render_review(result(), Diff({}, ""), e2e=checked)["body"]
    reason = E2E_REASONS[blocked]
    assert body.startswith(f"**Columba review of `aaaaaaa`: No verdict: {reason}**")
    assert f"Columba could not reach a verdict: {reason}" in body
    assert f"{reason[:1].upper()}{reason[1:]}." in section(checked)
    # D4: the started comment and the check title carry the same sentence
    comment = started_body(SHA, Status.DONE, gate_ratio=0.2, reason=decision.reason)
    assert reason in comment


def test_not_applicable_does_not_block(tmp_path):
    checked = load(
        tmp_path,
        status={**STATUS, "not_applicable": "no_module_no_case"},
        found=...,
    )
    assert decide(result(), (), checked) == Decision(Verdict.NO_BLOCKING_ISSUES)
    assert "Not applicable: the change touches no Odoo module" in section(checked)


def test_e2e_disabled_is_unchanged(tmp_path):
    checked = load(tmp_path, status={"enabled": False})
    plain = render_review(result(), Diff({}, ""))
    assert render_review(result(), Diff({}, ""), e2e=checked) == plain
    assert decide(result(), (), checked) == Decision(Verdict.NO_BLOCKING_ISSUES)


def test_a_stored_decision_round_trips_and_a_bad_one_is_refused():
    decision = Decision(None, Reason.E2E_UPGRADE_FAILED)
    assert Decision.from_json(json.loads(json.dumps(decision.to_json()))) == decision
    assert Decision.from_json({"verdict": "approved", "reason": None}) is None
    assert Decision.from_json({"verdict": None, "reason": None}) is None
    assert Decision.from_json("x") is None


# --- D3: the section ------------------------------------------------------------------


def test_the_sample_section_reads_well(tmp_path):
    checked = load(tmp_path)
    body = render_review(
        result(), Diff({}, ""), e2e=checked, done_by="Done by: x · 0.68 $ · 14 min"
    )["body"]
    assert body.startswith("**Columba review of `aaaaaaa`: Changes requested**")
    assert section(checked) == (
        "### End-to-end tests\n"
        "\n"
        "On an anonymized copy of production (3 days old), with this PR's code"
        " (`aaaaaaa`); modules upgraded: `website_crm_request`.\n"
        "\n"
        "- ✓ T1 `/my_compassion:TestContactUs.test_contact_us`: passed · 41 s\n"
        "- ✗ B1 A visitor cannot choose who handles a contact request: failed at"
        " step 3, check the new request's responsible user in the back office"
        " (access problem) · 1 min 35 s\n"
        "\n"
        "Still for a human tester:\n"
        "- The Nordic instance — No Nordic database in the test environment."
    )
    assert body.index("### End-to-end tests") < body.index("Done by:")


def test_a_fixture_run_says_so_and_names_installed_modules(tmp_path):
    expected = {**EXPECTED, "install": ["new_module"]}
    found = cases(*ALL_PASS)
    found["dataset"] = "fixture"
    checked = load(
        tmp_path,
        status={**STATUS, "dataset": "fixture", "template_age_days": None},
        expected=expected,
        found=found,
    )
    assert (
        "On a fixture database (fresh install, no production data), with this PR's"
        " code (`aaaaaaa`); modules upgraded: `website_crm_request`;"
        " modules installed: `new_module`." in section(checked)
    )


def test_a_tour_fail_missing_skipped_and_class_not_found(tmp_path):
    the_plan = plan()
    the_plan["tours"].append(
        {"id": "T2", "test": "/website:TestGone", "why": "A tour that went away."}
    )
    expected = {
        **EXPECTED,
        "tours": {
            "T1": {"test_contact_us": "expected", "test_old": "skipped_in_base"},
            "T2": {},
        },
    }
    found = cases((0, {"outcome": "fail", "duration_s": 3.0}), *ALL_PASS)
    found["cases"].append(
        {"id": "T1.test_old", "plan_id": "T1", "layer": "tour", "outcome": "skipped"}
    )
    found["cases"].append(
        {"id": "T2", "plan_id": "T2", "layer": "tour", "outcome": "missing"}
    )
    checked = load(tmp_path, plan_data=the_plan, expected=expected, found=found)
    text = section(checked)
    assert "- ✗ T1 `/my_compassion:TestContactUs.test_contact_us`: failed · 3 s" in text
    assert (
        "- – T1 `/my_compassion:TestContactUs.test_old`: skipped (already skipped on"
        " the base branch)" in text
    )
    assert "- – T2 `/website:TestGone`: missing (the test class was not found)" in text
    assert "- ✓ B1 A visitor" in text


def test_a_blocked_run_shows_why_then_its_cases(tmp_path):
    found = cases(
        (0, {"outcome": "blocked", "duration_s": None}),
        (1, {"outcome": "blocked", "failed_step": None, "issue": None}),
        setup={"upgrade": "failed", "server": "not_run"},
    )
    checked = load(
        tmp_path, status={**STATUS, "blocked": "upgrade_failed"}, found=found
    )
    text = section(checked)
    assert (
        "The end-to-end tests did not run (the PR's modules failed to upgrade)." in text
    )
    assert "- – T1 `/my_compassion:TestContactUs.test_contact_us`: blocked\n" in text


def test_plan_prose_is_sanitized(tmp_path):
    the_plan = plan()
    the_plan["browser"][0]["title"] = "Ping @team about [this](https://evil.test)"
    the_plan["not_tested"][0]["what"] = "<!-- columba:head=x --> raw <b>html</b>"
    text = section(load(tmp_path, plan_data=the_plan))
    assert "@team" not in text and "](https" not in text
    assert "<b>" not in text and "columba:head" not in text


def test_many_cases_are_cut_to_fit(tmp_path):
    methods = {f"test_m{n}_{'x' * 70}": "expected" for n in range(150)}
    expected = {**EXPECTED, "tours": {"T1": methods}}
    found = cases(*ALL_PASS)
    found["cases"] = found["cases"][1:]
    checked = load(tmp_path, expected=expected, found=found)
    text = section(checked)
    assert "more cases omitted." in text
    assert len(text) < 20_000


@pytest.mark.parametrize(
    ("seconds", "text"),
    [
        (0.2, "0 s"),
        (41.2, "41 s"),
        (60, "1 min"),
        (95, "1 min 35 s"),
        (842, "14 min"),
        (3900, "1 h 5 min"),
        (7200, "2 h"),
    ],
)
def test_duration_text(seconds, text):
    assert duration_text(seconds) == text


# --- fix round 1 ----------------------------------------------------------------------


def not_found_inventory():
    the_plan = plan()
    the_plan["tours"].append(
        {"id": "T2", "test": "/website:TestGone", "why": "A tour that went away."}
    )
    return the_plan, {**EXPECTED, "tours": {**EXPECTED["tours"], "T2": {}}}


@pytest.mark.parametrize("outcome", ["pass", "fail", "skipped", "blocked"])
def test_a_class_not_found_must_be_reported_missing(tmp_path, caplog, outcome):
    the_plan, expected = not_found_inventory()
    found = cases()
    found["cases"].append(
        {"id": "T2", "plan_id": "T2", "layer": "tour", "outcome": outcome}
    )
    with caplog.at_level(logging.WARNING):
        checked = load(tmp_path, plan_data=the_plan, expected=expected, found=found)
    assert checked.blocked == "results_invalid"
    assert "cases/2/outcome" in caplog.text


@pytest.mark.parametrize(
    ("upgrade", "words"),
    [
        ("failed", "(the upgrade failed)"),
        ("timeout", "(the upgrade timed out)"),
        ("not_run", "(the upgrade did not run)"),
    ],
)
def test_modules_are_upgraded_only_when_the_upgrade_was_ok(tmp_path, upgrade, words):
    found = cases(*ALL_PASS, setup={"upgrade": upgrade})
    text = section(load(tmp_path, found=found))
    assert "modules upgraded" not in text
    assert f"modules to upgrade: `website_crm_request` {words}." in text


def test_every_no_verdict_reason_is_kept_and_shown(tmp_path):
    checked = load(tmp_path, status={**STATUS, "blocked": "template_too_old"})
    decision = decide(result(status="partial"), (), checked)
    both = (Reason.COVERAGE_INCOMPLETE, Reason.E2E_TEMPLATE_TOO_OLD)
    assert decision == Decision(None, both)
    assert Decision.from_json(json.loads(json.dumps(decision.to_json()))) == decision
    joined = "; ".join(both)
    body = render_review(result(status="partial"), Diff({}, ""), e2e=checked)["body"]
    assert body.startswith(f"**Columba review of `aaaaaaa`: No verdict: {joined}**")
    assert f"Columba could not reach a verdict: {joined}" in body
    comment = started_body(SHA, Status.DONE, gate_ratio=0.2, reason=decision.reason)
    assert joined in comment


@pytest.mark.parametrize("blocked", ["phase_b_timeout", "phase_b_interrupted"])
def test_cases_that_never_ran_are_listed_from_the_plan(tmp_path, blocked):
    checked = load(tmp_path, status={**STATUS, "blocked": blocked}, found=...)
    text = section(checked)
    assert _sentence_of(E2E_REASONS[blocked]) in text
    assert "- – T1 `/my_compassion:TestContactUs.test_contact_us`: not run\n" in text
    assert "- – B1 A visitor cannot choose who handles a contact request: not run" in (
        text
    )
    assert decide(result(), (), checked) == Decision(None, E2E_REASONS[blocked])


def _sentence_of(reason):
    return f"{reason[:1].upper()}{reason[1:]}."


def test_a_whole_float_step_is_an_integer(tmp_path):
    checked = load(tmp_path, found=cases((1, {"failed_step": 3.0})))
    browser = checked.cases[1]
    assert browser.failed_step == 3 and isinstance(browser.failed_step, int)
    assert "failed at step 3, check" in section(checked)


# --- story 2.7: the catch-up ----------------------------------------------------------


def test_the_modules_brought_up_first_are_named_when_few(tmp_path):
    expected = {**EXPECTED, "catch_up": ["hr_switzerland"], "missing_in_stack": ["x"]}
    checked = load(tmp_path, expected=expected, found=cases(*ALL_PASS))
    assert checked.caught_up == ("hr_switzerland",) and checked.catch_up == "ok"
    assert checked.missing_in_stack == ("x",)
    assert (
        "modules upgraded: `website_crm_request`; first brought up to the 18.0"
        " branch: `hr_switzerland`." in section(checked)
    )
    assert "<details>" not in section(checked)


def test_many_modules_brought_up_first_go_in_a_collapsed_list(tmp_path):
    names = [f"module_{n}" for n in range(7)]
    checked = load(
        tmp_path, expected={**EXPECTED, "catch_up": names}, found=cases(*ALL_PASS)
    )
    text = section(checked)
    assert "; first brought up to the 18.0 branch: 7 modules." in text
    assert (
        "<details><summary>Modules brought up to the 18.0 branch</summary>\n\n"
        "`module_0`, `module_1`, `module_2`, `module_3`, `module_4`, `module_5`,"
        " `module_6`\n\n</details>\n" in text
    )


def test_modules_not_installed_are_said_untested(tmp_path):
    expected = {**EXPECTED, "not_installed": ["website_event_compassion"]}
    checked = load(tmp_path, expected=expected, found=cases(*ALL_PASS))
    assert (
        "; not installed on this copy of production, not tested:"
        " `website_event_compassion`." in section(checked)
    )


def test_every_module_not_installed_is_not_applicable(tmp_path):
    expected = {
        **EXPECTED,
        "upgrade": [],
        "tours": {},
        "not_installed": ["website_event_compassion"],
    }
    checked = load(
        tmp_path,
        status={**STATUS, "not_applicable": "modules_not_installed"},
        plan_data={**plan(), "tours": [], "browser": []},
        expected=expected,
        found=...,
    )
    assert decide(result(), (), checked) == Decision(Verdict.NO_BLOCKING_ISSUES)
    assert (
        "Not applicable: the modules this PR changes are not installed on this copy"
        " of production, so not tested here: `website_event_compassion`."
        in section(checked)
    )


def test_a_failed_catch_up_is_the_environments_not_the_prs(tmp_path):
    found = cases(
        (0, {"outcome": "blocked", "duration_s": None}),
        (1, {"outcome": "blocked", "failed_step": None, "issue": None}),
        setup={"catch_up": "failed", "upgrade": "not_run", "server": "not_run"},
    )
    checked = load(
        tmp_path,
        status={**STATUS, "blocked": "catch_up_failed"},
        expected={**EXPECTED, "catch_up": ["hr_switzerland"]},
        found=found,
    )
    assert checked.incomplete() == "catch_up_failed"
    assert decide(result(), (), checked) == Decision(None, Reason.E2E_CATCH_UP_FAILED)
    text = section(checked)
    assert (
        "The test copy could not be brought up to the 18.0 branch before testing"
        " (not caused by this PR)." in text
    )
    assert "to bring up to the 18.0 branch first: `hr_switzerland`" in text
    # Without the controller's status, the setup still says so.
    unblocked = load(
        tmp_path, expected={**EXPECTED, "catch_up": ["hr_switzerland"]}, found=found
    )
    assert unblocked.incomplete() == "catch_up_failed"


@pytest.mark.parametrize("step", [None, "not_run"])
def test_a_planned_catch_up_not_reported_ok_is_incomplete(tmp_path, step):
    # An image older than 2.7 skips the catch-up without a word.
    found = cases(*ALL_PASS)
    found["setup"].pop("catch_up")
    if step:
        found["setup"]["catch_up"] = step
    checked = load(
        tmp_path, expected={**EXPECTED, "catch_up": ["hr_switzerland"]}, found=found
    )
    assert checked.ran and checked.incomplete() == "catch_up_failed"
    # An older inventory without the list stays as it was.
    assert load(tmp_path, found=found).incomplete() is None


@pytest.mark.parametrize(("catch_up", "valid"), [("failed", True), ("ok", False)])
def test_a_class_not_found_is_blocked_only_after_a_failed_catch_up(
    tmp_path, catch_up, valid
):
    the_plan = plan()
    the_plan["tours"].append({"id": "T2", "test": "/website:TestGone", "why": "y"})
    found = cases(*ALL_PASS, setup={"catch_up": catch_up})
    found["cases"].append(
        {"id": "T2", "plan_id": "T2", "layer": "tour", "outcome": "blocked"}
    )
    expected = {**EXPECTED, "tours": {**EXPECTED["tours"], "T2": {}}}
    checked = load(tmp_path, plan_data=the_plan, expected=expected, found=found)
    assert (checked.blocked != "results_invalid") is valid


@pytest.mark.parametrize("key", ["catch_up", "not_installed", "missing_in_stack"])
def test_a_bad_catch_up_list_refuses_the_inventory(tmp_path, key):
    checked = load(tmp_path, expected={**EXPECTED, key: ["Bad Name"]})
    assert checked.blocked == "results_invalid"


# --- story 2.8: the merge, a server that answers errors ------------------------------

BASE_SHA = "b" * 40
MERGED = {**STATUS, "base_ref": "18.0", "base_sha": BASE_SHA}


def test_the_data_line_says_the_pr_was_merged_into_its_base(tmp_path):
    checked = load(tmp_path, status=MERGED)
    assert (checked.base_ref, checked.base_sha) == ("18.0", BASE_SHA)
    assert (
        "On an anonymized copy of production (3 days old), with this PR's code"
        " (`aaaaaaa`) merged into `18.0` at `bbbbbbb`; modules upgraded:"
        " `website_crm_request`." in section(checked)
    )


@pytest.mark.parametrize(
    "change",
    [
        {"base_ref": "18.0"},  # one without the other
        {"base_sha": BASE_SHA},
        {"base_ref": "18.0 `x`", "base_sha": BASE_SHA},
        {"base_ref": "18.0", "base_sha": "B" * 40},
        {"base_ref": 18, "base_sha": BASE_SHA},
    ],
)
def test_a_bad_base_in_the_status_refuses_it(tmp_path, change):
    assert load(tmp_path, status={**STATUS, **change}).blocked == "results_invalid"


def test_a_pr_that_does_not_merge_cleanly_gets_no_e2e_and_no_verdict_change(
    tmp_path,
):
    status = {**MERGED, "not_applicable": "merge_conflict"}
    checked = load(tmp_path, status=status, plan_data=..., expected=..., found=...)
    assert checked.incomplete() is None
    assert decide(result(), (), checked) == Decision(Verdict.NO_BLOCKING_ISSUES)
    assert decide(result(finding()), (), checked) == Decision(Verdict.CHANGES_REQUESTED)
    assert section(checked) == (
        "### End-to-end tests\n"
        "\n"
        "The end-to-end tests did not run (this PR does not merge cleanly into"
        " `18.0`; merge or rebase it and push)."
    )


def server_down(server, tour="pass"):
    return cases(
        (0, {"outcome": tour}),
        (1, {"outcome": "blocked", "failed_step": None, "issue": None}),
        setup={"server": server},
    )


def test_a_server_that_answers_errors_says_the_browser_checks_did_not_run(tmp_path):
    checked = load(
        tmp_path,
        status={**MERGED, "blocked": "server_error"},
        found=server_down("error"),
    )
    assert checked.server == "error" and checked.incomplete() == "server_error"
    assert decide(result(), (), checked) == Decision(None, Reason.E2E_SERVER_ERROR)
    text = section(checked)
    assert (
        "The browser checks did not run (Odoo started but answered errors on every"
        " page)." in text
    )
    assert "end-to-end tests did not run" not in text
    assert "- ✓ T1 `/my_compassion:TestContactUs.test_contact_us`: passed" in text
    assert "- – B1 A visitor cannot choose who handles a contact request: blocked" in (
        text
    )
    # Only the enum: the started comment says the same, nothing from the log.
    decision = decide(result(), (), checked)
    comment = started_body(SHA, Status.DONE, gate_ratio=0.2, reason=decision.reason)
    assert "answered errors on every page" in comment


def test_a_server_that_did_not_start_after_the_tours_keeps_their_results(tmp_path):
    checked = load(
        tmp_path,
        status={**MERGED, "blocked": "server_failed"},
        found=server_down("failed", tour="fail"),
    )
    text = section(checked)
    assert "The browser checks did not run (the Odoo server did not start)." in text
    assert "end-to-end tests did not run" not in text
    assert "- ✗ T1 `/my_compassion:TestContactUs.test_contact_us`: failed" in text
    assert decide(result(), (), checked) == Decision(Verdict.CHANGES_REQUESTED)


def test_a_server_that_did_not_start_before_any_tour_says_nothing_ran(tmp_path):
    checked = load(
        tmp_path,
        status={**MERGED, "blocked": "server_failed"},
        found=server_down("failed", tour="blocked"),
    )
    assert (
        "The end-to-end tests did not run (the Odoo server did not start)."
        in section(checked)
    )


@pytest.mark.parametrize(
    ("step", "title"),
    [
        ("ok", "Modules brought up to the 18.0 branch"),
        ("failed", "Modules that could not be brought up to the 18.0 branch"),
        ("timeout", "Modules that could not be brought up to the 18.0 branch"),
        ("not_run", "Modules to bring up to the 18.0 branch first"),
    ],
)
def test_the_collapsed_list_title_follows_the_catch_up(tmp_path, step, title):
    names = [f"module_{n}" for n in range(7)]
    checked = load(
        tmp_path,
        expected={**EXPECTED, "catch_up": names},
        found=cases(*ALL_PASS, setup={"catch_up": step}),
    )
    assert f"<details><summary>{title}</summary>" in section(checked)


# --- story 5.4 D5: the tours that come from the PR's tests ------------------------

TOUR_FILES = {
    "file": "my_compassion/tests/test_contact_us.py",
    "js_files": ["my_compassion/static/tests/tours/contact_us.js"],
    "source": "base",
}


def tour_line(tmp_path, tour_files, tests_changed, expected_extra=None):
    expected = {**EXPECTED, "schema_version": 2, **(expected_extra or {})}
    if tour_files is not None:
        expected["tour_files"] = {"T1": tour_files}
    checked = e2e.load(frozen(tmp_path, expected=expected), SHA, tests_changed)
    (case,) = [case for case in checked.cases if case.layer == "tour"]
    line = next(line for line in section(checked).split("\n") if " T1 " in line)
    return case.pr_test, line


def changed_test(path, status="modified"):
    return {"path": path, "module": "my_compassion", "status": status}


@pytest.mark.parametrize(
    ("tour_files", "tests_changed", "mark"),
    [
        (TOUR_FILES, [], None),
        (TOUR_FILES, None, None),
        ({**TOUR_FILES, "source": "pr"}, [], "added"),
        (
            TOUR_FILES,
            [changed_test("my_compassion/static/tests/tours/contact_us.js")],
            "changed",
        ),
        (
            TOUR_FILES,
            [changed_test("my_compassion/tests/test_contact_us.py", "deleted")],
            "changed",
        ),
        (TOUR_FILES, [changed_test("my_compassion/tests/test_other.py")], None),
        (  # renamed: tour_files has the base's path
            TOUR_FILES,
            [
                {
                    **changed_test("my_compassion/static/tests/tours/contact_form.js"),
                    "previous_path": "my_compassion/static/tests/tours/contact_us.js",
                }
            ],
            "changed",
        ),
        ({"file": None, "js_files": [], "source": "stack"}, [], None),
        ("not an object", [changed_test("x")], None),
    ],
)
def test_a_tour_case_is_marked_when_it_comes_from_the_prs_tests(
    tmp_path, tour_files, tests_changed, mark
):
    pr_test, line = tour_line(tmp_path, tour_files, tests_changed)
    assert pr_test == mark
    words = {None: None, "added": "added", "changed": "changed"}[mark]
    if words is None:
        assert "by this PR" not in line
    else:
        assert line.endswith(f" · {words} by this PR")


def test_a_version_1_inventory_is_still_read_without_marks(tmp_path):
    pr_test, line = tour_line(
        tmp_path,
        None,
        [changed_test("my_compassion/static/tests/tours/contact_us.js")],
        {"schema_version": 1},
    )
    assert pr_test is None
    assert line.startswith("- ✓ T1 `/my_compassion:TestContactUs.test_contact_us`")


def test_a_bad_tour_files_key_does_not_refuse_the_results(tmp_path):
    checked = e2e.load(
        frozen(tmp_path, expected={**EXPECTED, "tour_files": ["x"]}), SHA, []
    )
    assert checked.ran and checked.blocked is None


# --- Story 5.5: company contexts ------------------------------------------------------

B1_RUNS = {"B1": {"runs": ["ch_only", "pl_only"], "dropped": {}}}
BROWSER_CASE = {
    "layer": "browser",
    "plan_id": "B1",
    "failed_step": None,
    "issue": None,
    "duration_s": 60.0,
}


def in_contexts(outcomes, statuses=None, tour_context=None):
    """cases.json version 2 with B1 run in each context of `outcomes`."""
    data = cases()
    tour = {**data["cases"][0], "context": tour_context}
    if tour_context:
        tour["id"] += f"@{tour_context}"
    runs = [
        {
            **BROWSER_CASE,
            "id": f"B1@{context}",
            "context": context,
            "outcome": outcome,
            **({"failed_step": 2, "issue": "access"} if outcome == "fail" else {}),
        }
        for context, outcome in outcomes.items()
    ]
    data["cases"] = [tour, *runs]
    data["setup"]["contexts"] = statuses or dict.fromkeys(outcomes, "ok")
    return data


def test_case_ids_are_expanded_only_from_the_inventorys_contexts(tmp_path):
    """D7: the plan asks for B1 in two contexts; expected.json decides."""
    expected = {**EXPECTED, "contexts": B1_RUNS}
    checked = load(
        tmp_path,
        expected=expected,
        found=in_contexts({"ch_only": "pass", "pl_only": "fail"}),
    )
    assert checked.ran and checked.blocked is None
    assert [(c.plan_id, c.context, c.outcome) for c in checked.cases] == [
        ("T1", None, "pass"),
        ("B1", "ch_only", "pass"),
        ("B1", "pl_only", "fail"),
    ]
    assert checked.contexts == ("ch_only", "pl_only")
    assert checked.failed


def test_a_dropped_context_expects_the_plain_id(tmp_path, caplog):
    dropped = {
        "B1": {
            "runs": [],
            "dropped": {"ch_only": "no_company_hint", "pl_only": "no_company_hint"},
        }
    }
    checked = load(tmp_path, expected={**EXPECTED, "contexts": dropped})
    assert checked.ran and [c.context for c in checked.cases] == [None, None]
    assert checked.cases[1].plan_id == "B1" and checked.contexts == ()
    with caplog.at_level(logging.WARNING):
        refused = load(
            tmp_path,
            expected={**EXPECTED, "contexts": dropped},
            found=in_contexts({"ch_only": "pass"}),
        )
    assert refused.blocked == "results_invalid"
    assert "cases/1/id: not an expected or planned case" in caplog.text


def test_tour_methods_run_once_per_tour_context(tmp_path):
    expected = {
        **EXPECTED,
        "contexts": {"T1": {"runs": ["both_pl"], "dropped": {}}},
    }
    found = in_contexts({}, tour_context="both_pl")
    found["cases"].append({**cases()["cases"][1], "context": None})
    found["setup"]["contexts"] = {"both_pl": "ok"}
    checked = load(tmp_path, expected=expected, found=found)
    assert checked.ran and checked.blocked is None
    assert [(c.plan_id, c.context) for c in checked.cases] == [
        ("T1", "both_pl"),
        ("B1", None),
    ]
    assert checked.contexts == ("both_pl",)


@pytest.mark.parametrize(
    ("change", "problem"),
    [
        (
            lambda c: c["cases"][1].update(context="pl_only"),
            "cases/1/context: not the case's run",
        ),
        (
            lambda c: c["cases"][2].update(context=None),
            "cases/2/context: not the case's run",
        ),
        (
            lambda c: c["setup"]["contexts"].update(pl_only="company_not_found"),
            "cases/2/outcome: its context was not set up",
        ),
    ],
)
def test_a_case_in_the_wrong_context_refuses_the_results(
    tmp_path, caplog, change, problem
):
    data = in_contexts({"ch_only": "pass", "pl_only": "fail"})
    change(data)
    with caplog.at_level(logging.WARNING):
        checked = load(tmp_path, expected={**EXPECTED, "contexts": B1_RUNS}, found=data)
    assert checked.blocked == "results_invalid"
    assert problem in caplog.text


@pytest.mark.parametrize(
    "contexts",
    [
        ["x"],
        {"B9": {"runs": [], "dropped": {}}},
        {"B1": {"runs": ["nordic"], "dropped": {}}},
        {"B1": {"runs": ["ch_only", "ch_only"], "dropped": {}}},
        {"B1": {"runs": [], "dropped": {"ch_only": "Zürich"}}},
        {"T1": {"runs": ["ch_only"], "dropped": {}}},
        {"B1": {"runs": []}},
    ],
)
def test_a_bad_contexts_map_is_not_an_inventory(tmp_path, contexts):
    checked = load(tmp_path, expected={**EXPECTED, "contexts": contexts})
    assert checked.blocked == "results_invalid"


def test_a_company_not_found_blocks_its_runs_and_says_why(tmp_path):
    """D3: the runner blocks the context's cases; the render says why in
    controller text."""
    found = in_contexts(
        {"ch_only": "pass", "pl_only": "blocked"},
        statuses={"ch_only": "ok", "pl_only": "company_not_found"},
    )
    checked = load(tmp_path, expected={**EXPECTED, "contexts": B1_RUNS}, found=found)
    assert checked.ran and checked.contexts == ("ch_only",)
    blocked = checked.cases[2]
    assert (blocked.context, blocked.context_status) == ("pl_only", "company_not_found")
    assert checked.incomplete() == e2e.CASES_INCOMPLETE  # FR8 unchanged
    text = section(checked)
    assert (
        "- – B1 (Poland only) A visitor cannot choose who handles a contact request:"
        " blocked (the company for this context was not found on the copy)"
    ) in text
    assert "- ✓ B1 (Switzerland only) A visitor" in text
    assert "Company contexts tested: Switzerland only. Nordic: untested" in text


def test_the_section_names_each_context_and_says_nordic_is_untested(tmp_path):
    found = in_contexts({"ch_only": "pass", "pl_only": "fail"})
    checked = load(tmp_path, expected={**EXPECTED, "contexts": B1_RUNS}, found=found)
    text = section(checked)
    lines = text.splitlines()
    data_line = next(i for i, line in enumerate(lines) if line.startswith("On an "))
    assert lines[data_line + 1] == (
        "Company contexts tested: Switzerland only; Poland only."
        " Nordic: untested (no Nordic test database)."
    )
    assert "- ✗ B1 (Poland only) A visitor cannot choose" in text
    assert "failed at step 2" in text


def test_both_company_labels_on_tours(tmp_path):
    expected = {
        **EXPECTED,
        "contexts": {"T1": {"runs": ["both_ch", "both_pl"], "dropped": {}}},
    }
    found = cases()
    tour = found["cases"][0]
    found["cases"] = [
        {**tour, "id": f"{tour['id']}@{c}", "context": c}
        for c in ("both_ch", "both_pl")
    ] + [found["cases"][1]]
    found["setup"]["contexts"] = {"both_ch": "ok", "both_pl": "ok"}
    text = section(load(tmp_path, expected=expected, found=found))
    assert "- ✓ T1 (both companies, Switzerland active) `/my_compassion:" in text
    assert "- ✓ T1 (both companies, Poland active) `/my_compassion:" in text
    assert (
        "Company contexts tested: both companies, Switzerland active;"
        " both companies, Poland active. Nordic" in text
    )


def test_a_case_without_context_renders_as_before(tmp_path):
    text = section(load(tmp_path))
    assert "Company contexts" not in text and "Nordic: untested" not in text
    assert "- ✗ B1 A visitor cannot choose" in text


def test_a_context_counts_as_tested_only_when_a_case_ran_in_it(tmp_path):
    """D6: setup ok is not enough; a pass, a fail or a browser check blocked
    at a recorded step is."""
    found = in_contexts({"ch_only": "blocked", "pl_only": "blocked"})
    found["cases"][2].update(failed_step=1)  # pl_only stopped at step 1
    checked = load(tmp_path, expected={**EXPECTED, "contexts": B1_RUNS}, found=found)
    assert checked.contexts == ("pl_only",)
    nothing = in_contexts({"ch_only": "blocked", "pl_only": "blocked"})
    checked = load(tmp_path, expected={**EXPECTED, "contexts": B1_RUNS}, found=nothing)
    assert checked.contexts == ()
    assert "Company contexts tested" not in section(checked)
