"""Story 7.2 end to end (`pytest -m e2e`): one role and two databases on
`columba-pg`, from a small fixture template made here.

Every database and role is named t72_<run>_*, <run> random per test run,
and dropped at the end. No other database is touched."""

from __future__ import annotations

import secrets
import subprocess

import pytest

from columba import config
from columba.controller.pg import Postgres, clone_name
from tests.conftest import BASE_CONFIG

pytestmark = pytest.mark.e2e

CONTAINER = "columba-pg"
RUN = f"t72_{secrets.token_hex(3)}"
LIKE_RUN = RUN.replace("_", r"\_") + r"\_%"
TPL = f"{RUN}_tpl"


def _server_up() -> bool:
    try:
        done = subprocess.run(
            ["docker", "exec", CONTAINER, "pg_isready", "-U", "columba"],
            capture_output=True,
            timeout=10,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    return done.returncode == 0


class T72Postgres(Postgres):
    clone_prefix = f"{RUN}_cr_"
    scratch_prefix = f"{RUN}_cs_"
    import_role = f"{RUN}_import"
    build_role = f"{RUN}_build"


@pytest.fixture(scope="module")
def pg(tmp_path_factory):
    if not _server_up():
        pytest.skip("columba-pg is not running")
    cfg = config.parse(
        {**BASE_CONFIG, "e2e": {"template": TPL}},
        secrets_dir=str(tmp_path_factory.mktemp("secrets")),
    )
    pg = T72Postgres(cfg)
    _cleanup(pg)
    yield pg
    _cleanup(pg)


def _cleanup(pg: Postgres) -> None:
    for (db,) in pg.psql(
        f"SELECT datname FROM pg_database WHERE datname LIKE '{LIKE_RUN}';"
    ):
        pg.drop_database(db)
    for (role,) in pg.psql(
        f"SELECT rolname FROM pg_roles WHERE rolname LIKE '{LIKE_RUN}';"
    ):
        pg.psql(f'DROP OWNED BY "{role}"; DROP ROLE "{role}";', what="drop role")


def _as_role(user: str, password: str, db: str, sql: str = "SELECT 1"):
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
            user,
            db,
            sql,
        ],
        input=password + "\n",
        capture_output=True,
        text=True,
    )


def test_one_role_two_databases_and_what_the_role_cannot_do(pg):
    pg.ensure_server()
    pg.psql(f'CREATE DATABASE "{TPL}";')
    # as template.promote() leaves a template: its objects owned by the
    # database's owner, whoever it is
    pg.psql(
        "CREATE TABLE res_partner (id serial PRIMARY KEY, name text);"
        " ALTER TABLE res_partner OWNER TO pg_database_owner;",
        db=TPL,
    )
    pg.psql(f'REVOKE CONNECT ON DATABASE "{TPL}" FROM PUBLIC;')
    oid = pg.database_oid(TPL)

    dbs = pg.create_review_dbs("t72-review", 1, template_oid=oid)

    assert dbs.role == dbs.anon == clone_name("t72-review", f"{RUN}_cr_")
    assert dbs.scratch == clone_name("t72-review", f"{RUN}_cs_")
    flags = pg.psql(
        "SELECT rolsuper, rolcreatedb, rolcreaterole FROM pg_roles"
        f" WHERE rolname = '{dbs.role}';"
    )
    assert flags == [["f", "f", "f"]]
    owners = pg.psql(
        "SELECT datname, pg_get_userbyid(datdba),"
        " has_database_privilege('public', oid, 'CONNECT') FROM pg_database"
        f" WHERE datname IN ('{dbs.anon}', '{dbs.scratch}') ORDER BY 1;"
    )
    assert owners == [[dbs.anon, dbs.role, "f"], [dbs.scratch, dbs.role, "f"]]
    # the role works on its databases...
    ok = _as_role(
        dbs.role,
        dbs.password,
        dbs.anon,
        "INSERT INTO res_partner (name)"
        " VALUES ('x'); SELECT count(*) FROM res_partner;",
    )
    assert ok.returncode == 0, ok.stderr
    # ...cannot create a database or reach the template
    denied = _as_role(dbs.role, dbs.password, "postgres", f'CREATE DATABASE "{RUN}_x"')
    assert denied.returncode != 0
    assert _as_role(dbs.role, dbs.password, TPL).returncode != 0
    # scratch has both extensions, and DROP OWNED BY the role keeps them
    extensions = "SELECT extname FROM pg_extension ORDER BY 1;"
    assert ["pg_trgm"] in pg.psql(extensions, db=dbs.scratch)
    assert ["unaccent"] in pg.psql(extensions, db=dbs.scratch)
    reset = _as_role(
        dbs.role,
        dbs.password,
        dbs.scratch,
        f'CREATE TABLE t (id int); DROP OWNED BY "{dbs.role}";',
    )
    assert reset.returncode == 0, reset.stderr
    found = {row[0] for row in pg.psql(extensions, db=dbs.scratch)}
    assert {"pg_trgm", "unaccent"} <= found
    assert pg.psql("SELECT to_regclass('public.t') IS NULL;", db=dbs.scratch) == [["t"]]

    # a second attempt makes the same names after dropping the first's
    again = pg.create_review_dbs("t72-review", 2, template_oid=oid)
    assert (again.role, again.scratch) == (dbs.role, dbs.scratch)
    assert again.password != dbs.password

    assert pg.orphan_review_dbs(set()) == sorted({dbs.role, dbs.scratch})
    pg.drop_review_dbs("t72-review")
    pg.drop_review_dbs("t72-review")
    assert pg.orphan_review_dbs(set()) == []


def test_without_a_template_only_scratch(pg):
    dbs = pg.create_review_dbs("t72-no-template", 1)
    assert dbs.anon is None
    assert not pg.database_exists(dbs.role) and pg.database_exists(dbs.scratch)
    pg.drop_review_dbs("t72-no-template")
    assert not pg.database_exists(dbs.scratch)
