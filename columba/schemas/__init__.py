"""Schemas of the files a review container hands back to the controller.

The schema files are the contract between the runner (which writes them) and
the publisher (which renders them); change them in one place, here.
"""

from __future__ import annotations

import json
from collections import Counter
from functools import cache
from importlib import resources
from pathlib import Path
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


def previous_review_head(triage: dict[str, Any] | None) -> str | None:
    previous = triage.get("previous") if isinstance(triage, dict) else None
    head = previous.get("head_sha") if isinstance(previous, dict) else None
    return head if isinstance(head, str) else None


def read_findings_archive(path: Path) -> dict[str, Any] | None:
    try:
        data = json.loads(path.read_bytes())
        validate_findings(data)
    except (OSError, ValueError, RecursionError):
        return None
    return data


def previous_findings_problems(
    data: dict[str, Any], previous_head: str | None, archive: dict[str, Any] | None
) -> list[str]:
    """Check a schema-valid result against the job and its published archive."""
    previous = data.get("previous")
    if previous_head is None:
        if previous is not None:
            return ["previous: only in a delta review (triage.previous)"]
        return []
    if previous is None:
        return ["previous: required in a delta review (triage.previous)"]
    if previous["head_sha"] != previous_head:
        return ["previous/head_sha: must equal triage.previous.head_sha"]
    if archive is None or archive["head_sha"] != previous_head:
        return ["previous/findings: published archive unavailable"]
    reported = Counter(item["title"] for item in previous["findings"])
    published = Counter(item["title"] for item in archive["findings"])
    if reported != published:
        return [
            "previous/findings: report one status per finding in"
            " /review/previous/findings.json, copying every title verbatim"
        ]
    return []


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
