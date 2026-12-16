"""Put a template on Columba's PostgreSQL (story 2.1).

`import_dump` restores a dump of the anonymized copy into a candidate
database, checks it, wires it for tests, verifies what the wiring cleared
and promotes it; `promote_fixture` does the same for a database Columba built
itself (2.2). On any failure the
last approved template stays in use.

The anonymizer is the only place that cleans data (PRD Decisions Log
2026-11-25). The check here fails closed and never anonymizes; the wiring
changes test configuration only. The check reads counts, never a value, and
nothing here prints, logs or stores one.
"""

from __future__ import annotations

import hashlib
import json
import re
import time
from collections.abc import Iterable, Iterator, Mapping
from contextlib import contextmanager, suppress
from dataclasses import asdict, dataclass, replace
from datetime import UTC, datetime
from pathlib import Path

from columba.config import Config
from columba.controller import names
from columba.controller.inventory import MODULE
from columba.controller.pg import (
    SUPERUSER,
    PgError,
    Postgres,
    copy_identity,
    current_template,
    ident,
    literal,
    template_status,
)
from columba.controller.state import State

# Where the server's container sees `<state_dir>/pg-import` (compose.yaml).
IMPORT_MOUNT = "/import"
# Extensions a dump may carry that the restore leaves out: production's
# monitoring extension cannot be created by the import role and holds no data
# the tests need. Any other extension the role cannot create still fails the
# restore, so the import refuses it.
SKIPPED_EXTENSIONS = ("pg_stat_statements",)
# API credentials of payment providers, cleared by the wiring (wire()). The
# floor: names a pattern could miss, still cleared (story 5.1 D3).
PAYMENT_SECRETS = (
    "postfinance_api_application_key",
    "postfinance_api_space_id",
    "postfinance_api_spaceid",
    "postfinance_api_user_id",
    "postfinance_api_userid",
    "payu_gpo_client_secret",
    "payu_gpo_second_key",
)
# Story 5.1 D3: a provider module added later (seQura, Vipps, any new one)
# brings credential columns no fixed list names, so every payment_provider
# column whose name matches one of these LIKE patterns is one.
CREDENTIAL_PATTERNS = (
    "%key%",
    "%secret%",
    "%password%",
    "%token%",
    "%user_id",
    "%userid",
    "%space_id",
    "%spaceid",
    "%merchant_id%",
    "%pos_id%",
    "%client_id%",
)
# The types that hold a credential. Never `boolean`: `allow_tokenization` is
# a provider setting, not a credential, and keeps its value.
CREDENTIAL_TYPES = ("character varying", "text", "integer", "bigint")


def _like(pattern: str) -> re.Pattern[str]:
    """A SQL LIKE pattern (only `%` and `_`) as a case-insensitive regex."""
    body = "".join(
        ".*" if c == "%" else "." if c == "_" else re.escape(c) for c in pattern
    )
    return re.compile(body, re.IGNORECASE)


_CREDENTIAL_MATCHES = tuple(_like(pattern) for pattern in CREDENTIAL_PATTERNS)


def is_credential_column(name: str, data_type: str) -> bool:
    """Whether a `payment_provider` column holds an API credential (D3)."""
    return data_type in CREDENTIAL_TYPES and (
        name in PAYMENT_SECRETS
        or any(match.fullmatch(name) for match in _CREDENTIAL_MATCHES)
    )


def credential_columns(columns: Iterable[tuple[str, str]]) -> list[str]:
    """(`column_name`, `data_type`) from `information_schema.columns` to the
    names of the credential columns among them, sorted."""
    return sorted(
        name for name, data_type in columns if is_credential_column(name, data_type)
    )


# The payment provider's own columns: a column behind a foreign key is a
# reference (company_id, journal_id, ...), never a credential.
PAYMENT_PROVIDER_COLUMNS = """\
SELECT c.column_name, c.data_type
  FROM information_schema.columns c
 WHERE c.table_schema = 'public' AND c.table_name = 'payment_provider'
   AND NOT EXISTS (
     SELECT 1 FROM pg_constraint k
       JOIN pg_class t ON t.oid = k.conrelid
       JOIN pg_namespace n ON n.oid = t.relnamespace
       JOIN pg_attribute a ON a.attrelid = t.oid AND a.attnum = ANY (k.conkey)
      WHERE k.contype = 'f' AND n.nspname = 'public'
        AND t.relname = 'payment_provider' AND a.attname = c.column_name)
 ORDER BY 1;"""


def payment_credential_columns(pg: Postgres, db: str) -> list[str]:
    """The credential columns of the `payment_provider` table: empty when the
    table is not there at all."""
    return credential_columns(
        pg.psql(
            PAYMENT_PROVIDER_COLUMNS,
            db=db,
            what="read the payment provider columns",
        )
    )


def restore_list(toc: str) -> str:
    """The dump's table of contents without the skipped extensions' entries
    (object names only: a TOC holds no row data)."""
    skipped = tuple(
        f"{kind} {name}"
        for name in SKIPPED_EXTENSIONS
        for kind in ("EXTENSION -", "COMMENT - EXTENSION")
    )
    return "".join(
        line
        for line in toc.splitlines(keepends=True)
        if not any(
            line.rstrip().endswith(entry) or f"{entry} " in line for entry in skipped
        )
    )


_MAX_NAME = 40  # room for "_cand_<yyyymmddhhmm>" within PostgreSQL's 63


class TemplateError(RuntimeError):
    """The command cannot start (bad name, dump outside the import dir)."""


@dataclass(frozen=True)
class Item:
    """One count of the check. `where` counts the offending rows; `columns`
    must exist when the table does (else the schema changed and the check
    must be updated)."""

    key: str
    table: str
    columns: tuple[str, ...]
    where: str
    expect: int = 0


def _non_empty(column: str) -> str:
    return f"coalesce({column}, '') <> ''"


def _holds_a_value(column: str) -> str:
    """The rows where a credential column still holds one. Unlike
    `_non_empty`, this reads any type: an `integer` or `bigint` credential
    (a PostFinance space id) has no empty string to compare to (D4)."""
    c = ident(column)
    return f"{c} IS NOT NULL AND {c}::text <> ''"


def credential_check_items(columns: Iterable[str]) -> tuple[Item, ...]:
    """Story 5.1 D4: what the wiring just cleared is verified before the
    candidate is promoted — no provider row holds a value in any of them."""
    return tuple(
        Item(
            f"payment_provider.{column}",
            "payment_provider",
            (column,),
            _holds_a_value(column),
        )
        for column in columns
    )


def _parameter(key: str) -> Item:
    return Item(
        f"ir_config_parameter:{key}",
        "ir_config_parameter",
        ("key", "value"),
        f"key = {literal(key)} AND {_non_empty('value')}",
    )


def _access_token(table: str) -> Item:
    return Item(
        f"{table}.access_token", table, ("access_token",), _non_empty("access_token")
    )


# What the anonymizer clears, as counts that must be 0. The conductor keeps
# this list aligned with the anonymizer's fixes. A value the anonymizer
# rotates cannot be told from production's and is not checked.
CHECKS: tuple[Item, ...] = (
    _parameter("my_compassion.fcm_service_account"),
    _parameter("sbc_switzerland.nas_ssh_key"),
    Item("mycompassion_device_token", "mycompassion_device_token", (), "true"),
    Item(
        "google_calendar_credentials.tokens",
        "google_calendar_credentials",
        ("calendar_token", "calendar_rtoken"),
        f"{_non_empty('calendar_token')} OR {_non_empty('calendar_rtoken')}",
    ),
    # Odoo 18 keeps the Google Calendar tokens here (cleared by
    # CompassionCH/tools#36); google_calendar_credentials is the legacy table.
    Item(
        "res_users_settings.google_calendar_tokens",
        "res_users_settings",
        ("google_calendar_token", "google_calendar_rtoken"),
        f"{_non_empty('google_calendar_token')}"
        f" OR {_non_empty('google_calendar_rtoken')}",
    ),
    # Odoo regenerates these on demand. Tokens the anonymizer rotates rather
    # than clears (survey_user_input, calendar_attendee, mail_tracking_email,
    # rating_rating, iap_account) cannot be told from production's and are
    # not checked.
    _access_token("account_move"),
    _access_token("sale_order"),
    _access_token("ir_attachment"),
    _access_token("calendar_event"),
    _access_token("project_task"),
    Item(
        "payment_provider.enabled",
        "payment_provider",
        ("state",),
        "state = 'enabled'",
    ),
)
# Must be 1: an Odoo 18 database. The only item a fixture is checked for.
SANITY = Item(
    "ir_module_module:base_18_installed",
    "ir_module_module",
    ("name", "state", "latest_version"),
    "name = 'base' AND state = 'installed' AND latest_version LIKE '18.0%'",
    expect=1,
)
# A materialized view whose definition reads the clock cannot be compared
# with its rows: it is reported, not refused.
_CLOCK = (
    r"\m(now|clock_timestamp|statement_timestamp|transaction_timestamp)\s*\("
    r"|\m(current_date|current_timestamp|current_time|localtime|localtimestamp)\M"
)
ABSENT = "absent"
COLUMN_MISSING = "column_missing"


@dataclass(frozen=True)
class Outcome:
    approved: bool
    report: dict  # what the templates row's check_json holds
    seconds: dict[str, float]


@dataclass(frozen=True)
class TemplateInventory:
    modules: list[str]
    companies: int
    # Story 7.2 D4c: production's pins (repo path -> SHA, as
    # `stack.revisions()` gives them) when the import was given them; None
    # is unknown, and then the pin plays no part in a review's copy state.
    revisions: dict[str, str] | None = None


_REVISION_PATH = re.compile(r"[A-Za-z0-9_.-]{1,100}(/[A-Za-z0-9_.-]{1,100}){0,3}")
_SHA = re.compile(r"[0-9a-f]{40}")


def check_revisions(revisions: Mapping[str, str]) -> dict[str, str]:
    """Production's pins as given to `import --revisions`: repo paths to
    full SHAs, nothing else (story 7.2 D4c)."""
    if not isinstance(revisions, Mapping) or len(revisions) > 200:
        raise TemplateError("--revisions must map repo paths to SHAs")
    pins = {}
    for path, sha in revisions.items():
        if (
            not isinstance(path, str)
            or not isinstance(sha, str)
            or not _REVISION_PATH.fullmatch(path)
            or ".." in path.split("/")
            or not _SHA.fullmatch(sha)
        ):
            raise TemplateError("--revisions must map repo paths to 40-hex SHAs")
        pins[path] = sha
    return pins


def recorded_revisions(state: State, cfg: Config) -> dict[str, str] | None:
    """The pins the current approval recorded, or None (unknown)."""
    row = current_template(state, cfg.e2e.template)
    if row is None or row["inventory_json"] is None:
        return None
    try:
        pins = json.loads(row["inventory_json"]).get("revisions")
        return check_revisions(pins) if pins is not None else None
    except (ValueError, AttributeError, TemplateError):
        return None


def _inventory(pg: Postgres, db: str) -> TemplateInventory:
    """Capture only technical names and a count before closing the template."""
    rows = pg.psql(
        "SELECT name FROM public.ir_module_module WHERE state = 'installed'"
        f" AND name ~ {literal(MODULE.pattern)} ORDER BY name;"
        "\nSELECT count(*) FROM public.res_company;",
        db=db,
        what="read the template inventory",
    )
    return TemplateInventory(sorted({name for (name,) in rows[:-1]}), int(rows[-1][0]))


def approved_inventory(
    state: State, cfg: Config, *, pg: Postgres | None = None
) -> TemplateInventory | None:
    """Read the current approval, without connecting to the template."""
    row = current_template(state, cfg.e2e.template)
    if row is None or row["inventory_json"] is None:
        return None
    try:
        oid = (pg or Postgres(cfg)).database_oid(cfg.e2e.template)
    except PgError:
        return None
    if oid is None or oid != json.loads(row["check_json"]).get("oid"):
        return None
    return TemplateInventory(**json.loads(row["inventory_json"]))


# -- the check -----------------------------------------------------------


def check(pg: Postgres, db: str, items: tuple[Item, ...], *, matviews: bool):
    """Counts only. Returns (passed, {key: count | "absent" | ...})."""
    tables = sorted({item.table for item in items})
    found: dict[str, set[str]] = {}
    if tables:  # an empty list would leave `IN ()`, which is no SQL
        for table, column in pg.psql(
            f"""
SELECT c.relname, coalesce(a.attname, '') FROM pg_class c
  JOIN pg_namespace n ON n.oid = c.relnamespace
  LEFT JOIN pg_attribute a
    ON a.attrelid = c.oid AND a.attnum > 0 AND NOT a.attisdropped
 WHERE n.nspname = 'public' AND c.relkind IN ('r', 'p')
   AND c.relname IN ({", ".join(literal(t) for t in tables)});
""",
            db=db,
            what="read the checked tables",
        ):
            found.setdefault(table, set()).add(column)

    report: dict[str, int | str] = {}
    passed = True
    counted: list[Item] = []
    for item in items:
        if item.table not in found:
            report[item.key] = ABSENT
            passed &= item.expect == 0
        elif not set(item.columns) <= found[item.table]:
            report[item.key] = COLUMN_MISSING
            passed = False
        else:
            counted.append(item)
    if counted:
        selects = ",\n  ".join(
            f"(SELECT count(*) FROM public.{ident(i.table)} WHERE {i.where})"
            for i in counted
        )
        (row,) = pg.psql(f"SELECT\n  {selects};", db=db, what="count")
        for item, value in zip(counted, row, strict=True):
            report[item.key] = int(value)
            passed &= int(value) == item.expect

    if matviews:
        for schema, view, stale, clock in pg.psql(
            f"""
SELECT schemaname, matviewname,
  CASE WHEN NOT ispopulated THEN 0 ELSE
    (xpath('/row/c/text()', query_to_xml(format(
      'SELECT count(*) AS c FROM (TABLE %I.%I EXCEPT (%s)) s',
      schemaname, matviewname, rtrim(definition, E'; \\n')),
      false, true, '')))[1]::text::bigint
  END,
  definition ~* {literal(_CLOCK)}
FROM pg_matviews
WHERE schemaname NOT IN ('pg_catalog', 'information_schema')
ORDER BY 1, 2;
""",
            db=db,
            what="compare materialized views",
        ):
            if clock == "t":
                report[f"matview_reads_clock:{schema}.{view}"] = int(stale)
            else:
                report[f"matview:{schema}.{view}"] = int(stale)
                passed &= int(stale) == 0
    return passed, report


# -- the wiring ----------------------------------------------------------


def wire(pg: Postgres, db: str, port: int) -> dict[str, int]:
    """Test configuration, not cleaning; idempotent. Returns counts. The
    part done once at import (a new identity, outside URLs replaced, crons
    and mail off, the admin login, credentials cleared), then
    `wire_urls()` for `port` (story 7.2 D3: a review sets the URLs again
    for its own database's port)."""
    base = literal(f"http://localhost:{port}")
    optional = {
        row[0]
        for row in pg.psql(
            "SELECT relname FROM pg_class c JOIN pg_namespace n"
            " ON n.oid = c.relnamespace WHERE n.nspname = 'public'"
            " AND c.relkind = 'r' AND relname IN ('website', 'queue_job');",
            db=db,
            what="read the wired tables",
        )
    }
    admin = (
        "(SELECT res_id FROM ir_model_data"
        " WHERE module = 'base' AND name = 'user_admin')"
    )
    # Payment providers' API credentials: the providers are disabled, but a
    # review agent reads its own clone, and no credential for an outside
    # service may be readable there. A review needs none of them. Every column
    # that holds one, not a fixed list (D3).
    payment_columns = payment_credential_columns(pg, db)

    def counted(label: str, statement: str) -> str:
        return (
            f"WITH u AS ({statement} RETURNING 1)\n  SELECT '{label}', count(*) FROM u;"
        )

    parts = [
        "BEGIN;",
        # Parameters Odoo reads at start: a new identity (the local URL is
        # wire_urls()').
        """
CREATE TEMP TABLE wired (key text, value text) ON COMMIT DROP;
INSERT INTO wired VALUES
  ('database.secret', gen_random_uuid()::text),
  ('database.uuid', gen_random_uuid()::text);
UPDATE ir_config_parameter p SET value = w.value FROM wired w WHERE p.key = w.key;
INSERT INTO ir_config_parameter (key, value)
  SELECT key, value FROM wired w
   WHERE NOT EXISTS (SELECT FROM ir_config_parameter p WHERE p.key = w.key);
""",
        counted(
            "url_parameters",
            f"UPDATE ir_config_parameter SET value = {base}"
            " WHERE (key LIKE '%.url%' OR key LIKE '%url')"
            " AND key <> 'web.base.url'"
            " AND value LIKE 'http%' AND value NOT LIKE '%localhost%'",
        ),
        counted(
            "recaptcha_keys_deleted",
            "DELETE FROM ir_config_parameter"
            " WHERE key IN ('recaptcha_public_key', 'recaptcha_private_key')",
        ),
        # Review clones must be isolated from live services. A review's anon
        # gets dummies and the staging proxy's URLs when its environment is
        # prepared (story 5.2), or connect_fake.
        counted(
            "connect_credentials_deleted",
            "DELETE FROM ir_config_parameter WHERE key IN ("
            "'message_center_compassion.connect_api_key',"
            " 'message_center_compassion.connect_client',"
            " 'message_center_compassion.connect_secret',"
            " 'message_center_compassion.delivery_service_api_key')",
        ),
        *(
            [
                counted(
                    "payment_credentials_cleared",
                    "UPDATE payment_provider SET "
                    + ", ".join(f"{ident(c)} = NULL" for c in payment_columns)
                    + " WHERE "
                    + " OR ".join(
                        f"({ident(c)} IS NOT NULL AND {ident(c)}::text <> '')"
                        for c in payment_columns
                    ),
                )
            ]
            if payment_columns
            else []
        ),
        counted("crons_disabled", "UPDATE ir_cron SET active = false WHERE active"),
        counted(
            "mail_servers_disabled",
            "UPDATE ir_mail_server SET active = false WHERE active",
        ),
        # The copy has no filestore; Odoo rebuilds these on the first page.
        counted(
            "asset_bundles_deleted",
            "DELETE FROM ir_attachment WHERE public"
            " AND url LIKE '/web/assets/%' AND res_model = 'ir.ui.view'"
            " AND res_id = 0 AND create_uid = 1",
        ),
        # Browser checks and tests log in as admin.
        counted(
            "admin_user",
            f"UPDATE res_users SET login = 'admin', active = true WHERE id = {admin}",
        ),
    ]
    if "queue_job" in optional:
        parts.append(
            counted(
                "queue_jobs_cancelled",
                "UPDATE queue_job SET state = 'cancelled' WHERE state IN"
                " ('wait_dependencies', 'pending', 'enqueued', 'started')",
            )
        )
    parts.append("COMMIT;")
    counts = {
        label: int(value)
        for label, value in pg.psql("\n".join(parts), db=db, what="wire the template")
    }
    if counts.get("admin_user") != 1:
        raise PgError("wire the template failed (no base.user_admin)")
    return counts | wire_urls(pg, db, port)


def wire_urls(pg: Postgres, db: str, port: int) -> dict[str, int]:
    """Story 7.2 D3: `web.base.url` (frozen) and the website domains for
    `port`, on the template at import and on a review's `anon` for its
    database's port; idempotent. Returns the websites' count."""
    base = literal(f"http://localhost:{int(port)}")
    optional = {
        row[0]
        for row in pg.psql(
            "SELECT relname FROM pg_class c JOIN pg_namespace n"
            " ON n.oid = c.relnamespace WHERE n.nspname = 'public'"
            " AND c.relkind = 'r' AND relname = 'website';",
            db=db,
            what="read the wired tables",
        )
    }
    parts = [
        "BEGIN;",
        f"""
CREATE TEMP TABLE wired (key text, value text) ON COMMIT DROP;
INSERT INTO wired VALUES
  ('web.base.url', {base}),
  ('web.base.url.freeze', 'True');
UPDATE ir_config_parameter p SET value = w.value FROM wired w WHERE p.key = w.key;
INSERT INTO ir_config_parameter (key, value)
  SELECT key, value FROM wired w
   WHERE NOT EXISTS (SELECT FROM ir_config_parameter p WHERE p.key = w.key);
""",
    ]
    if "website" in optional:
        # As in the team's local Odoo setup, each website gets its own
        # *.localhost name based on its domain with dashes for dots, or
        # website-<id> if it has no domain. Chrome resolves it to loopback.
        parts.append(
            f"""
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
), u AS (
  UPDATE website w SET domain = 'http://' || n.label || '.localhost:{int(port)}'
    FROM unique_name n WHERE w.id = n.id RETURNING 1
) SELECT 'websites', count(*) FROM u;
"""
        )
    parts.append("COMMIT;")
    return {
        label: int(value)
        for label, value in pg.psql("\n".join(parts), db=db, what="wire the URLs")
    }


# -- promotion -----------------------------------------------------------


def promote(pg: Postgres, db: str, name: str, owner_role: str) -> None:
    """Give every object to the clone's future owner, freeze `db` as a
    template and swap it in as `name` (the current one becomes `_prev`)."""
    role, r, d = literal(owner_role), ident(owner_role), ident(db)
    # REASSIGN OWNED also reassigns the role's databases. Every change to
    # pg_database happens here, under the server lock (pg.py), so the role
    # owns no database while REASSIGN runs in `db`: the others (a fixture
    # under construction) go to the superuser and come back after.
    kept = [
        row[0]
        for row in pg.psql(
            f"""
BEGIN;
CREATE TEMP TABLE kept ON COMMIT DROP AS
  SELECT datname FROM pg_database
   WHERE datdba = (SELECT oid FROM pg_roles WHERE rolname = {role})
     AND datname <> {literal(db)};
DO $$DECLARE d name;
BEGIN
  FOR d IN SELECT datname FROM kept LOOP
    EXECUTE format('ALTER DATABASE %I OWNER TO {SUPERUSER}', d);
  END LOOP;
END$$;
ALTER DATABASE {d} OWNER TO {SUPERUSER};
SELECT datname FROM kept;
COMMIT;
""",
            what="take the databases from the owner role",
        )
    ]
    try:
        pg.psql(
            f"REASSIGN OWNED BY {r} TO pg_database_owner;\nANALYZE;\n",
            db=db,
            what="hand the objects to the clone owner",
        )
    finally:
        if kept:
            pg.psql(
                "".join(f"ALTER DATABASE {ident(k)} OWNER TO {r};\n" for k in kept),
                what="give the owner role its databases back",
            )
    n, prev = ident(name), f"{name}_prev"
    pg.psql(
        f"""
REVOKE CONNECT ON DATABASE {d} FROM PUBLIC;
ALTER DATABASE {d} ALLOW_CONNECTIONS false;
ALTER DATABASE {d} IS_TEMPLATE true;
""",
        what="freeze the template",
    )
    pg.drop_database(prev)
    swap = ["BEGIN;"]
    if pg.database_exists(name):
        swap.append(f"ALTER DATABASE {n} RENAME TO {ident(prev)};")
    swap += [f"ALTER DATABASE {d} RENAME TO {n};", "COMMIT;"]
    pg.psql("\n".join(swap), what="swap the template in")


# -- rows ----------------------------------------------------------------


def _now() -> datetime:
    return datetime.now(UTC)


def _iso(moment: datetime) -> str:
    return moment.astimezone(UTC).isoformat(timespec="seconds")


def _record(
    state: State,
    *,
    name: str,
    dataset: str,
    source: str,
    sha256: str | None,
    approved: bool,
    report: dict,
    created_at: str,
    now: datetime,
    inventory: TemplateInventory | None = None,
) -> None:
    with state.db:
        if approved:
            state.db.execute(
                "UPDATE templates SET state = 'retired'"
                " WHERE name = ? AND state = 'approved'",
                (name,),
            )
        state.db.execute(
            "INSERT INTO templates (name, dataset, source, source_sha256, state,"
            " check_json, created_at, approved_at, inventory_json)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                name,
                dataset,
                source,
                sha256,
                "approved" if approved else "refused",
                json.dumps(report, sort_keys=True),
                created_at,
                _iso(now) if approved else None,
                json.dumps(asdict(inventory)) if approved and inventory else None,
            ),
        )


def _check_name(name: str) -> None:
    try:
        ident(name)
    except PgError:
        raise TemplateError(
            "template names are lower-case letters, digits and _"
        ) from None
    if len(name) > _MAX_NAME:
        raise TemplateError(f"template names have at most {_MAX_NAME} characters")
    if name.endswith("_prev") or "_cand_" in name:
        raise TemplateError("_prev and _cand_ are kept for the swap")


def _provenance(dump: Path) -> tuple[str | None, str | None]:
    """(created_at, None) when the dump may be restored, else (None, why)."""
    path = dump.with_name(dump.name + ".json")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None, "provenance_missing"
    except (OSError, ValueError):
        return None, "provenance_invalid"
    if not isinstance(data, dict) or not isinstance(data.get("anonymizer"), str):
        return None, "provenance_invalid"
    if data.get("audit") != "passed":
        return None, "audit_not_passed"
    try:
        created = datetime.fromisoformat(str(data.get("created_at")))
    except ValueError:
        return None, "provenance_invalid"
    if created.tzinfo is None:
        return None, "provenance_invalid"
    return _iso(created), None


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as file:
        while chunk := file.read(1 << 20):
            digest.update(chunk)
    return digest.hexdigest()


class _Timer:
    """Seconds per step, for the report."""

    def __init__(self) -> None:
        self.seconds: dict[str, float] = {}

    @contextmanager
    def __call__(self, step: str) -> Iterator[None]:
        start = time.monotonic()
        try:
            yield
        finally:
            self.seconds[step] = round(time.monotonic() - start, 2)


# -- the commands --------------------------------------------------------


def import_dump(
    cfg: Config,
    state: State,
    dump: Path,
    *,
    name: str | None = None,
    pg: Postgres | None = None,
    now: datetime | None = None,
    revisions: Mapping[str, str] | None = None,
) -> Outcome:
    """`columba template import`: provenance, restore, check, wire, promote.
    `revisions` (story 7.2 D4c): production's pins (repo path -> SHA, as
    `stack.revisions()` gives them), recorded in the approval's
    `inventory_json`; without them the pin is unknown."""
    name = name or cfg.e2e.template
    _check_name(name)
    pins = check_revisions(revisions) if revisions is not None else None
    pg = pg or Postgres(cfg)
    now = now or _now()
    import_dir = (cfg.state_dir / "pg-import").resolve()
    dump = dump.resolve()
    if not dump.is_relative_to(import_dir) or not dump.is_file():
        raise TemplateError(f"the dump must be a file inside {import_dir}")
    source = dump.relative_to(import_dir).as_posix()
    timer = _Timer()

    def refuse(report: dict, created_at: str, sha: str | None = None) -> Outcome:
        _record(
            state,
            name=name,
            dataset="anonymized",
            source=source,
            sha256=sha,
            approved=False,
            report=report,
            created_at=created_at,
            now=now,
        )
        return Outcome(False, report, timer.seconds)

    created_at, why = _provenance(dump)
    if created_at is None:
        return refuse({"error": why}, _iso(now))
    with timer("sha256"):
        sha = _sha256(dump)

    pg.ensure_server()
    candidate = f"{name}_cand_{now:%Y%m%d%H%M}"
    c = ident(candidate)
    ((oid,),) = pg.psql(
        f"""
CREATE DATABASE {c} OWNER {ident(pg.import_role)} TEMPLATE template0
  ENCODING 'UTF8' ALLOW_CONNECTIONS false;
REVOKE CONNECT ON DATABASE {c} FROM PUBLIC;
ALTER DATABASE {c} ALLOW_CONNECTIONS true;
SELECT oid FROM pg_database WHERE datname = {literal(candidate)};
""",
        what="create the candidate",
    )
    # The row names the database it approved: a template swapped in without
    # its row (a crash in between) is not taken for this row's (pg.py).
    report: dict = {"oid": int(oid)}
    try:
        with timer("restore"):
            toc = pg.exec(
                ["pg_restore", "-l", f"{IMPORT_MOUNT}/{source}"],
                what="list the dump",
            )
            listing = f"/tmp/{candidate}.toc"
            pg.exec(
                ["sh", "-c", f"cat > {listing}"],
                what="write the restore list",
                stdin=restore_list(toc),
            )
            try:
                pg.exec(
                    [
                        "pg_restore",
                        "-U",
                        SUPERUSER,
                        "--no-owner",
                        "--no-acl",
                        f"--role={pg.import_role}",
                        "-j",
                        "4",
                        "-L",
                        listing,
                        "-d",
                        candidate,
                        f"{IMPORT_MOUNT}/{source}",
                    ],
                    what="restore the dump",
                )
            finally:
                with suppress(PgError):
                    pg.exec(["rm", "-f", listing], what="remove the restore list")
        with timer("check"):
            # pg_dump stores no rows for a materialized view, only its
            # REFRESH: the restore recomputed every view from the checked
            # tables, so comparing them here could only report noise.
            passed, report["check"] = check(
                pg, candidate, (*CHECKS, SANITY), matviews=False
            )
        if not passed:
            pg.drop_database(candidate)
            return refuse(report, created_at, sha)
        with timer("wire"):
            report["wiring"] = wire(pg, candidate, cfg.e2e.http_ports[0])
        # Story 5.1 D4: every credential column the wiring matched is verified
        # empty on the candidate before it is promoted. The check above runs
        # as it always did and first: a dump whose credentials only Columba
        # clears must not be refused for holding them.
        with timer("verify"):
            verified, report["credentials"] = check(
                pg,
                candidate,
                credential_check_items(payment_credential_columns(pg, candidate)),
                matviews=False,
            )
        if not verified:
            pg.drop_database(candidate)
            return refuse(report, created_at, sha)
        with timer("inventory"):
            inventory = replace(_inventory(pg, candidate), revisions=pins)
        # Story 8.3 D5: no copy is approved without its names index.
        with timer("names"):
            report["names"] = names.build(
                cfg, pg, candidate, copy_identity(int(oid), sha)
            )
        with timer("promote"):
            promote(pg, candidate, name, pg.import_role)
    except (PgError, names.NamesError) as error:
        with suppress(PgError):
            pg.drop_database(candidate)
        report["error"] = str(error)
        return refuse(report, created_at, sha)
    report["seconds"] = timer.seconds
    _record(
        state,
        name=name,
        dataset="anonymized",
        source=source,
        sha256=sha,
        approved=True,
        report=report,
        created_at=created_at,
        now=now,
        inventory=inventory,
    )
    names.prune(cfg, state)
    return Outcome(True, report, timer.seconds)


# The review id whose clone `index_names` reads: the controller's start
# drops it with the other clones of no running review, if this is killed.
NAMES_CLONE = "names-index"


def index_names(
    cfg: Config, state: State, *, pg: Postgres | None = None
) -> dict[str, int]:
    """`columba template names` (story 8.3 D5, D8): build the names index of
    the approved template, read from a temporary clone of it."""
    pg = pg or Postgres(cfg)
    status = template_status(state, cfg, pg=pg)
    if status.reason == "template_missing":
        raise TemplateError("no approved template on the server")
    if status.identity is None:
        raise TemplateError("the template is a fixture: it needs no names index")
    try:
        dbs = pg.create_review_dbs(NAMES_CLONE, 1, template_oid=status.oid)
        assert dbs.anon is not None
        counts = names.build(cfg, pg, dbs.anon, status.identity)
    finally:
        pg.drop_review_dbs(NAMES_CLONE)
    names.prune(cfg, state)
    return counts


def promote_fixture(
    cfg: Config,
    state: State,
    db: str,
    *,
    name: str,
    pg: Postgres | None = None,
    now: datetime | None = None,
) -> Outcome:
    """`columba template promote <db> --as <name> --dataset fixture`: a
    database built as the build role (2.2); only the sanity item is checked."""
    _check_name(name)
    ident(db)
    if db in (name, f"{name}_prev"):
        raise TemplateError("promote a database under another name")
    pg = pg or Postgres(cfg)
    now = now or _now()
    timer = _Timer()
    pg.ensure_server()
    found = pg.psql(
        "SELECT oid, pg_get_userbyid(datdba) FROM pg_database"
        f" WHERE datname = {literal(db)} AND NOT datistemplate;",
        what="look up the fixture",
    )
    if not found:
        raise TemplateError(f"no database {db} on the server")
    # Only what the build role made is a fixture: never a review clone, a
    # candidate or anything else on the server.
    ((oid, owner),) = found
    if owner != pg.build_role:
        raise TemplateError(f"{db} is not owned by {pg.build_role}")
    report: dict = {"oid": int(oid)}
    inventory = None
    try:
        with timer("check"):
            passed, report["check"] = check(pg, db, (SANITY,), matviews=False)
        if passed:
            with timer("wire"):
                report["wiring"] = wire(pg, db, cfg.e2e.http_ports[0])
            with timer("inventory"):
                inventory = _inventory(pg, db)
            with timer("promote"):
                promote(pg, db, name, pg.build_role)
    except PgError as error:
        passed = False
        report["error"] = str(error)
    if passed:
        report["seconds"] = timer.seconds
    _record(
        state,
        name=name,
        dataset="fixture",
        source=db,
        sha256=None,
        approved=passed,
        report=report,
        created_at=_iso(now),
        now=now,
        inventory=inventory,
    )
    return Outcome(passed, report, timer.seconds)
