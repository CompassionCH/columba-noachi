"""`odoo-env test`'s execution and records against a real Odoo 18 (story
7.4b), on columba-pg with the review image.

Story 7.4a's runtime is not used: a small runtime here runs Odoo in the
review image the way `columba odoo-run` does, and `testing.run` drives it,
so the log parsing, the phases and the records are checked against Odoo 18's
own test runner. A probe module (invented, in a temporary directory mounted
as /review/pr) has at-install and post-install tests that pass, fail, error,
skip, and a class whose setUpClass fails.

Needs `columba-pg`, a synced stack and the review image with Odoo (as
test_odoo_run_e2e.py). Uses only `t74b_*` databases and roles, dropped at
the end.
"""

from __future__ import annotations

import argparse
import contextlib
import os
import secrets
import subprocess
from dataclasses import replace
from pathlib import Path

import pytest

from columba import config, phases, schemas, session
from columba.controller import odoo_run
from columba.controller.odoo_run import Request
from columba.runner import odoo_env
from columba.runner.odoo_env import testing

pytestmark = pytest.mark.e2e

ROLE = "t74b_build"
DB = "t74b_cs"
PG = "columba-pg"
MODULE = "t74b_probe"

MANIFEST = {"name": "t74b probe", "version": "18.0.1.0.0", "depends": ["base"]}
TESTS = """
from odoo.tests import TransactionCase, tagged


@tagged("at_install", "-post_install")
class TestProbeInstall(TransactionCase):
    def test_pass(self):
        self.assertTrue(self.env["res.partner"].search([], limit=1))

    def test_fail(self):
        self.assertEqual(len("ab"), 3)


@tagged("-at_install", "post_install")
class TestProbePost(TransactionCase):
    def test_pass(self):
        self.assertTrue(True)

    def test_error(self):
        {}["missing_key_17"]

    def test_skip(self):
        self.skipTest("not here")


@tagged("-at_install", "post_install")
class TestProbeBroken(TransactionCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        raise ValueError("no fixture 42")

    def test_never(self):
        pass
"""


def _ok(*cmd: str) -> bool:
    try:
        return subprocess.run(cmd, capture_output=True, timeout=60).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def _psql(sql: str) -> None:
    subprocess.run(
        ["docker", "exec", "-i", PG, "psql", "-U", "columba", "-q", "-d", "postgres",
         "-v", "ON_ERROR_STOP=1"],
        input=sql, text=True, capture_output=True, check=True,
    )  # fmt: skip


def _drop() -> None:
    _psql(f"DROP DATABASE IF EXISTS {DB} WITH (FORCE); DROP ROLE IF EXISTS {ROLE};")


class DockerRuntime:
    """Odoo in the review image, as `columba odoo-run` runs it; enough of
    story 7.4a's Runtime for `testing.run`."""

    def __init__(self, cfg, work: Path, password: Path, probe: Path):
        self.cfg, self.work, self.password, self.probe = cfg, work, password, probe
        self.env = {"limits": {"install_timeout_minutes": 20}}
        self.histories: list[dict] = []
        self.n = 0

    def odoo_argv(self, database, profile, args):
        req = Request(db=DB, pr_head=self.probe)
        conf = self.work / "odoo.conf"
        conf.write_text(odoo_run.odoo_conf(self.cfg, req, role=ROLE))
        conf.chmod(0o644)
        data = self.work / "data"
        data.mkdir(exist_ok=True)
        data.chmod(0o777)
        docker = odoo_run.docker_args(
            self.cfg,
            req,
            conf=conf,
            password=self.password,
            data_dir=data,
            shot_dir=None,
            name=f"t74b-{secrets.token_hex(3)}",
        )
        return ["docker", *docker, *args]

    def odoo_environ(self):
        return dict(os.environ)

    def log_path(self, command):
        self.n += 1
        return testing.EVIDENCE / "odoo" / f"{self.n}-{command}.log"

    def require(self, database, purpose):
        pass

    def changing(self, database, profile, holder):
        return contextlib.nullcontext()

    def using(self, database):
        return contextlib.nullcontext()

    def lease_port(self):
        return contextlib.nullcontext(self.cfg.e2e.http_ports[-1])

    def partition(self, database, profile, update, install):
        return list(install), list(update)

    def isolate(self, database, profile):
        pass

    def shas(self, profile):
        return {"compassion-website": "a" * 40}

    def history(self, record):
        self.histories.append(record)


@pytest.fixture(scope="module")
def runtime(tmp_path_factory):
    cfg = config.load("config/columba.yaml")
    image = os.environ.get("COLUMBA_TEST_IMAGE", cfg.review.image)
    if not _ok("docker", "exec", PG, "pg_isready", "-q"):
        pytest.skip("columba-pg is not running")
    if not (Path(cfg.e2e.stack_dir) / "odoo" / "odoo-bin").is_file():
        pytest.skip("no stack: run columba stack sync")
    has_odoo = ("--entrypoint", "test", image, "-x", "/opt/odoo/bin/python")
    if not _ok("docker", "run", "--rm", "--network", "none", *has_odoo):
        pytest.skip(f"{image} has no Odoo layer: run columba image-build")
    work = tmp_path_factory.mktemp("t74b")
    work.chmod(0o755)
    probe = work / "addons"
    (probe / MODULE / "tests").mkdir(parents=True)
    (probe / MODULE / "__init__.py").write_text("")
    (probe / MODULE / "__manifest__.py").write_text(repr(MANIFEST))
    (probe / MODULE / "tests" / "__init__.py").write_text("from . import test_probe\n")
    (probe / MODULE / "tests" / "test_probe.py").write_text(TESTS)
    for path in [probe, *probe.rglob("*")]:
        path.chmod(0o755 if path.is_dir() else 0o644)
    password = work / "password"
    secret = secrets.token_hex(24)
    password.write_text(secret)
    password.chmod(0o600)
    _drop()
    _psql(f"CREATE ROLE {ROLE} LOGIN CREATEDB PASSWORD '{secret}';")
    _psql(odoo_run.create_sql(DB, ROLE))
    cfg = replace(cfg, review=replace(cfg.review, image=image))
    try:
        yield DockerRuntime(cfg, work, password, probe)
    finally:
        _drop()


@pytest.fixture
def paths(tmp_path, monkeypatch):
    (tmp_path / "out").mkdir()
    monkeypatch.setattr(testing, "OUT", tmp_path / "out")
    monkeypatch.setattr(testing, "STATE_DIR", tmp_path / "state")
    monkeypatch.setattr(testing, "EVIDENCE", tmp_path / "evidence")
    return tmp_path


def args(*modules: str) -> argparse.Namespace:
    return argparse.Namespace(
        command="test",
        database="scratch",
        code="pr",
        tags=f"/{MODULE}",
        update=[],
        install=list(modules),
        holder=None,
    )


def records(out: Path):
    found, problems = schemas.read_jsonl(
        session.TESTS, (out / session.TESTS).read_bytes()
    )
    assert problems == []
    return found


def outcomes(found):
    return {
        (r["class"], r["method"]): (r["outcome"], r["phase"])
        for r in found
        if r["record"] == "method"
    }


def test_install_then_rerun_records_every_method_with_its_phase(runtime, paths):
    code = testing.run(args(MODULE), runtime)
    found = records(paths / "out")
    head = found[-1]
    assert code == odoo_env.EXIT_FAILED, paths.joinpath("evidence").rglob("*.log")
    assert (head["record"], head["completion"]) == ("invocation", "completed")
    assert outcomes(found) == {
        ("TestProbeInstall", "test_pass"): ("pass", "at_install"),
        ("TestProbeInstall", "test_fail"): ("fail", "at_install"),
        ("TestProbePost", "test_pass"): ("pass", "post_install"),
        ("TestProbePost", "test_error"): ("error", "post_install"),
        ("TestProbePost", "test_skip"): ("skipped", "post_install"),
        ("TestProbeBroken", None): ("error", "post_install"),
    }
    failure = {(r["class"], r["method"]): r["failure"] for r in found[:-1]}
    assert failure[("TestProbeInstall", "test_fail")] == "AssertionError: <n> != <n>"
    assert failure[("TestProbePost", "test_error")] == "KeyError: 'missing_key_<n>'"
    assert failure[("TestProbeBroken", None)] == "ValueError: no fixture <n>"

    # Without -i, on the installed database: Odoo 18 runs the at-install
    # tests too (odoo/modules/loading.py: `needs_update or not updating`).
    assert testing.run(args(), runtime) == odoo_env.EXIT_FAILED
    second = [r for r in records(paths / "out") if r.get("invocation") == "T2"]
    assert {r["phase"] for r in second} == {"at_install", "post_install"}
    assert records(paths / "out")[-1]["phases"] == ["at_install", "post_install"]
    raw = (paths / "out" / phases.EVENTS_FILE).read_bytes()
    events, _ = phases.read_events(raw)  # story 9.4: one step per run
    assert [(e.case_id, e.outcome) for e in events] == [
        ("T1", "failed"),
        ("T2", "failed"),
    ]
