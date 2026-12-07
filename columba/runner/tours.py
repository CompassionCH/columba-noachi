"""Tours in phase B (story 2.4, FR22, FR24, ADR 0005).

After the upgrade, one Odoo process runs exactly the tour methods of the
trusted inventory (`handover/expected.json`): `--test-enable --test-tags`
with one `/module:Class.method` selector per expected method, on the
review's clone, until `--stop-after-init`. Odoo 18 runs the post-install
tests of every installed module when no `-u` is given, so none is.

The results come from Odoo's log, `evidence/tours.log`, read while it is
written, so each method is recorded with `ctx.record` as soon as the next
one starts: a cutoff at the deadline keeps the methods already done.
A method is `pass`, `fail` (a failure or an error, its class's
`setUpClass` and, for its last method, `tearDownClass` included),
`skipped` (Odoo skipped it, or the base skips it by decorator:
`skipped_in_base`, never run), `missing` (Odoo finished the post tests and
never started it, even when it exits 0) or `blocked` (no result: the run
timed out, was cut, or ended without its "N post-tests in" line while the
method was running or not yet started).

A method is settled only when the next test starts or the post tests end:
Odoo 18 logs no per-test end record (`stopTest` only collects stats), so
the next class's `setUpClass` time counts in the previous method.

Case IDs are `T<n>.<method>`; `failed_step` and `issue` stay null: the
details stay in the log, on the machine.

Story 5.5: a tour the hand-over kept in company contexts (`both_ch`,
`both_pl`) runs once per context, its case IDs suffixed `@<context>`: one
Odoo run per context, after the admin's active company is set to the
context's, and the admin's company is set back after the last one. The runs
without a context come first, as before. The runs of a context that was not
set up are blocked.
"""

from __future__ import annotations

import os
import re
import subprocess
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from columba.contexts import ACTIVE
from columba.runner.e2e import (
    PhaseB,
    expected_cases,
    odoo_env,
    set_admin_company,
)

TIMEOUT_SECONDS = 20 * 60  # D2
POLL_SECONDS = 2.0
# evidence/tours.log; Odoo writes evidence/tours/<db>/screenshots/. A run
# in a company context uses tours@<context> (story 5.5).
NAME = "tours"

SELECTOR = re.compile(
    r"^/([a-z0-9_]{1,80}):([A-Za-z_][A-Za-z0-9_]{0,80})(?:\.(test_[A-Za-z0-9_]{1,80}))?$"
)
# Odoo's log format (odoo/netsvc.py):
# '%(asctime)s %(pid)s %(levelname)s %(dbname)s %(name)s: %(message)s'
RECORD = re.compile(
    r"^(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d,\d{3}) \d+ ([A-Z]+) \S+ ([\w.]+): (.*)$"
)
TEST_LOGGER = re.compile(r"^odoo\.addons\.(\w+)\.")
STARTING = re.compile(r"^Starting (\w+)\.(test_\w+) \.\.\.")
FAILED = re.compile(r"^(?:FAIL|ERROR): (?:Subtest )?(\w+)\.(test_\w+)\b")
SKIPPED = re.compile(r"^skipped (\w+)\.(test_\w+) : ")
# A class-level error or skip (odoo/tests/suite.py, an _ErrorHolder): after
# setUpClass its methods never start; after tearDownClass the class's last
# method fails.
CLASS_LEVEL = re.compile(
    r"^(FAIL|ERROR|skipped):? (setUpClass|tearDownClass)"
    r" \(odoo\.addons\.(\w+)\.[\w.]*\.(\w+)\)"
)
POST_START = "Starting post tests"
POST_END = re.compile(r"^\d+ post-tests in ")
# The traceback after a FAIL or ERROR record (odoo/tests/result.py logError:
# the record's message is "FAIL: <test>\n<traceback>"): frames are indented;
# the first line at column 0 after them is "<ExceptionClass>[: <message>]".
TRACEBACK = "Traceback (most recent call last):"
EXCEPTION = re.compile(r"^([A-Za-z_][\w.]*)(?:: ?(.*))?$")

Key = tuple[str, str, str]  # module, class, method
AT_INSTALL, POST_INSTALL = "at_install", "post_install"


@dataclass
class Problem:
    """A FAIL or ERROR record and the exception its traceback ends with."""

    flavour: str  # FAIL | ERROR
    exception: str | None = None
    message: str = ""


@dataclass
class Method:
    start: datetime
    end: datetime | None = None
    outcome: str = "pass"  # phase B: an error is a fail
    phase: str = POST_INSTALL
    # Story 7.4b: the first FAIL or ERROR seen for the method (its class's
    # tearDownClass error included), which tells an error from a failure.
    problem: Problem | None = None


@dataclass
class ClassError:
    """A class whose setUpClass raised: none of its methods ran."""

    at: datetime
    phase: str
    problem: Problem


@dataclass
class LogState:
    """What Odoo's log said so far, fed as it is written.

    Phase B reads `methods[*].outcome` (an error is a fail) and
    `class_outcome`; `odoo-env test` (story 7.4b) also reads each method's
    `phase` (before or after "Starting post tests"), `problem` (FAIL or
    ERROR, and its exception), `class_errors` and `post_ended` (the run
    reached its end)."""

    methods: dict[Key, Method] = field(default_factory=dict)
    class_outcome: dict[tuple[str, str], str] = field(default_factory=dict)
    class_errors: dict[tuple[str, str], ClassError] = field(default_factory=dict)
    last_of_class: dict[tuple[str, str], Key] = field(default_factory=dict)
    current: Key | None = None
    post_started: bool = False
    post_ended: bool = False
    last: datetime | None = None
    _partial: str = ""
    # The problem whose traceback the next continuation lines belong to.
    _tb: Problem | None = None
    _tb_frames: bool = False

    def feed(self, text: str) -> None:
        lines = (self._partial + text).split("\n")
        self._partial = lines.pop()
        for line in lines:
            self.line(line)

    def close(self) -> None:
        if self._partial:
            self.line(self._partial)
            self._partial = ""

    @property
    def phase(self) -> str:
        return POST_INSTALL if self.post_started else AT_INSTALL

    def line(self, line: str) -> None:
        line = line.rstrip("\r")
        match = RECORD.match(line)
        if match is None:
            self._traceback(line)  # a traceback's or a message's continuation
            return
        self._tb, self._tb_frames = None, False
        stamp, _level, logger, message = match.groups()
        at = _local(stamp)
        self.last = at
        if message.startswith(POST_START):
            self._finish(at)  # the last at-install method ends here
            self.post_started = True
            return
        if POST_END.match(message):
            self._finish(at)
            self.post_ended = True
            return
        if found := CLASS_LEVEL.match(message):
            kind, when, module, cls = found.groups()
            if when == "setUpClass":
                self.class_outcome[(module, cls)] = (
                    "skipped" if kind == "skipped" else "fail"
                )
                if kind != "skipped" and (module, cls) not in self.class_errors:
                    self._tb = Problem("ERROR" if kind == "ERROR" else "FAIL")
                    self.class_errors[(module, cls)] = ClassError(
                        at, self.phase, self._tb
                    )
            elif kind != "skipped" and (module, cls) in self.last_of_class:
                self._set(self.last_of_class[(module, cls)], "fail", kind)
            return
        module_match = TEST_LOGGER.match(logger)
        if module_match is None:
            return
        module = module_match.group(1)
        if found := STARTING.match(message):
            self._finish(at)
            key = (module, *found.groups())
            self.methods[key] = Method(start=at, phase=self.phase)
            self.last_of_class[key[:2]] = key
            self.current = key
        elif found := FAILED.match(message):
            flavour = message.split(":", 1)[0]
            self._set((module, *found.groups()), "fail", flavour)
        elif found := SKIPPED.match(message):
            self._set((module, *found.groups()), "skipped")

    def _set(self, key: Key, outcome: str, flavour: str | None = None) -> None:
        method = self.methods.get(key)
        if method is None:
            return
        if method.outcome != "fail":
            method.outcome = outcome
        if flavour is not None and method.problem is None:
            method.problem = Problem(flavour)
            self._tb = method.problem

    def _traceback(self, line: str) -> None:
        """Find the exception a FAIL or ERROR record's traceback ends with:
        the first line at column 0 after the frames (a chained exception's
        replaces it; the message's further lines are left)."""
        problem = self._tb
        if problem is None or not line.strip():
            return
        if line[0] in " \t":
            self._tb_frames = True
            return
        if line.startswith(TRACEBACK):
            self._tb_frames = False
            return
        if not self._tb_frames:
            return  # a message line, or "During handling of ..."
        self._tb_frames = False
        found = EXCEPTION.match(line)
        if found is None:
            problem.exception, problem.message = None, line
        else:
            problem.exception, problem.message = found.group(1), found.group(2) or ""

    def _finish(self, at: datetime) -> None:
        if self.current is not None:
            self.methods[self.current].end = at
            self.current = None


def _local(stamp: str) -> datetime:
    """Odoo logs local time without a zone; the runner shares the
    container's zone, so a naive time is read as local."""
    return datetime.strptime(stamp, "%Y-%m-%d %H:%M:%S,%f").astimezone()


@dataclass(frozen=True)
class Planned:
    case_id: str
    plan_id: str
    key: Key | None  # None: the class was not found, or no plan selector
    status: str | None  # expected | skipped_in_base | None (not found)
    context: str | None = None  # story 5.5: both_ch | both_pl


def planned(ctx: PhaseB) -> list[Planned]:
    """The expected cases, with the module and class of their plan's
    selector (the frozen plan, checked by the controller)."""
    where: dict[str, tuple[str, str]] = {}
    for tour in ctx.plan.get("tours") or ():
        match = SELECTOR.fullmatch(str(tour.get("test", "")))
        if match is not None:
            where[str(tour.get("id"))] = (match.group(1), match.group(2))
    found: list[Planned] = []
    for case_id, plan_id, status, context in expected_cases(ctx.expected):
        key = None
        if status is not None and plan_id in where:
            method = case_id.split("@", 1)[0].split(".", 1)[1]
            key = (*where[plan_id], method)
        found.append(Planned(case_id, plan_id, key, status, context))
    return found


def selectors(cases: list[Planned]) -> list[str]:
    """One /module:Class.method per method to run, in order, once."""
    seen: dict[str, None] = {}
    for planned_case in cases:
        if planned_case.key is not None and planned_case.status == "expected":
            module, cls, method = planned_case.key
            seen.setdefault(f"/{module}:{cls}.{method}")
    return list(seen)


def case(
    planned_case: Planned, outcome: str, duration: float | None = None
) -> dict[str, Any]:
    return {
        "id": planned_case.case_id,
        "plan_id": planned_case.plan_id,
        "layer": "tour",
        "context": planned_case.context,
        "outcome": outcome,
        "failed_step": None,
        "issue": None,
        "duration_s": None if duration is None else round(max(duration, 0.0), 1),
    }


def settle(
    planned_case: Planned, log: LogState, *, ended: bool, cut: bool
) -> dict[str, Any] | None:
    """The case's result from the log, or None while it can still change.
    `ended`: the process is over; `cut`: it was stopped (timeout, deadline)."""
    if planned_case.status is None:
        return case(planned_case, "missing")  # the class was not found
    if planned_case.status == "skipped_in_base":
        return case(planned_case, "skipped")
    if planned_case.key is None:
        return case(planned_case, "blocked")  # no selector: never run
    module, cls, _ = planned_case.key
    method = log.methods.get(planned_case.key)
    if method is not None:
        if method.end is not None:
            seconds = (method.end - method.start).total_seconds()
            return case(planned_case, method.outcome, seconds)
        if not ended:
            return None  # still running
        if method.outcome == "fail":  # a failure seen before the run stopped
            end = log.last or method.start
            return case(planned_case, "fail", (end - method.start).total_seconds())
        # Stopped, or Odoo died, in the middle of it: no result.
        return case(planned_case, "blocked")
    if (module, cls) in log.class_outcome:
        return case(planned_case, log.class_outcome[(module, cls)])
    if not ended:
        return None
    if cut or not log.post_ended:
        return case(planned_case, "blocked")  # the run did not finish
    return case(planned_case, "missing")


class Run:
    """The cases of one tour run; each recorded as soon as it is settled."""

    def __init__(self, ctx: PhaseB, cases: list[Planned]):
        self.ctx = ctx
        self.cases = cases
        self.log = LogState()
        self.done: dict[str, dict[str, Any]] = {}

    def update(self, *, ended: bool = False, cut: bool = False) -> None:
        for planned_case in self.cases:
            if planned_case.case_id in self.done:
                continue
            result = settle(planned_case, self.log, ended=ended, cut=cut)
            if result is None:
                continue
            self.done[planned_case.case_id] = result
            self._event(planned_case, result)
            self.ctx.record(result)

    def _event(self, planned_case: Planned, result: dict[str, Any]) -> None:
        """D4: a `tour` event for each method Odoo started, timed by the log."""
        if planned_case.key is None or planned_case.status != "expected":
            return
        method = self.log.methods.get(planned_case.key)
        if method is None:
            return
        end = method.end or self.log.last or method.start
        self.ctx.event(
            "tour",
            method.start.isoformat(timespec="milliseconds"),
            max(end, method.start).isoformat(timespec="milliseconds"),
            result["outcome"],
            planned_case.case_id,
        )

    def results(self) -> list[dict[str, Any]]:
        return [self.done[c.case_id] for c in self.cases if c.case_id in self.done]


def run(
    ctx: PhaseB,
    *,
    timeout: float = TIMEOUT_SECONDS,
    poll: float = POLL_SECONDS,
    monotonic: Callable[[], float] = time.monotonic,
) -> list[dict[str, Any]]:
    """Run the planned tours on the clone; one case per expected method and
    context, one Odoo run per context (story 5.5 D4)."""
    groups: dict[str | None, list[Planned]] = {}
    for planned_case in planned(ctx):
        groups.setdefault(planned_case.context, []).append(planned_case)
    results: list[dict[str, Any]] = []
    in_context = False
    try:
        for context in sorted(groups, key=lambda c: (c is not None, c or "")):
            cases = groups[context]
            if context is None:
                results += run_once(ctx, cases, timeout, poll, monotonic)
                continue
            company = ctx.contexts.companies.get(ACTIVE.get(context, ""))
            if not ctx.contexts.ready(context):
                results += _blocked(ctx, cases)
                continue
            in_context = True
            if not set_admin_company(ctx, company):
                results += _blocked(ctx, cases)
                continue
            name = f"tours@{context}"
            results += run_once(ctx, cases, timeout, poll, monotonic, name)
    finally:
        if in_context:
            set_admin_company(ctx, ctx.contexts.admin_company)
    return results


def _blocked(ctx: PhaseB, cases: list[Planned]) -> list[dict[str, Any]]:
    """A context that was not set up: none of its runs has a result; a
    class not found stays `missing`, as the controller expects."""
    found = [
        case(planned_case, "missing" if planned_case.status is None else "blocked")
        for planned_case in cases
    ]
    for result in found:
        ctx.record(result)
    return found


def run_once(
    ctx: PhaseB,
    cases: list[Planned],
    timeout: float,
    poll: float,
    monotonic: Callable[[], float],
    name: str = NAME,
) -> list[dict[str, Any]]:
    """One Odoo run of `cases`; its log is `evidence/<name>.log`."""
    tags = selectors(cases)
    tours = Run(ctx, cases)
    with ctx.phase("tours") as step:
        if not tags:
            tours.update(ended=True)
            step.outcome = "skipped"
            return tours.results()
        limit = min(timeout, ctx.remaining())
        if limit <= 0:
            tours.update(ended=True, cut=True)
            step.outcome = "timeout"
            return tours.results()
        log_path = ctx.evidence / f"{name}.log"
        shots = ctx.evidence / name
        args = ctx.odoo_args(
            "--test-enable",
            "--test-tags",
            ",".join(tags),
            "--stop-after-init",
            "--http-port",
            str(ctx.http_port),
            "--screenshots",
            str(shots),
        )
        env = {**odoo_env(), "QUEUE_JOB__NO_DELAY": "1"}
        try:
            shots.mkdir(exist_ok=True)
            proc = ctx.spawn(args, log_path, env)
        except Exception:  # noqa: BLE001 - it could not even start
            tours.update(ended=True, cut=True)
            step.outcome = "failed"
            return tours.results()
        cut = _follow(ctx, proc, tours, log_path, limit, poll, monotonic)
        tours.update(ended=True, cut=cut)
        if cut:
            step.outcome = "timeout"
        elif not tours.log.post_ended:
            step.outcome = "failed"
    return tours.results()


def _follow(
    ctx: PhaseB,
    proc: subprocess.Popen,
    tours: Run,
    log_path: Path,
    limit: float,
    poll: float,
    monotonic: Callable[[], float],
) -> bool:
    """Read the log while Odoo runs, recording what is settled; True when
    the run was stopped (the timeout, or the deadline's cut)."""
    end = monotonic() + limit
    try:
        fd = os.open(log_path, os.O_RDONLY | os.O_NOFOLLOW)
    except OSError:
        ctx.stop(proc)
        return True
    with os.fdopen(fd, "rb") as log:
        while True:
            try:
                proc.wait(timeout=max(0.0, min(poll, end - monotonic())))
                stopped = False
            except subprocess.TimeoutExpired:
                stopped = monotonic() >= end
                if stopped:
                    ctx.stop(proc)
            tours.log.feed(log.read().decode("utf-8", "replace"))
            if stopped or proc.poll() is not None:
                tours.log.close()
                return stopped or ctx.cut_done
            tours.update()
