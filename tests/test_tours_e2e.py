"""Story 2.4 end to end (`pytest -m e2e -s`): one review container through
phase A (a fake agent: no model call), the hand-over, the upgrade of
`website_crm_request` on the review's clone, then the planned core tour
`/website:TestUi.test_04_website_navbar_menu`, which must pass with a
duration.

Needs `columba-pg`, a synced stack and a review image built from this
branch (COLUMBA_TEST_IMAGE, default `columba-review:t24`): the runner code
is baked into the image. COLUMBA_TEST_CONFIG picks the config (default
`config/columba.yaml`). Every database and role is named `t24_*` and
dropped at the end; the template row lives in this test's own state.
"""

from __future__ import annotations

import dataclasses
import json
import os
from datetime import UTC, datetime
from importlib.resources import files
from pathlib import Path

import pytest

from columba import config
from columba.controller import launcher, odoo_run, template
from columba.controller.eligibility import PullHead
from columba.controller.pg import Postgres
from columba.controller.state import State
from tests.test_handover_e2e import FAKE_RUNNER, MODULE, REPO, App, Tokens, _ok
from tests.test_handover_e2e import remote as _remote

pytestmark = pytest.mark.e2e

IMAGE = os.environ.get("COLUMBA_TEST_IMAGE", "columba-review:dev")
CONFIG = os.environ.get("COLUMBA_TEST_CONFIG", "config/columba.yaml")
PG = "columba-pg"
FIX, TPL = "t24_fix", "t24_tpl"
TOUR = "/website:TestUi.test_04_website_navbar_menu"
CASE = "T1.test_04_website_navbar_menu"

remote = _remote  # the PR repo as a local remote (2.3's fixture)


class T24Postgres(Postgres):
    clone_prefix = "t24_cr_"
    scratch_prefix = "t24_cs_"
    import_role = "t24_import"
    build_role = "t24_build"


def _cleanup(pg: Postgres) -> None:
    for (db,) in pg.psql(
        r"SELECT datname FROM pg_database WHERE datname LIKE 't24\_%';",
        what="t24 databases",
    ):
        pg.drop_database(db)
    for (role,) in pg.psql(
        r"SELECT rolname FROM pg_roles WHERE rolname LIKE 't24\_%';",
        what="t24 roles",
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
        e2e=dataclasses.replace(base.e2e, enabled=True, template=TPL, stack_dir=stack),
        secrets_dir=tmp_path_factory.mktemp("secrets"),
        state_dir=tmp_path_factory.mktemp("var"),
    )


@pytest.fixture(scope="module")
def pg(cfg):
    pg = T24Postgres(cfg)
    _cleanup(pg)
    yield pg
    _cleanup(pg)


@pytest.fixture(scope="module")
def state(cfg):
    s = State(cfg.db_path)
    yield s
    s.db.close()


@pytest.fixture(scope="module")
def fixture_template(cfg, pg, state):
    """A fixture with the module (and so `website`), promoted (2.1, 2.2)."""
    pg.ensure_server()
    lines: list[str] = []
    request = odoo_run.Request(db=FIX, create=True, init=MODULE)
    started = datetime.now(UTC)
    code = odoo_run.run(cfg, request, role=pg.build_role, out=lines.append)
    assert code == 0, lines[-20:]
    print(f"\nfixture built in {(datetime.now(UTC) - started).total_seconds():.0f} s")
    outcome = template.promote_fixture(cfg, state, FIX, name=TPL, pg=pg)
    assert outcome.approved, outcome.report


def test_a_planned_core_tour_passes_with_a_duration(
    cfg, pg, state, fixture_template, remote, tmp_path, monkeypatch
):
    url, base_sha, head_sha, _ = remote
    agent = tmp_path / "agent"
    agent.mkdir()
    sample = json.loads(
        files("columba.schemas").joinpath("findings-sample.json").read_text()
    )
    (agent / "findings.json").write_text(json.dumps({**sample, "head_sha": head_sha}))
    plan = {
        "schema_version": 1,
        "head_sha": head_sha,
        "tours": [{"id": "T1", "test": TOUR, "why": "The menu the module extends."}],
        "browser": [],
        "not_tested": [],
    }
    (agent / "plan.json").write_text(json.dumps(plan))
    (agent / "fake_runner.py").write_text(FAKE_RUNNER)
    for path in (agent, *agent.iterdir()):
        path.chmod(0o755 if path.is_dir() else 0o644)

    real_args = launcher.container_args

    def container_args(dirs):
        args = real_args(dirs)
        image = args.pop()
        mount = f"type=bind,source={agent},target=/t23,readonly"
        return [*args, "--mount", mount, image, "python", "/t23/fake_runner.py"]

    monkeypatch.setattr(launcher, "container_args", container_args)
    head = PullHead(
        repo=REPO,
        number=7,
        head_sha=head_sha,
        head_repo=f"CompassionCH/{REPO}",
        head_ref="pr",
        author="t24",
        author_is_bot=False,
        base="18.0",
        base_sha=base_sha,
        draft=False,
        title="t24: bump the module",
    )
    started = datetime.now(UTC)
    result = launcher.launch(
        head,
        cfg,
        app=App(),
        tokens=Tokens(),
        reader_token="unused",
        context7_key=None,
        on_progress=lambda step: None,
        remote_url=url,
        state=state,
        e2e_deps=launcher.default_e2e_deps(cfg, pg),
    )
    elapsed = (datetime.now(UTC) - started).total_seconds()
    root = result.frozen.dir.parent
    log = root / "evidence" / "tours.log"
    print(f"\nreview {result.review_id}: {result.outcome} in {elapsed:.0f} s")
    assert (result.outcome, result.error, result.handed_over) == ("ok", None, True)

    expected = json.loads(result.frozen.files["expected.json"].read_text())
    assert expected["tours"] == {"T1": {"test_04_website_navbar_menu": "expected"}}
    cases = json.loads(result.frozen.files["cases.json"].read_text())
    tail = log.read_text()[-4000:] if log.exists() else "no tours.log"
    assert cases["setup"]["upgrade"] == "ok", cases
    (case,) = cases["cases"]
    assert (case["id"], case["outcome"]) == (CASE, "pass"), tail
    assert case["duration_s"] > 0
    print(f"{CASE}: {case['outcome']} in {case['duration_s']} s")
    marks = ("Starting post tests", "Starting TestUi", "post-tests in", "skipped")
    for line in log.read_text().splitlines():
        if any(mark in line for mark in marks):
            print(line[:200])

    rows = state.db.execute(
        "SELECT phase, outcome, case_id, started_at, finished_at FROM phases"
        " WHERE review_id = ? ORDER BY started_at, id",
        (result.review_id,),
    ).fetchall()
    print("phase        outcome  seconds  case")
    for phase, outcome, case_id, begin, end in rows:
        seconds = (
            datetime.fromisoformat(end) - datetime.fromisoformat(begin)
        ).total_seconds()
        print(f"{phase:12} {outcome:8} {seconds:8.1f}  {case_id or ''}")
    by_phase = {(r[0], r[2]): r[1] for r in rows}
    assert by_phase[("tours", None)] == "ok"
    assert by_phase[("tour", CASE)] == "pass"
