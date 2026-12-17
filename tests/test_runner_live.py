"""Story 7.5: the live session in the runner (D1, D1b, D4), with a fake
Agent SDK client: one session, the wrap-up, the final turn, corrections,
the result files' schema hook and the session's end."""

from __future__ import annotations

import asyncio
import copy
import dataclasses
import json
import shutil
from pathlib import Path

import pytest
from claude_agent_sdk import (
    HookMatcher,
    SystemMessage,
    TaskNotificationMessage,
    TaskStartedMessage,
)

from columba import checkpoint as cp
from columba import session
from columba.controller.launcher import AGENTS_DIR
from columba.runner import Paths, build_options, live, load_job, output_hook
from columba.runner.checkpoint import Watcher
from tests.test_runner import PROXY_ENV, SESSION, init_message, result_message

SAMPLES = Path("columba/schemas")
HEAD = "0123456789abcdef0123456789abcdef01234567"
BASE = "b" * 40


def sample(name: str) -> dict:
    return json.loads((SAMPLES / name).read_text())


NOTES = sample("notes-sample.json")
FINDINGS = sample("findings-v6-sample.json")
for _item in FINDINGS["findings"]:
    _item["verified"] = {"state": "read", "how": None, "cases": []}

JOB = {
    "review_id": "site-12-aaaaaaa-20261119T101500Z-0badcafe",
    "owner": "acme",
    "repo": "site",
    "pr": 12,
    "title": "A title",
    "base_ref": "18.0",
    "base_sha": BASE,
    "head_sha": HEAD,
    "model": "claude-opus-5-5",
    "background_model": "claude-haiku-5-5",
    "retention_days": 365,
    "effort": "high",
    "plugin_dirs": [],
    "env": "/review/env/env.json",
    "companions": [],
    "databases": ["anon", "scratch"],
    "attempt": 1,
    "target_minutes": 60,
    "final_turn_minutes": 15,
    "final_turn_max_output_tokens": 8000,
}


@pytest.fixture
def paths(tmp_path) -> Paths:
    review = tmp_path / "review"
    for sub in ("out", "session", "env", "companions"):
        (review / sub).mkdir(parents=True)
    (review / "job.json").write_text(json.dumps(JOB))
    env = sample("env-sample.json")
    env["changed_modules"] = {}  # no declared check needed
    (review / "env" / session.ENV_JSON).write_text(json.dumps(env))
    return Paths(review=review, agents=AGENTS_DIR)


def write_files(out: Path, *, coherent: bool = True, checks: bool = False) -> None:
    """The result files; their required checks (R1, R2, never met: no
    e2e.json) only with `checks`, which asks for check turns."""
    notes = NOTES if checks else {**NOTES, "required_checks": []}
    (out / session.NOTES).write_text(json.dumps(notes))
    findings = copy.deepcopy(FINDINGS)
    if not coherent:
        findings["head_sha"] = "f" * 40  # another head than notes.json's
    (out / session.FINDINGS).write_text(json.dumps(findings))


class Turn:
    """What the fake session does on one query."""

    def __init__(self, *, write=None, hang=False, error=False, on_query=None):
        self.write = write  # callable(out)
        self.hang = hang  # until interrupted
        self.error = error  # an API error result (a refused call)
        self.on_query = on_query


class Sessions:
    """A fake ClaudeSDKClient factory playing one Turn per client."""

    def __init__(self, paths: Paths, turns: list[Turn]):
        self.paths = paths
        self.turns = list(turns)
        self.options: list = []
        self.prompts: list[str] = []
        self.log: list[str] = []

    def __call__(self, options):
        self.options.append(options)
        return FakeClient(self, self.turns.pop(0), options)


class FakeClient:
    def __init__(self, sessions: Sessions, turn: Turn, options):
        self.s = sessions
        self.turn = turn
        self.final = options.env["CLAUDE_CODE_MAX_OUTPUT_TOKENS"] == "8000"
        self.interrupted = asyncio.Event()

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        self.s.log.append("exit")
        phases = self.s.paths.out / "phases.jsonl"
        # the final_turn phase is never recorded while the session's CLI runs
        assert (
            self.final or not phases.exists() or "final_turn" not in phases.read_text()
        )

    async def query(self, prompt):
        self.s.prompts.append(prompt)
        if self.turn.on_query:
            self.turn.on_query()
        if self.turn.write:
            self.turn.write(self.s.paths.out)

    async def receive_response(self):
        yield init_message()
        if self.turn.hang:
            await self.interrupted.wait()
            self.s.log.append("interrupted result")
        yield result_message(
            is_error=self.turn.error, api_error_status=403 if self.turn.error else None
        )

    def receive_messages(self):
        return self.receive_response()

    async def interrupt(self):
        self.s.log.append("interrupt")
        self.interrupted.set()

    async def get_mcp_status(self):
        return {}


class Bring:
    def __init__(self, *args):
        self.started = self.stopped = 0

    def start(self):
        self.started += 1

    def stop(self, timeout):
        self.stopped += 1


def run(paths, sessions, tmp_path, **kwargs):
    job = load_job(paths.job)
    stopped: list[str] = []
    state = tmp_path / "state"
    (state / "holds").mkdir(parents=True)
    (state / "holds" / "anon.json").write_text("{}")
    bring = Bring()
    runner = live.Live(
        job,
        paths,
        client_factory=sessions,
        environ=PROXY_ENV,
        bringup_factory=lambda env, out: bring,
        stop_server=stopped.append,
        state_dir=state,
        wrap_poll=0.01,
        watcher_poll=0.01,
        **kwargs,
    )
    code = asyncio.run(runner.run())
    record = json.loads((paths.out / "run.json").read_text())
    return code, record, stopped, state, bring


def phases_of(paths: Paths) -> list[str]:
    path = paths.out / "phases.jsonl"
    if not path.exists():
        return []
    return [json.loads(line)["phase"] for line in path.read_text().splitlines()]


def test_the_live_job_reads_attempt_env_and_limits(paths):
    job = load_job(paths.job)
    assert job.attempt == 1
    assert job.databases == ("anon", "scratch")
    assert (job.target_minutes, job.final_turn_minutes) == (60, 15)
    assert job.final_turn_max_output_tokens == 8000


def test_one_session_that_completes_needs_no_final_turn(paths, tmp_path):
    sessions = Sessions(paths, [Turn(write=write_files)])
    code, record, stopped, state, bring = run(paths, sessions, tmp_path)
    assert code == 0 and record["outcome"] == "ok"
    assert len(sessions.options) == 1  # one session, one message
    assert sessions.prompts[0].startswith("Review pull request site#12")
    assert phases_of(paths) == []
    assert record["final_turn"] is None
    # D1b: the holds cleared, every detached server stopped
    assert not (state / "holds").exists()
    assert stopped == ["anon", "scratch"]
    assert bring.started == 1 and bring.stopped >= 1
    # the watcher took the last checkpoint
    assert session.current_checkpoint(paths.out) is not None


def test_the_rules_plugins_commit_is_in_the_run_record(paths, tmp_path):
    commit = "c" * 40
    paths.job.write_text(json.dumps({**JOB, "plugins_commit": commit}))
    sessions = Sessions(paths, [Turn(write=write_files)])
    _, record, *_ = run(paths, sessions, tmp_path)
    assert record["tool_versions"]["rules-plugins"] == commit


def test_a_new_session_holds_with_its_own_session_id(paths, tmp_path):
    sessions = Sessions(paths, [Turn(write=write_files)])
    run(paths, sessions, tmp_path)
    (options,) = sessions.options
    assert options.session_id and options.resume is None
    assert options.env["ODOO_ENV_HOLDER"] == options.session_id
    assert options.env["BASH_DEFAULT_TIMEOUT_MS"] == "1800000"


def test_wrap_up_by_time_interrupts_then_runs_the_final_turn(paths, tmp_path):
    env = paths.env

    def wrap_up():
        (env / session.WRAP_UP).write_text("")

    def final_open():
        (env / session.FINAL_OPEN).write_text("")

    def before_final():
        # the phase is recorded after the interrupt returned and the CLI
        # ended; the controller then opens the reserve
        assert phases_of(paths) == ["final_turn"]
        assert sessions.log == ["interrupt", "interrupted result", "exit"]

    sessions = Sessions(
        paths,
        [
            Turn(on_query=wrap_up, hang=True),
            Turn(on_query=before_final, write=write_files),
        ],
    )
    final_open()  # the supervisor's answer, already there
    code, record, *_ = run(paths, sessions, tmp_path)
    assert code == 0 and record["final_turn"] == "done"
    first, final = sessions.options
    assert sessions.prompts[1] == session.FINAL_TURN_MESSAGE
    # the same session, resumed, with the output capped and no web search
    assert final.resume == first.session_id and final.session_id is None
    assert final.env["CLAUDE_CODE_MAX_OUTPUT_TOKENS"] == "8000"
    assert "WebSearch" not in final.tools and final.disallowed_tools == ["WebSearch"]
    # M2: the ordinary session's output has its own, higher cap
    assert first.env["CLAUDE_CODE_MAX_OUTPUT_TOKENS"] == "32000"
    assert "WebSearch" in first.tools


def test_a_refused_call_ends_the_session_and_the_final_turn_follows(paths, tmp_path):
    """Wrap-up by final_due: the proxy refuses the call, the turn ends with
    an API error, the final turn follows once the reserve is open."""
    (paths.env / session.FINAL_OPEN).write_text("")
    sessions = Sessions(paths, [Turn(error=True), Turn(write=write_files)])
    code, record, *_ = run(paths, sessions, tmp_path)
    assert code == 0 and record["final_turn"] == "done"
    assert phases_of(paths) == ["final_turn"]
    assert sessions.prompts[1] == session.FINAL_TURN_MESSAGE


def test_without_final_open_the_final_turn_is_skipped(paths, tmp_path):
    def wrap_up():
        write_files(paths.out)
        (paths.env / session.WRAP_UP).write_text("")

    sessions = Sessions(paths, [Turn(on_query=wrap_up, hang=True)])
    code, record, *_ = run(paths, sessions, tmp_path, final_open_wait=0.05)
    assert record["final_turn"] == "skipped"
    assert len(sessions.options) == 1  # no call the proxy would refuse
    assert phases_of(paths) == ["final_turn"]
    assert session.current_checkpoint(paths.out) is not None  # it stands


def test_incoherent_files_get_corrections(paths, tmp_path):
    sessions = Sessions(
        paths,
        [
            Turn(write=lambda out: write_files(out, coherent=False)),
            Turn(write=write_files),
        ],
    )
    code, record, *_ = run(paths, sessions, tmp_path)
    assert code == 0 and record["corrections"] == 1
    assert "head_sha" in sessions.prompts[1]
    assert sessions.options[1].resume == sessions.options[0].session_id


def rewritten(paths):
    """A job after a rebase, whose previous review had FINDINGS."""
    paths.previous.mkdir()
    archive = {**FINDINGS, "head_sha": "c" * 40}
    (paths.previous / session.FINDINGS).write_text(json.dumps(archive))
    full = {"since": "c" * 40, "findings_path": "x", "areas": []}
    paths.job.write_text(json.dumps({**JOB, "triage": {"full_review": full}}))
    items = [
        {"title": i["title"], "status": "still_present"} for i in FINDINGS["findings"]
    ]
    return {"head_sha": "c" * 40, "findings": items}


def with_previous(previous):
    def write(out):
        write_files(out)
        data = json.loads((out / session.FINDINGS).read_text())
        (out / session.FINDINGS).write_text(json.dumps({**data, "previous": previous}))

    return write


def test_findings_written_through_the_shell_are_corrected_too(paths, tmp_path):
    """Gate 8.7, 2: no Write hook sees them. The set without `previous` is
    no checkpoint, and the session is told why while it can correct it."""
    previous = rewritten(paths)
    taken = []

    def correct(out):
        taken.append(session.current_checkpoint(out))
        with_previous(previous)(out)

    sessions = Sessions(paths, [Turn(write=write_files), Turn(write=correct)])
    code, record, *_ = run(paths, sessions, tmp_path)
    assert code == 0 and record["corrections"] == 1
    assert "previous: required" in sessions.prompts[1]
    assert taken == [None]
    assert session.current_checkpoint(paths.out) is not None


def test_a_set_never_corrected_leaves_the_last_valid_checkpoint(paths, tmp_path):
    """ADR 0011: the review then publishes that one, as unfinished."""
    previous = rewritten(paths)
    bad = {**previous, "findings": previous["findings"][1:]}

    def first(out):
        with_previous(previous)(out)
        Watcher(
            out,
            attempt=1,
            env_path=paths.env / session.ENV_JSON,
            previous=cp.read_previous(load_job(paths.job).triage, paths.previous),
        ).poll()
        with_previous(bad)(out)

    turns = [Turn(write=first)] + [Turn()] * session.MAX_CORRECTIONS
    code, *_ = run(paths, Sessions(paths, turns), tmp_path)
    assert code == 3
    kept = session.current_checkpoint(paths.out) / session.FINDINGS
    assert json.loads(kept.read_text())["previous"] == previous


def test_corrections_are_bounded(paths, tmp_path):
    bad = Turn(write=lambda out: write_files(out, coherent=False))
    sessions = Sessions(paths, [bad, *(Turn() for _ in range(session.MAX_CORRECTIONS))])
    code, record, *_ = run(paths, sessions, tmp_path)
    assert code == 3 and record["outcome"] == "invalid_findings"
    assert record["corrections"] == session.MAX_CORRECTIONS
    assert len(sessions.options) == 1 + session.MAX_CORRECTIONS
    assert phases_of(paths) == []


def test_the_final_turn_gets_its_own_corrections(paths, tmp_path):
    (paths.env / session.FINAL_OPEN).write_text("")
    sessions = Sessions(
        paths,
        [
            Turn(error=True),
            Turn(write=lambda out: write_files(out, coherent=False)),
            Turn(write=write_files),
        ],
    )
    code, record, *_ = run(paths, sessions, tmp_path)
    assert code == 0 and record["corrections"] == 1
    assert record["final_turn"] == "done"
    final = sessions.options[2]
    assert final.env["CLAUDE_CODE_MAX_OUTPUT_TOKENS"] == "8000"  # same window


def test_the_resumed_attempt_resumes_the_session_with_the_rebuilt_message(
    paths, tmp_path
):
    data = {**JOB, "attempt": 2, "resume_session": SESSION}
    data["carried_invocations"] = ["a1:T1"]
    paths.job.write_text(json.dumps(data))
    sessions = Sessions(paths, [Turn(write=write_files)])
    code, record, *_ = run(paths, sessions, tmp_path)
    assert code == 0
    assert sessions.prompts == [live.RESUME_MESSAGE]
    (options,) = sessions.options
    assert options.resume == SESSION and options.env["ODOO_ENV_HOLDER"] == SESSION


def test_no_proxy_no_session(paths, tmp_path):
    sessions = Sessions(paths, [])
    job = load_job(paths.job)
    runner = live.Live(
        job, paths, client_factory=sessions, environ={}, state_dir=tmp_path
    )
    assert asyncio.run(runner.run()) == 4
    assert sessions.options == []


# --- build_options and the hook -------------------------------------------------


def test_the_e2e_tester_is_offered_with_its_own_effort(paths, tmp_path):
    agents = tmp_path / "agents"
    shutil.copytree(AGENTS_DIR, agents)
    tester = (agents / "e2e-tester.md").read_text()
    lines = [line for line in tester.splitlines() if not line.startswith("effort:")]
    without = "\n".join(lines) + "\n"
    (agents / "e2e-tester.md").write_text(
        without.replace("model: opus\n", "model: opus\neffort: medium\n", 1)
    )
    job = load_job(paths.job)
    options = build_options(job, Paths(paths.review, agents), context7=False)
    assert options.agents["e2e-tester"].effort == "medium"
    assert options.agents["code-reviewer"].effort == "high"
    # a file without an effort takes the job's
    (agents / "e2e-tester.md").write_text(without)
    options = build_options(job, Paths(paths.review, agents), context7=False)
    assert options.agents["e2e-tester"].effort == "high"


def test_each_companion_tree_is_a_safe_directory(paths):
    for tree in ("head", "base", "merged"):
        (paths.companions / "compassion-accounting" / tree).mkdir(parents=True)
    (paths.companions / "tools" / "head").mkdir(parents=True)
    options = build_options(load_job(paths.job), paths, context7=False)
    env = options.env
    values = [env[f"GIT_CONFIG_VALUE_{i}"] for i in range(int(env["GIT_CONFIG_COUNT"]))]
    assert values == [
        "/review/companions/compassion-accounting/head",
        "/review/companions/compassion-accounting/base",
        "/review/companions/compassion-accounting/merged",
        "/review/companions/tools/head",
    ]
    assert {env[f"GIT_CONFIG_KEY_{i}"] for i in range(4)} == {"safe.directory"}


def test_the_hook_is_on_write_and_edit(paths):
    options = build_options(load_job(paths.job), paths, context7=False)
    (matcher,) = options.hooks["PostToolUse"]
    assert isinstance(matcher, HookMatcher) and matcher.matcher == "Write|Edit"


def hook(paths, file_path: str, job=None) -> dict:
    data = {
        "hook_event_name": "PostToolUse",
        "tool_name": "Write",
        "tool_input": {"file_path": file_path},
        "cwd": str(paths.review),
    }
    return asyncio.run(output_hook(paths, job)(data, "tool-1", {"signal": None}))


def test_the_hook_answers_schema_errors_by_path_never_value(paths):
    out = paths.out
    secret = "SECRET-VALUE-123"
    (out / session.NOTES).write_text(json.dumps({**NOTES, "now": 5, "x": secret}))
    answer = hook(paths, str(out / session.NOTES))
    assert answer["decision"] == "block"
    assert "now" in answer["reason"] and secret not in answer["reason"]
    assert answer["hookSpecificOutput"]["hookEventName"] == "PostToolUse"
    (out / session.NOTES).write_text(json.dumps(NOTES))
    assert hook(paths, str(out / session.NOTES)) == {}
    # findings must be version 6
    old = {**FINDINGS, "schema_version": 5}
    (out / session.FINDINGS).write_text(json.dumps(old))
    assert hook(paths, str(out / session.FINDINGS))["decision"] == "block"
    # other files are not its business
    assert hook(paths, str(out / "scratch.json")) == {}
    assert hook(paths, "/review/head/notes.json") == {}
    (out / session.E2E).write_text("{")
    assert "not valid JSON" in hook(paths, "out/e2e.json")["reason"]


def test_the_hook_says_what_the_controller_would_refuse_of_the_previous(paths):
    """Story 8.7 D3, D4: while the agent can still correct it."""
    path = paths.out / session.FINDINGS
    target = str(path)
    previous = [
        {"title": item["title"], "status": "declined", "reason": "SECRET"}
        for item in FINDINGS["findings"]
    ]
    paths.previous.mkdir()
    (paths.previous / session.FINDINGS).write_text(json.dumps(FINDINGS))
    full = {"since": FINDINGS["head_sha"], "findings_path": "x"}
    job = dataclasses.replace(load_job(paths.job), triage={"full_review": full})

    def answer(**changes):
        path.write_text(json.dumps({**FINDINGS, **changes}))
        return hook(paths, target, job).get("reason", "")

    assert "previous: required" in answer()
    told = answer(previous={"head_sha": FINDINGS["head_sha"], "findings": previous})
    assert "never declined" in told and "needs an answer" in told
    assert "SECRET" not in told
    for item in previous:
        item |= {"status": "fixed"}
    assert "also in findings" in answer(
        previous={"head_sha": FINDINGS["head_sha"], "findings": previous}
    )
    assert not answer(
        findings=[], previous={"head_sha": FINDINGS["head_sha"], "findings": previous}
    )


# --- subagents and background tasks still running at the result -------------------


class Round:
    """One turn of a scripted client, up to its result: the tasks the stream
    reports, the Stop hook's list of (id, status) (None: the hook gives
    none; an id `a…` is a subagent, `s…` a shell), the files, the CLI's
    session state after the result (None: it reports none)."""

    def __init__(
        self,
        *,
        started=(),
        ended=(),
        stop=None,
        write=None,
        on=None,
        state=None,
        active_for=0,
    ):
        self.started, self.ended = started, ended
        self.stop, self.write, self.on, self.state = stop, write, on, state
        self.active_for = active_for


class Scripted:
    """A fake ClaudeSDKClient factory: one client playing its rounds in
    order, whoever started the turn; with none left, it is silent until
    interrupted."""

    def __init__(self, paths: Paths, rounds: list[Round], later=()):
        self.paths = paths
        self.rounds = list(rounds)
        self.later = list(later)  # the rounds of the next clients
        self.clients = 0
        self.prompts: list[str] = []
        self.options: list = []
        self.log: list[str] = []

    def __call__(self, options):
        self.clients += 1
        self.options.append(options)
        rounds = self.rounds if self.clients == 1 else self.later
        return ScriptedClient(self, options, rounds)


class ScriptedClient:
    def __init__(self, script: Scripted, options, rounds: list[Round]):
        self.script = script
        self.options = options
        self.rounds = rounds
        self.interrupted = asyncio.Event()

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        pass

    async def query(self, prompt):
        self.script.prompts.append(prompt)

    async def receive_messages(self):
        yield init_message()
        while self.rounds:
            async for message in self.play(self.rounds.pop(0)):
                yield message
        await self.interrupted.wait()
        self.script.log.append("interrupted result")
        yield result_message()

    async def play(self, turn: Round):
        if turn.state:  # a CLI that reports its state: the turn under way
            yield self.state("running")
        if turn.active_for:
            await asyncio.sleep(turn.active_for)
        for task_id, kind in turn.started:
            yield TaskStartedMessage(
                subtype="task_started",
                data={},
                task_id=task_id,
                description="a description",
                uuid="u",
                session_id=SESSION,
                task_type=kind,
            )
        for task_id in turn.ended:
            yield TaskNotificationMessage(
                subtype="task_notification",
                data={},
                task_id=task_id,
                status="completed",
                output_file="/tmp/x",
                summary="done",
                uuid="u",
                session_id=SESSION,
            )
        if turn.write:
            turn.write(self.script.paths.out)
        if turn.on:
            turn.on()
        if turn.stop is not None:
            data = {
                "hook_event_name": "Stop",
                "stop_hook_active": False,
                "background_tasks": [
                    {"id": i, "status": status, "description": "d"}
                    | (
                        {"type": "subagent", "agent_type": "e2e-tester"}
                        if i.startswith("a")
                        else {"type": "shell", "command": "sleep"}
                    )
                    for i, status in turn.stop
                ],
            }
            for matcher in self.options.hooks["Stop"]:
                for hook in matcher.hooks:
                    await hook(data, None, None)
        yield result_message()
        if turn.state:
            yield self.state(turn.state)

    @staticmethod
    def state(state):
        return SystemMessage(
            subtype="session_state_changed",
            data={"type": "system", "subtype": "session_state_changed", "state": state},
        )

    async def interrupt(self):
        self.script.log.append("interrupt")
        self.interrupted.set()

    async def get_mcp_status(self):
        return {}


def progress_steps(paths: Paths) -> list[dict]:
    path = paths.out / "progress.jsonl"
    return [json.loads(line) for line in path.read_text().splitlines()]


def wait_events(paths: Paths) -> list[dict]:
    path = paths.out / "phases.jsonl"
    if not path.exists():
        return []
    events = [json.loads(line) for line in path.read_text().splitlines()]
    return [e for e in events if e["phase"] == "wait_tasks"]


def test_a_result_with_a_running_tester_holds_the_session_and_waits(paths, tmp_path):
    script = Scripted(
        paths,
        [
            # the orchestrator starts the tester in the background and ends
            Round(started=[("a1", "local_agent")], stop=[("a1", "running")]),
            # its answer to the wait message: one line, the tester still runs
            Round(stop=[("a1", "running")]),
            # the CLI's own turn once the tester ended: results used
            Round(ended=["a1"], stop=[], write=write_files),
        ],
    )
    code, record, *_ = run(paths, script, tmp_path)
    assert code == 0 and record["outcome"] == "ok"
    assert script.clients == 1  # the same client: the tester lives in its CLI
    assert len(script.prompts) == 2  # told once, never again for the same task
    assert script.prompts[1] == live.wait_message({"a1": "e2e-tester"})
    assert "1 subagent or background task" in script.prompts[1]
    assert "(e2e-tester)" in script.prompts[1]
    assert not script.rounds
    (event,) = wait_events(paths)
    assert event["outcome"] == "ok"
    assert {"step": "wait_tasks", "tasks": "1"}.items() <= progress_steps(paths)[
        -1
    ].items()


def test_no_running_task_no_wait(paths, tmp_path):
    script = Scripted(paths, [Round(stop=[("a1", "completed")], write=write_files)])
    code, record, *_ = run(paths, script, tmp_path)
    assert code == 0 and record["outcome"] == "ok"
    assert len(script.prompts) == 1
    assert wait_events(paths) == []


def test_the_waits_are_bounded(paths, tmp_path):
    """Each result leaves a new task running: at most MAX_WAITS messages,
    then the session ends as before."""
    rounds = [
        Round(stop=[(f"a{n}", "running")], write=write_files)
        for n in range(live.MAX_WAITS + 1)
    ]
    script = Scripted(paths, rounds)
    code, record, *_ = run(paths, script, tmp_path)
    assert code == 0
    assert len(script.prompts) == 1 + live.MAX_WAITS
    assert not script.rounds
    (event,) = wait_events(paths)
    assert event["outcome"] == "skipped"


def test_no_wait_once_the_wrap_up_is_due(paths, tmp_path):
    def wrap_up():
        (paths.env / session.WRAP_UP).write_text("")

    script = Scripted(
        paths, [Round(stop=[("a1", "running")], write=write_files, on=wrap_up)]
    )
    code, record, *_ = run(paths, script, tmp_path)
    assert code == 0 and record["final_turn"] is None
    assert len(script.prompts) == 1


def test_without_the_stop_hook_list_the_stream_decides(paths, tmp_path):
    script = Scripted(
        paths,
        [
            Round(started=[("b1", "local_bash")]),
            Round(ended=["b1"], write=write_files),
        ],
    )
    code, *_ = run(paths, script, tmp_path)
    assert code == 0
    assert len(script.prompts) == 2 and "(local_bash)" in script.prompts[1]


def test_the_stop_hook_list_wins_over_the_stream(paths, tmp_path):
    """A task the stream never saw end, which the CLI no longer lists as
    running (a foreground subagent), holds nothing."""
    script = Scripted(
        paths, [Round(started=[("a1", "local_agent")], stop=[], write=write_files)]
    )
    run(paths, script, tmp_path)
    assert len(script.prompts) == 1


def test_the_options_carry_the_stop_hook(paths):
    runner = live.Live(
        load_job(paths.job), paths, client_factory=None, environ=PROXY_ENV
    )
    options = runner.options()
    assert [m.hooks for m in options.hooks["Stop"]] == [[runner.on_stop]]
    assert "PostToolUse" in options.hooks


def test_the_session_reports_its_state(paths):
    runner = live.Live(
        load_job(paths.job), paths, client_factory=None, environ=PROXY_ENV
    )
    assert runner.options().env["CLAUDE_CODE_EMIT_SESSION_STATE_EVENTS"] == "1"


def test_a_result_is_final_only_once_the_cli_is_idle(paths, tmp_path):
    """The tester ends during the orchestrator's last call: the Stop hook
    lists nothing running, but the CLI owes the turn with its report."""
    script = Scripted(
        paths,
        [
            Round(stop=[("a1", "completed")], state="running"),
            Round(ended=["a1"], stop=[], write=write_files, state="idle"),
        ],
    )
    code, record, *_ = run(paths, script, tmp_path)
    assert code == 0 and record["outcome"] == "ok"
    assert not script.rounds  # the follow-up turn was read
    assert len(script.prompts) == 1


def test_a_shell_that_never_ends_holds_the_session_only_so_long(paths, tmp_path):
    script = Scripted(
        paths,
        [
            Round(stop=[("s1", "running")], write=write_files, state="idle"),
            # its one-line answer; then nothing, the shell never ends
            Round(stop=[("s1", "running")], state="idle"),
        ],
    )
    code, record, *_ = run(paths, script, tmp_path, shell_wait=0.2)
    assert code == 0 and record["outcome"] == "ok"
    assert record["final_turn"] is None
    assert len(script.prompts) == 2 and "(shell)" in script.prompts[1]
    assert not script.rounds
    (event,) = wait_events(paths)
    assert event["outcome"] == "timeout"
    assert "interrupt" not in script.log


def test_recovery_resumes_polling_and_active_time_does_not_use_the_idle_limit(
    paths, tmp_path
):
    script = Scripted(
        paths,
        [
            Round(stop=[("s1", "running")], state="idle", write=write_files),
            Round(stop=[("s1", "running")], state="idle", active_for=0.3),
            Round(ended=["s1"], stop=[], state="idle", write=write_files),
        ],
    )
    code, record, *_ = run(paths, script, tmp_path, shell_wait=0.2)
    assert "every 3 to 4 minutes" in script.prompts[1]
    assert "wrap-up" in script.prompts[1]
    assert code == 0 and record["outcome"] == "ok"
    assert not script.rounds
    (event,) = wait_events(paths)
    assert event["outcome"] == "ok"


def test_a_shell_beside_a_running_tester_does_not_cut_the_tester(paths, tmp_path):
    script = Scripted(
        paths,
        [
            Round(stop=[("a1", "running"), ("s1", "running")], state="idle"),
            Round(stop=[("a1", "running"), ("s1", "running")], state="idle"),
            Round(
                ended=["a1"], stop=[("s1", "running")], write=write_files, state="idle"
            ),
            Round(stop=[("s1", "running")], state="idle"),
        ],
    )
    # by the tester's end the shells' time is long gone: the session ends
    code, record, *_ = run(paths, script, tmp_path, shell_wait=0.0)
    assert code == 0 and record["outcome"] == "ok"
    assert len(script.prompts) == 2
    assert len(script.rounds) == 1  # ended at the tester's report turn
    (event,) = wait_events(paths)
    assert event["outcome"] == "timeout"


def test_the_wrap_up_during_a_wait_interrupts_then_the_final_turn(paths, tmp_path):
    def wrap_up():
        (paths.env / session.WRAP_UP).write_text("")

    (paths.env / session.FINAL_OPEN).write_text("")
    script = Scripted(
        paths,
        [
            Round(stop=[("a1", "running")], state="idle"),
            # the one-line answer; the tester still runs as the time comes
            Round(stop=[("a1", "running")], state="idle", on=wrap_up),
        ],
        later=[Round(write=write_files, state="idle")],  # the final turn
    )
    code, record, *_ = run(paths, script, tmp_path)
    assert script.log[:2] == ["interrupt", "interrupted result"]
    assert script.clients == 2  # the final turn on a new client
    assert script.prompts[-1] == session.FINAL_TURN_MESSAGE
    assert len(script.prompts) == 3
    events = [
        e["phase"]
        for e in json.loads(
            "[" + ",".join((paths.out / "phases.jsonl").read_text().splitlines()) + "]"
        )
    ]
    assert events == ["wait_tasks", "final_turn"]
    (event,) = wait_events(paths)
    assert event["outcome"] == "timeout"


# --- required checks left open with time to spare ---------------------------------


def write_checks(out: Path) -> None:
    write_files(out, checks=True)


def test_open_required_checks_get_a_turn_at_most_twice(paths, tmp_path):
    sessions = Sessions(paths, [Turn(write=write_checks), Turn(), Turn()])
    code, record, *_ = run(paths, sessions, tmp_path)
    assert code == 0 and record["outcome"] == "ok"
    assert record["final_turn"] is None
    assert len(sessions.options) == 1 + live.MAX_CHECK_TURNS
    for prompt in sessions.prompts[1:]:
        assert prompt.startswith("You still have time")
        assert "- R1: A donation below the minimum amount" in prompt
        assert "- R2: The module's own tests pass" in prompt
        assert "at the base on the same database" in prompt
    # the same session, resumed
    first, *later = sessions.options
    assert all(o.resume == first.session_id for o in later)
    steps = [json.loads(line) for line in (paths.out / "progress.jsonl").open()]
    assert [s["checks"] for s in steps if s["step"] == "required_checks"] == [
        "2",
        "2",
    ]
    assert set(live.open_checks(paths.out, 1)) == {"R1", "R2"}


def test_no_check_turn_without_open_checks(paths, tmp_path):
    sessions = Sessions(paths, [Turn(write=write_files)])
    run(paths, sessions, tmp_path)
    assert len(sessions.prompts) == 1


def test_no_check_turn_once_the_wrap_up_is_due(paths, tmp_path):
    sessions = Sessions(paths, [Turn(write=write_checks), Turn(), Turn()])
    run(paths, sessions, tmp_path)  # the checkpoint, R1 and R2 open
    runner = live.Live(
        load_job(paths.job), paths, client_factory=None, environ=PROXY_ENV
    )
    assert set(runner.open_checks()) == {"R1", "R2"}
    (paths.env / session.WRAP_UP).write_text("")
    assert runner.open_checks() == {}


def test_a_check_turn_cut_by_the_wrap_up_gets_the_final_turn(paths, tmp_path):
    def wrap_up():
        (paths.env / session.WRAP_UP).write_text("")

    (paths.env / session.FINAL_OPEN).write_text("")
    sessions = Sessions(
        paths,
        [Turn(write=write_checks), Turn(on_query=wrap_up, hang=True), Turn()],
    )
    code, record, *_ = run(paths, sessions, tmp_path)
    assert record["final_turn"] == "done"
    assert sessions.prompts[-1] == session.FINAL_TURN_MESSAGE
    assert len(sessions.prompts) == 3


def test_a_resumed_attempt_leaves_checks_on_earlier_records_to_the_controller(
    paths, tmp_path
):
    """R2's case cites attempt 1's records (`a1:T1`), which are not in this
    container: the controller resolves it at collection; only R1 is asked."""
    data = {**JOB, "attempt": 2, "resume_session": SESSION}
    data["carried_invocations"] = ["a1:T1"]
    paths.job.write_text(json.dumps(data))
    e2e = sample("e2e-sample.json")
    case = {**e2e["cases"][0], "test_refs": ["a1:T1"]}
    e2e["cases"] = [case]
    e2e["not_tested"] = []

    def write(out: Path) -> None:
        write_files(out, checks=True)
        (out / session.E2E).write_text(json.dumps(e2e))

    sessions = Sessions(paths, [Turn(write=write), Turn(), Turn()])
    code, record, *_ = run(paths, sessions, tmp_path)
    assert code == 0, record
    assert len(sessions.prompts) == 3
    for prompt in sessions.prompts[1:]:
        assert "- R1:" in prompt and "R2" not in prompt
    assert set(live.open_checks(paths.out, 2)) == {"R1"}
