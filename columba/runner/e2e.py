"""Phase B in the review container (story 2.3 D6, ADR 0006).

Code, not the agent, runs the deterministic steps on the review's clone,
once the controller has written `/review/handover/go`:

1. `catch_up` (story 2.7): the clone brought up to the stack, the
   installed modules the base branch has in a higher version upgraded
   (`expected.json`'s `catch_up`); its failure is the environment's;
   `upgrade`: the PR's modules upgraded (new ones installed) from
   `/review/pr`, the PR merged into its base (story 2.8); after each, the
   clone isolated again: crons inactive (FR27), queued jobs cancelled and
   every payment provider in test mode (story 5.1);
   `contexts` (story 5.5), when a planned run asks for a company context:
   the Switzerland and Poland companies found by country, one user allowed
   only each, the admin allowed both;
2. `tours.run(ctx)` (story 2.4);
3. `odoo_start`: the server, until `/web/login` answers (`error` when it
   answers only server errors, story 2.8);
4. `browser.run(ctx)` (story 2.5), the agent's own checks;
5. the server stopped, `out/cases.json` written.

`out/phases.jsonl` gets one event as each step ends. Whatever happens,
`cases.json` is written at least `CASES_MARGIN_SECONDS` before the deadline
in `handover/deadline`, with every planned case not run yet `blocked`.

Everything here reads the hand-over's files, written by the controller and
mounted read-only: the frozen plan, never `out/e2e-plan.json`.
"""

from __future__ import annotations

import configparser
import contextlib
import json
import os
import secrets
import signal
import stat
import subprocess
import tempfile
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from columba import contexts as company
from columba import phases
from columba.schemas import SchemaError, validate_cases

ODOO_PYTHON = "/opt/odoo/bin/python"
ODOO_BIN = "/stack/odoo/odoo-bin"
ODOO_CONF = "odoo.conf"
# Story 2.7: the same config with the PR repo's addons-path entry on the
# base (/review/base): the catch-up runs on base code only, so its failure
# is never the PR's.
CATCH_UP_CONF = "odoo-catch-up.conf"
WIRING = "wiring.json"  # README E5, contract C3
# D3: the runner waits this long for go or abort (the clone of a
# production-sized template, after waiting for the server's lock).
HANDOVER_WAIT_SECONDS = 20 * 60
UPGRADE_TIMEOUT_SECONDS = 25 * 60
SERVER_TIMEOUT_SECONDS = 5 * 60
CASES_MARGIN_SECONDS = 3 * 60
STOP_GRACE_SECONDS = 30
CRON_TIMEOUT_SECONDS = 120
# Odoo runs the PR's code: it gets none of the review's credentials.
SECRET_ENV = (
    "ANTHROPIC_AUTH_TOKEN",
    "ANTHROPIC_API_KEY",
    "GH_TOKEN",
    "CONTEXT7_API_KEY",
)
CASE_KEYS = (
    "id",
    "plan_id",
    "layer",
    "context",
    "outcome",
    "failed_step",
    "issue",
    "duration_s",
)


@dataclass
class AgentSession:
    """The phase A session, for 2.5 to continue: `options(resume)` builds the
    runner's options, resuming `session_id` when the client was closed;
    `record` is the run record (its usage and cost go into run.json)."""

    session_id: str | None
    client_factory: Any
    options: Callable[[str | None], Any]
    record: Any


@dataclass
class Step:
    outcome: str = "ok"


@dataclass
class Contexts:
    """What the `contexts` step set up on the clone (story 5.5 D3, D4): each
    context's status, the companies found by country, the one-company users'
    passwords, the admin's id and its company before. Ids stay in phase B."""

    statuses: dict[str, str] = field(default_factory=dict)
    companies: dict[str, int] = field(default_factory=dict)  # CH, PL -> id
    passwords: dict[str, str] = field(repr=False, default_factory=dict)  # by login
    admin: int | None = None
    admin_company: int | None = None

    def ready(self, context: str | None) -> bool:
        return context is None or self.statuses.get(context) == "ok"


@dataclass
class PhaseB:
    """What phase B's steps get (README, "2.3 -> 2.4, 2.5")."""

    job: Any  # columba.runner.Job
    paths: Any  # columba.runner.Paths
    plan: dict[str, Any]  # the frozen plan, from the hand-over
    expected: dict[str, Any]  # the trusted inventory (inventory.py)
    odoo_conf: Path
    db_name: str  # the clone
    http_port: int
    deadline: datetime  # absolute; cases.json is written before it
    db: dict[str, Any] = field(repr=False, default_factory=dict)  # db.json
    catch_up_conf: Path | None = None  # CATCH_UP_CONF
    # The hand-over's wiring.json (contract C3): controller enums only.
    wiring: dict[str, Any] = field(default_factory=dict)
    agent: AgentSession | None = field(repr=False, default=None)
    contexts: Contexts = field(repr=False, default_factory=Contexts)
    python: str = ODOO_PYTHON
    odoo_bin: str = ODOO_BIN
    clock: Callable[[], datetime] = field(repr=False, default=lambda: datetime.now(UTC))
    _lock: threading.Lock = field(repr=False, default_factory=threading.Lock)
    _processes: list[subprocess.Popen] = field(repr=False, default_factory=list)
    _open: dict[int, tuple[str, str, str | None]] = field(
        repr=False, default_factory=dict
    )
    _events: int = 0
    _cut: bool = False
    _results: Results | None = field(repr=False, default=None)

    def record(self, case: dict[str, Any]) -> None:
        """A layer reports one case the moment it is finished, so a cutoff at
        the deadline keeps it (README, "2.3 -> 2.4, 2.5")."""
        if self._results is not None and isinstance(case, dict):
            self._results.update([case], str(case.get("layer")))
            with contextlib.suppress(OSError):
                self._results.checkpoint()

    @property
    def evidence(self) -> Path:
        return self.paths.review / "evidence"

    @property
    def handover(self) -> Path:
        return self.paths.review / "handover"

    @property
    def cut_off(self) -> bool:
        """The deadline cutoff fired: whatever had not run was cut short."""
        return self._cut

    def remaining(self) -> float:
        """Seconds left before cases.json must be written."""
        left = (self.deadline - self.clock()).total_seconds()
        return left - CASES_MARGIN_SECONDS

    def odoo_args(self, *extra: str, conf: Path | None = None) -> list[str]:
        """Every odoo-bin call: the hand-over's config (or `conf`) and the
        clone."""
        return [
            self.python,
            self.odoo_bin,
            "-c",
            str(conf or self.odoo_conf),
            "-d",
            self.db_name,
            *extra,
        ]

    @contextlib.contextmanager
    def phase(self, name: str, case_id: str | None = None) -> Iterator[Step]:
        """Time a step: one event in out/phases.jsonl when it ends, with the
        outcome the block sets (`ok` by default, `failed` if it raises)."""
        step = Step()
        key = id(step)
        started = phases.now()
        with self._lock:
            self._open[key] = (name, started, case_id)
        try:
            yield step
        except BaseException:
            step.outcome = "failed"
            raise
        finally:
            with self._lock:
                still_open = self._open.pop(key, None) is not None
            if still_open:
                self._event(name, started, step.outcome, case_id)

    def event(
        self,
        name: str,
        started: str,
        finished: str,
        outcome: str,
        case_id: str | None = None,
    ) -> None:
        """One event timed by the step itself (a tour method, from Odoo's log)."""
        self._event(name, started, outcome, case_id, finished)

    @property
    def cut_done(self) -> bool:
        """The deadline's cut happened: every child was killed."""
        return self._cut

    def _event(
        self,
        name: str,
        started: str,
        outcome: str,
        case_id: str | None,
        finished: str | None = None,
    ) -> None:
        event = phases.Event(name, started, finished or phases.now(), outcome, case_id)
        with self._lock:
            if self._events >= phases.MAX_EVENTS:
                return
            if _append(self.paths.out / phases.EVENTS_FILE, phases.event_line(event)):
                self._events += 1

    def spawn(
        self,
        args: list[str],
        log: Path,
        env: dict[str, str] | None = None,
        stdin: bytes | None = None,
    ):
        """A child in its own process group, output to a log in evidence/;
        `stdin`, if given, is written to its input (for `odoo-bin shell`)."""
        flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW
        fd = os.open(log, flags, 0o644)
        try:
            with self._lock:
                if self._cut:
                    raise RuntimeError("phase B is over")
                proc = subprocess.Popen(
                    args,
                    stdin=subprocess.DEVNULL if stdin is None else subprocess.PIPE,
                    stdout=fd,
                    stderr=subprocess.STDOUT,
                    env=env if env is not None else odoo_env(),
                    start_new_session=True,
                )
                self._processes.append(proc)
        finally:
            os.close(fd)
        if stdin is not None and proc.stdin is not None:
            with contextlib.suppress(BrokenPipeError):
                proc.stdin.write(stdin)
            with contextlib.suppress(BrokenPipeError):
                proc.stdin.close()
        return proc

    def run(
        self,
        args: list[str],
        log: Path,
        timeout: float,
        env: dict[str, str] | None = None,
        stdin: bytes | None = None,
    ) -> int | None:
        """Run to the end; None when it hit `timeout` (it is then stopped)."""
        if timeout <= 0:
            return None
        proc = self.spawn(args, log, env, stdin)
        try:
            return proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            self.stop(proc)
            return None

    def stop(self, proc: subprocess.Popen) -> None:
        """SIGTERM to its group, then SIGKILL after a grace period."""
        _signal_group(proc, signal.SIGTERM)
        try:
            proc.wait(timeout=STOP_GRACE_SECONDS)
        except subprocess.TimeoutExpired:
            _signal_group(proc, signal.SIGKILL)
            with contextlib.suppress(subprocess.TimeoutExpired):
                proc.wait(timeout=STOP_GRACE_SECONDS)

    def cut(self) -> None:
        """The deadline: kill every child, close the open steps as timeout."""
        with self._lock:
            self._cut = True
            processes = list(self._processes)
            still_open = list(self._open.values())
            self._open.clear()
        for proc in processes:
            _signal_group(proc, signal.SIGKILL)
        for name, started, case_id in still_open:
            self._event(name, started, "timeout", case_id)


def odoo_env() -> dict[str, str]:
    return {k: v for k, v in os.environ.items() if k not in SECRET_ENV}


def _signal_group(proc: subprocess.Popen, sig: int) -> None:
    if proc.poll() is not None:
        return
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(proc.pid, sig)


def _append(path: Path, line: str) -> bool:
    """Append to a file of out/ (agent-writable): never through a link, never
    waiting on a FIFO."""
    flags = os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK
    try:
        fd = os.open(path, flags, 0o644)
    except OSError:
        return False
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return False
        os.write(fd, line.encode())
    finally:
        os.close(fd)
    return True


# --- the hand-over, seen from the container ----------------------------------


async def wait_for_handover(
    handover: Path,
    *,
    timeout: float = HANDOVER_WAIT_SECONDS,
    poll: float = 1.0,
    monotonic: Callable[[], float] = time.monotonic,
) -> str:
    """go, abort (abort wins) or no_answer after `timeout` seconds."""
    import asyncio

    end = monotonic() + timeout
    while True:
        if (handover / "abort").exists():
            return "abort"
        if (handover / "go").exists():
            return "go"
        if monotonic() >= end:
            return "no_answer"
        await asyncio.sleep(poll)


def load(job: Any, paths: Any, agent: AgentSession | None = None) -> PhaseB:
    """PhaseB from the hand-over's files (controller-written, read-only)."""
    handover = paths.review / "handover"
    plan = json.loads((handover / "plan.json").read_text(encoding="utf-8"))
    expected = json.loads((handover / "expected.json").read_text(encoding="utf-8"))
    db = json.loads((handover / "db.json").read_text(encoding="utf-8"))
    deadline = datetime.fromisoformat((handover / "deadline").read_text().strip())
    if deadline.tzinfo is None:
        raise ValueError("deadline: no time zone")
    conf = configparser.RawConfigParser()
    conf.read(handover / ODOO_CONF, encoding="utf-8")
    wiring_file = handover / WIRING
    wiring = (
        json.loads(wiring_file.read_text(encoding="utf-8"))
        if wiring_file.is_file()
        else {}
    )
    return PhaseB(
        job=job,
        paths=paths,
        plan=plan,
        expected=expected,
        odoo_conf=handover / ODOO_CONF,
        catch_up_conf=handover / CATCH_UP_CONF,
        db_name=str(db["dbname"]),
        http_port=conf.getint("options", "http_port"),
        deadline=deadline,
        db=db,
        agent=agent,
        wiring=wiring if isinstance(wiring, dict) else {},
    )


# --- the results ---------------------------------------------------------------


def expected_cases(
    expected: dict[str, Any],
) -> list[tuple[str, str, str | None, str | None]]:
    """(case ID, plan ID, status, context) of every expected tour case:
    `T<n>.<method>` with `expected` or `skipped_in_base`, or `T<n>` alone
    with None when the class was not found; once per context the hand-over
    kept (story 5.5 D7), the ID then suffixed `@<context>`."""
    found: list[tuple[str, str, str | None, str | None]] = []
    for plan_id, methods in (expected.get("tours") or {}).items():
        runs = company.runs(expected, plan_id)
        if not methods:
            for context in runs:
                found.append(
                    (company.case_id(plan_id, context), plan_id, None, context)
                )
        for method, status in methods.items():
            for context in runs:
                case_id = company.case_id(f"{plan_id}.{method}", context)
                found.append((case_id, plan_id, status, context))
    return found


def browser_runs(
    plan: dict[str, Any], expected: dict[str, Any]
) -> list[tuple[str, dict[str, Any], str | None]]:
    """(case ID, planned check, context) of every browser run: each check
    once per context the hand-over kept, or once (story 5.5 D7)."""
    return [
        (company.case_id(check["id"], context), check, context)
        for check in plan.get("browser") or ()
        for context in company.runs(expected, check["id"])
    ]


def used_contexts(ctx: PhaseB) -> list[str]:
    """The contexts the expected runs use, in the enum's order."""
    used = {context for *_, context in expected_cases(ctx.expected)}
    used |= {context for *_, context in browser_runs(ctx.plan, ctx.expected)}
    return [c for c in company.CONTEXTS if c in used]


def _case(
    case_id: str, plan_id: str, layer: str, outcome: str, context: str | None = None
) -> dict[str, Any]:
    return {
        "id": case_id,
        "plan_id": plan_id,
        "layer": layer,
        "context": context,
        "outcome": outcome,
        "failed_step": None,
        "issue": None,
        "duration_s": None,
    }


class Results:
    """out/cases.json. Every planned case starts `blocked` (a class not found
    `missing`), and a step's results replace them: a case cut by the
    deadline stays blocked. Checkpointed after each recorded case, so a
    kill keeps what was confirmed; the final write happens once."""

    def __init__(self, ctx: PhaseB):
        self.ctx = ctx
        self.setup: dict[str, Any] = {
            "catch_up": "not_run",
            "upgrade": "not_run",
            "server": "not_run",
            "modules_upgraded": list(ctx.expected.get("upgrade") or ()),
            "modules_installed": list(ctx.expected.get("install") or ()),
        }
        self.cases: dict[str, dict[str, Any]] = {}
        for case_id, plan_id, status, context in expected_cases(ctx.expected):
            outcome = "missing" if status is None else "blocked"
            self.cases[case_id] = _case(case_id, plan_id, "tour", outcome, context)
        for case_id, check, context in browser_runs(ctx.plan, ctx.expected):
            self.cases[case_id] = _case(
                case_id, check["id"], "browser", "blocked", context
            )
        self._lock = threading.Lock()
        self._written = False

    def block_all(self) -> None:
        with self._lock:
            for case in self.cases.values():
                case["outcome"] = "blocked"

    def update(self, returned: Any, layer: str) -> None:
        """A step's cases; any not planned for that layer, or not valid, is
        left out."""
        if not isinstance(returned, list):
            return
        with self._lock:
            if self._written:
                return
            for case in returned:
                if not isinstance(case, dict):
                    continue
                known = self.cases.get(case.get("id"))  # type: ignore[arg-type]
                if known is None or known["layer"] != layer:
                    continue
                merged = {**known, **{k: case[k] for k in CASE_KEYS if k in case}}
                if (
                    merged["plan_id"] == known["plan_id"]
                    and merged["context"] == known["context"]
                    and self._valid([merged])
                ):
                    self.cases[known["id"]] = merged

    def document(self) -> dict[str, Any]:
        return {
            "schema_version": 2,
            "head_sha": self.ctx.job.head_sha,
            "dataset": self.ctx.job.dataset,
            "setup": dict(self.setup),
            "cases": list(self.cases.values()),
        }

    def _valid(self, cases: list[dict[str, Any]]) -> bool:
        try:
            validate_cases({**self.document(), "cases": cases})
        except (SchemaError, RecursionError):
            return False
        return True

    def checkpoint(self) -> None:
        """What is known so far, the cases not run yet `blocked`; nothing
        once the final write is done."""
        with self._lock:
            if not self._written:
                self._dump(self.document())

    def write(self) -> dict[str, Any] | None:
        """Atomic, once: the first call wins (the deadline or the end)."""
        with self._lock:
            if self._written:
                return None
            self._written = True
            data = self.document()
            self._dump(data)
        return data

    def _dump(self, data: dict[str, Any]) -> None:
        out = self.ctx.paths.out
        fd, tmp = tempfile.mkstemp(prefix=".cases.", suffix=".tmp", dir=out)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                os.fchmod(f.fileno(), 0o644)
                f.write(json.dumps(data, indent=2) + "\n")
            os.replace(tmp, out / "cases.json")
        except BaseException:
            with contextlib.suppress(OSError):
                os.unlink(tmp)
            raise


# --- the steps -------------------------------------------------------------------


def run(
    ctx: PhaseB,
    *,
    tours_run: Callable[[PhaseB], list[dict]] | None = None,
    browser_run: Callable[[PhaseB], list[dict]] | None = None,
) -> dict[str, Any] | None:
    """Phase B; returns what was written to out/cases.json. The steps run on
    a worker thread: at the deadline minus the margin, the children are
    killed and cases.json is written with what is known."""
    if tours_run is None or browser_run is None:
        from columba.runner import browser, tours

        tours_run = tours_run or tours.run
        browser_run = browser_run or browser.run
    results = Results(ctx)
    ctx._results = results

    def body() -> None:
        with contextlib.suppress(Exception):  # the cases written say what ran
            _steps(ctx, results, tours_run, browser_run)

    worker = threading.Thread(target=body, name="phase-b", daemon=True)
    worker.start()
    worker.join(max(0.0, ctx.remaining()))
    if not worker.is_alive():
        return results.write()
    # The cutoff: the snapshot first, then stop the children and the steps.
    written = results.write()
    ctx.cut()
    worker.join(5)
    return written


def _steps(
    ctx: PhaseB,
    results: Results,
    tours_run: Callable[[PhaseB], list[dict]],
    browser_run: Callable[[PhaseB], list[dict]],
) -> None:
    catch_up(ctx, results)
    if results.setup["catch_up"] != "ok":
        # The environment's failure: every planned case is blocked, a tour
        # class not found included (nothing was tested on this copy).
        results.block_all()
        return
    upgrade(ctx, results)
    if results.setup["upgrade"] != "ok":
        return  # every planned case stays blocked
    setup_contexts(ctx, results)
    with contextlib.suppress(Exception):
        results.update(tours_run(ctx), "tour")
    server = start_server(ctx, results)
    try:
        if server is not None:
            with contextlib.suppress(Exception):
                results.update(browser_run(ctx), "browser")
    finally:
        if server is not None:
            ctx.stop(server)


def catch_up(ctx: PhaseB, results: Results) -> None:
    """Story 2.7 D3: -u the installed modules the stack has in a higher
    version, what the next deployment of the base branch would do."""
    modules = [m for m in ctx.expected.get("catch_up") or () if isinstance(m, str)]
    with ctx.phase("catch_up") as step:
        if not modules:
            results.setup["catch_up"] = "ok"
            step.outcome = "skipped"
            return
        if ctx.catch_up_conf is None:
            results.setup["catch_up"] = step.outcome = "failed"
            return
        # On base code: the PR's upgrade that follows then upgrades the PR's
        # modules from base to head, as a deployment of the PR would.
        args = ctx.odoo_args(
            "--stop-after-init",
            "--no-http",
            "-u",
            ",".join(modules),
            conf=ctx.catch_up_conf,
        )
        results.setup["catch_up"] = step.outcome = _odoo_step(
            ctx, args, ctx.evidence / "catch_up.log"
        )


def _odoo_step(ctx: PhaseB, args: list[str], log: Path) -> str:
    """One `--stop-after-init` run, then the isolation: ok, failed or timeout."""
    timeout = min(UPGRADE_TIMEOUT_SECONDS, ctx.remaining())
    try:
        code = ctx.run(args, log, timeout)
    except Exception:  # noqa: BLE001 - it could not even start
        return "failed"
    if code is None:
        return "timeout"
    if code != 0 or not isolate(ctx):
        return "failed"
    return "ok"


def upgrade(ctx: PhaseB, results: Results) -> None:
    """D6.1: -u the changed modules, -i the new ones, then isolate."""
    upgraded = results.setup["modules_upgraded"]
    installed = results.setup["modules_installed"]
    with ctx.phase("upgrade") as step:
        if not upgraded and not installed:
            results.setup["upgrade"] = "ok"
            step.outcome = "skipped"
            return
        args = ctx.odoo_args("--stop-after-init", "--no-http")
        if upgraded:
            args += ["-u", ",".join(upgraded)]
        if installed:
            args += ["-i", ",".join(installed)]
        results.setup["upgrade"] = step.outcome = _odoo_step(
            ctx, args, ctx.evidence / "upgrade.log"
        )


# --- company contexts (story 5.5) ----------------------------------------------

CONTEXTS_TIMEOUT_SECONDS = SERVER_TIMEOUT_SECONDS  # an `odoo-bin shell`'s registry
CONTEXTS_MARK = "COLUMBA_CONTEXTS "
PASSWORD_ENVS = {
    "columba_ch": "COLUMBA_CH_PASSWORD",
    "columba_pl": "COLUMBA_PL_PASSWORD",
}
# Run by `odoo-bin shell` from its stdin (D3, D4): the active companies by
# country, exactly one each (filtered in Python: `res.company.country_id` is
# a computed field a domain cannot search); a user allowed only each
# company found, with the admin's groups and the password from its
# environment; the admin allowed both.
# One line on stdout (the evidence log) says what was found.
CONTEXTS_SCRIPT = """\
import json, os
found = {}
# country_id is computed from the partner and not searchable: filter here.
active = env["res.company"].sudo().search([])
for code in ("CH", "PL"):
    companies = active.filtered(lambda c: c.country_id.code == code)
    found[code] = companies.id if len(companies) == 1 else None
admin = env.ref("base.user_admin")
users = env["res.users"].sudo().with_context(no_reset_password=True, active_test=False)
for code, login, variable in (
    ("CH", "columba_ch", "COLUMBA_CH_PASSWORD"),
    ("PL", "columba_pl", "COLUMBA_PL_PASSWORD"),
):
    if found[code] is None:
        continue
    values = {
        "active": True,
        "company_ids": [(6, 0, [found[code]])],
        "company_id": found[code],
        "groups_id": [(6, 0, admin.groups_id.ids)],
        "password": os.environ[variable],
    }
    user = users.search([("login", "=", login)])
    if user:
        user.write(values)
    else:
        users.create({"name": "Columba " + code, "login": login, **values})
if found["CH"] and found["PL"]:
    admin.write({"company_ids": [(4, found["CH"]), (4, found["PL"])]})
env.cr.commit()
print("COLUMBA_CONTEXTS " + json.dumps(
    {"companies": found, "admin": admin.id, "admin_company": admin.company_id.id}
))
"""


def setup_contexts(ctx: PhaseB, results: Results) -> None:
    """D3, D4: the users and companies of the contexts the runs use, set up
    once through Odoo on the clone. Each context's status goes to
    `setup.contexts`; the runs of a context not `ok` stay blocked."""
    needed = used_contexts(ctx)
    if not needed:
        return
    with ctx.phase("contexts") as step:
        passwords = {login: secrets.token_urlsafe(18) for login in PASSWORD_ENVS}
        env = {**odoo_env()}
        env.update({PASSWORD_ENVS[login]: pw for login, pw in passwords.items()})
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
        log = ctx.evidence / "contexts.log"
        timeout = min(CONTEXTS_TIMEOUT_SECONDS, ctx.remaining())
        try:
            code = ctx.run(args, log, timeout, env, CONTEXTS_SCRIPT.encode())
        except (OSError, RuntimeError):
            code = None
        found = _contexts_found(log) if code == 0 else None
        statuses = {}
        for context in needed:
            if found is None:
                statuses[context] = "failed"
            elif all(found["companies"].get(c) for c in company.ALLOWED[context]):
                statuses[context] = "ok"
            else:
                statuses[context] = "company_not_found"
        ctx.contexts = Contexts(
            statuses=statuses,
            companies={
                k: v for k, v in (found or {}).get("companies", {}).items() if v
            },
            passwords=passwords if found is not None else {},
            admin=(found or {}).get("admin"),
            admin_company=(found or {}).get("admin_company"),
        )
        results.setup["contexts"] = dict(statuses)
        if any(status != "ok" for status in statuses.values()):
            step.outcome = "failed"


def _contexts_found(log: Path) -> dict[str, Any] | None:
    """The script's line from its log: the company ids by country (int or
    None), the admin's id and company; None when absent or malformed."""
    try:
        lines = log.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return None
    marked = [line for line in lines if line.startswith(CONTEXTS_MARK)]
    if not marked:
        return None
    try:
        data = json.loads(marked[-1][len(CONTEXTS_MARK) :])
    except ValueError:
        return None

    def ident(value: Any) -> bool:
        return type(value) is int and value > 0

    found = data.get("companies") if isinstance(data, dict) else None
    if (
        not isinstance(found, dict)
        or set(found) != set(company.COUNTRIES)
        or not all(v is None or ident(v) for v in found.values())
        or not ident(data.get("admin"))
        or not ident(data.get("admin_company"))
    ):
        return None
    return data


def set_admin_company(ctx: PhaseB, company_id: int | None) -> bool:
    """D4: the admin's active company, before a tour run in a `both_*`
    context and back after the last one, written by the review's role
    (Odoo reads it when the tour logs in). The password goes in the
    environment, never in argv."""
    admin = ctx.contexts.admin
    if type(admin) is not int or type(company_id) is not int:
        return False
    db = ctx.db
    args = [
        "psql",
        "-X",
        "-q",
        "-v",
        "ON_ERROR_STOP=1",
        "-h",
        str(db["host"]),
        "-p",
        str(db["port"]),
        "-U",
        str(db["user"]),
        "-d",
        ctx.db_name,
        "-c",
        f"UPDATE res_users SET company_id = {company_id} WHERE id = {admin};",
    ]
    env = {**odoo_env(), "PGPASSWORD": str(db["password"]), "PGCONNECT_TIMEOUT": "10"}
    timeout = min(CRON_TIMEOUT_SECONDS, ctx.remaining())
    with contextlib.suppress(OSError, RuntimeError):
        return ctx.run(args, ctx.evidence / "admin-company.log", timeout, env) == 0
    return False


# Story 5.1 (D1, D2) on top of FR27: what keeps the clone away from live
# systems after each step. `ir_cron` is core; the other two tables exist only
# when their module is installed in the copy.
CRONS_OFF = "UPDATE ir_cron SET active = false WHERE active"
JOBS_CANCELLED = (
    "UPDATE queue_job SET state = 'cancelled' WHERE state IN"
    " ('wait_dependencies', 'pending', 'enqueued', 'started')"
)
PROVIDERS_IN_TEST_MODE = (
    "UPDATE payment_provider SET state = 'test' WHERE state = 'enabled'"
)
OPTIONAL_ISOLATION: tuple[tuple[str, str], ...] = (
    ("queue_job", JOBS_CANCELLED),
    ("payment_provider", PROVIDERS_IN_TEST_MODE),
)


def isolate_sql(tables: Iterable[str] | None = None) -> str:
    """The script `isolate` sends: the crons inactive, the jobs the catch-up
    or the upgrade queued cancelled (tours run jobs inline, so a job queued
    by the upgrade would otherwise run during a tour) and every provider live
    in the copy put in test mode.

    `tables`, when given, is what the caller knows the database holds: only
    those optional statements are built, plain. With nothing known — the
    review's case, where the copy's modules are none of its business — every
    optional statement is built under a guard on its table, so one call
    answers for every clone.
    """
    known = None if tables is None else set(tables)
    parts = [CRONS_OFF]
    for table, statement in OPTIONAL_ISOLATION:
        if known is None:
            parts.append(
                f"DO $iso$BEGIN IF to_regclass('public.{table}') IS NOT NULL THEN"
                f" EXECUTE $sql${statement}$sql$; END IF; END$iso$"
            )
        elif table in known:
            parts.append(statement)
    return ";\n".join(parts) + ";"


def isolate(ctx: PhaseB) -> bool:
    """FR27 and story 5.1 D1/D2: an upgrade can turn crons on again, queue
    jobs and switch a payment provider back to live; the review's role undoes
    all three. The password goes in the environment, never in argv."""
    db = ctx.db
    args = [
        "psql",
        "-X",
        "-q",
        "-v",
        "ON_ERROR_STOP=1",
        "-h",
        str(db["host"]),
        "-p",
        str(db["port"]),
        "-U",
        str(db["user"]),
        "-d",
        ctx.db_name,
        "-c",
        isolate_sql(),
    ]
    env = {**odoo_env(), "PGPASSWORD": str(db["password"]), "PGCONNECT_TIMEOUT": "10"}
    timeout = min(CRON_TIMEOUT_SECONDS, ctx.remaining())
    with contextlib.suppress(OSError, RuntimeError):
        return ctx.run(args, ctx.evidence / "crons.log", timeout, env) == 0
    return False


def start_server(ctx: PhaseB, results: Results) -> subprocess.Popen | None:
    """D6.3: the server in the background, until /web/login answers 200;
    `error` when it listens but answers only server errors (story 2.8 D6)."""
    with ctx.phase("odoo_start") as step:
        try:
            proc = ctx.spawn(ctx.odoo_args(), ctx.evidence / "odoo.log")
        except Exception:  # noqa: BLE001 - it could not even start
            results.setup["server"] = step.outcome = "failed"
            return None
        timeout = min(SERVER_TIMEOUT_SECONDS, ctx.remaining())
        outcome = wait_login(ctx, proc, timeout, poll=LOGIN_POLL_SECONDS)
        results.setup["server"] = outcome
        if outcome == "ok":
            return proc
        step.outcome = "failed"
        ctx.stop(proc)
        return None


# Story 2.8 D6: this many server errors in a row from /web/login, and the
# server is up but broken: waiting longer changes nothing.
SERVER_ERRORS_IN_A_ROW = 10
LOGIN_POLL_SECONDS = 1.0


def wait_login(
    ctx: PhaseB,
    proc: subprocess.Popen,
    timeout: float,
    *,
    poll: float = 1.0,
    monotonic: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
    urlopen: Callable[..., Any] = urllib.request.urlopen,
) -> str:
    """`ok` when /web/login answers 200; `error` after
    SERVER_ERRORS_IN_A_ROW answers 5xx in a row; `failed` when the server
    exits or the timeout passes (a refused connection is "not up yet")."""
    url = f"http://127.0.0.1:{ctx.http_port}/web/login"
    end = monotonic() + timeout
    errors = 0
    while monotonic() < end:
        if proc.poll() is not None:
            return "failed"
        try:
            with urlopen(url, timeout=5) as response:
                if response.status == 200:
                    return "ok"
            errors = 0
        except urllib.error.HTTPError as error:
            errors = errors + 1 if 500 <= error.code < 600 else 0
            if errors >= SERVER_ERRORS_IN_A_ROW:
                return "error"
        except (urllib.error.URLError, OSError, ValueError):
            errors = 0
        sleep(poll)
    return "failed"
