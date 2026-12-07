"""Story 2.8 end to end (`pytest -m e2e -s`): a PR branch behind its base,
where the base adds a field that a view of a module the catch-up upgrades
uses (compassion-website#456's footer). Phase B tests the PR merged into the
base: the server starts and the browser phase runs. Then the same review
with the head alone, as before this story: every page answers a server
error and the wait stops early with `server_error`.

The PR repo is the stack's checkout plus a small module, `b28_footer`:
production (the template, built with odoo-run on that tree) has it at
18.0.1.0.0; the base branch adds `website.b28_footer_name` and a view of
`website.layout` that shows it (18.0.1.0.1); the PR, branched before that,
changes `website_crm_request` only. Needs `columba-pg`, a synced stack and
a review image built from this branch (COLUMBA_TEST_IMAGE, default
`columba-review:dev`). Every database and role is named b28_<run>_*,
dropped at the end.
"""

from __future__ import annotations

import dataclasses
import json
import os
import secrets
import shutil
from datetime import datetime
from pathlib import Path

import pytest

from columba import config
from columba.controller import e2e as e2e_results
from columba.controller import launcher, odoo_run, template
from columba.controller.pg import Postgres, clone_name
from columba.controller.render import e2e_section
from columba.controller.state import State
from tests import test_catch_up_e2e as t27
from tests import test_handover_e2e as t23

pytestmark = pytest.mark.e2e

IMAGE = os.environ.get("COLUMBA_TEST_IMAGE", "columba-review:dev")
PG = "columba-pg"
RUN = f"b28_{secrets.token_hex(3)}"
LIKE_RUN = RUN.replace("_", r"\_") + r"\_%"
FIX, TPL = f"{RUN}_fix", f"{RUN}_tpl"
MODULE, REPO = t23.MODULE, t23.REPO
FOOTER = "b28_footer"
PLAN = {
    "tours": [],
    "browser": [
        {
            "id": "B1",
            "title": "The contact page still opens",
            "start_path": "/contactus",
            "steps": ["open the contact page"],
            "why": "The PR changes the module behind it.",
        }
    ],
}

MANIFEST = """{{
    "name": "b28 footer",
    "version": "{version}",
    "license": "AGPL-3",
    "depends": ["website"],
    "data": {data},
    "installable": True,
}}
"""
MODEL_PROD = """from odoo import models


class Website(models.Model):
    _inherit = "website"
"""
MODEL_BASE = """from odoo import fields, models


class Website(models.Model):
    _inherit = "website"

    b28_footer_name = fields.Char(default="b28 footer")
"""
VIEW = """<odoo>
    <template id="b28_footer" inherit_id="website.layout" name="b28 footer">
        <xpath expr="//main" position="inside">
            <span class="b28_footer" t-out="website.b28_footer_name"/>
        </xpath>
    </template>
</odoo>
"""


class B28Postgres(Postgres):
    clone_prefix = f"{RUN}_cr_"
    scratch_prefix = f"{RUN}_cs_"
    import_role = f"{RUN}_import"
    build_role = f"{RUN}_build"


def _cleanup(pg: Postgres) -> None:
    for (db,) in pg.psql(
        f"SELECT datname FROM pg_database WHERE datname LIKE '{LIKE_RUN}';"
    ):
        pg.drop_database(db)
    for (role,) in pg.psql(
        f"SELECT rolname FROM pg_roles WHERE rolname LIKE '{LIKE_RUN}';"
    ):
        pg.psql(f'DROP OWNED BY "{role}"; DROP ROLE "{role}";')


@pytest.fixture(scope="module")
def cfg(tmp_path_factory):
    base = config.load("config/columba.yaml")
    stack = Path(base.e2e.stack_dir).resolve()
    if not t23._ok("docker", "exec", PG, "pg_isready", "-q"):
        pytest.skip("columba-pg is not running")
    if not (stack / "odoo" / "odoo-bin").is_file():
        pytest.skip("no stack: run columba stack sync")
    has_odoo = ("--entrypoint", "test", IMAGE, "-x", "/opt/odoo/bin/python")
    if not t23._ok("docker", "run", "--rm", "--network", "none", *has_odoo):
        pytest.skip(f"{IMAGE} has no Odoo layer: build it from this branch")
    return dataclasses.replace(
        base,
        review=dataclasses.replace(base.review, image=IMAGE),
        e2e=dataclasses.replace(base.e2e, enabled=True, template=TPL, stack_dir=stack),
        secrets_dir=tmp_path_factory.mktemp("secrets"),
        state_dir=tmp_path_factory.mktemp("var"),
    )


@pytest.fixture(scope="module")
def pg(cfg):
    pg = B28Postgres(cfg)
    _cleanup(pg)
    yield pg
    _cleanup(pg)


@pytest.fixture(scope="module")
def state(cfg):
    s = State(cfg.db_path)
    yield s
    s.db.close()


def _footer(work: Path, *, version: str, model: str, view: bool) -> None:
    module = work / FOOTER
    (module / "models").mkdir(parents=True, exist_ok=True)
    data = '["views/footer.xml"]' if view else "[]"
    (module / "__manifest__.py").write_text(MANIFEST.format(version=version, data=data))
    (module / "__init__.py").write_text("from . import models\n")
    (module / "models" / "__init__.py").write_text("from . import website\n")
    (module / "models" / "website.py").write_text(model)
    if view:
        (module / "views").mkdir(exist_ok=True)
        (module / "views" / "footer.xml").write_text(VIEW)


@pytest.fixture(scope="module")
def remote(cfg, tmp_path_factory):
    """The PR repo: production's tree, the base two steps on, the PR behind."""
    source = t23._module_dir(cfg.e2e.stack_dir).parent
    root = tmp_path_factory.mktemp("remote")
    work, bare, prod = root / "work", root / f"{REPO}.git", root / "prod"
    shutil.copytree(source, work, ignore=shutil.ignore_patterns(".git"))
    git = t23.git
    git("init", "-q", "-b", "18.0", cwd=work)
    _footer(work, version="18.0.1.0.0", model=MODEL_PROD, view=False)
    git("add", "-A", cwd=work)
    git("commit", "-q", "-m", "production", cwd=work)
    fork = git("rev-parse", "HEAD", cwd=work)
    shutil.copytree(work, prod, ignore=shutil.ignore_patterns(".git"))
    for path in (prod, *prod.rglob("*")):
        path.chmod(0o755 if path.is_dir() else 0o644)
    # The base: a new field and a view of the layout that uses it.
    _footer(work, version="18.0.1.0.1", model=MODEL_BASE, view=True)
    git("add", "-A", cwd=work)
    git("commit", "-q", "-m", "footer name", cwd=work)
    base_sha = git("rev-parse", "HEAD", cwd=work)
    # The PR, branched before it: changes another module only.
    git("checkout", "-q", "-b", "pr", fork, cwd=work)
    manifest = work / MODULE / "__manifest__.py"
    text = manifest.read_text()
    manifest.write_text(text + "# Changed by the PR.\n")
    git("commit", "-q", "-am", "change", cwd=work)
    head_sha = git("rev-parse", "HEAD", cwd=work)
    git("init", "-q", "--bare", str(bare), cwd=root)
    git("push", "-q", str(bare), "18.0:refs/heads/18.0", cwd=work)
    git("push", "-q", str(bare), "pr:refs/pull/7/head", cwd=work)
    return str(bare), base_sha, head_sha, prod


@pytest.fixture(scope="module")
def production(cfg, pg, state, remote):
    """The template: production's tree installed (b28_footer 18.0.1.0.0)."""
    prod = remote[3]
    pg.ensure_server()
    lines: list[str] = []
    request = odoo_run.Request(
        db=FIX, create=True, init=f"{MODULE},{FOOTER}", pr_head=prod
    )
    code = odoo_run.run(cfg, request, role=pg.build_role, out=lines.append)
    assert code == 0, lines[-20:]
    outcome = template.promote_fixture(cfg, state, FIX, name=TPL, pg=pg)
    assert outcome.approved, outcome.report


def launch(cfg, pg, state, remote, tmp_path, monkeypatch):
    url, base_sha, head_sha, _ = remote
    monkeypatch.setattr(t27, "PLAN", PLAN)
    return t27.launch(cfg, pg, state, (url, base_sha, head_sha), tmp_path, monkeypatch)


def test_the_merge_is_tested_and_the_server_starts(
    cfg, pg, state, production, remote, tmp_path, monkeypatch
):
    _, base_sha, head_sha, _ = remote
    result, rows = launch(cfg, pg, state, remote, tmp_path, monkeypatch)
    assert (result.outcome, result.error, result.handed_over) == ("ok", None, True)
    expected = json.loads(result.frozen.files["expected.json"].read_text())
    assert expected["catch_up"] == [FOOTER] and expected["upgrade"] == [MODULE]
    cases = json.loads(result.frozen.files["cases.json"].read_text())
    setup = cases["setup"]
    assert (setup["catch_up"], setup["upgrade"], setup["server"]) == (
        "ok",
        "ok",
        "ok",
    ), t27.evidence(result, "odoo.log")
    e2e = json.loads(result.frozen.files["e2e.json"].read_text())
    assert e2e["blocked"] is None, e2e
    assert (e2e["base_ref"], e2e["base_sha"]) == ("18.0", base_sha)
    # The browser phase ran (the fake agent records nothing: B1 is missing).
    assert ("odoo_start", "ok") in rows and ("browser", "ok") in rows
    assert {c["id"]: c["outcome"] for c in cases["cases"]} == {"B1": "missing"}
    section = "\n".join(e2e_section(e2e_results.load(result.frozen.dir, head_sha)))
    assert f"merged into `18.0` at `{base_sha[:7]}`" in section
    assert not pg.database_exists(clone_name(result.review_id, pg.clone_prefix))


def test_the_head_alone_answers_errors_and_stops_early(
    cfg, pg, state, production, remote, tmp_path, monkeypatch
):
    def head_only(repo, head_sha, env):  # what phase B ran before this story
        launcher._git(
            ["-C", str(repo), "checkout", "--quiet", "--detach", head_sha], env=env
        )
        return True

    monkeypatch.setattr(launcher, "_merge", head_only)
    result, rows = launch(cfg, pg, state, remote, tmp_path, monkeypatch)
    assert (result.outcome, result.error, result.handed_over) == ("ok", None, True)
    cases = json.loads(result.frozen.files["cases.json"].read_text())
    assert cases["setup"]["server"] == "error", t27.evidence(result, "odoo.log")
    assert "b28_footer_name" in t27.evidence(result, "odoo.log")
    e2e = json.loads(result.frozen.files["e2e.json"].read_text())
    assert e2e["blocked"] == "server_error"
    assert ("odoo_start", "failed") in rows and "browser" not in dict(rows)
    started = state.db.execute(
        "SELECT started_at, finished_at FROM phases"
        " WHERE review_id = ? AND phase = 'odoo_start'",
        (result.review_id,),
    ).fetchone()
    seconds = (
        datetime.fromisoformat(started[1]) - datetime.fromisoformat(started[0])
    ).total_seconds()
    assert seconds < 240  # not the 300 s start timeout
