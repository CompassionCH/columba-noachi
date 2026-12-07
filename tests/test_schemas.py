import json
from importlib.resources import files

import pytest

from columba.schemas import SchemaError, validate_findings

SAMPLE = files("columba.schemas").joinpath("findings-sample.json")


def sample(*, with_impact=False):
    data = json.loads(SAMPLE.read_text())
    if not with_impact:
        data.pop("impact")
    return data


def test_sample_findings_are_valid():
    validate_findings(sample(with_impact=True))


def test_findings_of_version_1_and_group_coverage_are_valid():
    """Story 3.1: archives of version 1 still read; a coverage entry may name
    the triage areas of its group."""
    data = sample()
    validate_findings({**data, "schema_version": 1})
    group = {"area": "small modules", "areas": ["a", "b"], "status": "reviewed"}
    validate_findings({**data, "coverage": [group]})
    with pytest.raises(SchemaError, match="coverage/0/areas/0"):
        validate_findings({**data, "coverage": [{**group, "areas": [""]}]})


@pytest.mark.parametrize(
    "change, where",
    [
        (lambda d: d.update(schema_version=7), "schema_version"),
        (lambda d: d.update(head_sha="abc"), "head_sha"),
        (lambda d: d["findings"][0].update(level="blocker"), "findings/0/level"),
        (lambda d: d["findings"][0].pop("fix"), "findings/0"),
        (lambda d: d.update(verdict="approve"), "(top)"),
        (lambda d: d.update(coverage=[]), "coverage"),
    ],
)
def test_invalid_findings_are_refused(change, where):
    data = sample()
    change(data)
    with pytest.raises(SchemaError, match=where):
        validate_findings(data)


def test_questions_of_version_3_need_a_path_and_a_line():
    """Story 3.4 D3: from version 3 a question points at a file and a line;
    archives of versions 1 and 2 may still have none."""
    data = sample()
    question = data["questions"][0]
    for change in ({"path": None}, {"line": None}, {"path": ""}):
        broken = {**data, "questions": [{**question, **change}]}
        with pytest.raises(SchemaError, match="questions/0"):
            validate_findings(broken)
    for key in ("path", "line"):
        partial = {k: v for k, v in question.items() if k != key}
        with pytest.raises(SchemaError, match="questions/0"):
            validate_findings({**data, "questions": [partial]})
    # 3.3's version 4 keeps the rule
    validate_findings({**data, "schema_version": 4})
    with pytest.raises(SchemaError, match="questions/0"):
        validate_findings(
            {**data, "schema_version": 4, "questions": [{"question": "Why?"}]}
        )
    for version in (1, 2):
        old = {**data, "schema_version": version}
        validate_findings({**old, "questions": [{"question": "Why?"}]})
        validate_findings({**old, "questions": [{**question, "path": None}]})


def _delta(data, statuses):
    titles = [item["title"] for item in data["findings"]]
    return {
        **data,
        "previous": {
            "head_sha": "f" * 40,
            "findings": [
                {"title": title, "path": None, "status": status}
                for title, status in zip(titles, statuses, strict=False)
            ],
        },
        "rechecked": ["website_compassion"],
    }


def test_a_delta_review_reports_each_previous_finding_and_what_it_rechecked():
    """Story 3.3 D5: version 4 adds `previous` and `rechecked`; versions 1
    to 3 stay readable for archives."""
    data = {**sample(), "schema_version": 4}
    validate_findings(_delta(data, ["still_present", "fixed", "not_applicable"]))
    for version in (1, 2, 3):
        validate_findings({**data, "schema_version": version})
    broken = _delta(data, ["gone"])
    with pytest.raises(SchemaError, match="previous/findings/0/status"):
        validate_findings(broken)


def test_a_still_present_finding_missing_from_findings_is_invalid():
    """D5: the previous title, copied verbatim, is the match key."""
    data = _delta(sample(), ["fixed", "still_present"])
    data["previous"]["findings"][1]["title"] = "Missing translation wrapper!"
    with pytest.raises(SchemaError, match="previous/findings/1/title"):
        validate_findings(data)
    # a fixed finding needs no entry in findings
    data["previous"]["findings"][1]["status"] = "fixed"
    validate_findings(data)


def test_delta_findings_from_version_four_allow_empty_coverage():
    delta = {**_delta(sample(), []), "coverage": []}
    for version in (4, 5):
        validate_findings({**delta, "schema_version": version})
    with pytest.raises(SchemaError, match="coverage"):
        validate_findings({**delta, "schema_version": 3})
    with pytest.raises(SchemaError, match="coverage"):
        validate_findings({**sample(), "coverage": []})


def _load(name):
    return json.loads(files("columba.schemas").joinpath(name).read_text())


def test_sample_e2e_plan_and_cases_are_valid():
    from columba.schemas import validate_cases, validate_e2e_plan

    validate_e2e_plan(_load("e2e-plan-sample.json"))
    validate_cases(_load("cases-sample.json"))


@pytest.mark.parametrize(
    "change, where",
    [
        (lambda d: d["tours"][0].update(test="tours"), "tours/0/test"),
        (lambda d: d["tours"][0].update(id="X1"), "tours/0/id"),
        (lambda d: d["browser"][0].update(steps=[]), "browser/0/steps"),
        (
            lambda d: d["browser"][0].update(start_path="contactus"),
            "browser/0/start_path",
        ),
        (lambda d: d.pop("not_tested"), "(top)"),
    ],
)
def test_invalid_e2e_plans_are_refused(change, where):
    from columba.schemas import validate_e2e_plan

    data = _load("e2e-plan-sample.json")
    change(data)
    with pytest.raises(SchemaError, match=where):
        validate_e2e_plan(data)


@pytest.mark.parametrize(
    "change, where",
    [
        (lambda d: d["cases"][1].update(issue="Jane was shown"), "cases/1/issue"),
        (lambda d: d["cases"][1].update(note="free text"), "cases/1"),
        (lambda d: d["cases"][0].update(id="T1.contact"), "cases/0/id"),
        (lambda d: d.update(dataset="production"), "dataset"),
        (lambda d: d["setup"].update(upgrade="fine"), "setup/upgrade"),
    ],
)
def test_invalid_cases_are_refused(change, where):
    from columba.schemas import validate_cases

    data = _load("cases-sample.json")
    change(data)
    with pytest.raises(SchemaError, match=where):
        validate_cases(data)


def test_impact_is_optional_in_version_5_and_older_archives_still_read():
    data = sample(with_impact=True)
    impact = data.pop("impact")
    assert data["schema_version"] == 5
    validate_findings({**data, "impact": impact})
    for version in range(1, 6):
        validate_findings({**data, "schema_version": version})
    with pytest.raises(SchemaError):
        validate_findings({**data, "schema_version": 4, "impact": impact})
    for field in ("instance", "expected", "why"):
        with pytest.raises(SchemaError, match="impact/0"):
            validate_findings({**data, "impact": [{**impact[0], field: ""}]})
    with pytest.raises(SchemaError):
        validate_findings({**data, "impact": [impact[0], impact[0]]})
    validate_findings(_delta({**data, "coverage": []}, ["fixed"] * 3))


def test_plan_version_2_takes_company_contexts_and_version_1_still_reads():
    """Story 5.5 D2 (contract C1): contexts only in version 2, from the enum,
    unique; tours take only both_ch and both_pl."""
    from columba.schemas import validate_e2e_plan

    data = _load("e2e-plan-sample.json")
    assert data["schema_version"] == 2
    validate_e2e_plan(data)
    validate_e2e_plan({**data, "browser": [], "schema_version": 1})
    plain = {**data["browser"][0]}
    plain.pop("contexts")
    validate_e2e_plan({**data, "browser": [plain], "schema_version": 1})
    with pytest.raises(SchemaError, match="schema_version"):
        validate_e2e_plan({**data, "schema_version": 1})
    tour = {**data["tours"][0], "contexts": ["both_ch", "both_pl"]}
    validate_e2e_plan({**data, "tours": [tour]})
    for bad_tour in (["ch_only"], ["both_ch", "both_ch"]):
        with pytest.raises(SchemaError, match="tours/0/contexts"):
            validate_e2e_plan(
                {**data, "tours": [{**data["tours"][0], "contexts": bad_tour}]}
            )
    with pytest.raises(SchemaError, match="schema_version"):
        validate_e2e_plan(
            {**data, "browser": [plain], "tours": [tour], "schema_version": 1}
        )
    for bad in (["nordic"], ["ch_only", "ch_only"], ["Zürich"]):
        browser = [{**data["browser"][0], "contexts": bad}]
        with pytest.raises(SchemaError, match="browser/0/contexts"):
            validate_e2e_plan({**data, "browser": browser})


def _cases_in_contexts():
    data = _load("cases-sample.json")
    tour, check = data["cases"]
    data["setup"]["contexts"] = {"ch_only": "ok", "pl_only": "company_not_found"}
    data["cases"] = [
        tour,
        {**check, "id": "B1@ch_only", "context": "ch_only"},
        {**check, "id": "B1@pl_only", "context": "pl_only", "outcome": "blocked"},
    ]
    return data


def test_cases_version_2_names_each_run_context_and_version_1_still_reads():
    """Story 5.5 D3, D5 (contract C1): a case's context and id suffix, and
    setup.contexts, only in version 2."""
    from columba.schemas import validate_cases

    sample = _load("cases-sample.json")
    assert sample["schema_version"] == 2
    assert [c["context"] for c in sample["cases"]] == [None, None]
    data = _cases_in_contexts()
    validate_cases(data)
    setup = {k: v for k, v in data["setup"].items() if k != "contexts"}
    old = [{k: v for k, v in c.items() if k != "context"} for c in data["cases"][:1]]
    validate_cases({**data, "schema_version": 1, "setup": setup, "cases": old})
    for change in (
        {"setup": data["setup"]},
        {"setup": setup, "cases": data["cases"][:2]},
        {"setup": setup, "cases": [{**old[0], "id": "T1.test_contact_us@both_ch"}]},
    ):
        with pytest.raises(SchemaError, match="schema_version"):
            validate_cases({**data, "schema_version": 1, **change})
    for bad in (
        lambda d: d["cases"][1].update(id="B1@nordic"),
        lambda d: d["cases"][1].update(context="nordic"),
        lambda d: d["setup"]["contexts"].update(nordic="ok"),
        lambda d: d["setup"]["contexts"].update(ch_only="Zürich"),
    ):
        changed = _cases_in_contexts()
        bad(changed)
        with pytest.raises(SchemaError):
            validate_cases(changed)
