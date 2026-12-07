"""Story 2.7 end to end (`pytest -m e2e -s`): a fixture template whose
copy of one installed module is behind the stack is brought up to the
stack before the PR's upgrade; then a run whose catch-up fails reports
`catch_up_failed`, the environment's failure.

The fixture is 2.3's (`test_handover_e2e`): `website_crm_request` installed
with odoo-run, then one installed module, a leaf none other depends on, set
back to an older `latest_version` before the promotion, as production is
behind the 18.0 branch. Needs `columba-pg`, a synced stack and a review image
built from this branch (COLUMBA_TEST_IMAGE, default `columba-review:dev`).
Every database and role is named t27_<run>_*, dropped at the end.
"""

from __future__ import annotations

import dataclasses
import json
import os
import secrets
from datetime import UTC, datetime
from pathlib import Path

import pytest

from columba import config
from columba.controller import inventory, launcher, odoo_run, template
from columba.controller.eligibility import PullHead
from columba.controller.pg import Postgres, clone_name
from columba.controller.state import State
from tests import test_handover_e2e as t23

pytestmark = pytest.mark.e2e

IMAGE = os.environ.get("COLUMBA_TEST_IMAGE", "columba-review:dev")
PG = "columba-pg"
RUN = f"t27_{secrets.token_hex(3)}"
LIKE_RUN = RUN.replace("_", r"\_") + r"\_%"
FIX, TPL = f"{RUN}_fix", f"{RUN}_tpl"
MODULE, REPO = t23.MODULE, t23.REPO
OLD = "18.0.0.0.1"
# A tour class that does not exist: the case is missing, nothing runs long.
PLAN = {"tours": [{"id": "T1", "test": f"/{MODULE}:TestNoSuchTour", "why": "x"}]}
CAUGHT: list[str] = []  # the module set back


class T27Postgres(Postgres):
    clone_prefix = f"{RUN}_cr_"
    scratch_prefix = f"{RUN}_cs_"
    import_role = f"{RUN}_import"
    build_role = f"{RUN}_build"
    fail_catch_up = False
    caught: dict[str, str | None] = {}

    def create_review_db(self, review_id):
        db = super().create_review_db(review_id)
        if self.fail_catch_up:
            # The environment breaks: writing a module's new version fails.
            self.psql(
                """
CREATE FUNCTION t27_refuse() RETURNS trigger LANGUAGE plpgsql
  AS $$BEGIN RAISE EXCEPTION 't27: the catch-up fails'; END$$;
CREATE TRIGGER t27_refuse BEFORE UPDATE ON ir_module_module FOR EACH ROW
  WHEN (NEW.latest_version IS DISTINCT FROM OLD.latest_version)
  EXECUTE FUNCTION t27_refuse();
""",
                db=db.dbname,
                what="break the catch-up",
            )
        return db

    def drop_review_db(self, review_id):
        # Before the clone goes: the caught-up module's version there.
        name = clone_name(review_id, self.clone_prefix)
        if self.database_exists(name) and name not in self.caught:
            rows = self.psql(
                "SELECT latest_version FROM ir_module_module"
                f" WHERE name = '{CAUGHT[0]}';",
                db=name,
            )
            self.caught[name] = rows[0][0] if rows else None
        super().drop_review_db(review_id)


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
    pg = T27Postgres(cfg)
    _cleanup(pg)
    yield pg
    _cleanup(pg)


@pytest.fixture(scope="module")
def state(cfg):
    s = State(cfg.db_path)
    yield s
    s.db.close()


@pytest.fixture(scope="module")
def behind_template(cfg, pg, state):
    """2.3's fixture with one leaf module (none other installed depends on
    it) set back before the promotion: production behind the stack."""
    pg.ensure_server()
    lines: list[str] = []
    request = odoo_run.Request(db=FIX, create=True, init=MODULE)
    code = odoo_run.run(cfg, request, role=pg.build_role, out=lines.append)
    assert code == 0, lines[-20:]
    where = inventory._stack_modules(cfg.e2e.stack_dir)
    leaves = [
        row[0]
        for row in pg.psql(
            """
SELECT m.name FROM ir_module_module m
 WHERE m.state = 'installed'
   AND NOT EXISTS (SELECT 1 FROM ir_module_module_dependency d
                   JOIN ir_module_module o ON o.id = d.module_id
                   WHERE d.name = m.name AND o.state = 'installed')
 ORDER BY m.name;
""",
            db=FIX,
        )
    ]
    leaf = next(m for m in leaves if m != MODULE and m in where)
    version = inventory.manifest_version(where[leaf], cfg.e2e.stack_branch)
    CAUGHT[:] = [leaf]
    pg.psql(
        f"UPDATE ir_module_module SET latest_version = '{OLD}' WHERE name = '{leaf}';",
        db=FIX,
    )
    outcome = template.promote_fixture(cfg, state, FIX, name=TPL, pg=pg)
    assert outcome.approved, outcome.report
    print(f"\ncatch-up module: {leaf} {OLD} -> {version}")
    return leaf, version


@pytest.fixture(scope="module")
def remote(cfg, tmp_path_factory):
    """2.3's PR repo: its stack checkout as the base, a PR bumping MODULE."""
    source = t23._module_dir(cfg.e2e.stack_dir).parent
    root = tmp_path_factory.mktemp("remote")
    work, bare = root / "work", root / f"{REPO}.git"
    t23.shutil.copytree(source, work, ignore=t23.shutil.ignore_patterns(".git"))
    git = t23.git
    git("init", "-q", "-b", "18.0", cwd=work)
    git("add", "-A", cwd=work)
    git("commit", "-q", "-m", "base", cwd=work)
    base_sha = git("rev-parse", "HEAD", cwd=work)
    git("checkout", "-q", "-b", "pr", cwd=work)
    manifest = work / MODULE / "__manifest__.py"
    text = manifest.read_text()
    manifest.write_text(text.replace("# Copyright", "# Changed. Copyright", 1) + "\n")
    git("commit", "-q", "-am", "change", cwd=work)
    head_sha = git("rev-parse", "HEAD", cwd=work)
    git("init", "-q", "--bare", str(bare), cwd=root)
    git("push", "-q", str(bare), "18.0:refs/heads/18.0", cwd=work)
    git("push", "-q", str(bare), "pr:refs/pull/7/head", cwd=work)
    return str(bare), base_sha, head_sha


def launch(cfg, pg, state, remote, tmp_path, monkeypatch):
    """One review through phase A (2.3's fake agent), the hand-over and
    phase B; returns the result and its phase rows."""
    url, base_sha, head_sha = remote
    agent = tmp_path / "agent"
    agent.mkdir()
    sample = json.loads(
        t23.files("columba.schemas").joinpath("findings-sample.json").read_text()
    )
    (agent / "findings.json").write_text(json.dumps({**sample, "head_sha": head_sha}))
    plan = {
        "schema_version": 1,
        "head_sha": head_sha,
        "browser": [],
        "not_tested": [],
        **PLAN,
    }
    (agent / "plan.json").write_text(json.dumps(plan))
    (agent / "fake_runner.py").write_text(
        t23.FAKE_RUNNER.replace("/t23/", "/t27/").replace("t23-session", "t27")
    )
    for path in (agent, *agent.iterdir()):
        path.chmod(0o755 if path.is_dir() else 0o644)
    real_args = launcher.container_args

    def container_args(dirs):
        args = real_args(dirs)
        image = args.pop()
        mount = f"type=bind,source={agent},target=/t27,readonly"
        return [*args, "--mount", mount, image, "python", "/t27/fake_runner.py"]

    monkeypatch.setattr(launcher, "container_args", container_args)
    head = PullHead(
        repo=REPO,
        number=7,
        head_sha=head_sha,
        head_repo=f"CompassionCH/{REPO}",
        head_ref="pr",
        author="t27",
        author_is_bot=False,
        base="18.0",
        base_sha=base_sha,
        draft=False,
        title="t27: bump the module",
    )
    started = datetime.now(UTC)
    result = launcher.launch(
        head,
        cfg,
        app=t23.App(),
        tokens=t23.Tokens(),
        reader_token="unused",
        context7_key=None,
        on_progress=lambda step: None,
        remote_url=url,
        state=state,
        e2e_deps=launcher.default_e2e_deps(cfg, pg),
    )
    elapsed = (datetime.now(UTC) - started).total_seconds()
    print(f"\nreview {result.review_id}: {result.outcome} in {elapsed:.0f} s")
    rows = state.db.execute(
        "SELECT phase, outcome, started_at, finished_at FROM phases"
        " WHERE review_id = ? ORDER BY started_at, id",
        (result.review_id,),
    ).fetchall()
    for phase, outcome, begin, end in rows:
        seconds = (
            datetime.fromisoformat(end) - datetime.fromisoformat(begin)
        ).total_seconds()
        print(f"{phase:12} {outcome:8} {seconds:8.1f}")
    return result, [(r[0], r[1]) for r in rows]


def evidence(result, name: str) -> str:
    path: Path = result.frozen.dir.parent / "evidence" / name
    return path.read_text()[-3000:] if path.exists() else "(no log)"


def test_the_clone_is_brought_up_to_the_stack_before_the_prs_upgrade(
    cfg, pg, state, behind_template, remote, tmp_path, monkeypatch
):
    leaf, version = behind_template
    result, rows = launch(cfg, pg, state, remote, tmp_path, monkeypatch)
    assert (result.outcome, result.error, result.handed_over) == ("ok", None, True)
    expected = json.loads(result.frozen.files["expected.json"].read_text())
    assert expected["catch_up"] == [leaf]
    assert expected["upgrade"] == [MODULE] and expected["not_installed"] == []
    cases = json.loads(result.frozen.files["cases.json"].read_text())
    assert (cases["setup"]["catch_up"], cases["setup"]["upgrade"]) == ("ok", "ok"), (
        evidence(result, "catch_up.log")
    )
    e2e = json.loads(result.frozen.files["e2e.json"].read_text())
    assert e2e["blocked"] is None, e2e
    # The catch-up wrote the stack's version on the clone; the clone is gone.
    name = clone_name(result.review_id, pg.clone_prefix)
    assert pg.caught[name] == version != OLD
    assert not pg.database_exists(name)
    phases = [phase for phase, _ in rows]
    assert phases.index("catch_up") < phases.index("upgrade")
    assert ("catch_up", "ok") in rows and ("upgrade", "ok") in rows


def test_a_failed_catch_up_is_reported_as_the_environments(
    cfg, pg, state, behind_template, remote, tmp_path, monkeypatch
):
    monkeypatch.setattr(T27Postgres, "fail_catch_up", True)
    result, rows = launch(cfg, pg, state, remote, tmp_path, monkeypatch)
    assert (result.outcome, result.error, result.handed_over) == ("ok", None, True)
    e2e = json.loads(result.frozen.files["e2e.json"].read_text())
    assert e2e["blocked"] == "catch_up_failed", evidence(result, "catch_up.log")
    cases = json.loads(result.frozen.files["cases.json"].read_text())
    assert cases["setup"]["catch_up"] == "failed"
    assert (cases["setup"]["upgrade"], cases["setup"]["server"]) == (
        "not_run",
        "not_run",
    )
    assert "t27: the catch-up fails" in evidence(result, "catch_up.log")
    assert ("catch_up", "failed") in rows
    assert not any(phase in ("upgrade", "odoo_start") for phase, _ in rows)
    name = clone_name(result.review_id, pg.clone_prefix)
    assert not pg.database_exists(name)
