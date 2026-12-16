"""A live review's collected result, loaded and checked (story 7.6).

`collected/` (C8) holds the chosen checkpoint (`notes.json`,
`findings.json`, `e2e.json`, `checkpoint.json`, `required.jsonl`), the
runtime records of each attempt it names (`a<n>/tests.jsonl`,
`db-history.jsonl`, `env-setup.json`), and the controller's
`env-status.json` and `stop.json`. A directory with `notes.json` is a live
result (D1); one without is today's two-phase result.

`load()` checks the set again (`schemas.checkpoint_problems`), drops the
references a stop left dangling (D2), derives each test case's outcome from
Odoo's records, never from the agent (D3), applies the base comparison
(D5) and settles each required check (D4). The verdict and the text are
`render`'s. The agent's prose is kept as written: it reaches GitHub only
through the publication guard (D8). A method record's `failure` may hold
text from the anonymized copy: it is compared, never rendered (ADR 0006).
"""

from __future__ import annotations

import json
import logging
import os
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import IO, Any

from columba import schemas, session
from columba.schemas import SchemaError

log = logging.getLogger(__name__)

COLLECTED = "collected"
ENV_STATUS = "env-status.json"
STOP = "stop.json"
BASE = "base.json"  # in the archive only (story 8.1 D9)
GENERATED_SECRETS = "generated-secrets.json"
ATTEMPT_DIR = "a{n}"
INVALID_FINDINGS = "invalid_findings"
# A collected tests.jsonl is read streaming up to the collector's own bound
# (launcher.RECORD_LIMITS); a larger one is a problem, never truncated.
TESTS_MAX_BYTES = 64 * 1024 * 1024
TESTS_OVERSIZED = f"{session.TESTS}.oversized"  # written by the collector
# D12: an unreadable env-status.json or stop.json publishes as unfinished.
FALLBACK_STOP = "session_failed"

# A required check's state (D4).
MET, MISSING, UNRESOLVED = "met", "missing", "unresolved"

# Why a database is out of reach when the PR cannot be the cause (story 8.6
# D3): every reason of env-status.json but `pr_step_failed`.
ENVIRONMENT_REASONS = (
    "template_missing",
    "template_too_old",
    "ahead",
    "replay",
    "base_step_failed",
    "stack_failed",
)


def is_live(collected: Path) -> bool:
    """D1: a collected directory with notes.json is a live result."""
    return (collected / session.NOTES).is_file()


@dataclass(frozen=True)
class Refused:
    """The collected files are not a coherent checkpoint (no stop): the
    result is refused as today's invalid findings. Paths only, no values."""

    problems: tuple[str, ...]
    outcome: str = INVALID_FINDINGS


@dataclass(frozen=True)
class Invocation:
    """One `odoo-env test` run and its method records."""

    ref: str  # `T3` of the newest attempt, `a1:T3` of an earlier one
    attempt: int
    record: dict[str, Any]
    methods: tuple[dict[str, Any], ...]
    ambiguous: bool = False  # more than one invocation record for this ref

    @property
    def completed(self) -> bool:
        return self.record["completion"] == "completed"

    def selected(self, cls: str | None, method: str | None) -> list[dict[str, Any]]:
        return [
            m
            for m in self.methods
            if (cls is None or m["class"] == cls)
            and (method is None or m["method"] == method)
        ]


@dataclass(frozen=True)
class CaseResult:
    """A case of e2e.json as it publishes: dangling references dropped, a
    test case's outcome derived from the records (`derived` when it differs
    from the agent's), and its effective cause (`no` only when the base
    comparison shows the same failure, which settles a test case the agent
    left unknown too, story 8.6 D1)."""

    case: dict[str, Any]
    agent_outcome: str
    derived: bool
    cause: str  # yes | no | unknown; meaningful for a failing case

    @property
    def id(self) -> str:
        return self.case["id"]

    @property
    def outcome(self) -> str:
        return self.case["outcome"]

    @property
    def settled(self) -> bool:
        """It gives a clear result: a pass, or a failure whose cause is
        known."""
        return self.outcome == "pass" or (
            self.outcome == "fail" and self.cause in ("yes", "no")
        )


@dataclass(frozen=True)
class Check:
    """A required check and its state: `R<n>` declared by the agent, or a
    changed module, the controller's own (D4)."""

    name: str
    declared: bool
    state: str  # met | missing | unresolved


@dataclass(frozen=True)
class Base:
    """The branch and the commit of it a review ran on (story 8.1 D1), and
    the paths in conflict when the head does not merge into it (D4): the
    first ones by name, and how many in all."""

    ref: str
    sha: str
    conflicts: tuple[str, ...] = ()
    conflict_count: int = 0


@dataclass
class Report:
    collected: Path
    notes: dict[str, Any]
    findings: dict[str, Any] | None
    e2e: dict[str, Any] | None
    checkpoint: dict[str, Any]
    declared: dict[str, dict[str, Any]]
    env_status: dict[str, Any] | None
    stop: str | None
    wrap_up: str | None
    minutes: int
    attempt: int
    invocations: dict[str, Invocation]
    db_history: dict[int, list[dict[str, Any]]]
    env_setup: dict[int, dict[str, Any]]
    cases: list[CaseResult]
    modules: tuple[str, ...]  # the controller's required modules (D4)
    dropped: int = 0
    # None: generated-secrets.json missing or invalid; the guard then holds
    # the result (fail closed, gate A1).
    secrets: tuple[str, ...] | None = field(default=(), repr=False)
    # False: env.json unreadable, so the module inventory is unknown and no
    # verdict is given (gate A6).
    modules_known: bool = True
    # The agent's files as collected, before any reference was dropped or
    # any question filtered: what the guard scans (gate A2).
    raw: dict[str, Any] = field(default_factory=dict, repr=False)
    # Story 8.1: the base the review ran on, and what conflicted with it.
    base: Base | None = None

    @property
    def head_sha(self) -> str:
        return self.notes["head_sha"]

    def case_method_outcomes(self, result: CaseResult) -> dict[str, str] | None:
        """Outcomes by module.class.method, or None for ambiguous evidence."""
        case = result.case
        refs = case["test_refs"]
        if self.dropped and any(
            raw_case["id"] == result.id and raw_case["test_refs"] != refs
            for raw_case in self.raw.get(session.E2E, {}).get("cases", ())
        ):
            return None
        outcomes = {}
        for ref in refs:
            resolved = _resolve(ref, self.invocations)
            if resolved is None:
                return None
            invocation, cls, method = resolved
            if (
                method is None
                or invocation.ambiguous
                or not invocation.completed
                or invocation.record["database"] != case["database"]
                or invocation.record["profile"] != case["code"]
            ):
                return None
            selected = invocation.selected(cls, method)
            if len(selected) != 1:
                return None
            (record,) = selected
            identity = ".".join((record["module"], record["class"], method))
            if identity in outcomes:
                return None
            outcomes[identity] = record["outcome"]
        return outcomes

    @property
    def kind(self) -> str:
        return self.checkpoint.get("kind") or schemas.checkpoint_kind(self._files())

    @property
    def unfinished(self) -> bool:
        """D7: a stop, or a wrap-up signalled even with complete files."""
        return self.stop is not None or self.wrap_up is not None

    def with_stop(self, stop: str) -> Report:
        """The same result stopped for `stop` (a latched run, D9)."""
        self.stop = stop
        return self

    def stop_record(self) -> dict[str, Any]:
        """stop.json as it applies (a latched run's stop included), for the
        archive beside the published findings (C11)."""
        return {
            "schema_version": 1,
            "stop": self.stop,
            "wrap_up": self.wrap_up,
            "minutes": self.minutes,
        }

    def base_record(self) -> dict[str, Any] | None:
        """base.json, archived beside the published findings: a conflict is
        a fact of its own, not an interruption (story 8.1 D9)."""
        if self.base is None:
            return None
        return {
            "schema_version": 1,
            "base_ref": self.base.ref,
            "base_sha": self.base.sha,
            "conflicts": list(self.base.conflicts),
            "conflict_count": self.base.conflict_count,
        }

    def _files(self) -> dict[str, Any]:
        files: dict[str, Any] = {session.NOTES: self.notes}
        if self.findings is not None:
            files[session.FINDINGS] = self.findings
        if self.e2e is not None:
            files[session.E2E] = self.e2e
        return files

    def prose(self) -> dict[str, str]:
        """Every string the agent wrote in notes.json, findings.json and
        e2e.json as collected, by path, for the publication guard (D8):
        before any line validation or filtering (gate A2)."""
        found: dict[str, str] = {}
        files = self.raw or self._files()
        for name in session.CHECKPOINT_FILES:
            data = files.get(name)
            if data is not None:
                found.update(
                    (f"{name}/{path}", value)
                    for path, value in _strings(data)
                    if path != "head_sha"  # checked against the head
                )
        if self.base is not None:  # file names of the repository, posted too
            found.update(
                (f"conflicts/{n}", path) for n, path in enumerate(self.base.conflicts)
            )
        return found

    def checks(self) -> list[Check]:
        """Every required check and its state (D4)."""
        found = [
            Check(check_id, True, self._declared_state(check_id))
            for check_id in sorted(self.declared, key=_check_order)
        ]
        found += [Check(name, False, self._module_state(name)) for name in self.modules]
        return found

    def _declared_state(self, check_id: str) -> str:
        """Met by a settled case, unless one of its cases failed with an
        unknown cause: that keeps it unresolved whatever passed (gate O2)."""
        cases = [c for c in self.cases if c.case["required_check"] == check_id]
        if not cases:
            return MISSING
        if any(c.outcome == "fail" and c.cause == "unknown" for c in cases):
            return UNRESOLVED
        return MET if any(c.settled for c in cases) else UNRESOLVED

    def _attributed(self, invocation: Invocation, record: dict[str, Any]) -> bool:
        """A failed method is attributed when the records show the same
        failure on the base, cited or not (story 8.6 D1), or when a failing
        case with a known cause selects it (`no` only by a matched base
        failure, D5)."""
        if _base_shows_method(invocation, record, self.invocations):
            return True
        for case in self.cases:
            if case.outcome != "fail" or case.cause not in ("yes", "no"):
                continue
            for ref in case.case["test_refs"]:
                match = session.TEST_REF.fullmatch(ref)
                if match is None or _ref_invocation(ref) != invocation.ref:
                    continue
                if any(
                    m is record
                    for m in invocation.selected(match["cls"], match["method"])
                ):
                    return True
        return False

    def _only_other_modules(self, case: dict[str, Any], module: str) -> bool:
        """Story 8.6 D1: whether every failure a test case leaves
        unexplained is in another changed module, whose own check it keeps
        open."""
        if case["kind"] != "test":
            return False
        unexplained = [
            record["module"]
            for invocation, record in _failing(case, self.invocations)
            if not _base_shows_method(invocation, record, self.invocations)
        ]
        return bool(unexplained) and all(
            name != module and name in self.modules for name in unexplained
        )

    def _module_state(self, module: str) -> str:
        """Met by a completed `pr` invocation that ran this module's methods
        with none failing and at least one passing, or a settled browser
        case covering it. When its methods failed, each failure must show on
        the base too or be cited by a case with a known cause. Methods that
        all skipped prove nothing: unresolved (milestone 2, V3)."""
        failing: list[Invocation] = []
        clean = skipped = False
        for invocation in self.invocations.values():
            record = invocation.record
            if not invocation.completed or record["profile"] != session.PR:
                continue
            own = [m for m in invocation.methods if m["module"] == module]
            if not own:
                continue
            if any(m["outcome"] in ("fail", "error") for m in own):
                failing.append(invocation)
            elif any(m["outcome"] == "pass" for m in own):
                clean = True
            else:
                skipped = True
        failing_refs = {inv.ref for inv in failing}
        unknown = any(
            c.outcome == "fail"
            and c.cause == "unknown"
            and (
                module in c.case["modules"]
                or any(_ref_invocation(r) in failing_refs for r in c.case["test_refs"])
            )
            and not self._only_other_modules(c.case, module)
            for c in self.cases
        )
        if unknown:  # a failure of unknown cause, whatever passed (gate A3)
            return UNRESOLVED
        if failing:
            for invocation in failing:
                for record in invocation.methods:
                    if (
                        record["module"] == module
                        and record["outcome"] in ("fail", "error")
                        and not self._attributed(invocation, record)
                    ):
                        return UNRESOLVED
            return MET
        browser = [
            c
            for c in self.cases
            if c.case["kind"] == "browser" and module in c.case["modules"]
        ]
        if clean or any(c.settled for c in browser):
            return MET
        return UNRESOLVED if browser or skipped else MISSING

    def database_states(self) -> dict[str, tuple[str, str | None]]:
        """Each database's state and reason, from env-status.json (C3)."""
        if self.env_status is None:
            return {}
        return {
            name: (entry["state"], entry["reason"])
            for name, entry in self.env_status["databases"].items()
        }

    def env_problem(self) -> str | None:
        """D5: `env_failed` when no database reached `ready` (scratch
        counts), `stack_failed` when that is because the scratch database
        could not install the stack; None when one is ready or the
        environment does not apply."""
        if self.env_status is None or self.env_status["e2e"] != "runs":
            return None
        states = self.database_states()
        if any(state == "ready" for state, _ in states.values()):
            return None
        if states.get(session.SCRATCH, ("", None))[1] == "stack_failed":
            return "stack_failed"
        return "env_failed"

    def environment_holds(self, open_checks: list[Check]) -> bool:
        """Story 8.6 D3: the records alone show that every open check is
        open because Columba's test environment could not run it: the stack
        is missing, no database was ready and the PR broke none, or each case
        of a declared check is blocked on such a database. Never beside a
        failure of unknown cause, in a case or in any test run of the PR's
        code: the databases' last state does not explain an earlier one."""
        if self.env_status is None or any(
            c.outcome == "fail" and c.cause == "unknown" for c in self.cases
        ):
            return False
        if any(
            record["outcome"] in ("fail", "error")
            and not self._attributed(invocation, record)
            for invocation in self.invocations.values()
            if invocation.record["profile"] in (session.PR, session.PR_ONLY)
            for record in invocation.methods
        ):
            return False
        if self.env_status["e2e"] == "no_stack":
            return bool(open_checks)
        states = self.database_states()
        down = {
            name
            for name, (state, reason) in states.items()
            if state != "ready" and reason in ENVIRONMENT_REASONS
        }

        def held(check: Check) -> bool:
            if set(states) == down:
                return True
            cases = [
                c
                for c in self.cases
                if check.declared and c.case["required_check"] == check.name
            ]
            return bool(cases) and all(
                c.outcome == "blocked" and c.case["database"] in down for c in cases
            )

        return bool(open_checks) and all(held(check) for check in open_checks)

    def deploy_orders(self) -> list[str]:
        """The `first` of every `order` record, in order, once each."""
        seen: list[str] = []
        for attempt in sorted(self.db_history):
            for record in self.db_history[attempt]:
                first = record.get("first")
                if record["command"] == "order" and first and first not in seen:
                    seen.append(first)
        return seen


def _check_order(check_id: str) -> int:
    return int(check_id[1:])


def _strings(data: Any, path: str = "") -> Iterator[tuple[str, str]]:
    if isinstance(data, str):
        yield path, data
    elif isinstance(data, dict):
        for key, value in data.items():
            yield from _strings(value, f"{path}/{key}" if path else str(key))
    elif isinstance(data, list):
        for index, value in enumerate(data):
            yield from _strings(value, f"{path}/{index}" if path else str(index))


def _ref_invocation(ref: str) -> str:
    return ref.split("/", 1)[0]


def _read_json(path: Path) -> Any:
    return json.loads(path.read_bytes())


def collected_dir(frozen_dir: Path | None, session_dir: Path | None) -> Path | None:
    """A run's live collected directory, or None for a two-phase result:
    the result's own directory when it is live, else the review root's
    `collected/` (C2)."""
    for candidate in (
        frozen_dir,
        None if session_dir is None else session_dir.parent / COLLECTED,
    ):
        if candidate is not None and is_live(candidate):
            return candidate
    return None


def read_env(collected: Path) -> dict[str, Any] | None:
    """The review's env.json (`<review dir>/env/env.json`), validated, or
    None."""
    path = collected.parent / "env" / session.ENV_JSON
    try:
        data = _read_json(path)
        schemas.validate_env(data)
    except FileNotFoundError:
        return None
    except (OSError, ValueError, RecursionError) as error:
        log.error("%s: unreadable (%s)", path, type(error).__name__)
        return None
    return data


def read_base(review_dir: Path) -> Base | None:
    """The base and the conflict of the review's job.json (written by the
    controller, read-only to the container); None when it is unreadable."""
    try:
        job = _read_json(review_dir / "job.json")
        conflict = job.get("merge_conflict") or {"paths": [], "count": 0}
        return Base(
            str(job["base_ref"]),
            str(job["base_sha"]),
            tuple(str(path) for path in conflict["paths"]),
            int(conflict["count"]),
        )
    except (OSError, ValueError, RecursionError, KeyError, TypeError, AttributeError):
        return None


def generated_secrets(review_dir: Path) -> tuple[str, ...] | None:
    """Every secret the controller generated for the review, all attempts
    (C3), or None when the file is missing, unreadable or not
    `{"attempts": {"<n>": ["<secret>", ...]}}`: the guard then holds the
    result (fail closed, gate A1). Never logged."""
    path = review_dir / GENERATED_SECRETS
    try:
        data = _read_json(path)
    except (OSError, ValueError, RecursionError):
        log.error("%s: missing or unreadable", path)
        return None
    attempts = data.get("attempts") if isinstance(data, dict) else None
    if (
        not isinstance(attempts, dict)
        or not attempts
        or not all(
            isinstance(values, list) and all(isinstance(v, str) and v for v in values)
            for values in attempts.values()
        )
    ):
        log.error("%s: invalid", path)
        return None
    return tuple(secret for values in attempts.values() for secret in values)


def required_modules(env: dict[str, Any] | None) -> tuple[str, ...]:
    """D4: the changed Odoo modules of the PR and of companions with
    eligibility `run`."""
    if env is None:
        return ()
    companions = {c["repo"]: c["eligibility"] for c in env.get("companions") or ()}
    return tuple(
        sorted(
            name
            for name, entry in (env.get("changed_modules") or {}).items()
            if companions.get(entry["repo"], "run") == "run"
        )
    )


def load(
    collected: Path,
    env_triage: dict[str, Any] | None,
    *,
    minutes: int = 120,
) -> Report | Refused:
    """D2: load and check a live result. `env_triage` is the review's
    env.json (the changed modules and companions); `minutes` the hard
    deadline used when stop.json is unreadable."""
    files: dict[str, Any] = {}
    problems: list[str] = []
    for name in session.CHECKPOINT_FILES:
        path = collected / name
        if not path.is_file():
            continue
        try:
            files[name] = _read_json(path)
        except (OSError, ValueError, RecursionError):
            problems.append(f"{name}: not JSON")
    try:
        checkpoint = _read_json(collected / session.CHECKPOINT_META)
        schemas.validate("checkpoint", checkpoint)
    except (OSError, ValueError, RecursionError):
        problems.append(f"{session.CHECKPOINT_META}: missing or invalid")
        checkpoint = {}
    required, bad = _jsonl(collected / session.REQUIRED, session.REQUIRED)
    problems += bad

    stop, wrap_up, minutes = _stop(collected, minutes)
    env_status = read_env_status(collected)
    if env_status is None:
        stop = stop or FALLBACK_STOP

    newest = checkpoint.get("attempt") or 1
    invocations: dict[str, Invocation] = {}
    db_history: dict[int, list[dict[str, Any]]] = {}
    env_setup: dict[int, dict[str, Any]] = {}
    for directory in sorted(collected.glob("a*")):
        attempt = _attempt_number(directory.name)
        if attempt is None or not directory.is_dir():
            continue
        records, bad = _jsonl(
            directory / session.TESTS, session.TESTS, limit=TESTS_MAX_BYTES
        )
        problems += [f"a{attempt}/{p}" for p in bad]
        prefix = "" if attempt == newest else f"a{attempt}:"
        for record in records:
            if record["record"] != "invocation":
                continue
            ref = prefix + record["id"]
            methods = tuple(
                r
                for r in records
                if r["record"] == "method" and r["invocation"] == record["id"]
            )
            invocations[ref] = Invocation(
                ref, attempt, record, methods, ambiguous=ref in invocations
            )
        db_history[attempt], bad = _jsonl(
            directory / session.DB_HISTORY, session.DB_HISTORY
        )
        problems += [f"a{attempt}/{p}" for p in bad]
        setup = directory / session.ENV_SETUP
        if setup.is_file():
            try:
                data = _read_json(setup)
                schemas.validate_env_setup(data)
                env_setup[attempt] = data
            except (OSError, ValueError, RecursionError):
                problems.append(f"a{attempt}/{session.ENV_SETUP}: invalid")

    if problems and stop is None:
        return Refused(tuple(problems))
    for problem in problems:  # at a stop: what is readable still publishes
        log.warning("%s: %s", collected, problem)
    if session.NOTES not in files:
        return Refused((f"{session.NOTES}: missing",))

    # gate A7: the notes' shape before anything is read from them
    if bad := schemas.error_paths("notes", files[session.NOTES]):
        return Refused(tuple(f"{session.NOTES}: {p}" for p in bad))
    # story 7.5: the other files' shape too, before references are dropped
    for name, schema in ((session.FINDINGS, "findings"), (session.E2E, "e2e")):
        if name in files and (bad := schemas.error_paths(schema, files[name])):
            return Refused(tuple(f"{name}: {p}" for p in bad))
    raw = json.loads(json.dumps(files))
    declared = schemas.declared_checks(required, files.get(session.NOTES))
    modules = required_modules(env_triage)
    e2e_state = env_status["e2e"] if env_status is not None else "runs"
    if e2e_state in ("merge_conflict", "disabled"):
        # Story 7.2 gate A2: without E2E no module can be tested: the
        # controller's own module checks do not apply (merge_conflict keeps
        # the verdict back).
        modules = ()
    # Milestone 2 (V2): a missing or half-synced stack (`no_stack`) keeps
    # the known module checks, unmet, and the verdict back; the agent could
    # not declare checks it could not run, so coherence does not ask them.
    coherence = dict(
        invocations=invocations.keys(),
        declared=declared.keys(),
        changes_modules=bool(modules) and e2e_state != "no_stack",
    )
    found = schemas.checkpoint_problems(files, **coherence)
    dropped = 0
    if found and stop is not None:
        files, dropped = _drop_dangling(files, set(invocations), set(declared))
        found = schemas.checkpoint_problems(files, **coherence)
    if found:
        return Refused(tuple(found))

    e2e = files.get(session.E2E)
    report = Report(
        collected=collected,
        notes=files[session.NOTES],
        findings=files.get(session.FINDINGS),
        e2e=e2e,
        checkpoint=checkpoint,
        declared=declared,
        env_status=env_status,
        stop=stop,
        wrap_up=wrap_up,
        minutes=minutes,
        attempt=newest,
        invocations=invocations,
        db_history=db_history,
        env_setup=env_setup,
        cases=[],
        modules=modules,
        dropped=dropped,
        secrets=generated_secrets(collected.parent),
        modules_known=env_triage is not None,
        raw=raw,
        base=read_base(collected.parent),
    )
    report.cases = [
        _case_result(case, invocations) for case in (e2e or {}).get("cases", ())
    ]
    return report


def _attempt_number(name: str) -> int | None:
    digits = name[1:]
    return int(digits) if name.startswith("a") and digits.isdigit() else None


def _jsonl(
    path: Path, name: str, *, limit: int | None = None
) -> tuple[list[dict[str, Any]], list[str]]:
    """A collected JSON Lines file's valid records and its problems. With
    `limit`, the file is streamed line by line, with no line count bound,
    and a file larger than `limit` bytes is a problem, never cut short."""
    if limit is not None and path.with_name(TESTS_OVERSIZED).is_file():
        return [], [f"{name}: larger than {limit >> 20} MiB"]
    try:
        with path.open("rb") as handle:
            if limit is None:
                records, problems = schemas.read_jsonl(name, handle.read())
            elif os.fstat(handle.fileno()).st_size > limit:
                return [], [f"{name}: larger than {limit >> 20} MiB"]
            else:
                bounded = _Bounded(handle, limit)
                records, problems = schemas.read_jsonl(name, bounded, max_lines=None)
                if bounded.over:  # grew while read
                    return [], [f"{name}: larger than {limit >> 20} MiB"]
    except FileNotFoundError:
        return [], []
    except OSError:
        return [], [f"{name}: unreadable"]
    return records, [f"{name}: {p}" for p in problems]


class _Bounded:
    """An open binary file's lines, until `limit` bytes have been read."""

    def __init__(self, handle: IO[bytes], limit: int) -> None:
        self.handle, self.left, self.over = handle, limit, False

    def __iter__(self) -> Iterator[bytes]:
        for line in self.handle:
            self.left -= len(line)
            if self.left < 0:
                self.over = True
                return
            yield line


def _stop(collected: Path, minutes: int) -> tuple[str | None, str | None, int]:
    """D12: stop.json validated; unreadable, it is `session_failed`."""
    path = collected / STOP
    try:
        data = _read_json(path)
        schemas.validate_stop(data)
    except (OSError, ValueError, RecursionError, SchemaError) as error:
        log.error("%s: unusable (%s)", path, type(error).__name__)
        return FALLBACK_STOP, None, minutes
    return data["stop"], data["wrap_up"], data["minutes"]


def read_env_status(collected: Path) -> dict[str, Any] | None:
    """D12: env-status.json validated; unreadable, None (and the review
    publishes as unfinished)."""
    path = collected / ENV_STATUS
    try:
        data = _read_json(path)
        schemas.validate_env_status(data)
    except (OSError, ValueError, RecursionError, SchemaError) as error:
        log.error("%s: unusable (%s)", path, type(error).__name__)
        return None
    return data


def _drop_dangling(
    files: dict[str, Any], invocations: set[str], declared: set[str]
) -> tuple[dict[str, Any], int]:
    """D2, at a stop: every reference to a test run, case, finding or check
    that did not finish is dropped; a test case left without a reference is
    blocked. Returns the files and how many references were dropped."""
    files = json.loads(json.dumps(files))  # a copy
    notes = files[session.NOTES]
    findings = files.get(session.FINDINGS)
    e2e = files.get(session.E2E)
    dropped = 0
    known = declared | {c["id"] for c in notes.get("required_checks") or ()}
    cases = (e2e or {}).get("cases", [])
    case_ids = {case["id"] for case in cases}
    titles = {item["title"] for item in (findings or {}).get("findings", ())}
    for item in (findings or {}).get("findings", ()):
        verified = item.get("verified")
        if not verified:
            continue
        kept = [ref for ref in verified.get("cases", ()) if ref in case_ids]
        dropped += len(verified.get("cases", ())) - len(kept)
        verified["cases"] = kept
    for case in cases:
        for holder in (case, case.get("base")):
            if not holder:
                continue
            kept = [
                ref
                for ref in holder["test_refs"]
                if _ref_invocation(ref) in invocations
            ]
            dropped += len(holder["test_refs"]) - len(kept)
            holder["test_refs"] = kept
        if case["finding"] is not None and case["finding"] not in titles:
            case["finding"] = None
            dropped += 1
        if case["required_check"] is not None and case["required_check"] not in known:
            case["required_check"] = None
            dropped += 1
        if case["kind"] == "test" and not case["test_refs"]:
            case["outcome"], case["issue"] = "blocked", None
    return files, dropped


def _resolve(
    ref: str, invocations: dict[str, Invocation]
) -> tuple[Invocation, str | None, str | None] | None:
    match = session.TEST_REF.fullmatch(ref)
    invocation = invocations.get(_ref_invocation(ref))
    if match is None or invocation is None:
        return None
    return invocation, match["cls"], match["method"]


def _failing(case: dict[str, Any], invocations: dict[str, Invocation]):
    """The failing method records a test case's references select, with
    their invocation."""
    for ref in case["test_refs"]:
        resolved = _resolve(ref, invocations)
        if resolved is None:
            continue
        invocation, cls, method = resolved
        for record in invocation.selected(cls, method):
            if record["outcome"] in ("fail", "error"):
                yield invocation, record


def derive_outcome(case: dict[str, Any], invocations: dict[str, Invocation]) -> str:
    """D3: a test case's outcome from tests.jsonl, never the agent's; a
    browser case whose `reached` database is not its own is blocked.
    Milestone 2: a reference proves nothing (blocked) when its invocation
    ran on another database or code profile than the case states (V1), or
    when none of the methods it selects passed, all skipped (V3)."""
    if case["kind"] == "browser":
        reached = case.get("reached") or {}
        if reached.get("database") != case["database"]:
            return "blocked"
        return case["outcome"]
    if case["kind"] != "test":
        return case["outcome"]
    if not case["test_refs"]:
        return "blocked"
    failed = blocked = False
    for ref in case["test_refs"]:
        resolved = _resolve(ref, invocations)
        if resolved is None:
            blocked = True
            continue
        invocation, cls, method = resolved
        if (
            invocation.record["database"] != case["database"]
            or invocation.record["profile"] != case["code"]
        ):
            blocked = True  # V1: another database state than the case's
            continue
        selected = invocation.selected(cls, method)
        if any(m["outcome"] in ("fail", "error") for m in selected):
            failed = True
        if not invocation.completed or not any(
            m["outcome"] == "pass" for m in selected
        ):
            blocked = True  # V3: nothing selected, or only skipped methods
    if failed:
        return "fail"
    return "blocked" if blocked else "pass"


def _same_failure(one: dict[str, Any], other: dict[str, Any]) -> bool:
    """Two records of one method failed the same way: the same outcome and
    normalized failure, or the same tour that never became ready, whatever
    the outcome (story 8.6 D2). A tour's name recorded with its digits
    normalized (`<n>`) may be another tour's: it matches nothing."""
    failures = one.get("failure"), other.get("failure")
    if None in failures:
        return False
    tour = session.dead_tour(failures[0])
    if tour is not None:
        return "<" not in tour and tour == session.dead_tour(failures[1])
    return one["outcome"] == other["outcome"] and failures[0] == failures[1]


def _base_shows_method(
    invocation: Invocation,
    record: dict[str, Any],
    invocations: dict[str, Invocation],
) -> bool:
    """D5 for a failed method: it fails the same way in a completed `base`
    invocation on the same database."""
    key = (record["module"], record["class"], record["method"])
    return any(
        base.completed
        and base.record["profile"] == session.BASE
        and base.record["database"] == invocation.record["database"]
        and any(
            (m["module"], m["class"], m["method"]) == key and _same_failure(record, m)
            for m in base.methods
        )
        for base in invocations.values()
    )


def _base_shows_test(case: dict[str, Any], invocations: dict[str, Invocation]) -> bool:
    """D5 for a test case: the base shows every failing method it cites,
    and each run it cites completed on the case's own database and code, the
    PR's, so that nothing that never ran is cleared with the others (story
    8.6 D1)."""
    if case["code"] == session.BASE:
        return False
    for ref in case["test_refs"]:
        resolved = _resolve(ref, invocations)
        if (
            resolved is None
            or not resolved[0].completed
            or resolved[0].record["database"] != case["database"]
            or resolved[0].record["profile"] != case["code"]
        ):
            return False
    failing = list(_failing(case, invocations))
    return bool(failing) and all(
        _base_shows_method(invocation, record, invocations)
        for invocation, record in failing
    )


def _base_shows_case(case: dict[str, Any]) -> bool:
    """D5 for another kind: the same case re-run at `base` failed at the
    same step with the same issue."""
    base = case.get("base")
    step = case.get("failed_step")
    return (
        base is not None
        and base["outcome"] == "fail"
        and step is not None  # two unknown steps never match (gate A5)
        and base["failed_step"] == step
        and base["issue"] is not None
        and base["issue"] == case["issue"]
    )


def _case_result(
    case: dict[str, Any], invocations: dict[str, Invocation]
) -> CaseResult:
    agent = case["outcome"]
    outcome = derive_outcome(case, invocations)
    published = dict(case, outcome=outcome)
    if outcome != "fail":
        published["issue"] = None
    cause = case["caused_by_pr"]
    if outcome == "fail" and case["kind"] == "test" and cause != "yes":
        confirmed = _base_shows_test(case, invocations)
        cause = "no" if confirmed else "unknown"
    elif outcome == "fail" and cause == "no":
        cause = "no" if _base_shows_case(case) else "unknown"
    return CaseResult(published, agent, outcome != agent, cause)
