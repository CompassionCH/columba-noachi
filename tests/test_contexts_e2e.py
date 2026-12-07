"""Story 5.5 end to end (`pytest -m e2e -s tests/test_contexts_e2e.py`): the
runner's company-contexts step on a real Odoo fixture database.

A fixture with `base` gets two companies, of countries CH and PL; the
runner's `setup_contexts` runs its script through `odoo-bin shell` in the
review image (the way `columba odoo-run` runs Odoo), creates `columba_ch`
and `columba_pl` and allows the admin both companies. On a second fixture
with a Swiss company and no Polish one, the `pl_only` runs are blocked.

Needs `columba-pg`, a synced stack and a review image with the Odoo layer
(COLUMBA_TEST_IMAGE, default `columba-review:dev`). Every database and role
is named `t55_*` and dropped at the end. No model call, no GitHub.
"""

from __future__ import annotations

import dataclasses
import os
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from columba import config
from columba.controller import odoo_run
from columba.controller.pg import Postgres
from columba.runner import browser, e2e
from tests.test_handover_e2e import _ok

pytestmark = pytest.mark.e2e

IMAGE = os.environ.get("COLUMBA_TEST_IMAGE", "columba-review:dev")
CONFIG = os.environ.get("COLUMBA_TEST_CONFIG", "config/columba.yaml")
PG = "columba-pg"
TWO, SWISS = "t55_two", "t55_ch"

SWISS_COMPANY = """\
env["res.company"].create({"name": "Test CH", "country_id": env.ref("base.ch").id})
"""
POLISH_COMPANY = """\
env["res.company"].create({"name": "Test PL", "country_id": env.ref("base.pl").id})
"""
COMMIT = "env.cr.commit()\n"


class T55Postgres(Postgres):
    clone_prefix = "t55_cr_"
    scratch_prefix = "t55_cs_"
    import_role = "t55_import"
    build_role = "t55_build"


def _cleanup(pg: Postgres) -> None:
    for (db,) in pg.psql(
        r"SELECT datname FROM pg_database WHERE datname LIKE 't55\_%';",
        what="t55 databases",
    ):
        pg.drop_database(db)
    for (role,) in pg.psql(
        r"SELECT rolname FROM pg_roles WHERE rolname LIKE 't55\_%';",
        what="t55 roles",
    ):
        pg.psql(f'DROP OWNED BY "{role}"; DROP ROLE "{role}";', what="drop role")


@pytest.fixture(scope="module")
def cfg(tmp_path_factory):
    base = config.load(CONFIG)
    stack = Path(base.e2e.stack_dir).resolve()
    if not _ok("docker", "exec", PG, "pg_isready", "-q"):
        pytest.skip("columba-pg is not running")
    if not (stack / "odoo" / "odoo-bin").is_file():
        pytest.skip("no stack: run columba stack sync")
    has_odoo = ("--entrypoint", "test", IMAGE, "-x", "/opt/odoo/bin/python")
    if not _ok("docker", "run", "--rm", "--network", "none", *has_odoo):
        pytest.skip(f"{IMAGE} has no Odoo layer: build it from this branch")
    return dataclasses.replace(
        base,
        review=dataclasses.replace(base.review, image=IMAGE),
        e2e=dataclasses.replace(base.e2e, enabled=True, stack_dir=stack),
        secrets_dir=tmp_path_factory.mktemp("secrets"),
        state_dir=tmp_path_factory.mktemp("var"),
    )


@pytest.fixture(scope="module")
def pg(cfg):
    pg = T55Postgres(cfg)
    _cleanup(pg)
    yield pg
    _cleanup(pg)


def shell(
    cfg, pg, monkeypatch, db: str, script: str, env: dict[str, str]
) -> tuple[int, str]:
    """`odoo-bin shell` on the fixture in the review image, `script` on its
    stdin; `env` reaches the container by name only (`-e NAME`), never in
    argv. Returns the exit code and the output."""
    # `odoo` puts `-c` before its arguments; the subcommand must come first.
    monkeypatch.setattr(
        odoo_run,
        "_ONCE",
        '/opt/odoo/bin/python /stack/odoo/odoo-bin shell -c /tmp/odoo.conf "$@"'
        " --no-http\n",
    )
    output: list[str] = []

    def run_cmd(cmd, **kw):
        if cmd[:2] != ["docker", "run"]:
            return subprocess.run(cmd, **kw)
        names = [arg for name in env for arg in ("-e", name)]
        done = subprocess.run(
            [*cmd[:2], "-i", *names, *cmd[2:]],
            input=script,
            text=True,
            capture_output=True,
            env={**os.environ, **env},
        )
        output.append(done.stdout + done.stderr)
        return done

    request = odoo_run.Request(db=db)
    code = odoo_run.run(cfg, request, role=pg.build_role, run_cmd=run_cmd, out=print)
    return code, "".join(output)


def _fixture(cfg, pg, monkeypatch, db: str, companies: str) -> str:
    pg.ensure_server()
    lines: list[str] = []
    request = odoo_run.Request(db=db, create=True, init="base")
    code = odoo_run.run(cfg, request, role=pg.build_role, out=lines.append)
    assert code == 0, lines[-20:]
    code, out = shell(cfg, pg, monkeypatch, db, companies + COMMIT, {})
    assert code == 0, out[-2000:]
    return db


@pytest.fixture(scope="module")
def two_companies(cfg, pg):
    """Its own database: a Swiss and a Polish company."""
    with pytest.MonkeyPatch.context() as monkeypatch:  # undone before the tests
        return _fixture(cfg, pg, monkeypatch, TWO, SWISS_COMPANY + POLISH_COMPANY)


@pytest.fixture(scope="module")
def swiss_only(cfg, pg):
    """Its own database: a Swiss company and no Polish one."""
    with pytest.MonkeyPatch.context() as monkeypatch:  # undone before the tests
        return _fixture(cfg, pg, monkeypatch, SWISS, SWISS_COMPANY)


class DockerPhaseB(e2e.PhaseB):
    """A PhaseB whose `odoo-bin shell` runs in the review image on the
    fixture: the rest of the step is the runner's own code."""

    def run(self, args, log, timeout, env=None, stdin=None):
        names = {
            k: v for k, v in (env or {}).items() if k in e2e.PASSWORD_ENVS.values()
        }
        assert args[2] == "shell" and stdin is not None
        assert not any(v in " ".join(args) for v in names.values())
        code, out = shell(
            self.cfg, self.pg, self.monkeypatch, self.db_name, stdin.decode(), names
        )
        log.write_text(out)
        return code


def phase_b(cfg, pg, monkeypatch, tmp_path, db: str) -> DockerPhaseB:
    review = tmp_path / "review"
    for sub in ("out", "evidence", "handover"):
        (review / sub).mkdir(parents=True, exist_ok=True)
    plan = {
        "schema_version": 2,
        "head_sha": "0" * 40,
        "tours": [],
        "browser": [
            {
                "id": "B1",
                "title": "x",
                "start_path": "/",
                "steps": ["open it"],
                "why": "x",
                "contexts": ["ch_only", "pl_only", "both_pl"],
            }
        ],
        "not_tested": [],
    }
    expected = {
        "schema_version": 2,
        "upgrade": [],
        "install": [],
        "tours": {},
        "contexts": {"B1": {"runs": ["ch_only", "pl_only", "both_pl"], "dropped": {}}},
    }
    ctx = DockerPhaseB(
        job=SimpleNamespace(head_sha="0" * 40, dataset="fixture"),
        paths=SimpleNamespace(review=review, out=review / "out"),
        plan=plan,
        expected=expected,
        odoo_conf=review / "handover" / "odoo.conf",
        db_name=db,
        http_port=cfg.e2e.http_port,
        deadline=datetime.now(UTC) + timedelta(hours=1),
    )
    ctx.cfg, ctx.pg, ctx.monkeypatch = cfg, pg, monkeypatch
    return ctx


def test_the_contexts_step_creates_the_users_and_allows_the_admin_both(
    cfg, pg, two_companies, monkeypatch, tmp_path
):
    ctx = phase_b(cfg, pg, monkeypatch, tmp_path, two_companies)
    results = e2e.Results(ctx)
    e2e.setup_contexts(ctx, results)
    assert results.setup["contexts"] == {
        "ch_only": "ok",
        "pl_only": "ok",
        "both_pl": "ok",
    }, (ctx.paths.review / "evidence" / "contexts.log").read_text()[-2000:]
    ch, pl = ctx.contexts.companies["CH"], ctx.contexts.companies["PL"]
    rows = pg.psql(
        "SELECT u.login, u.company_id,"
        " string_agg(r.cid::text, ',' ORDER BY r.cid)"
        " FROM res_users u JOIN res_company_users_rel r ON r.user_id = u.id"
        " WHERE u.login IN ('columba_ch', 'columba_pl') OR u.id = 2"
        " GROUP BY u.login, u.company_id ORDER BY u.login;",
        db=two_companies,
        what="t55 users",
    )
    users = {login: (int(company), cids) for login, company, cids in rows}
    assert users["columba_ch"] == (ch, str(ch))
    assert users["columba_pl"] == (pl, str(pl))
    assert {ch, pl} <= {int(c) for c in users["admin"][1].split(",")}
    # Not in the users' table in clear: Odoo hashed the passwords.
    for login, password in ctx.contexts.passwords.items():
        (stored,) = pg.psql(
            f"SELECT password FROM res_users WHERE login = '{login}';", db=two_companies
        )[0]
        assert stored.startswith("$pbkdf2") and password not in stored


def test_a_missing_pl_company_blocks_the_pl_only_runs(
    cfg, pg, swiss_only, monkeypatch, tmp_path
):
    ctx = phase_b(cfg, pg, monkeypatch, tmp_path, swiss_only)
    results = e2e.Results(ctx)
    e2e.setup_contexts(ctx, results)
    assert results.setup["contexts"] == {
        "ch_only": "ok",
        "pl_only": "company_not_found",
        "both_pl": "company_not_found",
    }
    cases = browser.Cases(ctx)
    cases.block_not_ready()
    assert cases.unrecorded() == ["B1@ch_only"]
    assert {c["id"]: c["outcome"] for c in cases.results()} == {
        "B1@pl_only": "blocked",
        "B1@both_pl": "blocked",
    }
