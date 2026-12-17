"""`odoo-env test`: execution and records (story 7.4b, contract C4, C5).

`odoo-env test <db> --tags <tags> [--code P] [-u m,..|-i m,..]` runs Odoo's
test runner once (`--test-enable --stop-after-init`) and records what Odoo's
log says, never what the agent says: each invocation gets an id `T<n>`
(printed first, for a case's `test_refs`) and appends to `out/tests.jsonl`
one `method` record per test method seen, one per class whose setUpClass
failed (`method: null`, `error`), then the `invocation` record last, so a
reader that finds it knows the method records are all there. An invocation
cut short (the timeout, SIGTERM or SIGINT, Odoo dying) still gets it.

Outcomes come from `tours.LogState`: `fail` for a FAIL record (an
assertion), `error` for an ERROR record (any other exception), `skipped`,
else `pass`. A method's phase is `at_install` when it started while the
modules were loading, `post_install` after "Starting post tests".

Only names from the code reach a record (module, class, method, the
exception class) and, for `fail` and `error`, `session.failure_id` of the
exception's first message line, normalized; skip reasons, subtest
parameters and every other log line stay in the log.

The runtime (story 7.4a) gives the argv, the environment, the log path, the
locks, the port lease, the partition, the isolation, the SHAs and
db-history.
"""

from __future__ import annotations

import argparse
import contextlib
import fcntl
import json
import os
import re
import signal
import stat
import subprocess
import sys
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from columba import phases as timing
from columba import schemas, session
from columba.runner import odoo_env, tours
from columba.runner.odoo_env import Runtime

# Paths, read at call time so tests can point them elsewhere.
OUT = odoo_env.OUT
STATE_DIR = odoo_env.STATE_DIR
EVIDENCE = odoo_env.EVIDENCE
# The id lock and the last id given, in STATE_DIR: an invocation's record is
# written at its end, so the next free id cannot come from tests.jsonl alone.
ID_LOCK = "tests.lock"
ID_LAST = "tests.last"
MAX_ID = 9999  # T<n>, 1 to 4 digits (test-record.schema.json)
# Odoo's --test-tags, as the schema allows them (no `[params]`).
TAGS = re.compile(r"^[A-Za-z0-9_/:.,*+-]{1,500}$")
DEFAULT_TIMEOUT_MINUTES = 15  # C13's install timeout, if env.json lacks it
POLL_SECONDS = 1.0
# After SIGTERM to Odoo's process group, how long before SIGKILL.
STOP_GRACE_SECONDS = 5.0
OUTCOMES = ("pass", "fail", "error", "skipped")


def phases() -> list[str]:
    """D4: both, with or without -u/-i. Odoo 18 runs at-install tests while
    loading the modules it installs or updates, and every module it loads
    when none is (odoo/modules/loading.py, `needs_update or not
    updating`); each method record gives its own phase."""
    return [tours.AT_INSTALL, tours.POST_INSTALL]


@dataclass
class Outcome:
    completion: str  # completed | interrupted | timeout
    exit_status: int | None
    signalled: bool


def run(args: argparse.Namespace, runtime: Runtime) -> int:
    """Run `odoo-env test`; write tests.jsonl and one db-history record;
    return an exit code."""
    database, profile, tags = args.database, args.code, args.tags
    if not TAGS.fullmatch(tags):
        raise odoo_env.UsageError(
            "--tags: Odoo test tags of A-Z a-z 0-9 _ / : . , * + - only"
        )
    changes = bool(args.update or args.install)
    runtime.require(database, "change" if changes else "serve")
    install: list[str] = []
    update: list[str] = []
    if changes:
        install, update = runtime.partition(
            database, profile, args.update, args.install
        )
    invocation = next_id(Path(OUT), Path(STATE_DIR))
    print(f"odoo-env test: {invocation}", flush=True)
    log_path = runtime.log_path("test")
    print(f"odoo-env test {invocation}: log {log_path}", flush=True)
    timeout = timeout_seconds(runtime.env, update=update, install=install)
    started = _now()
    log = tours.LogState()
    # Without -u/-i the lock is shared: no change resets or upgrades the
    # database under the test run.
    lock = (
        runtime.changing(database, profile, odoo_env.holder_of(args))
        if changes
        else runtime.using(database)
    )
    # The database first, its hold included, then the port: a run that waited
    # for a hold with the port leased would block the holder's own tests.
    with lock, runtime.lease_port() as port:
        extra = ["--test-enable", "--stop-after-init", "--http-port", str(port)]
        extra += ["--test-tags", tags]
        if update:
            extra += ["-u", ",".join(update)]
        if install:
            extra += ["-i", ",".join(install)]
        argv = runtime.odoo_argv(database, profile, extra)
        with timing.step(Path(OUT), "test", invocation) as ended:
            outcome = execute(argv, runtime.odoo_environ(), log_path, log, timeout)
            if outcome.completion == "timeout":
                ended("timeout")
            elif outcome.signalled:
                ended("cancelled")
            elif outcome.completion == "completed" and outcome.exit_status == 0:
                ended("ok")
        records = test_records(
            invocation,
            log,
            outcome,
            database=database,
            profile=profile,
            shas=runtime.shas(profile),
            tags=tags,
            update=update,
            install=install,
            started=started,
            log_path=log_path,
        )
        write_records(Path(OUT) / session.TESTS, records)
        summary(records)
        # D2 step 4, signalled or not: a committed upgrade must not be served
        # unisolated when `changing` restarts the server; then db-history,
        # before that restart, so a second signal during it cannot lose it.
        isolation: odoo_env.OdooEnvError | None = None
        if changes:
            try:
                runtime.isolate(database, profile)
            except odoo_env.OdooEnvError as e:
                isolation = e  # raised once db-history has the run
        head = records[-1]
        failed = head["counts"]["fail"] + head["counts"]["error"]
        if outcome.completion == "timeout":
            code, result = odoo_env.EXIT_TIMEOUT, "timeout"
        elif (
            outcome.completion == "completed"
            and not failed
            and outcome.exit_status == 0
        ):
            code, result = odoo_env.EXIT_OK, "ok"
        else:
            code = odoo_env.EXIT_FAILED
            result = "cancelled" if outcome.signalled else "failed"
        history = {
            "database": database,
            "command": "test",
            "profile": profile,
            "shas": head["shas"],
            "installed": install,
            "upgraded": update,
            "invocation": invocation,
            "result": result,
            "at": _now(),
            "log": head["log"],
        }
        schemas.validate("db-history", history)
        runtime.history(history)
    if isolation is not None:
        raise isolation
    return code


def timeout_seconds(
    env: dict[str, Any], *, update: list[str], install: list[str]
) -> float:
    """D2: the install timeout with -i, the upgrade timeout with -u only,
    else the install timeout (env.json `limits`, minutes)."""
    limits = env.get("limits") or {}
    key = (
        "upgrade_timeout_minutes"
        if update and not install
        else "install_timeout_minutes"
    )
    return float(limits.get(key) or DEFAULT_TIMEOUT_MINUTES) * 60


# --- ids ----------------------------------------------------------------------


def next_id(out: Path, state_dir: Path) -> str:
    """`T<n>`: the next one after every id in tests.jsonl and every id
    given before, under an exclusive lock (two invocations never share
    one)."""
    state_dir.mkdir(parents=True, exist_ok=True)
    fd = os.open(state_dir / ID_LOCK, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o644)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        last = max(_given(state_dir / ID_LAST), _recorded(out / session.TESTS))
        if last >= MAX_ID:
            raise odoo_env.OdooEnvError(f"no test id left after T{MAX_ID}")
        _replace(state_dir / ID_LAST, f"{last + 1}\n")
        return f"T{last + 1}"
    finally:
        os.close(fd)


def _given(path: Path) -> int:
    try:
        text = _read(path).decode().strip()
    except (OSError, UnicodeDecodeError):
        return 0
    return int(text) if text.isdigit() else 0


def _recorded(path: Path) -> int:
    try:
        raw = _read(path)
    except OSError:
        return 0
    found = 0
    for line in raw.splitlines():
        try:
            data = json.loads(line)
        except ValueError:
            continue
        if not isinstance(data, dict):
            continue
        for key in ("id", "invocation"):
            value = data.get(key)
            if isinstance(value, str) and session.INVOCATION_ID.fullmatch(value):
                found = max(found, int(value[1:]))
    return found


def _read(path: Path) -> bytes:
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as f:
        if not stat.S_ISREG(os.fstat(f.fileno()).st_mode):
            raise OSError("not a regular file")
        return f.read()


def _replace(path: Path, text: str) -> None:
    tmp = path.with_name(path.name + ".tmp")
    tmp.unlink(missing_ok=True)
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o644)
    with os.fdopen(fd, "w") as f:
        f.write(text)
    os.replace(tmp, path)


# --- the Odoo process ---------------------------------------------------------


def execute(
    argv: list[str],
    environ: dict[str, str],
    log_path: Path,
    log: tours.LogState,
    timeout: float,
    *,
    poll: float | None = None,
    monotonic: Callable[[], float] = time.monotonic,
) -> Outcome:
    """Run Odoo in its own process group, its output to `log_path`, fed to
    `log` as it is written. Past `timeout`, or on SIGTERM or SIGINT, the
    group is stopped; the outcome says how the run ended."""
    poll = POLL_SECONDS if poll is None else poll
    log_path.parent.mkdir(parents=True, exist_ok=True)
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW
    out_fd = os.open(log_path, flags, 0o644)
    timed_out = False
    with _signals() as signalled:
        try:
            proc = subprocess.Popen(
                argv,
                stdin=subprocess.DEVNULL,
                stdout=out_fd,
                stderr=subprocess.STDOUT,
                env=environ,
                start_new_session=True,
            )
        except OSError:
            return Outcome("interrupted", None, signalled())  # never started
        finally:
            os.close(out_fd)
        end = monotonic() + timeout
        with _reader(log_path) as read:
            while proc.poll() is None:
                try:
                    proc.wait(timeout=max(0.0, min(poll, end - monotonic())))
                except subprocess.TimeoutExpired:
                    if signalled():
                        _stop(proc)
                    elif monotonic() >= end:
                        timed_out = True
                        _stop(proc)
                log.feed(read())
            log.feed(read())
            log.close()
        was_signalled = signalled()
    if timed_out:
        completion = "timeout"
    elif was_signalled or not log.post_ended:
        completion = "interrupted"
    else:
        completion = "completed"
    return Outcome(completion, proc.returncode, was_signalled)


@contextlib.contextmanager
def _signals() -> Iterator[Callable[[], bool]]:
    """While inside, SIGTERM and SIGINT (the Bash tool's timeout, the final
    turn) only set a flag: the loop stops Odoo and the records are still
    written."""
    seen: list[int] = []

    def handler(signum: int, _frame: Any) -> None:
        seen.append(signum)

    previous = {s: signal.signal(s, handler) for s in (signal.SIGTERM, signal.SIGINT)}
    try:
        yield lambda: bool(seen)
    finally:
        for signum, old in previous.items():
            signal.signal(signum, old)


@contextlib.contextmanager
def _reader(path: Path) -> Iterator[Callable[[], str]]:
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    with os.fdopen(fd, "rb") as f:
        yield lambda: f.read().decode("utf-8", "replace")


def _stop(proc: subprocess.Popen) -> None:
    """SIGTERM to Odoo's process group, SIGKILL after the grace."""
    for sig, wait in ((signal.SIGTERM, STOP_GRACE_SECONDS), (signal.SIGKILL, None)):
        try:
            os.killpg(proc.pid, sig)
        except ProcessLookupError:
            return
        try:
            proc.wait(timeout=wait)
            return
        except subprocess.TimeoutExpired:
            continue


# --- records ------------------------------------------------------------------


def test_records(
    invocation: str,
    log: tours.LogState,
    outcome: Outcome,
    *,
    database: str,
    profile: str,
    shas: dict[str, str],
    tags: str,
    update: list[str],
    install: list[str],
    started: str,
    log_path: Path,
) -> list[dict[str, Any]]:
    """The method records, then the invocation record."""
    records = method_records(invocation, log)
    counts = dict.fromkeys(OUTCOMES, 0)
    for record in records:
        counts[record["outcome"]] += 1
    records.append(
        {
            "record": "invocation",
            "id": invocation,
            "database": database,
            "profile": profile,
            "shas": dict(shas),
            "tags": tags,
            "update": list(update),
            "install": list(install),
            "phases": phases(),
            "exit_status": outcome.exit_status,
            "completion": outcome.completion,
            "counts": counts,
            "started_at": started,
            "finished_at": _now(),
            "log": container_path(log_path),
        }
    )
    return records


def method_records(invocation: str, log: tours.LogState) -> list[dict[str, Any]]:
    """One record per method whose result the log gives (a method stopped
    while running, with no failure seen, has none), and one per class whose
    setUpClass failed, in the order Odoo ran them."""
    found: list[tuple[datetime, dict[str, Any]]] = []
    for (module, cls, name), method in log.methods.items():
        if method.problem is not None:
            outcome = "error" if method.problem.flavour == "ERROR" else "fail"
        elif method.end is None:
            continue  # stopped in the middle of it: no result
        else:
            outcome = "skipped" if method.outcome == "skipped" else "pass"
        end = method.end or log.last
        duration = None if end is None else (end - method.start).total_seconds()
        record = _method(invocation, module, cls, name, method.phase, outcome)
        record["duration_s"] = None if duration is None else round(max(duration, 0), 3)
        record["failure"] = _failure(outcome, method.problem)
        found.append((method.start, record))
    for (module, cls), error in log.class_errors.items():
        record = _method(invocation, module, cls, None, error.phase, "error")
        record["failure"] = _failure("error", error.problem)
        found.append((error.at, record))
    found.sort(key=lambda item: item[0])
    valid = []
    for _, record in found:
        if schemas.error_paths("test-record", record):
            # A name outside the schema's patterns (none in Odoo 18's runner).
            print(
                f"odoo-env test: a test of {record['module']} left out of the"
                " records: its name does not fit them",
                file=sys.stderr,
            )
            continue
        valid.append(record)
    return valid


def _method(
    invocation: str,
    module: str,
    cls: str,
    method: str | None,
    phase: str,
    outcome: str,
) -> dict[str, Any]:
    return {
        "record": "method",
        "invocation": invocation,
        "module": module,
        "class": cls,
        "method": method,
        "phase": phase,
        "outcome": outcome,
        "duration_s": None,
        "failure": None,
    }


def _failure(outcome: str, problem: tours.Problem | None) -> str | None:
    if outcome not in ("fail", "error") or problem is None:
        return None
    return session.failure_id(problem.exception or problem.flavour, problem.message)


def write_records(path: Path, records: list[dict[str, Any]]) -> None:
    """Append the records to tests.jsonl, each validated first, in one
    write (the invocation record last), never through a link or to a
    FIFO."""
    lines = []
    for record in records:
        schemas.validate("test-record", record)
        lines.append(json.dumps(record) + "\n")
    flags = os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK
    fd = os.open(path, flags, 0o644)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise odoo_env.OdooEnvError(f"{session.TESTS} is not a regular file")
        data = "".join(lines).encode()
        while data:
            data = data[os.write(fd, data) :]
    finally:
        os.close(fd)


def container_path(path: Path) -> str:
    """The log's path as the container names it (/review/evidence/...)."""
    try:
        relative = Path(path).relative_to(Path(EVIDENCE))
    except ValueError:
        return str(path)
    return str(Path(session.EVIDENCE_DIR) / relative)


def summary(records: list[dict[str, Any]]) -> None:
    """D6: the id, completion, counts, the failing and erroring methods,
    the log."""
    head = records[-1]
    counts = ", ".join(f"{head['counts'][k]} {k}" for k in OUTCOMES)
    print(f"odoo-env test {head['id']}: {head['completion']}; {counts}")
    for record in records[:-1]:
        if record["outcome"] in ("fail", "error"):
            name = record["method"] or "setUpClass"
            print(
                f"  {record['outcome']}: {record['module']}"
                f" {record['class']}.{name} ({record['phase']})"
            )
    print(f"odoo-env test {head['id']}: log {head['log']}", flush=True)


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="milliseconds")
