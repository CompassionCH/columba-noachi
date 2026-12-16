"""Schemas of the files a review container hands back to the controller.

The schema files are the contract between the runner (which writes them) and
the publisher (which renders them); change them in one place, here.
"""

from __future__ import annotations

import json
from collections import Counter
from collections.abc import Collection, Iterable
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


def validate_findings(data: Any, *, archived: bool = False) -> None:
    validate("findings", data)
    if problems := findings_rule_problems(data, archived=archived):
        raise SchemaError(f"findings: {'; '.join(problems)}")


def findings_rule_problems(
    data: dict[str, Any], *, archived: bool = False
) -> list[str]:
    """What the findings schema cannot say (story 3.3 D5): a previous
    finding marked `still_present` is also in `findings`, under the
    previous title verbatim. New results must omit settled findings.
    Field paths only, never values; `data` must already match the schema."""
    titles = {item["title"] for item in data["findings"]}
    previous = data.get("previous") or {"findings": []}
    problems = []
    for index, item in enumerate(previous["findings"]):
        where = f"previous/findings/{index}"
        listed = item["title"] in titles
        if item["status"] == "still_present" and not listed:
            problems.append(
                f"{where}/title: a still_present finding must also"
                " be in findings with this title, copied verbatim"
            )
        elif item["status"] != "still_present" and listed and not archived:
            problems.append(f"{where}/status: a settled finding is also in findings")
    return problems


def previous_review_head(triage: dict[str, Any] | None) -> str | None:
    """The head whose findings this review gets and reports on: a delta
    review's `previous`, or a `full_review`'s that names their file (story
    8.7 D4; one triaged before it has none)."""
    triage = triage if isinstance(triage, dict) else {}
    previous, full = triage.get("previous"), triage.get("full_review")
    head = None
    if isinstance(previous, dict):
        head = previous.get("head_sha")
    elif isinstance(full, dict) and full.get("findings_path"):
        head = full.get("since")
    return head if isinstance(head, str) else None


def read_findings_archive(path: Path) -> dict[str, Any] | None:
    try:
        data = json.loads(path.read_bytes())
        validate_findings(data, archived=True)
    except (OSError, ValueError, RecursionError):
        return None
    return data


def previous_findings_problems(
    data: dict[str, Any],
    previous_head: str | None,
    archive: dict[str, Any] | None,
    *,
    answered: Collection[str] = (),
) -> list[str]:
    """Check a schema-valid result against the job and its published archive.
    `answered`: the titles of findings with answers from the team.
    A decline needs a reply to that finding and can never clear a Must fix
    (story 8.7 D3)."""
    previous = data.get("previous")
    if previous_head is None:
        if previous is not None:
            return ["previous: only when the job has the previous findings"]
        return []
    if previous is None:
        return ["previous: required, the job has the previous findings"]
    if previous["head_sha"] != previous_head:
        return ["previous/head_sha: must equal the job's previous_review.head_sha"]
    if archive is None or archive["head_sha"] != previous_head:
        return ["previous/findings: published archive unavailable"]
    reported = Counter(item["title"] for item in previous["findings"])
    published = Counter(item["title"] for item in archive["findings"])
    if reported != published:
        return [
            "previous/findings: report one status per finding in"
            " /review/previous/findings.json, copying every title verbatim"
        ]
    blocking = {i["title"] for i in archive["findings"] if i["level"] == "must_fix"}
    problems = []
    for index, item in enumerate(previous["findings"]):
        if item["status"] != "declined":
            continue
        where = f"previous/findings/{index}/status"
        if item["title"] in blocking:
            problems.append(f"{where}: a must_fix finding is never declined")
        elif item["title"] not in answered or published[item["title"]] != 1:
            problems.append(f"{where}: declined needs an answer to this finding")
    return problems


def error_paths(name: str, data: Any) -> list[str]:
    """Where `data` breaks schema `name`: field paths only, never values (for
    logs about files a review container wrote)."""
    paths = {
        "/".join(map(str, e.path)) or "(top)"
        for e in _validator(name).iter_errors(data)
    }
    return sorted(paths)[:20]


# --- E7: the live session's files (docs/stories/README.md "E7", C7 and C8) ---

LIVE_FINDINGS_VERSION = 6
# Schema name of each JSON Lines file, validated line by line.
JSONL_SCHEMAS = {
    "tests.jsonl": "test-record",
    "db-history.jsonl": "db-history",
    "required.jsonl": "required",
}
MAX_JSONL_LINES = 20_000
MAX_JSONL_LINE_BYTES = 8192


def validate_notes(data: Any) -> None:
    validate("notes", data)


def validate_e2e(data: Any) -> None:
    validate("e2e", data)


def validate_env(data: Any) -> None:
    validate("env", data)


def validate_env_setup(data: Any) -> None:
    validate("env-setup", data)


def validate_env_status(data: Any) -> None:
    validate("env-status", data)


def validate_stop(data: Any) -> None:
    validate("stop", data)


def declared_checks(
    required: list[dict[str, Any]], notes: dict[str, Any] | None
) -> dict[str, dict[str, Any]]:
    """Every declared required check by id (C8, C9): the lines of
    required.jsonl, then those of `notes.json` not yet in it (a check
    declared in the last write, before the watcher's next poll). A check
    dropped from notes.json stays: required.jsonl only grows."""
    found = {record["id"]: record for record in required}
    for check in (notes or {}).get("required_checks") or ():
        found.setdefault(check["id"], check)
    return found


def read_jsonl(
    name: str,
    raw: bytes | Iterable[bytes],
    *,
    max_lines: int | None = MAX_JSONL_LINES,
) -> tuple[list[dict[str, Any]], list[str]]:
    """Parse and check one of JSONL_SCHEMAS's files, whole (`bytes`) or
    streamed (an iterable of lines, such as an open binary file, bounded by
    the caller). Returns the valid records and one problem per refused line,
    by line number and field path only (never a value). `max_lines` None:
    no line count bound."""
    schema = JSONL_SCHEMAS[name]
    records: list[dict[str, Any]] = []
    problems: list[str] = []
    lines = raw.splitlines() if isinstance(raw, bytes) else raw
    for number, line in enumerate(lines, start=1):
        line = line.rstrip(b"\r\n")
        if not line.strip():
            continue
        if max_lines is not None and number > max_lines:
            problems.append(f"line {number}: more than {max_lines} lines")
            break
        if len(line) > MAX_JSONL_LINE_BYTES:
            problems.append(f"line {number}: longer than {MAX_JSONL_LINE_BYTES} bytes")
            continue
        try:
            data = json.loads(line)
        except (ValueError, RecursionError):
            problems.append(f"line {number}: not JSON")
            continue
        paths = error_paths(schema, data)
        if paths:
            problems.append(f"line {number}: {', '.join(paths)}")
            continue
        records.append(data)
    return records, problems


def invocation_ids(
    records: list[dict[str, Any]], attempt: int | None = None
) -> set[str]:
    """The ids a case's test_refs may name for these tests.jsonl records:
    `T3` for the current attempt (attempt None), `a1:T3` for attempt 1's."""
    prefix = "" if attempt is None else f"a{attempt}:"
    return {
        prefix + record["id"]
        for record in records
        if record.get("record") == "invocation"
    }


def checkpoint_kind(files: dict[str, Any]) -> str:
    """`notes`, `static` (notes and findings) or `full` (with e2e.json)."""
    if "e2e.json" in files:
        return "full"
    return "static" if "findings.json" in files else "notes"


def checkpoint_problems(
    files: dict[str, Any],
    *,
    invocations: Collection[str],
    declared: Collection[str] = (),
    changes_modules: bool = False,
) -> list[str]:
    """Why a set of result files is not a coherent checkpoint (C8), or [].

    `files` maps notes.json, findings.json and e2e.json, those present, to
    their parsed data. `invocations` are the ids test_refs may name
    (`invocation_ids` of this attempt's tests.jsonl and of carried
    attempts'); `declared` the required-check ids already in required.jsonl;
    `changes_modules` whether the PR or a companion changes Odoo modules.
    The runner's watcher takes a checkpoint only when this returns [], and
    the controller checks again at collection. Paths only, never values.
    """
    problems: list[str] = []
    if "notes.json" not in files:
        return ["notes.json: missing (written first)"]
    if "e2e.json" in files and "findings.json" not in files:
        return ["findings.json: missing (written before e2e.json)"]
    checks = {
        "notes.json": "notes",
        "findings.json": "findings",
        "e2e.json": "e2e",
    }
    for name, schema in checks.items():
        if name in files:
            problems += [f"{name}: {p}" for p in error_paths(schema, files[name])]
    if problems:
        return problems
    notes = files["notes.json"]
    findings = files.get("findings.json")
    e2e = files.get("e2e.json") or {"cases": [], "head_sha": notes["head_sha"]}
    heads = {notes["head_sha"], e2e["head_sha"]}
    if findings is not None:
        heads.add(findings["head_sha"])
        if findings["schema_version"] != LIVE_FINDINGS_VERSION:
            problems.append("findings.json/schema_version: must be 6")
        problems += [f"findings.json: {p}" for p in findings_rule_problems(findings)]
    if len(heads) > 1:
        problems.append("head_sha: the files name different heads")
    required = [check["id"] for check in notes.get("required_checks") or ()]
    if len(set(required)) != len(required):
        problems.append("notes.json/required_checks: ids must be unique")
    known_checks = set(required) | set(declared)
    if findings is not None and changes_modules and not known_checks:
        problems.append(
            "notes.json/required_checks: the static checkpoint must declare at"
            " least one when the PR changes Odoo modules"
        )
    cases = e2e["cases"]
    case_ids = [case["id"] for case in cases]
    if len(set(case_ids)) != len(case_ids):
        problems.append("e2e.json/cases: ids must be unique")
    titles = {item["title"] for item in (findings or {"findings": []})["findings"]}
    for index, item in enumerate((findings or {"findings": []})["findings"]):
        for ref in item.get("verified", {}).get("cases", ()):
            if ref not in case_ids:
                problems.append(
                    f"findings.json/findings/{index}/verified/cases:"
                    " names a case e2e.json does not have"
                )
                break
    for index, case in enumerate(cases):
        where = f"e2e.json/cases/{index}"
        if case["finding"] is not None and case["finding"] not in titles:
            problems.append(f"{where}/finding: no finding has this title")
        check = case["required_check"]
        if check is not None and check not in known_checks:
            problems.append(f"{where}/required_check: not a declared check")
        for ref in case["test_refs"]:
            invocation = ref.split("/", 1)[0]
            if invocation not in invocations:
                problems.append(f"{where}/test_refs: names an unknown invocation")
                break
    return problems
