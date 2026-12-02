"""The hand-over between phase A and phase B (story 2.3, ADR 0006).

When the runner says phase A is done, the controller freezes phase A's
results, computes the trusted inventory, and only then gives the container
its own clone of the template and a way to reach it:

1. freeze `findings.json` and `e2e-plan.json` (the frozen copies are the
   only ones used from now on);
2. the inventory (`inventory.py`), from the code;
3. the clone (`pg.create_review_db`), timed as the `clone` phase; then
   what production has installed, read on the clone (the template takes
   no connections), gives the catch-up (story 2.7); the inventory is
   written as `expected.json`;
4. `handover/`: the plan, the inventory, the deadline, the database access,
   Odoo's configuration and `wiring.json` (README E5, C3), for the
   container's uid only; with the staging proxy on, the clone's Connect
   dummies (story 5.2);
5. the review's read-only GitHub token revoked (phase B needs none);
6. the container joins the E2E network (only now can it reach PostgreSQL);
7. `handover/go`, last, right after the review's staging window opens
   (story 5.2 D8); the launcher closes it when phase B ends.

Any failure drops the clone and writes `handover/abort`; the review then
publishes its phase A results. After the run, `frozen/e2e.json` says what
happened (README, "2.3 -> 2.6").
"""

from __future__ import annotations

import json
import logging
import os
import secrets
import sqlite3
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from columba import contexts, phases
from columba.config import Config
from columba.controller import inventory
from columba.controller.staging import (
    CONNECT_FAKE,
    DUMMY_PARAMETERS,
    STAGING,
    Staging,
)

log = logging.getLogger(__name__)

PHASE_A_DONE = "phase A done"  # the runner's progress step that asks for it
DATASETS = ("anonymized", "fixture")
BLOCKED = (
    "template_missing",
    "template_too_old",
    "findings_invalid",
    "plan_invalid",
    "handover_failed",
    "catch_up_failed",
    "upgrade_failed",
    "upgrade_timeout",
    "server_failed",
    "server_error",
    "phase_b_timeout",
    "phase_b_interrupted",
    "results_invalid",
)
NOT_APPLICABLE = "no_module_no_case"
PR_ADDONS, BASE_ADDONS = "/review/pr", "/review/base"  # as the container sees them
# Story 2.7 D2: every module of the PR is not installed in production.
NOT_INSTALLED = "modules_not_installed"
# Story 2.8 D3: the PR does not merge cleanly into its base (the PR's state).
MERGE_CONFLICT = "merge_conflict"

# Story 5.3 D1: PayU's public sandbox POS (PLN), the values PayU publishes
# for testing at
# https://developers.payu.com/europe/docs/testing/sandbox/ (fetched
# 2026-12-02). They are public test values, not secrets. The keys are the
# credential fields of payment_payu_gpo's provider.
PAYU_SANDBOX_POS = {
    "payu_gpo_pos_id": "300746",
    "payu_gpo_client_id": "300746",
    "payu_gpo_client_secret": "2ee86a66e5d97e3fadc400c9f19b065d",
    "payu_gpo_second_key": "b6ca15b0d1020e8094d9b5f8d163db54",
}
# The modules whose installation a `payments` key speaks of (D3).
PAYU_MODULE, POSTFINANCE_MODULE = "payment_payu_gpo", "payment_postfinance_flex"
# The `payments` values of wiring.json (contract C3); a key is null when its
# module is not installed on the clone. PostFinance gets no credentials until
# the team has a test space (ADR 0010).
SANDBOX, NO_CREDENTIALS = "sandbox", "no_credentials"


@dataclass(frozen=True)
class E2EStart:
    """What the controller decided before the run (D1)."""

    enabled: bool = False
    runs: bool = False  # enabled and the template usable: phase B may follow
    dataset: str | None = None
    blocked: str | None = None  # template_missing | template_too_old
    template_age_days: float | None = None
    # The approved template's identity (its database OID): the clone must
    # come from that database, checked again right after it is made.
    template_oid: int | None = None
    not_applicable: str | None = None  # merge_conflict, found at the prepare


DISABLED = E2EStart()


def merge_conflict(start: E2EStart) -> E2EStart:
    """Story 2.8 D3: no phase B for a PR that does not merge cleanly."""
    return replace(start, runs=False, template_oid=None, not_applicable=MERGE_CONFLICT)


def decide(
    cfg: Config,
    state: Any,
    template_status: Callable[..., Any],
) -> E2EStart:
    """E2E runs when it is enabled and the template is usable (2.1's
    `template_status`, the only source of the dataset label). The template's
    identity (OID) comes from the same approved row as its label and age."""
    if not cfg.e2e.enabled:
        return DISABLED
    status = template_status(state, cfg)
    age = status.age_days
    if not status.usable:
        reason = status.reason if status.reason in BLOCKED else "template_missing"
        return E2EStart(True, False, status.dataset, reason, age)
    oid = getattr(status, "oid", None)
    if status.dataset not in DATASETS or type(oid) is not int:
        return E2EStart(True, False, None, "template_missing", age)
    return E2EStart(True, True, status.dataset, None, age, oid)


def total_minutes(cfg: Config, start: E2EStart) -> int:
    """The container's whole deadline: phase A keeps review.timeout_minutes
    (its GitHub token renewed meanwhile, story 3.2); phase B adds
    e2e.timeout_minutes."""
    extra = cfg.e2e.timeout_minutes if start.runs else 0
    return cfg.review.timeout_minutes + extra


def e2e_json(
    start: E2EStart,
    *,
    blocked: str | None = None,
    not_applicable: str | None = None,
    base_ref: str | None = None,
    base_sha: str | None = None,
    wiring: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """`frozen/e2e.json`: the run's E2E status for the check and the render.
    `base_ref` and `base_sha` name the base the PR was merged into for
    phase B (story 2.8), or did not merge into. `wiring`: the hand-over's
    `wiring.json` (contract C3), when it wrote one."""
    if not start.enabled:
        return {"enabled": False}
    reason = start.blocked or blocked
    assert reason is None or reason in BLOCKED
    age = start.template_age_days
    data = {
        "enabled": True,
        "dataset": start.dataset,
        "blocked": reason,
        "not_applicable": None if reason else start.not_applicable or not_applicable,
        "template_age_days": round(age, 1) if isinstance(age, int | float) else None,
    }
    if base_ref is not None and base_sha is not None:
        data |= {"base_ref": base_ref, "base_sha": base_sha}
    if wiring is not None:
        data["wiring"] = wiring
    return data


def odoo_conf(
    cfg: Config,
    db: Any,
    addons_path: str,
    admin_password: str,
    connect: tuple[str, str] | None = None,
) -> str:
    """Odoo's configuration for phase B: the review's role and its clone
    only (no `dbfilter`, no database list), no superuser credential.
    `connect`: the staging proxy's (connect_url, connect_token_server) for
    this review (story 5.2 D5); without it Connect stays faked."""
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
    if connect is not None:
        options["connect_url"], options["connect_token_server"] = connect
        options["connect_fake"] = "False"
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
    """`phases.timed`, best effort: a timing row that cannot be written is
    logged and never stops the step it times (nor its cleanup)."""
    row = start(db, review_id, phase)
    try:
        yield row
    except BaseException:
        finish(db, row, "failed")
        raise
    finish(db, row, "ok")


def start(db: sqlite3.Connection | None, review_id: str, phase: str) -> int | None:
    if db is None:
        return None
    try:
        return phases.record(db, review_id, phases.Event(phase, phases.now()))
    except Exception as error:  # noqa: BLE001 - timing never blocks a step
        log.warning("review %s: %s not timed (%s)", review_id, phase, _kind(error))
        return None


def finish(db: sqlite3.Connection | None, row: int | None, outcome: str) -> None:
    if db is None or row is None:
        return
    try:
        phases.finish(db, row, outcome)
    except Exception as error:  # noqa: BLE001 - timing never blocks a step
        log.warning("phase row %d not finished (%s)", row, _kind(error))


def _kind(error: BaseException) -> str:
    return type(error).__name__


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
    pr_dir: Path  # the PR merged into its base (2.8), read-only to the container
    frozen_dir: Path
    handover_dir: Path
    pg: Any = field(repr=False)
    docker: Any = field(repr=False)
    freeze: Callable[[], PhaseAFrozen] = field(repr=False)
    revoke_github: Callable[[], bool] = field(repr=False)
    addons_path: Callable[[Config, str], str] = field(repr=False)
    # The stack's pinned copy of the PR's repo (its submodule directory),
    # which Odoo does not see: /review/pr or /review/base replaces it.
    pr_in_stack: Callable[[Config, str], tuple[Path, ...]] = field(
        repr=False, default=lambda cfg, repo: ()
    )
    git_env: Mapping[str, str] = field(repr=False, default_factory=dict)
    # Story 5.5 D7: the job's triage from job.json (`companies`, `mc_hints`)
    triage: Callable[[], Any] = field(repr=False, default=lambda: None)
    db: sqlite3.Connection | None = field(repr=False, default=None)
    # Story 5.2: the staging proxy when it runs, and the review's metering
    # token its URLs carry.
    staging: Staging | None = field(repr=False, default=None)
    proxy_token: str = field(repr=False, default="")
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
    wiring: dict[str, Any] | None = None  # handover/wiring.json, once written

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
        effective = self._contexts(plan)
        # 2. The trusted inventory, from the code only.
        changed = inventory.changed_paths(
            self.pr_dir, self.base_sha, self.head_sha, self.git_env
        )
        stack = self.cfg.e2e.stack_dir.resolve()
        found = inventory.build(
            plan, changed, base=self.base_dir, head=self.pr_dir, stack=stack
        )
        nothing_planned = not plan["tours"] and not plan["browser"]
        if not found.has_modules and nothing_planned:
            _write(self.frozen_dir / "expected.json", _json(found, effective), 0o600)
            self.not_applicable = NOT_APPLICABLE
            self._signal("abort")
            return "skipped"
        if self.stopped():
            return self._abort("phase_b_interrupted")
        # 3. The clone, for a role of this review only.
        with timed(self.db, self.review_id, "clone"):
            self.clone_attempted = True
            review_db = self.pg.create_review_db(self.review_id)
            # The clone must come from the approved template: a promotion
            # between the decision and the clone would change its data and
            # its dataset label.
            oid = self.pg.database_oid(self.cfg.e2e.template)
            if oid is None or oid != self.start.template_oid:
                raise HandoverError("the template changed before the clone")
        # 3b. Story 2.7: what the next deployment of the base branch would
        # upgrade, from what production has installed.
        installed = self.pg.installed_modules(review_db.dbname)
        inventory.catch_up(
            found,
            installed,
            base=self.base_dir,
            stack=stack,
            series=self.cfg.e2e.stack_branch,
            pr_in_stack=self.pr_in_stack(self.cfg, self.pr_repo),
        )
        if found.missing_in_stack:
            log.info(
                "review %s: %d installed modules not in the stack: %s",
                self.review_id,
                len(found.missing_in_stack),
                ", ".join(found.missing_in_stack),
            )
        expected = _json(found, effective)
        _write(self.frozen_dir / "expected.json", expected, 0o600)
        if found.not_installed and not found.has_modules and nothing_planned:
            self.not_applicable = NOT_INSTALLED
            self.drop()
            self._signal("abort")
            return "skipped"
        if self.stopped():
            return self._abort("phase_b_interrupted")
        # 4. What phase B needs, for the container's uid only.
        assert self.deadline is not None
        addons = self.addons_path(self.cfg, self.pr_repo)
        admin = secrets.token_urlsafe(24)
        connect = None
        if self.staging is not None:
            # Story 5.2 D3: dummies on the clone, the real values on the host.
            self.pg.set_parameters(review_db.dbname, dict(DUMMY_PARAMETERS))
            connect = self.staging.urls(self.proxy_token)
        # Story 5.3: PayU's public sandbox values on the clone, after the
        # import's clearing has run (the template takes no connections).
        payments = self._payments(review_db.dbname, installed)
        conf = odoo_conf(self.cfg, review_db, addons, admin, connect)
        # Story 2.7: the catch-up runs on the PR repo's base, never its head.
        base_addons = ",".join(
            BASE_ADDONS if entry == PR_ADDONS else entry for entry in addons.split(",")
        )
        if base_addons == addons:
            raise HandoverError("the addons path has no PR entry")
        catch_up_conf = odoo_conf(self.cfg, review_db, base_addons, admin, connect)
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
            "odoo-catch-up.conf": catch_up_conf,
            "wiring.json": json.dumps(wiring := self._wiring(payments)) + "\n",
        }
        for name, text in files.items():
            _write(self.handover_dir / name, text, self.file_mode)
        self.wiring = wiring
        # 5. Phase B needs no GitHub access.
        if not self.revoke_github():
            raise HandoverError("the GitHub token was not revoked")
        # 6. Only now can the container reach PostgreSQL.
        self.docker.connect(self.cfg.e2e.network, container_id)
        if self.stopped():
            return self._abort("phase_b_interrupted")
        # 7. Go, last. Story 5.2 D8: staging opens only now, after the
        # freeze, the revocation and the last stop check.
        if self.staging is not None:
            self.staging.window.open(self.review_id)
        self._signal("go")
        self.go = True
        return "ok"

    def _contexts(self, plan: dict[str, Any]) -> dict[str, dict[str, Any]]:
        """Story 5.5 D7: the company contexts each plan item runs in, from the
        job's triage and the frozen findings' impact rows; a dropped context
        is a note in this log, nothing on GitHub."""
        triage = self.triage()
        findings = json.loads(self.frozen.files["findings.json"].read_bytes())
        decided = contexts.decide(
            plan, triage if isinstance(triage, dict) else None, findings.get("impact")
        )
        for plan_id, entry in decided.items():
            for context, reason in entry["dropped"].items():
                log.info(
                    "review %s: %s runs without context %s (%s)",
                    self.review_id,
                    plan_id,
                    context,
                    reason,
                )
        return decided

    def _payments(self, dbname: str, installed: Mapping[str, str | None]) -> dict:
        """Story 5.3 D1 and D3: the clone's PayU provider of the Poland
        company gets the public sandbox values; PostFinance stays without
        credentials. Each `payments` key is null when its module is not
        installed, and nothing else ever sets a value."""
        payments: dict[str, str | None] = {
            "payu": None,
            "postfinance": NO_CREDENTIALS if POSTFINANCE_MODULE in installed else None,
        }
        if PAYU_MODULE not in installed:
            return payments
        outcome = self.pg.set_payu_sandbox(dbname, PAYU_SANDBOX_POS)
        if outcome == "wired":
            payments["payu"] = SANDBOX
        else:
            # D1: none, or more than one, Poland company (or no PayU row at
            # all): set nothing and say so in the hand-over log.
            log.info("review %s: PayU sandbox not wired (%s)", self.review_id, outcome)
        return payments

    def _wiring(self, payments: dict[str, str | None]) -> dict[str, Any]:
        """Contract C3: controller enums only."""
        return {
            "staging": STAGING if self.staging else CONNECT_FAKE,
            "payments": payments,
        }

    def end_phase_b(self) -> None:
        """Phase B ended, whatever ended it: staging closes (story 5.2 D8)."""
        if self.staging is not None:
            self.staging.window.close(self.review_id)

    def _abort(self, reason: str) -> str:
        self.end_phase_b()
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


def _json(
    found: inventory.Inventory, effective: dict[str, dict[str, Any]] | None = None
) -> str:
    """`expected.json`: the inventory, and the contexts map when a plan item
    asked for contexts (story 5.5, contract C4)."""
    data = found.to_json()
    if effective:
        data["contexts"] = effective
    return json.dumps(data, indent=2) + "\n"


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
    run: Path | None = None,
) -> str | None:
    """The `blocked` value of a run that was handed over (D7): what the
    controller saw first, then the setup steps `cases.json` reports. A step
    never reached (`not_run`) is an incomplete run, not a failure of that
    step: `phase_b_timeout` when the runner's cutoff fired (`run.json`
    says so), else `phase_b_interrupted`."""
    if handover is None or handover.blocked is not None or not handover.go:
        return handover.blocked if handover else None
    if ended == "timeout":
        return "phase_b_timeout"
    if ended == "stopped" or exit_code not in (0, None):
        return "phase_b_interrupted"
    setup = _setup(cases)
    upgrade, server = setup.get("upgrade"), setup.get("server")
    if upgrade is None:
        return None  # no readable cases.json: 2.6's check says results_invalid
    incomplete = "phase_b_timeout" if _cut_off(run) else "phase_b_interrupted"
    if setup.get("catch_up") in ("failed", "timeout"):
        return "catch_up_failed"  # the environment's, not the PR's (2.7 D3)
    if upgrade == "timeout":
        return "upgrade_timeout"
    if upgrade == "failed":
        return "upgrade_failed"
    if upgrade != "ok":
        return incomplete  # never reached
    if server == "ok":
        return None
    if server == "not_run":
        return incomplete  # never reached: the tours used the time
    if server == "error":
        return "server_error"  # listening, but /web/login answered 5xx (2.8 D6)
    return "server_failed"  # an observed start failure or start timeout


def _cut_off(run: Path | None) -> bool:
    """run.json's `e2e` enum says the deadline cutoff fired."""
    if run is None:
        return False
    try:
        data = json.loads(run.read_bytes())
    except (OSError, ValueError, RecursionError):
        return False
    return isinstance(data, dict) and data.get("e2e") == "cutoff"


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
        for key in ("catch_up", "upgrade", "server")
        if setup.get(key) in ("ok", "failed", "timeout", "not_run")
        or (key == "server" and setup.get(key) == "error")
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
        try:
            phases.record(db, review_id, event)
        except Exception as error:  # noqa: BLE001 - timing never fails a review
            log.warning(
                "review %s: phase events not imported (%s)", review_id, _kind(error)
            )
            return 0
    if refused:
        log.warning("review %s: %d phase events refused", review_id, refused)
    return len(container)


def drop_orphans(pg: Any, running_review_ids: set[str]) -> list[str]:
    """FR31: drop the clones (databases and roles) of reviews not running,
    by the names 2.1's `orphan_review_dbs` lists."""
    dropped = []
    for name in pg.orphan_review_dbs(running_review_ids):
        try:
            pg.drop_clone(name)
        except Exception as error:  # noqa: BLE001 - tried again next start
            log.error("orphan clone %s not dropped (%s)", name, _kind(error))
            continue
        dropped.append(name)
    if dropped:
        log.info("dropped %d orphan clones", len(dropped))
    return dropped
