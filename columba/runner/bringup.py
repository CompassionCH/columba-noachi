"""The bring-up (story 7.4a D8): a daemon thread the runner starts from
minute 0 that prepares `anon` and `scratch` for the review, one database
after the other, one Odoo process at a time, holding the PR's code back
until the static checkpoint. It records each step in `out/env-setup.json`
(C5), validated at every write, and in `db-history.jsonl`, and leaves no
server running.

Order:

1. `anon`, when it can carry the PR's upgrade path (state `empty` at launch:
   not a replay, no changed module `ahead`): the base step, a catch-up at
   `--code base` of env.json's `catch_up` and the changed modules installed
   and present at the base, then the schema probe; after the static gate,
   `-i`/`-u` per `partition.pr` at `--code pr`, then the isolation: `ready`.
   A failed base step is the copy's failure (`failed` at `catch_up`).
2. `scratch`, when `anon` cannot carry it (a replay, `ahead`, a failed base
   step, `unavailable`), or for the migration rehearsal when
   `rehearsal_needed`: an install from nothing at `--code base`, the
   fixture step and the probe; after the gate, the upgrade to `--code pr`
   and the isolation.
3. Otherwise, once `anon` has ended, the lowest-priority install on
   `scratch` at `--code pr` with demo data and the fixtures, so the modules'
   own tests can run; an agent's `fresh`, `rehearse` or `order` cancels it.

The steps that do not need the PR's code (both databases' base steps) run
before the gate; the PR's steps after it.
"""

from __future__ import annotations

import contextlib
import json
import threading
from collections.abc import Iterator
from pathlib import Path
from typing import Any

from columba import session
from columba.runner import odoo_env as contract
from columba.runner.odoo_env import databases
from columba.runner.odoo_env.databases import (
    Cancelled,
    LocalRuntime,
    OdooEnvError,
    Outcome,
    now,
    write_atomic,
)
from columba.schemas import validate_env_setup

ENV_PATH = contract.ENV_PATH
OUT = contract.OUT
ANON, SCRATCH = session.ANON, session.SCRATCH
BASE, PR = session.BASE, session.PR
GATE_POLL_SECONDS = 5.0
# The bring-up's paths (env-setup.schema.json).
PR_UPGRADE, REHEARSAL, PR_INSTALL, NONE = (
    "pr_upgrade",
    "rehearsal",
    "pr_install",
    "none",
)


class StepFailed(Exception):
    """A bring-up step did not pass; the database's state says so."""


class BringUp:
    def __init__(
        self,
        env_path: Path = ENV_PATH,
        out: Path = OUT,
        *,
        runtime: LocalRuntime | None = None,
        gate_poll: float = GATE_POLL_SECONDS,
    ) -> None:
        self.out = out
        self.runtime = runtime or databases.load_runtime(
            env_dir=env_path.parent, out=out, verbose=False
        )
        self.gate_poll = gate_poll
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None
        env = self.runtime.env
        self.record: dict[str, Any] = {
            "schema_version": 1,
            "static_gate": "open" if self.runtime.gate_open() else "waiting",
            "ended": False,
            "databases": {
                db: {"state": env["databases"][db]["state"], "path": NONE, "steps": []}
                for db in session.DATABASES
            },
        }

    # --- the thread ---------------------------------------------------------------

    def start(self) -> None:
        """The thread; returns at once."""
        self.write()
        self._thread = threading.Thread(target=self._main, name="bring-up", daemon=True)
        self._thread.start()

    def stop(self, timeout: float) -> None:
        """The final turn or the end: kill the running step, record it
        cancelled."""
        self._stop.set()
        self.runtime.cancel()
        if self._thread is not None:
            self._thread.join(timeout)
        with self._lock:
            for entry in self.record["databases"].values():
                for step in entry["steps"]:
                    if step["result"] in ("running", "waiting_static"):
                        step["result"] = "cancelled"
                        step["finished_at"] = now()
            self.record["ended"] = True
        self.write()

    def join(self, timeout: float | None = None) -> None:
        if self._thread is not None:
            self._thread.join(timeout)

    def stopped(self) -> bool:
        return self._stop.is_set()

    def _main(self) -> None:
        try:
            self.run()
        except Cancelled:
            pass
        except Exception:  # noqa: BLE001 - the records say where it stopped
            with self._lock:
                for entry in self.record["databases"].values():
                    for step in entry["steps"]:
                        if step["result"] in ("running", "waiting_static"):
                            step["result"] = "failed"
                            step["finished_at"] = now()
        finally:
            with self._lock:
                self.record["ended"] = True
            with contextlib.suppress(Exception):
                self.write()

    # --- records ---------------------------------------------------------------------

    def write(self) -> None:
        """out/env-setup.json, validated, atomically."""
        with self._lock:
            data = json.loads(json.dumps(self.record))
        validate_env_setup(data)
        self.out.mkdir(parents=True, exist_ok=True)
        write_atomic(self.out / session.ENV_SETUP, json.dumps(data, indent=2) + "\n")

    def entry(self, db: str) -> dict[str, Any]:
        return self.record["databases"][db]

    def set_db(self, db: str, **changes: Any) -> None:
        """The database's entry in env-setup.json and its state for
        odoo-env (state, failed_step), then written."""
        with self._lock:
            entry = self.entry(db)
            for key, value in changes.items():
                if key in ("state", "path", "failed_step", "probe"):
                    if value is None:
                        entry.pop(key, None)
                    else:
                        entry[key] = value
        store = {k: v for k, v in changes.items() if k in ("state", "failed_step")}
        if "installed" in changes:
            store["installed"] = changes["installed"]
        if "profile" in changes:
            store["profile"] = changes["profile"]
        if store:
            self.runtime.set_state(db, **store)
        self.write()

    @contextlib.contextmanager
    def step(
        self, db: str, name: str, profile: str, entry: dict[str, Any] | None = None
    ) -> Iterator[dict[str, Any]]:
        """A step of env-setup.json: `running` while inside, then the
        result the block sets (`ok` by default)."""
        with self._lock:
            if entry is None:
                entry = {
                    "step": name,
                    "profile": profile,
                    "result": "running",
                    "started_at": now(),
                    "finished_at": None,
                }
                self.entry(db)["steps"].append(entry)
            else:
                entry.update(result="running", started_at=now())
        self.write()
        try:
            yield entry
        except Cancelled:
            entry["result"] = "cancelled"
            raise
        except StepFailed:
            raise
        except OdooEnvError as error:  # psql or a refusal: the step failed
            entry["result"] = "failed"
            raise StepFailed(name) from error
        except Exception:
            entry["result"] = "failed"
            raise
        finally:
            if entry["result"] == "running":
                entry["result"] = "ok"
            entry["finished_at"] = now()
            self.write()

    def waiting(self, db: str, name: str, profile: str) -> dict[str, Any]:
        """A PR step recorded `waiting_static` until the gate opens."""
        entry = {
            "step": name,
            "profile": profile,
            "result": "waiting_static",
            "started_at": None,
            "finished_at": None,
        }
        with self._lock:
            self.entry(db)["steps"].append(entry)
        self.write()
        return entry

    def outcome(
        self, entry: dict[str, Any], outcome: Outcome, db: str, step: str
    ) -> None:
        """Copy an Odoo step's outcome into its env-setup entry and its
        db-history record; StepFailed when it did not pass."""
        rt = self.runtime
        entry["result"] = outcome.result
        if outcome.log is not None:
            entry["log"] = rt.display(outcome.log)
        rt.record(db, "bring_up", entry["profile"], outcome, step=step)
        if outcome.result == "cancelled":
            raise Cancelled("cancelled")
        if not outcome.ok:
            raise StepFailed(step)

    # --- the order --------------------------------------------------------------------

    def anon_live(self) -> bool:
        env = self.runtime.env
        if env["replay"] or env["databases"][ANON]["state"] != "empty":
            return False
        return not any(c["state"] == "ahead" for c in env["copy_state"].values())

    def run(self) -> None:
        env = self.runtime.env
        anon_ok = False
        if self.anon_live():
            self.set_db(ANON, path=PR_UPGRADE)
            anon_ok = self.anon_base()
        if not anon_ok:
            scratch_path = PR_UPGRADE
        elif env["rehearsal_needed"]:
            scratch_path = REHEARSAL
        elif env["changed_modules"]:
            scratch_path = PR_INSTALL
        else:
            scratch_path = NONE
        self.set_db(SCRATCH, path=scratch_path)
        scratch_ok = False
        if scratch_path in (PR_UPGRADE, REHEARSAL):
            scratch_ok = self.scratch_base()
        # The PR's steps, after the static gate.
        anon_wait = self.waiting(ANON, "upgrade", PR) if anon_ok else None
        scratch_wait = None
        if scratch_ok:
            scratch_wait = self.waiting(SCRATCH, "upgrade", PR)
        elif (
            scratch_path == PR_INSTALL and not self.runtime.bringup_install_cancelled()
        ):
            scratch_wait = self.waiting(SCRATCH, "install", PR)
        if anon_wait is None and scratch_wait is None:
            return
        self.wait_gate()
        if anon_wait is not None:
            self.anon_pr(anon_wait)
        if scratch_wait is not None and scratch_path == PR_INSTALL:
            self.pr_install(scratch_wait)
        elif scratch_wait is not None:
            self.scratch_pr(scratch_wait)

    def wait_gate(self) -> None:
        while not self.runtime.gate_open():
            if self._stop.wait(self.gate_poll):
                raise Cancelled("stopped")
        with self._lock:
            self.record["static_gate"] = "open"
        self.write()

    @contextlib.contextmanager
    def locked(self, db: str) -> Iterator[None]:
        with self.runtime.lock(db, exclusive=True, deadline=None, stop=self.stopped):
            yield

    def anon_base(self) -> bool:
        rt, env = self.runtime, self.runtime.env
        modules = list(env["catch_up"])
        modules += [
            m
            for m, c in sorted(env["changed_modules"].items())
            if c["installed_on_anon"] and BASE in c["present_in"]
        ]
        modules = list(dict.fromkeys(modules))
        try:
            with self.locked(ANON):
                with self.step(ANON, "catch_up", BASE) as entry:
                    if modules:
                        outcome = rt.module_step(
                            ANON,
                            BASE,
                            [],
                            modules,
                            command="bring_up",
                            timeout=rt.limit("catch_up_timeout_minutes"),
                            stop=self.stopped,
                        )
                        self.outcome(entry, outcome, ANON, "catch_up")
                    else:
                        rt.isolate(ANON, BASE)
                self.probe(ANON, BASE)
        except StepFailed as failed:
            self.set_db(ANON, state="failed", failed_step=failed.args[0])
            return False
        return True

    def probe(self, db: str, profile: str) -> None:
        with self.step(db, "probe", profile):
            rows = self.runtime.probe(db, profile)
        self.set_db(db, probe=rows)

    def scratch_base(self) -> bool:
        """An install from nothing at base, the fixtures and the probe."""
        rt, env = self.runtime, self.runtime.env
        modules = [
            m
            for m, c in sorted(env["changed_modules"].items())
            if BASE in c["present_in"]
        ]
        try:
            with self.locked(SCRATCH):
                self.install(modules, BASE, demo=False, entry=None)
                self.fixtures(BASE)
                self.probe(SCRATCH, BASE)
        except StepFailed as failed:
            self.set_db(SCRATCH, state="failed", failed_step=failed.args[0])
            return False
        rt.set_state(SCRATCH, installed=True, profile=BASE)
        return True

    def install(
        self,
        modules: list[str],
        profile: str,
        *,
        demo: bool,
        entry: dict[str, Any] | None,
        stop: Any = None,
    ) -> None:
        rt = self.runtime
        with self.step(SCRATCH, "install", profile, entry) as current:
            rt.reset_scratch()
            outcome = rt.install_scratch(
                profile,
                modules,
                demo=demo,
                command="bring_up",
                stop=stop or self.stopped,
            )
            try:
                self.outcome(current, outcome, SCRATCH, "install")
            except StepFailed:
                self.set_db(SCRATCH, state="failed", failed_step="install")
                raise
        rt.set_state(SCRATCH, installed=True, profile=profile)

    def fixtures(self, profile: str, stop: Any = None) -> None:
        rt = self.runtime
        with self.step(SCRATCH, "fixtures", profile) as entry:
            outcome = rt.fixture_step(profile, stop=stop or self.stopped)
            # The fixtures help the browser checks; a failed one is recorded
            # (and named in the log) but does not hold the PR's steps back.
            with contextlib.suppress(StepFailed):
                self.outcome(entry, outcome, SCRATCH, "fixtures")

    def anon_pr(self, entry: dict[str, Any]) -> None:
        rt = self.runtime
        try:
            with self.locked(ANON):
                with self.step(ANON, "upgrade", PR, entry) as current:
                    install, upgrade = rt.partition(ANON, PR, [], [])
                    outcome = rt.module_step(
                        ANON,
                        PR,
                        install,
                        upgrade,
                        command="bring_up",
                        timeout=rt.limit("upgrade_timeout_minutes"),
                        stop=self.stopped,
                        isolate=False,
                    )
                    self.outcome(current, outcome, ANON, "upgrade")
                with self.step(ANON, "isolate", PR):
                    rt.isolate(ANON, PR)
        except StepFailed as failed:
            self.set_db(ANON, state="failed", failed_step=failed.args[0])
            return
        self.set_db(ANON, state="ready", failed_step=None, installed=True, profile=PR)

    def scratch_pr(self, entry: dict[str, Any]) -> None:
        """The upgrade to the PR (installs what the PR or a companion adds,
        upgrades the rest); a failure leaves scratch `failed` at `upgrade`
        with its log kept."""
        rt = self.runtime
        try:
            with self.locked(SCRATCH):
                with self.step(SCRATCH, "upgrade", PR, entry) as current:
                    install, upgrade = rt.partition(SCRATCH, PR, [], [])
                    outcome = rt.module_step(
                        SCRATCH,
                        PR,
                        install,
                        upgrade,
                        command="bring_up",
                        timeout=rt.limit("upgrade_timeout_minutes"),
                        stop=self.stopped,
                        isolate=False,
                    )
                    self.outcome(current, outcome, SCRATCH, "upgrade")
                with self.step(SCRATCH, "isolate", PR):
                    rt.isolate(SCRATCH, PR)
        except StepFailed as failed:
            self.set_db(SCRATCH, state="failed", failed_step=failed.args[0], profile=PR)
            return
        self.set_db(
            SCRATCH, state="ready", failed_step=None, installed=True, profile=PR
        )

    def pr_install(self, entry: dict[str, Any]) -> None:
        """The lowest-priority install at the PR with demo data, then the
        fixtures; an agent's `fresh`, `rehearse` or `order` cancels it."""
        rt, env = self.runtime, self.runtime.env

        def cancelled() -> bool:
            return self.stopped() or rt.bringup_install_cancelled()

        if cancelled() or rt.state(SCRATCH).get("installed"):
            with self._lock:
                entry.update(result="cancelled", finished_at=now())
            self.write()
            return
        modules = [
            m
            for m, c in sorted(env["changed_modules"].items())
            if PR in c["present_in"]
        ]
        try:
            with rt.lock(SCRATCH, exclusive=True, deadline=None, stop=cancelled):
                self.install(modules, PR, demo=True, entry=entry, stop=cancelled)
                self.fixtures(PR, stop=cancelled)
        except StepFailed:
            return
        except Cancelled:
            if self.stopped():
                raise
            # The agent's own install takes scratch over.
            with self._lock:
                for step in self.entry(SCRATCH)["steps"]:
                    if step["result"] in ("running", "waiting_static"):
                        step.update(result="cancelled", finished_at=now())
            self.write()
            return
        self.set_db(
            SCRATCH, state="ready", failed_step=None, installed=True, profile=PR
        )
