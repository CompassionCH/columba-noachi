"""The agent's browser checks in phase B (story 2.5, FR25).

`run(ctx)` continues the phase A session (resumed by its ID) with one
message, `agents/e2e-browser.md` filled from the frozen plan, after giving
the template's admin a random password on the clone. The agent runs its
planned browser cases with `agent-browser` and reports each through two
tools of the runner's MCP server, `start_case` and `record_case`: the
outcomes are enums and numbers only, so nothing it sees reaches GitHub.

Story 5.5: a check the hand-over kept in company contexts runs once per
context, its case ID suffixed `@<context>` (`B1@pl_only`); the message says
how to log in for each run. The runs of a context that was not set up are
recorded `blocked` before the session.

A turn that ends with cases not recorded gets one reminder; cases still not
recorded after it are `missing`. The session is interrupted
`STOP_MARGIN_SECONDS` before the deadline, and the cases left are `blocked`.
"""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import json
import secrets
import time
from collections.abc import Callable
from datetime import timedelta
from importlib.resources import files
from typing import Any

from columba.contexts import ACTIVE, USERS
from columba.runner.e2e import SERVER_TIMEOUT_SECONDS, PhaseB, browser_runs, odoo_env

TEMPLATE = "e2e-browser.md"
STOP_MARGIN_SECONDS = 5 * 60  # D5: the session ends this long before the deadline
INTERRUPT_SECONDS = 30
# `odoo-bin shell` loads the same registry as the server: the same budget.
PASSWORD_TIMEOUT_SECONDS = SERVER_TIMEOUT_SECONDS
ADMIN_LOGIN = "admin"  # base.user_admin on the template (story 2.1)
PASSWORD_ENV = "COLUMBA_ADMIN_PASSWORD"
# Run by `odoo-bin shell` from its stdin: Odoo hashes the password its own way.
SET_PASSWORD = (
    "import os\n"
    f"env.ref('base.user_admin').password = os.environ[{PASSWORD_ENV!r}]\n"
    "env.cr.commit()\n"
)
TOOL_NAMES = ("mcp__columba__start_case", "mcp__columba__record_case")
OUTCOMES = ("pass", "fail", "blocked")


def _issues() -> tuple[str, ...]:
    schema = json.loads(
        files("columba.schemas").joinpath("cases.schema.json").read_text()
    )
    enum = schema["$defs"]["case"]["properties"]["issue"]["enum"]
    return tuple(i for i in enum if i is not None)


ISSUES = _issues()


def _text(text: str, is_error: bool = False) -> dict[str, Any]:
    result: dict[str, Any] = {"content": [{"type": "text", "text": text}]}
    if is_error:
        result["is_error"] = True
    return result


class Cases:
    """The planned browser cases and what the tools recorded. Each recorded
    case goes to `ctx.record` at once, and ends its `browser_case` event."""

    def __init__(self, ctx: PhaseB, monotonic: Callable[[], float] = time.monotonic):
        self.ctx = ctx
        self.monotonic = monotonic
        # Each run by its case ID: the planned check, its context.
        self.planned: dict[str, dict[str, Any]] = {}
        self.contexts: dict[str, str | None] = {}
        for case_id, check, context in browser_runs(ctx.plan, ctx.expected):
            self.planned[case_id] = check
            self.contexts[case_id] = context
        self.done: dict[str, dict[str, Any]] = {}
        # The started case: its ID, start time, phase context and step.
        self.open: tuple[str, float, Any, Any] | None = None

    def unrecorded(self) -> list[str]:
        return [i for i in self.planned if i not in self.done]

    def _check_id(self, case_id: Any) -> str | None:
        if not isinstance(case_id, str) or case_id not in self.planned:
            return "id: not a planned browser case"
        if case_id in self.done:
            return "id: this case is already recorded"
        return None

    def start(self, args: dict[str, Any]) -> dict[str, Any]:
        case_id = args.get("id")
        problem = self._check_id(case_id)
        if problem:
            return _text(problem, True)
        if self.open is not None:
            if self.open[0] == case_id:
                return _text("id: this case is already started", True)
            return _text(f"id: record case {self.open[0]} first", True)
        first = self.unrecorded()[0]
        if case_id != first:
            return _text(
                f"id: the plan's order says {first} next; a case you cannot "
                "do is recorded blocked",
                True,
            )
        cm = self.ctx.phase("browser_case", case_id)
        step = cm.__enter__()
        self.open = (case_id, self.monotonic(), cm, step)
        return _text(f"Case {case_id} started.")

    def record(self, args: dict[str, Any]) -> dict[str, Any]:
        case_id = args.get("id")
        problem = self._check_id(case_id)
        if problem:
            return _text(problem, True)
        if self.open is None or self.open[0] != case_id:
            return _text("id: call start_case for this case first", True)
        problems = self._problems(case_id, args)
        if problems:
            return _text("; ".join(problems), True)
        outcome = args["outcome"]
        failed_step = None if outcome == "pass" else args["failed_step"]
        self._finish(case_id, outcome, failed_step, args.get("issue"))
        left = self.unrecorded()
        return _text(
            f"Case {case_id} recorded."
            + (f" Next: {left[0]}." if left else " Every case is recorded.")
        )

    def _problems(self, case_id: str, args: dict[str, Any]) -> list[str]:
        """Field names and constraints only, never the value given."""
        problems = []
        outcome = args.get("outcome")
        if outcome not in OUTCOMES:
            problems.append("outcome: must be one of " + ", ".join(OUTCOMES))
        steps = len(self.planned[case_id]["steps"])
        step = args.get("failed_step")
        if outcome == "pass":
            if step is not None:
                problems.append("failed_step: must be null for pass")
        elif outcome in OUTCOMES and not (
            isinstance(step, int) and not isinstance(step, bool) and 1 <= step <= steps
        ):
            problems.append(f"failed_step: must be a step number from 1 to {steps}")
        issue = args.get("issue")
        if issue is not None and (not isinstance(issue, str) or issue not in ISSUES):
            problems.append("issue: must be one of " + ", ".join(ISSUES))
        elif outcome == "fail" and issue is None:
            problems.append("issue: required for fail")
        elif outcome == "pass" and issue is not None:
            problems.append("issue: must be null for pass")
        return problems

    def _finish(
        self,
        case_id: str,
        outcome: str,
        failed_step: int | None = None,
        issue: str | None = None,
    ) -> None:
        duration = None
        if self.open is not None and self.open[0] == case_id:
            _, started, cm, step = self.open
            self.open = None
            duration = round(max(0.0, self.monotonic() - started), 3)
            step.outcome = outcome
            cm.__exit__(None, None, None)
        case = {
            "id": case_id,
            "plan_id": self.planned[case_id]["id"],
            "layer": "browser",
            "context": self.contexts[case_id],
            "outcome": outcome,
            "failed_step": failed_step,
            "issue": issue,
            "duration_s": duration,
        }
        self.done[case_id] = case
        self.ctx.record(case)

    def close(self, outcome: str) -> None:
        """Every case not recorded gets `outcome` (blocked or missing)."""
        for case_id in self.unrecorded():
            self._finish(case_id, outcome)

    def block_not_ready(self) -> None:
        """Story 5.5 D3: the runs of a context that was not set up."""
        for case_id, context in self.contexts.items():
            if case_id not in self.done and not self.ctx.contexts.ready(context):
                self._finish(case_id, "blocked")

    def results(self) -> list[dict[str, Any]]:
        return [self.done[i] for i in self.planned if i in self.done]


ID = {
    "description": "The case ID from the plan, such as B1, or B1@pl_only for a"
    " run in a company context (a string)."
}


def case_tools(cases: Cases) -> list[Any]:
    """start_case and record_case. Their schemas describe the fields but
    constrain nothing (not even types): the SDK's own validation errors
    would quote the value given. `Cases` checks every field."""
    from claude_agent_sdk import tool

    @tool(
        "start_case",
        "Start a planned browser case: its time runs until record_case.",
        {"type": "object", "properties": {"id": ID}},
    )
    async def start_case(args: dict[str, Any]) -> dict[str, Any]:
        return cases.start(args)

    @tool(
        "record_case",
        "Record the outcome of the started browser case.",
        {
            "type": "object",
            "properties": {
                "id": ID,
                "outcome": {"description": "pass, fail or blocked (a string)."},
                "failed_step": {
                    "description": "The 1-based number of the plan step that "
                    "failed or where you stopped (an integer); null for pass."
                },
                "issue": {
                    "description": "Required for fail, else null: one of "
                    + ", ".join(ISSUES)
                    + "."
                },
            },
        },
    )
    async def record_case(args: dict[str, Any]) -> dict[str, Any]:
        return cases.record(args)

    return [start_case, record_case]


def phase_b_options(options: Any, cases: Cases) -> Any:
    """The runner's options with the case tools as the only tools of its MCP
    server: no `report_progress`, whose free text could carry what the agent
    sees on the clone."""
    from claude_agent_sdk import create_sdk_mcp_server

    from columba.runner import RUNNER_VERSION

    server = create_sdk_mcp_server("columba", RUNNER_VERSION, case_tools(cases))
    tools = [t for t in options.tools or () if not t.startswith("mcp__columba__")]
    return dataclasses.replace(
        options,
        tools=[*tools, *TOOL_NAMES],
        mcp_servers={**options.mcp_servers, "columba": server},
    )


# --- the back office's password ---------------------------------------------


def time_left(ctx: PhaseB) -> float:
    """Seconds before the browser session must end (D5)."""
    stop_at = ctx.deadline - timedelta(seconds=STOP_MARGIN_SECONDS)
    return (stop_at - ctx.clock()).total_seconds()


def set_admin_password(ctx: PhaseB) -> str | None:
    """D6: a random password for the template's admin, set through Odoo on
    the clone. It goes to `odoo-bin shell` in its environment, never in its
    argv or a file. None when it could not be set."""
    password = secrets.token_urlsafe(18)
    args = [
        ctx.python,
        ctx.odoo_bin,
        "shell",
        "-c",
        str(ctx.odoo_conf),
        "-d",
        ctx.db_name,
        "--no-http",
    ]
    env = {**odoo_env(), PASSWORD_ENV: password}
    timeout = min(PASSWORD_TIMEOUT_SECONDS, time_left(ctx))
    try:
        code = ctx.run(
            args,
            ctx.evidence / "admin-password.log",
            timeout,
            env,
            SET_PASSWORD.encode(),
        )
    except (OSError, RuntimeError):
        return None
    return password if code == 0 else None


# --- the message ------------------------------------------------------------

DATASETS = {
    "anonymized": "an anonymized copy of production",
    "fixture": "a fixture database (test data, not production)",
}
CASE_FIELDS = ("id", "title", "website", "start_path", "steps")


def run_as(ctx: PhaseB, context: str | None) -> str | None:
    """Story 5.5 D5: how a run in a company context logs in. The session
    cookie is per host, so the login happens on the case's own host."""
    if context is None:
        return None
    host = (
        "on the host the case runs on (its website's domain, or `localhost`"
        f" for the back office), port {ctx.http_port}, before the first step:"
    )
    login = USERS.get(context)
    if login is not None:
        return (
            f"{host} log in at `/web/login` there with login `{login}` and"
            f" password `{ctx.contexts.passwords.get(login, '')}`, a user"
            " allowed only one company"
        )
    company = ctx.contexts.companies.get(ACTIVE[context])
    return (
        f"{host} log in at `/web/login` there with the back-office admin login"
        " above (both companies allowed), then make company id"
        f" {company} the active one on that host (the company switcher, or the"
        f" `cids` cookie for that host set to `{company}`)"
    )


# Story 5.2 D7: what the agent is told about Connect, by wiring.json's
# `staging` (contract C3). Controller text only.
CONNECT_TEXTS = {
    "staging": (
        "- Connect, Compassion's global API, is staging Connect, a test system"
        " where every call is allowed, writes included: use it freely. Calls"
        " Odoo makes to Connect while it serves a page reach it (the global"
        " child search, a beneficiary summary, the e-commerce hold the"
        " website places when a visitor looks for a child, which runs"
        " inline). Other messages to Connect (sponsorships, gifts, letters)"
        " are queued jobs that do not run during the checks, and letter"
        " images come from addresses this copy cannot reach: a step that"
        " waits for them is `blocked` with that reason, a limit of the test,"
        " not a bug of the pull request. A call to Connect refused on the way"
        " (an error that starts with `Columba:`) is a limit of the test too."
    ),
    "connect_fake": "- Connect, Compassion's global API, is faked.",
}


def connect_text(ctx: PhaseB) -> str:
    return CONNECT_TEXTS.get(
        str(ctx.wiring.get("staging")), CONNECT_TEXTS["connect_fake"]
    )


# Story 5.3 D4: what the agent is told about payments, by wiring.json's
# `payments` (contract C3). Controller text only; a null key says nothing,
# and with both keys null there is no payments section at all.
PAYMENTS_TEXTS = {
    "payu": (
        "- PayU runs on its sandbox, PayU's own test system: a PayU payment"
        " may run to the end with one of PayU's test cards"
        " (https://developers.payu.com/europe/docs/testing/sandbox/"
        "#sandbox-test-cards). The sandbox cannot notify Odoo on this copy:"
        " a payment that stays pending in Odoo after the sandbox payment"
        " succeeded is a limit of the test, not a bug."
    ),
    "postfinance": (
        "- PostFinance has no credentials on this copy: a PostFinance"
        " payment stops where Odoo calls PostFinance. A case that cannot get"
        " past that point is `blocked` with that reason, a limit of the"
        " test, not a bug."
    ),
}


# The `payments` value each line is told for (contract C3).
PAYMENTS_EXPECTED = {"payu": "sandbox", "postfinance": "no_credentials"}


def payments_text(ctx: PhaseB) -> str:
    """The `payments` lines of the message, in contract order; empty when no
    key holds its enum (contract C3)."""
    payments = ctx.wiring.get("payments")
    if not isinstance(payments, dict):
        return ""
    return "\n".join(
        text
        for module, text in PAYMENTS_TEXTS.items()
        if payments.get(module) == PAYMENTS_EXPECTED[module]
    )


def message(ctx: PhaseB, password: str | None, cases: Cases | None = None) -> str:
    """The template filled with the frozen plan's cases (each run not yet
    recorded, story 5.5), the port, the dataset, the login and the wiring;
    nothing else. A field left empty takes its line with it."""
    from columba.runner import load_agent

    _, text = load_agent(ctx.paths.agents / TEMPLATE)
    cases = cases or Cases(ctx)
    planned = []
    for case_id in cases.unrecorded():
        check = cases.planned[case_id]
        item = {k: check[k] for k in CASE_FIELDS if k in check}
        item["id"] = case_id
        if (how := run_as(ctx, cases.contexts[case_id])) is not None:
            item["run_as"] = how
        planned.append(item)
    block = json.dumps(planned, indent=2, ensure_ascii=False).replace("</", "<\\/")
    if password is None:
        login = (
            "no back-office login is available on this copy: setting up the "
            "admin login failed or timed out. A case that needs the back "
            "office is `blocked` at its first step there."
        )
    else:
        login = (
            f"log in at `http://localhost:{ctx.http_port}/web/login` with "
            f"login `{ADMIN_LOGIN}` and password `{password}`."
        )
    fields = {
        "port": str(ctx.http_port),
        "dataset": DATASETS.get(str(ctx.job.dataset), DATASETS["fixture"]),
        "login": login,
        "connect": connect_text(ctx),
        "payments": payments_text(ctx),
        "cases": block,
    }
    for name, value in fields.items():
        if not value:
            text = text.replace("{{" + name + "}}\n", "")
        text = text.replace("{{" + name + "}}", value)
    return text


def reminder(ids: list[str]) -> str:
    return (
        "These planned browser cases are not recorded: "
        + ", ".join(ids)
        + ". Record each one now with start_case and record_case: a case you "
        "cannot finish is blocked at the step where it stopped. Do not run "
        "anything else."
    )


# --- the session --------------------------------------------------------------


def run(ctx: PhaseB) -> list[dict[str, Any]]:
    """The browser checks; returns the cases (each also given to
    `ctx.record` the moment it is recorded)."""
    cases = Cases(ctx)
    if not cases.planned:
        return []
    cases.block_not_ready()
    if not cases.unrecorded():
        return cases.results()
    if ctx.agent is None or ctx.agent.session_id is None:
        cases.close("blocked")
        return cases.results()
    with ctx.phase("browser") as step:
        if time_left(ctx) <= 0:  # past the cutoff: not even the password
            step.outcome = "timeout"
            cases.close("blocked")
            return cases.results()
        (ctx.evidence / "browser").mkdir(parents=True, exist_ok=True)
        password = set_admin_password(ctx)
        try:
            step.outcome = asyncio.run(
                session(ctx, cases, message(ctx, password, cases))
            )
        except Exception:  # noqa: BLE001 - the cases left are blocked
            step.outcome = "failed"
        cases.close("blocked")
    return cases.results()


async def session(ctx: PhaseB, cases: Cases, first: str) -> str:
    """The phase A session, resumed, with the case tools. Returns the
    `browser` step's outcome: ok, timeout or failed."""
    agent = ctx.agent
    assert agent is not None
    options = phase_b_options(agent.options(agent.session_id), cases)

    def left() -> float:
        return time_left(ctx)

    if left() <= 0:
        return "timeout"
    async with agent.client_factory(options) as client:
        outcome = await _turn(client, first, agent.record, left())
        missing = cases.unrecorded()
        if outcome != "ok" or not missing:
            return outcome
        if left() <= 0:
            return "timeout"
        outcome = await _turn(client, reminder(missing), agent.record, left())
        if outcome == "ok":
            cases.close("missing")
    return outcome


async def _turn(client: Any, prompt: str, record: Any, timeout: float) -> str:
    """One message and its response within `timeout` seconds: ok, timeout
    (the session is then interrupted) or failed (an error result)."""
    from claude_agent_sdk import ResultMessage, SystemMessage

    failed = False

    async def consume() -> None:
        nonlocal failed
        await client.query(prompt)
        async for message in client.receive_response():
            if isinstance(message, SystemMessage) and message.subtype == "init":
                record.on_init(message.data)
            elif isinstance(message, ResultMessage):
                record.on_result(message)
                failed = bool(message.is_error)

    try:
        await asyncio.wait_for(consume(), timeout=max(0.0, timeout))
    except TimeoutError:
        with contextlib.suppress(Exception):
            await asyncio.wait_for(client.interrupt(), INTERRUPT_SECONDS)
        return "timeout"
    return "failed" if failed else "ok"
