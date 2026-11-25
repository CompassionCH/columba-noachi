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
