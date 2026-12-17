"""`odoo-env`'s databases and servers: every command but `test` (story
7.4a). The contract (commands, arguments, exit codes, `Runtime`) is in
`columba.runner.odoo_env`.

Every command reads `/review/env/env.json` (schema-checked) and `db.env`,
runs Odoo with the conf of the chosen database and profile, isolates the
database after every change and records what it did in
`out/db-history.jsonl`. The state shared by the processes of the container
(the bring-up thread and each command) lives under `odoo_env.STATE_DIR`:

- `locks/<db>.lock`: a database's lock (`fcntl.flock`), exclusive for a
  change, shared for a query, a shell or a server's start;
- `holds/<db>.json`: the holder id of a hold (not a process);
- `servers/<db>.json`: a detached server's pid, port and profile; the
  server holds `ports/<port>.lock` for its whole life, so a server is
  running exactly while its port's lock is taken;
- `ports/<port>.lock`: a port's lease (`odoo-env test`, `serve`);
- `databases/<db>.json`: a database's state once the bring-up or a command
  changed it (else env.json's launch state);
- `bringup/cancel-scratch`: an agent's `fresh`, `rehearse` or `order`
  asking the bring-up's lowest-priority install on scratch to stop;
- `seq`: the counter of logs and scripts, under `state.lock`.
"""

from __future__ import annotations

import argparse
import base64
import contextlib
import fcntl
import hashlib
import http.cookiejar
import json
import os
import re
import secrets
import shutil
import signal
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from functools import partial, wraps
from pathlib import Path
from typing import Any

from columba import phases, session
from columba.runner import odoo_env as contract
from columba.runner.odoo_env import (
    Busy,
    NotReady,
    OdooEnvError,
    Refused,
    Runtime,
    StackFailed,
    StepTimeout,
    UsageError,
)
from columba.schemas import SchemaError, validate, validate_env

ANON, SCRATCH, BASE, PR = session.ANON, session.SCRATCH, session.BASE, session.PR

# Odoo runs the PR's code: it gets none of the review's credentials.
SECRET_ENV = (
    "ANTHROPIC_AUTH_TOKEN",
    "ANTHROPIC_API_KEY",
    "GH_TOKEN",
    "CONTEXT7_API_KEY",
)
PSQL = "psql"
POLL_SECONDS = 0.5
STOP_GRACE_SECONDS = 30
SQL_TIMEOUT_SECONDS = 120
LOGIN_POLL_SECONDS = 1.0
# Story 2.8 D6: this many server errors in a row from /web/login, and the
# server is up but broken: waiting longer changes nothing.
SERVER_ERRORS_IN_A_ROW = 10
# `wait` gives up after this long (the bring-up's longest path, with margin).
WAIT_LIMIT_SECONDS = 60 * 60
# How long `wait` waits for out/env-setup.json to appear.
WAIT_APPEAR_SECONDS = 60
# How much of a log a failed step prints (the agent reads the file).
TAIL_LINES = 30
SHELL_OUTPUT_BYTES = 200_000
# Odoo 18's default for pbkdf2_sha512 (passlib's format, which Odoo reads).
PBKDF2_ROUNDS = 600_000
DUMMY = "columba-dummy"
# Connect's credentials on a database: dummies (the staging proxy's URLs are
# in the conf the controller wrote).
CONNECT_PARAMETERS = ("connect_api_key", "connect_client", "connect_secret")
CONNECT_PREFIX = "message_center_compassion."
# Story 5.1 D3: a payment_provider column that holds a credential (the
# patterns of controller/template.py's CREDENTIAL_PATTERNS, as one regex).
CREDENTIAL_COLUMN = (
    "(key|secret|password|token|merchant_id|pos_id|client_id)"
    "|(user_id|userid|space_id|spaceid)$"
)
CREDENTIAL_TYPES = ("character varying", "text", "integer", "bigint")
PAYU_PREFIX = "payu_gpo_"
# An Odoo run failed even when it exits 0 (story 2.8: Odoo may reload the
# registry without the update and go on).
FAILURE_MARKS = ("Failed to initialize database", "Failed to load registry")
LOADING = re.compile(r"Loading module ([a-z0-9_]+) \(\d+/\d+\)")
FIXTURE_LINE = re.compile(
    r"^FIXTURE ([a-z_]+) (ok|failed|skipped) ([0-9]+(?:\.[0-9]+)?)\b", re.M
)
LOGIN_MARK = "COLUMBA_LOGIN "
DATA_ONLY = {
    "replay": "anon is never upgraded in a replay; use scratch",
    "ahead": "anon holds a later version of the PR's modules; use scratch",
}
# The bring-up's steps and their env.json limits (for `require`'s wait).
STEP_LIMITS = {
    "catch_up": "catch_up_timeout_minutes",
    "install": "install_timeout_minutes",
    "upgrade": "upgrade_timeout_minutes",
    "fixtures": "fixtures_timeout_minutes",
    "rehearsal": "install_timeout_minutes",
}
SHORT_STEP_SECONDS = 300  # probe, isolate
CANCEL_SCRATCH = "cancel-scratch"
# Context -> (kind, home company, website company, login). `both_*` run as
# the admin; the cross-site contexts are portal donors of one company on
# the other company's website (ADR 0011, #419).
LOGINS = {
    "ch_only": ("internal", "CH", "CH", "columba_ch"),
    "pl_only": ("internal", "PL", "PL", "columba_pl"),
    "both_ch": ("admin", "CH", "CH", "admin"),
    "both_pl": ("admin", "PL", "PL", "admin"),
    "ch_donor_on_pl_site": ("portal", "CH", "PL", "columba_ch_donor"),
    "pl_donor_on_ch_site": ("portal", "PL", "CH", "columba_pl_donor"),
}
ADMIN_PASSWORD = "ODOO_ADMIN_PASSWORD"


class NoEndToEnd(NotReady):
    """env.json says end-to-end checks do not run in this review (story
    7.2: `e2e` other than `runs`, a minimal env.json without databases)."""


# Why a review has no databases, by env.json's `e2e` (story 7.2 D2).
NO_E2E = {
    "merge_conflict": "the pull request has a merge conflict with its base",
    "no_stack": "a repository of the change is outside the Odoo stack",
    "disabled": "end-to-end checks are disabled for this review",
}


class Cancelled(OdooEnvError):
    """SIGTERM or SIGINT (the Bash tool's timeout, the final turn), or the
    bring-up stopped: the Odoo process was stopped."""


def now() -> str:
    return datetime.now(UTC).isoformat(timespec="milliseconds")


def odoo_env() -> dict[str, str]:
    """The process environment without the review's credentials."""
    return {k: v for k, v in os.environ.items() if k not in SECRET_ENV}


def ident(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def literal(value: str) -> str:
    return "'" + str(value).replace("'", "''") + "'"


def odoo_password_hash(
    password: str, *, rounds: int | None = None, salt: bytes | None = None
) -> str:
    """passlib's `pbkdf2_sha512` string, which Odoo's res.users verifies."""
    rounds = rounds or PBKDF2_ROUNDS
    salt = salt if salt is not None else secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac("sha512", password.encode(), salt, rounds)

    def ab64(raw: bytes) -> str:
        return base64.b64encode(raw).decode().rstrip("=").replace("+", ".")

    return f"$pbkdf2-sha512${rounds}${ab64(salt)}${ab64(digest)}"


def read_db_env(path: Path) -> dict[str, str]:
    """`KEY=value` lines; nothing when the file is missing."""
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return {}
    values = {}
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        values[key.strip()] = value.strip()
    return values


# --- the isolation and the contexts (stories 2.8, 5.1, 5.5) ------------------------

# Story 5.1 (D1, D2) on top of FR27: what keeps a database away from live
# systems after each step. `ir_cron` is core; the other two tables exist only
# when their module is installed.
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


# `odoo-env login` (E7): story 5.5's contexts extended with the cross-site
# donors. The companies are found through their partner's country; the
# user is set up for one context; the password comes from the environment,
# never from argv; the line it prints holds no secret.
LOGIN_SCRIPT = """\
import json, os
spec = json.loads(os.environ["COLUMBA_LOGIN_SPEC"])
password = os.environ.get("COLUMBA_LOGIN_PASSWORD", "")
companies = env["res.company"].sudo().search([])
main = env.ref("base.main_company")


def country(company):
    return company.partner_id.country_id.code


# Switzerland: the main company when it is Swiss or has no other country
# (a fresh scratch), else the first Swiss company. Poland: the first Polish
# company other than the main one, as the fixture step picks it.
ch = companies.filtered(lambda c: country(c) == "CH")
if main in ch or (not ch and country(main) != "PL"):
    ch = main
pl = companies.filtered(lambda c: country(c) == "PL" and c != main)
found = {"CH": ch[:1] or None, "PL": pl[:1] or None}
missing = sorted({spec["home"], spec["site"]} - {k for k, v in found.items() if v})
if missing:
    error = {"error": "company_not_found", "missing": missing}
    print("COLUMBA_LOGIN " + json.dumps(error))
else:
    home, site = found[spec["home"]], found[spec["site"]]
    admin = env.ref("base.user_admin")
    users = env["res.users"].sudo().with_context(
        no_reset_password=True, active_test=False
    )
    if spec["kind"] == "admin":
        both = [c.id for c in found.values() if c]
        admin.write({"company_ids": [(4, c) for c in both], "company_id": home.id})
        user = admin
    else:
        if spec["kind"] == "portal":
            groups = [env.ref("base.group_portal").id]
        else:
            groups = admin.groups_id.ids
        values = {
            "active": True,
            "company_ids": [(6, 0, [home.id])],
            "company_id": home.id,
            "groups_id": [(6, 0, groups)],
            "password": password,
        }
        user = users.search([("login", "=", spec["login"])])
        if user:
            user.write(values)
        else:
            values.update(name=spec["name"], login=spec["login"])
            user = users.create(values)
        partner = {"name": spec["name"], "email": spec["login"] + "@example.org"}
        partner["company_id"] = home.id
        place = env.ref("base." + spec["home"].lower(), raise_if_not_found=False)
        if place:
            partner["country_id"] = place.id
        user.partner_id.sudo().write(partner)
    host = None
    if "website" in env:
        website = env["website"].sudo().search([("company_id", "=", site.id)], limit=1)
        host = website.domain or None
    env.cr.commit()
    print("COLUMBA_LOGIN " + json.dumps({"login": user.login, "host": host}))
"""


def wait_login(
    url: str,
    proc: Any,
    timeout: float,
    *,
    poll: float = 1.0,
    monotonic: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
    urlopen: Callable[..., Any] = urllib.request.urlopen,
    alive: Callable[[], bool] | None = None,
) -> str:
    """`ok` when `url` (a server's /web/login) answers 200; `error` after
    SERVER_ERRORS_IN_A_ROW answers 5xx in a row; `failed` when the server
    exits or the timeout passes (a refused connection is "not up yet")."""
    end = monotonic() + timeout
    errors = 0
    while monotonic() < end:
        if (proc is not None and proc.poll() is not None) or (
            alive is not None and not alive()
        ):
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


# --- a step's result ----------------------------------------------------------------


@dataclass
class Outcome:
    """One step: `ok`, `failed`, `timeout`, `stack_failed` or `cancelled`,
    its log, and the module being loaded when it failed."""

    result: str
    log: Path | None = None
    module: str | None = None
    installed: list[str] = field(default_factory=list)
    upgraded: list[str] = field(default_factory=list)
    fixtures: dict[str, list[str]] | None = None
    failed: list[str] = field(default_factory=list)  # fixture steps that failed

    @property
    def ok(self) -> bool:
        return self.result == "ok"


def recorded(phase: str, database: str | None = None) -> Callable[..., Any]:
    """Record a `LocalRuntime` step in out/phases.jsonl as it starts and as
    it ends (story 9.4 D2): as `phase`, or the one the caller gives, on
    `database`, or the step's first argument."""

    def wrap(step: Callable[..., Outcome]) -> Callable[..., Outcome]:
        @wraps(step)
        def run(
            self: LocalRuntime, *args: Any, phase: str = phase, **kwargs: Any
        ) -> Outcome:
            with phases.step(self.paths.out, phase, database or args[0]) as ended:
                outcome = step(self, *args, **kwargs)
                ended(outcome.result)
            return outcome

        return run

    return wrap


def loaded_modules(log: Path) -> list[str]:
    """The modules Odoo loaded, in order (from its INFO lines)."""
    try:
        text = log.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []
    return LOADING.findall(text)


def failed_module(log: Path) -> str | None:
    """The module Odoo was loading last."""
    return next(reversed(loaded_modules(log)), None)


def log_failed(log: Path) -> bool:
    try:
        text = log.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False
    return any(mark in text for mark in FAILURE_MARKS)


def parse_fixtures(text: str) -> tuple[list[str], list[str], list[str]]:
    """(made, skipped, failed) from the fixture script's FIXTURE lines; a
    step seen twice counts once, its last line; a step with no line
    failed."""
    last: dict[str, str] = {}
    for name, result, _seconds in FIXTURE_LINE.findall(text):
        if name in contract.FIXTURES:
            last[name] = result
    made = [n for n in contract.FIXTURES if last.get(n) == "ok"]
    skipped = [n for n in contract.FIXTURES if last.get(n) == "skipped"]
    failed = [n for n in contract.FIXTURES if last.get(n, "failed") == "failed"]
    return made, skipped, failed


def fixtures_script() -> bytes:
    from columba.runner import fixtures

    return Path(fixtures.__file__).read_bytes()


# --- the runtime --------------------------------------------------------------------


@dataclass
class Paths:
    env_dir: Path
    out: Path
    evidence: Path
    state_dir: Path
    data_dir: Path
    companions: Path

    @property
    def log_dir(self) -> Path:
        return self.evidence / "odoo"

    @property
    def scripts(self) -> Path:
        return self.evidence / "scripts"


class LocalRuntime:
    """`Runtime` (C4) in this container: env.json, db.env, the state under
    STATE_DIR, Odoo and psql."""

    def __init__(
        self,
        env: dict[str, Any],
        db_env: dict[str, str],
        paths: Paths,
        *,
        python: str = contract.ODOO_PYTHON,
        odoo_bin: str = contract.ODOO_BIN,
        psql: str = PSQL,
        verbose: bool = True,
    ) -> None:
        self.env = env
        self.db_env = db_env
        self.paths = paths
        self.python = python
        self.odoo_bin = odoo_bin
        self.psql = psql
        self.verbose = verbose
        self._cancel = threading.Event()
        self._proc: subprocess.Popen | None = None
        self._proc_lock = threading.Lock()
        # Databases a change left unisolated (isolate_partial failed).
        self._unisolated: set[str] = set()

    # --- env.json --------------------------------------------------------------------

    def database(self, database: str) -> dict[str, Any]:
        return self.env["databases"][database]

    def dbname(self, database: str) -> str:
        return self.database(database)["name"]

    def port(self, database: str) -> int:
        return int(self.database(database)["port"])

    def url(self, database: str) -> str:
        urls = self.database(database).get("urls") or {}
        return urls.get("base") or f"http://localhost:{self.port(database)}"

    def limit(self, key: str) -> float:
        return float(self.env["limits"][key]) * 60

    def conf(self, database: str, profile: str) -> Path:
        name = self.database(database)["confs"][profile]
        if name != session.conf_name(database, profile):
            raise OdooEnvError(f"env.json names an unexpected conf for {database}")
        return self.paths.env_dir / name

    def display(self, path: Path) -> str:
        """A path of evidence/ as the container sees it (records)."""
        try:
            rel = path.relative_to(self.paths.evidence)
        except ValueError:
            return str(path)
        return f"{session.EVIDENCE_DIR}/{rel}"

    def say(self, text: str) -> None:
        if self.verbose:
            print(text, flush=True)

    # --- Runtime (C4) ----------------------------------------------------------------

    def odoo_argv(self, database: str, profile: str, args: Sequence[str]) -> list[str]:
        args = list(args)
        # A subcommand (`shell`) goes first: Odoo reads it from argv[1].
        head = [args.pop(0)] if args and not args[0].startswith("-") else []
        return [
            self.python,
            self.odoo_bin,
            *head,
            "-c",
            str(self.conf(database, profile)),
            "--max-cron-threads=0",
            *args,
        ]

    def odoo_environ(self) -> dict[str, str]:
        drop = set(SECRET_ENV) | set(self.db_env) | {"PGPASSWORD"}
        return {k: v for k, v in os.environ.items() if k not in drop}

    def log_path(self, command: str) -> Path:
        n = self.next_seq()
        self.paths.log_dir.mkdir(parents=True, exist_ok=True)
        path = self.paths.log_dir / f"{n}-{command}.log"
        self.say(f"log: {path}")
        return path

    def require(self, database: str, purpose: str) -> None:
        state = self.state(database)
        current = state["state"]
        if current == "unavailable":
            why = state.get("reason") or "no anonymized copy"
            raise NotReady(f"{database} is unavailable ({why})")
        if purpose == "read":
            return
        # A bring-up step running on it (scratch's first install) may make
        # it ready: wait for it first, then read the state again.
        self.wait_bringup(database)
        state = self.state(database)
        current = state["state"]
        if current == "unavailable":
            raise NotReady(f"{database} is unavailable")
        if current == "data_only" and purpose in ("serve", "change"):
            raise NotReady(DATA_ONLY.get(state.get("reason") or "", DATA_ONLY["ahead"]))
        if purpose in ("query", "serve") and not state.get("installed"):
            raise NotReady(
                f"{database} is empty: install it first"
                " (odoo-env fresh scratch -i <modules> --code base)"
            )

    @contextlib.contextmanager
    def changing(
        self,
        database: str,
        profile: str,
        holder: str | None,
        *,
        patient: bool = False,
        stop: Callable[[], bool] | None = None,
    ) -> Iterator[None]:
        """The change lifecycle (C4). `patient` (the bring-up): wait for
        another holder's hold and the lock without a limit, until `stop`.
        The server is restarted only when the change left the database
        isolated."""
        deadline = None if patient else time.monotonic() + contract.BUSY_WAIT_SECONDS
        self.wait_hold(database, holder, deadline, stop=stop)
        with self.lock(database, exclusive=True, deadline=deadline, stop=stop):
            self.wait_hold(database, holder, deadline, stop=stop)
            server = self.server(database)
            if server is not None:
                self.stop_server(database)
            self._unisolated.discard(database)
            try:
                yield
            finally:
                if database in self._unisolated:
                    if server is not None:
                        self.say(
                            f"{database}: the server was not restarted: the"
                            " database is not isolated after the change"
                        )
                elif server is not None and not self._cancel.is_set():
                    try:
                        self.start_server(database, server["profile"])
                        self.say(f"{database}: server restarted ({server['profile']})")
                    except OdooEnvError as error:
                        self.say(f"{database}: the server did not restart: {error}")

    def isolate_partial(self, database: str, profile: str) -> None:
        """After a change that did not pass (failed, timed out, cancelled):
        the modules loaded before it stopped may have committed, so isolate
        before anything serves the database; when that fails too, it is
        marked and `changing` does not restart its server."""
        try:
            self.isolate(database, profile)
        except OdooEnvError as error:
            self._unisolated.add(database)
            self.say(f"{database}: not isolated after the change: {error}")

    @contextlib.contextmanager
    def using(self, database: str) -> Iterator[None]:
        deadline = time.monotonic() + contract.BUSY_WAIT_SECONDS
        with self.lock(database, exclusive=False, deadline=deadline):
            yield

    @contextlib.contextmanager
    def lease_port(self) -> Iterator[int]:
        # The spare only (story 8.4): tests have 8069 hard-coded, and on
        # another port they would talk to whatever answers there. So one
        # test run at a time, and never on a database's own port.
        deadline = time.monotonic() + contract.BUSY_WAIT_SECONDS
        port = int(self.env["ports"][len(session.DATABASES)])
        while (fd := self._try_lock(self.port_lock(port))) is None:
            if time.monotonic() >= deadline:
                raise Busy(f"another odoo-env test is using port {port}")
            self.sleep(POLL_SECONDS)
        try:
            yield port
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)

    def partition(
        self,
        database: str,
        profile: str,
        update: Sequence[str],
        install: Sequence[str],
    ) -> tuple[list[str], list[str]]:
        installed = self.installed_modules(database)
        if not update and not install:
            return self.default_partition(database, profile, installed)
        missing = [m for m in update if m not in installed]
        if missing:
            raise UsageError(
                f"not installed on {database}, so not upgradable: "
                f"{', '.join(missing)} (install it with -i)"
            )
        to_install = [m for m in dict.fromkeys(install) if m not in installed]
        to_upgrade = [*update, *(m for m in install if m in installed)]
        return to_install, list(dict.fromkeys(to_upgrade))

    def isolate(self, database: str, profile: str) -> None:
        self.sql(database, self.isolate_script(database))

    def shas(self, profile: str) -> dict[str, str]:
        trees = self.env["profiles"].get(profile) or {}
        return {repo: tree["sha"] for repo, tree in trees.items()}

    def history(self, record: dict[str, Any]) -> None:
        """Append one record. The caller's `installed` is what the command
        asked for: it becomes `requested`, and `installed` what Odoo
        really installed of it."""
        record = {"at": now(), **record}
        requested = list(record.get("requested", record.get("installed")) or [])
        record["requested"] = requested[:500]
        record["installed"] = self.really_installed(record["database"], requested)
        record["upgraded"] = list(record.get("upgraded") or [])[:500]
        validate("db-history", record)
        line = json.dumps(record, sort_keys=True) + "\n"
        self.paths.out.mkdir(parents=True, exist_ok=True)
        with self.state_lock():
            append(self.paths.out / session.DB_HISTORY, line)

    # --- records ---------------------------------------------------------------------

    def record(
        self,
        database: str,
        command: str,
        profile: str,
        outcome: Outcome,
        *,
        step: str | None = None,
        **extra: Any,
    ) -> None:
        record: dict[str, Any] = {
            "database": database,
            "command": command,
            "profile": profile,
            "shas": self.shas(profile),
            "installed": outcome.installed,
            "upgraded": outcome.upgraded,
            "result": outcome.result,
        }
        if step:
            record["step"] = step
        if outcome.log is not None:
            record["log"] = self.display(outcome.log)
        if outcome.fixtures is not None:
            record["fixtures"] = outcome.fixtures
        record.update({k: v for k, v in extra.items() if v is not None})
        self.history(record)

    # --- state -----------------------------------------------------------------------

    def next_seq(self) -> int:
        with self.state_lock():
            path = self.paths.state_dir / "seq"
            try:
                n = int(path.read_text().strip() or 0) + 1
            except (OSError, ValueError):
                n = 1
            write_atomic(path, f"{n}\n")
        return n

    @contextlib.contextmanager
    def state_lock(self) -> Iterator[None]:
        self.paths.state_dir.mkdir(parents=True, exist_ok=True)
        path = self.paths.state_dir / "state.lock"
        fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o644)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            yield
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)

    def state(self, database: str) -> dict[str, Any]:
        """{state, reason, installed, profile, failed_step}: what the
        bring-up or a command recorded last, else env.json's launch state."""
        data = read_json(self.paths.state_dir / "databases" / f"{database}.json")
        if isinstance(data, dict) and "state" in data:
            return data
        launch = self.database(database)
        return {
            "state": launch["state"],
            "reason": launch.get("reason"),
            # anon is a copy of the template: its data is there from the start.
            "installed": database == ANON and launch["state"] != "unavailable",
            "profile": BASE if database == ANON else None,
            "failed_step": None,
        }

    def set_state(self, database: str, **changes: Any) -> None:
        with self.state_lock():
            current = self.state(database)
            current.update(changes)
            path = self.paths.state_dir / "databases" / f"{database}.json"
            path.parent.mkdir(parents=True, exist_ok=True)
            write_atomic(path, json.dumps(current) + "\n")

    def gate_open(self) -> bool:
        return contract.static_gate_open(self.paths.out)

    def step_profile(self, database: str) -> str:
        """Before the static gate, `base` (no PR or companion code runs);
        after it, the profile the database was last installed or upgraded
        with."""
        if not self.gate_open():
            return BASE
        return self.state(database).get("profile") or BASE

    def setup(self) -> dict[str, Any] | None:
        data = read_json(self.paths.out / session.ENV_SETUP)
        return data if isinstance(data, dict) else None

    def running_step(self, database: str) -> dict[str, Any] | None:
        setup = self.setup() or {}
        entry = (setup.get("databases") or {}).get(database) or {}
        for step in reversed(entry.get("steps") or []):
            if isinstance(step, dict) and step.get("result") == "running":
                return step
        return None

    def wait_bringup(self, database: str) -> None:
        """Wait for a bring-up step running on the database, up to the
        step's timeout (a step waiting for the static gate blocks
        nothing)."""
        said = False
        while (step := self.running_step(database)) is not None:
            limit = STEP_LIMITS.get(step.get("step", ""))
            seconds = self.limit(limit) if limit else SHORT_STEP_SECONDS
            started = parse_time(step.get("started_at"))
            if started is None or time.time() > started + seconds + STOP_GRACE_SECONDS:
                raise NotReady(
                    f"the bring-up's {step.get('step')} step on {database} is"
                    " still running past its timeout"
                )
            if not said:
                self.say(f"waiting for the bring-up's {step.get('step')} on {database}")
                said = True
            self.sleep(POLL_SECONDS)

    # --- locks and holds -------------------------------------------------------------

    def db_lock(self, database: str) -> Path:
        return self.paths.state_dir / "locks" / f"{database}.lock"

    def port_lock(self, port: int) -> Path:
        return self.paths.state_dir / session.PORT_LEASE_DIR / f"{port}.lock"

    def _try_lock(self, path: Path, exclusive: bool = True) -> int | None:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o644)
        mode = fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH
        try:
            fcntl.flock(fd, mode | fcntl.LOCK_NB)
        except BlockingIOError:
            os.close(fd)
            return None
        return fd

    @contextlib.contextmanager
    def lock(
        self,
        database: str,
        *,
        exclusive: bool,
        deadline: float | None,
        stop: Callable[[], bool] | None = None,
    ) -> Iterator[None]:
        """The database's lock; Busy past `deadline` (None: no limit)."""
        with self._locked(
            self.db_lock(database),
            exclusive=exclusive,
            deadline=deadline,
            stop=stop,
            busy=f"{database} is busy with another command",
            waiting=f"waiting for {database}: another command is using it",
        ):
            yield

    @contextlib.contextmanager
    def login_lock(self, database: str, deadline: float) -> Iterator[None]:
        """One `login` at a time on a database: `both_ch` and `both_pl`
        both set the admin's company, and every context makes users."""
        with self._locked(
            self.paths.state_dir / "locks" / f"{database}-login.lock",
            exclusive=True,
            deadline=deadline,
            stop=None,
            busy=f"another login on {database} is running",
            waiting=f"waiting for another login on {database}",
        ):
            yield

    @contextlib.contextmanager
    def _locked(
        self,
        path: Path,
        *,
        exclusive: bool,
        deadline: float | None,
        stop: Callable[[], bool] | None,
        busy: str,
        waiting: str,
    ) -> Iterator[None]:
        said = False
        while (fd := self._try_lock(path, exclusive)) is None:
            if stop is not None and stop():
                raise Cancelled("stopped")
            if deadline is not None and time.monotonic() >= deadline:
                raise Busy(busy)
            if not said:
                self.say(waiting)
                said = True
            self.sleep(POLL_SECONDS)
        try:
            yield
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)

    def hold_of(self, database: str) -> str | None:
        data = read_json(self.paths.state_dir / "holds" / f"{database}.json")
        holder = data.get("holder") if isinstance(data, dict) else None
        return holder if isinstance(holder, str) else None

    def wait_hold(
        self,
        database: str,
        holder: str | None,
        deadline: float | None,
        *,
        stop: Callable[[], bool] | None = None,
    ) -> None:
        said = False
        while (held := self.hold_of(database)) is not None and held != holder:
            if stop is not None and stop():
                raise Cancelled("stopped")
            if deadline is not None and time.monotonic() >= deadline:
                raise Busy(f"{database} is held by {held}; wait for its release")
            if not said:
                self.say(f"{database} is held by {held}: waiting")
                said = True
            self.sleep(POLL_SECONDS)

    def claim_hold(self, database: str, holder: str) -> str | None:
        """Hold the database for `holder` unless another holds it: the check
        and the write under the state lock, so two holders never both
        succeed. None when claimed (or already ours), else the holder."""
        path = self.paths.state_dir / "holds" / f"{database}.json"
        with self.state_lock():
            held = self.hold_of(database)
            if held is not None and held != holder:
                return held
            path.parent.mkdir(parents=True, exist_ok=True)
            write_atomic(path, json.dumps({"holder": holder, "at": now()}) + "\n")
        return None

    def release_hold(self, database: str, holder: str | None) -> str | None:
        """Drop the hold if `holder` has it (check and removal under the
        state lock). None when released or not held, else the holder."""
        path = self.paths.state_dir / "holds" / f"{database}.json"
        with self.state_lock():
            held = self.hold_of(database)
            if held is None:
                return None
            if held != holder:
                return held
            with contextlib.suppress(FileNotFoundError):
                path.unlink()
        return None

    # --- processes -------------------------------------------------------------------

    def sleep(self, seconds: float) -> None:
        if self._cancel.wait(seconds):
            raise Cancelled("cancelled")

    def cancel(self) -> None:
        """Stop the Odoo process this runtime started (SIGTERM, SIGINT, the
        bring-up's stop)."""
        self._cancel.set()
        with self._proc_lock:
            proc = self._proc
        if proc is not None:
            signal_group(proc.pid, signal.SIGTERM)

    @property
    def cancelled(self) -> bool:
        return self._cancel.is_set()

    def run_odoo(
        self,
        argv: list[str],
        log: Path,
        timeout: float,
        *,
        stdin: bytes | None = None,
        env: dict[str, str] | None = None,
        append_log: bool = False,
        stop: Callable[[], bool] | None = None,
        on_start: Callable[[], None] | None = None,
    ) -> int | None:
        """Run to the end, output to `log`, and call `on_start` after spawn.
        Return None past `timeout` (stopped), raise Cancelled when the runtime
        is cancelled or `stop()` says so."""
        if self._cancel.is_set() or (stop is not None and stop()):
            raise Cancelled("cancelled")
        if timeout <= 0:
            return None
        flags = os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW
        flags |= os.O_APPEND if append_log else os.O_TRUNC
        fd = os.open(log, flags, 0o644)
        try:
            with self._proc_lock:
                proc = subprocess.Popen(
                    argv,
                    stdin=subprocess.DEVNULL if stdin is None else subprocess.PIPE,
                    stdout=fd,
                    stderr=subprocess.STDOUT,
                    env=env if env is not None else self.odoo_environ(),
                    start_new_session=True,
                )
                self._proc = proc
        finally:
            os.close(fd)
        try:
            if on_start is not None:
                on_start()
            if stdin is not None and proc.stdin is not None:
                with contextlib.suppress(BrokenPipeError):
                    proc.stdin.write(stdin)
                with contextlib.suppress(BrokenPipeError):
                    proc.stdin.close()
            end = time.monotonic() + timeout
            while (code := proc.poll()) is None:
                if self._cancel.is_set() or (stop is not None and stop()):
                    stop_process(proc)
                    raise Cancelled("cancelled")
                if time.monotonic() >= end:
                    stop_process(proc)
                    return None
                wait = min(POLL_SECONDS, max(0.01, end - time.monotonic()))
                with contextlib.suppress(subprocess.TimeoutExpired):
                    proc.wait(timeout=wait)
            if self._cancel.is_set():
                raise Cancelled("cancelled")
            return code
        finally:
            with self._proc_lock:
                self._proc = None

    def pg(self) -> tuple[str, str, str, str]:
        """(host, port, user, password) of the review's role."""
        postgres = self.env["postgres"]
        host = self.db_env.get("PGHOST") or str(postgres["host"])
        port = self.db_env.get("PGPORT") or str(postgres["port"])
        user = self.db_env.get("PGUSER") or self.env["role"]
        password = self.db_env.get("PGPASSWORD")
        if not password:
            raise NotReady("db.env has no PGPASSWORD")
        return host, port, user, password

    def psql_argv(self, database: str, *args: str) -> tuple[list[str], dict[str, str]]:
        """psql as the role; the password in the environment, never in argv."""
        host, port, user, password = self.pg()
        argv = [self.psql, "-X", "-h", host, "-p", port, "-U", user]
        argv += ["-d", self.dbname(database), *args]
        env = {**self.odoo_environ(), "PGPASSWORD": password, "PGCONNECT_TIMEOUT": "10"}
        return argv, env

    def sql(
        self, database: str, script: str, *, timeout: float = SQL_TIMEOUT_SECONDS
    ) -> str:
        """Run a script as the role (on stdin, never in argv); its output
        (unaligned, tuples only)."""
        argv, env = self.psql_argv(
            database, "-q", "-A", "-t", "-v", "ON_ERROR_STOP=1", "-f", "-"
        )
        try:
            done = subprocess.run(
                argv,
                input=script.encode(),
                capture_output=True,
                env=env,
                timeout=timeout,
            )
        except subprocess.TimeoutExpired as error:
            raise StepTimeout(f"psql on {database} took too long") from error
        except OSError as error:
            raise OdooEnvError(f"psql could not start ({error.strerror})") from error
        if done.returncode != 0:
            message = done.stderr.decode(errors="replace").strip().splitlines()
            first = message[0] if message else f"exit {done.returncode}"
            raise OdooEnvError(f"psql on {database} failed: {first}")
        return done.stdout.decode(errors="replace")

    def sql_json(self, database: str, query: str) -> Any:
        out = self.sql(database, query).strip()
        return json.loads(out) if out else None

    def installed_modules(self, database: str) -> set[str]:
        data = self.sql_json(
            database,
            "SELECT CASE WHEN to_regclass('public.ir_module_module') IS NULL"
            " THEN '[]'::json ELSE (SELECT coalesce(json_agg(name), '[]'::json)"
            " FROM ir_module_module WHERE state IN"
            " ('installed', 'to upgrade', 'to remove')) END;",
        )
        return {m for m in data or [] if isinstance(m, str)}

    def really_installed(self, database: str, requested: Sequence[str]) -> list[str]:
        """Of the modules a command asked Odoo to install, those installed
        on the database now: Odoo skips a module it cannot find, and a
        failed command rolls its install back. None when the state cannot
        be read, rather than a guess."""
        if not requested:
            return []
        try:
            present = self.installed_modules(database)
        except OdooEnvError:
            return []
        return [m for m in dict.fromkeys(requested) if m in present][:500]

    def default_partition(
        self, database: str, profile: str, installed: set[str]
    ) -> tuple[list[str], list[str]]:
        """anon: env.json's partition for the profile; scratch: what the
        profile adds over what is installed (a changed module installed is
        upgraded; one the profile adds, absent at the base, is installed)."""
        if database == ANON:
            part = self.env["partition"][profile]
            install = [m for m in part["install"] if m not in installed]
            upgrade = [
                *part["upgrade"],
                *(m for m in part["install"] if m in installed),
            ]
            return install, list(dict.fromkeys(upgrade))
        install, upgrade = [], []
        for name, module in sorted(self.env["changed_modules"].items()):
            present = module["present_in"]
            if profile not in present:
                continue
            if name in installed:
                upgrade.append(name)
            elif BASE not in present:
                install.append(name)
        return install, upgrade

    # --- isolation -------------------------------------------------------------------

    def isolate_script(self, database: str) -> str:
        """Crons off, queued jobs cancelled, every payment provider in test
        mode with its credentials at the sandbox or dummy values of env.json
        `wiring`, Connect dummies, `web.base.url` and the website domains for
        the database's port, the admin's password from db.env."""
        password = self.db_env.get(ADMIN_PASSWORD)
        if not password:
            raise NotReady(f"db.env has no {ADMIN_PASSWORD}")
        port = self.port(database)
        wiring = self.env.get("wiring") or {}
        public = wiring.get("public") or {}
        payu = {}
        # anon's PayU provider gets the sandbox values when 7.2 wired it;
        # scratch's (the fixture's) whenever env.json carries them, whatever
        # became of anon.
        sandbox = (wiring.get("payments") or {}).get("payu") == "sandbox"
        if sandbox or database == SCRATCH:
            payu = {
                k: str(v)
                for k, v in public.items()
                if k.startswith(PAYU_PREFIX) and v is not None
            }
        connect = {
            CONNECT_PREFIX + key: str(public.get(key) or DUMMY)
            for key in CONNECT_PARAMETERS
        }
        parts = [
            "BEGIN;",
            CRONS_OFF + ";",
            "DO $iso$BEGIN IF to_regclass('public.queue_job') IS NOT NULL THEN"
            f" EXECUTE $sql${JOBS_CANCELLED}$sql$; END IF; END$iso$;",
            "CREATE TEMP TABLE columba_payu (col text, val text) ON COMMIT DROP;",
        ]
        if payu:
            rows = ", ".join(f"({literal(k)}, {literal(v)})" for k, v in payu.items())
            parts.append(f"INSERT INTO columba_payu VALUES {rows};")
        types = ", ".join(literal(t) for t in CREDENTIAL_TYPES)
        parts.append(
            f"""DO $pay$
DECLARE c record; pl int[];
BEGIN
  IF to_regclass('public.payment_provider') IS NULL THEN RETURN; END IF;
  UPDATE payment_provider SET state = 'test' WHERE state = 'enabled';
  SELECT array_agg(co.id) INTO pl FROM res_company co
    JOIN res_partner p ON p.id = co.partner_id
    JOIN res_country n ON n.id = p.country_id
   WHERE co.active AND n.code = 'PL';
  IF coalesce(array_length(pl, 1), 0) <> 1 THEN pl := '{{}}'; END IF;
  FOR c IN
    SELECT col.column_name AS name, col.data_type AS type
      FROM information_schema.columns col
     WHERE col.table_schema = 'public' AND col.table_name = 'payment_provider'
       AND col.data_type IN ({types})
       AND col.column_name ~* {literal(CREDENTIAL_COLUMN)}
       AND NOT EXISTS (
         SELECT 1 FROM pg_constraint k
           JOIN pg_class t ON t.oid = k.conrelid
           JOIN pg_attribute a ON a.attrelid = t.oid AND a.attnum = ANY (k.conkey)
          WHERE k.contype = 'f' AND t.relname = 'payment_provider'
            AND a.attname = col.column_name)
  LOOP
    IF c.type IN ('integer', 'bigint') THEN
      EXECUTE format('UPDATE payment_provider SET %I = NULL WHERE %I IS NOT NULL',
                     c.name, c.name);
    ELSE
      EXECUTE format('UPDATE payment_provider SET %I = %L'
                     ' WHERE %I IS NOT NULL AND %I <> '''' AND %I <> %L',
                     c.name, {literal(DUMMY)}, c.name, c.name, c.name,
                     {literal(DUMMY)});
    END IF;
    IF EXISTS (SELECT 1 FROM columba_payu WHERE col = c.name) THEN
      EXECUTE format('UPDATE payment_provider SET %I = (SELECT val FROM columba_payu'
                     ' WHERE col = %L)::%s WHERE code = ''payu_gpo'''
                     ' AND company_id = ANY (%L::int[])',
                     c.name, c.name, c.type, pl);
    END IF;
  END LOOP;
END $pay$;"""
        )
        wanted = [
            *connect.items(),
            ("web.base.url", f"http://localhost:{port}"),
            ("web.base.url.freeze", "True"),
        ]
        values = ", ".join(f"({literal(k)}, {literal(v)})" for k, v in wanted)
        parts.append(
            f"""CREATE TEMP TABLE columba_wired (key text, value text) ON COMMIT DROP;
INSERT INTO columba_wired VALUES {values};
UPDATE ir_config_parameter p SET value = w.value FROM columba_wired w
 WHERE p.key = w.key AND p.value IS DISTINCT FROM w.value;
INSERT INTO ir_config_parameter (key, value)
  SELECT key, value FROM columba_wired w
   WHERE NOT EXISTS (SELECT FROM ir_config_parameter p WHERE p.key = w.key);"""
        )
        # As controller/template.py's wiring: each website its own
        # *.localhost name, on this database's port.
        parts.append(
            f"""DO $web$BEGIN IF to_regclass('public.website') IS NOT NULL THEN
EXECUTE $sql$
WITH host AS (
  SELECT id, regexp_replace(regexp_replace(lower(split_part(split_part(
           regexp_replace(coalesce(domain, ''), '^[a-z][a-z0-9+.-]*://', '', 'i'),
           '/', 1), ':', 1)), '\\.localhost$', ''), '[^a-z0-9-]', '-', 'g') AS label
    FROM website
), named AS (
  SELECT id, coalesce(nullif(label, ''), 'website-' || id) AS label FROM host
), unique_name AS (
  SELECT id, CASE WHEN count(*) OVER (PARTITION BY label) > 1
                  THEN label || '-' || id ELSE label END AS label
    FROM named
)
UPDATE website w SET domain = 'http://' || n.label || '.localhost:{int(port)}'
  FROM unique_name n WHERE w.id = n.id$sql$;
END IF; END$web$;"""
        )
        admin = (
            "(SELECT res_id FROM ir_model_data"
            " WHERE module = 'base' AND name = 'user_admin')"
        )
        parts.append(
            "UPDATE res_users SET login = 'admin', active = true,"
            f" password = {literal(odoo_password_hash(password))} WHERE id = {admin};"
        )
        parts.append("COMMIT;")
        return "\n".join(parts) + "\n"

    # --- servers ---------------------------------------------------------------------

    def server(self, database: str) -> dict[str, Any] | None:
        """The database's running server, or None (a record whose port lock
        is free is a server that died: removed)."""
        path = self.paths.state_dir / "servers" / f"{database}.json"
        data = read_json(path)
        if not isinstance(data, dict) or not isinstance(data.get("port"), int):
            return None
        if self._port_held(data["port"]):
            return data
        with contextlib.suppress(FileNotFoundError):
            path.unlink()
        return None

    def servers(self) -> dict[str, dict[str, Any]]:
        return {db: rec for db in session.DATABASES if (rec := self.server(db))}

    def _port_held(self, port: int) -> bool:
        fd = self._try_lock(self.port_lock(port))
        if fd is None:
            return True
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)
        return False

    def start_server(self, database: str, profile: str) -> dict[str, Any]:
        """Start a detached server on the database's port (its own session,
        output to its log; it holds the port's lock for its life), wait for
        /web/login and check it answers for this database as the admin."""
        port = self.port(database)
        deadline = time.monotonic() + contract.BUSY_WAIT_SECONDS
        said = False
        while (fd := self._try_lock(self.port_lock(port))) is None:
            if time.monotonic() >= deadline:
                raise Busy(f"port {port} is leased by a test run")
            if not said:
                self.say(f"port {port} is leased by a test run: waiting")
                said = True
            self.sleep(POLL_SECONDS)
        log = self.log_path("serve")
        argv = self.odoo_argv(database, profile, ["--http-port", str(port)])
        flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW
        out = os.open(log, flags, 0o644)
        try:
            proc = subprocess.Popen(
                argv,
                stdin=subprocess.DEVNULL,
                stdout=out,
                stderr=subprocess.STDOUT,
                env=self.odoo_environ(),
                start_new_session=True,
                pass_fds=(fd,),
            )
        finally:
            os.close(out)
            os.close(fd)  # the server keeps the lock
        record = {
            "pid": proc.pid,
            "port": port,
            "profile": profile,
            "started": time.time(),
            "log": self.display(log),
        }
        path = self.paths.state_dir / "servers" / f"{database}.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        write_atomic(path, json.dumps(record) + "\n")
        outcome = wait_login(
            f"http://127.0.0.1:{port}/web/login",
            proc,
            self.limit("server_start_timeout_minutes"),
            poll=LOGIN_POLL_SECONDS,
            alive=lambda: not self._cancel.is_set(),
        )
        if outcome == "ok":
            problem = self.check_database(database)
        elif outcome == "error":
            problem = "it answers only server errors"
        else:
            problem = "no answer"
        if problem is not None:
            self.stop_server(database)
            with contextlib.suppress(subprocess.TimeoutExpired):
                proc.wait(timeout=1)
            raise OdooEnvError(
                f"the server on {database} did not start ({problem}); see {log}\n"
                + tail(log)
            )
        return record

    def check_database(self, database: str) -> str | None:
        """Log in as the admin and read /web/session/get_session_info: None
        when the server answers for this database, else what is wrong."""
        password = self.db_env.get(ADMIN_PASSWORD)
        if not password:
            return f"db.env has no {ADMIN_PASSWORD}"
        base = f"http://127.0.0.1:{self.port(database)}"
        opener = urllib.request.build_opener(
            urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar())
        )

        def call(path: str, params: dict[str, Any]) -> Any:
            body = json.dumps(
                {"jsonrpc": "2.0", "method": "call", "params": params, "id": 1}
            ).encode()
            request = urllib.request.Request(
                base + path, data=body, headers={"Content-Type": "application/json"}
            )
            with opener.open(request, timeout=120) as response:
                return json.loads(response.read())

        name = self.dbname(database)
        try:
            login = call(
                "/web/session/authenticate",
                {"db": name, "login": "admin", "password": password},
            )
            if not isinstance(login, dict) or login.get("error"):
                return "the admin could not log in"
            info = call("/web/session/get_session_info", {})
        except (urllib.error.URLError, OSError, ValueError):
            return "the session check failed"
        result = info.get("result") if isinstance(info, dict) else None
        if not isinstance(result, dict) or result.get("db") != name:
            return "it answers for another database"
        return None

    def stop_server(self, database: str) -> bool:
        """SIGTERM to the server's group, SIGKILL after the grace period;
        False when none was running."""
        record = self.server(database)
        if record is None:
            return False
        pid, port = int(record["pid"]), int(record["port"])
        for sig in (signal.SIGTERM, signal.SIGKILL):
            signal_group(pid, sig)
            end = time.monotonic() + STOP_GRACE_SECONDS
            while self._port_held(port) and time.monotonic() < end:
                time.sleep(0.1)
            if not self._port_held(port):
                break
        with contextlib.suppress(ChildProcessError, OSError):
            os.waitpid(pid, os.WNOHANG)
        with contextlib.suppress(FileNotFoundError):
            (self.paths.state_dir / "servers" / f"{database}.json").unlink()
        return True

    def free_slot(self, database: str, holder: str | None, deadline: float) -> None:
        """At most `limits.max_servers` servers: stop the least recently
        started one whose database is not held (by another holder); else
        wait, then Busy."""
        limit = int(self.env["limits"]["max_servers"])
        said = False
        while True:
            running = {db: r for db, r in self.servers().items() if db != database}
            if len(running) < limit:
                return
            free = [
                (r.get("started", 0), db)
                for db, r in running.items()
                if (held := self.hold_of(db)) is None or held == holder
            ]
            if free:
                _, victim = min(free)
                self.stop_server(victim)
                self.say(f"stopped the server on {victim} (server limit {limit})")
                continue
            if time.monotonic() >= deadline:
                raise Busy(f"every server slot ({limit}) serves a held database")
            if not said:
                self.say("every server slot serves a held database: waiting")
                said = True
            self.sleep(POLL_SECONDS)

    # --- Odoo steps ------------------------------------------------------------------

    def judge(
        self,
        database: str,
        code: int | None,
        log: Path,
        *,
        profile: str = BASE,
        upgrading: bool = False,
    ) -> Outcome:
        """ok, timeout, failed, or stack_failed (an install on scratch that
        failed in a module no PR or companion changes, D7). A `-u` with the
        PR's or a companion's code also upgrades the changed modules'
        unchanged dependents: one failing there is the change's, `failed`.
        So is one that fails in an install with that code after a changed
        module was loaded: it may depend on it."""
        if code is None:
            return Outcome("timeout", log, failed_module(log))
        if code == 0 and not log_failed(log):
            return Outcome("ok", log)
        module = failed_module(log)
        changed = self.env["changed_modules"]
        if (
            database == SCRATCH
            and module is not None
            and module not in changed
            and (
                profile == BASE
                or not (upgrading or any(m in changed for m in loaded_modules(log)))
            )
        ):
            return Outcome("stack_failed", log, module)
        return Outcome("failed", log, module)

    @recorded("upgrade")
    def module_step(
        self,
        database: str,
        profile: str,
        install: Sequence[str],
        upgrade: Sequence[str],
        *,
        command: str,
        timeout: float | None = None,
        stop: Callable[[], bool] | None = None,
        isolate: bool = True,
    ) -> Outcome:
        """One `-i`/`-u` run (`--load-language` with an install on scratch),
        then the isolation (`isolate=False`: the caller's, when it passed;
        a run that did not pass is isolated here, whatever it committed)."""
        args = ["--stop-after-init", "--no-http"]
        if install:
            args += ["-i", ",".join(install)]
            if database == SCRATCH:
                args.append("--load-language=" + ",".join(contract.LANGUAGES))
        if upgrade:
            args += ["-u", ",".join(upgrade)]
        if timeout is None:
            key = "install_timeout_minutes" if install else "upgrade_timeout_minutes"
            timeout = self.limit(key)
        log = self.log_path(command)
        argv = self.odoo_argv(database, profile, args)
        try:
            code = self.run_odoo(argv, log, timeout, stop=stop)
        except Cancelled:
            self.isolate_partial(database, profile)
            return Outcome(
                "cancelled", log, installed=list(install), upgraded=list(upgrade)
            )
        outcome = self.judge(
            database, code, log, profile=profile, upgrading=bool(upgrade)
        )
        outcome.installed, outcome.upgraded = list(install), list(upgrade)
        if outcome.ok and isolate:
            self.isolate(database, profile)
        elif not outcome.ok:
            self.isolate_partial(database, profile)
        return outcome

    def reset_scratch(self) -> None:
        """`DROP OWNED BY` the role (the extensions, the superuser's, stay;
        the role stays NOCREATEDB) and its filestore."""
        self.sql(SCRATCH, f"DROP OWNED BY {ident(self.env['role'])};")
        store = self.paths.data_dir / "filestore" / self.dbname(SCRATCH)
        shutil.rmtree(store, ignore_errors=True)
        self.set_state(
            SCRATCH,
            state="empty",
            installed=False,
            profile=None,
            failed_step=None,
            failed_result=None,
        )

    @recorded("install", SCRATCH)
    def install_scratch(
        self,
        profile: str,
        modules: Sequence[str],
        *,
        demo: bool,
        command: str,
        stop: Callable[[], bool] | None = None,
    ) -> Outcome:
        """From an empty scratch: `l10n_ch` first, then the modules, their
        dependencies and the fixtures' modules in one `-i`, the five
        languages and demo data as asked, under the install timeout; then
        the isolation."""
        rest = list(dict.fromkeys([*modules, *contract.FIXTURE_MODULES]))
        rest = [m for m in rest if m != contract.FIRST_MODULE]
        requested: list[str] = []
        common = [
            "--stop-after-init",
            "--no-http",
            # Odoo 18 decides demo data when it initializes the database; an
            # empty --without-demo loads it.
            "--without-demo=" if demo else "--without-demo=all",
            "--load-language=" + ",".join(contract.LANGUAGES),
        ]
        log = self.log_path(command)
        end = time.monotonic() + self.limit("install_timeout_minutes")
        try:
            for i, step in enumerate(([contract.FIRST_MODULE], rest)):
                if not step:
                    continue
                argv = self.odoo_argv(SCRATCH, profile, [*common, "-i", ",".join(step)])
                code = self.run_odoo(
                    argv,
                    log,
                    end - time.monotonic(),
                    append_log=i > 0,
                    stop=stop,
                    on_start=partial(requested.extend, step),
                )
                judged = self.judge(SCRATCH, code, log, profile=profile)
                if not judged.ok:
                    judged.installed = requested
                    self.isolate_partial(SCRATCH, profile)
                    return judged
        except Cancelled:
            self.isolate_partial(SCRATCH, profile)
            return Outcome("cancelled", log, installed=requested)
        self.isolate(SCRATCH, profile)
        return Outcome("ok", log, installed=requested)

    @recorded("fixtures", SCRATCH)
    def fixture_step(
        self, profile: str, *, stop: Callable[[], bool] | None = None
    ) -> Outcome:
        """`columba/runner/fixtures.py` in `odoo-bin shell` on scratch, then
        the isolation."""
        log = self.log_path("fixtures")
        argv = self.odoo_argv(SCRATCH, profile, ["shell", "--no-http"])
        try:
            code = self.run_odoo(
                argv,
                log,
                self.limit("fixtures_timeout_minutes"),
                stdin=fixtures_script(),
                stop=stop,
            )
        except Cancelled:
            self.isolate_partial(SCRATCH, profile)
            return Outcome("cancelled", log)
        try:
            text = log.read_text(encoding="utf-8", errors="replace")
        except OSError:
            text = ""
        made, skipped, failed = parse_fixtures(text)
        result = "timeout" if code is None else "ok"
        if code not in (None, 0) or failed:
            result = "failed"
        outcome = Outcome(result, log, failed=failed)
        outcome.fixtures = {"made": made, "skipped": skipped}
        if code is not None:
            self.isolate(SCRATCH, profile)
        else:
            self.isolate_partial(SCRATCH, profile)
        return outcome

    def probe(self, database: str, profile: str) -> list[dict[str, Any]]:
        """D10: each `probe_columns` column's type, default and NOT NULL on
        the database (information_schema, as the role)."""
        columns = self.env.get("probe_columns") or []
        if not columns:
            return []
        pairs = sorted({(c["table"], c["column"]) for c in columns})
        rows = ", ".join(f"({literal(t)}, {literal(c)})" for t, c in pairs)
        data = self.sql_json(
            database,
            f"""SELECT coalesce(json_agg(json_build_object(
  'table', w.t, 'column', w.c, 'type', c.data_type,
  'default', c.column_default, 'not_null', (c.is_nullable = 'NO'))), '[]'::json)
FROM (VALUES {rows}) AS w(t, c)
LEFT JOIN information_schema.columns c
  ON c.table_schema = 'public' AND c.table_name = w.t AND c.column_name = w.c;""",
        )
        found = {(r["table"], r["column"]): r for r in data or []}
        result = []
        for table, column in pairs:
            row = found.get((table, column)) or {}
            kind, default = row.get("type"), row.get("default")
            result.append(
                {
                    "table": table,
                    "column": column,
                    "profile": profile,
                    "type": str(kind)[:100] if kind else None,
                    "default": None if default is None else str(default)[:200],
                    "not_null": bool(row.get("not_null")) if kind else None,
                }
            )
        return result

    # --- the bring-up's lowest-priority install --------------------------------------

    def cancel_bringup_install(self) -> None:
        """Ask the bring-up's lowest-priority install on scratch to stop (or
        not to start)."""
        path = self.paths.state_dir / "bringup" / CANCEL_SCRATCH
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch()

    def bringup_install_cancelled(self) -> bool:
        return (self.paths.state_dir / "bringup" / CANCEL_SCRATCH).exists()


def load_runtime(
    *,
    env_dir: Path | None = None,
    out: Path | None = None,
    evidence: Path | None = None,
    state_dir: Path | None = None,
    data_dir: Path | None = None,
    companions: Path | None = None,
    python: str | None = None,
    odoo_bin: str | None = None,
    psql: str | None = None,
    verbose: bool = True,
) -> LocalRuntime:
    """Read env/env.json (schema-checked) and db.env; the Runtime every
    command uses."""
    env_dir = env_dir or contract.ENV_PATH.parent
    try:
        env = json.loads((env_dir / session.ENV_JSON).read_bytes())
    except FileNotFoundError as error:
        raise NotReady("no env.json: odoo-env runs inside a review session") from error
    except (OSError, ValueError) as error:
        raise NotReady("env.json cannot be read") from error
    # Before the schema: a minimal env.json has no database to act on.
    e2e = env.get("e2e", "runs") if isinstance(env, dict) else "runs"
    if e2e != "runs":
        why = NO_E2E.get(e2e) if isinstance(e2e, str) else None
        raise NoEndToEnd(
            f"no database in this review ({why or 'end-to-end checks do not run'}):"
            " odoo-env has nothing to run; review the code without it"
        )
    try:
        validate_env(env)
    except SchemaError as error:
        raise NotReady("env.json does not match its schema") from error
    paths = Paths(
        env_dir=env_dir,
        out=out or contract.OUT,
        evidence=evidence or contract.EVIDENCE,
        state_dir=state_dir or contract.STATE_DIR,
        data_dir=data_dir or Path(session.ODOO_DATA_DIR),
        companions=companions or Path(session.COMPANIONS_DIR),
    )
    return LocalRuntime(
        env,
        read_db_env(env_dir / session.DB_ENV),
        paths,
        python=python or contract.ODOO_PYTHON,
        odoo_bin=odoo_bin or contract.ODOO_BIN,
        psql=psql or PSQL,
        verbose=verbose,
    )


# --- helpers ------------------------------------------------------------------------


def read_json(path: Path) -> Any:
    try:
        return json.loads(path.read_bytes())
    except (OSError, ValueError):
        return None


def write_atomic(path: Path, text: str) -> None:
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


def append(path: Path, line: str) -> None:
    """Append to a file of out/ (agent-writable): never through a link."""
    flags = os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK
    fd = os.open(path, flags, 0o644)
    try:
        os.write(fd, line.encode())
    finally:
        os.close(fd)


def parse_time(text: Any) -> float | None:
    if not isinstance(text, str):
        return None
    try:
        return datetime.fromisoformat(text).timestamp()
    except ValueError:
        return None


def signal_group(pid: int, sig: int) -> None:
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(pid, sig)


def stop_process(proc: subprocess.Popen) -> None:
    """SIGTERM to its group, then SIGKILL after the grace period."""
    signal_group(proc.pid, signal.SIGTERM)
    try:
        proc.wait(timeout=STOP_GRACE_SECONDS)
    except subprocess.TimeoutExpired:
        signal_group(proc.pid, signal.SIGKILL)
        with contextlib.suppress(subprocess.TimeoutExpired):
            proc.wait(timeout=STOP_GRACE_SECONDS)


def tail(path: Path, lines: int = TAIL_LINES) -> str:
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""
    return "\n".join(text.splitlines()[-lines:])


# --- the commands -------------------------------------------------------------------


def run(args: argparse.Namespace, runtime: Runtime) -> int:
    """Run `args.command` (any but `test`); return an exit code."""
    if not isinstance(runtime, LocalRuntime):
        raise TypeError("odoo-env's commands need the local runtime")
    with signals(runtime):
        return COMMANDS[args.command](args, runtime)


@contextlib.contextmanager
def signals(runtime: LocalRuntime) -> Iterator[None]:
    """On SIGTERM or SIGINT, stop the Odoo process the command started (not
    a detached server); the command records its step `cancelled`."""
    if threading.current_thread() is not threading.main_thread():
        yield
        return

    def handler(signum: int, frame: Any) -> None:
        runtime.cancel()

    previous = {s: signal.signal(s, handler) for s in (signal.SIGTERM, signal.SIGINT)}
    try:
        yield
    finally:
        for s, h in previous.items():
            signal.signal(s, h)


def finish(runtime: LocalRuntime, outcome: Outcome, what: str) -> int:
    """The exit code of a step's outcome (an error for the agent when it
    did not pass)."""
    if outcome.ok:
        runtime.say(f"{what}: ok")
        return contract.EXIT_OK
    log = outcome.log
    where = f"; see {log}" if log else ""
    detail = ("\n" + tail(log)) if log else ""
    if outcome.result == "timeout":
        raise StepTimeout(f"{what}: stopped at its timeout{where}")
    if outcome.result == "cancelled":
        raise Cancelled(f"{what}: cancelled{where}")
    if outcome.result == "stack_failed":
        raise StackFailed(
            f"{what}: {outcome.module} failed to install, a module no pull request"
            f" changes (a stack problem){where}{detail}"
        )
    raise OdooEnvError(f"{what}: failed{where}{detail}")


def cmd_status(args: argparse.Namespace, rt: LocalRuntime) -> int:
    setup = rt.setup() or {}
    servers = rt.servers()
    databases = {}
    for db in session.DATABASES:
        state = rt.state(db)
        entry = (setup.get("databases") or {}).get(db) or {}
        server = servers.get(db)
        databases[db] = {
            "state": state["state"],
            "reason": state.get("reason"),
            "installed": bool(state.get("installed")),
            "profile": state.get("profile"),
            "failed_step": state.get("failed_step"),
            "port": rt.port(db),
            "urls": rt.database(db).get("urls") or {"base": rt.url(db)},
            "server": (
                {"port": server["port"], "profile": server["profile"]}
                if server
                else None
            ),
            "hold": rt.hold_of(db),
            "bring_up": {
                "path": entry.get("path"),
                "steps": entry.get("steps") or [],
                "failed_step": entry.get("failed_step"),
            },
            "probe": entry.get("probe") or [],
        }
    status = {
        "static_gate": "open" if rt.gate_open() else "waiting",
        "bring_up_ended": bool(setup.get("ended")),
        "databases": databases,
        "copy_state": {
            m: {"state": c["state"], "basis": c["basis"]}
            for m, c in rt.env["copy_state"].items()
        },
        "changed_modules": sorted(rt.env["changed_modules"]),
        "profiles": {p: rt.shas(p) for p in session.PROFILES},
        "companions": [
            {"repo": c["repo"], "number": c["number"], "eligibility": c["eligibility"]}
            for c in rt.env["companions"]
        ],
        "ports": rt.env["ports"],
    }
    print(json.dumps(status, indent=2))
    return contract.EXIT_OK


def db_ended(setup: dict[str, Any], database: str) -> bool:
    if setup.get("ended"):
        return True
    entry = (setup.get("databases") or {}).get(database) or {}
    steps = entry.get("steps") or []
    if any(s.get("result") in ("running", "waiting_static") for s in steps):
        return False
    return entry.get("state") in ("ready", "failed", "data_only", "unavailable")


def gate_waiting(setup: dict[str, Any], database: str) -> bool:
    steps = ((setup.get("databases") or {}).get(database) or {}).get("steps") or []
    results = {s.get("result") for s in steps}
    return "waiting_static" in results and "running" not in results


def cmd_wait(args: argparse.Namespace, rt: LocalRuntime) -> int:
    wanted = [args.database] if args.database else list(session.DATABASES)
    timeout = getattr(args, "timeout", None)
    limit = min(timeout, WAIT_LIMIT_SECONDS) if timeout else WAIT_LIMIT_SECONDS
    start = time.monotonic()
    while True:
        setup = rt.setup()
        if setup is None:
            if time.monotonic() - start >= WAIT_APPEAR_SECONDS:
                print("no bring-up is recorded (no out/env-setup.json)")
                return contract.EXIT_OK
        elif all(db_ended(setup, db) for db in wanted):
            for db in wanted:
                entry = setup["databases"][db]
                line = f"{db}: {entry['state']} (path {entry['path']}"
                if entry.get("failed_step"):
                    line += f", failed at {entry['failed_step']}"
                print(line + ")")
            return contract.EXIT_OK
        elif not rt.gate_open():
            # Exit 5 at once rather than block: the agent that runs `wait`
            # is the one that writes the checkpoint. Once the gate is open,
            # a step still recorded `waiting_static` is queued behind the
            # other database's PR step: keep waiting.
            waiting = [db for db in wanted if gate_waiting(setup, db)]
            if waiting and all(db in waiting or db_ended(setup, db) for db in wanted):
                raise NotReady(
                    f"{', '.join(waiting)}: waiting for your static checkpoint"
                    " (findings.json)"
                )
        elapsed = time.monotonic() - start
        if elapsed >= limit:
            if timeout and limit < WAIT_LIMIT_SECONDS:
                # The agent's short wait (it keeps its prompt cache warm
                # between calls): nothing failed, it runs `wait` again.
                target = f" {args.database}" if args.database else ""
                raise StepTimeout(
                    f"the bring-up is still running after {timeout} s;"
                    f" run `odoo-env wait{target} --timeout {timeout}` again"
                )
            raise StepTimeout("the bring-up has not ended")
        rt.sleep(min(POLL_SECONDS * 4, max(limit - elapsed, 0.0)))


def module_flags(args: Sequence[str]) -> tuple[list[str], list[str]]:
    """The modules of -i/--init and -u/--update in an odoo-bin argv."""
    install: list[str] = []
    update: list[str] = []
    items = list(args)
    for i, arg in enumerate(items):
        for short, long, into in (
            ("-i", "--init", install),
            ("-u", "--update", update),
        ):
            value = None
            if arg in (short, long):
                value = items[i + 1] if i + 1 < len(items) else ""
            elif arg.startswith(long + "="):
                value = arg.split("=", 1)[1]
            elif arg.startswith(short) and len(arg) > 2 and not arg.startswith("--"):
                value = arg[2:]
            if value is not None:
                into += [m.strip() for m in value.split(",") if m.strip()]
    return install, update


def refuse_run_args(args: Sequence[str]) -> None:
    for arg in args:
        name = arg.split("=", 1)[0]
        if (
            name in ("-d", "--database", "--addons-path", "-c", "--config")
            or (arg.startswith("-d") and not arg.startswith("--"))
            or name.startswith(("--db_", "--db-"))
        ):
            raise Refused(
                f"run refuses {name}: the database, its connection and the"
                " addons path come from the profile's conf"
            )


# What a `run` may do on a database that is only queried (data_only anon):
# print Odoo's version or help, or open `odoo-bin shell` as `odoo-env shell`.
QUERY_RUN_FLAGS = ("--version", "--help", "-h")
QUERY_RUN_SUBCOMMANDS = ("shell",)


def run_purpose(args: Sequence[str]) -> str:
    """`change` with -i/-u; `query` for --version, --help or the shell
    subcommand; any other launch (a server, another subcommand) `serve`
    (milestone 2 E2: a data_only anon is never served or changed)."""
    install, update = module_flags(args)
    if install or update:
        return "change"
    items = list(args)
    if items and not items[0].startswith("-"):
        return "query" if items[0] in QUERY_RUN_SUBCOMMANDS else "serve"
    if any(arg in QUERY_RUN_FLAGS for arg in items):
        return "query"
    return "serve"


def cmd_run(args: argparse.Namespace, rt: LocalRuntime) -> int:
    db, profile = args.database, args.code
    odoo_args = list(args.odoo_args)
    refuse_run_args(odoo_args)
    install, update = module_flags(odoo_args)
    changing = bool(install or update)
    rt.require(db, run_purpose(odoo_args))
    argv = rt.odoo_argv(db, profile, odoo_args)
    key = "install_timeout_minutes" if install else "upgrade_timeout_minutes"
    if changing:
        context = rt.changing(db, profile, contract.holder_of(args))
    else:
        deadline = time.monotonic() + contract.BUSY_WAIT_SECONDS
        context = rt.lock(db, exclusive=False, deadline=deadline)
    with context:
        log = rt.log_path("run")
        timed: Any = contextlib.nullcontext(str)  # a query is not recorded
        if changing:
            timed = phases.step(rt.paths.out, "upgrade", db)
        with timed as ended:
            try:
                code = rt.run_odoo(argv, log, rt.limit(key))
            except Cancelled:
                code = -1
            if rt.cancelled:
                outcome = Outcome("cancelled", log)
            elif changing:
                outcome = rt.judge(
                    db, code, log, profile=profile, upgrading=bool(update)
                )
            elif code is None:
                outcome = Outcome("timeout", log)
            else:
                outcome = Outcome("ok" if code == 0 else "failed", log)
            ended(outcome.result)
        outcome.installed, outcome.upgraded = install, update
        if outcome.ok and changing:
            rt.isolate(db, profile)
            rt.set_state(db, installed=True, profile=profile)
        elif changing:
            rt.isolate_partial(db, profile)
        rt.record(db, "run", profile, outcome)
    if outcome.ok:
        print(tail(log))
    return finish(rt, outcome, f"run on {db}")


def companion_script(rt: LocalRuntime, path: Path) -> None:
    """A script under /review/companions/<repo>/ runs only when that
    companion's eligibility is `run`."""
    real = Path(os.path.realpath(path))
    root = Path(os.path.realpath(rt.paths.companions))
    try:
        rel = real.relative_to(root)
    except ValueError:
        return
    repo = rel.parts[0] if rel.parts else ""
    for companion in rt.env["companions"]:
        if companion["repo"] == repo:
            if companion["eligibility"] == "run":
                return
            raise Refused(
                f"{repo} is {companion['eligibility']} ({companion['reason']}):"
                " its scripts are read, not run"
            )
    raise Refused(f"{repo} is not a companion of this review: its scripts are not run")


def cmd_shell(args: argparse.Namespace, rt: LocalRuntime) -> int:
    db, profile = args.database, args.code
    if args.script is not None:
        companion_script(rt, args.script)
    rt.require(db, "query")
    if args.script is not None:
        try:
            script = Path(args.script).read_bytes()
        except OSError as error:
            raise UsageError(f"cannot read {args.script} ({error.strerror})") from error
    else:
        script = sys.stdin.buffer.read()
    rt.paths.scripts.mkdir(parents=True, exist_ok=True)
    copy = rt.paths.scripts / f"{rt.next_seq()}.py"
    copy.write_bytes(script)
    rt.say(f"script: {copy}")
    deadline = time.monotonic() + contract.BUSY_WAIT_SECONDS
    with rt.lock(db, exclusive=False, deadline=deadline):
        log = rt.log_path("shell")
        argv = rt.odoo_argv(db, profile, ["shell", "--no-http"])
        try:
            code = rt.run_odoo(
                argv, log, rt.limit("upgrade_timeout_minutes"), stdin=script
            )
            result = "timeout" if code is None else ("ok" if code == 0 else "failed")
        except Cancelled:
            result = "cancelled"
        outcome = Outcome(result, log)
        if result in ("ok", "failed"):
            # The script may have changed anything: isolated again.
            rt.isolate(db, rt.step_profile(db))
        else:  # stopped part way: what it committed is isolated too
            rt.isolate_partial(db, rt.step_profile(db))
        rt.record(db, "shell", profile, outcome)
    with contextlib.suppress(OSError):
        data = log.read_bytes()
        sys.stdout.write(data[-SHELL_OUTPUT_BYTES:].decode(errors="replace"))
        sys.stdout.flush()
    if result == "failed":
        raise OdooEnvError(f"the script failed on {db}; see {log}")
    return finish(rt, outcome, f"shell on {db}")


def apply_outcome(
    rt: LocalRuntime, db: str, profile: str, outcome: Outcome, *, step: str
) -> None:
    """A database's state after an install or upgrade."""
    if outcome.ok:
        changes: dict[str, Any] = {"installed": True, "profile": profile}
        if profile == PR or rt.state(db)["state"] in ("empty", "failed"):
            changes.update(state="ready", failed_step=None, failed_result=None)
        rt.set_state(db, **changes)
    elif outcome.result == "stack_failed":
        rt.set_state(db, state="failed", failed_step=step, failed_result=outcome.result)


def cmd_upgrade(args: argparse.Namespace, rt: LocalRuntime) -> int:
    db, profile = args.database, args.code
    rt.require(db, "change")
    install, upgrade = rt.partition(db, profile, args.update, args.install)
    if not install and not upgrade:
        print(f"{db}: nothing to install or upgrade at {profile}")
        return contract.EXIT_OK
    rt.say(f"{db}: install {install or '-'}, upgrade {upgrade or '-'} at {profile}")
    with rt.changing(db, profile, contract.holder_of(args)):
        outcome = rt.module_step(db, profile, install, upgrade, command="upgrade")
        step = "install" if install else "upgrade"
        apply_outcome(rt, db, profile, outcome, step=step)
        rt.record(db, "upgrade", profile, outcome, step=step)
    return finish(rt, outcome, f"upgrade of {db}")


def cmd_serve(args: argparse.Namespace, rt: LocalRuntime) -> int:
    db, profile = args.database, args.code
    holder = contract.holder_of(args)
    rt.require(db, "serve")
    deadline = time.monotonic() + contract.BUSY_WAIT_SECONDS
    with rt.lock(db, exclusive=False, deadline=deadline):
        current = rt.server(db)
        if current is not None and current["profile"] == profile:
            print_urls(rt, db, profile, already=True)
            return contract.EXIT_OK
        if current is not None:
            rt.wait_hold(db, holder, deadline)
            rt.stop_server(db)
        rt.free_slot(db, holder, deadline)
        rt.start_server(db, profile)
    print_urls(rt, db, profile)
    return contract.EXIT_OK


def print_urls(
    rt: LocalRuntime, db: str, profile: str, *, already: bool = False
) -> None:
    urls = rt.database(db).get("urls") or {}
    verb = "already serves" if already else "serves"
    print(f"{db} {verb} at {profile} on port {rt.port(db)}")
    print(f"url: {urls.get('base') or rt.url(db)}")
    for company, url in sorted((urls.get("websites") or {}).items()):
        print(f"website {company}: {url}")
    print(f"log in with: odoo-env login {db} <context>")


def cmd_stop(args: argparse.Namespace, rt: LocalRuntime) -> int:
    if rt.stop_server(args.database):
        print(f"{args.database}: server stopped")
    else:
        print(f"{args.database}: no server was running")
    return contract.EXIT_OK


def cmd_psql(args: argparse.Namespace, rt: LocalRuntime) -> int:
    db = args.database
    rt.require(db, "read")
    argv, env = rt.psql_argv(db, *args.psql_args)
    if db in contract.PSQL_OPTIONS:
        env["PGOPTIONS"] = contract.PSQL_OPTIONS[db]
    try:
        return subprocess.call(argv, env=env)
    except OSError as error:
        raise OdooEnvError(f"psql could not start ({error.strerror})") from error


def cmd_isolate(args: argparse.Namespace, rt: LocalRuntime) -> int:
    db = args.database
    rt.require(db, "query")
    profile = rt.step_profile(db)
    try:
        rt.isolate(db, profile)
    except OdooEnvError:
        rt.record(db, "isolate", profile, Outcome("failed"))
        raise
    outcome = Outcome("ok")
    rt.record(db, "isolate", profile, outcome)
    return finish(rt, outcome, f"isolation of {db}")


def cmd_login(args: argparse.Namespace, rt: LocalRuntime) -> int:
    db, context = args.database, args.context
    kind, home, site, login = LOGINS[context]
    if kind == "admin":
        variable = ADMIN_PASSWORD
    else:
        variable = f"CONTEXT_PASSWORD_{context.upper()}"
    password = rt.db_env.get(variable)
    if not password:
        raise NotReady(f"db.env has no {variable}")
    rt.require(db, "query")
    spec = {
        "kind": kind,
        "home": home,
        "site": site,
        "login": login,
        "name": f"Columba {home} donor" if kind == "portal" else f"Columba {home}",
    }
    env = {
        **rt.odoo_environ(),
        "COLUMBA_LOGIN_SPEC": json.dumps(spec),
        "COLUMBA_LOGIN_PASSWORD": "" if kind == "admin" else password,
    }
    deadline = time.monotonic() + contract.BUSY_WAIT_SECONDS
    with (
        rt.lock(db, exclusive=False, deadline=deadline),
        rt.login_lock(db, deadline),
    ):
        # Under the lock: no change moves the profile meanwhile.
        profile = rt.step_profile(db)
        log = rt.log_path("login")
        argv = rt.odoo_argv(db, profile, ["shell", "--no-http"])
        try:
            code = rt.run_odoo(
                argv,
                log,
                rt.limit("server_start_timeout_minutes"),
                stdin=LOGIN_SCRIPT.encode(),
                env=env,
            )
        except Cancelled:
            rt.record(db, "login", profile, Outcome("cancelled", log))
            raise
        found = login_line(log) if code == 0 else None
        ok = isinstance(found, dict) and "error" not in found
        result = "timeout" if code is None else ("ok" if ok else "failed")
        rt.record(db, "login", profile, Outcome(result, log))
    if code is None:
        raise StepTimeout(f"login on {db}: stopped at its timeout; see {log}")
    if not isinstance(found, dict):
        raise OdooEnvError(f"login on {db}: failed; see {log}\n{tail(log)}")
    if "error" in found:
        raise NotReady(
            f"login {context} on {db}: no company found for "
            f"{', '.join(found.get('missing') or [])} (run the fixtures on scratch)"
        )
    print(f"context: {context}")
    print(f"login: {found.get('login') or login}")
    print(f"password: {password}")
    print(f"url: {found.get('host') or rt.url(db)}")
    return contract.EXIT_OK


def login_line(log: Path) -> dict[str, Any] | None:
    try:
        lines = log.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return None
    marked = [line for line in lines if line.startswith(LOGIN_MARK)]
    if not marked:
        return None
    try:
        data = json.loads(marked[-1][len(LOGIN_MARK) :])
    except ValueError:
        return None
    return data if isinstance(data, dict) else None


def fresh_install(
    rt: LocalRuntime,
    profile: str,
    modules: Sequence[str],
    *,
    demo: bool,
    command: str,
) -> Outcome:
    """Reset scratch, install from nothing, the fixture step (each with its
    isolation), one record per step. Returns the install's outcome, or the
    fixtures' when they did not pass."""
    rt.reset_scratch()
    rt.record(SCRATCH, command, profile, Outcome("ok"), step="reset")
    outcome = rt.install_scratch(profile, modules, demo=demo, command=command)
    apply_outcome(rt, SCRATCH, profile, outcome, step="install")
    rt.record(SCRATCH, command, profile, outcome, step="install", demo=demo)
    if not outcome.ok:
        return outcome
    fixtures_profile = rt.step_profile(SCRATCH)
    fixtures = rt.fixture_step(fixtures_profile)
    rt.record(SCRATCH, command, fixtures_profile, fixtures, step="fixtures")
    if not fixtures.ok:
        failed = ", ".join(fixtures.failed) or "the script"
        rt.say(f"scratch is installed; fixture steps failed: {failed}")
        return fixtures
    return outcome


def cmd_fresh(args: argparse.Namespace, rt: LocalRuntime) -> int:
    profile = args.code
    rt.cancel_bringup_install()
    rt.require(SCRATCH, "change")
    with rt.changing(SCRATCH, profile, contract.holder_of(args)):
        outcome = fresh_install(
            rt, profile, args.install, demo=args.demo, command="fresh"
        )
    return finish(rt, outcome, "fresh install of scratch")


def cmd_fixtures(args: argparse.Namespace, rt: LocalRuntime) -> int:
    rt.require(SCRATCH, "query")
    profile = rt.step_profile(SCRATCH)
    with rt.changing(SCRATCH, profile, contract.holder_of(args)):
        installed = rt.installed_modules(SCRATCH)
        missing = [m for m in contract.FIXTURE_MODULES if m not in installed]
        if missing:
            rt.say(f"installing the fixtures' modules first: {', '.join(missing)}")
            outcome = rt.module_step(
                SCRATCH,
                profile,
                missing,
                [],
                command="fixtures",
                timeout=rt.limit("install_timeout_minutes"),
            )
            rt.record(SCRATCH, "fixtures", profile, outcome, step="install")
            if not outcome.ok:
                return finish(rt, outcome, "the fixtures' modules")
        outcome = rt.fixture_step(profile)
        rt.record(SCRATCH, "fixtures", profile, outcome, step="fixtures")
    if outcome.fixtures:
        print(f"made: {', '.join(outcome.fixtures['made']) or '-'}")
        print(f"skipped: {', '.join(outcome.fixtures['skipped']) or '-'}")
    if outcome.failed:
        print(f"failed: {', '.join(outcome.failed)}")
    return finish(rt, outcome, "fixtures on scratch")


def changed_at(rt: LocalRuntime, profile: str) -> list[str]:
    return sorted(
        m for m, c in rt.env["changed_modules"].items() if profile in c["present_in"]
    )


def cmd_rehearse(args: argparse.Namespace, rt: LocalRuntime) -> int:
    holder = contract.holder_of(args)
    rt.cancel_bringup_install()
    rt.require(SCRATCH, "change")
    with rt.changing(SCRATCH, PR, holder):
        outcome = fresh_install(
            rt, BASE, changed_at(rt, BASE), demo=False, command="rehearse"
        )
        if outcome.fixtures is None and not outcome.ok:
            return finish(rt, outcome, "rehearsal: install at base")
        for row in rt.probe(SCRATCH, BASE):
            print(
                f"probe {row['table']}.{row['column']} at base: {row['type']},"
                f" default {row['default']}, not null {row['not_null']}"
            )
        install, upgrade = rt.partition(SCRATCH, PR, [], [])
        outcome = rt.module_step(
            SCRATCH, PR, install, upgrade, command="rehearse", phase="rehearsal"
        )
        apply_outcome(rt, SCRATCH, PR, outcome, step="upgrade")
        rt.record(SCRATCH, "rehearse", PR, outcome, step="upgrade")
    return finish(rt, outcome, "rehearsal: upgrade from base to the PR")


def pr_repo(rt: LocalRuntime) -> str | None:
    for repo, tree in (rt.env["profiles"].get(PR) or {}).items():
        if tree["path"] == f"{session.REVIEW}/pr":
            return repo
    return None


def cmd_order(args: argparse.Namespace, rt: LocalRuntime) -> int:
    first = args.first
    profile = session.PR_ONLY if first == "pr" else session.COMPANIONS_ONLY
    own = pr_repo(rt)
    side = sorted(
        m
        for m, c in rt.env["changed_modules"].items()
        if (c["repo"] == own) == (first == "pr")
    )
    rt.cancel_bringup_install()
    rt.require(SCRATCH, "change")
    with rt.changing(SCRATCH, profile, contract.holder_of(args)):
        outcome = fresh_install(
            rt, BASE, changed_at(rt, BASE), demo=False, command="order"
        )
        if outcome.fixtures is None and not outcome.ok:
            return finish(rt, outcome, "order: install at base")
        installed = rt.installed_modules(SCRATCH)
        present = set(changed_at(rt, profile))
        install = [m for m in side if m in present and m not in installed]
        upgrade = [m for m in side if m in present and m in installed]
        rt.say(
            f"order: {first} first: install {install or '-'}, upgrade {upgrade or '-'}"
        )
        outcome = rt.module_step(
            SCRATCH, profile, install, upgrade, command="order", phase="order"
        )
        if outcome.ok:
            rt.set_state(SCRATCH, installed=True, profile=profile)
        rt.record(SCRATCH, "order", profile, outcome, step="upgrade", first=first)
    return finish(rt, outcome, f"order: {first} first")


def cmd_hold(args: argparse.Namespace, rt: LocalRuntime) -> int:
    db = args.database
    holder = contract.holder_of(args)
    if holder is None:
        raise UsageError("hold needs --holder <id> (or $ODOO_ENV_HOLDER)")
    rt.require(db, "read")
    deadline = time.monotonic() + contract.BUSY_WAIT_SECONDS
    while rt.claim_hold(db, holder) is not None:
        # Waits as wait_hold does, then claims again: another holder may
        # take it between the two.
        rt.wait_hold(db, holder, deadline)
    print(f"{db}: held by {holder} until odoo-env release {db} --holder {holder}")
    return contract.EXIT_OK


def cmd_release(args: argparse.Namespace, rt: LocalRuntime) -> int:
    db = args.database
    holder = contract.holder_of(args)
    if rt.hold_of(db) is None:
        print(f"{db}: not held")
        return contract.EXIT_OK
    held = rt.release_hold(db, holder)
    if held is not None:
        raise Refused(f"{db} is held by {held}, not by {holder or 'you'}")
    print(f"{db}: released")
    return contract.EXIT_OK


COMMANDS: dict[str, Callable[[argparse.Namespace, LocalRuntime], int]] = {
    "status": cmd_status,
    "wait": cmd_wait,
    "run": cmd_run,
    "shell": cmd_shell,
    "upgrade": cmd_upgrade,
    "serve": cmd_serve,
    "stop": cmd_stop,
    "psql": cmd_psql,
    "isolate": cmd_isolate,
    "login": cmd_login,
    "fresh": cmd_fresh,
    "fixtures": cmd_fixtures,
    "rehearse": cmd_rehearse,
    "order": cmd_order,
    "hold": cmd_hold,
    "release": cmd_release,
}
