"""Story 2.1 with a fake `docker exec`: the SQL each step sends, and that no
password or value reaches argv, an error message or the templates row."""

from __future__ import annotations

import json
import re
import stat
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from columba import cli, config
from columba.controller import pg as pg_mod
from columba.controller import template
from columba.controller.pg import (
    PgError,
    Postgres,
    clone_name,
    current_template,
    template_status,
)
from columba.controller.state import State
from tests.conftest import BASE_CONFIG

NOW = datetime(2026, 11, 25, 12, 0, tzinfo=UTC)
LOCK, UNLOCK = pg_mod._LOCK, pg_mod._UNLOCK


class FakeDocker:
    """Records each `docker exec`; `answer(argv, stdin)` returns
    (returncode, stdout, stderr) or None for (0, "", "")."""

    def __init__(self, answer=None):
        self.calls: list[tuple[list[str], str]] = []
        self.answer = answer or (lambda argv, stdin: None)

    def __call__(self, argv, *, input, capture_output, text, check):
        assert capture_output and text and not check
        if "psql" in argv:  # every script holds the server lock
            assert input.startswith(LOCK + "\n") and input.endswith(UNLOCK + "\n")
            input = input[len(LOCK) + 1 : -len(UNLOCK) - 1].strip("\n")
        self.calls.append((argv, input))
        rc, out, err = self.answer(argv, input) or (0, "", "")
        return subprocess.CompletedProcess(argv, rc, out, err)

    @property
    def scripts(self) -> list[str]:
        return [stdin for _, stdin in self.calls]

    def argv_text(self) -> str:
        return " ".join(" ".join(argv) for argv, _ in self.calls)


@pytest.fixture
def cfg(tmp_path):
    data = {**BASE_CONFIG, "state_dir": str(tmp_path / "var")}
    return config.parse(data, secrets_dir=str(tmp_path / "secrets"))


@pytest.fixture
def state(cfg):
    return State(cfg.db_path)


def rows(*values: tuple) -> str:
    return "".join("\x1f".join(str(v) for v in row) + "\n" for row in values)


# -- plumbing -----------------------------------------------------------------


def test_sql_goes_on_stdin_to_psql_in_the_container(cfg):
    fake = FakeDocker(lambda argv, stdin: (0, rows((1,)), ""))
    pg = Postgres(cfg, run=fake)

    assert pg.psql("SELECT 1;", db="x") == [["1"]]

    ((argv, stdin),) = fake.calls
    assert argv[:7] == ["docker", "exec", "-i", "columba-pg", "psql", "-U", "columba"]
    assert argv[argv.index("-d") + 1] == "x"
    assert "ON_ERROR_STOP=1" in argv and "VERBOSITY=sqlstate" in argv
    assert stdin == "SELECT 1;"


def test_an_error_carries_the_sqlstate_never_the_server_message(cfg):
    stderr = (
        "psql:<stdin>:3: ERROR:  23505\n"
        "DETAIL:  Key (login)=(someone@example.org) already exists.\n"
    )
    pg = Postgres(cfg, run=FakeDocker(lambda argv, stdin: (3, "", stderr)))

    with pytest.raises(PgError) as error:
        pg.psql("UPDATE res_users SET login = 'admin';", what="wire the template")

    assert str(error.value) == "wire the template failed (SQLSTATE 23505)"


def test_names_are_checked_before_they_reach_sql(cfg):
    pg = Postgres(cfg, run=FakeDocker())
    for bad in ('x"; DROP DATABASE columba; --', "Upper", "a" * 64):
        with pytest.raises(PgError):
            pg.drop_database(bad)
    assert pg._run.calls == []


# -- the server and the clones ------------------------------------------------


def test_installed_modules_reads_only_module_metadata(cfg):
    out = rows(("base", "18.0.1.3"), ("hr_switzerland", "18.0.1.0.3"), ("x", ""))
    fake = FakeDocker(lambda argv, stdin: (0, out, ""))
    pg = Postgres(cfg, run=fake)

    assert pg.installed_modules("cr_0123456789abcdef") == {
        "base": "18.0.1.3",
        "hr_switzerland": "18.0.1.0.3",
        "x": None,
    }
    ((argv, stdin),) = fake.calls
    assert argv[argv.index("-d") + 1] == "cr_0123456789abcdef"
    assert stdin == (
        "SELECT name, coalesce(latest_version, '') FROM ir_module_module"
        " WHERE state IN ('installed', 'to upgrade', 'to remove');"
    )
    with pytest.raises(PgError):
        pg.installed_modules("bad name")


def test_set_parameters_upserts_on_the_clone(cfg):
    fake = FakeDocker(lambda argv, stdin: (0, "", ""))
    pg = Postgres(cfg, run=fake)
    pg.set_parameters("cr_0123456789abcdef", {"a.key": "it's", "b": "x"})
    ((argv, stdin),) = fake.calls
    assert argv[argv.index("-d") + 1] == "cr_0123456789abcdef"
    assert "('a.key', 'it''s'),\n  ('b', 'x');" in stdin
    assert "UPDATE ir_config_parameter" in stdin and "COMMIT;" in stdin
    with pytest.raises(PgError):
        pg.set_parameters("bad name", {"a": "b"})


def test_set_payu_sandbox_wires_only_poland_test_published_and_paid(cfg):
    """Story 5.3 D1 and D5: the sandbox values, `state = 'test'` and
    `is_published`, on the PayU rows of the one Poland company only."""
    fake = FakeDocker(lambda argv, stdin: (0, rows((1, 2)), ""))
    pg = Postgres(cfg, run=fake)

    outcome = pg.set_payu_sandbox(
        "cr_0123456789abcdef",
        {"payu_gpo_pos_id": "300746", "payu_gpo_client_secret": "pub-sandbox-key"},
    )

    assert outcome == "wired"
    ((argv, stdin),) = fake.calls
    assert argv[argv.index("-d") + 1] == "cr_0123456789abcdef"
    assert "\"payu_gpo_pos_id\" = '300746'" in stdin
    assert "\"payu_gpo_client_secret\" = 'pub-sandbox-key'" in stdin
    assert "state = 'test', is_published = true" in stdin
    assert "code = 'payu_gpo'" in stdin
    assert "co.code = 'PL'" in stdin
    # Archived companies are not Poland's for this purpose.
    assert "c.active AND co.code = 'PL'" in stdin
    with pytest.raises(PgError):
        pg.set_payu_sandbox("bad name", {"payu_gpo_pos_id": "x"})


@pytest.mark.parametrize(
    ("companies", "wired", "outcome"),
    [
        (0, 0, "no_poland_company"),
        (2, 0, "several_poland_companies"),
        (1, 0, "no_payu_provider"),
        (1, 3, "wired"),
    ],
)
def test_set_payu_sandbox_reports_what_it_found(cfg, companies, wired, outcome):
    fake = FakeDocker(lambda argv, stdin: (0, rows((companies, wired)), ""))

    assert Postgres(cfg, run=fake).set_payu_sandbox("x", {}) == outcome


def test_ensure_server_makes_roles_and_revokes_public_connect(cfg):
    fake = FakeDocker()
    pg = Postgres(cfg, run=fake)

    pg.ensure_server()
    pg.ensure_server()  # once per instance

    (script,) = fake.scripts
    assert 'CREATE ROLE "columba_import" NOLOGIN' in script
    assert 'CREATE ROLE "columba_build" LOGIN CREATEDB' in script
    assert "REVOKE CONNECT ON DATABASE %I FROM PUBLIC" in script
    assert "datname <> 'postgres'" in script
    password_file = cfg.secrets_dir / "columba-build.password"
    assert stat.S_IMODE(password_file.stat().st_mode) == 0o600
    password = password_file.read_text().strip()
    assert f"PASSWORD '{password}'" in script
    assert password not in fake.argv_text()


def test_create_review_db_clones_the_template_for_a_new_role(cfg):
    fake = FakeDocker()
    pg = Postgres(cfg, run=fake)

    db = pg.create_review_db("site#456@abc")

    name = clone_name("site#456@abc")
    assert re.fullmatch(r"cr_[0-9a-f]{16}", name)
    assert (db.dbname, db.user, db.host, db.port) == (name, name, "columba-pg", 5432)
    assert db.password not in repr(db)
    script = fake.scripts[-1]
    statements = [s.strip() for s in script.split(";") if s.strip()]
    assert statements == [
        f"CREATE ROLE \"{name}\" LOGIN PASSWORD '{db.password}'",
        f'CREATE DATABASE "{name}" TEMPLATE "columba_template" OWNER "{name}"'
        " STRATEGY FILE_COPY\n  ALLOW_CONNECTIONS false",
        f'REVOKE CONNECT ON DATABASE "{name}" FROM PUBLIC',
        f'GRANT CONNECT ON DATABASE "{name}" TO "{name}"',
        f'ALTER DATABASE "{name}" ALLOW_CONNECTIONS true',
    ]
    assert db.password not in fake.argv_text()


def test_a_failed_clone_is_cleaned_up_and_the_error_holds_no_password(cfg):
    def answer(argv, stdin):
        if "CREATE ROLE" in stdin and "LOGIN PASSWORD" in stdin:
            return 3, "", f"ERROR:  3D000\nLINE 1: {stdin}"
        return None

    fake = FakeDocker(answer)
    pg = Postgres(cfg, run=fake)

    with pytest.raises(PgError) as error:
        pg.create_review_db("r1")

    assert "PASSWORD" not in str(error.value)
    assert str(error.value).endswith("(SQLSTATE 3D000)")
    assert "DROP ROLE IF EXISTS" in fake.scripts[-1]


def test_drop_review_db_ends_sessions_and_drops_both(cfg):
    fake = FakeDocker()
    pg = Postgres(cfg, run=fake)

    pg.drop_review_db("r1")

    name = clone_name("r1")
    script = fake.scripts[-1]
    assert "pg_terminate_backend" in script
    assert f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)' in script
    assert f'DROP ROLE IF EXISTS "{name}"' in script
    with pytest.raises(PgError):
        pg.drop_clone("columba_template")


def test_orphans_are_clones_whose_review_is_not_running(cfg):
    running, gone = clone_name("running"), clone_name("gone")
    listed = rows((running,), (gone,), ("cr_not_a_clone",))
    pg = Postgres(cfg, run=FakeDocker(lambda argv, stdin: (0, listed, "")))

    assert pg.orphan_review_dbs({"running"}) == [gone]


# -- status -------------------------------------------------------------------


def _approved(state, *, created_at, dataset="anonymized", name="columba_template"):
    state.db.execute(
        "INSERT INTO templates (name, dataset, source, state, check_json,"
        " created_at, approved_at)"
        """ VALUES (?, ?, 'x.dump', 'approved', '{"oid": 42}', ?, ?)""",
        (name, dataset, created_at, NOW.isoformat()),
    )
    state.db.commit()


def test_status_without_an_approved_row_is_template_missing(cfg, state):
    status = template_status(state, cfg, NOW, pg=Postgres(cfg, run=FakeDocker()))

    assert (status.usable, status.reason, status.dataset) == (
        False,
        "template_missing",
        None,
    )


@pytest.mark.parametrize(
    ("age", "live_oid", "usable", "reason"),
    [
        (3, 42, True, None),
        (28, 42, True, None),
        (29, 42, False, "template_too_old"),
        (3, None, False, "template_missing"),
        # swapped in by an import whose row was never written
        (3, 43, False, "template_missing"),
    ],
)
def test_status_age_counts_from_the_source_time(
    cfg, state, age, live_oid, usable, reason
):
    _approved(state, created_at=(NOW - timedelta(days=age)).isoformat())
    answer = rows((live_oid,)) if live_oid else ""
    pg = Postgres(cfg, run=FakeDocker(lambda argv, stdin: (0, answer, "")))

    status = template_status(state, cfg, NOW, pg=pg)

    assert (status.usable, status.reason) == (usable, reason)
    assert status.age_days == pytest.approx(age)
    assert status.dataset == "anonymized"
    assert status.approved_at == NOW.isoformat()
    assert status.oid == 42  # the approved row's, read with its label and age


def test_status_when_the_server_is_down_is_template_missing(cfg, state):
    _approved(state, created_at=NOW.isoformat(), dataset="fixture")
    pg = Postgres(cfg, run=FakeDocker(lambda argv, stdin: (1, "", "no container")))

    status = template_status(state, cfg, NOW, pg=pg)

    assert (status.reason, status.dataset) == ("template_missing", "fixture")


# -- the check ----------------------------------------------------------------


def test_check_reports_counts_absent_tables_and_missing_columns(cfg):
    def answer(argv, stdin):
        if "pg_attribute" in stdin:
            return (
                0,
                rows(
                    ("ir_config_parameter", "key"),
                    ("ir_config_parameter", "value"),
                    ("account_move", "id"),  # access_token was dropped
                    ("ir_module_module", "name"),
                    ("ir_module_module", "state"),
                    ("ir_module_module", "latest_version"),
                ),
                "",
            )
        if stdin.startswith("SELECT\n"):
            return 0, rows((0, 1, 1)), ""
        return None

    fake = FakeDocker(answer)
    passed, report = template.check(
        Postgres(cfg, run=fake),
        "cand",
        (
            template.CHECKS[0],
            template.CHECKS[1],
            template.CHECKS[2],
            template._access_token("account_move"),
            template.SANITY,
        ),
        matviews=False,
    )

    assert not passed
    assert report == {
        "ir_config_parameter:my_compassion.fcm_service_account": 0,
        "ir_config_parameter:sbc_switzerland.nas_ssh_key": 1,
        "mycompassion_device_token": "absent",
        "account_move.access_token": "column_missing",
        "ir_module_module:base_18_installed": 1,
    }
    count_sql = fake.scripts[-1]
    assert "count(*)" in count_sql and "SELECT value" not in count_sql


def test_an_absent_sanity_table_refuses(cfg):
    pg = Postgres(cfg, run=FakeDocker())

    passed, report = template.check(pg, "fix", (template.SANITY,), matviews=False)

    assert not passed
    assert report == {"ir_module_module:base_18_installed": "absent"}


def test_the_check_list_is_one_structure_of_counts():
    keys = [item.key for item in template.CHECKS]
    assert len(keys) == len(set(keys)) == 11
    assert all(item.expect == 0 for item in template.CHECKS)
    assert template.SANITY.expect == 1
    tables = {item.table for item in template.CHECKS}
    assert "survey_user_input" not in tables


# -- import -------------------------------------------------------------------


def _dump(cfg, *, provenance: dict | None) -> Path:
    folder = cfg.state_dir / "pg-import"
    folder.mkdir(parents=True, exist_ok=True)
    dump = folder / "anon.dump"
    dump.write_bytes(b"PGDMP fake")
    if provenance is not None:
        (folder / "anon.dump.json").write_text(json.dumps(provenance))
    return dump


GOOD = {
    "created_at": "2026-11-22T03:00:00+00:00",
    "anonymizer": "abc",
    "audit": "passed",
}


@pytest.mark.parametrize(
    ("provenance", "error"),
    [
        (None, "provenance_missing"),
        ({**GOOD, "audit": "failed"}, "audit_not_passed"),
        ({**GOOD, "created_at": "yesterday"}, "provenance_invalid"),
        ({**GOOD, "created_at": "2026-11-22T03:00:00"}, "provenance_invalid"),
    ],
)
def test_import_refuses_before_restoring_without_a_passed_audit(
    cfg, state, provenance, error
):
    fake = FakeDocker()
    dump = _dump(cfg, provenance=provenance)

    outcome = template.import_dump(
        cfg, state, dump, pg=Postgres(cfg, run=fake), now=NOW
    )

    assert not outcome.approved
    assert outcome.report == {"error": error}
    assert fake.calls == []
    row = current_template(state, "columba_template")
    assert row is None
    (refused,) = state.db.execute("SELECT * FROM templates").fetchall()
    assert refused["state"] == "refused"


def test_import_refuses_a_dump_outside_the_import_dir(cfg, state, tmp_path):
    elsewhere = tmp_path / "x.dump"
    elsewhere.write_bytes(b"x")

    with pytest.raises(template.TemplateError):
        template.import_dump(cfg, state, elsewhere, pg=Postgres(cfg, run=FakeDocker()))


def test_a_failed_restore_drops_the_candidate_and_keeps_the_template(cfg, state):
    def answer(argv, stdin):
        if "pg_restore" in argv and "-l" in argv:
            return 0, "3; 3079 1 EXTENSION - pg_trgm \n", ""
        if "pg_restore" in argv:
            return 1, "", "pg_restore: error: COPY failed: line 1: secret-value"
        if "CREATE DATABASE" in stdin:
            return 0, rows((7,)), ""
        return None

    fake = FakeDocker(answer)
    dump = _dump(cfg, provenance=GOOD)

    outcome = template.import_dump(
        cfg, state, dump, pg=Postgres(cfg, run=fake), now=NOW
    )

    assert not outcome.approved
    assert outcome.report == {"oid": 7, "error": "restore the dump failed"}
    restore = next(
        argv for argv, _ in fake.calls if "pg_restore" in argv and "-L" in argv
    )
    assert restore[4:] == [
        "pg_restore",
        "-U",
        "columba",
        "--no-owner",
        "--no-acl",
        "--role=columba_import",
        "-j",
        "4",
        "-L",
        "/tmp/columba_template_cand_202611251200.toc",
        "-d",
        "columba_template_cand_202611251200",
        "/import/anon.dump",
    ]
    create = next(s for s in fake.scripts if "CREATE DATABASE" in s)
    cand = '"columba_template_cand_202611251200"'
    assert [line for line in create.splitlines() if line and "SELECT" not in line] == [
        f'CREATE DATABASE {cand} OWNER "columba_import" TEMPLATE template0',
        "  ENCODING 'UTF8' ALLOW_CONNECTIONS false;",
        f"REVOKE CONNECT ON DATABASE {cand} FROM PUBLIC;",
        f"ALTER DATABASE {cand} ALLOW_CONNECTIONS true;",
    ]
    assert (
        'DROP DATABASE IF EXISTS "columba_template_cand_202611251200"'
        in (fake.scripts[-1])
    )
    (row,) = state.db.execute("SELECT * FROM templates").fetchall()
    assert row["state"] == "refused"
    assert row["created_at"] == GOOD["created_at"]
    assert len(row["source_sha256"]) == 64
    assert "secret-value" not in row["check_json"]


def test_template_names_leave_room_for_the_candidate_suffix(cfg, state):
    dump = _dump(cfg, provenance=GOOD)
    for bad in ("a" * 41, "x_prev", "Bad"):
        with pytest.raises(template.TemplateError):
            template.import_dump(
                cfg, state, dump, name=bad, pg=Postgres(cfg, run=FakeDocker())
            )


# -- command line -------------------------------------------------------------


def test_cli_status_shows_name_dataset_age_and_counts(cfg, state, monkeypatch, capsys):
    _approved(state, created_at=(datetime.now(UTC) - timedelta(days=2)).isoformat())
    state.db.execute(
        "UPDATE templates SET check_json = ?",
        (json.dumps({"oid": 42, "check": {"mycompassion_device_token": 0}}),),
    )
    state.db.commit()
    monkeypatch.setattr(config, "load", lambda path: cfg)
    monkeypatch.setattr(Postgres, "database_oid", lambda self, name: 42)

    assert cli.main(["template", "status"]) == 0

    out = capsys.readouterr().out
    assert "columba_template" in out
    assert "anonymized" in out
    assert "2.0 days" in out
    assert '"mycompassion_device_token": 0' in out


@pytest.mark.parametrize(
    ("argv", "approved", "expected"),
    [
        (["import", "var/pg-import/a.dump"], True, "promoted as columba_template"),
        (["import", "a.dump", "--name", "other"], False, "Refused"),
        (["promote", "fix", "--as", "tpl", "--dataset", "fixture"], True, "as tpl"),
    ],
)
def test_cli_import_and_promote_report_counts_and_exit_code(
    cfg, monkeypatch, capsys, argv, approved, expected
):
    outcome = template.Outcome(approved, {"check": {"x": 0}}, {})
    seen = {}

    def fake(cfg, state, source, *, name):
        seen["name"] = name
        return outcome

    monkeypatch.setattr(config, "load", lambda path: cfg)
    monkeypatch.setattr(template, "import_dump", fake)
    monkeypatch.setattr(template, "promote_fixture", fake)

    assert cli.main(["template", *argv]) == (0 if approved else 1)

    out = capsys.readouterr().out
    assert expected in out and '"x": 0' in out


def test_check_setup_reports_the_server_and_the_template(cfg, state, monkeypatch):
    cfg.secrets_dir.mkdir()
    cfg.postgres_password_path.write_text("x")
    cfg.postgres_password_path.chmod(0o600)
    _approved(state, created_at=(datetime.now(UTC) - timedelta(days=1)).isoformat())
    monkeypatch.setattr(Postgres, "reachable", lambda self: True)
    monkeypatch.setattr(Postgres, "database_oid", lambda self, name: 42)

    lines = cli._check_postgres(cfg)

    assert lines == [
        (True, "columba-pg.password present"),
        (True, "columba-pg reachable"),
        (True, "template columba_template: anonymized, 1.0 days old"),
    ]
    monkeypatch.setattr(Postgres, "reachable", lambda self: False)
    assert cli._check_postgres(cfg)[-1] == (False, "columba-pg not reachable")


@pytest.mark.parametrize("owner", ["cr_0123456789abcdef", "columba", "columba_import"])
def test_promote_refuses_a_database_the_build_role_does_not_own(cfg, state, owner):
    def answer(argv, stdin):
        if "pg_get_userbyid(datdba)" in stdin:
            return 0, rows((5, owner)), ""
        return None

    fake = FakeDocker(answer)

    with pytest.raises(template.TemplateError, match="not owned by columba_build"):
        template.promote_fixture(
            cfg, state, "somedb", name="tpl", pg=Postgres(cfg, run=fake)
        )

    assert not any("REASSIGN" in s or "wire" in s for s in fake.scripts)
    assert state.db.execute("SELECT count(*) FROM templates").fetchone()[0] == 0


def test_every_script_holds_the_server_lock(cfg):
    fake = FakeDocker()  # asserts the lock wraps each psql script
    pg = Postgres(cfg, run=fake)

    pg.create_review_db("r1")
    pg.drop_review_db("r1")
    template.promote(pg, "cand", "tpl", "columba_import")

    assert len(fake.calls) >= 6
    assert "pg_advisory_lock" in LOCK and "pg_advisory_unlock" in UNLOCK


def test_the_restore_list_leaves_out_only_the_skipped_extensions():
    from columba.controller.template import restore_list

    toc = (
        ";\n; Archive created at 2026-11-25\n"
        "4; 3079 10770258 EXTENSION - pg_stat_statements \n"
        "25648; 0 0 COMMENT - EXTENSION pg_stat_statements \n"
        "3; 3079 10770295 EXTENSION - pg_trgm \n"
        "25649; 0 0 COMMENT - EXTENSION pg_trgm \n"
        "300; 1259 20000 TABLE public pg_stat_statements_report noe\n"
        "301; 1259 20001 TABLE public res_partner noe\n"
    )
    kept = restore_list(toc)
    assert "pg_stat_statements \n" not in kept
    assert "EXTENSION - pg_trgm" in kept and "COMMENT - EXTENSION pg_trgm" in kept
    assert "pg_stat_statements_report" in kept and "res_partner" in kept
    assert kept.startswith(";\n; Archive created")
