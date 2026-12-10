"""E7 contracts C7 and C8: the live session's result files, their samples
and the checkpoint's coherence rules (docs/stories/README.md, "E7")."""

import json
from importlib.resources import files

import pytest

from columba import contexts, session
from columba.schemas import (
    SchemaError,
    checkpoint_kind,
    checkpoint_problems,
    error_paths,
    invocation_ids,
    read_jsonl,
    validate,
    validate_e2e,
    validate_env,
    validate_env_setup,
    validate_findings,
    validate_notes,
)

SCHEMAS = files("columba.schemas")


def load(name):
    return json.loads(SCHEMAS.joinpath(name).read_text())


def raw(name):
    return SCHEMAS.joinpath(name).read_bytes()


def static_set():
    files = coherent_set()
    files["findings.json"]["findings"][0]["verified"] = {
        "state": "read",
        "how": None,
        "cases": [],
    }
    return {k: files[k] for k in ("notes.json", "findings.json")}


def coherent_set():
    return {
        "notes.json": load("notes-sample.json"),
        "findings.json": load("findings-v6-sample.json"),
        "e2e.json": load("e2e-sample.json"),
    }


def invocations():
    records, problems = read_jsonl("tests.jsonl", raw("test-records-sample.jsonl"))
    assert problems == []
    return invocation_ids(records)


# --- samples ------------------------------------------------------------------


def test_every_json_sample_is_valid():
    validate_findings(load("findings-v6-sample.json"))
    validate_notes(load("notes-sample.json"))
    validate_e2e(load("e2e-sample.json"))
    validate_env(load("env-sample.json"))
    validate_env_setup(load("env-setup-sample.json"))
    validate(
        "checkpoint",
        {
            "seq": 3,
            "attempt": 1,
            "taken_at": "2026-12-07T10:05:00.000+00:00",
            "kind": "full",
            "files": ["notes.json", "findings.json", "e2e.json"],
        },
    )


@pytest.mark.parametrize(
    "name, sample",
    [
        ("tests.jsonl", "test-records-sample.jsonl"),
        ("db-history.jsonl", "db-history-sample.jsonl"),
        ("required.jsonl", "required-sample.jsonl"),
    ],
)
def test_every_jsonl_sample_is_valid(name, sample):
    records, problems = read_jsonl(name, raw(sample))
    assert problems == [] and records


def test_the_samples_form_a_coherent_full_checkpoint():
    files = coherent_set()
    assert checkpoint_kind(files) == "full"
    assert checkpoint_problems(files, invocations=invocations()) == []


# --- findings version 6 ------------------------------------------------------------


def test_findings_6_requires_verified_and_older_versions_refuse_it():
    data = load("findings-v6-sample.json")
    del data["findings"][0]["verified"]
    with pytest.raises(SchemaError, match="findings/0"):
        validate_findings(data)
    old = load("findings-sample.json")
    validate_findings(old)  # version 5 is still read
    old["findings"][0]["verified"] = {"state": "read", "how": None, "cases": []}
    with pytest.raises(SchemaError, match="findings/0"):
        validate_findings(old)


@pytest.mark.parametrize(
    "verified",
    [
        {"state": "reproduced", "how": None, "cases": ["E1"]},
        {"state": "read", "how": "test", "cases": []},
        {"state": "reproduced", "how": "test", "cases": ["T1"]},
        {"state": "reproduced", "how": "test", "cases": [], "evidence": "x"},
    ],
)
def test_findings_6_verified_is_checked(verified):
    data = load("findings-v6-sample.json")
    data["findings"][0]["verified"] = verified
    with pytest.raises(SchemaError, match="findings/0/verified"):
        validate_findings(data)


def test_findings_6_may_carry_impact():
    data = load("findings-v6-sample.json")
    assert "impact" in data
    validate_findings(data)


# --- e2e.json, notes.json, records ---------------------------------------------------


@pytest.mark.parametrize(
    "change, where",
    [
        (lambda c: c.pop("reached"), "cases/1"),
        (lambda c: c.update(kind="shell"), "cases/1"),  # reached only on browser
        (lambda c: c.update(database="demo"), "cases/1/database"),
        (lambda c: c.update(code="head"), "cases/1/code"),
        (lambda c: c.update(context="nordic"), "cases/1/context"),
        (lambda c: c.update(required_check="X1"), "cases/1/required_check"),
        (lambda c: c.update(test_refs=["T1;rm"]), "cases/1/test_refs/0"),
        (lambda c: c.update(outcome="pass"), "cases/1/issue"),  # issue only on fail
        (lambda c: c.update(evidence="log"), "cases/1"),
    ],
)
def test_e2e_cases_are_checked(change, where):
    data = load("e2e-sample.json")
    change(data["cases"][1])
    with pytest.raises(SchemaError, match=where):
        validate_e2e(data)


def test_a_test_case_that_ran_names_an_invocation_and_a_blocked_one_need_not():
    data = load("e2e-sample.json")
    data["cases"][0]["test_refs"] = []
    with pytest.raises(SchemaError, match="cases/0/test_refs"):
        validate_e2e(data)
    data["cases"][0]["outcome"] = "blocked"
    validate_e2e(data)


def test_e2e_accepts_the_cross_site_contexts_and_qualified_refs():
    data = load("e2e-sample.json")
    for context in contexts.LIVE_CONTEXTS:
        data["cases"][1]["context"] = context
        validate_e2e(data)
    for ref in ("a1:T3", "T12/TestPay", "a2:T3/TestPay.test_blik"):
        data["cases"][0]["test_refs"] = [ref]
        validate_e2e(data)
        assert session.TEST_REF.fullmatch(ref)


def test_notes_required_checks_are_checked():
    data = load("notes-sample.json")
    data["required_checks"][0]["kind"] = "tour"
    with pytest.raises(SchemaError, match="required_checks/0/kind"):
        validate_notes(data)
    data = load("notes-sample.json")
    data["investigated"][0]["progress"] = "almost"
    with pytest.raises(SchemaError, match="investigated/0/progress"):
        validate_notes(data)


def test_a_class_setup_error_has_no_method_and_is_an_error():
    line = {
        "record": "method",
        "invocation": "T1",
        "module": "website_compassion",
        "class": "TestCheckout",
        "method": None,
        "phase": "post_install",
        "outcome": "error",
        "duration_s": None,
    }
    assert error_paths("test-record", line) == []
    assert error_paths("test-record", {**line, "outcome": "fail"}) != []


def test_read_jsonl_reports_lines_by_number_and_path_only():
    good = raw("test-records-sample.jsonl").splitlines()[0]
    bad = json.dumps({"record": "invocation", "id": "secret-value"}).encode()
    records, problems = read_jsonl("tests.jsonl", b"\n".join([good, b"{", bad]))
    assert len(records) == 1
    assert problems[0] == "line 2: not JSON"
    assert problems[1].startswith("line 3: ")
    assert "secret-value" not in " ".join(problems)


def test_invocation_ids_qualify_a_carried_attempt():
    records, _ = read_jsonl("tests.jsonl", raw("test-records-sample.jsonl"))
    assert invocation_ids(records) == {"T1"}
    assert invocation_ids(records, attempt=1) == {"a1:T1"}


def test_env_json_holds_no_password_field():
    def names(node):
        if isinstance(node, dict):
            for key, value in node.items():
                if key == "properties":
                    yield from value
                yield from names(value)
        elif isinstance(node, list):
            for value in node:
                yield from names(value)

    found = set(names(load("env.schema.json")))
    assert "databases" in found
    assert not [n for n in found if "password" in n or "secret" in n]


# --- checkpoint coherence (C8) -------------------------------------------------------


def test_kinds_of_checkpoint():
    files = coherent_set()
    assert checkpoint_kind({"notes.json": files["notes.json"]}) == "notes"
    static = static_set()
    assert checkpoint_kind(static) == "static"
    assert checkpoint_problems(static, invocations=set()) == []


def test_a_set_must_grow_in_order():
    files = coherent_set()
    assert checkpoint_problems({}, invocations=set()) == [
        "notes.json: missing (written first)"
    ]
    no_findings = {k: files[k] for k in ("notes.json", "e2e.json")}
    assert checkpoint_problems(no_findings, invocations=set())


def test_a_broken_file_is_not_coherent():
    files = coherent_set()
    files["e2e.json"]["cases"][0]["outcome"] = "maybe"
    problems = checkpoint_problems(files, invocations=invocations())
    assert problems == ["e2e.json: cases/0/outcome"]


def test_findings_of_a_live_checkpoint_are_version_6():
    files = coherent_set()
    files["findings.json"] = load("findings-sample.json")
    for item in files["findings.json"]["findings"]:
        item.pop("verified", None)
    problems = checkpoint_problems(files, invocations=invocations())
    assert "findings.json/schema_version: must be 6" in problems


@pytest.mark.parametrize(
    "change, problem",
    [
        (
            lambda f: f["findings.json"]["findings"][0]["verified"].update(
                cases=["E9"]
            ),
            "findings.json/findings/0/verified/cases",
        ),
        (
            lambda f: f["e2e.json"]["cases"][1].update(finding="Renamed"),
            "e2e.json/cases/1/finding",
        ),
        (
            lambda f: f["e2e.json"]["cases"][0].update(test_refs=["T7"]),
            "e2e.json/cases/0/test_refs",
        ),
        (
            lambda f: f["e2e.json"]["cases"][0].update(test_refs=["a1:T1"]),
            "e2e.json/cases/0/test_refs",
        ),
        (
            lambda f: f["e2e.json"]["cases"][0].update(required_check="R9"),
            "e2e.json/cases/0/required_check",
        ),
        (
            lambda f: f["e2e.json"]["cases"][1].update(id="E1"),
            "e2e.json/cases: ids must be unique",
        ),
        (
            lambda f: f["e2e.json"].update(head_sha="f" * 40),
            "head_sha",
        ),
    ],
)
def test_a_dangling_reference_is_not_coherent(change, problem):
    files = coherent_set()
    change(files)
    problems = checkpoint_problems(files, invocations=invocations())
    assert any(p.startswith(problem) for p in problems), problems


def test_a_check_dropped_from_notes_still_resolves_from_required_jsonl():
    files = coherent_set()
    files["notes.json"]["required_checks"] = files["notes.json"]["required_checks"][1:]
    assert checkpoint_problems(files, invocations=invocations())
    assert (
        checkpoint_problems(files, invocations=invocations(), declared={"R1", "R2"})
        == []
    )


def test_carried_invocations_resolve_when_qualified():
    files = coherent_set()
    files["e2e.json"]["cases"][0]["test_refs"] = ["a1:T1/TestCheckout.test_amount"]
    records, _ = read_jsonl("tests.jsonl", raw("test-records-sample.jsonl"))
    assert (
        checkpoint_problems(files, invocations=invocation_ids(records, attempt=1)) == []
    )


def test_the_static_checkpoint_declares_a_check_when_modules_change():
    static = static_set()
    static["notes.json"].pop("required_checks")
    assert checkpoint_problems(static, invocations=set()) == []
    assert checkpoint_problems(static, invocations=set(), changes_modules=True)
    notes_only = {"notes.json": static["notes.json"]}
    assert (
        checkpoint_problems(notes_only, invocations=set(), changes_modules=True) == []
    )


# --- milestone 1 fixes ------------------------------------------------------------


def test_env_status_and_stop_samples_are_valid():
    from columba.schemas import validate_env_status, validate_stop

    validate_env_status(load("env-status-sample.json"))
    validate_stop(load("stop-sample.json"))
    with pytest.raises(SchemaError, match="stop"):
        validate_stop(
            {"schema_version": 1, "stop": None, "wrap_up": "time", "minutes": 60}
        )
    status = load("env-status-sample.json")
    status["copy_state"]["website_compassion"] = "behind"  # env.json's object form only
    with pytest.raises(SchemaError, match="copy_state"):
        validate_env_status(status)


def test_a_later_checkpoint_may_omit_a_check_required_jsonl_keeps():
    static = static_set()
    static["notes.json"].pop("required_checks")
    assert (
        checkpoint_problems(
            static, invocations=set(), declared={"R1"}, changes_modules=True
        )
        == []
    )


def test_declared_checks_join_required_jsonl_and_the_last_notes():
    from columba.schemas import declared_checks

    records, _ = read_jsonl("required.jsonl", raw("required-sample.jsonl"))
    notes = load("notes-sample.json")
    notes["required_checks"].append(
        {"id": "R3", "modules": ["website_compassion"], "kind": "shell", "what": "x"}
    )
    assert set(declared_checks(records, notes)) == {"R1", "R2", "R3"}
    assert set(declared_checks(records, {"required_checks": []})) == {"R1", "R2"}


def test_a_failed_method_carries_its_failure_id_and_a_passed_one_none():
    line = {
        "record": "method",
        "invocation": "T1",
        "module": "website_compassion",
        "class": "TestCheckout",
        "method": "test_amount",
        "phase": "post_install",
        "outcome": "fail",
        "duration_s": 0.3,
        "failure": "AssertionError: <n> != <n>",
    }
    assert error_paths("test-record", line) == []
    assert error_paths("test-record", {**line, "outcome": "pass"}) != []


def test_a_case_may_carry_its_base_run():
    data = load("e2e-sample.json")
    case = data["cases"][1]
    case["failed_step"] = 3
    case["base"] = {
        "outcome": "fail",
        "issue": "wrong_result",
        "failed_step": 3,
        "test_refs": [],
    }
    validate_e2e(data)
    case["base"]["outcome"] = "maybe"
    with pytest.raises(SchemaError, match="cases/1/base/outcome"):
        validate_e2e(data)


def test_human_needed_kind_is_optional_and_closed():
    """Decisions Log 2026-12-09: `kind` places an item in the review."""
    data = load("findings-v6-sample.json")
    del data["human_needed"][0]["kind"]
    validate_findings(data)  # written before `kind`: still read
    data["human_needed"][0]["kind"] = "environment"
    validate_findings(data)
    data["human_needed"][0]["kind"] = "other"
    with pytest.raises(SchemaError, match="human_needed/0"):
        validate_findings(data)


def test_not_tested_and_left_may_name_the_check_they_leave_open():
    """Decisions Log 2026-12-10: an entry linked to an open required check
    is shown with it as one item."""
    e2e = load("e2e-sample.json")
    validate_e2e(e2e)  # written before the link: still read
    e2e["not_tested"][0]["required_check"] = "R1"
    validate_e2e(e2e)
    notes = load("notes-sample.json")
    notes["left"][0]["required_check"] = "R2"
    validate_notes(notes)
    e2e["not_tested"][0]["required_check"] = "E1"
    with pytest.raises(SchemaError, match="not_tested/0"):
        validate_e2e(e2e)
    notes["left"][0]["required_check"] = "R"
    with pytest.raises(SchemaError, match="left/0"):
        validate_notes(notes)
