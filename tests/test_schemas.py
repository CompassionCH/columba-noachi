import json
from importlib.resources import files

import pytest

from columba.schemas import SchemaError, validate_findings

SAMPLE = files("columba.schemas").joinpath("findings-sample.json")


def sample():
    return json.loads(SAMPLE.read_text())


def test_sample_findings_are_valid():
    validate_findings(sample())


@pytest.mark.parametrize(
    "change, where",
    [
        (lambda d: d.update(schema_version=2), "schema_version"),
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
