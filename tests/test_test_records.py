"""`odoo-env test` (story 7.4b): a fake `Runtime` that records its calls and
a fake Odoo that replays a canned Odoo 18 log; records checked against
test-record.schema.json."""

from __future__ import annotations

import contextlib
import json
import os
import signal
import sys
import threading
import time
from pathlib import Path

import pytest

from columba import phases, schemas, session
from columba.runner import odoo_env, tours
from columba.runner.odoo_env import databases, testing

FIXTURE = Path(__file__).parent / "fixtures" / "odoo18-test-run.log"
SHA = "a" * 40

# The fake odoo-bin: records its argv, prints the canned log line by line;
# `SLEEP <s>` pauses, `KILL` dies by SIGKILL; at its normal end it leaves
# FAKE_DONE and exits FAKE_EXIT.
FAKE_ODOO = r"""
import json, os, signal, sys, time
with open(os.environ["FAKE_CALLS"], "a") as f:
    f.write(json.dumps(sys.argv[1:]) + "\n")
for raw in open(os.environ["FAKE_LOG"]).read().split("\n"):
    if raw.startswith("SLEEP "):
        time.sleep(float(raw.split()[1]))
        continue
    if raw == "KILL":
        os.kill(os.getpid(), signal.SIGKILL)
    print(raw, flush=True)
open(os.environ["FAKE_DONE"], "w").close()
sys.exit(int(os.environ.get("FAKE_EXIT", "0")))
"""

HEADER = (
    "2026-12-07 10:00:00,000 50 INFO t74b_cs odoo.service.server: Starting post tests"
)
CLEAN = [
    HEADER,
    "2026-12-07 10:00:01,000 50 INFO t74b_cs odoo.addons.demo_alpha.tests.test_flow:"
    " Starting TestFlow.test_checkout ...",
    "2026-12-07 10:00:03,000 50 INFO t74b_cs odoo.service.server:"
    " 1 post-tests in 3.00s, 10 queries",
]


class FakeRuntime:
    def __init__(self, tmp: Path, *, data_only: bool = False, limits=None):
        self.tmp = tmp
        self.env = {"limits": limits or {"install_timeout_minutes": 15}}
        self.data_only = data_only
        self.calls: list[tuple] = []
        self.histories: list[dict] = []
        self.lease_saw_odoo_done: bool | None = None
        self.port_free = threading.Event()
        self.port_free.set()
        self.n = 0

    def odoo_argv(self, database, profile, args):
        self.calls.append(("odoo_argv", database, profile, list(args)))
        return [sys.executable, str(self.tmp / "odoo-bin"), *args]

    def odoo_environ(self):
        return {**os.environ}

    def log_path(self, command):
        self.n += 1
        return self.tmp / "evidence" / "odoo" / f"{self.n}-{command}.log"

    def require(self, database, purpose):
        self.calls.append(("require", database, purpose))
        if database == "anon" and purpose == "serve" and self.data_only:
            raise odoo_env.NotReady(
                "anon holds code newer than this profile; run its tests on scratch"
            )

    @contextlib.contextmanager
    def changing(self, database, profile, holder):
        self.calls.append(("changing", database, profile, holder))
        yield
        self.calls.append(("changed", database))

    @contextlib.contextmanager
    def using(self, database):
        self.calls.append(("using", database))
        yield
        self.calls.append(("used", database))

    @contextlib.contextmanager
    def lease_port(self):
        assert self.port_free.is_set()
        self.port_free.clear()
        self.calls.append(("lease",))
        try:
            yield 8071
        finally:
            self.lease_saw_odoo_done = (self.tmp / "done").exists()
            self.calls.append(("unlease",))
            self.port_free.set()

    def partition(self, database, profile, update, install):
        self.calls.append(("partition", database, profile, list(update), list(install)))
        if "absent" in update:
            raise odoo_env.UsageError("absent is not installed on scratch; use -i")
        return list(install), list(update)

    def isolate(self, database, profile):
        self.calls.append(("isolate", database, profile))

    def shas(self, profile):
        return {"compassion-website": SHA}

    def history(self, record):
        self.calls.append(("history",))
        self.histories.append(record)

    def names(self):
        return [call[0] for call in self.calls]


@pytest.fixture
def env(tmp_path, monkeypatch):
    out, state, evidence = tmp_path / "out", tmp_path / "state", tmp_path / "evidence"
    out.mkdir()
    (tmp_path / "odoo-bin").write_text(FAKE_ODOO)
    monkeypatch.setattr(testing, "OUT", out)
    monkeypatch.setattr(testing, "STATE_DIR", state)
    monkeypatch.setattr(testing, "EVIDENCE", evidence)
    monkeypatch.setattr(testing, "POLL_SECONDS", 0.05)
    monkeypatch.setattr(testing, "STOP_GRACE_SECONDS", 1.0)
    monkeypatch.setattr(odoo_env, "static_gate_open", lambda out=None: True)
    monkeypatch.setenv("FAKE_CALLS", str(tmp_path / "calls.jsonl"))
    monkeypatch.setenv("FAKE_LOG", str(tmp_path / "canned.log"))
    monkeypatch.setenv("FAKE_DONE", str(tmp_path / "done"))
    monkeypatch.delenv(odoo_env.HOLDER_ENV, raising=False)

    class Env:
        runtime = FakeRuntime(tmp_path)

        def run(self, *argv, log=None, exit_status=0, runtime=None):
            if runtime is not None:
                self.runtime = runtime
            text = FIXTURE.read_text() if log is None else "\n".join(log) + "\n"
            (tmp_path / "canned.log").write_text(text)
            (tmp_path / "done").unlink(missing_ok=True)
            monkeypatch.setenv("FAKE_EXIT", str(exit_status))
            monkeypatch.setattr(databases, "load_runtime", lambda: self.runtime)
            return odoo_env.main(["test", *argv])

        def records(self):
            raw = (out / session.TESTS).read_bytes()
            found, problems = schemas.read_jsonl(session.TESTS, raw)
            assert problems == []
            return found

        def events(self):
            raw = (out / phases.EVENTS_FILE).read_bytes()
            events, problems = phases.read_events(raw)
            assert problems == []
            return [(e.phase, e.case_id, e.outcome) for e in events]

        def odoo_argv(self):
            return [
                json.loads(x)
                for x in (tmp_path / "calls.jsonl").read_text().splitlines()
            ]

    Env.tmp = tmp_path
    return Env()


def methods(records):
    return {
        (r["module"], r["class"], r["method"]): r
        for r in records
        if r["record"] == "method"
    }


def test_a_full_run_writes_valid_records_errors_apart_from_failures(env, capsys):
    code = env.run("scratch", "--tags", "/demo_alpha,/demo_beta", "-i", "demo_alpha")
    assert code == odoo_env.EXIT_FAILED  # a fail and errors
    assert env.events() == [("test", "T1", "failed")]  # though Odoo exited 0
    records = env.records()
    head = records[-1]
    assert head["record"] == "invocation"  # written last
    assert all(r["record"] == "method" for r in records[:-1])
    assert (head["id"], head["database"], head["profile"]) == ("T1", "scratch", "pr")
    assert (head["completion"], head["exit_status"]) == ("completed", 0)
    assert (head["install"], head["update"]) == (["demo_alpha"], [])
    assert head["phases"] == ["at_install", "post_install"]
    assert head["shas"] == {"compassion-website": SHA}
    assert head["log"] == "/review/evidence/odoo/1-test.log"
    assert head["counts"] == {"pass": 4, "fail": 2, "error": 2, "skipped": 1}
    found = methods(records)
    outcome = {key: (r["outcome"], r["phase"]) for key, r in found.items()}
    assert outcome == {
        ("demo_alpha", "TestInstall", "test_defaults"): ("pass", "at_install"),
        ("demo_alpha", "TestInstall", "test_amount"): ("fail", "at_install"),
        ("demo_alpha", "TestInstall", "test_partner"): ("pass", "at_install"),
        ("demo_alpha", "TestFlow", "test_checkout"): ("pass", "post_install"),
        ("demo_alpha", "TestFlow", "test_lookup"): ("error", "post_install"),
        ("demo_alpha", "TestFlow", "test_split"): ("fail", "post_install"),
        ("demo_alpha", "TestFlow", "test_browser"): ("skipped", "post_install"),
        ("demo_beta", "TestBroken", None): ("error", "post_install"),
        ("demo_beta", "TestFine", "test_ok"): ("pass", "post_install"),
    }
    assert found[("demo_alpha", "TestInstall", "test_amount")]["failure"] == (
        "AssertionError: <n> != <n>"
    )
    assert found[("demo_alpha", "TestFlow", "test_lookup")]["failure"] == (
        "odoo.exceptions.UserError: Fund demo_alpha.fund_<n> is missing for partner <n>"
    )
    assert found[("demo_beta", "TestBroken", None)]["failure"].startswith(
        "ValueError: "
    )
    assert found[("demo_alpha", "TestFlow", "test_checkout")]["failure"] is None
    assert found[("demo_alpha", "TestFlow", "test_checkout")]["duration_s"] == 2.0
    printed = capsys.readouterr().out
    assert printed.startswith("odoo-env test: T1\n")  # the id first
    assert "error: demo_alpha TestFlow.test_lookup (post_install)" in printed
    assert "error: demo_beta TestBroken.setUpClass (post_install)" in printed
    assert "fail: demo_alpha TestInstall.test_amount (at_install)" in printed
    assert "/review/evidence/odoo/1-test.log" in printed


def test_with_install_the_database_is_locked_partitioned_and_isolated(env, monkeypatch):
    monkeypatch.setenv(odoo_env.HOLDER_ENV, "session-1")
    env.run("scratch", "--tags", "/demo_alpha", "-i", "demo_alpha", "--holder", "mine")
    runtime = env.runtime
    assert runtime.names() == [
        "require",
        "partition",
        "changing",
        "lease",
        "odoo_argv",
        "isolate",
        "history",
        "unlease",
        "changed",
    ]
    assert ("require", "scratch", "change") in runtime.calls
    assert ("changing", "scratch", "pr", "mine") in runtime.calls  # the caller's
    argv = env.odoo_argv()[0]
    assert argv == [
        "--test-enable",
        "--stop-after-init",
        "--http-port",
        "8071",
        "--test-tags",
        "/demo_alpha",
        "-i",
        "demo_alpha",
    ]
    assert runtime.lease_saw_odoo_done is True  # the port held until Odoo ended
    [history] = runtime.histories
    assert history["command"] == "test" and history["invocation"] == "T1"
    assert (history["installed"], history["upgraded"]) == (["demo_alpha"], [])
    assert history["result"] == "failed"
    schemas.validate("db-history", history)


def test_the_holder_defaults_to_the_session(env, monkeypatch):
    monkeypatch.setenv(odoo_env.HOLDER_ENV, "session-1")
    env.run("scratch", "--tags", "/demo_alpha", "-u", "demo_alpha")
    assert ("changing", "scratch", "pr", "session-1") in env.runtime.calls
    assert env.odoo_argv()[0][-2:] == ["-u", "demo_alpha"]
    assert env.records()[-1]["update"] == ["demo_alpha"]


def test_without_modules_a_shared_lock_no_partition_no_isolation(env):
    """The shared lock (gate fix 7.4a Opus 6): no `fresh`, `order` or
    upgrade runs under the test run."""
    code = env.run("anon", "--tags", "/demo_alpha", "--code", "base", log=CLEAN)
    assert code == odoo_env.EXIT_OK
    assert env.runtime.names() == [
        "require",
        "using",
        "lease",
        "odoo_argv",
        "history",
        "unlease",
        "used",
    ]
    assert ("using", "anon") in env.runtime.calls
    assert ("require", "anon", "serve") in env.runtime.calls
    head = env.records()[-1]
    assert head["phases"] == ["at_install", "post_install"]
    assert (head["profile"], head["completion"]) == ("base", "completed")
    assert head["counts"] == {"pass": 1, "fail": 0, "error": 0, "skipped": 0}
    assert "-u" not in env.odoo_argv()[0] and "-i" not in env.odoo_argv()[0]
    assert env.events() == [("test", "T1", "ok")]
    [history] = env.runtime.histories
    assert (history["result"], history["installed"], history["upgraded"]) == (
        "ok",
        [],
        [],
    )


def test_a_data_only_anon_is_refused_without_modules(env, capsys):
    runtime = FakeRuntime(env.tmp, data_only=True)
    assert env.run("anon", "--tags", "/x", runtime=runtime) == odoo_env.EXIT_NOT_READY
    assert "run its tests on scratch" in capsys.readouterr().err
    assert runtime.names() == ["require"]
    assert not (testing.OUT / session.TESTS).exists()


def test_an_explicit_upgrade_of_an_absent_module_is_a_usage_error(env):
    code = env.run("scratch", "--tags", "/absent", "-u", "absent")
    assert code == odoo_env.EXIT_USAGE
    assert "lease" not in env.runtime.names()


def test_tags_outside_odoo_s_syntax_are_refused(env):
    assert env.run("scratch", "--tags", "/x[1]") == odoo_env.EXIT_USAGE
    assert env.runtime.calls == []


def test_odoo_exiting_non_zero_without_a_failure_is_exit_1(env):
    assert env.run("scratch", "--tags", "/x", log=CLEAN, exit_status=1) == 1
    assert env.events() == [("test", "T1", "failed")]


def test_a_run_killed_midway_is_interrupted_with_the_methods_so_far(env):
    text = FIXTURE.read_text()
    cut = text[: text.index("2026-12-07 10:00:12,000")]  # in test_lookup's traceback
    code = env.run("scratch", "--tags", "/demo_alpha", log=[cut, "KILL"])
    assert code == odoo_env.EXIT_FAILED
    records = env.records()
    head = records[-1]
    assert head["record"] == "invocation"
    assert head["completion"] == "interrupted"
    assert head["exit_status"] == -signal.SIGKILL
    assert sorted(m for _, _, m in methods(records)) == [
        "test_amount",
        "test_checkout",
        "test_defaults",
        "test_lookup",  # its error was logged before the kill
        "test_partner",
    ]
    assert env.runtime.histories[0]["result"] == "failed"  # Odoo died


def test_a_method_running_when_odoo_died_has_no_record(env):
    code = env.run("scratch", "--tags", "/x", log=[*CLEAN[:2], "KILL"])
    assert code == odoo_env.EXIT_FAILED
    records = env.records()
    assert [r["record"] for r in records] == ["invocation"]
    assert records[0]["counts"] == {"pass": 0, "fail": 0, "error": 0, "skipped": 0}


def test_a_run_past_its_timeout_is_stopped(env):
    runtime = FakeRuntime(env.tmp, limits={"install_timeout_minutes": 0.01})
    code = env.run(
        "scratch", "--tags", "/x", "-i", "demo_alpha", log=[*CLEAN[:2], "SLEEP 60"],
        runtime=runtime,
    )  # fmt: skip
    assert code == odoo_env.EXIT_TIMEOUT
    assert env.events() == [("test", "T1", "timeout")]
    head = env.records()[-1]
    assert head["completion"] == "timeout"
    assert runtime.histories[0]["result"] == "timeout"
    assert "isolate" in runtime.names()  # the process ended; scratch isolated


def test_the_timeout_depends_on_the_modules():
    limits = {"limits": {"install_timeout_minutes": 15, "upgrade_timeout_minutes": 10}}
    assert testing.timeout_seconds(limits, update=["a"], install=[]) == 600
    assert testing.timeout_seconds(limits, update=["a"], install=["b"]) == 900
    assert testing.timeout_seconds(limits, update=[], install=[]) == 900


def test_sigterm_stops_odoo_and_still_writes_the_records(env):
    log_file = env.tmp / "evidence" / "odoo" / "1-test.log"

    def terminate():
        for _ in range(200):
            if log_file.exists() and "Starting" in log_file.read_text():
                os.kill(os.getpid(), signal.SIGTERM)
                return
            time.sleep(0.05)

    killer = threading.Thread(target=terminate)
    killer.start()
    code = env.run(
        "scratch", "--tags", "/x", "-i", "demo_alpha", log=[*CLEAN[:2], "SLEEP 60"]
    )
    killer.join()
    assert code == odoo_env.EXIT_FAILED
    head = env.records()[-1]
    assert head["completion"] == "interrupted"
    assert env.runtime.histories[0]["result"] == "cancelled"
    assert env.events() == [("test", "T1", "cancelled")]
    # Isolated even when signalled, and db-history written before the
    # server's restart (`changed`).
    assert env.runtime.names()[-4:] == ["isolate", "history", "unlease", "changed"]
    assert signal.getsignal(signal.SIGTERM) is signal.SIG_DFL  # restored


def test_ids_follow_on_from_the_records_and_never_repeat(env, tmp_path):
    out, state = tmp_path / "ids-out", tmp_path / "ids-state"
    out.mkdir()
    (out / session.TESTS).write_text(
        json.dumps({"record": "method", "invocation": "T7"}) + "\n"
    )
    assert testing.next_id(out, state) == "T8"
    assert testing.next_id(out, state) == "T9"  # T8's record is not written yet
    found: list[str] = []

    def take():
        for _ in range(25):
            found.append(testing.next_id(out, state))

    workers = [threading.Thread(target=take) for _ in range(4)]
    for worker in workers:
        worker.start()
    for worker in workers:
        worker.join()
    assert len(found) == len(set(found)) == 100
    assert sorted(int(x[1:]) for x in found) == list(range(10, 110))


def test_two_invocations_get_two_ids(env):
    env.run("scratch", "--tags", "/x", log=CLEAN)
    env.run("scratch", "--tags", "/x", log=CLEAN)
    ids = [r["id"] for r in env.records() if r["record"] == "invocation"]
    assert ids == ["T1", "T2"]


def test_no_value_of_the_log_reaches_a_record(env):
    env.run("scratch", "--tags", "/demo_alpha", "-i", "demo_alpha")
    text = (testing.OUT / session.TESTS).read_text()
    for value in ("jane.doe", "example.org", "777", "Chrome", "partner 42", "1234"):
        assert value not in text


def failure_of(number: int) -> str | None:
    log = tours.LogState()
    log.feed(
        "\n".join(
            [
                HEADER,
                "2026-12-07 10:00:01,000 50 INFO db odoo.addons.m.tests.t:"
                " Starting TestX.test_a ...",
                "2026-12-07 10:00:02,000 50 ERROR db odoo.addons.m.tests.t:"
                " FAIL: TestX.test_a",
                "Traceback (most recent call last):",
                '  File "/review/pr/m/tests/t.py", line 3, in test_a',
                f"AssertionError: {number} != 0x{number:x}ff :"
                f" record res.partner({number},)",
                "2026-12-07 10:00:03,000 50 INFO db odoo.service.server:"
                " 1 post-tests in 2.00s, 1 queries",
            ]
        )
        + "\n"
    )
    [record] = testing.method_records("T1", log)
    return record["failure"]


def test_the_same_assertion_with_other_numbers_has_the_same_failure_id():
    assert failure_of(12) == failure_of(345)
    assert failure_of(12) == "AssertionError: <n> != <addr> : record res.partner(<n>,)"


def test_a_failed_isolation_still_records_the_run(env, capsys):
    def refuse(database, profile):
        raise odoo_env.OdooEnvError("isolation failed; see the log")

    env.runtime.isolate = refuse
    code = env.run("scratch", "--tags", "/x", "-i", "demo_alpha", log=CLEAN)
    assert code == odoo_env.EXIT_FAILED
    assert "isolation failed" in capsys.readouterr().err
    assert env.records()[-1]["completion"] == "completed"
    assert env.runtime.histories[0]["result"] == "ok"
