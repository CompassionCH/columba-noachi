"""Story 2.3 end to end (`pytest -m e2e -s`): one review container through
phase A (a fake agent: no model call), the hand-over, a real upgrade of
`website_crm_request` on the review's clone, the server start and the
stubs; then the clone is gone.

Needs `columba-pg`, a synced stack (`columba stack sync`) and a review
image built from this branch (COLUMBA_TEST_IMAGE, default
`columba-review:dev`): the runner code is baked into the image. Every
database and role is named t23_<run>_*, <run> random per test run so
overlapping runs never touch each other's, and dropped at the end; the
template row lives in this test's own state.
"""

from __future__ import annotations

import dataclasses
import json
import os
import re
import secrets
import shutil
import subprocess
from datetime import UTC, datetime
from importlib.resources import files
from pathlib import Path

import pytest

from columba import config
from columba.controller import launcher, odoo_run, template
from columba.controller.eligibility import PullHead
from columba.controller.pg import Postgres, clone_name
from columba.controller.state import State

pytestmark = pytest.mark.e2e

IMAGE = os.environ.get("COLUMBA_TEST_IMAGE", "columba-review:dev")
PG = "columba-pg"
RUN = f"t23_{secrets.token_hex(3)}"
LIKE_RUN = RUN.replace("_", r"\_") + r"\_%"
FIX, TPL = f"{RUN}_fix", f"{RUN}_tpl"
MODULE = "website_crm_request"
REPO = "compassion-website"


class T23Postgres(Postgres):
    clone_prefix = f"{RUN}_cr_"
    scratch_prefix = f"{RUN}_cs_"
    import_role = f"{RUN}_import"
    build_role = f"{RUN}_build"
    seen: dict[str, str | None] = {}

    def drop_review_db(self, review_id: str) -> None:
        # Before the clone goes: the module's version there, as the upgrade
        # left it.
        name = clone_name(review_id, self.clone_prefix)
        if self.database_exists(name) and name not in self.seen:
            self.seen[name] = _version(self, name)
        super().drop_review_db(review_id)


def _ok(*cmd: str) -> bool:
    try:
        return subprocess.run(cmd, capture_output=True, timeout=120).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def _version(pg: Postgres, db: str) -> str | None:
    rows = pg.psql(
        f"SELECT latest_version FROM ir_module_module WHERE name = '{MODULE}';",
        db=db,
        what="read the module version",
    )
    return rows[0][0] if rows else None


def _cleanup(pg: Postgres) -> None:
    for (db,) in pg.psql(
        f"SELECT datname FROM pg_database WHERE datname LIKE '{LIKE_RUN}';",
        what="this run's databases",
    ):
        pg.drop_database(db)
    for (role,) in pg.psql(
        f"SELECT rolname FROM pg_roles WHERE rolname LIKE '{LIKE_RUN}';",
        what="this run's roles",
    ):
        pg.psql(f'DROP OWNED BY "{role}"; DROP ROLE "{role}";', what="drop role")


def git(*args: str, cwd: Path) -> str:
    return subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


@pytest.fixture(scope="module")
def cfg(tmp_path_factory):
    base = config.load("config/columba.yaml")
    stack = Path(base.e2e.stack_dir).resolve()
    if not _ok("docker", "exec", PG, "pg_isready", "-q"):
        pytest.skip("columba-pg is not running")
    if not (stack / "odoo" / "odoo-bin").is_file():
        pytest.skip("no stack: run columba stack sync")
    has_odoo = ("--entrypoint", "test", IMAGE, "-x", "/opt/odoo/bin/python")
    if not _ok("docker", "run", "--rm", "--network", "none", *has_odoo):
        pytest.skip(f"{IMAGE} has no Odoo layer: build it from this branch")
    secrets_dir = tmp_path_factory.mktemp("secrets")
    return dataclasses.replace(
        base,
        review=dataclasses.replace(base.review, image=IMAGE),
        e2e=dataclasses.replace(base.e2e, enabled=True, template=TPL, stack_dir=stack),
        secrets_dir=secrets_dir,
        state_dir=tmp_path_factory.mktemp("var"),
    )


@pytest.fixture(scope="module")
def pg(cfg):
    pg = T23Postgres(cfg)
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
    """A fixture built with odoo-run as the build role, promoted (2.1, 2.2)."""
    pg.ensure_server()  # the t23 build role, its password in our secrets dir
    lines: list[str] = []
    request = odoo_run.Request(db=FIX, create=True, init=MODULE)
    code = odoo_run.run(cfg, request, role=pg.build_role, out=lines.append)
    assert code == 0, lines[-20:]
    print(*lines, sep="\n")
    version = _version(pg, FIX)
    outcome = template.promote_fixture(cfg, state, FIX, name=TPL, pg=pg)
    assert outcome.approved, outcome.report
    return version


def _module_dir(stack: Path) -> Path:
    found = sorted(stack.glob(f"*/*/{MODULE}/__manifest__.py"))
    assert found, f"{MODULE} is not in the stack"
    return found[0].parent


@pytest.fixture(scope="module")
def remote(cfg, tmp_path_factory):
    """The PR repo as a local remote: its stack checkout as the base, and a
    PR that bumps the module's version (so the upgrade shows on the clone)."""
    source = _module_dir(cfg.e2e.stack_dir).parent
    root = tmp_path_factory.mktemp("remote")
    work, bare = root / "work", root / f"{REPO}.git"
    shutil.copytree(source, work, ignore=shutil.ignore_patterns(".git"))
    git("init", "-q", "-b", "18.0", cwd=work)
    git("add", "-A", cwd=work)
    git("commit", "-q", "-m", "base", cwd=work)
    base_sha = git("rev-parse", "HEAD", cwd=work)
    git("checkout", "-q", "-b", "pr", cwd=work)
    manifest = work / MODULE / "__manifest__.py"
    text = manifest.read_text()
    old = re.search(r"""["']version["']\s*:\s*["']([^"']+)["']""", text).group(1)
    new = old.rsplit(".", 1)[0] + "." + str(int(old.rsplit(".", 1)[1]) + 1)
    manifest.write_text(text.replace(old, new, 1))
    git("commit", "-q", "-am", "bump", cwd=work)
    head_sha = git("rev-parse", "HEAD", cwd=work)
    git("init", "-q", "--bare", str(bare), cwd=root)
    git("push", "-q", str(bare), "18.0:refs/heads/18.0", cwd=work)
    git("push", "-q", str(bare), "pr:refs/pull/7/head", cwd=work)
    return str(bare), base_sha, head_sha, new


FAKE_RUNNER = """
import asyncio, json, sys
from pathlib import Path
from claude_agent_sdk import ResultMessage, SystemMessage
from columba import runner

FINDINGS = Path("/t23/findings.json").read_text()
PLAN = Path("/t23/plan.json").read_text()


class Client:
    # The phase A agent: writes canned results, calls no model.
    def __init__(self, options):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def query(self, prompt):
        pass

    async def receive_response(self):
        yield SystemMessage(subtype="init", data={"session_id": "t23-session"})
        Path("/review/out/findings.json").write_text(FINDINGS)
        Path("/review/out/e2e-plan.json").write_text(PLAN)
        yield ResultMessage(
            subtype="success", duration_ms=1, duration_api_ms=1, is_error=False,
            num_turns=1, session_id="t23-session", total_cost_usd=0.0, usage={},
            result="done", model_usage={},
        )

    async def get_mcp_status(self):
        return {}


paths = runner.Paths()
job = runner.load_job(paths.job)
sys.exit(asyncio.run(runner.run_review(job, paths, client_factory=Client)))
"""


class App:
    def __init__(self):
        self.revoked = []

    def mint(self, scope):
        return "ghs_t23_fake"

    def revoke(self, token):
        self.revoked.append(token)


class Tokens:
    def __init__(self):
        self.issued = []

    def issue(self, review_id, *, budget_usd, ttl_seconds):
        self.issued.append(ttl_seconds)
        return "proxy-t23-fake"

    def revoke(self, review_id):
        pass


def test_one_review_through_phase_a_the_hand_over_and_phase_b(
    cfg, pg, state, fixture_template, remote, tmp_path, monkeypatch
):
    url, base_sha, head_sha, new_version = remote
    agent = tmp_path / "agent"
    agent.mkdir()
    sample = json.loads(
        files("columba.schemas").joinpath("findings-sample.json").read_text()
    )
    (agent / "findings.json").write_text(json.dumps({**sample, "head_sha": head_sha}))
    plan = {
        "schema_version": 1,
        "head_sha": head_sha,
        "tours": [{"id": "T1", "test": f"/{MODULE}:TestNoSuchTour", "why": "x"}],
        "browser": [
            {
                "id": "B1",
                "title": "The contact form still opens",
                "start_path": "/contactus",
                "steps": ["open the contact form"],
                "why": "The PR changes the module behind it.",
            }
        ],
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
        author="t23",
        author_is_bot=False,
        base="18.0",
        base_sha=base_sha,
        draft=False,
        title="t23: bump the module",
    )
    tokens, app = Tokens(), App()
    started = datetime.now(UTC)
    result = launcher.launch(
        head,
        cfg,
        app=app,
        tokens=tokens,
        reader_token="unused",
        context7_key=None,
        on_progress=lambda step: None,
        remote_url=url,
        state=state,
        e2e_deps=launcher.default_e2e_deps(cfg, pg),
    )
    elapsed = (datetime.now(UTC) - started).total_seconds()
    root = result.frozen.dir.parent
    print(f"\nreview {result.review_id}: {result.outcome} in {elapsed:.0f} s")
    print((root / "out" / "run.json").read_text())
    assert (result.outcome, result.error, result.handed_over) == ("ok", None, True)
    assert result.cleanup == ()
    assert app.revoked == ["ghs_t23_fake"]  # once, at the hand-over
    minutes = cfg.review.timeout_minutes + cfg.e2e.timeout_minutes
    assert tokens.issued == [(minutes + 15) * 60]

    e2e = json.loads(result.frozen.files["e2e.json"].read_text())
    assert e2e["blocked"] is None and e2e["dataset"] == "fixture", e2e
    assert json.loads(result.frozen.files["expected.json"].read_text()) == {
        "schema_version": 2,
        "head_sha": head_sha,
        "upgrade": [MODULE],
        "install": [],
        "catch_up": [],
        "not_installed": [],
        "missing_in_stack": [],
        "tours": {"T1": {}},
        "tour_files": {},
    }
    cases = json.loads(result.frozen.files["cases.json"].read_text())
    assert cases["setup"] == {
        "catch_up": "ok",  # a fresh fixture is the stack: nothing to catch up
        "upgrade": "ok",
        "server": "ok",
        "modules_upgraded": [MODULE],
        "modules_installed": [],
    }, (root / "evidence" / "upgrade.log").read_text()[-3000:]
    assert {c["id"]: c["outcome"] for c in cases["cases"]} == {
        "T1": "missing",
        "B1": "missing",  # the fake agent records nothing, even when reminded
    }

    # The upgrade ran on the clone, and the clone and its role are gone.
    name = clone_name(result.review_id, pg.clone_prefix)
    assert fixture_template != new_version
    assert pg.seen[name] == new_version
    assert not pg.database_exists(name)
    assert not pg.psql(f"SELECT 1 FROM pg_roles WHERE rolname = '{name}';")

    rows = state.db.execute(
        "SELECT phase, outcome, started_at, finished_at FROM phases"
        " WHERE review_id = ? ORDER BY started_at, id",
        (result.review_id,),
    ).fetchall()
    print("phase        outcome  seconds")
    for phase, outcome, begin, end in rows:
        seconds = (
            datetime.fromisoformat(end) - datetime.fromisoformat(begin)
        ).total_seconds()
        print(f"{phase:12} {outcome:8} {seconds:8.1f}")
    assert [r[0] for r in rows if r[0] != "cleanup"] == [
        "prepare",
        "review",
        "handover",
        "clone",
        "catch_up",  # skipped
        "upgrade",
        "tours",  # skipped: T1's class does not exist
        "odoo_start",
        "browser",
    ]
    assert rows[-1][0] == "cleanup"
    assert all(r[1] in ("ok", "skipped") for r in rows), rows
