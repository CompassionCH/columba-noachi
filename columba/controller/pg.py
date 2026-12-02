"""Columba's PostgreSQL: review clones and the template in use (story 2.1).

The server is the `columba-pg` container (`deploy/compose.yaml`). Every
statement goes through `docker exec -i <container> psql` on the container's
local socket as the superuser `columba`, with the SQL on stdin: a password
never appears in a process's arguments. An error carries the step and
PostgreSQL's SQLSTATE codes only, never a server message, because those can
quote values.

Connect rights: every database except the empty `postgres` one has CONNECT
revoked from PUBLIC (`ensure_server`), so a review's role reaches its own
clone and `postgres` (where Odoo checks that its database exists) and
nothing else.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import sqlite3
import subprocess
from collections.abc import Callable, Mapping
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, datetime
from subprocess import CompletedProcess

from columba.config import Config
from columba.controller.github import read_secret
from columba.controller.state import State

SUPERUSER = "columba"
BUILD_PASSWORD_FILE = "columba-build.password"
_NAME = re.compile(r"^[a-z_][a-z0-9_]{0,62}$")
_SEP = "\x1f"
_SQLSTATE = re.compile(r"ERROR:\s+([0-9A-Z]{5})")
# One advisory lock key for every script Columba runs on the server.
LOCK_KEY = 0x636F6C756D6261  # "columba"
_LOCK = f"DO $$BEGIN PERFORM pg_advisory_lock({LOCK_KEY}); END$$;"
_UNLOCK = f"DO $$BEGIN PERFORM pg_advisory_unlock({LOCK_KEY}); END$$;"


class PgError(RuntimeError):
    """A statement failed. The message names the step, never a value."""


def ident(name: str) -> str:
    """A quoted identifier; only plain lower-case names are accepted."""
    if not _NAME.fullmatch(name):
        raise PgError("invalid database object name")
    return f'"{name}"'


def literal(value: str) -> str:
    """A SQL string literal (standard_conforming_strings is on)."""
    return "'" + value.replace("'", "''") + "'"


def clone_name(review_id: str, prefix: str = "cr_") -> str:
    return prefix + hashlib.sha256(review_id.encode()).hexdigest()[:16]


@dataclass(frozen=True)
class ReviewDb:
    dbname: str  # e.g. "cr_<16 hex of sha256(review_id)>"
    user: str  # the review's role, LOGIN, no other rights
    password: str  # random; never logged, never in an exception message
    host: str  # cfg.e2e.postgres_host
    port: int  # cfg.e2e.postgres_port

    def __repr__(self) -> str:
        return f"ReviewDb(dbname={self.dbname!r}, user={self.user!r}, password=***)"


class Postgres:
    # Role and clone names; the integration tests use their own prefix.
    clone_prefix = "cr_"
    import_role = "columba_import"
    build_role = "columba_build"

    def __init__(self, cfg: Config, run: Callable[..., CompletedProcess] | None = None):
        self.cfg = cfg
        self._run = run or subprocess.run
        self._ensured = False

    # -- plumbing ---------------------------------------------------------

    def exec(self, args: list[str], *, what: str, stdin: str | None = None) -> str:
        """Run a command in the server's container; stdout on success."""
        argv = ["docker", "exec", "-i", self.cfg.e2e.postgres_container, *args]
        try:
            result = self._run(
                argv, input=stdin or "", capture_output=True, text=True, check=False
            )
        except OSError:
            raise PgError(f"{what}: docker could not run") from None
        if result.returncode != 0:
            codes = sorted(set(_SQLSTATE.findall(result.stderr or "")))
            detail = f" (SQLSTATE {', '.join(codes)})" if codes else ""
            raise PgError(f"{what} failed{detail}")
        return result.stdout or ""

    def psql(
        self, script: str, *, db: str = "postgres", what: str = "SQL"
    ) -> list[list[str]]:
        """Run a script on `db` as the superuser; the rows it printed.

        Each script holds the server lock while it runs (released when it
        ends, or when psql exits on an error): two sessions changing
        database ACLs or owners at once fail with "tuple concurrently
        updated". Advisory locks are per database, so every change to
        `pg_database` runs in `postgres`."""
        out = self.exec(
            [
                "psql",
                "-U",
                SUPERUSER,
                "-X",
                "-q",
                "-At",
                "-F",
                _SEP,
                "-v",
                "ON_ERROR_STOP=1",
                "-v",
                "VERBOSITY=sqlstate",
                "-v",
                "SHOW_CONTEXT=never",
                "-d",
                db,
            ],
            what=what,
            stdin=f"{_LOCK}\n{script}\n{_UNLOCK}\n",
        )
        return [line.split(_SEP) for line in out.splitlines() if line]

    def reachable(self) -> bool:
        try:
            return self.psql("SELECT 1;", what="ping") == [["1"]]
        except PgError:
            return False

    def database_exists(self, name: str) -> bool:
        rows = self.psql(
            f"SELECT 1 FROM pg_database WHERE datname = {literal(name)};",
            what="look up a database",
        )
        return bool(rows)

    def database_oid(self, name: str) -> int | None:
        rows = self.psql(
            f"SELECT oid FROM pg_database WHERE datname = {literal(name)};",
            what="look up a database",
        )
        return int(rows[0][0]) if rows else None

    def installed_modules(self, db: str) -> dict[str, str | None]:
        """Story 2.7 D1: the installed Odoo modules of `db` and their
        `latest_version` (module metadata only, no personal data)."""
        ident(db)
        rows = self.psql(
            "SELECT name, coalesce(latest_version, '') FROM ir_module_module"
            " WHERE state IN ('installed', 'to upgrade', 'to remove');",
            db=db,
            what="read the installed modules",
        )
        return {row[0]: row[1] or None for row in rows if len(row) == 2}

    def set_parameters(self, db: str, values: dict[str, str]) -> None:
        """Story 5.2 D3: set `ir_config_parameter` keys on a review's clone
        (the Connect dummies), inserting the ones it lacks."""
        ident(db)
        rows = ",\n  ".join(f"({literal(k)}, {literal(v)})" for k, v in values.items())
        self.psql(
            f"""
BEGIN;
CREATE TEMP TABLE wanted (key text, value text) ON COMMIT DROP;
INSERT INTO wanted VALUES
  {rows};
UPDATE ir_config_parameter p SET value = w.value FROM wanted w WHERE p.key = w.key;
INSERT INTO ir_config_parameter (key, value)
  SELECT key, value FROM wanted w
   WHERE NOT EXISTS (SELECT FROM ir_config_parameter p WHERE p.key = w.key);
COMMIT;
""",
            db=db,
            what="set the clone's parameters",
        )

    def set_payu_sandbox(self, db: str, values: Mapping[str, str]) -> str:
        """Story 5.3 D1 and D5: the clone's PayU providers of the Poland
        company (the one whose partner's country is PL) get the public
        sandbox POS `values` (column -> value), `state = 'test'` and
        `is_published`; every other company's rows keep their settings.
        Archived companies count for nothing. Nothing is written unless
        exactly one active company is in Poland; the
        return says what was found: "wired", "no_poland_company",
        "several_poland_companies" or "no_payu_provider"."""
        ident(db)
        columns = ",\n       ".join(
            f"{ident(column)} = {literal(value)}" for column, value in values.items()
        )
        rows = self.psql(
            f"""
WITH pl AS (
  SELECT c.id FROM res_company c
    JOIN res_partner p ON p.id = c.partner_id
    JOIN res_country co ON co.id = p.country_id
   WHERE c.active AND co.code = 'PL'
), upd AS (
  UPDATE payment_provider
     SET {columns},
         state = 'test', is_published = true
   WHERE code = 'payu_gpo'
     AND (SELECT count(*) FROM pl) = 1
     AND company_id IN (SELECT id FROM pl)
  RETURNING 1
)
SELECT (SELECT count(*) FROM pl), (SELECT count(*) FROM upd);
""",
            db=db,
            what="wire the clone's PayU sandbox",
        )
        companies, wired = (int(value) for value in rows[0])
        if companies == 0:
            return "no_poland_company"
        if companies > 1:
            return "several_poland_companies"
        return "wired" if wired else "no_payu_provider"

    def drop_database(self, name: str) -> None:
        """Drop a database, template or not; nothing if it is gone."""
        n = ident(name)
        self.psql(
            f"""
DO $$BEGIN
  IF EXISTS (SELECT FROM pg_database
             WHERE datname = {literal(name)} AND datistemplate) THEN
    ALTER DATABASE {n} IS_TEMPLATE false;
  END IF;
END$$;
DROP DATABASE IF EXISTS {n} WITH (FORCE);
""",
            what="drop a database",
        )

    # -- the server -------------------------------------------------------

    def _build_password(self) -> str:
        """The build role's password, made once in a 0600 file next to the
        superuser's."""
        path = self.cfg.secrets_dir / BUILD_PASSWORD_FILE
        if not path.exists():
            self.cfg.secrets_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as file:
                file.write(secrets.token_hex(24) + "\n")
        return read_secret(path).strip()

    def ensure_server(self) -> None:
        """Idempotent: the import and build roles exist, and no database
        but `postgres` is open to PUBLIC."""
        if self._ensured:
            return
        imp, build = ident(self.import_role), ident(self.build_role)
        password = self._build_password()
        self.psql(
            f"""
DO $$BEGIN
  IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = {literal(self.import_role)})
  THEN CREATE ROLE {imp} NOLOGIN;
  END IF;
  IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = {literal(self.build_role)})
  THEN CREATE ROLE {build} LOGIN CREATEDB;
  END IF;
END$$;
ALTER ROLE {build} LOGIN CREATEDB PASSWORD {literal(password)};
DO $$DECLARE d name;
BEGIN
  FOR d IN SELECT datname FROM pg_database
           WHERE datname <> 'postgres'
             AND has_database_privilege('public', oid, 'CONNECT')
  LOOP
    EXECUTE format('REVOKE CONNECT ON DATABASE %I FROM PUBLIC', d);
  END LOOP;
END$$;
""",
            what="prepare the server",
        )
        self._ensured = True

    # -- review clones (2.3) ----------------------------------------------

    def create_review_db(self, review_id: str) -> ReviewDb:
        """The review's own role and its clone of the template."""
        self.ensure_server()
        name = clone_name(review_id, self.clone_prefix)
        n, tpl = ident(name), ident(self.cfg.e2e.template)
        password = secrets.token_hex(24)
        try:
            self.psql(
                f"""
CREATE ROLE {n} LOGIN PASSWORD {literal(password)};
CREATE DATABASE {n} TEMPLATE {tpl} OWNER {n} STRATEGY FILE_COPY
  ALLOW_CONNECTIONS false;
REVOKE CONNECT ON DATABASE {n} FROM PUBLIC;
GRANT CONNECT ON DATABASE {n} TO {n};
ALTER DATABASE {n} ALLOW_CONNECTIONS true;
""",
                what="create the review database",
            )
        except PgError:
            with suppress(PgError):
                self.drop_clone(name)
            raise
        return ReviewDb(
            dbname=name,
            user=name,
            password=password,
            host=self.cfg.e2e.postgres_host,
            port=self.cfg.e2e.postgres_port,
        )

    def drop_review_db(self, review_id: str) -> None:
        """Idempotent: ends the clone's sessions, drops it and its role."""
        self.drop_clone(clone_name(review_id, self.clone_prefix))

    def drop_clone(self, name: str) -> None:
        """`drop_review_db` by name, for the names `orphan_review_dbs` lists."""
        if not re.fullmatch(re.escape(self.clone_prefix) + "[0-9a-f]{16}", name):
            raise PgError("not a review clone name")
        n = ident(name)
        self.psql(
            f"""
SELECT count(pg_terminate_backend(pid)) FROM pg_stat_activity
 WHERE datname = {literal(name)} OR usename = {literal(name)};
DROP DATABASE IF EXISTS {n} WITH (FORCE);
DROP ROLE IF EXISTS {n};
""",
            what="drop the review database",
        )

    def orphan_review_dbs(self, running: set[str]) -> list[str]:
        """Clone names (database or role) whose review is not in `running`."""
        keep = {clone_name(r, self.clone_prefix) for r in running}
        pattern = literal(self.clone_prefix.replace("_", r"\_") + "%")
        rows = self.psql(
            f"""
SELECT datname FROM pg_database WHERE datname LIKE {pattern}
UNION SELECT rolname FROM pg_roles WHERE rolname LIKE {pattern};
""",
            what="list review databases",
        )
        shape = re.compile(re.escape(self.clone_prefix) + "[0-9a-f]{16}")
        return sorted(
            row[0] for row in rows if shape.fullmatch(row[0]) and row[0] not in keep
        )


# -- the template in use (FR30) --------------------------------------------


@dataclass(frozen=True)
class TemplateStatus:
    usable: bool
    reason: str | None  # "template_missing" | "template_too_old"
    dataset: str | None
    approved_at: str | None
    age_days: float | None
    # The approved row's database OID, read with its dataset and age: a
    # review checks its clone came from this database (story 2.3).
    oid: int | None = None


def current_template(state: State, name: str) -> sqlite3.Row | None:
    """The newest approved `templates` row of `name`."""
    return state.db.execute(
        "SELECT * FROM templates WHERE name = ? AND state = 'approved'"
        " ORDER BY approved_at DESC, id DESC LIMIT 1",
        (name,),
    ).fetchone()


def template_status(
    state: State,
    cfg: Config,
    now: datetime | None = None,
    *,
    pg: Postgres | None = None,
) -> TemplateStatus:
    """Whether reviews may clone `cfg.e2e.template` now. The age counts from
    the source's `created_at`, never from the import. The live database must
    be the one the row approved (same OID): a template swapped in whose row
    was never written is not taken for an older row's."""
    row = current_template(state, cfg.e2e.template)
    if row is None:
        return TemplateStatus(False, "template_missing", None, None, None)
    now = now or datetime.now(UTC)
    age = (now - datetime.fromisoformat(row["created_at"])).total_seconds() / 86400
    try:
        oid = (pg or Postgres(cfg)).database_oid(cfg.e2e.template)
    except PgError:
        oid = None
    approved_oid = json.loads(row["check_json"]).get("oid")
    if not isinstance(approved_oid, int) or isinstance(approved_oid, bool):
        approved_oid = None
    reason = None
    if oid is None or oid != approved_oid:
        reason = "template_missing"
    elif age > cfg.e2e.template_max_age_days:
        reason = "template_too_old"
    return TemplateStatus(
        usable=reason is None,
        reason=reason,
        dataset=row["dataset"],
        approved_at=row["approved_at"],
        age_days=age,
        oid=approved_oid,
    )
