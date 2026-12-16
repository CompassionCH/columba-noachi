"""Story 2.1 against the real columba-pg (`pytest -m e2e`).

Every database and role here is named t21_<run>_*, <run> random per test run
so overlapping runs never touch each other's, and all are dropped at the end.
The dumps are copied into the container (/tmp/<run>_import) instead of the
read-only /import mount, so nothing outside this test's tmp dir is written.
"""

from __future__ import annotations

import json
import secrets
import subprocess
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from columba import config
from columba.controller import environment, names, template
from columba.controller import pg as pg_mod
from columba.controller.pg import PgError, Postgres, template_status
from columba.controller.state import State
from tests.conftest import BASE_CONFIG

pytestmark = pytest.mark.e2e

CONTAINER = "columba-pg"
RUN = f"t21_{secrets.token_hex(3)}"
IN_CONTAINER = f"/tmp/{RUN}_import"
TPL, SRC, SRC2 = f"{RUN}_tpl", f"{RUN}_src", f"{RUN}_src2"
FIX, FIX_OTHER, BUILD = f"{RUN}_fix", f"{RUN}_fix_other", f"{RUN}_build"
LIKE_RUN = RUN.replace("_", r"\_") + r"\_%"
NOW = datetime(2026, 11, 25, 12, 0, tzinfo=UTC)
SOURCE_TIME = NOW - timedelta(days=3)


def _server_up() -> bool:
    try:
        result = subprocess.run(
            ["docker", "exec", CONTAINER, "pg_isready", "-U", "columba"],
            capture_output=True,
            timeout=10,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    return result.returncode == 0


if not _server_up():
    pytest.skip("columba-pg is not running", allow_module_level=True)


class T21Postgres(Postgres):
    clone_prefix = f"{RUN}_cr_"
    scratch_prefix = f"{RUN}_cs_"
    import_role = f"{RUN}_import"
    build_role = BUILD


@dataclass(frozen=True)
class Clone:
    """A review's role and its `anon` clone of the template, as story 7.2's
    `create_review_dbs` makes them (its `scratch` beside)."""

    dbs: Any

    @property
    def dbname(self) -> str:
        return self.dbs.anon

    @property
    def user(self) -> str:
        return self.dbs.role

    @property
    def password(self) -> str:
        return self.dbs.password

    def __repr__(self) -> str:
        return repr(self.dbs)


def review_db(pg: Postgres, review_id: str) -> Clone:
    oid = pg.database_oid(TPL)
    return Clone(pg.create_review_dbs(review_id, 1, template_oid=oid))


# Story 5.3's own databases ride on this module's server and cleanup.
LIKE_53 = r"t53\_%"


def _cleanup() -> None:
    admin = T21Postgres(config.parse(BASE_CONFIG))
    for (db,) in admin.psql(
        f"SELECT datname FROM pg_database WHERE datname LIKE '{LIKE_RUN}'"
        f" OR datname LIKE '{LIKE_53}';",
        what="cleanup databases",
    ):
        admin.drop_database(db)
    for (role,) in admin.psql(
        f"SELECT rolname FROM pg_roles WHERE rolname LIKE '{LIKE_RUN}';",
        what="cleanup roles",
    ):
        admin.psql(f'DROP OWNED BY "{role}"; DROP ROLE "{role}";', what="drop role")
    subprocess.run(["docker", "exec", CONTAINER, "rm", "-rf", IN_CONTAINER], check=True)


@pytest.fixture(scope="module", autouse=True)
def clean_server():
    _cleanup()
    yield
    _cleanup()


@pytest.fixture(autouse=True)
def clean_templates(monkeypatch):
    monkeypatch.setattr(template, "IMPORT_MOUNT", IN_CONTAINER)
    yield
    _cleanup()


@pytest.fixture
def cfg(tmp_path):
    data = {
        **BASE_CONFIG,
        "state_dir": str(tmp_path / "var"),
        "e2e": {"template": TPL},
    }
    cfg = config.parse(data, secrets_dir=str(tmp_path / "secrets"))
    (cfg.state_dir / "pg-import").mkdir(parents=True)
    return cfg


@pytest.fixture
def pg(cfg):
    return T21Postgres(cfg)


@pytest.fixture
def state(cfg):
    return State(cfg.db_path)


SCHEMA = """
CREATE TABLE ir_config_parameter (
  id serial PRIMARY KEY, key varchar NOT NULL UNIQUE, value text NOT NULL);
CREATE TABLE ir_module_module (
  id serial PRIMARY KEY, name varchar, state varchar, latest_version varchar);
CREATE TABLE mycompassion_device_token (id serial PRIMARY KEY, token varchar);
CREATE TABLE google_calendar_credentials (
  id serial PRIMARY KEY, calendar_token varchar, calendar_rtoken varchar);
CREATE TABLE account_move (id serial PRIMARY KEY, access_token varchar);
CREATE TABLE sale_order (id serial PRIMARY KEY, access_token varchar);
CREATE TABLE ir_attachment (
  id serial PRIMARY KEY, access_token varchar, public boolean, url varchar,
  res_model varchar, res_id int, create_uid int);
CREATE TABLE iap_account (id serial PRIMARY KEY, account_token varchar);
CREATE TABLE payment_provider (id serial PRIMARY KEY, state varchar,
  postfinance_api_application_key varchar, postfinance_api_user_id varchar);
CREATE TABLE ir_cron (id serial PRIMARY KEY, active boolean);
CREATE TABLE ir_mail_server (id serial PRIMARY KEY, active boolean);
CREATE TABLE res_users (
  id serial PRIMARY KEY, login varchar NOT NULL UNIQUE, active boolean);
CREATE TABLE ir_model_data (
  id serial PRIMARY KEY, module varchar, name varchar, model varchar, res_id int);
CREATE TABLE website (id serial PRIMARY KEY, domain varchar);
CREATE TABLE queue_job (id serial PRIMARY KEY, state varchar);
CREATE TABLE res_partner (id serial PRIMARY KEY, name varchar,
  firstname varchar, lastname varchar, is_company boolean,
  street varchar, street2 varchar, street3 varchar);
CREATE TABLE compassion_child (id serial PRIMARY KEY, name varchar,
  firstname varchar, lastname varchar, preferred_name varchar);
CREATE TABLE res_company (id serial PRIMARY KEY);
INSERT INTO res_company DEFAULT VALUES;

INSERT INTO ir_module_module (name, state, latest_version)
  VALUES ('base', 'installed', '18.0.1.3'), ('sale', 'installed', '18.0.1.0');
INSERT INTO ir_config_parameter (key, value) VALUES
  ('web.base.url', 'https://erp.example.org'),
  ('database.secret', 'old-secret'),
  ('my_compassion.fcm_service_account', ''),
  ('payment.return_url', 'https://pay.example.org/return'),
  ('report.url', 'http://localhost:8069'),
  ('recaptcha_public_key', 'k1'),
  ('recaptcha_private_key', 'k2'),
  ('message_center_compassion.connect_api_key', 'staging-key'),
  ('message_center_compassion.connect_secret', 'staging-secret'),
  ('message_center_compassion.connect_gpid', 'CH');
INSERT INTO google_calendar_credentials (calendar_token) VALUES (NULL);
INSERT INTO account_move (access_token) VALUES (NULL), ('');
INSERT INTO ir_attachment (public, url, res_model, res_id, create_uid) VALUES
  (true, '/web/assets/1/web.assets_frontend.min.css', 'ir.ui.view', 0, 1),
  (true, '/web/image/42', 'ir.ui.view', 0, 1),
  (false, NULL, 'res.partner', 3, 2);
INSERT INTO payment_provider (state, postfinance_api_application_key,
  postfinance_api_user_id) VALUES ('test', NULL, NULL), ('disabled', 'prod-key', '42');
INSERT INTO ir_cron (active) VALUES (true), (true), (false);
INSERT INTO ir_mail_server (active) VALUES (true);
INSERT INTO res_users (login, active) VALUES
  ('__system__', false), ('someone@example.org', false);
INSERT INTO ir_model_data (module, name, model, res_id)
  VALUES ('base', 'user_admin', 'res.users', 2);
INSERT INTO website (domain) VALUES
  ('https://erp.example.org'), ('https://my.example.org/'), (NULL);
INSERT INTO queue_job (state) VALUES ('pending'), ('started'), ('done');
INSERT INTO res_partner (name, firstname, lastname, is_company, street) VALUES
  ('Quartenoud Zélie', 'Zélie', 'Quartenoud', false, E'Chemin des\nOrvets 14'),
  ('Atelier du Pont', NULL, 'Atelier du Pont', true, 'Orvets');
INSERT INTO compassion_child (name, preferred_name, lastname)
  VALUES (NULL, 'Ysaline', 'Broquet');
CREATE MATERIALIZED VIEW partner_names AS SELECT id, name FROM res_partner;
CREATE MATERIALIZED VIEW partners_today AS
  SELECT id, now()::date AS day FROM res_partner;
"""


def _source(pg: Postgres, db: str, extra: str = "") -> None:
    pg.psql(f'CREATE DATABASE "{db}";', what="create source")
    pg.psql(SCHEMA + extra, db=db, what="fill source")


def _dump(pg: Postgres, cfg, db: str, *, audit: str | None = "passed") -> str:
    """Dump `db` into the import dir and the container; returns the path."""
    data = subprocess.run(
        ["docker", "exec", CONTAINER, "pg_dump", "-U", "columba", "-Fc", "-d", db],
        capture_output=True,
        check=True,
    ).stdout
    name = f"{db}.dump"
    path = cfg.state_dir / "pg-import" / name
    path.write_bytes(data)
    if audit is not None:
        path.with_name(name + ".json").write_text(
            json.dumps(
                {
                    "created_at": SOURCE_TIME.isoformat(),
                    "anonymizer": "abc1234",
                    "audit": audit,
                }
            )
        )
    subprocess.run(
        [
            "docker",
            "exec",
            "-i",
            CONTAINER,
            "sh",
            "-c",
            f'mkdir -p {IN_CONTAINER} && cat > "{IN_CONTAINER}/$1"',
            "sh",
            name,
        ],
        input=data,
        check=True,
    )
    return str(path)


def _import(cfg, state, pg, db: str, extra: str = "", *, now=NOW, **kw):
    _source(pg, db, extra)
    path = _dump(pg, cfg, db, **kw)
    from pathlib import Path

    return template.import_dump(cfg, state, Path(path), pg=pg, now=now)


def _databases(pg: Postgres) -> set[str]:
    return {
        row[0]
        for row in pg.psql(
            f"SELECT datname FROM pg_database WHERE datname LIKE '{LIKE_RUN}';"
        )
    }


def _rows(state):
    return [dict(r) for r in state.db.execute("SELECT * FROM templates ORDER BY id")]


def _as_role(db_user: str, password: str, db: str, sql: str = "SELECT 1"):
    """psql over TCP with the role's password (on stdin, never in argv)."""
    return subprocess.run(
        [
            "docker",
            "exec",
            "-i",
            CONTAINER,
            "sh",
            "-c",
            "IFS= read -r PGPASSWORD; export PGPASSWORD; exec psql -X -At "
            '-v ON_ERROR_STOP=1 -h "$(hostname -i | cut -d" " -f1)" '
            '-U "$1" -d "$2" -c "$3"',
            "sh",
            db_user,
            db,
            sql,
        ],
        input=password + "\n",
        capture_output=True,
        text=True,
    )


# -- refusals ---------------------------------------------------------------


@pytest.mark.parametrize(
    ("audit", "error"),
    [(None, "provenance_missing"), ("failed", "audit_not_passed")],
)
def test_no_provenance_or_failed_audit_is_refused_before_restoring(
    cfg, state, pg, audit, error
):
    outcome = _import(cfg, state, pg, SRC, audit=audit)

    assert not outcome.approved
    assert outcome.report == {"error": error}
    assert _databases(pg) == {SRC}  # no candidate was made
    (row,) = _rows(state)
    assert row["state"] == "refused"
    assert row["source_sha256"] is None


def test_planted_value_is_refused_and_current_template_kept(cfg, state, pg):
    first = _import(cfg, state, pg, SRC)
    assert first.approved, first.report

    planted = _import(
        cfg,
        state,
        pg,
        SRC2,
        "UPDATE ir_config_parameter SET value = 'planted'"
        " WHERE key = 'my_compassion.fcm_service_account';",
        now=NOW + timedelta(minutes=5),
    )

    assert not planted.approved
    check = planted.report["check"]
    assert check["ir_config_parameter:my_compassion.fcm_service_account"] == 1
    assert "planted" not in json.dumps(planted.report)
    assert _databases(pg) == {SRC, SRC2, TPL}  # candidate dropped
    approved, refused = _rows(state)
    assert (approved["state"], refused["state"]) == ("approved", "refused")
    assert "planted" not in refused["check_json"]
    assert template_status(state, cfg, NOW, pg=pg).usable


def test_stale_materialized_view_is_refused(pg):
    # pg_restore refreshes every materialized view, so a dump cannot carry a
    # stale one: the check is shown on a database directly.
    _source(pg, SRC, "UPDATE res_partner SET name = 'anonymized';")

    passed, report = template.check(
        pg, SRC, (*template.CHECKS, template.SANITY), matviews=True
    )

    assert not passed
    assert report["matview:public.partner_names"] == 2
    assert report["matview_reads_clock:public.partners_today"] == 0


def test_dropped_checked_column_is_refused(cfg, state, pg):
    outcome = _import(
        cfg, state, pg, SRC, "ALTER TABLE account_move DROP COLUMN access_token;"
    )

    assert not outcome.approved
    assert outcome.report["check"]["account_move.access_token"] == "column_missing"


# -- approval, wiring, promotion -------------------------------------------


def test_clean_dump_is_approved_wired_and_promoted(cfg, state, pg):
    outcome = _import(cfg, state, pg, SRC)

    assert outcome.approved, outcome.report
    check = outcome.report["check"]
    assert check["mycompassion_device_token"] == 0
    assert check["sale_order.access_token"] == 0
    assert check["ir_module_module:base_18_installed"] == 1
    # The restore recomputes every materialized view: the import does not
    # compare them (template.py).
    assert not any(key.startswith("matview") for key in check)
    assert outcome.report["wiring"] == {
        "url_parameters": 1,
        "recaptcha_keys_deleted": 2,
        "connect_credentials_deleted": 2,
        "payment_credentials_cleared": 1,
        "crons_disabled": 2,
        "mail_servers_disabled": 1,
        "asset_bundles_deleted": 1,
        "admin_user": 1,
        "queue_jobs_cancelled": 2,
        "websites": 3,
    }
    assert set(outcome.seconds) >= {"restore", "check", "wire", "promote"}
    (row,) = _rows(state)
    assert row["state"] == "approved"
    assert row["dataset"] == "anonymized"
    assert row["source"] == f"{SRC}.dump"
    assert len(row["source_sha256"]) == 64
    assert row["created_at"] == SOURCE_TIME.isoformat()

    flags = pg.psql(
        f"SELECT datistemplate, datallowconn, has_database_privilege('public', oid,"
        f" 'CONNECT') FROM pg_database WHERE datname = '{TPL}';"
    )
    assert flags == [["t", "f", "f"]]

    # What a clone sees (read here as the superuser, on synthetic data).
    review = review_db(pg, "wired")
    values = dict(
        pg.psql(
            "SELECT key, value FROM ir_config_parameter WHERE key IN"
            " ('web.base.url', 'web.base.url.freeze', 'payment.return_url',"
            " 'report.url', 'database.secret')"
            " UNION ALL SELECT 'recaptcha', count(*)::text FROM ir_config_parameter"
            " WHERE key LIKE 'recaptcha%'"
            " UNION ALL SELECT 'domains', string_agg(domain, ' ' ORDER BY id)"
            " FROM website"
            " UNION ALL SELECT 'crons', count(*)::text FROM ir_cron WHERE active"
            " UNION ALL SELECT 'jobs', string_agg(state, ' ' ORDER BY id)"
            " FROM queue_job"
            " UNION ALL SELECT 'assets', count(*)::text FROM ir_attachment"
            " UNION ALL SELECT 'admin', login || ' ' || active FROM res_users"
            " WHERE id = 2;",
            db=review.dbname,
        )
    )
    assert values == {
        "web.base.url": "http://localhost:8070",
        "web.base.url.freeze": "True",
        "payment.return_url": "http://localhost:8070",
        "report.url": "http://localhost:8069",
        "database.secret": values["database.secret"],
        "recaptcha": "0",
        "domains": "http://erp-example-org.localhost:8070"
        " http://my-example-org.localhost:8070 http://website-3.localhost:8070",
        "crons": "0",
        "jobs": "cancelled cancelled done",
        "assets": "2",
        "admin": "admin true",
    }
    assert values["database.secret"] != "old-secret"

    # Importing again keeps the replaced template as _prev.
    again = _import(cfg, state, pg, SRC2, now=NOW + timedelta(minutes=5))
    assert again.approved, again.report
    assert {TPL, f"{TPL}_prev"} <= _databases(pg)
    assert [r["state"] for r in _rows(state)] == ["retired", "approved"]


# A provider module the fixed list never heard of, an integer credential and
# a setting that only looks like one. (Story 5.1 D3, D4.)
CREDENTIALS = """
ALTER TABLE payment_provider ADD COLUMN sequra_account_key varchar;
ALTER TABLE payment_provider ADD COLUMN postfinance_api_space_id integer;
ALTER TABLE payment_provider ADD COLUMN allow_tokenization boolean NOT NULL
  DEFAULT true;
UPDATE payment_provider SET sequra_account_key = 'sequra-key-1',
  postfinance_api_space_id = 90210, allow_tokenization = true
 WHERE state = 'test';
"""


def test_a_credential_no_list_names_is_cleared_and_verified(cfg, state, pg):
    outcome = _import(cfg, state, pg, SRC, CREDENTIALS)

    assert outcome.approved, outcome.report
    # Every matched column is verified empty before the promotion (D4).
    assert outcome.report["credentials"] == {
        "payment_provider.postfinance_api_application_key": 0,
        "payment_provider.postfinance_api_space_id": 0,
        "payment_provider.postfinance_api_user_id": 0,
        "payment_provider.sequra_account_key": 0,
    }
    assert outcome.report["wiring"]["payment_credentials_cleared"] == 2
    assert "sequra-key-1" not in json.dumps(outcome.report)

    clone = review_db(pg, "cred")
    assert pg.psql(
        "SELECT state, sequra_account_key IS NULL"
        " AND postfinance_api_space_id IS NULL"
        " AND postfinance_api_application_key IS NULL,"
        " allow_tokenization FROM payment_provider ORDER BY id;",
        db=clone.dbname,
    ) == [
        # Every credential gone, the setting kept;
        ["test", "t", "t"],
        # a disabled provider stays disabled.
        ["disabled", "t", "t"],
    ]


def test_a_credential_the_wiring_left_behind_refuses_the_import(
    cfg, state, pg, monkeypatch
):
    # The clearing skipped: what D4 verifies is not the wiring's word for it.
    monkeypatch.setattr(template, "wire", lambda _pg, _db, _port: {})

    outcome = _import(cfg, state, pg, SRC, CREDENTIALS)

    assert not outcome.approved
    assert outcome.report["credentials"] == {
        # Every column the wiring matched still holds what the copy carried.
        "payment_provider.postfinance_api_application_key": 1,
        "payment_provider.postfinance_api_space_id": 1,
        "payment_provider.postfinance_api_user_id": 1,
        "payment_provider.sequra_account_key": 1,
    }
    assert "sequra-key-1" not in json.dumps(outcome.report)
    assert _databases(pg) == {SRC}  # the candidate was dropped
    (row,) = _rows(state)
    assert row["state"] == "refused"
    assert "sequra-key-1" not in row["check_json"]


def test_wiring_is_idempotent(pg):
    _source(pg, SRC)
    first = template.wire(pg, SRC, 8069)
    second = template.wire(pg, SRC, 8069)

    assert first["websites"] == second["websites"] == 3
    assert second["url_parameters"] == 0
    assert second["crons_disabled"] == 0
    domains = pg.psql("SELECT domain FROM website ORDER BY id;", db=SRC)
    assert domains[0] == ["http://erp-example-org.localhost:8069"]


# -- clones -------------------------------------------------------------------


def test_clone_role_owns_its_clone_and_reaches_nothing_else(cfg, state, pg):
    assert _import(cfg, state, pg, SRC).approved
    assert _import(
        cfg, state, pg, SRC2, now=NOW + timedelta(minutes=5)
    ).approved  # now there is a _prev
    pg.psql(f'CREATE DATABASE "{TPL}_cand_202611251300";')
    pg._ensured = False
    pg.ensure_server()  # revokes PUBLIC's CONNECT on the new database

    review = review_db(pg, "review-1")
    other = review_db(pg, "review-2")

    assert review.dbname == pg_mod.clone_name("review-1", f"{RUN}_cr_")
    assert review.user == review.dbname
    assert review.password not in repr(review)
    ok = _as_role(
        review.user,
        review.password,
        review.dbname,
        "ALTER TABLE res_partner ADD COLUMN t21 int;"
        " CREATE INDEX t21_idx ON res_partner (name);"
        " ALTER TABLE ir_cron ALTER COLUMN active SET DEFAULT true;"
        " REFRESH MATERIALIZED VIEW partner_names;",
    )
    assert ok.returncode == 0, ok.stderr
    assert _as_role(review.user, review.password, "postgres").returncode == 0
    for db in (
        TPL,
        f"{TPL}_prev",
        f"{TPL}_cand_202611251300",
        other.dbname,
        "columba",
        "template1",
    ):
        denied = _as_role(review.user, review.password, db)
        assert denied.returncode != 0, db
    wrong = _as_role(review.user, "not-the-password", review.dbname)
    assert wrong.returncode != 0


def test_drop_is_idempotent_and_orphans_are_listed(cfg, state, pg):
    assert _import(cfg, state, pg, SRC).approved
    a = review_db(pg, "a")
    b = review_db(pg, "b")

    assert pg.orphan_review_dbs({"a"}) == sorted([b.dbname, b.dbs.scratch])
    pg.drop_review_db("b")
    pg.drop_review_db("b")
    assert pg.orphan_review_dbs({"a"}) == []
    assert pg.orphan_review_dbs(set()) == sorted([a.dbname, a.dbs.scratch])
    roles = pg.psql(
        f"SELECT rolname FROM pg_roles WHERE rolname LIKE '{LIKE_RUN[:-1]}cr\\_%';"
    )
    assert roles == [[a.user]]
    with pytest.raises(PgError):
        pg.drop_clone(SRC)


def test_fixture_built_as_build_role_promotes_and_clones(cfg, state, pg):
    pg.ensure_server()
    pg.psql(
        f'CREATE DATABASE "{FIX}" OWNER "{BUILD}";'
        f' CREATE DATABASE "{FIX_OTHER}" OWNER "{BUILD}";'
    )
    pg.psql(f"SET ROLE {BUILD};\n" + SCHEMA, db=FIX, what="build fixture")

    outcome = template.promote_fixture(cfg, state, FIX, name=TPL, pg=pg)

    assert outcome.approved, outcome.report
    assert outcome.report["check"] == {"ir_module_module:base_18_installed": 1}
    (row,) = _rows(state)
    assert (row["dataset"], row["source"], row["source_sha256"]) == (
        "fixture",
        FIX,
        None,
    )
    owners = pg.psql(
        r"SELECT datname, pg_get_userbyid(datdba) FROM pg_database"
        f" WHERE datname LIKE '{LIKE_RUN}' ORDER BY 1;"
    )
    assert owners == [[FIX_OTHER, BUILD], [TPL, "columba"]]
    status = template_status(state, cfg, NOW, pg=pg)
    assert status.usable and status.dataset == "fixture"

    review = review_db(pg, "fixture-review")
    ok = _as_role(
        review.user,
        review.password,
        review.dbname,
        "ALTER TABLE res_users ADD COLUMN t21 int; CREATE INDEX ON website (domain);",
    )
    assert ok.returncode == 0, ok.stderr


def test_fixture_without_base_18_is_refused(cfg, state, pg):
    pg.ensure_server()
    pg.psql(f'CREATE DATABASE "{FIX}" OWNER "{BUILD}";')
    pg.psql("CREATE TABLE ir_module_module (name varchar);", db=FIX)

    outcome = template.promote_fixture(cfg, state, FIX, name=TPL, pg=pg)

    assert not outcome.approved
    assert outcome.report["check"] == {
        "ir_module_module:base_18_installed": "column_missing"
    }
    assert TPL not in _databases(pg)


def test_status_age_counts_from_the_source(cfg, state, pg):
    assert _import(cfg, state, pg, SRC).approved

    fresh = template_status(state, cfg, NOW, pg=pg)
    old = template_status(state, cfg, SOURCE_TIME + timedelta(days=29), pg=pg)

    assert fresh.usable and fresh.dataset == "anonymized"
    assert fresh.age_days == pytest.approx(3)
    assert fresh.approved_at == NOW.isoformat(timespec="seconds")
    assert (old.usable, old.reason) == (False, "template_too_old")
    pg.drop_database(TPL)
    assert template_status(state, cfg, NOW, pg=pg).reason == "template_missing"
    # A database swapped in under the name without its row (a crash between
    # the swap and the SQLite write) is not the approved one.
    pg.psql(f'CREATE DATABASE "{TPL}";')
    assert template_status(state, cfg, NOW, pg=pg).reason == "template_missing"


# -- the names index (story 8.3) ----------------------------------------------


def test_an_import_indexes_the_copy_and_the_command_indexes_it_again(cfg, state, pg):
    outcome = _import(cfg, state, pg, SRC)

    # the person in both orders, the child's shown name in both orders
    assert outcome.report["names"] == {"name": 4, "address": 1}
    status = template_status(state, cfg, NOW, pg=pg)
    (path,) = (cfg.state_dir / "names").glob("*.json")
    assert path.stem == status.identity
    index = names.Index(cfg, status.identity)
    text = "Zelie Quartenoud, chemin des Orvets 14, Ysaline Broquet, Atelier du Pont"
    assert {kind for kind, _ in index.matches(text)} == {"name", "address"}
    assert not list(index.matches("Atelier du Pont"))

    path.unlink()
    before = _databases(pg)
    assert template.index_names(cfg, state, pg=pg) == {"name": 4, "address": 1}
    assert names.names_problem(cfg, status.identity) is None
    assert _databases(pg) == before  # the temporary clone is gone


def test_a_copy_without_the_expected_columns_is_refused(cfg, state, pg):
    extra = "ALTER TABLE compassion_child RENAME COLUMN preferred_name TO nick;"
    outcome = _import(cfg, state, pg, SRC, extra)

    assert not outcome.approved
    assert outcome.report["error"] == (
        "the copy has no compassion_child.preferred_name"
    )
    assert _databases(pg) == {SRC}


def test_promote_refuses_what_the_build_role_did_not_make(cfg, state, pg):
    assert _import(cfg, state, pg, SRC).approved
    review = review_db(pg, "not-a-fixture")

    for db in (review.dbname, SRC):
        with pytest.raises(template.TemplateError, match="not owned by"):
            template.promote_fixture(cfg, state, db, name=f"{RUN}_x", pg=pg)

    assert [r["state"] for r in _rows(state)] == ["approved"]


def test_concurrent_acl_changes_are_serialized(cfg, state, pg):
    from concurrent.futures import ThreadPoolExecutor

    assert _import(cfg, state, pg, SRC).approved

    def churn(i: int) -> None:
        own = T21Postgres(cfg)  # a fresh instance runs ensure_server again
        review_db(own, f"c{i}")
        own.ensure_server()
        own.drop_review_db(f"c{i}")

    with ThreadPoolExecutor(6) as pool:
        list(pool.map(churn, range(12)))  # XX000 would raise here

    assert pg.orphan_review_dbs(set()) == []


# -- story 5.3: the hand-over wires PayU's sandbox (databases t53_*) ---------

PAYU_DB = f"t53_{RUN}_payu"

# payment_payu_gpo's provider fields over 2.1's synthetic schema: one PayU
# row on the Poland company and one on a second company (story 5.3 D5),
# production having left them without credentials.
PAYU_SCHEMA = """
INSERT INTO ir_module_module (name, state)
  VALUES ('payment_payu_gpo', 'installed');
ALTER TABLE res_company ADD COLUMN partner_id int;
ALTER TABLE res_company ADD COLUMN active boolean NOT NULL DEFAULT true;
ALTER TABLE res_partner ADD COLUMN country_id int;
CREATE TABLE res_country (id serial PRIMARY KEY, code varchar);
INSERT INTO res_country (code) VALUES ('PL'), ('CH');
-- Two new companies, Poland's and Switzerland's, on new partners.
INSERT INTO res_partner (name, country_id) VALUES
  ('The Poland company', 1), ('The Switzerland company', 2);
INSERT INTO res_company (partner_id) VALUES (3), (4);
ALTER TABLE payment_provider
  ADD COLUMN code varchar,
  ADD COLUMN company_id int,
  ADD COLUMN is_published boolean NOT NULL DEFAULT false,
  ADD COLUMN payu_gpo_pos_id varchar,
  ADD COLUMN payu_gpo_client_id varchar,
  ADD COLUMN payu_gpo_client_secret varchar,
  ADD COLUMN payu_gpo_second_key varchar;
UPDATE payment_provider
   SET code = 'payu_gpo', company_id = (SELECT min(id) FROM res_company
                                        WHERE partner_id = 3) WHERE id = 1;
INSERT INTO payment_provider (state, code, company_id, is_published,
                              payu_gpo_pos_id)
  VALUES ('disabled', 'payu_gpo',
          (SELECT min(id) FROM res_company WHERE partner_id = 4), false, '999');
"""

PROVIDERS = (
    "SELECT id, state, is_published, coalesce(payu_gpo_pos_id, '-'),"
    " coalesce(payu_gpo_client_id, '-'), payu_gpo_client_secret IS NULL,"
    " payu_gpo_second_key IS NULL FROM payment_provider ORDER BY id;"
)


def _payu_db(pg: Postgres) -> None:
    _source(pg, PAYU_DB, PAYU_SCHEMA)


def test_payu_sandbox_lands_on_the_poland_company_only(pg):
    _payu_db(pg)

    assert pg.set_payu_sandbox(PAYU_DB, environment.PAYU_SANDBOX_POS) == "wired"

    pos = environment.PAYU_SANDBOX_POS["payu_gpo_pos_id"]
    client = environment.PAYU_SANDBOX_POS["payu_gpo_client_id"]
    assert pg.psql(PROVIDERS, db=PAYU_DB) == [
        # The Poland company's row: sandbox values, test mode, published.
        ["1", "test", "t", pos, client, "f", "f"],
        # A PostFinance-shaped row keeps everything it had.
        ["2", "disabled", "f", "-", "-", "t", "t"],
        # The second company's PayU row keeps its settings (D5).
        ["3", "disabled", "f", "999", "-", "t", "t"],
    ]
    # What `_get_compatible_providers` searches for, a public user of the
    # Poland company paying in the company's currency: state, publication
    # and company all hold now (the story's D5 conditions).
    assert pg.psql(
        "SELECT count(*) FROM payment_provider WHERE company_id ="
        " (SELECT c.id FROM res_company c"
        "    JOIN res_partner p ON p.id = c.partner_id"
        "    JOIN res_country co ON co.id = p.country_id AND co.code = 'PL')"
        " AND state IN ('enabled', 'test') AND is_published;",
        db=PAYU_DB,
    ) == [["1"]]


def test_wiring_is_idempotent_and_leaves_the_other_company(pg):
    _payu_db(pg)
    pg.set_payu_sandbox(PAYU_DB, environment.PAYU_SANDBOX_POS)
    before = pg.psql(PROVIDERS, db=PAYU_DB)

    assert pg.set_payu_sandbox(PAYU_DB, environment.PAYU_SANDBOX_POS) == "wired"

    assert pg.psql(PROVIDERS, db=PAYU_DB) == before


def test_an_archived_second_poland_company_does_not_block_the_wiring(pg):
    _payu_db(pg)
    pg.psql(
        "INSERT INTO res_partner (name, country_id) VALUES ('PL archived', 1);\n"
        "INSERT INTO res_company (partner_id, active)\n"
        "  VALUES ((SELECT max(id) FROM res_partner), false);",
        db=PAYU_DB,
        what="archive a second Poland company",
    )

    assert pg.set_payu_sandbox(PAYU_DB, environment.PAYU_SANDBOX_POS) == "wired"

    pos = environment.PAYU_SANDBOX_POS["payu_gpo_pos_id"]
    assert pg.psql(
        f"SELECT count(*) FROM payment_provider WHERE payu_gpo_pos_id = '{pos}';",
        db=PAYU_DB,
    ) == [["1"]]


@pytest.mark.parametrize(
    ("fix", "outcome"),
    [
        ("DELETE FROM res_company WHERE partner_id IN (3, 4);", "no_poland_company"),
        (
            "INSERT INTO res_partner (name, country_id) VALUES ('PL two', 1);\n"
            "INSERT INTO res_company (partner_id) VALUES"
            " ((SELECT max(id) FROM res_partner));",
            "several_poland_companies",
        ),
    ],
)
def test_no_single_poland_company_sets_nothing(pg, fix, outcome):
    _payu_db(pg)
    pg.psql(fix, db=PAYU_DB, what="move the companies")
    before = pg.psql(PROVIDERS, db=PAYU_DB)

    assert pg.set_payu_sandbox(PAYU_DB, environment.PAYU_SANDBOX_POS) == outcome

    assert pg.psql(PROVIDERS, db=PAYU_DB) == before
