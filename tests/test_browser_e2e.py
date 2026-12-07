"""Story 2.5 end to end (`pytest -m e2e -s tests/test_browser_e2e.py`): one
review container through phase A, the hand-over and phase B, where a fake
agent (no model call) does what the real one would with the browser
message: it logs in to the back office with the admin password the runner
set through Odoo, takes a screenshot with `agent-browser` and Chrome, and
records both cases through the runner's tools.

Needs `columba-pg`, a synced stack (COLUMBA_TEST_STACK or the config's
`e2e.stack_dir`) and a review image built from this branch
(COLUMBA_TEST_IMAGE, default `columba-review:t25`). Every database and role
is named `t25_*` and dropped at the end.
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
from columba.controller.pg import Postgres, clone_name
from columba.controller.state import State
from tests.test_handover_e2e import (
    MODULE,
    PG,
    REPO,
    App,
    Tokens,
    _ok,
    remote,  # noqa: F401 - a fixture, on our cfg
)

pytestmark = pytest.mark.e2e

IMAGE = os.environ.get("COLUMBA_TEST_IMAGE", "columba-review:dev")
FIX, TPL = "t25_fix", "t25_tpl"


class T25Postgres(Postgres):
    clone_prefix = "t25_cr_"
    scratch_prefix = "t25_cs_"
    import_role = "t25_import"
    build_role = "t25_build"


def _cleanup(pg: Postgres) -> None:
    for (db,) in pg.psql(
        r"SELECT datname FROM pg_database WHERE datname LIKE 't25\_%';",
        what="t25 databases",
    ):
        pg.drop_database(db)
    for (role,) in pg.psql(
        r"SELECT rolname FROM pg_roles WHERE rolname LIKE 't25\_%';",
        what="t25 roles",
    ):
        pg.psql(f'DROP OWNED BY "{role}"; DROP ROLE "{role}";', what="drop role")


@pytest.fixture(scope="module")
def cfg(tmp_path_factory):
    base = config.load("config/columba.yaml")
    stack = Path(os.environ.get("COLUMBA_TEST_STACK", base.e2e.stack_dir)).resolve()
    if not _ok("docker", "exec", PG, "pg_isready", "-q"):
        pytest.skip("columba-pg is not running")
    if not (stack / "odoo" / "odoo-bin").is_file():
        pytest.skip("no stack: set COLUMBA_TEST_STACK or run columba stack sync")
    if not _ok("docker", "image", "inspect", IMAGE):
        pytest.skip(f"no {IMAGE}: build it from this branch")
    return dataclasses.replace(
        base,
        review=dataclasses.replace(base.review, image=IMAGE),
        e2e=dataclasses.replace(base.e2e, enabled=True, template=TPL, stack_dir=stack),
        secrets_dir=tmp_path_factory.mktemp("secrets"),
        state_dir=tmp_path_factory.mktemp("var"),
    )


@pytest.fixture(scope="module")
def pg(cfg):
    pg = T25Postgres(cfg)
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
    pg.ensure_server()
    lines: list[str] = []
    request = odoo_run.Request(db=FIX, create=True, init=MODULE)
    code = odoo_run.run(cfg, request, role=pg.build_role, out=lines.append)
    assert code == 0, lines[-20:]
    outcome = template.promote_fixture(cfg, state, FIX, name=TPL, pg=pg)
    assert outcome.approved, outcome.report


FAKE_RUNNER = r"""
import asyncio, json, re, subprocess, sys, time, urllib.request
from pathlib import Path
from claude_agent_sdk import ResultMessage, SystemMessage
from columba import runner
from columba.runner import browser

FINDINGS = Path("/t25/findings.json").read_text()
PLAN = Path("/t25/plan.json").read_text()
handlers = {}
real_tools = browser.case_tools


def capture(cases):
    tools = real_tools(cases)
    handlers.update({t.name: t.handler for t in tools})
    return tools


browser.case_tools = capture


def logs_in(port, password):
    db = json.loads(Path("/review/handover/db.json").read_text())["dbname"]
    body = {"jsonrpc": "2.0", "method": "call",
            "params": {"db": db, "login": "admin", "password": password}}
    request = urllib.request.Request(
        f"http://localhost:{port}/web/session/authenticate",
        data=json.dumps(body).encode(),
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(request, timeout=60) as response:
        answer = json.loads(response.read())
    return bool((answer.get("result") or {}).get("uid"))


def screenshot(port):
    shot = Path("/review/evidence/browser/B2-1-login.png")
    for args in (["open", f"http://localhost:{port}/web/login"],
                 ["screenshot", str(shot)], ["close"]):
        subprocess.run(["agent-browser", "--session", "b2", *args],
                       timeout=180, capture_output=True)
    return shot.is_file() and shot.stat().st_size > 0


async def phase_b(prompt):
    port = re.search(r"http://localhost:(\d+)", prompt).group(1)
    found = re.search(r"login `admin` and password `([^`]+)`", prompt)
    await handlers["start_case"]({"id": "B1"})
    ok = bool(found) and logs_in(port, found.group(1))
    await handlers["record_case"](
        {"id": "B1", "outcome": "pass"} if ok
        else {"id": "B1", "outcome": "fail", "failed_step": 1, "issue": "access"})
    await handlers["start_case"]({"id": "B2"})
    ok = screenshot(port)
    await handlers["record_case"](
        {"id": "B2", "outcome": "pass"} if ok
        else {"id": "B2", "outcome": "blocked", "failed_step": 1})


class Client:
    def __init__(self, options):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def query(self, prompt):
        self.prompt = prompt

    async def receive_response(self):
        yield SystemMessage(subtype="init", data={"session_id": "t25-session"})
        if "Phase B has begun" in self.prompt:
            await phase_b(self.prompt)
        else:
            Path("/review/out/findings.json").write_text(FINDINGS)
            Path("/review/out/e2e-plan.json").write_text(PLAN)
        yield ResultMessage(
            subtype="success", duration_ms=1, duration_api_ms=1, is_error=False,
            num_turns=1, session_id="t25-session", total_cost_usd=0.0, usage={},
            result="done", model_usage={},
        )

    async def get_mcp_status(self):
        return {}

    async def interrupt(self):
        pass


paths = runner.Paths()
job = runner.load_job(paths.job)
sys.exit(asyncio.run(runner.run_review(job, paths, client_factory=Client)))
"""


def test_the_agent_logs_in_screenshots_and_records_two_cases(
    cfg,
    pg,
    state,
    fixture_template,
    remote,  # noqa: F811
    tmp_path,
    monkeypatch,
):
    url, base_sha, head_sha, _ = remote
    agent = tmp_path / "agent"
    agent.mkdir()
    sample = json.loads(
        files("columba.schemas").joinpath("findings-sample.json").read_text()
    )
    (agent / "findings.json").write_text(json.dumps({**sample, "head_sha": head_sha}))
    case = {"start_path": "/web/login", "why": "The PR changes the module."}
    plan = {
        "schema_version": 1,
        "head_sha": head_sha,
        "tours": [],
        "browser": [
            {**case, "id": "B1", "title": "The admin logs in", "steps": ["log in"]},
            {**case, "id": "B2", "title": "The login page shows", "steps": ["open"]},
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
        mount = f"type=bind,source={agent},target=/t25,readonly"
        return [*args, "--mount", mount, image, "python", "/t25/fake_runner.py"]

    monkeypatch.setattr(launcher, "container_args", container_args)
    head = PullHead(
        repo=REPO,
        number=7,
        head_sha=head_sha,
        head_repo=f"CompassionCH/{REPO}",
        head_ref="pr",
        author="t25",
        author_is_bot=False,
        base="18.0",
        base_sha=base_sha,
        draft=False,
        title="t25: browser checks",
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
    print(f"\nreview {result.review_id}: {result.outcome} in {elapsed:.0f} s")
    assert (result.outcome, result.error, result.handed_over) == ("ok", None, True)

    cases = json.loads(result.frozen.files["cases.json"].read_text())
    print(json.dumps(cases["cases"], indent=2))
    browser_cases = {c["id"]: c for c in cases["cases"]}
    assert {i: c["outcome"] for i, c in browser_cases.items()} == {
        "B1": "pass",  # the admin password works: Odoo hashed it
        "B2": "pass",  # agent-browser and Chrome took the screenshot
    }, (root / "evidence" / "admin-password.log").read_text()[-3000:]
    assert all(c["duration_s"] > 0 for c in browser_cases.values())
    assert (root / "evidence" / "browser" / "B2-1-login.png").stat().st_size > 0
    for name in ("cases.json", "run.json", "phases.jsonl", "progress.jsonl"):
        path = root / "out" / name
        assert not path.exists() or "password" not in path.read_text()

    assert not pg.database_exists(clone_name(result.review_id, pg.clone_prefix))
    rows = state.db.execute(
        "SELECT phase, outcome, case_id, started_at, finished_at FROM phases"
        " WHERE review_id = ? ORDER BY started_at, id",
        (result.review_id,),
    ).fetchall()
    for phase, outcome, case_id, begin, end in rows:
        seconds = (
            datetime.fromisoformat(end) - datetime.fromisoformat(begin)
        ).total_seconds()
        print(f"{phase:12} {case_id or '':4} {outcome:8} {seconds:8.1f}")
    browser_rows = [(r[0], r[1], r[2]) for r in rows if r[0].startswith("browser")]
    assert browser_rows == [
        ("browser", "ok", None),
        ("browser_case", "pass", "B1"),
        ("browser_case", "pass", "B2"),
    ]
