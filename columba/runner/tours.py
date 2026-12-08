"""Odoo's test log, read as it is written (story 2.4, FR22, FR24, ADR 0005).

`LogState` follows an Odoo 18 test run's log and settles each test method:
`pass`, `fail` (a failure or an error, its class's `setUpClass` and, for
its last method, `tearDownClass` included) or `skipped` (Odoo skipped it),
with the traceback's exception for a failure. `odoo-env test` (story 7.4b,
`odoo_env/testing.py`) builds its method records from it.

A method is settled only when the next test starts or the post tests end:
Odoo 18 logs no per-test end record (`stopTest` only collects stats), so
the next class's `setUpClass` time counts in the previous method.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime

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
