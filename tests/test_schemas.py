import json
from importlib.resources import files

import pytest

from columba.schemas import (
    SchemaError,
    previous_findings_problems,
    read_findings_archive,
    validate_findings,
)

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
    reviewed = _delta(data, ["still_present", "fixed", "not_applicable"])
    validate_findings({**reviewed, "findings": reviewed["findings"][:1]})
    for version in (1, 2, 3):
        validate_findings({**data, "schema_version": version})
    broken = _delta(data, ["gone"])
    with pytest.raises(SchemaError, match="previous/findings/0/status"):
        validate_findings(broken)


def test_a_still_present_finding_missing_from_findings_is_invalid():
    """D5: the previous title, copied verbatim, is the match key."""
    data = _delta(sample(), ["still_present", "still_present"])
    data["previous"]["findings"][1]["title"] = "Missing translation wrapper!"
    with pytest.raises(SchemaError, match="previous/findings/1/title"):
        validate_findings(data)
    # a fixed finding needs no entry in findings
    data["previous"]["findings"][1]["status"] = "fixed"
    validate_findings({**data, "findings": data["findings"][:1]})


def test_a_declined_finding_needs_its_reason():
    """Story 8.7 D3."""
    data = _delta(sample(), ["declined"])
    data["findings"].pop(0)
    with pytest.raises(SchemaError, match="reason"):
        validate_findings(data)
    data["previous"]["findings"][0]["reason"] = "The maintainer accepts it."
    validate_findings(data)
    data["previous"]["findings"][0]["reason"] = "x" * 301
    with pytest.raises(SchemaError, match="previous/findings/0/reason"):
        validate_findings(data)


@pytest.mark.parametrize(
    ("level", "answered", "problem"),
    [
        ("should_fix", {"T"}, None),
        ("should_fix", (), "needs an answer"),
        ("should_fix", {"Another finding"}, "needs an answer"),  # gate 8.7, 1
        ("must_fix", {"T"}, "never declined"),
    ],
)
def test_only_an_answer_declines_and_never_a_must_fix(level, answered, problem):
    """Story 8.7 D3: whatever a colleague pasted, a blocking finding is not
    cleared by it."""
    archive = {"head_sha": "f" * 40, "findings": [{"title": "T", "level": level}]}
    item = {"title": "T", "status": "declined", "reason": "SECRET"}
    previous = {"head_sha": "f" * 40, "findings": [item]}
    data = {"previous": previous, "findings": []}
    found = previous_findings_problems(data, "f" * 40, archive, answered=answered)
    if problem is None:
        assert found == []
    else:
        assert len(found) == 1 and problem in found[0] and "SECRET" not in found[0]


@pytest.mark.parametrize("status", ["declined", "fixed", "not_applicable"])
def test_a_settled_finding_is_not_also_a_finding(status, tmp_path):
    """Gate 8.7, 3: it would still weigh on the verdict. Archives written
    before the rule stay readable."""
    data = _delta(sample(), [status])
    if status == "declined":
        data["previous"]["findings"][0]["reason"] = "The maintainer accepts it."
    with pytest.raises(
        SchemaError, match="previous/findings/0/status: .*also in findings"
    ):
        validate_findings(data)
    archive = tmp_path / "findings.json"
    archive.write_text(json.dumps(data))
    assert read_findings_archive(archive) == data
    data["findings"].pop(0)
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
    reviewed = _delta({**data, "coverage": []}, ["fixed"] * 3)
    validate_findings({**reviewed, "findings": []})
