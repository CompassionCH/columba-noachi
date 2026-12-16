"""Checkpoint generations (story 7.5, C8): read, check, write and seed.

Shared by the runner's watcher (`columba/runner/checkpoint.py`, inside the
review container) and the controller (collection, the seed of a resumed
attempt), so neither trusts the other: every reader checks the set again
with `schemas.checkpoint_problems`. Nothing here imports the Agent SDK.

A generation is `out/checkpoint/gen-<seq>/`, written whole (`notes.json`,
`findings.json`, `e2e.json` as present, `required.jsonl`, then
`checkpoint.json` last), read back and checked, then made current by one
rename of a symbolic link (`current.tmp` onto `current`). A generation is
never rewritten: a kill at any moment leaves `current` on the last complete
one. Files the agent wrote are read without following links, as regular
files of at most MAX_BYTES.
"""

from __future__ import annotations

import contextlib
import errno
import json
import os
import shutil
import stat
from collections.abc import Collection, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from columba import schemas, session

MAX_BYTES = 1024 * 1024  # each of notes.json, findings.json, e2e.json
JSONL_MAX_BYTES = 8 * 1024 * 1024  # tests.jsonl, required.jsonl
REQUIRED_KEYS = ("id", "modules", "kind", "what")
COPY_OVERSIZED = "oversized"


def now() -> str:
    return datetime.now(UTC).isoformat(timespec="milliseconds")


# --- confined reads ------------------------------------------------------------


def open_confined(directory: Path, name: str) -> tuple[int | None, str]:
    """An fd on `directory/name`, a regular file reached without following
    a link at either level; (None, reason) otherwise, `missing` when it
    does not exist."""
    try:
        dir_fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except FileNotFoundError:
        return None, "missing"
    except OSError:
        return None, "unreadable"
    try:
        try:
            fd = os.open(
                name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=dir_fd
            )
        except FileNotFoundError:
            return None, "missing"
        except OSError as error:
            return None, "a symlink" if error.errno == errno.ELOOP else "unreadable"
    finally:
        os.close(dir_fd)
    if not stat.S_ISREG(os.fstat(fd).st_mode):
        os.close(fd)
        return None, "not a regular file"
    return fd, ""


def read_bytes(directory: Path, name: str, limit: int) -> tuple[bytes | None, str]:
    """`directory/name` (`open_confined`) of at most `limit` bytes."""
    fd, reason = open_confined(directory, name)
    if fd is None:
        return None, reason
    try:
        info = os.fstat(fd)
        if info.st_size > limit:
            return None, f"larger than {limit} bytes"
        chunks, size = [], 0
        while size <= limit:
            chunk = os.read(fd, min(65536, limit + 1 - size))
            if not chunk:
                break
            chunks.append(chunk)
            size += len(chunk)
    finally:
        os.close(fd)
    if size > limit:
        return None, f"larger than {limit} bytes"
    return b"".join(chunks), ""


def read_set(directory: Path) -> dict[str, Any] | None:
    """The agent's files in `directory`, those present, parsed; None when
    one is present but broken (a link, too large, not JSON: a write in
    progress or a bad one)."""
    files: dict[str, Any] = {}
    for name in session.CHECKPOINT_FILES:
        raw, reason = read_bytes(directory, name, MAX_BYTES)
        if raw is None:
            if reason == "missing":
                continue
            return None
        try:
            files[name] = json.loads(raw)
        except (ValueError, RecursionError):
            return None
    return files


def read_jsonl(directory: Path, name: str) -> list[dict[str, Any]]:
    """The valid records of a JSON Lines file (`schemas.JSONL_SCHEMAS`);
    [] when missing or refused."""
    raw, _ = read_bytes(directory, name, JSONL_MAX_BYTES)
    if raw is None:
        return []
    records, _ = schemas.read_jsonl(name, raw)
    return records


def invocations_of(out: Path, attempt: int | None = None) -> set[str]:
    """The invocation ids of `out/tests.jsonl`, qualified `a<n>:` when
    `attempt` is given. The file is streamed line by line, whatever its
    size (gate 7.5 A5): each valid invocation record counts, a refused line
    is skipped."""
    fd, _ = open_confined(out, session.TESTS)
    if fd is None:
        return set()
    prefix = "" if attempt is None else f"a{attempt}:"
    found: set[str] = set()
    with os.fdopen(fd, "rb") as f:
        while True:
            line = f.readline(schemas.MAX_JSONL_LINE_BYTES + 1)
            if not line:
                break
            if len(line) > schemas.MAX_JSONL_LINE_BYTES:
                while line and not line.endswith(b"\n"):  # skip the rest
                    line = f.readline(65536)
                continue
            if b'"invocation"' not in line:
                continue
            try:
                record = json.loads(line)
            except (ValueError, RecursionError):
                continue
            if (
                isinstance(record, dict)
                and record.get("record") == "invocation"
                and not schemas.error_paths("test-record", record)
            ):
                found.add(prefix + record["id"])
    return found


def copy_confined(directory: Path, name: str, target: Path, limit: int) -> str | None:
    """Stream `directory/name` (`open_confined`) to a new `target`, at most
    `limit` bytes. Return None on success or the reason it was skipped."""
    fd, reason = open_confined(directory, name)
    if fd is None:
        return reason
    with os.fdopen(fd, "rb") as source:
        if os.fstat(source.fileno()).st_size > limit:
            return COPY_OVERSIZED
        out = os.open(
            target, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600
        )
        copied = 0
        with os.fdopen(out, "wb") as sink:
            while chunk := source.read(1024 * 1024):
                copied += len(chunk)
                if copied > limit:
                    break
                sink.write(chunk)
    if copied > limit:
        target.unlink()
        return COPY_OVERSIZED
    return None


def changes_modules(env: Mapping[str, Any] | None) -> bool:
    """C8: whether the PR or a companion that may run changes Odoo modules
    that a database could test (env.json's `changed_modules`, E2E runs)."""
    if not env or env.get("e2e", "runs") != "runs":
        return False
    eligibility = {
        c.get("repo"): c.get("eligibility") for c in env.get("companions") or ()
    }
    return any(
        eligibility.get(entry.get("repo"), "run") == "run"
        for entry in (env.get("changed_modules") or {}).values()
        if isinstance(entry, Mapping)
    )


# --- generations ---------------------------------------------------------------


@dataclass
class Generation:
    path: Path
    files: dict[str, Any]
    meta: dict[str, Any]
    required: list[dict[str, Any]] = field(default_factory=list)

    @property
    def seq(self) -> int:
        return int(self.meta["seq"])


def read_generation(path: Path) -> Generation | None:
    """A generation's files, `checkpoint.json` and `required.jsonl`, or None
    when it is incomplete or does not match its own record."""
    raw, _ = read_bytes(path, session.CHECKPOINT_META, MAX_BYTES)
    if raw is None:
        return None
    try:
        meta = json.loads(raw)
        schemas.validate("checkpoint", meta)
    except (ValueError, RecursionError):
        return None
    files = read_set(path)
    if files is None or sorted(files) != sorted(meta["files"]):
        return None
    raw, reason = read_bytes(path, session.REQUIRED, JSONL_MAX_BYTES)
    if raw is None and reason != "missing":
        return None
    required, problems = schemas.read_jsonl(session.REQUIRED, raw or b"")
    if problems:
        return None
    return Generation(path, files, meta, required)


def current(out: Path) -> Generation | None:
    """The generation `out/checkpoint/current` points to, read and checked
    against its record; None when there is none."""
    path = session.current_checkpoint(out)
    return read_generation(path) if path is not None else None


def _seqs(root: Path) -> list[int]:
    seqs = []
    with contextlib.suppress(OSError):
        for entry in os.scandir(root):
            if session.GENERATION.fullmatch(entry.name):
                seqs.append(int(entry.name[4:]))
    return sorted(seqs)


def next_seq(out: Path) -> int:
    """The number the next generation of `out/checkpoint/` gets."""
    return (_seqs(out / session.CHECKPOINT_DIR) or [0])[-1] + 1


def declared(
    previous: list[dict[str, Any]],
    notes: Mapping[str, Any],
    *,
    attempt: int,
    seq: int,
    at: str | None = None,
) -> list[dict[str, Any]]:
    """required.jsonl's lines: the previous generation's, then each check
    of `notes.json` not yet in them. It only grows."""
    lines = [dict(line) for line in previous]
    known = {line["id"] for line in lines}
    stamp = at or now()
    for check in notes.get("required_checks") or ():
        if check["id"] in known:
            continue
        known.add(check["id"])
        lines.append(
            {
                **{key: check[key] for key in REQUIRED_KEYS},
                "attempt": attempt,
                "seq": seq,
                "declared_at": stamp,
            }
        )
    return lines


def answered_findings(answers: Any) -> frozenset[str]:
    """The finding titles mapped to replies in the launch's answer snapshot."""
    return frozenset(
        entry["finding"]
        for entry in answers
        if isinstance(entry, dict)
        and isinstance(entry.get("finding"), str)
        and entry.get("answers")
    )


@dataclass(frozen=True)
class PreviousReview:
    head: str | None
    archive: dict[str, Any] | None = None
    answered: frozenset[str] = frozenset()

    def problems(self, findings: dict[str, Any]) -> list[str]:
        return schemas.previous_findings_problems(
            findings, self.head, self.archive, answered=self.answered
        )


def read_previous(triage: dict[str, Any] | None, directory: Path) -> PreviousReview:
    """The previous review and answers pinned at launch."""
    head = schemas.previous_review_head(triage)
    if head is None:
        return PreviousReview(head)
    archive = schemas.read_findings_archive(directory / session.FINDINGS)
    try:
        answers = json.loads((directory / session.ANSWERS).read_bytes())
    except (OSError, ValueError, RecursionError):
        answers = []
    return PreviousReview(
        head, archive, answered_findings(answers if isinstance(answers, list) else [])
    )


def problems(
    files: Mapping[str, Any],
    *,
    invocations: Collection[str],
    required: list[dict[str, Any]],
    changes: bool,
    previous: PreviousReview | None = None,
) -> list[str]:
    """`schemas.checkpoint_problems` for a set and its required lines."""
    found = schemas.checkpoint_problems(
        dict(files),
        invocations=invocations,
        declared=[line["id"] for line in required],
        changes_modules=changes,
    )
    if not found and previous is not None and session.FINDINGS in files:
        found = [
            f"findings.json: {p}" for p in previous.problems(files[session.FINDINGS])
        ]
    return found


class WriteError(RuntimeError):
    """A generation could not be written or did not read back the same:
    `current` was left where it was."""


def write_generation(
    out: Path,
    files: Mapping[str, Any],
    *,
    attempt: int,
    required: list[dict[str, Any]],
    carried_from: int | None = None,
    taken_at: str | None = None,
    check: Any = None,
) -> Generation:
    """Write `files` as the next generation of `out/checkpoint/`, read it
    back (and `check` it, a callable returning problems), then switch
    `current` to it. Never rewrites an existing generation: the number is
    one more than any generation on disk."""
    root = out / session.CHECKPOINT_DIR
    root.mkdir(exist_ok=True)
    if root.is_symlink():
        raise WriteError("checkpoint/ is a link")
    seq = (_seqs(root) or [0])[-1] + 1
    path = root / session.generation_name(seq)
    path.mkdir()
    names = [name for name in session.CHECKPOINT_FILES if name in files]
    for name in names:
        _write(path / name, json.dumps(files[name], indent=2) + "\n")
    _write(
        path / session.REQUIRED,
        "".join(json.dumps(line, separators=(",", ":")) + "\n" for line in required),
    )
    meta = {
        "seq": seq,
        "attempt": attempt,
        "taken_at": taken_at or now(),
        "kind": schemas.checkpoint_kind(dict(files)),
        "files": names,
        "carried_from": carried_from,
    }
    schemas.validate("checkpoint", meta)
    _write(path / session.CHECKPOINT_META, json.dumps(meta, indent=2) + "\n")
    _sync_dir(path)
    written = read_generation(path)
    if written is None or written.files != dict(files) or written.required != required:
        raise WriteError("the generation did not read back the same")
    if check is not None and check(written):
        raise WriteError("the generation is not coherent")
    switch(out, path.name)
    prune(out)
    return written


def switch(out: Path, name: str) -> None:
    """Point `checkpoint/current` at `name` in one rename."""
    root = out / session.CHECKPOINT_DIR
    tmp = root / f"{session.CHECKPOINT_CURRENT}.tmp"
    if tmp.is_symlink() or tmp.exists():
        if tmp.is_dir() and not tmp.is_symlink():
            shutil.rmtree(tmp)
        else:
            tmp.unlink()
    os.symlink(name, tmp)
    os.replace(tmp, root / session.CHECKPOINT_CURRENT)
    _sync_dir(root)


def prune(out: Path) -> None:
    """Delete generations that are neither current nor its predecessor."""
    root = out / session.CHECKPOINT_DIR
    path = session.current_checkpoint(out)
    if path is None:
        return
    seq = int(path.name[4:])
    for old in _seqs(root):
        if old < seq - 1:
            with contextlib.suppress(OSError):
                shutil.rmtree(root / session.generation_name(old))


def _write(path: Path, text: str) -> None:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o644)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(text)
        f.flush()
        os.fsync(f.fileno())


def _sync_dir(path: Path) -> None:
    with contextlib.suppress(OSError):
        fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


# --- carry-forward (D7) -----------------------------------------------------------


def qualify(files: Mapping[str, Any], attempt: int) -> dict[str, Any]:
    """A copy of `files` whose e2e.json test_refs of the attempt itself
    (`T3`) name it (`a<attempt>:T3`); already qualified ones are kept."""
    copied = json.loads(json.dumps(dict(files)))
    e2e = copied.get(session.E2E)
    for case in (e2e or {}).get("cases", ()):
        for holder in (case, case.get("base")):
            if not isinstance(holder, dict) or "test_refs" not in holder:
                continue
            holder["test_refs"] = [
                ref if ref.startswith("a") else f"a{attempt}:{ref}"
                for ref in holder["test_refs"]
            ]
    return copied


def seed(
    new_out: Path,
    previous: Any,
    *,
    from_attempt: int,
    attempt: int,
) -> Generation:
    """D7: the new attempt's `out/` starts from the earlier attempt's last
    checkpoint (a Generation, or the collection's choice: anything with
    `files` and `required`), its references qualified: the three files in
    `out/`, and its first generation (`gen-000001`, `carried_from` set)."""
    files = qualify(previous.files, from_attempt)
    for name, data in files.items():
        path = new_out / name
        if path.is_symlink() or path.exists():
            path.unlink()
        _write(path, json.dumps(data, indent=2) + "\n")
    return write_generation(
        new_out,
        files,
        attempt=attempt,
        required=previous.required,
        carried_from=from_attempt,
    )


def referenced_attempts(files: Mapping[str, Any]) -> set[int]:
    """The earlier attempts a set's test_refs name (`a1:T3` names 1)."""
    found = set()
    for case in (files.get(session.E2E) or {}).get("cases", ()):
        for holder in (case, case.get("base")):
            for ref in (holder or {}).get("test_refs", ()):
                match = session.TEST_REF.fullmatch(ref)
                if match and match["attempt"]:
                    found.add(int(match["attempt"]))
    return found
