"""Story 7.5 D2, D7, C8: the checkpoint watcher, generations and carry-forward."""

from __future__ import annotations

import json
import os
import shutil
from pathlib import Path

import pytest

from columba import checkpoint as cp
from columba import phases, session
from columba.runner.checkpoint import Watcher

SAMPLES = Path("columba/schemas")


def sample(name: str) -> dict:
    return json.loads((SAMPLES / name).read_text())


NOTES = sample("notes-sample.json")
FINDINGS = sample("findings-v6-sample.json")
E2E = sample("e2e-sample.json")
# the static checkpoint: findings read, before any case exists
STATIC = json.loads(json.dumps(FINDINGS))
for _item in STATIC["findings"]:
    _item["verified"] = {"state": "read", "how": None, "cases": []}
TESTS = (SAMPLES / "test-records-sample.jsonl").read_bytes()


def env_json(tmp_path: Path, *, changes: bool = True) -> Path:
    env = sample("env-sample.json")
    if not changes:
        env["changed_modules"] = {}
    path = tmp_path / "env.json"
    path.write_text(json.dumps(env))
    return path


@pytest.fixture
def out(tmp_path: Path) -> Path:
    path = tmp_path / "out"
    path.mkdir()
    return path


def put(out: Path, name: str, data) -> None:
    path = out / name
    if path.is_symlink() or path.exists():
        path.unlink()
    path.write_text(json.dumps(data) if not isinstance(data, str) else data)


def watcher(out: Path, tmp_path: Path, **kwargs) -> Watcher:
    return Watcher(out, attempt=1, env_path=env_json(tmp_path), **kwargs)


def current_seq(out: Path) -> int | None:
    path = session.current_checkpoint(out)
    return None if path is None else int(path.name[4:])


def test_a_coherent_set_becomes_numbered_generations(out, tmp_path):
    w = watcher(out, tmp_path)
    assert w.poll() is None  # nothing written yet
    put(out, session.NOTES, NOTES)
    first = w.poll()
    assert first is not None and first.meta["kind"] == "notes"
    assert current_seq(out) == 1
    assert w.poll() is None  # unchanged: no new generation
    put(out, session.FINDINGS, STATIC)
    second = w.poll()
    assert second.meta["kind"] == "static" and current_seq(out) == 2
    (out / session.TESTS).write_bytes(TESTS)
    put(out, session.FINDINGS, FINDINGS)
    put(out, session.E2E, E2E)
    third = w.poll()
    assert third.meta == {
        **third.meta,
        "seq": 3,
        "attempt": 1,
        "kind": "full",
        "files": ["notes.json", "findings.json", "e2e.json"],
        "carried_from": None,
    }
    # the checkpoint.json is the generation's last file, and the pointer is
    # a link to the generation inside checkpoint/
    root = out / session.CHECKPOINT_DIR
    assert os.readlink(root / session.CHECKPOINT_CURRENT) == "gen-000003"
    assert session.current_checkpoint(out) == root / "gen-000003"


def test_the_static_gate_opens_with_the_static_generation(out, tmp_path):
    from columba.runner import odoo_env

    w = watcher(out, tmp_path)
    put(out, session.NOTES, NOTES)
    w.poll()
    assert not odoo_env.static_gate_open(out)
    put(out, session.FINDINGS, STATIC)
    w.poll()
    assert odoo_env.static_gate_open(out)


def test_a_broken_write_keeps_the_last_coherent_set(out, tmp_path):
    w = watcher(out, tmp_path)
    put(out, session.NOTES, NOTES)
    put(out, session.FINDINGS, STATIC)
    w.poll()
    put(out, session.FINDINGS, '{"schema_version": 6, "head')  # half written
    assert w.poll() is None and current_seq(out) == 1
    # a link instead of a file is refused, never followed
    (out / session.FINDINGS).unlink()
    target = tmp_path / "elsewhere.json"
    target.write_text(json.dumps(STATIC))
    os.symlink(target, out / session.FINDINGS)
    assert w.poll() is None and current_seq(out) == 1
    # too large
    (out / session.FINDINGS).unlink()
    put(out, session.FINDINGS, " " * (cp.MAX_BYTES + 1))
    assert w.poll() is None and current_seq(out) == 1


def test_a_dangling_reference_is_not_taken(out, tmp_path):
    w = watcher(out, tmp_path)
    put(out, session.NOTES, NOTES)
    put(out, session.FINDINGS, STATIC)
    w.poll()
    put(out, session.FINDINGS, FINDINGS)
    put(out, session.E2E, E2E)  # names T1, which tests.jsonl does not have yet
    assert w.poll() is None and current_seq(out) == 1
    (out / session.TESTS).write_bytes(TESTS)
    assert w.poll() is not None and current_seq(out) == 2


def test_required_jsonl_never_shrinks(out, tmp_path):
    w = watcher(out, tmp_path)
    put(out, session.NOTES, NOTES)
    put(out, session.FINDINGS, STATIC)
    first = w.poll()
    assert [line["id"] for line in first.required] == ["R1", "R2"]
    fewer = {**NOTES, "required_checks": NOTES["required_checks"][:1]}
    put(out, session.NOTES, fewer)
    second = w.poll()
    assert [line["id"] for line in second.required] == ["R1", "R2"]
    more = {
        **NOTES,
        "required_checks": [
            *NOTES["required_checks"],
            {"id": "R3", "modules": ["mod_a"], "kind": "shell", "what": "x"},
        ],
    }
    put(out, session.NOTES, more)
    third = w.poll()
    assert [line["id"] for line in third.required] == ["R1", "R2", "R3"]
    assert third.required[0] == first.required[0]  # never rewritten
    assert third.required[2]["seq"] == 3


def test_the_static_checkpoint_needs_a_declared_check(out, tmp_path):
    w = watcher(out, tmp_path)
    put(out, session.NOTES, {**NOTES, "required_checks": []})
    put(out, session.FINDINGS, STATIC)
    assert w.poll() is None  # the PR changes modules: one must be declared
    other = Watcher(out, attempt=1, env_path=env_json(tmp_path, changes=False))
    assert other.poll() is not None


def test_a_kill_between_any_two_writes_leaves_the_previous_generation(
    out, tmp_path, monkeypatch
):
    w = watcher(out, tmp_path)
    put(out, session.NOTES, NOTES)
    w.poll()
    put(out, session.FINDINGS, STATIC)
    writes = 0
    real = cp._write

    class Killed(BaseException):
        pass

    def write(path, text):
        nonlocal writes
        if writes == limit:
            raise Killed
        writes += 1
        real(path, text)

    monkeypatch.setattr(cp, "_write", write)
    # notes, findings, required.jsonl, checkpoint.json: killed before each
    for limit in range(4):  # noqa: B007 - read by write()
        writes = 0
        with pytest.raises(Killed):
            w._poll()
        assert current_seq(out) == 1
        assert cp.current(out).meta["kind"] == "notes"
    # and between the link and the rename
    monkeypatch.setattr(cp, "_write", real)
    real_replace = os.replace

    def replace(src, dst):
        raise Killed

    monkeypatch.setattr(os, "replace", replace)
    with pytest.raises(Killed):
        w._poll()
    assert current_seq(out) == 1
    monkeypatch.setattr(os, "replace", real_replace)
    taken = w.poll()  # a later poll never rewrites an existing generation
    assert taken is not None and taken.seq > 2
    assert cp.current(out).meta["kind"] == "static"


def test_the_pointer_switch_is_one_rename(out, tmp_path, monkeypatch):
    w = watcher(out, tmp_path)
    put(out, session.NOTES, NOTES)
    calls = []
    real = os.replace

    def replace(src, dst):
        calls.append((Path(src).name, Path(dst).name))
        real(src, dst)

    monkeypatch.setattr(os, "replace", replace)
    w.poll()
    assert calls == [("current.tmp", "current")]


def test_old_generations_are_pruned_but_never_the_predecessor(out, tmp_path):
    w = watcher(out, tmp_path)
    for i in range(4):
        put(out, session.NOTES, {**NOTES, "now": f"step {i}"})
        w.poll()
    names = sorted(p.name for p in (out / session.CHECKPOINT_DIR).glob("gen-*"))
    assert names == ["gen-000003", "gen-000004"]


def test_a_pointer_out_of_the_checkpoint_directory_is_not_followed(out, tmp_path):
    w = watcher(out, tmp_path)
    put(out, session.NOTES, NOTES)
    w.poll()
    root = out / session.CHECKPOINT_DIR
    (root / session.CHECKPOINT_CURRENT).unlink()
    os.symlink(str(tmp_path), root / session.CHECKPOINT_CURRENT)
    assert cp.current(out) is None


def test_carry_forward_seeds_a_resumed_attempt_with_qualified_references(out, tmp_path):
    w = watcher(out, tmp_path)
    (out / session.TESTS).write_bytes(TESTS)
    for name, data in ((session.NOTES, NOTES), (session.FINDINGS, FINDINGS)):
        put(out, name, data)
    put(out, session.E2E, E2E)
    w.poll()
    previous = cp.current(out)
    new_out = tmp_path / "attempt2"
    new_out.mkdir()
    seeded = cp.seed(new_out, previous, from_attempt=1, attempt=2)
    assert seeded.path.name == "gen-000001"
    assert seeded.meta["carried_from"] == 1 and seeded.meta["attempt"] == 2
    refs = [c["test_refs"] for c in seeded.files[session.E2E]["cases"]]
    assert refs == [["a1:T1"], []]
    assert json.loads((new_out / session.E2E).read_text())["cases"][0]["test_refs"] == [
        "a1:T1"
    ]
    assert seeded.required == previous.required
    # the new attempt's watcher accepts the carried invocations
    w2 = Watcher(new_out, attempt=2, env_path=env_json(tmp_path), carried={"a1:T1"})
    put(new_out, session.NOTES, {**NOTES, "now": "resumed"})
    taken = w2.poll()
    assert taken is not None and taken.meta["carried_from"] == 1
    assert cp.referenced_attempts(taken.files) == {1}


def reading(out: Path) -> phases.Event:
    (event,), problems = phases.read_events((out / phases.EVENTS_FILE).read_bytes())
    assert event.phase == "reading" and problems == []
    return event


def test_the_reading_ends_with_the_first_checkpoint_that_opens_the_gate(out, tmp_path):
    """Story 9.4: whatever checkpoints follow before anyone looks."""
    w = watcher(out, tmp_path, poll_seconds=3600)
    w.start()
    assert reading(out).finished_at is None
    put(out, session.NOTES, NOTES)
    assert w.poll().meta["kind"] == "notes"
    assert reading(out).finished_at is None
    put(out, session.FINDINGS, STATIC)
    first = w.poll()
    assert first.meta["kind"] == "static"
    put(out, session.NOTES, {**NOTES, "now": "testing"})
    assert w.stop() is not None
    assert reading(out).finished_at == first.meta["taken_at"]
    assert reading(out).outcome == "ok"


def test_a_resumed_attempt_whose_gate_is_open_reads_nothing_again(out, tmp_path):
    put(out, session.NOTES, NOTES)
    put(out, session.FINDINGS, STATIC)
    watcher(out, tmp_path).poll()
    new_out = tmp_path / "attempt2"
    new_out.mkdir()
    cp.seed(new_out, cp.current(out), from_attempt=1, attempt=2)
    w = Watcher(new_out, attempt=2, env_path=env_json(tmp_path), poll_seconds=3600)
    w.start()
    w.stop()
    assert reading(new_out).finished_at == reading(new_out).started_at


def test_stop_takes_a_last_checkpoint(out, tmp_path):
    w = watcher(out, tmp_path, poll_seconds=3600)
    w.start()
    put(out, session.NOTES, NOTES)
    assert w.stop() is not None
    assert current_seq(out) == 1


def test_a_watcher_never_raises(out, tmp_path, monkeypatch):
    w = watcher(out, tmp_path)
    put(out, session.NOTES, NOTES)
    (out / session.CHECKPOINT_DIR).mkdir()
    shutil.rmtree(out / session.CHECKPOINT_DIR)
    (out / session.CHECKPOINT_DIR).write_text("not a directory")
    assert w.poll() is None


def test_a_large_tests_jsonl_keeps_its_invocation_ids(out, tmp_path):
    """Gate 7.5 A5: streamed, whatever its size; a bad line is skipped."""
    lines = TESTS.splitlines(keepends=True)
    method = next(line for line in lines if b'"method"' in line)
    filler = method * (9 * 1024 * 1024 // len(method) + 1)  # over 8 MiB
    (out / session.TESTS).write_bytes(
        TESTS + b"not json\n" + b"x" * 10_000 + b"\n" + filler
    )
    assert (out / session.TESTS).stat().st_size > cp.JSONL_MAX_BYTES
    assert cp.invocations_of(out) == {"T1"}
    assert cp.invocations_of(out, 1) == {"a1:T1"}
    w = watcher(out, tmp_path)
    put(out, session.NOTES, NOTES)
    put(out, session.FINDINGS, FINDINGS)
    put(out, session.E2E, E2E)
    assert w.poll() is not None  # its T1 reference resolves
