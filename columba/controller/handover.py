"""The hand-over between phase A and phase B (story 2.3, ADR 0006).

When the runner says phase A is done, the controller freezes phase A's
results, computes the trusted inventory, and only then gives the container
its own clone of the template and a way to reach it:

1. freeze `findings.json` and `e2e-plan.json` (the frozen copies are the
   only ones used from now on);
2. the inventory (`inventory.py`), written as `expected.json`;
3. the clone (`pg.create_review_db`), timed as the `clone` phase;
4. `handover/`: the plan, the inventory, the deadline, the database access
   and Odoo's configuration, for the container's uid only;
5. the review's read-only GitHub token revoked (phase B needs none);
6. the container joins the E2E network (only now can it reach PostgreSQL);
7. `handover/go`, last.

Any failure drops the clone and writes `handover/abort`; the review then
publishes its phase A results. After the run, `frozen/e2e.json` says what
happened (README, "2.3 -> 2.6").
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import secrets
import sqlite3
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from columba import phases
from columba.config import Config
from columba.controller import inventory

log = logging.getLogger(__name__)

PHASE_A_DONE = "phase A done"  # the runner's progress step that asks for it
DATASETS = ("anonymized", "fixture")
BLOCKED = (
    "template_missing",
    "template_too_old",
    "findings_invalid",
    "plan_invalid",
    "handover_failed",
    "upgrade_failed",
    "upgrade_timeout",
    "server_failed",
    "phase_b_timeout",
    "phase_b_interrupted",
    "results_invalid",
)
NOT_APPLICABLE = "no_module_no_case"


@dataclass(frozen=True)
class E2EStart:
    """What the controller decided before the run (D1)."""

    enabled: bool = False
    runs: bool = False  # enabled and the template usable: phase B may follow
    dataset: str | None = None
    blocked: str | None = None  # template_missing | template_too_old
    template_age_days: float | None = None


DISABLED = E2EStart()


def decide(cfg: Config, state: Any, template_status: Callable[..., Any]) -> E2EStart:
    """E2E runs when it is enabled and the template is usable (2.1's
    `template_status`, the only source of the dataset label)."""
    if not cfg.e2e.enabled:
        return DISABLED
    status = template_status(state, cfg)
    age = status.age_days
    if not status.usable:
        reason = status.reason if status.reason in BLOCKED else "template_missing"
        return E2EStart(True, False, status.dataset, reason, age)
    if status.dataset not in DATASETS:
        return E2EStart(True, False, None, "template_missing", age)
    return E2EStart(True, True, status.dataset, None, age)


def total_minutes(cfg: Config, start: E2EStart) -> int:
    """The container's whole deadline: phase A keeps review.timeout_minutes
    (the GitHub token's hour); phase B adds e2e.timeout_minutes."""
    extra = cfg.e2e.timeout_minutes if start.runs else 0
    return cfg.review.timeout_minutes + extra


def e2e_json(
    start: E2EStart,
    *,
    blocked: str | None = None,
    not_applicable: str | None = None,
) -> dict[str, Any]:
    """`frozen/e2e.json`: the run's E2E status for the check and the render."""
    if not start.enabled:
        return {"enabled": False}
    reason = start.blocked or blocked
    assert reason is None or reason in BLOCKED
    age = start.template_age_days
    return {
        "enabled": True,
        "dataset": start.dataset,
        "blocked": reason,
        "not_applicable": None if reason else not_applicable,
        "template_age_days": round(age, 1) if isinstance(age, int | float) else None,
    }


def clone_name(review_id: str) -> str:
    """The clone's (and its role's) name, as 2.1's `pg.py` makes it."""
    return "cr_" + hashlib.sha256(review_id.encode()).hexdigest()[:16]


def odoo_conf(cfg: Config, db: Any, addons_path: str, admin_password: str) -> str:
    """Odoo's configuration for phase B: the review's role and its clone
    only (no `dbfilter`, no database list), no superuser credential."""
    options = {
        "db_host": db.host,
        "db_port": str(db.port),
        "db_user": db.user,
        "db_password": db.password,
        "db_name": db.dbname,
        "list_db": "False",
        "admin_passwd": admin_password,
        "addons_path": addons_path,
        "data_dir": "/review/odoo-data",
        "http_interface": "127.0.0.1",
        "http_port": str(cfg.e2e.http_port),
        "workers": "0",
        "max_cron_threads": "0",
        "without_demo": "all",
        "server_wide_modules": "base,web",
        "limit_time_cpu": "0",  # 0: no limit
        "limit_time_real": "0",
        # RLIMIT_AS crashes Python under Rosetta, and the soft limit keeps
        # restarting the server (story 2.2): the container's --memory applies.
        "limit_memory_hard": "0",
        "limit_memory_soft": "0",
        "connect_fake": "True",
        "log_level": "info",
    }
    for value in options.values():
        if "\n" in value or "\r" in value:
            raise HandoverError("a configuration value spans lines")
    lines = ["[options]", *(f"{k} = {v}" for k, v in options.items())]
    return "\n".join(lines) + "\n"


class HandoverError(RuntimeError):
    """A hand-over step failed. The message never holds a secret."""


@dataclass(frozen=True)
class PhaseAFrozen:
    """Phase A's files, copied out of the container's reach at the freeze."""

    files: dict[str, Path]
    findings_problems: tuple[str, ...]
    plan_problems: tuple[str, ...]


@contextmanager
def timed(
    db: sqlite3.Connection | None, review_id: str, phase: str
) -> Iterator[int | None]:
    """`phases.timed`, or nothing when there is no state to record in."""
    if db is None:
        yield None
        return
    with phases.timed(db, review_id, phase) as row:
        yield row


def finish(db: sqlite3.Connection | None, row: int | None, outcome: str) -> None:
    if db is not None and row is not None:
        phases.finish(db, row, outcome)


@dataclass
class Handover:
    """One review's hand-over. `run` happens at most once, on the
    supervisor's thread, while the container waits for `go` or `abort`."""

    review_id: str
    cfg: Config = field(repr=False)
    start: E2EStart
    pr_repo: str
    base_sha: str
    head_sha: str
    base_dir: Path
    pr_dir: Path  # the read-only head: the container cannot change it
    frozen_dir: Path
    handover_dir: Path
    pg: Any = field(repr=False)
    docker: Any = field(repr=False)
    freeze: Callable[[], PhaseAFrozen] = field(repr=False)
    revoke_github: Callable[[], bool] = field(repr=False)
    addons_path: Callable[[Config, str], str] = field(repr=False)
    git_env: Mapping[str, str] = field(repr=False, default_factory=dict)
    db: sqlite3.Connection | None = field(repr=False, default=None)
    file_mode: int = 0o600
    now: Callable[[], datetime] = field(repr=False, default=lambda: datetime.now(UTC))
    stopped: Callable[[], bool] = field(repr=False, default=lambda: False)
    # What happened, for e2e.json and the collect.
    deadline: datetime | None = None
    requested: bool = False
    frozen: PhaseAFrozen | None = None
    blocked: str | None = None
    not_applicable: str | None = None
    clone_attempted: bool = False
    go: bool = False

    def begin(self) -> None:
        """The container started: the absolute deadline of the whole run."""
        minutes = total_minutes(self.cfg, self.start)
        self.deadline = self.now() + timedelta(minutes=minutes)

    def run(self, container_id: str) -> None:
        self.requested = True
        if self.deadline is None:
            self.begin()
        with timed(self.db, self.review_id, "handover") as row:
            try:
                outcome = self._steps(container_id)
            except Exception as error:  # noqa: BLE001 - every failure aborts
                log.warning(
                    "review %s: hand-over failed (%s)",
                    self.review_id,
                    type(error).__name__,
                )
                outcome = self._abort("handover_failed")
            if outcome != "ok":
                finish(self.db, row, outcome)

    def _steps(self, container_id: str) -> str:
        # 1. Freeze: from now on only the frozen copies are used.
        self.frozen = self.freeze()
        if self.frozen.findings_problems:
            return self._abort("findings_invalid")
        if self.frozen.plan_problems:
            return self._abort("plan_invalid")
        plan = json.loads(self.frozen.files["e2e-plan.json"].read_bytes())
        # 2. The trusted inventory, from the code only.
        changed = inventory.changed_paths(
            self.pr_dir, self.base_sha, self.head_sha, self.git_env
        )
        stack = self.cfg.e2e.stack_dir.resolve()
        found = inventory.build(
            plan, changed, base=self.base_dir, head=self.pr_dir, stack=stack
        )
        expected = json.dumps(found.to_json(), indent=2) + "\n"
        _write(self.frozen_dir / "expected.json", expected, 0o600)
        if not found.has_modules and not plan["tours"] and not plan["browser"]:
            self.not_applicable = NOT_APPLICABLE
            self._signal("abort")
            return "skipped"
        if self.stopped():
            return self._abort("phase_b_interrupted")
        # 3. The clone, for a role of this review only.
        with timed(self.db, self.review_id, "clone"):
            self.clone_attempted = True
            review_db = self.pg.create_review_db(self.review_id)
        if self.stopped():
            return self._abort("phase_b_interrupted")
        # 4. What phase B needs, for the container's uid only.
        assert self.deadline is not None
        conf = odoo_conf(
            self.cfg,
            review_db,
            self.addons_path(self.cfg, self.pr_repo),
            secrets.token_urlsafe(24),
        )
        access = {
            "host": review_db.host,
            "port": review_db.port,
            "dbname": review_db.dbname,
            "user": review_db.user,
            "password": review_db.password,
        }
        files = {
            "plan.json": self.frozen.files["e2e-plan.json"].read_text(encoding="utf-8"),
            "expected.json": expected,
            "deadline": self.deadline.isoformat(timespec="seconds") + "\n",
            "db.json": json.dumps(access) + "\n",
            "odoo.conf": conf,
        }
        for name, text in files.items():
            _write(self.handover_dir / name, text, self.file_mode)
        # 5. Phase B needs no GitHub access.
        if not self.revoke_github():
            raise HandoverError("the GitHub token was not revoked")
        # 6. Only now can the container reach PostgreSQL.
        self.docker.connect(self.cfg.e2e.network, container_id)
        if self.stopped():
            return self._abort("phase_b_interrupted")
        # 7. Go, last.
        self._signal("go")
        self.go = True
        return "ok"

    def _abort(self, reason: str) -> str:
        self.blocked = reason
        if self.clone_attempted:
            self.drop()
        try:
            self._signal("abort")
        except OSError:
            log.warning("review %s: handover/abort not written", self.review_id)
        return "failed"

    def _signal(self, name: str) -> None:
        _write(self.handover_dir / name, "", self.file_mode)

    def drop(self) -> bool:
        """Drop the clone and its role (idempotent); False if it failed."""
        try:
            self.pg.drop_review_db(self.review_id)
        except Exception as error:  # noqa: BLE001 - reported, dropped at restart
            log.error(
                "review %s: clone not dropped (%s)",
                self.review_id,
                type(error).__name__,
            )
            return False
        return True

    def cleanup(self) -> str | None:
        """After the run, also when it failed: the `cleanup` phase's clone
        drop. Returns a cleanup code if the clone may remain."""
        if not self.clone_attempted:
            return None
        return None if self.drop() else "clone_not_dropped"


def _write(path: Path, text: str, mode: int) -> None:
    """A new file the controller writes in a directory it owns."""
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
    fd = os.open(path, flags, mode)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        os.fchmod(f.fileno(), mode)
        f.write(text)


def outcome_after_run(
    handover: Handover | None,
    *,
    ended: str,
    exit_code: int | None,
    cases: Path | None,
) -> str | None:
    """The `blocked` value of a run that was handed over (D7): what the
    controller saw first, then the setup steps `cases.json` reports."""
    if handover is None or handover.blocked is not None or not handover.go:
        return handover.blocked if handover else None
    if ended == "timeout":
        return "phase_b_timeout"
    if ended == "stopped" or exit_code not in (0, None):
        return "phase_b_interrupted"
    setup = _setup(cases)
    upgrade = setup.get("upgrade")
    if upgrade == "failed":
        return "upgrade_failed"
    if upgrade == "timeout":
        return "upgrade_timeout"
    if setup.get("server") in ("failed", "timeout"):
        return "server_failed"
    return None


def _setup(cases: Path | None) -> dict[str, Any]:
    """Only the two setup enums of an untrusted file; 2.6 checks the rest."""
    if cases is None:
        return {}
    try:
        data = json.loads(cases.read_bytes())
    except (OSError, ValueError, RecursionError):
        return {}
    setup = data.get("setup") if isinstance(data, dict) else None
    if not isinstance(setup, dict):
        return {}
    return {
        key: setup[key]
        for key in ("upgrade", "server")
        if setup.get(key) in ("ok", "failed", "timeout", "not_run")
    }


def import_events(db: sqlite3.Connection, review_id: str, path: Path | None) -> int:
    """Phase B's events into `phases`; refused lines are counted in the
    log, their values never printed. Returns how many were imported."""
    if path is None:
        return 0
    try:
        raw = path.read_bytes()
    except OSError:
        return 0
    events, problems = phases.read_events(raw)
    container = [e for e in events if e.phase in phases.CONTAINER_PHASES]
    refused = len(problems) + len(events) - len(container)
    for event in container:
        phases.record(db, review_id, event)
    if refused:
        log.warning("review %s: %d phase events refused", review_id, refused)
    return len(container)


def drop_orphans(pg: Any, running_review_ids: set[str], known: set[str]) -> list[str]:
    """FR31, on controller start: drop the clones of reviews not running.
    `known` holds review IDs from the state, to find a clone's review by
    its name; a clone no known review explains is left and reported."""
    orphans = set(pg.orphan_review_dbs(running_review_ids))
    by_name = {clone_name(rid): rid for rid in known - running_review_ids}
    dropped = []
    for name in sorted(orphans):
        review_id = by_name.get(name)
        if review_id is None:
            log.warning("orphan clone %s: no known review; left in place", name)
            continue
        try:
            pg.drop_review_db(review_id)
        except Exception as error:  # noqa: BLE001 - tried again next start
            log.error("orphan clone %s not dropped (%s)", name, type(error).__name__)
            continue
        dropped.append(name)
    return dropped
