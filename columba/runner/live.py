"""One live session (story 7.5, ADR 0011): the runner's E7 path.

From minute 0 the bring-up (story 7.4a) prepares the databases and the
checkpoint watcher (`checkpoint.Watcher`) keeps the agent's last coherent
set; meanwhile one Agent SDK session reviews. The session ends in one of
three ways:

- it completes: the result files are checked as a checkpoint, and up to
  `session.MAX_CORRECTIONS` corrections are asked for if they are not
  coherent;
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
import os
import shutil
import stat
import subprocess
import uuid
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from claude_agent_sdk import ResultMessage, SystemMessage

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
        self.record = RunRecord(review_id=job.review_id, effort=job.effort)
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
        )
        self.bringup: Any = _Null()
        self.failure: str | None = None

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
        )

    def phase(self, name: str, started_at: str, outcome: str | None = None) -> None:
        line = phases.event_line(phases.Event(name, started_at, phases.now(), outcome))
        path = self.paths.out / phases.EVENTS_FILE
        _append_line(path, line)

    # --- the session ----------------------------------------------------------------

    def options(self, *, final: bool = False) -> Any:
        return build_options(
            self.job,
            self.paths,
            context7=bool(self.environ.get("CONTEXT7_API_KEY")),
            resume=self.session_id if self.started else None,
            session_id=None if self.started else self.session_id,
            stderr=self.stderr,
            final=final,
        )

    async def turn(self, prompt: str, *, final: bool = False) -> str:
        """One message to the session: COMPLETE, FAILED, or WRAP_UP when
        the wrap-up file appeared first (the session interrupted, the CLI
        process ended before this returns)."""
        options = self.options(final=final)
        self.record.attempts += 1
        try:
            async with self.client_factory(options) as client:
                self.started = True
                await client.query(prompt)
                receiver = asyncio.ensure_future(self._receive(client))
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
                try:
                    await client.interrupt()
                    await asyncio.wait_for(receiver, self.interrupt_wait)
                except Exception:  # noqa: BLE001 - the CLI ends with the client
                    receiver.cancel()
                    with contextlib.suppress(BaseException):
                        await receiver
                return WRAP_UP
        except Exception as error:  # noqa: BLE001 - a short code, no text
            self.failure = _error_code(error)
            return FAILED

    async def _receive(self, client: Any) -> str | None:
        failed = None
        async for message in client.receive_response():
            if isinstance(message, SystemMessage) and message.subtype == "init":
                known = self.record.session_id
                self.record.on_init(message.data)
                if self.record.session_id != known:
                    self.record.write(self.paths.out)
                sid = self.record.session_id
                if sid and sid != self.record._reported:
                    self.record._reported = sid
                    _append_progress(self.paths.out, SESSION_STEP, session_id=sid)
            elif isinstance(message, ResultMessage):
                self.record.on_result(message)
                failed = None
                if message.is_error:
                    failed = _api_code(message.api_error_status) or (
                        f"session_{_code(message.subtype)}"
                    )
        if failed:
            self.failure = failed
        with contextlib.suppress(Exception):
            self.record.on_mcp_status(await client.get_mcp_status())
        return failed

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
        if state == COMPLETE:
            for _ in range(session.MAX_CORRECTIONS):
                problems = self.problems()
                if not problems:
                    return
                self.record.corrections += 1
                state = await self.turn(correction_message(problems))
                if state != COMPLETE:
                    break
            else:
                return
            if state == COMPLETE:
                return
        await self.final_turn()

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
