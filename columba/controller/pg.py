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
from collections.abc import Callable, Iterable, Mapping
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


_PBKDF2 = re.compile(r"\$pbkdf2-sha512\$[0-9]+\$[A-Za-z0-9./]+\$[A-Za-z0-9./]+")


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


@dataclass(frozen=True)
class ReviewDbs:
    """Story 7.2 D1: one review's role and its two databases (E7)."""

    role: str  # "cr_<16 hex>", LOGIN NOCREATEDB NOCREATEROLE
    password: str  # generated here; never logged or in a message
    anon: str | None  # "cr_<16 hex>", None when the template is not usable
    scratch: str  # "cs_<16 hex>"
    host: str
    port: int

    def __repr__(self) -> str:
        return (
            f"ReviewDbs(role={self.role!r}, anon={self.anon!r},"
            f" scratch={self.scratch!r}, password=***)"
        )


@dataclass(frozen=True)
class ColumnShape:
    """A column as `information_schema.columns` describes it (story 7.2
    D1): its type, its default expression and whether it is NOT NULL."""

    type: str
    default: str | None
    not_null: bool


# The extensions Odoo 18 wants on a database made from template0; the
# superuser creates them, so `DROP OWNED BY` the review's role keeps them.
SCRATCH_EXTENSIONS = ("pg_trgm", "unaccent")


class Postgres:
    # Role and clone names; the integration tests use their own prefix.
    clone_prefix = "cr_"
    # Story 7.2: the empty `scratch` database (same 16 hex as the clone).
    scratch_prefix = "cs_"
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
        """`drop_review_db` by name, for the names `orphan_review_dbs` lists.
        A role's name also drops its `scratch` database first (E7: the role
        owns it); a `scratch` name drops that database only."""
        suffix = self._review_suffix(name)
        if suffix is None:
            raise PgError("not a review clone name")
        n = ident(name)
        if name.startswith(self.scratch_prefix):
            self.psql(
                f"""
SELECT count(pg_terminate_backend(pid)) FROM pg_stat_activity
 WHERE datname = {literal(name)};
DROP DATABASE IF EXISTS {n} WITH (FORCE);
""",
                what="drop the review database",
            )
            return
        scratch = self.scratch_prefix + suffix
        s = ident(scratch)
        self.psql(
            f"""
SELECT count(pg_terminate_backend(pid)) FROM pg_stat_activity
 WHERE datname IN ({literal(name)}, {literal(scratch)}) OR usename = {literal(name)};
DROP DATABASE IF EXISTS {n} WITH (FORCE);
DROP DATABASE IF EXISTS {s} WITH (FORCE);
DROP ROLE IF EXISTS {n};
""",
            what="drop the review database",
        )

    def _review_suffix(self, name: str) -> str | None:
        """The 16 hex of a review clone, scratch or role name, else None."""
        for prefix in (self.clone_prefix, self.scratch_prefix):
            m = re.fullmatch(re.escape(prefix) + "([0-9a-f]{16})", name)
            if m is not None:
                return m.group(1)
        return None

    def orphan_review_dbs(self, running: set[str]) -> list[str]:
        """Clone names (database or role, `cr_` and `cs_`, story 7.2 D1)
        whose review is not in `running`."""
        keep = {
            clone_name(r, prefix)
            for r in running
            for prefix in (self.clone_prefix, self.scratch_prefix)
        }
        patterns = " OR ".join(
            f"{{column}} LIKE {literal(prefix.replace('_', chr(92) + '_') + '%')}"
            for prefix in (self.clone_prefix, self.scratch_prefix)
        )
        rows = self.psql(
            f"""
SELECT datname FROM pg_database WHERE {patterns.format(column="datname")}
UNION SELECT rolname FROM pg_roles WHERE {patterns.format(column="rolname")};
""",
            what="list review databases",
        )
        return sorted(
            row[0]
            for row in rows
            if self._review_suffix(row[0]) is not None and row[0] not in keep
        )

    # -- the two databases of a live review (story 7.2) ----------------------

    def create_review_dbs(
        self,
        review_id: str,
        attempt: int,
        *,
        template_oid: int | None = None,
        clone_timeout_minutes: int | None = None,
        password: str | None = None,
    ) -> ReviewDbs:
        """D1: the review's role (LOGIN NOCREATEDB NOCREATEROLE), `anon`
        cloned from the template when `template_oid` names the approved
        one (checked again right after the clone), and `scratch` from
        template0 with the superuser's extensions; both owned by the role,
        CONNECT revoked from PUBLIC. What an earlier attempt left is dropped
        first (same names); a failure drops what this call made. `password`:
        the role's, generated (and recorded for the guard) by the caller
        before this call; one is generated here without it."""
        if attempt < 1:
            raise PgError("invalid attempt")
        self.ensure_server()
        role = clone_name(review_id, self.clone_prefix)
        scratch = clone_name(review_id, self.scratch_prefix)
        r, sc = ident(role), ident(scratch)
        password = password or secrets.token_hex(24)
        minutes = clone_timeout_minutes or self.cfg.e2e.clone_timeout_minutes
        self.drop_clone(role)
        try:
            self.psql(
                f"""
CREATE ROLE {r} LOGIN NOCREATEDB NOCREATEROLE NOSUPERUSER
  PASSWORD {literal(password)};
CREATE DATABASE {sc} TEMPLATE template0 ENCODING 'UTF8' OWNER {r}
  ALLOW_CONNECTIONS false;
REVOKE CONNECT ON DATABASE {sc} FROM PUBLIC;
GRANT CONNECT ON DATABASE {sc} TO {r};
ALTER DATABASE {sc} ALLOW_CONNECTIONS true;
""",
                what="create the review role and scratch",
            )
            self.psql(
                "\n".join(
                    f"CREATE EXTENSION IF NOT EXISTS {ident(e)};"
                    for e in SCRATCH_EXTENSIONS
                ),
                db=scratch,
                what="create scratch's extensions",
            )
            anon = None
            if template_oid is not None:
                anon = role
                tpl = ident(self.cfg.e2e.template)
                self.psql(
                    f"""
SET statement_timeout = '{int(minutes)}min';
CREATE DATABASE {r} TEMPLATE {tpl} OWNER {r} STRATEGY FILE_COPY
  ALLOW_CONNECTIONS false;
RESET statement_timeout;
REVOKE CONNECT ON DATABASE {r} FROM PUBLIC;
GRANT CONNECT ON DATABASE {r} TO {r};
ALTER DATABASE {r} ALLOW_CONNECTIONS true;
""",
                    what="clone the template",
                )
                # The clone must come from the approved template: a
                # promotion in between would change its data and label.
                if self.database_oid(self.cfg.e2e.template) != template_oid:
                    raise PgError("the template changed before the clone")
        except BaseException:
            with suppress(PgError):
                self.drop_clone(role)
            raise
        return ReviewDbs(
            role=role,
            password=password,
            anon=anon,
            scratch=scratch,
            host=self.cfg.e2e.postgres_host,
            port=self.cfg.e2e.postgres_port,
        )

    def drop_review_dbs(self, review_id: str) -> None:
        """Idempotent: both databases, then the role."""
        self.drop_clone(clone_name(review_id, self.clone_prefix))

    def column_shapes(
        self, db: str, columns: Iterable[tuple[str, str]]
    ) -> dict[tuple[str, str], ColumnShape]:
        """Story 7.2 D1: the shape of each (table, column) that exists in
        `db`'s public schema, from `information_schema.columns` (the DDL,
        never row data). A column that does not exist is absent."""
        ident(db)
        wanted = sorted({(ident(t) and t, ident(c) and c) for t, c in columns})
        if not wanted:
            return {}
        values = ",\n  ".join(f"({literal(t)}, {literal(c)})" for t, c in wanted)
        rows = self.psql(
            f"""
SELECT c.table_name, c.column_name, c.data_type,
       coalesce(c.column_default, '\\N'), c.is_nullable
  FROM information_schema.columns c
  JOIN (VALUES
  {values}) AS w (t, col) ON c.table_name = w.t AND c.column_name = w.col
 WHERE c.table_schema = 'public';
""",
            db=db,
            what="read the column shapes",
        )
        return {
            (row[0], row[1]): ColumnShape(
                type=row[2],
                default=None if row[3] == "\\N" else row[3],
                not_null=row[4] == "NO",
            )
            for row in rows
            if len(row) == 5
        }

    def quiesce(self, db: str) -> dict[str, int]:
        """Story 7.2 D3: crons off and queued jobs cancelled on a review's
        clone (the template is already wired; this is the attempt's)."""
        ident(db)
        has_queue = self.psql(
            "SELECT 1 FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace"
            " WHERE n.nspname = 'public' AND c.relkind = 'r'"
            " AND relname = 'queue_job';",
            db=db,
            what="read the clone's tables",
        )
        script = [
            "WITH u AS (UPDATE ir_cron SET active = false WHERE active RETURNING 1)"
            " SELECT 'crons_disabled', count(*) FROM u;"
        ]
        if has_queue:
            script.append(
                "WITH u AS (UPDATE queue_job SET state = 'cancelled' WHERE state IN"
                " ('wait_dependencies', 'pending', 'enqueued', 'started')"
                " RETURNING 1) SELECT 'queue_jobs_cancelled', count(*) FROM u;"
            )
        rows = self.psql("\n".join(script), db=db, what="quiesce the clone")
        return {row[0]: int(row[1]) for row in rows if len(row) == 2}

    def set_admin_password(self, db: str, hashed: str) -> None:
        """Story 7.2 D3 (C3): `base.user_admin`'s password, as Odoo stores
        it (a passlib pbkdf2-sha512 hash, never the password itself)."""
        ident(db)
        if not _PBKDF2.fullmatch(hashed):
            raise PgError("not a password hash")
        rows = self.psql(
            f"""
WITH u AS (
  UPDATE res_users SET password = {literal(hashed)}
   WHERE id = (SELECT res_id FROM ir_model_data
                WHERE module = 'base' AND name = 'user_admin')
  RETURNING 1)
SELECT count(*) FROM u;
""",
            db=db,
            what="set the admin password",
        )
        if rows != [["1"]]:
            raise PgError("set the admin password failed (no base.user_admin)")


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
