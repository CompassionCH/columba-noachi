"""Schemas of the files a review container hands back to the controller.

The schema files are the contract between the runner (which writes them) and
the publisher (which renders them); change them in one place, here.
"""

from __future__ import annotations

import json
from functools import cache
from importlib import resources
from typing import Any

from jsonschema import Draft202012Validator


class SchemaError(ValueError):
    """A result file does not match its schema."""


@cache
def _validator(name: str) -> Draft202012Validator:
    text = resources.files(__package__).joinpath(f"{name}.schema.json").read_text()
    schema = json.loads(text)
    Draft202012Validator.check_schema(schema)
    return Draft202012Validator(schema)


def validate(name: str, data: Any) -> None:
    """Raise SchemaError listing every problem, or return if `data` is valid."""
    errors = sorted(_validator(name).iter_errors(data), key=lambda e: list(e.path))
    if errors:
        problems = "; ".join(
            f"{'/'.join(map(str, e.path)) or '(top)'}: {e.message}" for e in errors[:20]
        )
        raise SchemaError(f"{name}: {problems}")


def validate_findings(data: Any) -> None:
    validate("findings", data)
    if problems := findings_rule_problems(data):
        raise SchemaError(f"findings: {'; '.join(problems)}")


def findings_rule_problems(data: dict[str, Any]) -> list[str]:
    """What the findings schema cannot say (story 3.3 D5): a previous
    finding marked `still_present` is also in `findings`, under the
    previous title verbatim. Field paths only, never values; `data` must
    already match the schema."""
    titles = {item["title"] for item in data["findings"]}
    previous = data.get("previous") or {"findings": []}
    return [
        f"previous/findings/{index}/title: a still_present finding must also"
        " be in findings with this title, copied verbatim"
        for index, item in enumerate(previous["findings"])
        if item["status"] == "still_present" and item["title"] not in titles
    ]


def validate_e2e_plan(data: Any) -> None:
    validate("e2e-plan", data)


def validate_cases(data: Any) -> None:
    validate("cases", data)


def error_paths(name: str, data: Any) -> list[str]:
    """Where `data` breaks schema `name`: field paths only, never values (for
    logs about files a review container wrote)."""
    paths = {
        "/".join(map(str, e.path)) or "(top)"
        for e in _validator(name).iter_errors(data)
    }
    return sorted(paths)[:20]
