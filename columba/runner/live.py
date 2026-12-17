"""One live session (story 7.5, ADR 0011): the runner's E7 path.

From minute 0 the bring-up (story 7.4a) prepares the databases and the
checkpoint watcher (`checkpoint.Watcher`) keeps the agent's last coherent
set; meanwhile one Agent SDK session reviews. The session ends in one of
three ways:

- it completes: the result files are checked as a checkpoint, and up to
  `session.MAX_CORRECTIONS` corrections are asked for if they are not
  coherent. A result that comes while subagents or background tasks the
  agent started still run is not the end: the same client stays open (the
  tasks live in its CLI process), the agent is told to wait for them
  (`wait_message`, at most `MAX_WAITS` times) and the runner reads on
  until they have finished and the agent has used their results. A result
  is final only once the CLI reports itself idle (a finished task may still
  owe a turn); background shells and monitors hold the idle session for
  at most `SHELL_WAIT_SECONDS` in all. Active polling runs until the
  commands finish or wrap-up is due;
- the controller writes `/review/env/wrap-up` (time, or the proxy's final
  reserve reached): the session is interrupted, and once the interrupt has
  returned (the CLI process gone: no subagent, no call in flight) the
  runner records the `final_turn` phase;
- it fails (a refused call, the CLI dying): the final turn follows too.

The final turn waits for `/review/env/final-open`, the controller's word
that the proxy has opened the final reserve (at most
`session.FINAL_OPEN_WAIT_SECONDS`; without it there is no final turn and
the last checkpoint stands), then resumes the same session with the output
capped and no web search, sends `session.FINAL_TURN_MESSAGE` and up to
`MAX_CORRECTIONS` corrections. At the end the holds are cleared and every
detached server is stopped.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import shutil
import stat
import subprocess
import uuid
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from claude_agent_sdk import (
    TERMINAL_TASK_STATUSES,
    HookMatcher,
    ResultMessage,
    SystemMessage,
    TaskNotificationMessage,
    TaskStartedMessage,
    TaskUpdatedMessage,
)

from columba import checkpoint as cp
from columba import phases, schemas, session
from columba.runner import (
    SESSION_STEP,
    ClientFactory,
    Job,
    Paths,
    RunRecord,
    _api_code,
    _append_progress,
    _code,
    _error_code,
    _finish,
    _refusal,
    _StderrCounter,
    build_options,
    first_message,
)
from columba.runner.checkpoint import Watcher

WRAP_POLL_SECONDS = 1.0
INTERRUPT_WAIT_SECONDS = 120.0  # for the interrupted turn's result
BRINGUP_STOP_SECONDS = 60.0
ODOO_ENV_STOP_SECONDS = 120
COMPLETE, WRAP_UP, FAILED = "complete", "wrap_up", "failed"
# Messages telling the agent to wait for the subagents and background
# tasks it left running when its turn ended (acceptance of #442, second
# replay: the session ended with the e2e-tester on its first page).
MAX_WAITS = 3
WAIT_STEP = "wait_tasks"  # its progress line, and its phase
# Subagents and workflows are waited for up to the wrap-up: their end wakes
# the session for a turn that brings their results. A background shell or
# monitor may never end: the session waits idle for those at most this
# long in all. Active turns do not spend this allowance.
SHELL_WAIT_SECONDS = 15 * 60
AGENT_TASK_TYPES = frozenset({"subagent", "workflow"})  # Stop hook `type`
AGENT_STREAM_TYPES = frozenset({"local_agent", "local_workflow"})  # task_type
# The CLI reports its session state (`session_state_changed`: running,
# requires_action, idle) in the stream; `idle` is its turn-over signal, after
# any follow-up turn a finished task owed.
STATE_EVENTS_ENV = {"CLAUDE_CODE_EMIT_SESSION_STATE_EVENTS": "1"}
STATE_CHANGED = "session_state_changed"
# Turns that ask the agent to resolve its declared required checks left
# without a clear result, when the session ends with time left (acceptance
# of #443: a session ended at a third of its time with a check unresolved).
MAX_CHECK_TURNS = 2
CHECKS_STEP = "required_checks"  # its progress line
CHECK_WHAT_CHARS = 200
RESUME_MESSAGE = (
    "Columba was interrupted and resumes this review in a new attempt. The"
    " environment was rebuilt: both databases were made again (new role and"
    " passwords in /review/env), no server runs, and your earlier test runs"
    " are named with their attempt (`a1:T3`). Your files in /review/out were"
    " restored from your last checkpoint. Run `odoo-env status`, then"
    " continue from where you stopped; do not redo finished work."
)


def correction_message(problems: list[str]) -> str:
    listed = "\n".join(f"- {p}" for p in problems)
    return (
        "Your files in /review/out (notes.json, findings.json, e2e.json) do"
        " not form a coherent checkpoint. Problems (file/field path:"
        f" constraint):\n{listed}\n\n"
        "Read the schemas again, fix these, and write each corrected file"
        " whole. Do not review again."
    )


def wait_message(running: Mapping[str, str], *, poll_shells: bool = False) -> str:
    """The message that holds the session open for its running tasks; the
    tasks named by their type only (their descriptions are the agent's)."""
    kinds = sorted(set(running.values()))
    count = len(running)
    if count == 1:
        what = "subagent or background task"
    else:
        what = "subagents or background tasks"
    instruction = (
        "Resume polling each background command with bounded tool calls every"
        " 3 to 4 minutes. Keep polling until each command completes or Columba"
        " calls for wrap-up."
        if poll_shells
        else "Reply in one line and stop your turn. Each task's result reaches"
        " you in a new message when it ends."
    )
    return (
        f"Do not end the review yet: {count} {what} you started"
        f" ({', '.join(kinds)}) {'is' if count == 1 else 'are'} still running,"
        f" and ending now would stop them. {instruction} Collect their results, bring"
        " findings.json, notes.json and e2e.json up to date with them, and"
        " end only when none is running."
    )


def checks_message(checks: Mapping[str, str]) -> str:
    listed = "\n".join(f"- {cid}: {what}" for cid, what in checks.items())
    return (
        "You still have time, and these required checks you declared have no"
        f" clear result yet:\n{listed}\n\n"
        "Resolve each one: run what it needs; for a failure you attribute to"
        " the base, run the same test or case at the base on the same"
        " database, or it stays of unknown cause. If you cannot resolve one,"
        " record why in notes.json and in its case. Then bring findings.json,"
        " notes.json and e2e.json up to date and end."
    )


def open_checks(out: Path, attempt: int) -> dict[str, str]:
    """The declared required checks of the current checkpoint without a
    clear result (met), as the controller's report decides it: the
    checkpoint laid out as `collected/` in a temporary directory, then
    `report.load` and `Report.checks`. Empty when there is no checkpoint
    or the report refuses it."""
    import tempfile

    from columba.controller import report

    generation = cp.current(out)
    if generation is None:
        return {}
    # A check whose cases cite an earlier attempt's records (`a1:T3`) is
    # the controller's to resolve at collection: those records are not here.
    earlier = {
        case.get("required_check")
        for case in (generation.files.get(session.E2E) or {}).get("cases", ())
        if cp.referenced_attempts({session.E2E: {"cases": [case]}})
    }
    with tempfile.TemporaryDirectory() as tmp:
        collected = Path(tmp) / "collected"
        records = collected / f"a{attempt}"
        records.mkdir(parents=True)
        for name, data in generation.files.items():
            (collected / name).write_text(json.dumps(data))
        (collected / session.CHECKPOINT_META).write_text(json.dumps(generation.meta))
        (collected / session.REQUIRED).write_text(
            "".join(json.dumps(line) + "\n" for line in generation.required)
        )
        cp.copy_confined(
            out, session.TESTS, records / session.TESTS, report.TESTS_MAX_BYTES
        )
        stop = {"schema_version": 1, "stop": None, "wrap_up": None, "minutes": 0}
        (collected / "stop.json").write_text(json.dumps(stop))
        loaded = report.load(collected, None)
        if isinstance(loaded, report.Refused):
            return {}
        return {
            check.name: str(loaded.declared[check.name].get("what", ""))[
                :CHECK_WHAT_CHARS
            ]
            for check in loaded.checks()
            if check.declared
            and check.state != report.MET
            and check.name not in earlier
        }


def stop_odoo_env(database: str) -> None:
    """`odoo-env stop <db>`: a server `odoo-env serve` detached."""
    with contextlib.suppress(OSError, subprocess.SubprocessError):
        subprocess.run(
            ["odoo-env", "stop", database],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=ODOO_ENV_STOP_SECONDS,
            check=False,
        )


def default_bringup(env_path: Path, out: Path) -> Any:
    from columba.runner.bringup import BringUp

    return BringUp(env_path, out)


class _Null:
    def start(self) -> None:
        pass

    def stop(self, timeout: float) -> None:
        pass


class Live:
    """One live session's run, with its collaborators injectable."""

    def __init__(
        self,
        job: Job,
        paths: Paths,
        *,
        client_factory: ClientFactory,
        environ: Mapping[str, str],
        bringup_factory: Callable[[Path, Path], Any] | None = None,
        stop_server: Callable[[str], None] = stop_odoo_env,
        state_dir: Path | None = None,
        wrap_poll: float = WRAP_POLL_SECONDS,
        final_open_wait: float = session.FINAL_OPEN_WAIT_SECONDS,
        interrupt_wait: float = INTERRUPT_WAIT_SECONDS,
        shell_wait: float = SHELL_WAIT_SECONDS,
        watcher_poll: float = session.CHECKPOINT_POLL_SECONDS,
    ) -> None:
        self.job = job
        self.paths = paths
        self.client_factory = client_factory
        self.environ = environ
        self.bringup_factory = bringup_factory or default_bringup
        self.stop_server = stop_server
        if state_dir is None:
            from columba.runner import odoo_env

            state_dir = odoo_env.STATE_DIR
        self.state_dir = state_dir
        self.wrap_poll = wrap_poll
        self.final_open_wait = final_open_wait
        self.interrupt_wait = interrupt_wait
        self.shell_idle_left = shell_wait
        self.record = RunRecord(review_id=job.review_id, effort=job.effort)
        if job.plugins_commit is not None:
            self.record.tool_versions["rules-plugins"] = job.plugins_commit
        self.stderr = _StderrCounter(self.record)
        self.session_id = job.resume_session or str(uuid.uuid4())
        self.started = job.resume_session is not None  # the session exists
        self.env_path = paths.env / session.ENV_JSON
        self.watcher = Watcher(
            paths.out,
            attempt=job.attempt,
            env_path=self.env_path,
            carried=job.carried_invocations,
            poll_seconds=watcher_poll,
            previous=cp.read_previous(job.triage, paths.previous),
        )
        self.bringup: Any = _Null()
        self.failure: str | None = None
        # The tasks of the current client's CLI process, id -> (kind, an
        # agent task): as the message stream reports them, and as the last
        # Stop hook listed them (the authority when it did).
        self.tasks: dict[str, tuple[str, bool]] = {}
        self.stop_tasks: dict[str, tuple[str, bool]] | None = None
        self.told: set[str] = set()  # task ids the agent was told to wait for
        self.waits = 0  # wait messages sent, every client of the run
        self.wait_started: str | None = None
        self.check_turns = 0  # turns asking for the open required checks
        self.interrupting = False

    # --- files --------------------------------------------------------------------

    @property
    def wrap_up(self) -> Path:
        return self.paths.env / session.WRAP_UP

    @property
    def final_open(self) -> Path:
        return self.paths.env / session.FINAL_OPEN

    def problems(self) -> list[str]:
        """Why the live result files are not a finished, coherent set."""
        files = cp.read_set(self.paths.out)
        if files is None:
            return ["(files): one is a link, too large or not valid JSON"]
        if session.NOTES not in files:
            return ["notes.json: missing"]
        if session.FINDINGS not in files:
            return ["findings.json: missing"]
        notes_problems = schemas.error_paths("notes", files[session.NOTES])
        if notes_problems:
            return [f"notes.json: {p}" for p in notes_problems]
        current = cp.current(self.paths.out)
        required = cp.declared(
            current.required if current is not None else [],
            files[session.NOTES],
            attempt=self.job.attempt,
            seq=cp.next_seq(self.paths.out),
        )
        return cp.problems(
            files,
            invocations=self.watcher.invocations(),
            required=required,
            changes=self.watcher.changes(),
            previous=self.watcher.previous,
        )

    def phase(self, name: str, started_at: str, outcome: str | None = None) -> None:
        line = phases.event_line(phases.Event(name, started_at, phases.now(), outcome))
        path = self.paths.out / phases.EVENTS_FILE
        _append_line(path, line)

    # --- the session ----------------------------------------------------------------

    def options(self, *, final: bool = False) -> Any:
        options = build_options(
            self.job,
            self.paths,
            context7=bool(self.environ.get("CONTEXT7_API_KEY")),
            resume=self.session_id if self.started else None,
            session_id=None if self.started else self.session_id,
            stderr=self.stderr,
            final=final,
        )
        options.env = {**options.env, **STATE_EVENTS_ENV}
        hooks = dict(options.hooks or {})
        hooks["Stop"] = [*hooks.get("Stop", []), HookMatcher(hooks=[self.on_stop])]
        options.hooks = hooks
        return options

    # --- running tasks --------------------------------------------------------------

    async def on_stop(
        self, data: Mapping[str, Any], tool_use_id: str | None, context: Any
    ) -> dict[str, Any]:
        """The Stop hook: the CLI lists the session's background work still
        in flight as the main agent stops."""
        listed = data.get("background_tasks") if isinstance(data, Mapping) else None
        if isinstance(listed, list):
            self.stop_tasks = {
                str(task.get("id")): (
                    _kind(task.get("agent_type") or task.get("type")),
                    task.get("type") in AGENT_TASK_TYPES,
                )
                for task in listed
                if isinstance(task, Mapping)
                and task.get("status") not in TERMINAL_TASK_STATUSES
            }
        return {}

    def track(self, message: Any) -> None:
        """Follow the tasks the message stream reports."""
        if isinstance(message, TaskStartedMessage):
            self.tasks[message.task_id] = (
                _kind(message.task_type),
                message.task_type in AGENT_STREAM_TYPES,
            )
        elif isinstance(message, TaskNotificationMessage):
            self.tasks.pop(message.task_id, None)
        elif isinstance(message, TaskUpdatedMessage):
            status = message.status or message.patch.get("status")
            if status in TERMINAL_TASK_STATUSES:
                self.tasks.pop(message.task_id, None)

    def running(self) -> dict[str, tuple[str, bool]]:
        """The tasks still running as the last result came: the Stop hook's
        list when it gave one, else what the stream reported."""
        if self.stop_tasks is not None:
            return dict(self.stop_tasks)
        return dict(self.tasks)

    def end_wait(self, outcome: str) -> None:
        if self.wait_started is not None:
            self.phase(WAIT_STEP, self.wait_started, outcome)
            self.wait_started = None

    async def turn(self, prompt: str, *, final: bool = False) -> str:
        """One message to the session: COMPLETE, FAILED, or WRAP_UP when
        the wrap-up file appeared first (the session interrupted, the CLI
        process ended before this returns)."""
        options = self.options(final=final)
        self.record.attempts += 1
        # a new CLI process: the tasks of the last one ended with it
        self.tasks, self.stop_tasks, self.told = {}, None, set()
        self.interrupting = False
        try:
            async with self.client_factory(options) as client:
                self.started = True
                await client.query(prompt)
                receiver = asyncio.ensure_future(self._receive(client, wait=not final))
                if final:
                    failed = await receiver
                    return FAILED if failed else COMPLETE
                waiter = asyncio.ensure_future(self._wait_for(self.wrap_up))
                done, _ = await asyncio.wait(
                    {receiver, waiter}, return_when=asyncio.FIRST_COMPLETED
                )
                if receiver in done:
                    waiter.cancel()
                    failed = receiver.result()
                    return FAILED if failed else COMPLETE
                # D4: interrupt, and wait until the interrupt has returned
                self.interrupting = True
                try:
                    await client.interrupt()
                    await asyncio.wait_for(receiver, self.interrupt_wait)
                except Exception:  # noqa: BLE001 - the CLI ends with the client
                    receiver.cancel()
                    with contextlib.suppress(BaseException):
                        await receiver
                self.end_wait("timeout")
                return WRAP_UP
        except Exception as error:  # noqa: BLE001 - a short code, no text
            self.failure = _error_code(error)
            self.end_wait("failed")
            return FAILED

    async def _receive(self, client: Any, *, wait: bool = True) -> str | None:
        """Read the session until it has ended: a result, the CLI idle (when
        it reports its state) and no task of its own still to wait for
        (`wait`; the final turn ends at its result). Returns the failure
        code, if any."""
        failed: str | None = None
        result = states = False
        state: str | None = None
        idle_tasks: dict[str, tuple[str, bool]] = {}
        loop = asyncio.get_running_loop()
        messages = client.receive_messages().__aiter__()
        while True:
            idle_with_shells = any(not agent for _, agent in idle_tasks.values())
            idle_since = loop.time() if idle_with_shells else None
            timeout = (
                max(0.0, self.shell_idle_left)
                if idle_with_shells
                and not any(agent for _, agent in idle_tasks.values())
                else None
            )
            try:
                message = await asyncio.wait_for(messages.__anext__(), timeout)
            except StopAsyncIteration:
                break
            except TimeoutError:
                self.end_wait("timeout")  # only shells left, their time used
                break
            finally:
                if idle_since is not None:
                    self.shell_idle_left -= loop.time() - idle_since
            self.track(message)
            if isinstance(message, ResultMessage):
                self.record.on_result(message)
                result = True
                failed = None
                if message.is_error:
                    failed = _api_code(message.api_error_status) or (
                        f"session_{_code(message.subtype)}"
                    )
            elif (
                isinstance(message, SystemMessage) and message.subtype == STATE_CHANGED
            ):
                states = True
                state = message.data.get("state")
                if state != "idle":
                    idle_tasks = {}  # the CLI took up work
            else:
                if not states:
                    idle_tasks = {}  # stream activity is the only sign of a turn
                if isinstance(message, SystemMessage) and message.subtype == "init":
                    self._on_init(message)
                continue
            if not result:
                continue
            if failed or self.interrupting or not wait:
                break
            if states and state != "idle":
                continue  # a turn is still owed: the CLI is not idle
            action, running = self._after_result()
            if action == "end":
                break
            result = False
            self.stop_tasks = None
            if action == "tell":
                idle_tasks = {}
                kinds = {task_id: kind for task_id, (kind, _) in running.items()}
                await client.query(
                    wait_message(
                        kinds,
                        poll_shells=any(not agent for _, agent in running.values()),
                    )
                )
            else:
                idle_tasks = running
        if not self.interrupting:
            self.end_wait("failed")  # the stream ended or failed mid-wait
        if failed:
            self.failure = failed
        with contextlib.suppress(Exception):
            self.record.on_mcp_status(await client.get_mcp_status())
        return failed

    def _after_result(self) -> tuple[str, dict[str, tuple[str, bool]]]:
        """At an idle result, end, send a wait message, or keep reading."""
        running = self.running()
        if not running:
            self.end_wait("ok")
            return "end", running
        new = set(running) - self.told
        if new and (self.waits >= MAX_WAITS or self.wrap_up.exists()):
            # the bound reached, or the wrap-up due: end as before
            self.end_wait("skipped")
            return "end", running
        if not new:
            # told already: the CLI brings each result in a turn of its own
            # when the task ends; read on
            return "read", running
        self.waits += 1
        self.told |= new
        if self.wait_started is None:
            self.wait_started = phases.now()
        _append_progress(self.paths.out, WAIT_STEP, tasks=str(len(running)))
        return "tell", running

    def _on_init(self, message: SystemMessage) -> None:
        known = self.record.session_id
        self.record.on_init(message.data)
        if self.record.session_id != known:
            self.record.write(self.paths.out)
        sid = self.record.session_id
        if sid and sid != self.record._reported:
            self.record._reported = sid
            _append_progress(self.paths.out, SESSION_STEP, session_id=sid)

    async def _wait_for(self, path: Path, limit: float | None = None) -> bool:
        loop = asyncio.get_running_loop()
        end = None if limit is None else loop.time() + limit
        while not path.exists():
            if end is not None and loop.time() >= end:
                return False
            await asyncio.sleep(self.wrap_poll)
        return True

    # --- the run ----------------------------------------------------------------------

    async def run(self) -> int:
        record, out = self.record, self.paths.out
        record.write(out)
        code = _refusal(self.environ)
        if code:
            return _finish(record, out, "error", code)
        try:
            self.bringup = self.bringup_factory(self.env_path, out)
            self.bringup.start()
        except Exception:  # noqa: BLE001 - the session runs without it
            self.bringup = _Null()
        self.watcher.start()
        try:
            await self.session()
        finally:
            self.end()
        problems = self.problems()
        if problems:
            return _finish(record, out, "invalid_findings", "checkpoint_incoherent")
        return _finish(record, out, "ok", None)

    async def session(self) -> None:
        prompt = first_message(self.job)
        if self.job.resume_session is not None:
            prompt = RESUME_MESSAGE
            self.record.resumed_session = self.record.session_id = self.session_id
        state = await self.turn(prompt)
        while state == COMPLETE:
            for _ in range(session.MAX_CORRECTIONS):
                problems = self.problems()
                if not problems:
                    break
                self.record.corrections += 1
                state = await self.turn(correction_message(problems))
                if state != COMPLETE:
                    break
            if state != COMPLETE:
                break
            if self.problems():
                return  # still incoherent: the last checkpoint stands
            checks = self.open_checks()
            if not checks:
                return
            self.check_turns += 1
            _append_progress(self.paths.out, CHECKS_STEP, checks=str(len(checks)))
            state = await self.turn(checks_message(checks))
        await self.final_turn()

    def open_checks(self) -> dict[str, str]:
        """The open required checks worth one more turn: none past
        MAX_CHECK_TURNS or once the wrap-up is due."""
        if self.check_turns >= MAX_CHECK_TURNS or self.wrap_up.exists():
            return {}
        self.watcher.poll()  # the files just written, as a checkpoint
        try:
            return open_checks(self.paths.out, self.job.attempt)
        except Exception:  # noqa: BLE001 - the session ends as before
            return {}

    async def final_turn(self) -> None:
        """D4: the final turn, after the interrupt (or the session's end)."""
        started = phases.now()
        with contextlib.suppress(Exception):
            self.bringup.stop(BRINGUP_STOP_SECONDS)
        self.watcher.poll()
        self.phase("final_turn", started)
        if not await self._wait_for(self.final_open, self.final_open_wait):
            # no call the proxy would refuse as ordinary: the last
            # checkpoint stands
            self.record.final_turn = "skipped"
            return
        state = await self.turn(session.FINAL_TURN_MESSAGE, final=True)
        for _ in range(session.MAX_CORRECTIONS):
            if state != COMPLETE:
                break
            problems = self.problems()
            if not problems:
                break
            self.record.corrections += 1
            state = await self.turn(correction_message(problems), final=True)
        self.record.final_turn = "done" if state == COMPLETE else "failed"

    def end(self) -> None:
        """D1b: the session's end: the last checkpoint, the bring-up
        stopped, the holds cleared, every detached server stopped."""
        with contextlib.suppress(Exception):
            self.watcher.stop()
        with contextlib.suppress(Exception):
            self.bringup.stop(BRINGUP_STOP_SECONDS)
        holds = self.state_dir / "holds"
        with contextlib.suppress(OSError):
            if holds.is_symlink() or holds.is_file():
                holds.unlink()
            elif holds.exists():
                shutil.rmtree(holds)
        for database in self.job.databases:
            with contextlib.suppress(Exception):
                self.stop_server(database)


def _kind(value: Any) -> str:
    """A task's kind, for the wait message: its agent type or task type."""
    if isinstance(value, str) and value and len(value) <= 60:
        return value
    return "task"


def _append_line(path: Path, line: str) -> None:
    flags = os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK
    try:
        fd = os.open(path, flags, 0o644)
    except OSError:
        return
    try:
        if stat.S_ISREG(os.fstat(fd).st_mode):
            os.write(fd, line.encode())
    finally:
        os.close(fd)


async def run_live(
    job: Job,
    paths: Paths,
    *,
    client_factory: ClientFactory,
    environ: Mapping[str, str],
    **kwargs: Any,
) -> int:
    """Run the live session; write out/run.json; return the exit code:
    0 when the result files are a finished, coherent set, 3 otherwise
    (the controller collects the last coherent checkpoint either way)."""
    try:
        return await Live(
            job, paths, client_factory=client_factory, environ=environ, **kwargs
        ).run()
    except Exception as error:  # noqa: BLE001 - every failure a short code
        record = RunRecord(review_id=job.review_id, effort=job.effort)
        return _finish(record, paths.out, "error", _error_code(error))
