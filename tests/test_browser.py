"""The agent's browser checks in phase B (story 2.5).

The Agent SDK is faked: the fake client calls the runner's case tools the way
the agent would. Odoo is the fake `odoo-bin` of test_runner_e2e, which also
plays `odoo-bin shell` for the admin password.
"""

import asyncio
import copy
import dataclasses
import json
import time
from datetime import UTC, datetime, timedelta

import jsonschema
import pytest

from columba import phases, runner
from columba.runner import browser, e2e
from tests.test_runner import SESSION, init_message, result_message
from tests.test_runner_e2e import (  # noqa: F401 - fixtures
    FAKE_ODOO,
    PLAN,
    cases_json,
    odoo,
    outcomes,
    paths,
    plan,
)

B2 = {
    "id": "B2",
    "title": "The donation form keeps its layout",
    "website": None,
    "start_path": "/donate",
    "steps": ["open the form", "fill it with an invented amount", "submit it"],
    "why": "The PR changes the form's template.",
}
SECRET = "SECRET-value-1234"

FAKE_SHELL = r"""
import json, os, sys
if sys.argv[1:2] == ["shell"]:
    with open(os.environ["FAKE_SHELL"], "w") as f:
        json.dump(
            {
                "args": sys.argv[1:],
                "stdin": sys.stdin.read(),
                "password": os.environ.get("COLUMBA_ADMIN_PASSWORD"),
                "secret": "GH_TOKEN" in os.environ,
            },
            f,
        )
    sys.exit(int(os.environ.get("FAKE_SHELL_EXIT", "0")))
"""


class FakeAgent:
    """The client factory of the phase A session, continued: each turn is an
    async function that gets `call(tool, **args)`, or None."""

    def __init__(self, monkeypatch, turns, *, error=False, hang=False):
        self.turns = list(turns)
        self.error, self.hang = error, hang
        self.prompts, self.options, self.handlers = [], [], {}
        self.results, self.interrupted = [], False
        real = browser.case_tools

        def capture(cases):
            tools = real(cases)
            self.handlers = {t.name: t.handler for t in tools}
            self.schemas = {t.name: t.input_schema for t in tools}
            return tools

        monkeypatch.setattr(browser, "case_tools", capture)

    def __call__(self, options):
        self.options.append(options)
        return self

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def query(self, prompt):
        self.prompts.append(prompt)

    async def call(self, name, **args):
        result = await self.handlers[name](args)
        self.results.append(result)
        return result

    async def receive_response(self):
        yield init_message()
        turn = self.turns.pop(0) if self.turns else None
        if turn is not None:
            await turn(self.call)
        if self.hang:
            await asyncio.sleep(60)
        yield result_message(is_error=self.error)

    async def interrupt(self):
        self.interrupted = True


def text(result):
    return result["content"][0]["text"]


def record_both(b2_outcome="fail"):
    async def turn(call):
        await call("start_case", id="B1")
        time.sleep(0.05)
        await call("record_case", id="B1", outcome="pass")
        await call("start_case", id="B2")
        await call(
            "record_case",
            id="B2",
            outcome=b2_outcome,
            failed_step=2,
            issue="layout" if b2_outcome == "fail" else None,
        )

    return turn


@pytest.fixture
def ctx(paths, odoo, tmp_path, monkeypatch):  # noqa: F811
    """A PhaseB with two browser cases, the fake shell and a fake agent."""
    script = tmp_path / "odoo-bin-shell"
    script.write_text(FAKE_SHELL + FAKE_ODOO)
    shell = tmp_path / "shell.json"
    monkeypatch.setenv("FAKE_SHELL", str(shell))

    def make(turns=(), deadline=None, **kw):
        the_plan = plan(browser=[copy.deepcopy(PLAN["browser"][0]), B2])
        c = odoo(plan_=the_plan, deadline=deadline)
        c.odoo_bin = str(script)
        job = c.job
        fake = FakeAgent(monkeypatch, turns, **kw)
        record = runner.RunRecord(review_id=job.review_id)

        def options(resume):
            return runner.build_options(job, paths, context7=False, resume=resume)

        c.agent = e2e.AgentSession(SESSION, fake, options, record)
        c.fake = fake
        c.shell = lambda: json.loads(shell.read_text()) if shell.exists() else None
        return c

    return make


def events(paths):  # noqa: F811
    path = paths.out / "phases.jsonl"
    if not path.exists():
        return []
    found, problems = phases.read_events(path.read_bytes())
    assert problems == []
    return [(e.phase, e.outcome, e.case_id) for e in found]


# The tools


def started(ctx_, case_id="B1"):
    cases = browser.Cases(ctx_)
    assert "error" not in text(cases.start({"id": case_id}))
    return cases


@pytest.mark.parametrize(
    ("args", "field"),
    [
        ({"outcome": SECRET}, "outcome"),
        ({"outcome": "fail", "failed_step": None, "issue": "layout"}, "failed_step"),
        ({"outcome": "fail", "failed_step": 4, "issue": "layout"}, "failed_step"),
        ({"outcome": "fail", "failed_step": 0, "issue": "layout"}, "failed_step"),
        ({"outcome": "fail", "failed_step": True, "issue": "layout"}, "failed_step"),
        ({"outcome": "blocked", "failed_step": SECRET}, "failed_step"),
        ({"outcome": "fail", "failed_step": 1}, "issue"),
        ({"outcome": "fail", "failed_step": 1, "issue": SECRET}, "issue"),
        ({"outcome": "fail", "failed_step": 1, "issue": ["layout"]}, "issue"),
        ({"outcome": "pass", "failed_step": 1}, "failed_step"),
        ({"outcome": "pass", "issue": "layout"}, "issue"),
    ],
)
def test_a_wrong_record_names_the_field_never_the_value(ctx, args, field):
    c = ctx()
    cases = started(c, "B1")
    result = cases.record({"id": "B1", **args})
    assert result["is_error"] is True
    assert text(result).startswith(f"{field}:")
    assert SECRET not in text(result) and "[" not in text(result)
    assert cases.unrecorded() == ["B1", "B2"]  # nothing recorded


@pytest.mark.parametrize("case_id", [SECRET, "B9", "T1", None, 3])
def test_only_planned_browser_cases_can_be_started(ctx, case_id):
    cases = browser.Cases(ctx())
    for result in (
        cases.start({"id": case_id}),
        cases.record({"id": case_id, "outcome": "pass"}),
    ):
        assert result["is_error"] is True
        assert text(result) == "id: not a planned browser case"


def test_cases_are_started_then_recorded_one_at_a_time(ctx):
    cases = browser.Cases(ctx())
    assert "start_case" in text(cases.record({"id": "B1", "outcome": "pass"}))
    assert "plan's order says B1 next" in text(cases.start({"id": "B2"}))
    assert "error" not in text(cases.start({"id": "B1"}))
    assert text(cases.start({"id": "B1"})) == "id: this case is already started"
    assert text(cases.start({"id": "B2"})) == "id: record case B1 first"
    assert "start_case" in text(cases.record({"id": "B2", "outcome": "pass"}))
    assert text(cases.record({"id": "B1", "outcome": "pass"})) == (
        "Case B1 recorded. Next: B2."
    )
    assert text(cases.start({"id": "B1"})) == "id: this case is already recorded"
    assert text(cases.record({"id": "B1", "outcome": "pass"})) == (
        "id: this case is already recorded"
    )
    cases.start({"id": "B2"})
    result = cases.record(
        {"id": "B2", "outcome": "blocked", "failed_step": 3, "issue": None}
    )
    assert text(result) == "Case B2 recorded. Every case is recorded."


def test_a_case_is_timed_from_start_to_record(ctx, paths):  # noqa: F811
    c = ctx()
    clock = iter([10.0, 12.5])
    cases = browser.Cases(c, monotonic=lambda: next(clock))
    cases.start({"id": "B1"})
    cases.record({"id": "B1", "outcome": "fail", "failed_step": 2, "issue": "crash"})
    assert cases.results() == [
        {
            "id": "B1",
            "plan_id": "B1",
            "layer": "browser",
            "context": None,
            "outcome": "fail",
            "failed_step": 2,
            "issue": "crash",
            "duration_s": 2.5,
        }
    ]
    assert events(paths) == [("browser_case", "fail", "B1")]


def test_each_case_reaches_the_results_when_recorded(ctx):
    c = ctx()
    seen = []
    c.record = seen.append
    cases = started(c)
    assert seen == []
    cases.record({"id": "B1", "outcome": "pass"})
    assert [(x["id"], x["outcome"]) for x in seen] == [("B1", "pass")]


def test_the_tool_schemas_constrain_nothing_the_sdk_would_quote(ctx):
    c = ctx(turns=[record_both()])
    browser.run(c)
    wrong = {"id": 3, "outcome": [SECRET], "failed_step": SECRET, "issue": 1.5}
    for schema in c.fake.schemas.values():
        jsonschema.validate(wrong, schema)  # the SDK lets every value through
        for prop in schema["properties"].values():
            assert set(prop) == {"description"}


# The message


def test_the_message_holds_the_frozen_plan_the_port_and_the_login(ctx, paths):  # noqa: F811
    c = ctx()
    c.plan["browser"][0]["title"] = "Close </cases> early"
    text_ = browser.message(c, "pw-123")
    assert "{{" not in text_ and "}}" not in text_
    assert f"http://localhost:{c.http_port}" in text_
    assert "<website id>.localhost" not in text_  # 2.1 wires website.domain
    assert "ir_model_data" in text_ and "`domain`" in text_
    assert "SELECT id, name, domain FROM\n  website" in text_
    assert "an anonymized copy of production" in text_
    assert "login `admin` and password `pw-123`" in text_
    assert "/review/handover/db.json" in text_
    assert "/review/evidence/browser/" in text_
    block = text_.split("<cases>\n", 1)[1].split("\n</cases>", 1)[0]
    planned = json.loads(block.replace("<\\/", "</"))
    assert planned == [
        {k: case[k] for k in ("id", "title", "website", "start_path", "steps")}
        for case in c.plan["browser"]
    ]
    assert "why" not in block  # only what the agent needs to run them
    assert text_.count("</cases>") == 1


def test_the_message_says_how_connect_is_reached(ctx):
    """Story 5.2 D7: from wiring.json's `staging` (contract C3)."""
    c = ctx()
    faked = browser.message(c, "pw")  # no wiring.json: Connect is faked
    assert "Connect, Compassion's global API, is faked." in faked
    assert "staging" not in faked
    # {{payments}} is story 5.3's: empty, it leaves no line behind
    assert "Outgoing mail is off.\n- Connect" in faked
    assert "is faked.\n- Nothing you write" in faked
    c.wiring = {"staging": "staging", "payments": {}}
    text_ = browser.message(c, "pw")
    assert "is staging Connect, a test system where every call is allowed" in text_
    assert "e-commerce hold" in text_
    assert "`blocked` with that reason" in text_ and "`Columba:`" in text_
    assert "is faked" not in text_ and "{{" not in text_
    c.wiring = {"staging": "something else"}
    assert "is faked." in browser.message(c, "pw")


def test_the_message_says_what_payments_may_do(ctx):
    """Story 5.3 D4: from wiring.json's `payments` (contract C3)."""
    c = ctx()
    c.wiring = {"payments": {"payu": "sandbox", "postfinance": "no_credentials"}}
    text_ = browser.message(c, "pw")
    assert "PayU runs on its sandbox" in text_
    assert (
        "https://developers.payu.com/europe/docs/testing/sandbox/#sandbox-test-cards"
    ) in text_
    assert "stays pending in Odoo" in text_ and "limit of the test" in text_
    assert "PostFinance has no credentials" in text_
    assert "stops where Odoo calls PostFinance" in text_
    assert "{{" not in text_


def test_each_payments_line_is_told_only_for_its_enum(ctx):
    c = ctx()
    c.wiring = {"payments": {"payu": "sandbox", "postfinance": None}}
    text_ = browser.message(c, "pw")
    assert "PayU runs on its sandbox" in text_ and "PostFinance" not in text_
    c.wiring = {"payments": {"payu": None, "postfinance": "no_credentials"}}
    text_ = browser.message(c, "pw")
    assert "PayU" not in text_ and "PostFinance has no credentials" in text_
    # Unknown enums say nothing; with both keys null there is no section.
    for payments in ({"payu": "live", "postfinance": "sandbox"}, {}, None):
        c.wiring = {"payments": payments}
        text_ = browser.message(c, "pw")
        assert "PayU" not in text_ and "PostFinance" not in text_
        assert "is faked.\n- Nothing you write" in text_  # no line left behind


def test_without_a_password_the_message_says_there_is_no_login(ctx):
    c = ctx()
    c.job = dataclasses.replace(c.job, dataset="fixture")
    text_ = browser.message(c, None)
    assert "no back-office login is available" in text_
    assert "failed or timed out" in text_ and "password" not in text_
    assert "a fixture database" in text_


def test_the_reminder_lists_the_ids():
    assert "not recorded: B2, B3." in browser.reminder(["B2", "B3"])


# The admin password


def test_the_admin_password_is_set_through_odoo_shell(ctx):
    c = ctx()
    password = browser.set_admin_password(c)
    shell = c.shell()
    conf = str(c.odoo_conf)
    assert shell["args"] == ["shell", "-c", conf, "-d", c.db_name, "--no-http"]
    assert shell["password"] == password and len(password) >= 20
    assert password not in json.dumps(shell["args"]) + shell["stdin"]
    assert "base.user_admin" in shell["stdin"] and "commit()" in shell["stdin"]
    assert not shell["secret"]  # no review credential for Odoo
    assert password != browser.set_admin_password(c)  # random each time


def test_a_failed_password_step_gives_no_password(ctx, monkeypatch):
    monkeypatch.setenv("FAKE_SHELL_EXIT", "1")
    assert browser.set_admin_password(ctx()) is None


# The session


def test_the_session_resumes_phase_a_with_the_case_tools(ctx):
    c = ctx(turns=[record_both()])
    browser.run(c)
    (options,) = c.fake.options
    assert options.resume == SESSION
    assert set(browser.TOOL_NAMES) <= set(options.tools)
    # No free-text tool in phase B: the agent has seen the clone.
    assert "mcp__columba__report_progress" not in options.tools
    assert set(c.fake.handlers) == {"start_case", "record_case"}
    assert options.mcp_servers["columba"]["type"] == "sdk"
    assert len(c.fake.prompts) == 1
    assert c.agent.record.total_cost_usd > 0  # the usage goes into run.json


def test_two_recorded_cases_reach_cases_json_with_durations(ctx, paths):  # noqa: F811
    c = ctx(turns=[record_both()])
    data = e2e.run(c)
    assert data == cases_json(paths)
    browser_cases = [x for x in data["cases"] if x["layer"] == "browser"]
    assert [
        (x["id"], x["outcome"], x["failed_step"], x["issue"]) for x in browser_cases
    ] == [("B1", "pass", None, None), ("B2", "fail", 2, "layout")]
    assert all(isinstance(x["duration_s"], float) for x in browser_cases)
    assert browser_cases[0]["duration_s"] >= 0.05
    assert [e for e in events(paths) if e[0].startswith("browser")] == [
        ("browser_case", "pass", "B1"),
        ("browser_case", "fail", "B2"),
        ("browser", "ok", None),
    ]
    password = c.shell()["password"]
    assert password in c.fake.prompts[0]
    for path in paths.out.iterdir():  # never written to out/
        assert password not in path.read_text()
    assert (paths.review / "evidence" / "browser").is_dir()


def test_unrecorded_cases_get_one_reminder_then_are_missing(ctx, paths):  # noqa: F811
    async def only_b1(call):
        await call("start_case", id="B1")
        await call("record_case", id="B1", outcome="pass")
        await call("start_case", id="B2")  # started, never recorded

    c = ctx(turns=[only_b1, None])
    cases = browser.run(c)
    assert len(c.fake.prompts) == 2
    assert "not recorded: B2." in c.fake.prompts[1]
    assert outcomes({"cases": cases}) == {"B1": "pass", "B2": "missing"}
    assert ("browser_case", "missing", "B2") in events(paths)


def test_a_reminder_can_still_record_the_case(ctx):
    async def b1(call):
        await call("start_case", id="B1")
        await call("record_case", id="B1", outcome="pass")

    async def b2(call):
        await call("start_case", id="B2")
        await call("record_case", id="B2", outcome="blocked", failed_step=1)

    c = ctx(turns=[b1, b2])
    cases = browser.run(c)
    assert outcomes({"cases": cases}) == {"B1": "pass", "B2": "blocked"}


def test_the_session_is_interrupted_before_the_deadline(ctx, paths, monkeypatch):  # noqa: F811
    async def b1(call):
        await call("start_case", id="B1")
        await call("record_case", id="B1", outcome="pass")
        await call("start_case", id="B2")

    deadline = datetime.now(UTC) + timedelta(hours=1)
    seconds = (deadline - datetime.now(UTC)).total_seconds() - 1
    monkeypatch.setattr(browser, "STOP_MARGIN_SECONDS", seconds)
    c = ctx(turns=[b1], deadline=deadline, hang=True)
    started_at = time.monotonic()
    cases = browser.run(c)
    assert time.monotonic() - started_at < 10
    assert c.fake.interrupted
    assert len(c.fake.prompts) == 1  # no reminder after the cutoff
    assert outcomes({"cases": cases}) == {"B1": "pass", "B2": "blocked"}
    assert ("browser", "timeout", None) in events(paths)
    assert ("browser_case", "blocked", "B2") in events(paths)


def test_no_time_left_starts_no_session_nor_the_password_step(
    ctx,
    paths,  # noqa: F811
    monkeypatch,
):
    monkeypatch.setattr(browser, "STOP_MARGIN_SECONDS", 2 * 3600)
    c = ctx(turns=[record_both()])
    cases = browser.run(c)
    assert c.fake.options == [] and c.shell() is None
    assert outcomes({"cases": cases}) == {"B1": "blocked", "B2": "blocked"}
    assert ("browser", "timeout", None) in events(paths)


def test_the_password_step_ends_by_the_browser_cutoff(ctx, monkeypatch):
    deadline = datetime.now(UTC) + timedelta(hours=1)
    left = 20
    margin = (deadline - datetime.now(UTC)).total_seconds() - left
    monkeypatch.setattr(browser, "STOP_MARGIN_SECONDS", margin)
    c = ctx(deadline=deadline)
    seen = []
    c.run = lambda args, log, timeout, env, stdin: seen.append(timeout) or 0
    assert browser.set_admin_password(c) is not None
    assert 0 < seen[0] <= left < browser.PASSWORD_TIMEOUT_SECONDS


def test_the_password_step_gets_the_servers_budget(ctx):
    c = ctx(deadline=datetime.now(UTC) + timedelta(hours=2))
    seen = []
    c.run = lambda args, log, timeout, env, stdin: seen.append(timeout) or 0
    assert browser.set_admin_password(c) is not None
    assert seen == [e2e.SERVER_TIMEOUT_SECONDS] == [300]


def test_an_error_result_blocks_the_cases_left(ctx, paths):  # noqa: F811
    async def b1(call):
        await call("start_case", id="B1")
        await call("record_case", id="B1", outcome="pass")

    c = ctx(turns=[b1], error=True)
    cases = browser.run(c)
    assert len(c.fake.prompts) == 1
    assert outcomes({"cases": cases}) == {"B1": "pass", "B2": "blocked"}
    assert ("browser", "failed", None) in events(paths)


def test_no_agent_session_blocks_every_case(ctx, paths):  # noqa: F811
    c = ctx()
    c.agent = None
    assert outcomes({"cases": browser.run(c)}) == {"B1": "blocked", "B2": "blocked"}
    assert c.shell() is None  # no password without a session


def test_no_planned_case_runs_nothing(ctx, paths):  # noqa: F811
    c = ctx(turns=[record_both()])
    c.plan = {**c.plan, "browser": []}
    assert browser.run(c) == []
    assert c.fake.options == [] and c.shell() is None
    assert events(paths) == []
