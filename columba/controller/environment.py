"""The review environment of a live session (story 7.2, ADR 0011).

Before `docker create`, as the controller phase `environment`, the
controller prepares everything the session needs and the container cannot
make itself (it holds no key and no superuser):

1. the attempt's secrets (the role's password, the Odoo admin's, one per
   context user), appended to `<review dir>/generated-secrets.json` for the
   guard before anything else uses them;
2. one role and two databases (`pg.create_review_dbs`): `anon`, a clone of
   the anonymized template when it is usable, and `scratch`, empty with
   `pg_trgm` and `unaccent`. Nothing else is done on `scratch`: `odoo-env`
   installs and wires it (story 7.4a);
3. `anon`'s wiring for its port (URLs, Connect dummies, PayU's sandbox,
   crons off, queued jobs cancelled, the admin password), then its
   inventory: what production has installed, the stack modules behind
   (catch-up), and the copy state of each changed module (versions, the
   schema probe and, when the import recorded it, production's pin);
4. `env/`: `env.json` (no secret), `db.env` (the secrets) and one Odoo
   conf per database and profile.

After the run, `status()` gives `collected/env-status.json` and `cleanup()`
drops both databases and the role and deletes the filestore and the clones.

Everything this module writes into env.json and env-status.json is an
enum, a module name, a number or a SHA (controller text).
"""

from __future__ import annotations

import base64
import errno
import hashlib
import json
import logging
import os
import secrets
import shutil
import sqlite3
import stat
import subprocess
import tempfile
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from columba import contexts, phases, schemas, session
from columba.config import Config
from columba.controller import inventory, stack
from columba.controller.staging import CONNECT_FAKE, DUMMY, DUMMY_PARAMETERS, STAGING

log = logging.getLogger(__name__)

PHASE = "environment"
GENERATED_SECRETS = "generated-secrets.json"
RUNS, MERGE_CONFLICT, NO_STACK = "runs", "merge_conflict", "no_stack"
DISABLED = "disabled"  # e2e.enabled is false (gate A6)
TEMPLATE_REASONS = ("template_missing", "template_too_old")

# Story 5.3 D1: PayU's public sandbox POS (PLN), the values PayU publishes
# for testing at https://developers.payu.com/europe/docs/testing/sandbox/
# (fetched 2026-12-02). Public test values, not secrets; the keys are the
# credential columns of payment_payu_gpo's provider.
PAYU_SANDBOX_POS = {
    "payu_gpo_pos_id": "300746",
    "payu_gpo_client_id": "300746",
    "payu_gpo_client_secret": "2ee86a66e5d97e3fadc400c9f19b065d",
    "payu_gpo_second_key": "b6ca15b0d1020e8094d9b5f8d163db54",
}
PAYU_MODULE, POSTFINANCE_MODULE = "payment_payu_gpo", "payment_postfinance_flex"
SANDBOX, NO_CREDENTIALS = "sandbox", "no_credentials"
# env.json `wiring.public` (C3): what `odoo-env isolate` wires on scratch,
# dummies and public sandbox values only (keys `connect_*`, `payu_gpo_*`).
CONNECT_DUMMIES = {
    "connect_api_key": DUMMY,
    "connect_client": DUMMY,
    "connect_secret": DUMMY,
}
# Odoo 18's default pbkdf2-sha512 rounds (passlib's format, as
# res.users stores a password).
PBKDF2_ROUNDS = 600_000


class EnvError(RuntimeError):
    """Internal: a step failed; the message names the step only."""


@dataclass(frozen=True)
class E2EStart:
    """What the controller decided before the run (D2): E2E runs unless the
    PR does not merge (`merge_conflict`), the stack is missing (`no_stack`)
    or E2E is off in the config (`disabled`); the anonymized template's
    status decides only whether `anon` exists."""

    e2e: str = NO_STACK  # RUNS | MERGE_CONFLICT | NO_STACK | DISABLED
    template_usable: bool = False
    template_reason: str | None = "template_missing"
    dataset: str | None = None
    template_age_days: float | None = None
    template_oid: int | None = None
    template_identity: str | None = None  # the copy's, for the names check
    template_revisions: dict[str, str] | None = None
    stack_age_hours: float | None = None  # since its last sync (story 8.5)

    @property
    def runs(self) -> bool:
        return self.e2e == RUNS


def merge_conflict(start: E2EStart) -> E2EStart:
    return replace(start, e2e=MERGE_CONFLICT)


def decide(
    cfg: Config,
    state: Any,
    template_status: Callable[..., Any],
    *,
    revisions: Callable[[], dict[str, str] | None] = lambda: None,
) -> E2EStart:
    """D2: `disabled` when E2E is off in the config, `no_stack` when the
    stack is missing or half synced, else `runs`; the template's status,
    age, identity and production's pins (when recorded) come with it."""
    if not cfg.e2e.enabled:
        return E2EStart(DISABLED)
    if not cfg.e2e.stack_dir.resolve().is_dir():
        return E2EStart(NO_STACK)
    try:
        stack.revisions(cfg)
    except stack.StackError:
        return E2EStart(NO_STACK)
    stack_age = stack.age_hours(cfg)
    try:
        status = template_status(state, cfg)
    except Exception as error:  # noqa: BLE001 - logged by type only
        log.warning("template status unreadable (%s)", type(error).__name__)
        return E2EStart(RUNS, stack_age_hours=stack_age)
    oid = getattr(status, "oid", None)
    usable = bool(status.usable) and type(oid) is int
    reason = None if usable else status.reason
    if reason not in (None, *TEMPLATE_REASONS):
        reason = "template_missing"
    age = status.age_days if isinstance(status.age_days, int | float) else None
    return E2EStart(
        RUNS,
        template_usable=usable,
        template_reason=reason,
        dataset=status.dataset,
        template_age_days=max(0.0, age) if age is not None else None,
        template_oid=oid if usable else None,
        template_identity=status.identity if usable else None,
        template_revisions=revisions() if usable else None,
        stack_age_hours=stack_age,
    )


def odoo_conf(
    cfg: Config,
    dbs: Any,
    database: str,
    profile: str,
    *,
    pr_repo: str,
    companions: list[str],
    admin_password: str,
    connect: tuple[str, str] | None = None,
) -> str:
    """Odoo's configuration for one database and profile (D2): the
    review's role and that database only, its port from `e2e.http_ports`,
    no database list, loopback only, no superuser credential."""
    port = cfg.e2e.http_ports[session.DATABASES.index(database)]
    name = dbs.anon or dbs.role if database == session.ANON else dbs.scratch
    addons = stack.addons_path(cfg, stack.profile(profile, pr_repo, companions))
    options = {
        "db_host": dbs.host,
        "db_port": str(dbs.port),
        "db_user": dbs.role,
        "db_password": dbs.password,
        "db_name": name,
        "list_db": "False",
        "admin_passwd": admin_password,
        "addons_path": addons,
        "data_dir": session.ODOO_DATA_DIR,
        "http_interface": "127.0.0.1",
        "http_port": str(port),
        "workers": "0",
        "max_cron_threads": "0",
        "without_demo": "all",
        "server_wide_modules": "base,web",
        "limit_time_cpu": "0",
        "limit_time_real": "0",
        # RLIMIT_AS crashes Python under Rosetta (story 2.2): the
        # container's --memory applies.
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
            raise EnvError("a configuration value spans lines")
    lines = ["[options]", *(f"{k} = {v}" for k, v in options.items())]
    return "\n".join(lines) + "\n"


def pbkdf2_hash(password: str, rounds: int = PBKDF2_ROUNDS) -> str:
    """passlib's `pbkdf2_sha512` format, which Odoo verifies."""
    salt = secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac("sha512", password.encode(), salt, rounds)

    def ab64(data: bytes) -> str:
        return base64.b64encode(data).decode().rstrip("=").replace("+", ".")

    return f"$pbkdf2-sha512${rounds}${ab64(salt)}${ab64(digest)}"


def record_secrets(review_dir: Path, attempt: int, values: list[str]) -> None:
    """C3: append the attempt's generated secrets to
    `generated-secrets.json` (0600, a new file renamed over the old)."""
    data = _guard_record(review_dir)
    known = data["attempts"].get(str(attempt), [])
    data["attempts"][str(attempt)] = [*known, *(v for v in values if v not in known)]
    _atomic(review_dir / GENERATED_SECRETS, json.dumps(data) + "\n", 0o600)


def record_copy(review_dir: Path, attempt: int, copy: str | None) -> None:
    """Story 8.3 D7: in the same record, before the clone is made, the
    identity of the copy the attempt gets, None for none. Every attempt
    writes its own entry and nothing else does: a record without the first
    attempt's was lost on the way (or predates the names check), and what
    the review has seen is unknown (`names.copies_seen`)."""
    data = _guard_record(review_dir)
    data.setdefault("copies", {})[str(attempt)] = copy
    _atomic(review_dir / GENERATED_SECRETS, json.dumps(data) + "\n", 0o600)


def _guard_record(review_dir: Path) -> dict[str, Any]:
    path = review_dir / GENERATED_SECRETS
    data: dict[str, Any] = {"attempts": {}}
    if path.exists():
        if path.is_symlink():
            raise EnvError("generated-secrets.json is a link")
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict) or not isinstance(data.get("attempts"), dict):
            raise EnvError("generated-secrets.json is not usable")
    return data


def generated_secrets(review_dir: Path) -> list[str]:
    """Every secret of every attempt (for the guard); [] when none."""
    try:
        data = json.loads((review_dir / GENERATED_SECRETS).read_text("utf-8"))
        return [s for values in data["attempts"].values() for s in values]
    except (OSError, ValueError, KeyError, AttributeError, TypeError):
        return []


def _atomic(path: Path, text: str, mode: int) -> None:
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            os.fchmod(f.fileno(), mode)
            f.write(text)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def _write(path: Path, text: str, mode: int) -> None:
    """A new file in a directory the controller owns (never through a link)."""
    path.unlink(missing_ok=True)
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
    fd = os.open(path, flags, mode)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        os.fchmod(f.fileno(), mode)
        f.write(text)


def _git(repo: Path, *args: str, env: Mapping[str, str]) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        timeout=300,
        env=dict(env),
        check=False,
    )


def pin_relation(
    repo: Path, pin: str, head_sha: str, base_sha: str, env: Mapping[str, str]
) -> str | None:
    """`ahead` when production's pin holds the PR's head, `behind` when it
    is at or before the base, None when git cannot tell (the pin is not in
    this clone, or neither)."""
    if (
        _git(repo, "merge-base", "--is-ancestor", head_sha, pin, env=env).returncode
        == 0
    ):
        return "ahead"
    if (
        _git(repo, "merge-base", "--is-ancestor", pin, base_sha, env=env).returncode
        == 0
    ):
        return "behind"
    return None


@dataclass
class _Repo:
    """One repo whose changed modules the environment knows: the PR's, or
    a runnable companion's (its base and merged trees)."""

    name: str
    base: Path
    head: Path
    base_sha: str
    head_sha: str  # the tree Odoo sees at `pr` (merged)
    changed: list[str] = field(default_factory=list)
    pr_side: bool = True  # the PR's repo (else a companion's)
    # The PR's (or companion's) own head commit: what production's pin is
    # compared with, never the local merge commit (gate A4).
    original_head: str = ""


class Environment:
    """One attempt's environment. `dirs` is the launcher's ReviewDirs (its
    `e2e` an `E2EStart` of this module); `postgres` a `pg.Postgres`;
    `companions` story 7.3's `CompanionSet`. `staging` and `proxy_token`:
    the staging proxy when it runs and the review's metering token its URLs
    carry (story 5.2)."""

    def __init__(
        self,
        cfg: Config,
        dirs: Any,
        postgres: Any,
        *,
        companions: Any,
        now: Callable[[], datetime] | None = None,
        staging: Any = None,
        proxy_token: str = "",
        git_env: Mapping[str, str] | None = None,
        file_mode: int = 0o600,
        db: sqlite3.Connection | None = None,
    ) -> None:
        self.cfg = cfg
        self.dirs = dirs
        self.pg = postgres
        self.companions = companions
        self.now = now or (lambda: datetime.now(UTC))
        self.staging = staging
        self.proxy_token = proxy_token
        self.git_env = dict(git_env if git_env is not None else os.environ)
        self.file_mode = file_mode
        self.db = db
        self.start: E2EStart = dirs.e2e
        self.attempt: int = dirs.attempt
        self.dbs: Any = None
        self.created = False  # databases may exist: cleanup drops them
        self.data: dict[str, Any] | None = None

    # -- paths ------------------------------------------------------------

    @property
    def env_dir(self) -> Path:
        return self.dirs.env

    # -- prepare ----------------------------------------------------------

    def prepare(self) -> dict:
        """Write env/ and return env.json's data ({} when E2E does not run:
        no database, no env.json). Raises the launcher's LaunchError with a
        controller reason; what was made is dropped first."""
        from columba.controller.launcher import EnvironmentFailed

        env = self.env_dir
        env.mkdir(mode=0o700, exist_ok=True)
        for name in (session.WRAP_UP, session.FINAL_OPEN):
            target = env / name
            if target.is_symlink() or target.is_file():
                target.unlink()
            elif target.exists():
                shutil.rmtree(target)
        start = self.start
        copy = start.template_identity if start.runs else None
        record_copy(self.dirs.root, self.attempt, copy)
        if not start.runs:
            # gate A2: the attempt's guard record and a minimal env.json
            # (the E2E reason, the changed modules as known) all the same
            record_secrets(self.dirs.root, self.attempt, [])
            data = self._minimal_env_json()
            schemas.validate_env(data)
            _write(
                env / session.ENV_JSON,
                json.dumps(data, indent=2) + "\n",
                self.file_mode,
            )
            self.data = data
            return data
        row = _start(self.db, self.dirs.review_id, PHASE)
        try:
            data = self._prepare()
        except Exception as error:
            _finish(self.db, row, "failed")
            log.warning(
                "review %s: environment failed (%s: %s)",
                self.dirs.review_id,
                type(error).__name__,
                _safe(error),
            )
            self._drop()
            raise EnvironmentFailed(
                f"environment failed ({type(error).__name__})"
            ) from None
        _finish(self.db, row, "ok")
        self.data = data
        return data

    def _prepare(self) -> dict:
        cfg, dirs, start = self.cfg, self.dirs, self.start
        admin = secrets.token_urlsafe(24)
        context_passwords = {
            c: secrets.token_urlsafe(24) for c in contexts.LIVE_CONTEXTS
        }
        role_password = secrets.token_hex(24)
        # The guard knows them before anything uses them (gate A1: the
        # role's password before CREATE ROLE).
        record_secrets(
            dirs.root,
            self.attempt,
            [role_password, admin, *context_passwords.values()],
        )
        self.created = True
        self.dbs = self.pg.create_review_dbs(
            dirs.review_id,
            self.attempt,
            template_oid=start.template_oid if start.template_usable else None,
            password=role_password,
        )
        if self.dbs.password != role_password:
            raise EnvError("the role's password is not the recorded one")
        anon_port, scratch_port = cfg.e2e.http_ports[0], cfg.e2e.http_ports[1]
        installed: dict[str, str | None] = {}
        payments = {"payu": None, "postfinance": None}
        if self.dbs.anon is not None:
            payments = self._wire_anon(admin, anon_port)
            installed = self.pg.installed_modules(self.dbs.anon)
        repos = self._repos()
        found = self._inventory(repos, installed)
        data = self._env_json(
            found, repos, installed, payments, anon_port, scratch_port
        )
        schemas.validate_env(data)
        self._write_env(data, admin, context_passwords)
        return data

    def _minimal_env_json(self) -> dict[str, Any]:
        """env.json without E2E (C3's minimal form): the reason, the PR's
        changed modules read from its head against its base, and the
        companions. No database, no secret."""
        dirs = self.dirs
        changed: dict[str, dict[str, Any]] = {}
        try:
            paths = inventory.changed_paths(
                dirs.head, dirs.pull.base_sha, dirs.pull.head_sha, self.git_env
            )
        except inventory.InventoryError:
            paths = []
        found = set(inventory.changed_modules(paths, dirs.head)) | set(
            inventory.changed_modules(paths, dirs.base)
        )
        for module in sorted(found):
            changed[module] = {
                "repo": dirs.pull.repo,
                "present_in": [],
                "installed_on_anon": False,
            }
        return {
            "schema_version": 1,
            "review_id": dirs.review_id,
            "attempt": self.attempt,
            "replay": bool(dirs.replay),
            "e2e": self.start.e2e,
            "changed_modules": changed,
            "companions": self.companions.to_json()
            if self.companions is not None
            else [],
        }

    def _wire_anon(self, admin: str, port: int) -> dict[str, str | None]:
        """D3: the URLs for anon's port, Connect dummies, PayU's sandbox on
        the PL company, crons off, queued jobs cancelled, the admin's
        password."""
        from columba.controller import template

        anon = self.dbs.anon
        template.wire_urls(self.pg, anon, port)
        if self.staging is not None:
            self.pg.set_parameters(anon, dict(DUMMY_PARAMETERS))
        installed = self.pg.installed_modules(anon)
        payments: dict[str, str | None] = {
            "payu": None,
            "postfinance": NO_CREDENTIALS if POSTFINANCE_MODULE in installed else None,
        }
        if PAYU_MODULE in installed:
            outcome = self.pg.set_payu_sandbox(anon, PAYU_SANDBOX_POS)
            if outcome == "wired":
                payments["payu"] = SANDBOX
            else:
                log.info(
                    "review %s: PayU sandbox not wired (%s)",
                    self.dirs.review_id,
                    outcome,
                )
        self.pg.quiesce(anon)
        self.pg.set_admin_password(anon, pbkdf2_hash(admin))
        return payments

    def _repos(self) -> list[_Repo]:
        """The PR's repo and each runnable companion's, with their changed
        paths (base...merged)."""
        dirs = self.dirs
        pr_sha = self._rev(dirs.pr)
        repos = [
            _Repo(
                dirs.pull.repo,
                dirs.base,
                dirs.pr,
                dirs.pull.base_sha,
                pr_sha,
                inventory.changed_paths(
                    dirs.pr, dirs.pull.base_sha, pr_sha, self.git_env
                ),
                original_head=dirs.pull.head_sha,
            )
        ]
        for c in self.companions.companions:
            if not c.runs:
                continue
            base = dirs.companions / c.repo / "base"
            merged = dirs.companions / c.repo / "merged"
            merged_sha = c.merged_sha or self._rev(merged)
            repos.append(
                _Repo(
                    c.repo,
                    base,
                    merged,
                    c.base_sha,
                    merged_sha,
                    inventory.changed_paths(
                        merged, c.base_sha, merged_sha, self.git_env
                    ),
                    pr_side=False,
                    original_head=c.head_sha,
                )
            )
        return repos

    def _rev(self, tree: Path) -> str:
        done = _git(tree, "rev-parse", "HEAD", env=self.git_env)
        sha = done.stdout.strip()
        if done.returncode != 0 or len(sha) != 40:
            raise EnvError("a tree's commit is unreadable")
        return sha

    def _inventory(
        self, repos: list[_Repo], installed: Mapping[str, str | None]
    ) -> dict[str, Any]:
        """D3, D4, D4b, D5: changed modules, catch-up, copy state, probe
        columns and rehearsal."""
        cfg, dirs, start = self.cfg, self.dirs, self.start
        series = cfg.e2e.stack_branch
        anon_known = self.dbs.anon is not None
        changed: dict[str, dict[str, Any]] = {}
        columns: list[inventory.ProbeColumn] = []
        rehearsal: list[str] = []
        modules_by_repo: dict[str, list[str]] = {}
        versions: dict[str, tuple[str | None, str | None]] = {}
        for repo in repos:
            head_modules = inventory.changed_modules(repo.changed, repo.head)
            base_modules = inventory.changed_modules(repo.changed, repo.base)
            names = sorted(set(head_modules) | set(base_modules))
            modules_by_repo[repo.name] = names
            for module in names:
                at_head, at_base = module in head_modules, module in base_modules
                present = [
                    p
                    for p in session.PROFILES
                    if (at_head if self._switched(p, repo) else at_base)
                ]
                changed.setdefault(
                    module,
                    {
                        "repo": repo.name,
                        "present_in": present,
                        "installed_on_anon": module in installed,
                    },
                )
                versions.setdefault(
                    module,
                    (
                        inventory.manifest_version(repo.base / module, series)
                        if at_base
                        else None,
                        inventory.manifest_version(repo.head / module, series)
                        if at_head
                        else None,
                    ),
                )
            found = inventory.probe_columns(repo.changed, repo.base, repo.head)
            columns += found
            if repo.pr_side:
                rehearsal = inventory.rehearsal_needed(
                    repo.changed, repo.base, repo.head, found
                )
        # The catch-up: the stack modules behind production's versions.
        pr = repos[0]
        build = inventory.build(
            {"head_sha": dirs.pull.head_sha, "tours": []},
            pr.changed,
            base=pr.base,
            head=pr.head,
            stack=cfg.e2e.stack_dir.resolve(),
        )
        for module in changed:
            if module not in build.upgrade and module not in build.install:
                build.upgrade.append(module)
        catch_up: list[str] = []
        missing: list[str] = []
        if anon_known:
            inventory.catch_up(
                build,
                installed,
                base=pr.base,
                stack=cfg.e2e.stack_dir.resolve(),
                series=series,
                pr_in_stack=stack.pr_in_stack(cfg, pr.name),
            )
            catch_up, missing = build.catch_up, build.missing_in_stack
        columns = _cap_columns(columns, dirs.review_id)
        # Copy state per changed module.
        shapes: dict[tuple[str, str], Any] = {}
        if anon_known and columns:
            shapes = self.pg.column_shapes(
                self.dbs.anon, [(c.table, c.column) for c in columns]
            )
        pins = start.template_revisions if anon_known else None
        relation: dict[str, str | None] = {}
        for repo in repos:
            pin = _pin_for(pins, repo.name) if pins else None
            relation[repo.name] = (
                pin_relation(
                    repo.head, pin, repo.original_head, repo.base_sha, self.git_env
                )
                if pin
                else None
            )
        copy: dict[str, dict[str, Any]] = {}
        for module, info in sorted(changed.items()):
            base_v, head_v = versions[module]
            if not anon_known:
                copy[module] = {
                    "state": "unknown",
                    "basis": [],
                    "installed_version": None,
                    "base_version": base_v,
                    "head_version": head_v,
                }
                continue
            own = [c for c in columns if c.module == module]
            copy[module] = inventory.copy_state(
                installed=installed.get(module),
                is_installed=module in installed,
                base_version=base_v,
                head_version=head_v,
                probe=inventory.probe_verdict(own, shapes) if own else None,
                pin=relation.get(info["repo"]),
            )
        return {
            "changed": changed,
            "copy": copy,
            "catch_up": sorted(catch_up),
            "missing": sorted(missing),
            "columns": columns,
            "rehearsal": rehearsal,
            "by_repo": modules_by_repo,
        }

    @staticmethod
    def _switched(profile: str, repo: _Repo) -> bool:
        """Whether `profile` shows this repo's PR-side tree (C6)."""
        if repo.pr_side:
            return profile in (session.PR, session.PR_ONLY)
        return profile in (session.PR, session.COMPANIONS_ONLY)

    def _anon_state(self, copy: Mapping[str, Any]) -> tuple[str, str | None]:
        """D4: anon's launch state and reason."""
        if self.dbs.anon is None:
            return "unavailable", self.start.template_reason or "template_missing"
        if self.dirs.replay:
            return "data_only", "replay"
        if any(entry["state"] == "ahead" for entry in copy.values()):
            return "data_only", "ahead"
        return "empty", None

    def _env_json(
        self,
        found: dict[str, Any],
        repos: list[_Repo],
        installed: Mapping[str, str | None],
        payments: dict[str, str | None],
        anon_port: int,
        scratch_port: int,
    ) -> dict[str, Any]:
        cfg, dirs, start = self.cfg, self.dirs, self.start
        changed, copy = found["changed"], found["copy"]
        state, reason = self._anon_state(copy)
        # gate A5: per profile, every changed module its trees hold, by
        # installation state on anon (-u installed, -i not installed)
        partition = {}
        for profile in session.PROFILES:
            present = [
                m for m, info in changed.items() if profile in info["present_in"]
            ]
            partition[profile] = {
                "install": sorted(
                    m for m in present if not changed[m]["installed_on_anon"]
                ),
                "upgrade": sorted(
                    m for m in present if changed[m]["installed_on_anon"]
                ),
            }
        runnable = self.companions.runnable()
        trees = self.companions.trees(
            dirs.pull.repo, repos[0].head_sha, dirs.pull.base_sha
        )
        profiles = {}
        for profile in session.PROFILES:
            paths = stack.profile(profile, dirs.pull.repo, runnable).trees
            profiles[profile] = {
                repo: {"path": paths[repo], "sha": trees[profile][repo]}
                for repo in paths
            }

        def database(name: str, port: int, dataset: str, **extra: Any) -> dict:
            # anon's name even when it is unavailable (the role's, C3)
            anon = self.dbs.anon or self.dbs.role
            return {
                "name": anon if name == session.ANON else self.dbs.scratch,
                "port": port,
                "dataset": dataset,
                "confs": {p: session.conf_name(name, p) for p in session.PROFILES},
                "urls": {"base": f"http://localhost:{port}"},
                **extra,
            }

        age = start.template_age_days
        return {
            "schema_version": 1,
            "review_id": dirs.review_id,
            "attempt": self.attempt,
            "replay": bool(dirs.replay),
            "e2e": RUNS,
            "role": self.dbs.role,
            "postgres": {"host": self.dbs.host, "port": self.dbs.port},
            "databases": {
                session.ANON: database(
                    session.ANON,
                    anon_port,
                    "anonymized",
                    state=state,
                    reason=reason,
                    template_age_days=round(age, 1) if age is not None else None,
                    template_revisions=start.template_revisions
                    if self.dbs.anon is not None
                    else None,
                ),
                session.SCRATCH: database(
                    session.SCRATCH,
                    scratch_port,
                    "scratch",
                    state="empty",
                    reason=None,
                    template_age_days=None,
                    template_revisions=None,
                ),
            },
            "changed_modules": changed,
            "copy_state": copy,
            "partition": partition,
            "catch_up": found["catch_up"],
            "not_installed": sorted(
                m for m, info in changed.items() if not info["installed_on_anon"]
            )
            if self.dbs.anon is not None
            else [],
            "missing_in_stack": found["missing"],
            "rehearsal_needed": bool(found["rehearsal"]),
            "rehearsal_reasons": found["rehearsal"],
            "profiles": profiles,
            "companions": self.companions.to_json(),
            "wiring": self._wiring(payments),
            "limits": {
                "timeout_minutes": cfg.review.timeout_minutes,
                "target_minutes": cfg.review.target_minutes,
                "final_turn_minutes": cfg.review.final_turn_minutes,
                "max_servers": cfg.e2e.max_servers,
                "catch_up_timeout_minutes": cfg.e2e.catch_up_timeout_minutes,
                "upgrade_timeout_minutes": cfg.e2e.upgrade_timeout_minutes,
                "install_timeout_minutes": cfg.e2e.install_timeout_minutes,
                "fixtures_timeout_minutes": cfg.e2e.fixtures_timeout_minutes,
                "server_start_timeout_minutes": cfg.e2e.server_start_timeout_minutes,
            },
            "contexts": list(contexts.LIVE_CONTEXTS),
            "ports": list(cfg.e2e.http_ports),
            "probe_columns": [c.to_json() for c in found["columns"]],
        }

    def _wiring(self, payments: dict[str, str | None]) -> dict[str, Any]:
        """C3: enums, the staging URL without the review's token, and the
        public values `odoo-env isolate` wires on scratch."""
        staging_url = None
        if self.staging is not None:
            staging_url = self.cfg.e2e.staging_url_in_container.rstrip("/")
        return {
            "staging": STAGING if self.staging is not None else CONNECT_FAKE,
            "staging_url": staging_url,
            "payments": payments,
            "public": {**CONNECT_DUMMIES, **PAYU_SANDBOX_POS},
        }

    def _write_env(
        self, data: dict[str, Any], admin: str, context_passwords: dict[str, str]
    ) -> None:
        """D6: env.json, db.env and the 8 confs."""
        env, dbs = self.env_dir, self.dbs
        mode = self.file_mode
        _write(env / session.ENV_JSON, json.dumps(data, indent=2) + "\n", mode)
        lines = {
            "PGHOST": dbs.host,
            "PGPORT": str(dbs.port),
            "PGUSER": dbs.role,
            "PGPASSWORD": dbs.password,
            "ODOO_ADMIN_PASSWORD": admin,
            **{
                f"CONTEXT_PASSWORD_{c.upper()}": value
                for c, value in context_passwords.items()
            },
        }
        text = "".join(f"{k}={v}\n" for k, v in lines.items())
        _write(env / session.DB_ENV, text, mode)
        connect = None
        if self.staging is not None:
            connect = self.staging.urls(self.proxy_token)
        runnable = self.companions.runnable()
        for database in session.DATABASES:
            for profile in session.PROFILES:
                conf = odoo_conf(
                    self.cfg,
                    dbs,
                    database,
                    profile,
                    pr_repo=self.dirs.pull.repo,
                    companions=runnable,
                    admin_password=admin,
                    connect=connect,
                )
                _write(env / session.conf_name(database, profile), conf, mode)

    # -- after the run ----------------------------------------------------

    def status(self, setup: dict | None) -> dict:
        """`collected/env-status.json` (C3): each database's last state from
        `env-setup.json` (`setup`, schema-checked here) or its launch
        state. Validated before it is returned."""
        start = self.start
        data = self.data or {}
        launch = {
            name: (entry["state"], entry.get("reason"))
            for name, entry in data.get("databases", {}).items()
        }
        try:
            if setup is not None:
                schemas.validate_env_setup(setup)
        except (schemas.SchemaError, ValueError):
            setup = None
        runtime = self.runtime_states()
        databases = {}
        for name in session.DATABASES:
            state, reason = launch.get(name, ("unavailable", None))
            entry = (setup or {}).get("databases", {}).get(name)
            entry = dict(entry) if isinstance(entry, dict) else None
            last = runtime.get(name)
            if last is not None:
                # Milestone 2 E1: odoo-env's state file is the latest word
                # (the bring-up writes it too, and the agent's commands
                # write only there once they take a database over).
                entry = entry or {"steps": []}
                entry["state"] = last["state"]
                entry["failed_step"] = last.get("failed_step")
            if entry is not None:
                state = entry["state"]
                if state == "failed":
                    profile = last.get("profile") if last is not None else None
                    result = last.get("failed_result") if last is not None else None
                    reason = _failed_reason(name, entry, profile, result)
                elif state == "ready":
                    reason = None
            databases[name] = {"state": state, "reason": reason}
            if state == "failed" and entry is not None:
                step = entry.get("failed_step")
                databases[name] |= {"step": step, "module": self._module(entry, step)}
        age = start.template_age_days
        stack_age = None if self.dirs.replay else start.stack_age_hours
        status = {
            "schema_version": 1,
            "e2e": start.e2e,
            "merge": "conflict" if start.e2e == MERGE_CONFLICT else "ok",
            "template_age_days": round(age, 1) if age is not None else None,
            "stack_age_hours": round(stack_age, 1) if stack_age is not None else None,
            "databases": databases,
            "copy_state": {
                module: {"state": entry["state"], "basis": entry["basis"]}
                for module, entry in data.get("copy_state", {}).items()
            },
            "companions": [
                {
                    "repo": c["repo"],
                    "number": c["number"],
                    "head_sha": c["head_sha"],
                    "github_state": c["github_state"],
                    "eligibility": c["eligibility"],
                    "reason": c["reason"],
                }
                for c in (
                    self.companions.to_json() if self.companions is not None else []
                )
            ],
        }
        schemas.validate_env_status(status)
        return status

    def _module(self, entry: Mapping[str, Any], failed: str | None) -> str | None:
        """The module the failed step was loading, as the container wrote
        it: kept only when the stack or the PR's base has that module."""
        for step in reversed(entry.get("steps", ())):
            if step.get("step") == failed and step.get("module") is not None:
                roots = inventory._e2e_addons_roots(self.cfg.e2e.stack_dir.resolve())
                known = inventory.modules_at([self.dirs.base, *roots])
                return step["module"] if step["module"] in known else None
        return None

    def runtime_states(self) -> dict[str, dict]:
        """Each database's last state as odoo-env recorded it
        (`odoo-data/.odoo-env/databases/<db>.json`), read before cleanup.
        Written inside the container, so untrusted: no link is followed,
        the size is limited and anything off the enums is dropped."""
        found = {}
        for name in session.DATABASES:
            raw = _read_confined(
                self.dirs.odoo_data, (".odoo-env", "databases", f"{name}.json")
            )
            try:
                data = json.loads(raw) if raw is not None else None
            except (ValueError, RecursionError):
                data = None
            if not isinstance(data, dict) or data.get("state") not in _DB_STATES:
                continue
            failed = data.get("failed_step")
            profile = data.get("profile")
            found[name] = {
                "state": data["state"],
                "failed_step": failed if failed in _FAILED_STEPS else None,
                "profile": profile if profile in session.PROFILES else None,
                "failed_result": STACK_FAILED
                if data.get("failed_result") == STACK_FAILED
                else None,
            }
        return found

    def cleanup(self) -> list[str]:
        """D8: both databases and the role dropped, `odoo-data/` and the
        clones (`base/`, `head/`, `pr/`, `companions/`, a replay's dated
        `stack/`) deleted. Returns
        what could not be confirmed (`databases_not_dropped`,
        `files_not_removed`)."""
        problems = []
        if (self.created or self.start.runs) and not self._drop():
            problems.append("databases_not_dropped")
        dirs = self.dirs
        clones = (dirs.odoo_data, dirs.base, dirs.head, dirs.pr, dirs.companions)
        for path in (*clones, dirs.stack):
            try:
                _remove(path)
            except OSError as error:
                log.error(
                    "review %s: %s not removed (%s)",
                    dirs.review_id,
                    path.name,
                    type(error).__name__,
                )
                if "files_not_removed" not in problems:
                    problems.append("files_not_removed")
        return problems

    def _drop(self) -> bool:
        try:
            self.pg.drop_review_dbs(self.dirs.review_id)
        except Exception as error:  # noqa: BLE001 - dropped at the next start
            log.error(
                "review %s: databases not dropped (%s)",
                self.dirs.review_id,
                type(error).__name__,
            )
            return False
        return True


def _cap_columns(
    columns: list[inventory.ProbeColumn], review_id: str
) -> list[inventory.ProbeColumn]:
    """Milestone 2 E4: env.json holds at most MAX_PROBE_COLUMNS in all,
    the PR's first (its repo is probed first), then the companions'.
    What is dropped is logged."""
    limit = inventory.MAX_PROBE_COLUMNS
    if len(columns) <= limit:
        return columns
    dropped = columns[limit:]
    log.warning(
        "review %s: %d probe columns over the %d kept, not probed (modules: %s)",
        review_id,
        len(dropped),
        limit,
        ", ".join(sorted({c.module for c in dropped})),
    )
    return columns[:limit]


_DB_STATES = ("ready", "data_only", "empty", "failed", "unavailable")
_FAILED_STEPS = (
    "catch_up",
    "install",
    "upgrade",
    "fixtures",
    "probe",
    "isolate",
    "rehearsal",
)
_RUNTIME_STATE_BYTES = 64 * 1024


def _read_confined(root: Path, parts: tuple[str, ...]) -> bytes | None:
    """root/parts... opened one component at a time without following a
    link or waiting on a FIFO; a regular file of at most
    _RUNTIME_STATE_BYTES, else None."""
    try:
        fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except OSError:
        return None
    try:
        for part in parts[:-1]:
            try:
                nxt = os.open(
                    part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd
                )
            except OSError:
                return None
            os.close(fd)
            fd = nxt
        try:
            file_fd = os.open(
                parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd
            )
        except OSError as error:
            if error.errno not in (errno.ENOENT, errno.ELOOP):
                log.debug("runtime state unreadable (%s)", type(error).__name__)
            return None
        try:
            info = os.fstat(file_fd)
            if not stat.S_ISREG(info.st_mode) or info.st_size > _RUNTIME_STATE_BYTES:
                return None
            data = os.read(file_fd, _RUNTIME_STATE_BYTES + 1)
        finally:
            os.close(file_fd)
        return data if len(data) <= _RUNTIME_STATE_BYTES else None
    finally:
        os.close(fd)


STACK_FAILED = "stack_failed"


def _failed_reason(
    name: str,
    entry: Mapping[str, Any],
    profile: str | None = None,
    result: str | None = None,
) -> str:
    """C3: why a database failed: the stack when the failed step says so (a
    module no pull request changes, at any profile), else from the step and
    the profile it ran with (odoo-env's record, else the bring-up's step)."""
    failed = entry.get("failed_step")
    if result == STACK_FAILED or any(
        step.get("step") == failed and step.get("result") == STACK_FAILED
        for step in entry.get("steps", ())
    ):
        return STACK_FAILED
    if profile is None:
        for step in entry.get("steps", ()):
            if step.get("step") == failed and step.get("result") != "ok":
                profile = step.get("profile")
    if failed == "catch_up" or (profile == session.BASE and name == session.ANON):
        return "base_step_failed"
    if profile == session.BASE and failed in ("install", "fixtures"):
        return "stack_failed"
    if profile == session.BASE:
        return "base_step_failed"
    return "pr_step_failed"


def _pin_for(pins: Mapping[str, str], repo: str) -> str | None:
    """Production's pin of `repo`: the revisions entry whose last path
    part is the repo's name (`<parent>/<submodule>`)."""
    for path, sha in pins.items():
        if path.rsplit("/", 1)[-1] == repo:
            return sha
    return None


def _remove(path: Path) -> None:
    """A tree the container could write: links removed, never followed."""
    if path.is_symlink() or path.is_file():
        path.unlink()
    elif path.exists():
        shutil.rmtree(path)


def _safe(error: BaseException) -> str:
    """A pg error names its step only; anything else is its type."""
    from columba.controller.pg import PgError

    return str(error) if isinstance(error, PgError | EnvError) else "-"


def _start(db: sqlite3.Connection | None, review_id: str, phase: str) -> int | None:
    if db is None:
        return None
    try:
        return phases.record(db, review_id, phases.Event(phase, phases.now()))
    except Exception as error:  # noqa: BLE001 - timing never blocks a step
        log.warning(
            "review %s: %s not timed (%s)", review_id, phase, type(error).__name__
        )
        return None


def _finish(db: sqlite3.Connection | None, row: int | None, outcome: str) -> None:
    if db is None or row is None:
        return
    try:
        phases.finish(db, row, outcome)
    except Exception as error:  # noqa: BLE001
        log.warning("phase row %d not finished (%s)", row, type(error).__name__)


def import_events(db: sqlite3.Connection, review_id: str, path: Path | None) -> int:
    """The container's phase events into `phases`; refused lines are
    counted in the log, their values never printed."""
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
                "review %s: phase events not imported (%s)",
                review_id,
                type(error).__name__,
            )
            return 0
    if refused:
        log.warning("review %s: %d phase events refused", review_id, refused)
    return len(container)


def drop_orphans(pg: Any, running_review_ids: set[str]) -> list[str]:
    """FR31, D8: drop the roles and both databases (`cr_`, `cs_`) of
    reviews not running."""
    dropped = []
    for name in pg.orphan_review_dbs(running_review_ids):
        try:
            pg.drop_clone(name)
        except Exception as error:  # noqa: BLE001 - tried again next start
            log.error("orphan clone %s not dropped (%s)", name, type(error).__name__)
            continue
        dropped.append(name)
    if dropped:
        log.info("dropped %d orphan clones", len(dropped))
    return dropped
