"""The hand-over and its controller side (story 2.3 D1, D2, D4, D5, D7, D8).

Git runs for real against a local bare repo with an Odoo module; Docker,
PostgreSQL (2.1's `pg.py`) and the stack (2.2's `stack.py`) are fakes coded
against the README's interfaces.
"""

import configparser
import dataclasses
import json
import logging
import os
import subprocess
from datetime import UTC, datetime, timedelta
from importlib.resources import files
from pathlib import Path
from types import SimpleNamespace

import pytest

from columba import phases
from columba.controller import handover, launcher, staging
from columba.controller.pg import clone_name
from columba.controller.state import State
from tests.test_launcher import (
    Clock,
    FakeDocker,
    FakeTokens,
    app,  # noqa: F401 - a fixture, shadowed by its argument below
    mounts,
    pull_head,
)

SAMPLE = json.loads(
    files("columba.schemas").joinpath("findings-sample.json").read_text()
)
PLAN = json.loads(files("columba.schemas").joinpath("e2e-plan-sample.json").read_text())
TOUR = """
from odoo.tests import HttpCase


class TestCrm(HttpCase):
    def test_request(self):
        self.start_tour("/", "crm")
"""


def git(*args, cwd=None):
    return subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


def put(root: Path, name: str, text: str) -> None:
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)


@dataclasses.dataclass
class Remote:
    url: str
    base_sha: str
    head_sha: str


@pytest.fixture(scope="module")
def remote(tmp_path_factory):
    """The PR changes the module website_crm_request and adds a new one."""
    root = tmp_path_factory.mktemp("remote")
    work, bare = root / "work", root / "site.git"
    git("init", "-q", "-b", "18.0", str(work))
    put(work, "website_crm_request/__manifest__.py", "{'name': 'x'}\n")
    put(work, "website_crm_request/tests/test_tour.py", TOUR)
    put(work, "README.md", "x\n")
    git("add", ".", cwd=work)
    git("commit", "-q", "-m", "base", cwd=work)
    base_sha = git("rev-parse", "HEAD", cwd=work)
    git("checkout", "-q", "-b", "feature", cwd=work)
    put(work, "website_crm_request/models/request.py", "x = 1\n")
    put(work, "new_module/__manifest__.py", "{'name': 'y'}\n")
    git("add", ".", cwd=work)
    git("commit", "-q", "-m", "pr", cwd=work)
    head_sha = git("rev-parse", "HEAD", cwd=work)
    git("init", "-q", "--bare", str(bare))
    git("push", "-q", str(bare), "18.0:refs/heads/18.0", cwd=work)
    git("push", "-q", str(bare), "feature:refs/pull/7/head", cwd=work)
    return Remote(str(bare), base_sha, head_sha)


@pytest.fixture
def config(cfg, tmp_path):
    stack = tmp_path / "stack"
    (stack / "odoo").mkdir(parents=True)
    (stack / "revisions.json").write_text('{"odoo": "abc"}')
    e2e = dataclasses.replace(cfg.e2e, enabled=True, stack_dir=stack)
    return dataclasses.replace(cfg, state_dir=tmp_path / "state", e2e=e2e)


@pytest.fixture
def state(config):
    config.state_dir.mkdir(parents=True, exist_ok=True)
    s = State(config.state_dir / "columba.sqlite")
    yield s
    s.db.close()


@dataclasses.dataclass(frozen=True)
class ReviewDb:
    dbname: str
    user: str
    password: str
    host: str
    port: int


class Events(list):
    pass


class FakePg:
    """2.1's Postgres: records the order of what happens, checks the
    container got nothing before the freeze."""

    def __init__(self, events, fail_create=False, fail_drop=False):
        self.events = events
        self.fail_create = fail_create
        self.fail_drop = fail_drop
        self.created: list[str] = []
        self.dropped: list[str] = []
        self.dirs = None
        self.oids = [4242]  # the template's OID, one answer per question
        # What production has installed (2.7): the PR's module, at the
        # base's version (no catch-up).
        self.installed = {"website_crm_request": "18.0.1.0"}
        self.parameters: dict[str, dict] = {}
        # Story 5.3: what set_payu_sandbox answers, and its calls.
        self.payu = "wired"
        self.payu_calls: list[tuple[str, dict]] = []

    def set_parameters(self, db, values):
        self.events.append("dummies")
        self.parameters[db] = dict(values)

    def set_payu_sandbox(self, db, values):
        self.events.append("payu")
        self.payu_calls.append((db, dict(values)))
        return self.payu

    def installed_modules(self, db):
        self.events.append("modules")
        return dict(self.installed)

    def create_review_db(self, review_id):
        self.events.append("clone")
        if self.dirs is not None:
            # Frozen first; the container's hand-over directory still empty.
            assert (self.dirs.frozen / "findings.json").is_file()
            assert (self.dirs.frozen / "e2e-plan.json").is_file()
            assert list(self.dirs.handover.iterdir()) == []
        if self.fail_create:
            raise RuntimeError("create failed")
        self.created.append(review_id)
        name = clone_name(review_id)
        return ReviewDb(name, name, "role-secret-pw", "columba-pg", 5432)

    def drop_review_db(self, review_id):
        self.events.append("drop")
        if self.fail_drop:
            raise RuntimeError("drop failed")
        self.dropped.append(review_id)

    def database_oid(self, name):
        return self.oids.pop(0) if len(self.oids) > 1 else self.oids[0]

    def orphan_review_dbs(self, running):
        return self.orphans

    def drop_clone(self, name):
        self.dropped.append(name)


def status(usable=True, reason=None, dataset="anonymized", age=3.24, oid=4242):
    def template_status(state, cfg):
        return SimpleNamespace(
            usable=usable,
            reason=reason,
            dataset=dataset,
            approved_at="2026-11-22T10:00:00+00:00",
            age_days=age,
            oid=oid,
        )

    return template_status


def deps(pg, template_status=None, paths=None):
    return launcher.E2EDeps(
        pg,
        template_status or status(),
        paths or addons_path,
    )


def addons_path(cfg, pr_repo):
    return f"/stack/odoo/addons,/review/pr,/stack/x/{pr_repo}-swapped"


def plan(remote, **changes):
    data = {
        **PLAN,
        "head_sha": remote.head_sha,
        "tours": [
            {"id": "T1", "test": "/website_crm_request:TestCrm", "why": "x"},
            {"id": "T2", "test": "/website_crm_request:TestGone", "why": "y"},
        ],
    }
    return {**data, **changes}


def findings(remote, **changes):
    return {**SAMPLE, "head_sha": remote.head_sha, **changes}


class E2EDocker(FakeDocker):
    """Plays the container: phase A writes its files and says `phase A
    done`; after `go`, phase B writes its files and tampers with phase A's."""

    def __init__(self, remote, events, *, phase_a=None, phase_b=None, after=(), **kw):
        super().__init__(**kw)
        self.remote = remote
        self.events = events
        self.phase_a = phase_a
        self.phase_b = phase_b
        self.after = list(after)
        self.connected = []
        self.revoked = []
        self.fail_connect = False
        self.dirs = None
        self.staging = None  # story 5.2: the window phase B saw
        self.staging_open_in_b = None

    def connect(self, network, cid):
        self.events.append("connect")
        handover_dir = Path(mounts(self.args)["/review/handover"][0])
        assert not (handover_dir / "go").exists()
        assert (handover_dir / "odoo.conf").is_file()
        assert len(self.revoked) == 1  # the GitHub token goes first
        if self.fail_connect:
            raise launcher.DockerError("connect")
        self.connected.append((network, cid))

    def start(self, cid, log=None):
        out = Path(mounts(self.args)["/review/out"][0])
        handover_dir = Path(mounts(self.args)["/review/handover"][0])

        def write_a():
            a = self.phase_a or {
                "findings.json": findings(self.remote),
                "e2e-plan.json": plan(self.remote),
            }
            for name, data in a.items():
                text = data if isinstance(data, str) else json.dumps(data)
                (out / name).write_text(text)
            with open(out / "progress.jsonl", "a") as f:
                f.write(json.dumps({"ts": "x", "step": "phase A done"}) + "\n")

        def write_b():
            if not (handover_dir / "go").exists():
                return
            self.events.append("phase B")
            if self.staging is not None:
                self.staging_open_in_b = self.staging.window.is_open(
                    self.dirs.review_id
                )
            # The agent changes phase A's files after go: never published.
            (out / "findings.json").write_text(
                json.dumps(findings(self.remote, summary="written after go"))
            )
            (out / "e2e-plan.json").write_text("{}")
            with open(out / "progress.jsonl", "a") as f:
                f.write(json.dumps({"ts": "x", "step": "seen on the clone"}) + "\n")
            for name, data in (self.phase_b or default_phase_b(self.remote)).items():
                (out / name).write_text(
                    data if isinstance(data, str) else json.dumps(data)
                )

        self.steps = [write_a, write_b, *self.after]
        return super().start(cid, log)


def default_phase_b(remote, upgrade="ok", server="ok"):
    started = "2026-11-25T10:00:00.000+00:00"
    return {
        "cases.json": {
            "schema_version": 1,
            "head_sha": remote.head_sha,
            "dataset": "anonymized",
            "setup": {"upgrade": upgrade, "server": server},
            "cases": [],
        },
        "phases.jsonl": "".join(
            phases.event_line(phases.Event(p, started, started, "ok"))
            for p in ("upgrade", "odoo_start")
        )
        + '{"phase":"bogus","started_at":"x"}\n'
        + phases.event_line(phases.Event("clone", started, started, "ok")),
        "run.json": {"outcome": "ok", "e2e": "go"},
    }


def do_launch(remote, config, app, state, docker, pg, *, tokens=None, **kw):  # noqa: F811
    clock = Clock()
    kw.setdefault("e2e_deps", deps(pg))
    return launcher.launch(
        pull_head(remote),
        config,
        app=app,
        tokens=tokens or FakeTokens(),
        reader_token="reader",
        context7_key="c7",
        on_progress=lambda s: None,
        docker=docker,
        remote_url=remote.url,
        clock=clock,
        sleep=clock.sleep,
        state=state,
        **kw,
    )


@pytest.fixture
def world(remote, config, app, state):  # noqa: F811
    events = Events()
    pg = FakePg(events)
    docker = E2EDocker(remote, events)
    docker.revoked = app.revoked
    real_prepare = launcher.prepare

    def prepare(*args, **kwargs):
        dirs = real_prepare(*args, **kwargs)
        pg.dirs = dirs
        docker.dirs = dirs
        return dirs

    revoke = app.revoked

    class World(SimpleNamespace):
        def launch(self, **kw):
            return do_launch(remote, config, app, state, docker, pg, **kw)

    original = launcher.prepare
    launcher.prepare = prepare
    try:
        yield World(events=events, pg=pg, docker=docker, app=app, revoked=revoke)
    finally:
        launcher.prepare = original


def frozen(result, name):
    return json.loads(result.frozen.files[name].read_text())


def phase_rows(state, review_id):
    return [
        (r[0], r[1], r[2])
        for r in state.db.execute(
            "SELECT phase, case_id, outcome FROM phases"
            " WHERE review_id = ? ORDER BY id",
            (review_id,),
        )
    ]


# D5: the hand-over, in order


def test_the_hand_over_in_order_and_phase_b_collected(world, remote, config, state):
    result = world.launch()
    assert (result.outcome, result.error) == ("ok", None)
    assert result.handed_over
    # Clone, then the files, revocation and network, then go; dropped after.
    assert world.events == ["clone", "modules", "connect", "phase B", "drop"]
    assert world.pg.created == world.pg.dropped == [result.review_id]
    assert world.docker.connected[0][0] == "columba-e2e"
    assert len(world.revoked) == 1  # at the hand-over, not again at the end
    # The published results are the frozen copies, not what came after go.
    assert frozen(result, "findings.json")["summary"] == SAMPLE["summary"]
    assert frozen(result, "e2e-plan.json") == plan(remote)
    assert frozen(result, "cases.json")["setup"]["upgrade"] == "ok"
    assert frozen(result, "e2e.json") == {
        "enabled": True,
        "dataset": "anonymized",
        "blocked": None,
        "not_applicable": None,
        "template_age_days": 3.2,
        "base_ref": "18.0",
        "base_sha": remote.base_sha,
        "wiring": {
            "staging": "connect_fake",
            "payments": {"payu": None, "postfinance": None},
        },
    }
    root = result.frozen.dir.parent
    expected = frozen(result, "expected.json")
    assert expected == json.loads((root / "handover" / "expected.json").read_text())
    assert expected == {
        "schema_version": 2,
        "head_sha": remote.head_sha,
        "upgrade": ["website_crm_request"],
        "install": ["new_module"],
        "catch_up": [],
        "not_installed": [],
        "missing_in_stack": [],
        "tours": {"T1": {"test_request": "expected"}, "T2": {}},
        "tour_files": {
            "T1": {
                "file": "website_crm_request/tests/test_tour.py",
                "js_files": [],
                "source": "base",
            }
        },
        # Story 5.5 D7: no job triage here, so B1's contexts are dropped.
        "contexts": {
            "B1": {
                "runs": [],
                "dropped": {
                    "ch_only": "not_multi_company",
                    "pl_only": "not_multi_company",
                },
            }
        },
    }
    # handover/plan.json is the frozen plan.
    handed = json.loads((root / "handover" / "plan.json").read_text())
    assert handed == plan(remote)


def test_the_published_findings_stay_the_frozen_copies(world, remote):
    result = world.launch()
    out = result.frozen.dir.parent / "out"
    # The container rewrote both files after go; nothing replaced the copies.
    assert "written after go" in (out / "findings.json").read_text()
    assert (out / "e2e-plan.json").read_text() == "{}"
    assert result.frozen.files["findings.json"] == result.frozen.dir / "findings.json"
    assert frozen(result, "findings.json")["summary"] == SAMPLE["summary"]
    assert frozen(result, "e2e-plan.json")["tours"]
    assert result.frozen.findings_ok
    # Progress is phase A's, frozen at the hand-over: never what came after.
    assert "seen on the clone" in (out / "progress.jsonl").read_text()
    progress = result.frozen.files["progress.jsonl"].read_text()
    assert "phase A done" in progress and "seen on the clone" not in progress


def test_odoo_conf_names_only_the_clone_and_its_role(world, remote, config):
    result = world.launch()
    root = result.frozen.dir.parent
    text = (root / "handover" / "odoo.conf").read_text()
    conf = configparser.RawConfigParser()
    conf.read_string(text)
    options = dict(conf["options"])
    name = clone_name(result.review_id)
    admin = options.pop("admin_passwd")
    assert len(admin) >= 24 and admin != "role-secret-pw"
    assert options == {
        "db_host": "columba-pg",
        "db_port": "5432",
        "db_user": name,
        "db_password": "role-secret-pw",
        "db_name": name,
        "list_db": "False",
        "addons_path": "/stack/odoo/addons,/review/pr,/stack/x/site-swapped",
        "data_dir": "/review/odoo-data",
        "http_interface": "127.0.0.1",
        "http_port": "8069",
        "workers": "0",
        "max_cron_threads": "0",
        "without_demo": "all",
        "server_wide_modules": "base,web",
        "limit_time_cpu": "0",
        "limit_time_real": "0",
        "limit_memory_hard": "0",
        "limit_memory_soft": "0",
        "connect_fake": "True",
        "log_level": "info",
    }
    assert "dbfilter" not in text and "columba" not in options["db_user"]
    assert json.loads((root / "handover" / "db.json").read_text()) == {
        "host": "columba-pg",
        "port": 5432,
        "dbname": name,
        "user": name,
        "password": "role-secret-pw",
    }
    mode = 0o600 if os.getuid() == launcher.CONTAINER_UID else 0o644
    for f in ("odoo.conf", "db.json", "plan.json", "expected.json", "deadline", "go"):
        assert (root / "handover" / f).stat().st_mode & 0o777 == mode


def test_the_catch_up_config_puts_the_base_in_place_of_the_head(world):
    result = world.launch()
    handed = result.frozen.dir.parent / "handover"
    conf, catch_up = configparser.RawConfigParser(), configparser.RawConfigParser()
    conf.read(handed / "odoo.conf")
    catch_up.read(handed / "odoo-catch-up.conf")
    head, base = dict(conf["options"]), dict(catch_up["options"])
    assert (
        base.pop("addons_path")
        == "/stack/odoo/addons,/review/base,/stack/x/site-swapped"
    )
    assert (
        head.pop("addons_path") == "/stack/odoo/addons,/review/pr,/stack/x/site-swapped"
    )
    assert base == head  # the clone, its role, the admin password
    mode = 0o600 if os.getuid() == launcher.CONTAINER_UID else 0o644
    assert (handed / "odoo-catch-up.conf").stat().st_mode & 0o777 == mode


def test_the_deadline_and_the_proxy_token_lifetime(world, config):
    tokens = FakeTokens()
    before = datetime.now(UTC)
    result = world.launch(tokens=tokens)
    after = datetime.now(UTC)
    minutes = config.review.timeout_minutes + config.e2e.timeout_minutes
    assert tokens.issued == [(result.review_id, 2.0, (minutes + 15) * 60)]
    text = (result.frozen.dir.parent / "handover" / "deadline").read_text().strip()
    deadline = datetime.fromisoformat(text)
    span = timedelta(minutes=minutes)
    assert before + span - timedelta(seconds=1) <= deadline <= after + span


def test_e2e_mounts_memory_and_job(world, remote, config):
    result = world.launch()
    args = world.docker.args
    root = result.frozen.dir.parent
    assert args[args.index("--memory") + 1] == "12g"
    found = mounts(args)
    assert found["/stack"] == (str(config.e2e.stack_dir.resolve()), True)
    assert found["/review/pr"] == (str(root / "pr"), True)
    assert found["/review/handover"] == (str(root / "handover"), True)
    assert found["/review/evidence"] == (str(root / "evidence"), False)
    assert found["/review/odoo-data"] == (str(root / "odoo-data"), False)
    job = json.loads((root / "job.json").read_text())
    assert job["e2e"] is True and job["dataset"] == "anonymized"
    # The read-only tree is the PR merged into its base (story 2.8),
    # independent of head/.
    parents = git("rev-list", "--parents", "-n", "1", "HEAD", cwd=root / "pr")
    assert parents.split()[1:] == [remote.base_sha, remote.head_sha]
    assert not (root / "pr" / ".git" / "objects" / "info" / "alternates").exists()


def test_the_phase_timeline(world, state):
    result = world.launch()
    rows = phase_rows(state, result.review_id)
    assert rows == [
        ("prepare", None, "ok"),
        ("review", None, "ok"),
        ("handover", None, "ok"),
        ("clone", None, "ok"),
        ("cleanup", None, "ok"),
        ("upgrade", None, "ok"),
        ("odoo_start", None, "ok"),
    ]
    # The bogus line and the controller phase from the container are refused.
    times = state.db.execute(
        "SELECT started_at, finished_at FROM phases WHERE review_id = ?"
        " AND phase IN ('prepare', 'review', 'handover', 'clone', 'cleanup')",
        (result.review_id,),
    ).fetchall()
    assert all(s and f and s <= f for s, f in times)


# D5: every failure path


@pytest.mark.parametrize("step", ["clone", "addons_path", "revoke", "connect"])
def test_a_failed_hand_over_step_aborts_and_drops_the_clone(
    world, remote, config, fake, step
):
    kw = {}
    if step == "clone":
        world.pg.fail_create = True
    elif step == "addons_path":

        def broken(cfg, repo):
            raise RuntimeError("no stack")

        kw["e2e_deps"] = deps(world.pg, paths=broken)
    elif step == "revoke":
        fake.on("DELETE", "/installation/token", 403)
    elif step == "connect":
        world.docker.fail_connect = True
    result = world.launch(**kw)
    root = result.frozen.dir.parent
    assert (root / "handover" / "abort").exists()
    assert not (root / "handover" / "go").exists()
    assert "phase B" not in world.events
    assert result.handed_over
    if step == "revoke":  # still not revocable at the end
        assert "github_token_not_revoked" in result.cleanup
    else:
        assert result.outcome == "ok"
    assert frozen(result, "e2e.json")["blocked"] == "handover_failed"
    assert world.events[-1] == "drop"  # the clone is dropped on every path
    if step != "connect":
        assert world.docker.connected == []
    if step == "clone":
        assert world.pg.created == []


def test_invalid_findings_at_the_freeze(world, remote):
    world.docker.phase_a = {
        "findings.json": findings(remote, head_sha="c" * 40),
        "e2e-plan.json": plan(remote),
    }
    result = world.launch()
    assert (result.outcome, result.error) == ("invalid_findings", "findings_invalid")
    assert frozen(result, "e2e.json")["blocked"] == "findings_invalid"
    assert world.events == []  # no clone
    assert (result.frozen.dir.parent / "handover" / "abort").exists()


def test_an_invalid_plan_at_the_freeze(world, remote):
    world.docker.phase_a = {
        "findings.json": findings(remote),
        "e2e-plan.json": plan(remote, head_sha="c" * 40),
    }
    result = world.launch()
    assert result.outcome == "ok"
    assert frozen(result, "e2e.json")["blocked"] == "plan_invalid"
    assert world.events == []


def test_no_module_and_no_case_is_not_applicable(world, remote, config, app, state):  # noqa: F811
    # The README-only change of an earlier commit: no module, nothing planned.
    world.docker.phase_a = {
        "findings.json": findings(remote),
        "e2e-plan.json": plan(remote, tours=[], browser=[]),
    }
    original = handover.inventory.changed_paths
    handover.inventory.changed_paths = lambda *a: ["README.md"]
    try:
        result = world.launch()
    finally:
        handover.inventory.changed_paths = original
    assert result.outcome == "ok"
    assert frozen(result, "e2e.json") == {
        "enabled": True,
        "dataset": "anonymized",
        "blocked": None,
        "not_applicable": "no_module_no_case",
        "template_age_days": 3.2,
        "base_ref": "18.0",
        "base_sha": remote.base_sha,
    }
    assert world.events == []
    root = result.frozen.dir.parent
    assert (root / "handover" / "abort").exists()
    assert ("handover", None, "skipped") in phase_rows(state, result.review_id)


def test_the_catch_up_list_in_the_inventory(world, config):
    # Production runs an older hr_switzerland than the stack's 18.0 branch,
    # and has a module the stack no longer holds.
    sub = config.e2e.stack_dir / "addons-compassion-switzerland" / "hr"
    (sub / "hr_switzerland").mkdir(parents=True)
    (sub / "hr_switzerland" / "__manifest__.py").write_text("{'version': '1.2.0'}")
    world.pg.installed.update(hr_switzerland="18.0.1.0.3", old_module="18.0.1.0")
    result = world.launch()
    expected = frozen(result, "expected.json")
    assert expected["catch_up"] == ["hr_switzerland"]
    assert expected["missing_in_stack"] == ["old_module"]
    assert expected["upgrade"] == ["website_crm_request"]
    root = result.frozen.dir.parent
    assert json.loads((root / "handover" / "expected.json").read_text()) == expected


def test_modules_not_installed_in_production_are_not_applicable(world, remote, state):
    # The PR changes only a module production has not installed, and plans
    # nothing: no test on this copy.
    world.docker.phase_a = {
        "findings.json": findings(remote),
        "e2e-plan.json": plan(remote, tours=[], browser=[]),
    }
    world.pg.installed = {}
    original = handover.inventory.changed_paths
    handover.inventory.changed_paths = lambda *a: ["website_crm_request/x.py"]
    try:
        result = world.launch()
    finally:
        handover.inventory.changed_paths = original
    assert result.outcome == "ok"
    e2e = frozen(result, "e2e.json")
    assert (e2e["blocked"], e2e["not_applicable"]) == (None, "modules_not_installed")
    expected = frozen(result, "expected.json")
    assert (expected["upgrade"], expected["not_installed"]) == (
        [],
        ["website_crm_request"],
    )
    assert world.events[:3] == ["clone", "modules", "drop"]
    assert "connect" not in world.events and "phase B" not in world.events
    assert (result.frozen.dir.parent / "handover" / "abort").exists()
    assert ("handover", None, "skipped") in phase_rows(state, result.review_id)


def test_a_module_not_installed_with_cases_planned_still_runs(world, remote):
    world.pg.installed = {}
    result = world.launch()
    expected = frozen(result, "expected.json")
    assert expected["not_installed"] == ["website_crm_request"]
    assert expected["upgrade"] == [] and expected["install"] == ["new_module"]
    assert frozen(result, "e2e.json")["not_applicable"] is None
    assert "phase B" in world.events


def test_no_hand_over_asked_means_the_plan_was_invalid(world, remote):
    world.docker.phase_a = {"findings.json": findings(remote)}

    def no_ask(self, cid, log=None):
        out = Path(mounts(self.args)["/review/out"][0])
        self.steps = [
            lambda: (out / "findings.json").write_text(json.dumps(findings(remote)))
        ]
        return FakeDocker.start(self, cid, log)

    world.docker.start = no_ask.__get__(world.docker)
    result = world.launch()
    assert (result.outcome, result.handed_over) == ("ok", False)
    assert frozen(result, "e2e.json")["blocked"] == "plan_invalid"
    assert world.events == []


@pytest.mark.parametrize(
    ("upgrade", "server", "blocked"),
    [
        ("failed", "not_run", "upgrade_failed"),
        ("timeout", "not_run", "upgrade_timeout"),
        ("catch_up_failed", "not_run", "catch_up_failed"),
        ("ok", "failed", "server_failed"),
        ("ok", "ok", None),
    ],
)
def test_setup_failures_from_cases_json(world, remote, upgrade, server, blocked):
    world.docker.phase_b = default_phase_b(remote, upgrade, server)
    if upgrade == "catch_up_failed":
        setup = world.docker.phase_b["cases.json"]["setup"]
        setup.update(catch_up="failed", upgrade="not_run")
    result = world.launch()
    assert result.outcome == "ok"
    assert frozen(result, "e2e.json")["blocked"] == blocked


def test_the_total_deadline_after_go_is_phase_b_timeout(world, config):
    world.docker.after = [None] * 100_000  # the container never exits
    result = world.launch()
    assert (result.outcome, result.error) == ("ok", None)
    assert frozen(result, "e2e.json")["blocked"] == "phase_b_timeout"
    assert world.events[-1] == "drop"


def test_phase_a_keeps_its_own_timeout(world, config):
    def never(self, cid, log=None):
        self.steps = [None] * 100_000
        return FakeDocker.start(self, cid, log)

    world.docker.start = never.__get__(world.docker)
    result = world.launch()
    assert (result.outcome, result.error) == ("error", "timeout")
    assert world.events == []


def test_a_stop_after_go_publishes_phase_a_with_interrupted(world):
    def should_stop():
        return "exhausted" if "phase B" in world.events else None

    world.docker.after = [None] * 50
    result = world.launch(should_stop=should_stop)
    assert (result.outcome, result.handed_over) == ("ok", True)
    assert frozen(result, "e2e.json")["blocked"] == "phase_b_interrupted"
    assert world.events[-1] == "drop"


def test_ctrl_c_after_go_still_drops_the_clone(world):
    world.docker.after = [KeyboardInterrupt()]
    with pytest.raises(KeyboardInterrupt):
        world.launch()
    assert world.events[-1] == "drop"
    assert world.docker.live == {}


def test_a_template_swapped_before_the_clone_aborts(world):
    world.pg.oids = [9999]  # not the approved template's OID
    result = world.launch()
    assert frozen(result, "e2e.json")["blocked"] == "handover_failed"
    assert world.events[:2] == ["clone", "drop"] and "connect" not in world.events
    assert not (result.frozen.dir.parent / "handover" / "go").exists()
    assert not (result.frozen.dir.parent / "handover" / "db.json").exists()


def test_no_approved_oid_blocks_e2e(config):
    e2e_deps = launcher.E2EDeps(None, status(oid=None), addons_path)
    start = launcher.decide_e2e(config, object(), e2e_deps)
    assert (start.runs, start.blocked) == (False, "template_missing")


def test_the_oid_comes_from_the_status_in_one_lookup(config):
    """The label, the age and the identity are read from one approved row:
    a promotion in between cannot pair an old label with a new OID."""
    calls = []

    def template_status(state, cfg):
        calls.append(1)
        return status(dataset="fixture", oid=77)(state, cfg)

    start = launcher.decide_e2e(
        config, object(), launcher.E2EDeps(None, template_status, addons_path)
    )
    assert (start.runs, start.dataset, start.template_oid) == (True, "fixture", 77)
    assert calls == [1]
    assert not hasattr(launcher.E2EDeps, "approved_oid")


def test_timing_failures_never_skip_the_cleanup(world, monkeypatch, caplog):
    def broken(*args, **kwargs):
        raise RuntimeError("database is locked")

    monkeypatch.setattr(phases, "record", broken)
    monkeypatch.setattr(phases, "finish", broken)
    result = world.launch()
    assert result.outcome == "ok"
    assert world.events[-1] == "drop"
    assert world.docker.live == {}
    assert "not timed" in caplog.text


def test_a_clone_not_dropped_is_reported(world):
    world.pg.fail_drop = True
    result = world.launch()
    assert result.outcome == "ok"
    assert result.cleanup == ("clone_not_dropped",)


# D1: when E2E runs


@pytest.mark.parametrize("reason", ["template_missing", "template_too_old"])
def test_an_unusable_template_runs_the_e1_review(world, remote, config, reason):
    tokens = FakeTokens()
    e2e_deps = deps(world.pg, status(False, reason, None, 40.0))
    docker = FakeDocker()

    def start(cid, log=None):
        out = Path(mounts(docker.args)["/review/out"][0])
        docker.steps = [
            lambda: (out / "findings.json").write_text(json.dumps(findings(remote)))
        ]
        return FakeDocker.start(docker, cid, log)

    docker.start = start
    result = launcher.launch(
        pull_head(remote),
        config,
        app=world.app,
        tokens=tokens,
        reader_token="reader",
        context7_key="c7",
        on_progress=lambda s: None,
        docker=docker,
        remote_url=remote.url,
        clock=Clock(),
        sleep=lambda s: None,
        state=SimpleNamespace(db=None),
        e2e_deps=e2e_deps,
    )
    assert result.outcome == "ok"
    assert frozen(result, "e2e.json") == {
        "enabled": True,
        "dataset": None,
        "blocked": reason,
        "not_applicable": None,
        "template_age_days": 40.0,
        "base_ref": "18.0",
        "base_sha": remote.base_sha,
    }
    found = mounts(docker.args)
    assert "/stack" not in found and "/review/handover" not in found
    assert docker.args[docker.args.index("--memory") + 1] == config.review.memory
    job = json.loads((result.frozen.dir.parent / "job.json").read_text())
    assert "e2e" not in job
    assert tokens.issued[0][2] == (config.review.timeout_minutes + 15) * 60


def test_e2e_disabled_is_e1_with_a_disabled_status(world, remote, config):
    off = dataclasses.replace(
        config, e2e=dataclasses.replace(config.e2e, enabled=False)
    )
    docker = FakeDocker()

    def start(cid, log=None):
        out = Path(mounts(docker.args)["/review/out"][0])
        docker.steps = [
            lambda: (out / "findings.json").write_text(json.dumps(findings(remote)))
        ]
        return FakeDocker.start(docker, cid, log)

    docker.start = start
    result = launcher.launch(
        pull_head(remote),
        off,
        app=world.app,
        tokens=FakeTokens(),
        reader_token="reader",
        context7_key="c7",
        on_progress=lambda s: None,
        docker=docker,
        remote_url=remote.url,
        clock=Clock(),
        sleep=lambda s: None,
    )
    assert result.outcome == "ok"
    assert frozen(result, "e2e.json") == {"enabled": False}
    assert set(result.frozen.files) == {"findings.json", "e2e.json"}


def test_e2e_enabled_without_a_state_refuses_before_issuance(remote, config, app):  # noqa: F811
    with pytest.raises(launcher.LaunchError) as raised:
        launcher.launch(
            pull_head(remote),
            config,
            app=app,
            tokens=FakeTokens(),
            reader_token="reader",
            context7_key="c7",
            on_progress=lambda s: None,
            docker=FakeDocker(),
            remote_url=remote.url,
            e2e_deps=deps(None),
        )
    assert raised.value.before_issuance


def test_a_template_status_that_fails_blocks_e2e_only(config):
    def broken(state, cfg):
        raise RuntimeError("docker exec failed")

    start = launcher.decide_e2e(config, object(), deps(None, broken))
    assert (start.enabled, start.runs, start.blocked) == (
        True,
        False,
        "template_missing",
    )


def test_a_missing_stack_stops_before_issuance(remote, config, app, state):  # noqa: F811
    gone = dataclasses.replace(
        config, e2e=dataclasses.replace(config.e2e, stack_dir=Path("/no/stack"))
    )
    with pytest.raises(launcher.LaunchError) as raised:
        do_launch(remote, gone, app, state, FakeDocker(), FakePg(Events()))
    assert raised.value.before_issuance


def test_a_partially_synced_stack_stops_before_issuance(remote, config, app, state):  # noqa: F811
    (config.e2e.stack_dir / "revisions.json").unlink()  # the sync failed midway
    with pytest.raises(launcher.LaunchError, match="revisions.json") as raised:
        do_launch(remote, config, app, state, FakeDocker(), FakePg(Events()))
    assert raised.value.before_issuance


# D7 and D8: events, orphans


def test_import_events_counts_refused_lines(state, tmp_path, caplog):
    path = tmp_path / "phases.jsonl"
    t = "2026-11-25T10:00:00.000+00:00"
    path.write_text(
        phases.event_line(phases.Event("tour", t, t, "pass", "T1.test_a"))
        + '{"phase": "tour", "started_at": "SECRET VALUE"}\n'
        + phases.event_line(phases.Event("publish", t, t, "ok"))
    )
    assert handover.import_events(state.db, "r1", path) == 1
    assert "2 phase events refused" in caplog.text
    assert "SECRET" not in caplog.text


def test_drop_orphans_drops_what_postgres_lists(caplog):
    class Pg(FakePg):
        def drop_clone(self, name):
            if name == "cr_bad":
                raise RuntimeError("busy")
            super().drop_clone(name)

    pg = Pg(Events())
    pg.orphans = ["cr_old", "cr_bad"]
    assert handover.drop_orphans(pg, {"live"}) == ["cr_old"]
    assert pg.dropped == ["cr_old"]
    assert "cr_bad not dropped" in caplog.text


def test_outcome_reads_only_the_setup_enums(tmp_path):
    cases = tmp_path / "cases.json"
    h = SimpleNamespace(blocked=None, go=True)

    def blocked(setup):
        cases.write_text(json.dumps({"setup": setup}))
        return handover.outcome_after_run(h, ended="exited", exit_code=0, cases=cases)

    assert blocked({"upgrade": "SECRET", "server": "failed"}) is None
    assert blocked({"upgrade": "ok", "server": "SECRET"}) == "server_failed"
    assert blocked({"upgrade": "failed", "server": "not_run"}) == "upgrade_failed"
    assert blocked({"upgrade": "timeout", "server": "not_run"}) == "upgrade_timeout"
    assert blocked({"upgrade": "ok", "server": "timeout"}) == "server_failed"
    # Story 2.8 D6: listening, but answering only server errors.
    assert blocked({"upgrade": "ok", "server": "error"}) == "server_error"
    assert blocked({"upgrade": "error", "server": "ok"}) is None  # not a step value
    # A step never reached is an incomplete run, not that step's failure.
    assert blocked({"upgrade": "not_run", "server": "not_run"}) == (
        "phase_b_interrupted"
    )
    assert blocked({"upgrade": "ok", "server": "not_run"}) == "phase_b_interrupted"
    # Story 2.7: the catch-up's failure is the environment's.
    for step in ("failed", "timeout"):
        setup = {"catch_up": step, "upgrade": "not_run", "server": "not_run"}
        assert blocked(setup) == "catch_up_failed"
    setup = {"catch_up": "ok", "upgrade": "failed", "server": "not_run"}
    assert blocked(setup) == "upgrade_failed"
    cases.write_text("not json")
    assert (
        handover.outcome_after_run(h, ended="exited", exit_code=0, cases=cases) is None
    )
    assert (
        handover.outcome_after_run(h, ended="exited", exit_code=137, cases=cases)
        == "phase_b_interrupted"
    )


@pytest.mark.parametrize(
    ("e2e", "expected"),
    [
        ("cutoff", "phase_b_timeout"),
        ("go", "phase_b_interrupted"),
        (None, "phase_b_interrupted"),
    ],
)
def test_a_server_never_reached_after_the_cutoff_is_a_timeout(tmp_path, e2e, expected):
    cases, run = tmp_path / "cases.json", tmp_path / "run.json"
    cases.write_text(json.dumps({"setup": {"upgrade": "ok", "server": "not_run"}}))
    run.write_text(json.dumps({"e2e": e2e}) if e2e else "not json")
    h = SimpleNamespace(blocked=None, go=True)
    found = handover.outcome_after_run(
        h, ended="exited", exit_code=0, cases=cases, run=run
    )
    assert found == expected


def test_the_launcher_reports_a_cutoff_as_phase_b_timeout(world, remote):
    phase_b = default_phase_b(remote, "ok", "not_run")
    phase_b["run.json"] = {"outcome": "ok", "e2e": "cutoff"}
    world.docker.phase_b = phase_b
    result = world.launch()
    assert result.outcome == "ok"
    assert frozen(result, "e2e.json")["blocked"] == "phase_b_timeout"


def test_a_multiline_config_value_is_refused(config):
    db = ReviewDb("cr_x", "cr_x", "pw\nworkers = 8", "h", 1)
    with pytest.raises(handover.HandoverError):
        handover.odoo_conf(config, db, "/stack", "admin")


def test_odoo_conf_in_both_connect_modes(config):
    """Story 5.2 D5."""
    db = ReviewDb("cr_x", "cr_x", "pw", "h", 1)

    def options(**kw):
        conf = configparser.RawConfigParser()
        conf.read_string(handover.odoo_conf(config, db, "/stack", "admin", **kw))
        return dict(conf["options"])

    faked = options()
    assert faked["connect_fake"] == "True"
    assert "connect_url" not in faked and "connect_token_server" not in faked
    staged = options(connect=("http://p/t/tok/connect/", "http://p/t/tok/token"))
    assert staged["connect_fake"] == "False"
    assert staged["connect_url"] == "http://p/t/tok/connect/"
    assert staged["connect_token_server"] == "http://p/t/tok/token"
    assert {k: v for k, v in staged.items() if not k.startswith("connect")} == {
        k: v for k, v in faked.items() if not k.startswith("connect")
    }


# --- story 3.2: phase B again, and the GitHub token at the hand-over -------


def killed_after_go(world, remote):
    """A first attempt whose controller died during phase B: the review
    directory as it stays (frozen phase A, no e2e.json, phase B's leftovers
    in out/, evidence and handover)."""
    result = world.launch(review_id="claim-1")
    root = result.frozen.dir.parent
    for name in ("e2e.json", "cases.json", "run.json", "phases.jsonl"):
        (root / "frozen" / name).unlink(missing_ok=True)
    (root / "evidence" / "seen.png").write_text("from the clone")
    return root


def test_phase_b_runs_again_from_the_frozen_phase_a_without_github(
    world,
    remote,
    config,
    app,  # noqa: F811
):
    """D5.1 and D6: the same directory, phase A's frozen files as they are
    (never out/ again), a fresh clone, no GitHub token, an empty out/."""
    root = killed_after_go(world, remote)
    minted = len(app.bodies)
    world.events.clear()
    world.docker.phase_a = {
        "findings.json": findings(remote, summary="rewritten after the data"),
        "e2e-plan.json": plan(remote, tours=[]),
    }
    seen_out = []
    real_start = world.docker.start

    def start(cid, log=None):
        out = Path(mounts(world.docker.args)["/review/out"][0])
        seen_out.append(sorted(p.name for p in out.iterdir()))
        return real_start(cid, log)

    world.docker.start = start
    result = world.launch(
        review_id="claim-1", resume=launcher.Resume("phase_b", root, None)
    )
    assert (result.outcome, result.handed_over) == ("ok", True)
    assert result.frozen.dir.parent == root
    assert seen_out == [[]]  # out/ empty when the container starts
    assert len(app.bodies) == minted  # no GitHub token for phase B only
    assert (root / "github" / "token").read_text() == ""
    assert world.events == ["clone", "modules", "connect", "phase B", "drop"]
    # the frozen phase A stands: not what the container wrote this time
    assert frozen(result, "findings.json")["summary"] == SAMPLE["summary"]
    assert frozen(result, "e2e-plan.json") == plan(remote)
    assert frozen(result, "e2e.json")["blocked"] is None
    assert not (root / "evidence" / "seen.png").exists()
    job = json.loads((root / "job.json").read_text())
    assert (job["phase"], job["e2e"]) == ("B", True)


def test_phase_b_that_cannot_run_publishes_phase_a_with_nothing_issued(
    world,
    remote,
    config,
    app,  # noqa: F811
):
    root = killed_after_go(world, remote)
    minted, tokens = len(app.bodies), FakeTokens()
    result = world.launch(
        review_id="claim-1",
        resume=launcher.Resume("phase_b", root, None),
        tokens=tokens,
        e2e_deps=deps(world.pg, status(False, "template_too_old", None, 40.0)),
    )
    assert (result.outcome, result.handed_over) == ("ok", True)
    assert tokens.issued == [] and len(app.bodies) == minted
    assert result.secrets == ("c7",)  # the guard still checks the Context7 key
    assert frozen(result, "findings.json")["summary"] == SAMPLE["summary"]
    assert frozen(result, "e2e.json") == {
        "enabled": True,
        "dataset": "anonymized",
        "blocked": "phase_b_interrupted",
        "not_applicable": None,
        "template_age_days": None,
        "base_ref": "18.0",
        "base_sha": remote.base_sha,
    }


def test_a_finished_run_publishes_its_own_e2e_status(world, remote, config):
    """Killed while publishing: the run had ended, its status stands."""
    result = world.launch(review_id="claim-1")
    root = result.frozen.dir.parent
    before = frozen(result, "e2e.json")
    dirs = launcher.resumed_dirs(
        pull_head(remote), config, root, "claim-1", handover.DISABLED
    )
    again = launcher.frozen_result(dirs, secrets=("c7-key", None))
    assert again.outcome == "ok" and again.secrets == ("c7-key",)
    assert json.loads(again.frozen.files["e2e.json"].read_text()) == before
    assert "cases.json" in again.frozen.files


class TokenWatch(E2EDocker):
    """Records the token file when the hand-over connects the network."""

    def connect(self, network, cid):
        github = Path(mounts(self.args)["/review/github"][0]) / "token"
        self.at_connect = (github.read_text(), list(self.revoked))
        self.connected.append((network, cid))
        self.events.append("connect")


def test_renewal_stops_at_the_hand_over_and_every_token_is_revoked_once(
    world,
    remote,
    config,
    app,  # noqa: F811
    state,
):
    """D6: two tokens minted during a long phase A; the hand-over empties the
    file, then revokes both, before the network; none is renewed after."""
    docker = TokenWatch(remote, world.events)
    docker.revoked = app.revoked
    real_start = docker.start

    def start(cid, log=None):
        proc = real_start(cid, log)
        docker.proc.steps = [None] * (41 * 60) + docker.proc.steps + [None] * 3000
        return proc

    docker.start = start
    result = do_launch(remote, config, app, state, docker, world.pg)
    mints = [b for b in app.bodies if "metadata" in b.get("permissions", {})]
    assert len(mints) == 2  # at the start and at 40 minutes, none in phase B
    assert docker.at_connect == ("", app.revoked)
    assert len(app.revoked) == 2  # each once: at the renewal, at the hand-over
    gh = [s for s in result.secrets if s.startswith("ghs_")]
    assert len(gh) == 2


# Story 5.5 D7: the effective company contexts in expected.json

HINT = [{"path": "website_crm_request/models/request.py", "line": 1, "kind": "x"}]


def _contexts_run(world, remote, monkeypatch, triage, *, impact=None, tours=None):
    monkeypatch.setattr(launcher, "job_triage", lambda dirs: triage)
    data = findings(remote)
    if impact is None:
        data.pop("impact", None)
    else:
        data["impact"] = impact
    tour_items = tours or [
        {"id": "T1", "test": "/website_crm_request:TestCrm", "why": "x"}
    ]
    world.docker.phase_a = {
        "findings.json": data,
        "e2e-plan.json": plan(remote, tours=tour_items),
    }
    result = world.launch()
    expected = frozen(result, "expected.json")
    root = result.frozen.dir.parent
    assert json.loads((root / "handover" / "expected.json").read_text()) == expected
    return expected.get("contexts")


def test_contexts_kept_with_two_companies_and_a_hint(world, remote, monkeypatch):
    tours = [
        {
            "id": "T1",
            "test": "/website_crm_request:TestCrm",
            "why": "x",
            "contexts": ["both_pl", "both_ch"],
        }
    ]
    found = _contexts_run(
        world, remote, monkeypatch, {"companies": 2, "mc_hints": HINT}, tours=tours
    )
    assert found == {
        "T1": {"runs": ["both_pl", "both_ch"], "dropped": {}},
        "B1": {"runs": ["ch_only", "pl_only"], "dropped": {}},
    }


def test_a_frozen_affected_ch_pl_row_keeps_contexts_without_hints(
    world, remote, monkeypatch
):
    impact = [{"instance": "ch_pl", "expected": "affected", "why": "x"}]
    found = _contexts_run(
        world, remote, monkeypatch, {"companies": 2, "mc_hints": []}, impact=impact
    )
    assert found == {"B1": {"runs": ["ch_only", "pl_only"], "dropped": {}}}


@pytest.mark.parametrize(
    "triage, impact, reason",
    [
        ({"companies": 1, "mc_hints": HINT}, None, "not_multi_company"),
        ({"companies": None, "mc_hints": HINT}, None, "not_multi_company"),
        (None, None, "not_multi_company"),
        ({"companies": 2, "mc_hints": []}, None, "no_company_hint"),
        (
            {"companies": 2, "mc_hints": []},
            [{"instance": "ch_pl", "expected": "not_affected", "why": "x"}],
            "no_company_hint",
        ),
        (
            {"companies": 2, "mc_hints": []},
            [{"instance": "nordic", "expected": "affected", "why": "x"}],
            "no_company_hint",
        ),
    ],
)
def test_contexts_dropped_below_two_companies_or_without_a_hint(
    world, remote, monkeypatch, caplog, triage, impact, reason
):
    caplog.set_level("INFO", logger="columba.controller.handover")
    found = _contexts_run(world, remote, monkeypatch, triage, impact=impact)
    assert found == {
        "B1": {"runs": [], "dropped": {"ch_only": reason, "pl_only": reason}}
    }
    assert f"B1 runs without context pl_only ({reason})" in caplog.text


def test_a_plan_without_contexts_writes_no_contexts_map(world, remote, monkeypatch):
    monkeypatch.setattr(
        launcher, "job_triage", lambda dirs: {"companies": 2, "mc_hints": HINT}
    )
    browser = [{k: v for k, v in PLAN["browser"][0].items() if k != "contexts"}]
    world.docker.phase_a = {
        "findings.json": findings(remote),
        "e2e-plan.json": plan(remote, browser=browser, schema_version=1),
    }
    result = world.launch()
    assert "contexts" not in frozen(result, "expected.json")


def test_more_than_eight_browser_runs_is_an_invalid_plan(world, remote, tmp_path):
    """D2: checks times contexts, at most 8, as a seventh check is refused."""
    check = PLAN["browser"][0]
    four = [
        {**check, "id": f"B{n}", "contexts": ["ch_only", "pl_only"]}
        for n in (1, 2, 3, 4)
    ]
    path = tmp_path / "plan-check.json"
    path.write_text(json.dumps(plan(remote, browser=four)))
    assert launcher.check_plan_file(path, remote.head_sha) == ()
    five = [*four, {**check, "id": "B5", "contexts": []}]
    path.write_text(json.dumps(plan(remote, browser=five)))
    assert launcher.check_plan_file(path, remote.head_sha) == (
        "e2e-plan.json asks for more than 8 browser runs",
    )
    world.docker.phase_a = {
        "findings.json": findings(remote),
        "e2e-plan.json": plan(remote, browser=five),
    }
    result = world.launch()
    assert frozen(result, "e2e.json")["blocked"] == "plan_invalid"
    assert world.events == []


# Story 5.2: staging Connect through the host proxy


class FakeStaging:
    """The controller's staging proxy as the hand-over sees it: its window
    (the real one) and its URLs."""

    def __init__(self, events):
        self.window = staging.Window()
        self.events = events
        opened, closed = self.window.open, self.window.close

        def open_(review_id):
            events.append("staging open")
            opened(review_id)

        def close(review_id):
            if self.window.is_open(review_id):
                events.append("staging closed")
            closed(review_id)

        self.window.open, self.window.close = open_, close

    def urls(self, token):
        return f"http://proxy/t/{token}/connect/", f"http://proxy/t/{token}/token"


@pytest.fixture
def with_staging(world):
    world.staging = FakeStaging(world.events)
    world.docker.staging = world.staging
    return world


def test_staging_wires_the_clone_and_opens_only_for_phase_b(with_staging, config):
    world = with_staging
    tokens = launcher_tokens()
    result = world.launch(staging=world.staging, tokens=tokens)
    assert result.outcome == "ok"
    assert world.events == [
        "clone",
        "modules",
        "dummies",
        "connect",
        "staging open",
        "phase B",
        "staging closed",
        "drop",
    ]
    assert world.docker.staging_open_in_b is True
    assert not world.staging.window.is_open(result.review_id)
    name = clone_name(result.review_id)
    assert world.pg.parameters == {
        name: {
            "message_center_compassion.connect_api_key": "columba-dummy",
            "message_center_compassion.connect_client": "columba-dummy",
            "message_center_compassion.connect_secret": "columba-dummy",
        }
    }
    root = result.frozen.dir.parent
    token = tokens.live_token
    for conf_name in ("odoo.conf", "odoo-catch-up.conf"):
        conf = configparser.RawConfigParser()
        conf.read(root / "handover" / conf_name)
        options = conf["options"]
        assert options["connect_url"] == f"http://proxy/t/{token}/connect/"
        assert options["connect_token_server"] == f"http://proxy/t/{token}/token"
        assert options["connect_fake"] == "False"
    wiring = {
        "staging": "staging",
        "payments": {"payu": None, "postfinance": None},
    }
    assert json.loads((root / "handover" / "wiring.json").read_text()) == wiring
    assert frozen(result, "e2e.json")["wiring"] == wiring


def test_without_staging_connect_stays_faked(world):
    result = world.launch()
    root = result.frozen.dir.parent
    conf = configparser.RawConfigParser()
    conf.read(root / "handover" / "odoo.conf")
    assert conf["options"]["connect_fake"] == "True"
    assert "connect_url" not in conf["options"]
    assert json.loads((root / "handover" / "wiring.json").read_text()) == {
        "staging": "connect_fake",
        "payments": {"payu": None, "postfinance": None},
    }
    assert world.pg.parameters == {}


@pytest.mark.parametrize("step", ["revoke", "connect"])
def test_staging_stays_closed_when_phase_b_does_not_start(with_staging, fake, step):
    world = with_staging
    kw = {}
    if step == "revoke":
        fake.on("DELETE", "/installation/token", 403)
    else:
        world.docker.fail_connect = True
    result = world.launch(staging=world.staging, **kw)
    assert "staging open" not in world.events
    assert "phase B" not in world.events
    assert not world.staging.window.is_open(result.review_id)


def test_staging_closes_when_phase_b_is_killed(with_staging):
    world = with_staging
    world.docker.after = [KeyboardInterrupt()]
    with pytest.raises(KeyboardInterrupt):
        world.launch(staging=world.staging)
    assert world.events.index("staging closed") > world.events.index("phase B")
    assert world.staging.window._open == {}


def test_staging_closes_at_the_phase_b_timeout(with_staging, config):
    world = with_staging
    world.docker.after = [None] * 10_000
    result = world.launch(staging=world.staging)
    assert frozen(result, "e2e.json")["blocked"] == "phase_b_timeout"
    assert "staging closed" in world.events
    assert world.staging.window._open == {}


def test_a_failure_after_the_window_opened_closes_it(with_staging, monkeypatch):
    world = with_staging
    real = handover._write

    def write(path, text, mode):
        if path.name == "go":
            raise OSError("disk full")
        real(path, text, mode)

    monkeypatch.setattr(handover, "_write", write)
    result = world.launch(staging=world.staging)
    assert frozen(result, "e2e.json")["blocked"] == "handover_failed"
    assert world.events.count("staging open") == 1
    assert "staging closed" in world.events
    assert world.staging.window._open == {}


# Story 5.3: PayU's public sandbox at the hand-over


def install(world, *modules):
    """Production has these modules installed, so the clone does."""
    world.pg.installed = {
        **world.pg.installed,
        **{name: "18.0.1.0" for name in modules},
    }


def handover_wiring(result):
    root = result.frozen.dir.parent
    return json.loads((root / "handover" / "wiring.json").read_text())


def test_payu_sandbox_is_wired_when_its_module_is_installed(world):
    install(world, handover.PAYU_MODULE, handover.POSTFINANCE_MODULE)

    result = world.launch()

    assert (result.outcome, result.error) == ("ok", None)
    # On the clone, after it was made.
    assert world.events.index("payu") > world.events.index("clone")
    db, values = world.pg.payu_calls[0]
    assert db == clone_name(result.review_id)
    assert values == handover.PAYU_SANDBOX_POS
    wiring = handover_wiring(result)
    assert wiring["payments"] == {"payu": "sandbox", "postfinance": "no_credentials"}
    assert frozen(result, "e2e.json")["wiring"] == wiring


def test_postfinance_without_credentials_needs_no_payu(world):
    install(world, handover.POSTFINANCE_MODULE)

    result = world.launch()

    assert world.pg.payu_calls == []
    payments = handover_wiring(result)["payments"]
    assert payments == {"payu": None, "postfinance": "no_credentials"}


@pytest.mark.parametrize(
    "outcome",
    ["no_poland_company", "several_poland_companies", "no_payu_provider"],
)
def test_no_single_polish_company_sets_nothing_but_says_so(world, caplog, outcome):
    install(world, handover.PAYU_MODULE)
    world.pg.payu = outcome

    with caplog.at_level(logging.INFO, logger="columba.controller.handover"):
        result = world.launch()

    assert (result.outcome, result.error) == ("ok", None)
    payments = handover_wiring(result)["payments"]
    assert payments == {"payu": None, "postfinance": None}
    assert f"PayU sandbox not wired ({outcome})" in caplog.text


class _LiveTokens(FakeTokens):
    live_token = None

    def issue(self, review_id, **kw):
        token = super().issue(review_id, **kw)
        self.live_token = token
        return token


def launcher_tokens():
    return _LiveTokens()
