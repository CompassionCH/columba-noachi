"""The runner's end of phase A and phase B (story 2.3 D3, D6).

The Agent SDK is faked as in test_runner. Phase B runs real subprocesses:
a fake `odoo-bin` (a Python script that records its arguments and serves
/web/login) and a fake `psql` on PATH.
"""

import asyncio
import contextlib
import copy
import json
import os
import socket
import stat
import sys
import time
import urllib.error
from datetime import UTC, datetime, timedelta
from importlib.resources import files
from types import SimpleNamespace

import pytest

from columba import phases, runner
from columba.controller.launcher import AGENTS_DIR
from columba.runner import e2e
from columba.schemas import validate_cases
from tests.test_runner import (
    HEAD,
    JOB,
    PROXY_ENV,
    SESSION,
    FakeSession,
    findings,
)

PLAN = json.loads(files("columba.schemas").joinpath("e2e-plan-sample.json").read_text())
E2E_JOB = {**JOB, "e2e": True, "dataset": "anonymized"}


def plan(**changes):
    return {**copy.deepcopy(PLAN), "head_sha": HEAD, **changes}


@pytest.fixture
def paths(tmp_path):
    review = tmp_path / "review"
    for sub in ("out", "session", "base", "head", "handover", "evidence"):
        (review / sub).mkdir(parents=True)
    (review / "job.json").write_text(json.dumps(E2E_JOB))
    return runner.Paths(review=review, agents=AGENTS_DIR)


def run(paths, fake, **kw):
    job = runner.load_job(paths.job)
    return asyncio.run(
        runner.run_review(job, paths, client_factory=fake, environ=PROXY_ENV, **kw)
    )


def session(paths, attempts, plans):
    """Each attempt writes its findings (FakeSession) and its plan."""
    plans = list(plans)

    def during(options):
        if plans:
            data = plans.pop(0)
            if data is not None:
                text = data if isinstance(data, str) else json.dumps(data)
                (paths.out / "e2e-plan.json").write_text(text)

    return FakeSession(paths, attempts, during=during)


def progress(paths):
    """The steps, without the session line (story 3.2)."""
    path = paths.out / "progress.jsonl"
    if not path.exists():
        return []
    steps = [json.loads(line)["step"] for line in path.read_text().splitlines()]
    return [step for step in steps if step != "session"]


def record(paths):
    return json.loads((paths.out / "run.json").read_text())


def hand_over(paths, deadline=None, port=8069):
    handover = paths.review / "handover"
    handed = plan(browser=[{**PLAN["browser"][0]}], tours=[])
    (handover / "plan.json").write_text(json.dumps(handed))
    (handover / "expected.json").write_text(
        json.dumps(
            {
                "schema_version": 1,
                "head_sha": HEAD,
                "upgrade": ["website_crm_request"],
                "install": [],
                "tours": {},
            }
        )
    )
    when = deadline or datetime.now(UTC) + timedelta(hours=1)
    (handover / "deadline").write_text(when.isoformat(timespec="seconds") + "\n")
    (handover / "db.json").write_text(
        json.dumps(
            {
                "host": "columba-pg",
                "port": 5432,
                "dbname": "cr_0123456789abcdef",
                "user": "cr_0123456789abcdef",
                "password": "role-pw",
            }
        )
    )
    (handover / "odoo.conf").write_text(
        f"[options]\ndb_name = cr_0123456789abcdef\nhttp_port = {port}\n"
    )
    return handed


# The job


def test_the_job_carries_e2e_and_its_dataset(paths):
    job = runner.load_job(paths.job)
    assert (job.e2e, job.dataset) == (True, "anonymized")
    message = runner.first_message(job)
    assert '"e2e": true' in message and '"dataset": "anonymized"' in message
    assert "/review/out/e2e-plan.json" in message


@pytest.mark.parametrize(
    "changes", [{"e2e": "yes"}, {"dataset": "production"}, {"dataset": None}]
)
def test_a_bad_e2e_job_is_refused(paths, changes):
    paths.job.write_text(json.dumps({**E2E_JOB, **changes}))
    with pytest.raises(runner.JobError):
        runner.load_job(paths.job)


def test_an_e1_job_has_no_e2e(tmp_path):
    path = tmp_path / "job.json"
    path.write_text(json.dumps(JOB))
    job = runner.load_job(path)
    assert (job.e2e, job.dataset) == (False, None)
    assert "e2e" not in runner.first_message(job)


# D3: the end of phase A


def test_a_valid_plan_says_phase_a_done_then_waits(paths):
    (paths.review / "handover" / "abort").write_text("")
    fake = session(paths, [findings()], [plan()])
    assert run(paths, fake) == 0
    assert progress(paths) == ["phase A done"]
    assert record(paths)["e2e"] == "abort"
    assert record(paths)["outcome"] == "ok"


def test_an_invalid_plan_is_corrected_in_the_same_session(paths):
    (paths.review / "handover" / "abort").write_text("")
    bad = plan(head_sha="c" * 40)
    bad["browser"][0]["id"] = "SECRET-ID"
    fake = session(paths, [findings(), None], [bad, plan()])
    assert run(paths, fake) == 0
    first, second = fake.calls
    assert second["options"].resume == SESSION
    assert "e2e-plan.json" in second["prompt"] and "head_sha" in second["prompt"]
    assert "SECRET-ID" not in second["prompt"]
    assert progress(paths) == ["phase A done"]


def test_a_plan_still_invalid_asks_for_no_hand_over(paths):
    fake = session(paths, [findings(), None, None], ["{}", "{}", "{}"])
    assert run(paths, fake) == 0  # phase A's findings stand
    assert len(fake.calls) == 3
    assert progress(paths) == []
    assert record(paths)["e2e"] == "plan_invalid"


def test_duplicate_case_ids_are_invalid(paths):
    tour = {"id": "T1", "test": "/a:TestX", "why": "x"}
    dup = plan(tours=[tour, {**tour, "test": "/a:TestY"}])
    (paths.out / "e2e-plan.json").write_text(json.dumps(dup))
    assert runner.check_plan(paths.out, HEAD) == [
        "tours/browser: case ids must be unique"
    ]


def test_no_answer_ends_phase_a(paths):
    fake = session(paths, [findings()], [plan()])
    assert run(paths, fake, handover_wait=0.05) == 0
    assert record(paths)["e2e"] == "no_answer"


def test_the_runner_waits_twenty_minutes_for_the_hand_over(tmp_path):
    now = [0.0]

    def monotonic():
        now[0] += 60  # a minute per look
        return now[0]

    answer = asyncio.run(e2e.wait_for_handover(tmp_path, poll=0, monotonic=monotonic))
    assert answer == "no_answer"
    assert now[0] - 60 >= 20 * 60  # the clone of a production-sized template


def test_go_runs_phase_b_on_the_frozen_plan(paths):
    handed = hand_over(paths, port=8123)
    (paths.review / "handover" / "go").write_text("")
    seen = []
    fake = session(paths, [findings()], [plan()])
    assert run(paths, fake, phase_b=seen.append) == 0
    (ctx,) = seen
    assert ctx.plan == handed != json.loads((paths.out / "e2e-plan.json").read_text())
    assert ctx.db_name == "cr_0123456789abcdef"
    assert ctx.http_port == 8123
    assert ctx.odoo_conf == paths.review / "handover" / "odoo.conf"
    assert ctx.agent.session_id == SESSION
    assert ctx.agent.options(SESSION).resume == SESSION
    assert record(paths)["e2e"] == "go"


def test_a_phase_b_resume_skips_phase_a_and_continues_the_session(paths):
    """Story 3.2 D5.1: phase A was frozen in an earlier attempt; the runner
    asks for the hand-over at once, and the recorded session runs the
    browser checks."""
    paths.job.write_text(
        json.dumps({**E2E_JOB, "phase": "B", "resume_session": SESSION})
    )
    handed = hand_over(paths)
    (paths.review / "handover" / "go").write_text("")
    seen = []
    fake = FakeSession(paths, [])
    assert run(paths, fake, phase_b=seen.append) == 0
    assert fake.calls == []  # no phase A turn: nothing reviewed again
    assert progress(paths) == ["phase A done"]
    (ctx,) = seen
    assert ctx.plan == handed
    assert ctx.agent.session_id == SESSION
    assert (record(paths)["e2e"], record(paths)["phase_b_only"]) == ("go", True)
    assert not (paths.out / "findings.json").exists()


def test_a_phase_b_job_needs_e2e(paths):
    paths.job.write_text(json.dumps({**JOB, "phase": "B"}))
    with pytest.raises(runner.JobError):
        runner.load_job(paths.job)


def test_a_phase_b_error_never_fails_phase_a(paths):
    hand_over(paths)
    (paths.review / "handover" / "go").write_text("")

    def broken(ctx):
        raise RuntimeError("boom")

    fake = session(paths, [findings()], [plan()])
    assert run(paths, fake, phase_b=broken) == 0
    assert record(paths)["e2e"] == "phase_b_error"
    assert record(paths)["outcome"] == "ok"


# D6: phase B with a fake Odoo

FAKE_ODOO = r"""
import http.server, json, os, sys, time
args = sys.argv[1:]
with open(os.environ["FAKE_CALLS"], "a") as f:
    f.write(json.dumps({"args": args, "secret": "GH_TOKEN" in os.environ}) + "\n")
if "--test-enable" in args:  # the tours (2.4): every selected method passes
    log = "2026-11-25 10:00:0%d,000 7 INFO db %s: %s"
    print(log % (0, "odoo.service.server", "Starting post tests"))
    tags = args[args.index("--test-tags") + 1].split(",")
    for tag in tags:
        module, test = tag[1:].split(":")
        logger = f"odoo.addons.{module}.tests.test_x"
        print(log % (1, logger, f"Starting {test} ..."))
    print(log % (2, "odoo.service.server", f"{len(tags)} post-tests in 2.00s"))
    sys.exit(0)
if "--stop-after-init" in args:
    catch_up = "hr_switzerland" in " ".join(args)  # the tests' catch-up module
    mode = os.environ.get("FAKE_CATCH_UP" if catch_up else "FAKE_UPGRADE", "ok")
    if mode == "sleep":
        time.sleep(60)
    sys.exit(0 if mode == "ok" else 1)
if os.environ.get("FAKE_SERVER") == "fail":
    sys.exit(1)
port = int(os.environ["FAKE_PORT"])
class H(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        if os.environ.get("FAKE_SERVER") == "error":  # story 2.8 D6
            self.send_response(500)
        else:
            self.send_response(200 if self.path == "/web/login" else 404)
        self.end_headers()
    def log_message(self, *a):
        pass
http.server.HTTPServer(("127.0.0.1", port), H).serve_forever()
"""

FAKE_PSQL = f"""#!{sys.executable}
import json, os, sys
with open(os.environ["FAKE_PSQL_CALLS"], "a") as f:
    # the password is recorded as a yes/no: it may never reach argv
    f.write(json.dumps({{"args": sys.argv[1:],
                        "password": bool(os.environ.get("PGPASSWORD"))}}) + "\\n")
sys.exit(int(os.environ.get("FAKE_PSQL_EXIT", "0")))
"""


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture
def odoo(paths, tmp_path, monkeypatch):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    script = tmp_path / "odoo-bin"
    script.write_text(FAKE_ODOO)
    psql = bin_dir / "psql"
    psql.write_text(FAKE_PSQL)
    psql.chmod(psql.stat().st_mode | stat.S_IXUSR)
    port = free_port()
    calls = tmp_path / "calls.jsonl"
    psql_calls = tmp_path / "psql.txt"
    monkeypatch.setenv("PATH", f"{bin_dir}:{os.environ['PATH']}")
    monkeypatch.setenv("FAKE_CALLS", str(calls))
    monkeypatch.setenv("FAKE_PSQL_CALLS", str(psql_calls))
    monkeypatch.setenv("FAKE_PORT", str(port))
    monkeypatch.setenv("GH_TOKEN", "gh-secret")
    monkeypatch.setattr(e2e, "STOP_GRACE_SECONDS", 2)

    def make(expected=None, plan_=None, deadline=None):
        job = runner.load_job(paths.job)
        return e2e.PhaseB(
            job=job,
            paths=paths,
            plan=plan_ or plan(),
            expected=expected
            or {
                "schema_version": 1,
                "head_sha": HEAD,
                "upgrade": ["website_crm_request"],
                "install": ["new_module"],
                "tours": {"T1": {"test_a": "expected", "test_b": "skipped_in_base"}},
            },
            odoo_conf=paths.review / "handover" / "odoo.conf",
            catch_up_conf=paths.review / "handover" / "odoo-catch-up.conf",
            db_name="cr_0123456789abcdef",
            http_port=port,
            deadline=deadline or datetime.now(UTC) + timedelta(hours=1),
            db={
                "host": "columba-pg",
                "port": 5432,
                "dbname": "cr_0123456789abcdef",
                "user": "cr_0123456789abcdef",
                "password": "role-pw",
            },
            python=sys.executable,
            odoo_bin=str(script),
        )

    make.calls = lambda: [json.loads(x) for x in calls.read_text().splitlines()]
    make.psql_calls = lambda: (
        [json.loads(x) for x in psql_calls.read_text().splitlines()]
        if psql_calls.exists()
        else []
    )
    make.psql = lambda: "\n".join(" ".join(call["args"]) for call in make.psql_calls())
    make.port = port
    return make


def cases_json(paths):
    data = json.loads((paths.out / "cases.json").read_text())
    validate_cases(data)
    return data


def outcomes(data):
    return {c["id"]: c["outcome"] for c in data["cases"]}


def events(paths):
    raw = (paths.out / "phases.jsonl").read_bytes()
    found, problems = phases.read_events(raw)
    assert problems == []
    return [(e.phase, e.outcome) for e in found]


def test_phase_b_upgrades_runs_the_stubs_and_starts_the_server(paths, odoo):
    ctx = odoo()
    data = e2e.run(ctx)
    assert data == cases_json(paths)
    assert data["setup"] == {
        "catch_up": "ok",
        "upgrade": "ok",
        "server": "ok",
        "modules_upgraded": ["website_crm_request"],
        "modules_installed": ["new_module"],
    }
    assert data["dataset"] == "anonymized" and data["head_sha"] == HEAD
    assert outcomes(data) == {
        "T1.test_a": "pass",
        "T1.test_b": "skipped",
        "B1": "blocked",  # no agent session to run it
    }
    upgrade, tour, server = odoo.calls()
    assert "/my_compassion:TestContactUs.test_a" in tour["args"]
    conf = str(paths.review / "handover" / "odoo.conf")
    assert upgrade["args"] == [
        "-c",
        conf,
        "-d",
        "cr_0123456789abcdef",
        "--stop-after-init",
        "--no-http",
        "-u",
        "website_crm_request",
        "-i",
        "new_module",
    ]
    assert server["args"] == ["-c", conf, "-d", "cr_0123456789abcdef"]
    assert not any(c["secret"] for c in (upgrade, tour, server))  # no credential
    psql = odoo.psql()
    assert "UPDATE ir_cron SET active = false WHERE active" in psql
    assert [call["password"] for call in odoo.psql_calls()] == [True]  # in the env
    assert "role-pw" not in psql  # never in argv
    assert events(paths) == [
        ("catch_up", "skipped"),
        ("upgrade", "ok"),
        ("tour", "pass"),
        ("tours", "ok"),
        ("odoo_start", "ok"),
    ]
    # The server was stopped.
    with pytest.raises(OSError), socket.create_connection(("127.0.0.1", odoo.port), 1):
        pass


def test_a_failed_upgrade_blocks_every_case(paths, odoo, monkeypatch):
    monkeypatch.setenv("FAKE_UPGRADE", "fail")
    ctx = odoo(
        expected={**odoo().expected, "tours": {"T1": {"test_a": "expected"}, "T2": {}}}
    )
    data = e2e.run(ctx)
    assert data["setup"]["upgrade"] == "failed"
    assert data["setup"]["server"] == "not_run"
    assert outcomes(data) == {"T1.test_a": "blocked", "T2": "missing", "B1": "blocked"}
    assert events(paths) == [("catch_up", "skipped"), ("upgrade", "failed")]
    assert odoo.psql() == ""


def test_crons_not_turned_off_is_a_failed_upgrade(paths, odoo, monkeypatch):
    monkeypatch.setenv("FAKE_PSQL_EXIT", "1")
    data = e2e.run(odoo())
    assert data["setup"]["upgrade"] == "failed"


def test_an_upgrade_timeout(paths, odoo, monkeypatch):
    monkeypatch.setenv("FAKE_UPGRADE", "sleep")
    monkeypatch.setattr(e2e, "UPGRADE_TIMEOUT_SECONDS", 1)
    data = e2e.run(odoo())
    assert data["setup"]["upgrade"] == "timeout"
    assert set(outcomes(data).values()) == {"blocked"}
    assert events(paths) == [("catch_up", "skipped"), ("upgrade", "timeout")]


def test_no_module_skips_the_upgrade(paths, odoo):
    ctx = odoo(
        expected={
            "schema_version": 1,
            "head_sha": HEAD,
            "upgrade": [],
            "install": [],
            "tours": {},
        }
    )
    data = e2e.run(ctx)
    assert data["setup"]["upgrade"] == "ok"
    assert [c["args"][-1] for c in odoo.calls()] == [
        "cr_0123456789abcdef"
    ]  # server only
    assert events(paths)[:2] == [("catch_up", "skipped"), ("upgrade", "skipped")]


# Story 2.7: the clone brought up to the stack first

CATCH_UP = ["hr_switzerland", "website_sale"]


def test_the_catch_up_runs_before_the_prs_upgrade(paths, odoo):
    ctx = odoo(expected={**odoo().expected, "catch_up": CATCH_UP})
    data = e2e.run(ctx)
    assert (data["setup"]["catch_up"], data["setup"]["upgrade"]) == ("ok", "ok")
    catch_up, upgrade = odoo.calls()[:2]
    assert catch_up["args"][-4:] == [
        "--stop-after-init",
        "--no-http",
        "-u",
        "hr_switzerland,website_sale",
    ]
    assert "website_crm_request" in upgrade["args"]
    # The catch-up on base code, the PR's upgrade on the head's config.
    handover = paths.review / "handover"
    assert catch_up["args"][:2] == ["-c", str(handover / "odoo-catch-up.conf")]
    assert upgrade["args"][:2] == ["-c", str(handover / "odoo.conf")]
    assert not catch_up["secret"]
    # The crons off after each step.
    assert odoo.psql().count("UPDATE ir_cron") == 2
    assert events(paths)[:2] == [("catch_up", "ok"), ("upgrade", "ok")]
    assert (paths.review / "evidence" / "catch_up.log").exists()


@pytest.mark.parametrize("mode", ["fail", "sleep"])
def test_a_failed_catch_up_blocks_everything(paths, odoo, monkeypatch, mode):
    monkeypatch.setenv("FAKE_CATCH_UP", mode)
    monkeypatch.setattr(e2e, "UPGRADE_TIMEOUT_SECONDS", 1)
    tours = {"T1": {"test_a": "expected"}, "T2": {}}
    ctx = odoo(expected={**odoo().expected, "catch_up": CATCH_UP, "tours": tours})
    data = e2e.run(ctx)
    step = "failed" if mode == "fail" else "timeout"
    assert data["setup"]["catch_up"] == step
    assert (data["setup"]["upgrade"], data["setup"]["server"]) == (
        "not_run",
        "not_run",
    )
    assert set(outcomes(data).values()) == {"blocked"}
    assert outcomes(data)["T2"] == "blocked"  # not found, but nothing ran
    assert len(odoo.calls()) == 1  # the PR's upgrade never ran
    assert events(paths) == [("catch_up", step)]


def test_a_catch_up_alone_still_turns_the_crons_off(paths, odoo):
    expected = {**odoo().expected, "catch_up": CATCH_UP, "upgrade": [], "install": []}
    data = e2e.run(odoo(expected=expected))
    assert data["setup"]["catch_up"] == "ok" and data["setup"]["upgrade"] == "ok"
    assert odoo.psql().count("UPDATE ir_cron") == 1
    assert events(paths)[:2] == [("catch_up", "ok"), ("upgrade", "skipped")]


# Story 5.1: after each step the clone is isolated again (D1, D2)


def isolate_scripts(odoo):
    """The `-c` script of each psql call the review made."""
    return [
        call["args"][call["args"].index("-c") + 1]
        for call in odoo.psql_calls()
        if "-c" in call["args"]
    ]


def test_each_step_isolates_the_clone_in_one_call(paths, odoo):
    ctx = odoo(expected={**odoo().expected, "catch_up": CATCH_UP})
    data = e2e.run(ctx)

    assert (data["setup"]["catch_up"], data["setup"]["upgrade"]) == ("ok", "ok")
    scripts = isolate_scripts(odoo)
    assert len(scripts) == 2  # one psql call per step, crons and all
    for script in scripts:
        assert e2e.CRONS_OFF in script
        assert e2e.JOBS_CANCELLED in script  # queued work never runs in a tour
        assert e2e.PROVIDERS_IN_TEST_MODE in script
        assert "state = 'enabled'" in script  # a disabled provider stays so
    for call in odoo.psql_calls():
        assert call["password"]  # the role's password goes in the environment
        assert not any("role-pw" in arg for arg in call["args"])
    assert (paths.review / "evidence" / "crons.log").exists()


def test_the_optional_statements_run_only_where_their_table_is(paths, odoo):
    e2e.run(odoo())

    (script,) = isolate_scripts(odoo)
    for table, statement in e2e.OPTIONAL_ISOLATION:
        guard = f"to_regclass('public.{table}') IS NOT NULL"
        assert script.index(guard) < script.index(statement)
        assert f"EXECUTE $sql${statement}$sql$" in script
    assert "UPDATE ir_cron" in script.split("DO")[0]  # core, never guarded


@pytest.mark.parametrize(
    ("tables", "statements"),
    [
        ([], [e2e.CRONS_OFF]),
        (["queue_job"], [e2e.CRONS_OFF, e2e.JOBS_CANCELLED]),
        (["payment_provider"], [e2e.CRONS_OFF, e2e.PROVIDERS_IN_TEST_MODE]),
        (
            ["payment_provider", "queue_job"],
            [e2e.CRONS_OFF, e2e.JOBS_CANCELLED, e2e.PROVIDERS_IN_TEST_MODE],
        ),
    ],
)
def test_isolate_sql_builds_only_what_was_asked_for(tables, statements):
    script = e2e.isolate_sql(tables)

    assert [part.rstrip(";") for part in script.split(";\n")] == statements
    assert "to_regclass" not in script  # the caller said what is there


def test_a_server_that_does_not_start_blocks_the_browser_cases(
    paths, odoo, monkeypatch
):
    monkeypatch.setenv("FAKE_SERVER", "fail")
    data = e2e.run(odoo())
    assert data["setup"]["server"] == "failed"
    assert outcomes(data)["B1"] == "blocked"
    assert outcomes(data)["T1.test_a"] == "pass"  # the tours ran before
    assert events(paths)[-1] == ("odoo_start", "failed")


def test_a_server_that_answers_errors_fails_fast_as_error(paths, odoo, monkeypatch):
    monkeypatch.setenv("FAKE_SERVER", "error")
    monkeypatch.setattr(e2e, "LOGIN_POLL_SECONDS", 0.05)
    started = time.monotonic()
    data = e2e.run(odoo())
    assert time.monotonic() - started < 60  # not the 300 s start timeout
    assert data["setup"]["server"] == "error"
    assert outcomes(data)["B1"] == "blocked"
    assert outcomes(data)["T1.test_a"] == "pass"  # the tours ran before
    assert events(paths)[-1] == ("odoo_start", "failed")
    validate_cases(data)


class Proc:
    def __init__(self, exits_at=None):
        self.polls, self.exits_at = 0, exits_at

    def poll(self):
        self.polls += 1
        return 1 if self.exits_at is not None and self.polls >= self.exits_at else None


class Answers:
    """urlopen: each call takes the next answer (an int status, or an
    exception to raise)."""

    def __init__(self, *answers):
        self.answers, self.calls = list(answers), 0

    def __call__(self, url, timeout):
        self.calls += 1
        answer = self.answers.pop(0) if self.answers else ConnectionRefusedError()
        if isinstance(answer, int):
            if answer >= 400:
                raise urllib.error.HTTPError(url, answer, "x", {}, None)
            return contextlib.nullcontext(SimpleNamespace(status=answer))
        raise answer


def wait(answers, *, proc=None, timeout=100.0):
    clock = [0.0]

    def sleep(seconds):
        clock[0] += seconds

    ctx = SimpleNamespace(http_port=8069)
    return e2e.wait_login(
        ctx,
        proc or Proc(),
        timeout,
        poll=1.0,
        monotonic=lambda: clock[0],
        sleep=sleep,
        urlopen=answers,
    )


def test_wait_login_ok_error_and_failed():
    assert wait(Answers(ConnectionRefusedError(), 200)) == "ok"
    # Ten server errors in a row: up, but broken.
    errors = Answers(*[500] * 10, 200)
    assert wait(errors) == "error" and errors.calls == 10
    assert wait(Answers(*[502] * 9, 200)) == "ok"
    # A refused connection or another answer breaks the row: still waiting.
    mixed = Answers(*[500] * 9, ConnectionRefusedError(), *[500] * 9, 404, 200)
    assert wait(mixed) == "ok" and mixed.calls == 21
    # Refused until the timeout: failed, never error.
    refused = Answers()
    assert wait(refused, timeout=30) == "failed" and refused.calls == 30
    assert wait(Answers(500, 500), proc=Proc(exits_at=3)) == "failed"


def test_cases_json_comes_before_the_deadline_with_the_rest_blocked(paths, odoo):
    deadline = datetime.now(UTC) + timedelta(seconds=e2e.CASES_MARGIN_SECONDS + 2)
    ctx = odoo(deadline=deadline)

    def slow_tours(ctx):
        with ctx.phase("tours"):
            time.sleep(30)
        return []

    started = time.monotonic()
    data = e2e.run(ctx, tours_run=slow_tours, browser_run=lambda c: [])
    assert time.monotonic() - started < 10
    assert (paths.out / "cases.json").exists()
    assert set(outcomes(data).values()) == {"blocked"}
    assert data["setup"]["upgrade"] == "ok"
    assert ("tours", "timeout") in events(paths)


def test_a_step_reports_only_planned_valid_cases(paths, odoo):
    ctx = odoo()
    results = e2e.Results(ctx)
    results.update(
        [
            {
                "id": "T1.test_a",
                "plan_id": "T1",
                "layer": "tour",
                "outcome": "pass",
                "duration_s": 4.5,
            },
            {"id": "T1.test_b", "plan_id": "T1", "layer": "tour", "outcome": "SECRET"},
            {"id": "T9.test_x", "plan_id": "T9", "layer": "tour", "outcome": "pass"},
            {"id": "B1", "plan_id": "B1", "layer": "tour", "outcome": "pass"},
            "junk",
        ],
        "tour",
    )
    results.update("not a list", "browser")
    assert outcomes(results.document()) == {
        "T1.test_a": "pass",
        "T1.test_b": "blocked",
        "B1": "blocked",
    }
    assert results.document()["cases"][0]["duration_s"] == 4.5


def test_events_never_follow_a_planted_link(paths, odoo, tmp_path):
    outside = tmp_path / "outside.jsonl"
    outside.write_text("")
    (paths.out / "phases.jsonl").symlink_to(outside)
    ctx = odoo()
    with ctx.phase("upgrade"):
        pass
    assert outside.read_text() == ""


def test_the_steps_report_every_planned_case(paths, odoo):
    from columba.runner import browser, tours

    ctx = odoo(
        expected={**odoo().expected, "tours": {"T1": {"test_a": "expected"}, "T2": {}}}
    )
    assert [(c["id"], c["outcome"]) for c in tours.run(ctx)] == [
        ("T1.test_a", "pass"),  # the real tours (2.4), on the fake Odoo
        ("T2", "missing"),
    ]
    assert [(c["id"], c["outcome"]) for c in browser.run(ctx)] == [("B1", "blocked")]


def test_load_reads_the_hand_over(paths):
    hand_over(paths, port=8077)
    ctx = e2e.load(runner.load_job(paths.job), paths)
    assert ctx.catch_up_conf == paths.review / "handover" / "odoo-catch-up.conf"
    assert ctx.http_port == 8077 and ctx.db["password"] == "role-pw"
    assert ctx.deadline.tzinfo is not None
    assert "role-pw" not in repr(ctx)
    assert ctx.wiring == {}  # a hand-over from before story 5.2
    wiring = {"staging": "staging", "payments": {}}
    (paths.review / "handover" / "wiring.json").write_text(json.dumps(wiring))
    assert e2e.load(runner.load_job(paths.job), paths).wiring == wiring


def test_odoo_gets_no_review_credential(monkeypatch):
    for name in ("ANTHROPIC_AUTH_TOKEN", "GH_TOKEN", "CONTEXT7_API_KEY"):
        monkeypatch.setenv(name, "x")
    env = e2e.odoo_env()
    assert not {"ANTHROPIC_AUTH_TOKEN", "GH_TOKEN", "CONTEXT7_API_KEY"} & set(env)


def test_a_recorded_case_survives_the_cutoff_written_first(paths, odoo):
    deadline = datetime.now(UTC) + timedelta(seconds=e2e.CASES_MARGIN_SECONDS + 2)
    ctx = odoo(deadline=deadline)
    seen = {}
    cut = ctx.cut

    def checked_cut():
        seen["written"] = (paths.out / "cases.json").exists()
        cut()

    ctx.cut = checked_cut

    def tours(ctx):
        ctx.record(
            {"id": "T1.test_a", "plan_id": "T1", "layer": "tour", "outcome": "pass"}
        )
        time.sleep(30)
        return []

    data = e2e.run(ctx, tours_run=tours, browser_run=lambda c: [])
    assert seen == {"written": True}  # the snapshot before stopping anything
    assert outcomes(data) == {
        "T1.test_a": "pass",
        "T1.test_b": "blocked",
        "B1": "blocked",
    }
    assert data == cases_json(paths)


def test_each_recorded_case_is_checkpointed_to_cases_json(paths, odoo):
    ctx = odoo()
    seen = []

    def tours(ctx):
        ctx.record(
            {
                "id": "T1.test_a",
                "plan_id": "T1",
                "layer": "tour",
                "outcome": "fail",
                "failed_step": 2,
                "issue": "wrong_result",
            }
        )
        seen.append(cases_json(paths))  # a kill here keeps the failure
        assert not list(paths.out.glob(".cases.*"))  # renamed into place
        return []

    data = e2e.run(ctx, tours_run=tours, browser_run=lambda c: [])
    assert outcomes(seen[0]) == {
        "T1.test_a": "fail",
        "T1.test_b": "blocked",
        "B1": "blocked",
    }
    assert data == cases_json(paths)  # the final write replaces it
    ctx._results.checkpoint()  # nothing once the final write is done
    assert data == cases_json(paths)


def test_an_upgrade_that_cannot_start_is_failed(paths, odoo):
    ctx = odoo()
    ctx.python = "/nonexistent/python"
    data = e2e.run(ctx)
    assert data["setup"]["upgrade"] == "failed"
    assert events(paths) == [("catch_up", "skipped"), ("upgrade", "failed")]


def test_a_server_that_cannot_start_is_failed(paths, odoo):
    no_module = {
        "schema_version": 1,
        "head_sha": HEAD,
        "upgrade": [],
        "install": [],
        "tours": {},
    }
    ctx = odoo(expected=no_module)
    ctx.python = "/nonexistent/python"
    data = e2e.run(ctx)
    assert (data["setup"]["upgrade"], data["setup"]["server"]) == ("ok", "failed")
    assert events(paths)[-1] == ("odoo_start", "failed")


def test_the_cutoff_is_recorded_in_run_json(paths, monkeypatch):
    hand_over(paths)
    (paths.review / "handover" / "go").write_text("")

    def cut(ctx):
        ctx.cut()  # as the deadline does

    fake = session(paths, [findings()], [plan()])
    assert run(paths, fake, phase_b=cut) == 0
    assert record(paths)["e2e"] == "cutoff"
