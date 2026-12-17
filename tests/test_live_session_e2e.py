"""Story 7.5 end to end (`pytest -m e2e -s`): one live session in a real
review container, killed after its static checkpoint; the controller
collects that checkpoint with stop `session_failed`.

The runner, its checkpoint watcher and the bring-up are the image's own;
the agent is faked inside the container (as story 2.3's test does): it
writes `notes.json` and `findings.json`, then works until the container is
killed. No model call. Needs `columba-pg`, a synced stack
(COLUMBA_TEST_STACK, default the config's `e2e.stack_dir`) and a review
image built from this branch (COLUMBA_TEST_IMAGE, default
`columba-review:dev`). Every database and role is named t75_<run>_*,
dropped at the end.
"""

from __future__ import annotations

import dataclasses
import json
import os
import secrets
import subprocess
import threading
import time
from pathlib import Path

import pytest

from columba import config, session
from columba.controller import launcher
from columba.controller.eligibility import PullHead
from columba.controller.pg import Postgres
from columba.controller.state import State

pytestmark = pytest.mark.e2e

IMAGE = os.environ.get("COLUMBA_TEST_IMAGE", "columba-review:dev")
PG = "columba-pg"
RUN = f"t75_{secrets.token_hex(3)}"
LIKE_RUN = RUN.replace("_", r"\_") + r"\_%"
REPO = "compassion-website"


class T75Postgres(Postgres):
    clone_prefix = f"{RUN}_cr_"
    scratch_prefix = f"{RUN}_cs_"
    import_role = f"{RUN}_import"
    build_role = f"{RUN}_build"


def _ok(*cmd: str) -> bool:
    try:
        return subprocess.run(cmd, capture_output=True, timeout=120).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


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
    stack_dir = Path(os.environ.get("COLUMBA_TEST_STACK", base.e2e.stack_dir))
    stack_dir = stack_dir.resolve()
    if not _ok("docker", "exec", PG, "pg_isready", "-q"):
        pytest.skip("columba-pg is not running")
    if not (stack_dir / "odoo" / "odoo-bin").is_file():
        pytest.skip("no stack: run columba stack sync (or set COLUMBA_TEST_STACK)")
    runner_live = ("--entrypoint", "python", IMAGE, "-c", "import columba.runner.live")
    if not _ok("docker", "run", "--rm", "--network", "none", *runner_live):
        pytest.skip(f"{IMAGE} has no live runner: build it from this branch")
    return dataclasses.replace(
        base,
        review=dataclasses.replace(base.review, image=IMAGE),
        e2e=dataclasses.replace(base.e2e, enabled=True, stack_dir=stack_dir),
        secrets_dir=tmp_path_factory.mktemp("secrets"),
        state_dir=tmp_path_factory.mktemp("var"),
    )


@pytest.fixture(scope="module")
def pg(cfg):
    pg = T75Postgres(cfg)
    _cleanup(pg)
    yield pg
    _cleanup(pg)


@pytest.fixture
def remote(tmp_path):
    work, bare = tmp_path / "work", tmp_path / f"{REPO}.git"
    git("init", "-q", "-b", "18.0", str(work), cwd=tmp_path)
    (work / "README.md").write_text("base\n")
    git("add", ".", cwd=work)
    git("commit", "-q", "-m", "base", cwd=work)
    base_sha = git("rev-parse", "HEAD", cwd=work)
    git("checkout", "-q", "-b", "pr", cwd=work)
    (work / "README.md").write_text("the PR\n")
    git("commit", "-q", "-am", "pr", cwd=work)
    head_sha = git("rev-parse", "HEAD", cwd=work)
    git("init", "-q", "--bare", str(bare), cwd=tmp_path)
    git("push", "-q", str(bare), "18.0:refs/heads/18.0", cwd=work)
    git("push", "-q", str(bare), "pr:refs/pull/7/head", cwd=work)
    return str(bare), base_sha, head_sha


FAKE_RUNNER = r"""
import asyncio, sys
from pathlib import Path
from claude_agent_sdk import SystemMessage
from columba import runner

NOTES = Path("/t75/notes.json").read_text()
FINDINGS = Path("/t75/findings.json").read_text()


class Client:
    # The agent: writes its static checkpoint, then works until killed.
    def __init__(self, options):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def query(self, prompt):
        pass

    async def receive_response(self):
        yield SystemMessage(subtype="init", data={"session_id": "t75-session"})
        Path("/review/out/notes.json").write_text(NOTES)
        Path("/review/out/findings.json").write_text(FINDINGS)
        await asyncio.sleep(3600)

    def receive_messages(self):
        return self.receive_response()

    async def interrupt(self):
        pass

    async def get_mcp_status(self):
        return {}


paths = runner.Paths()
job = runner.load_job(paths.job)
sys.exit(asyncio.run(runner.run_review(job, paths, client_factory=Client)))
"""


class App:
    def mint(self, scope):
        return "ghs_t75_fake"

    def revoke(self, token):
        pass


class Tokens:
    def issue(self, review_id, *, budget_usd, ttl_seconds):
        return "proxy-t75-fake"

    def revoke(self, review_id):
        pass


class Signals:
    def final_due(self, review_id):
        return False

    def open_final(self, review_id):
        return False

    def final_open(self, review_id):
        return False

    def exhausted(self, review_id):
        return False


class NoTemplate:
    usable, reason, dataset, age_days, oid = False, "template_missing", None, None, None


def test_a_run_killed_after_its_static_checkpoint_collects_it(
    cfg, pg, remote, tmp_path, monkeypatch
):
    url, base_sha, head_sha = remote
    samples = Path("columba/schemas")
    notes = json.loads((samples / "notes-sample.json").read_text())
    findings = json.loads((samples / "findings-v6-sample.json").read_text())
    for item in findings["findings"]:
        item["verified"] = {"state": "read", "how": None, "cases": []}
    notes["head_sha"] = findings["head_sha"] = head_sha
    agent = tmp_path / "agent"
    agent.mkdir()
    (agent / "notes.json").write_text(json.dumps(notes))
    (agent / "findings.json").write_text(json.dumps(findings))
    (agent / "fake_runner.py").write_text(FAKE_RUNNER)
    for path in (agent, *agent.iterdir()):
        path.chmod(0o755 if path.is_dir() else 0o644)

    real_args = launcher.container_args

    def container_args(dirs):
        args = real_args(dirs)
        image = args.pop()
        mount = f"type=bind,source={agent},target=/t75,readonly"
        return [*args, "--mount", mount, image, "python", "/t75/fake_runner.py"]

    monkeypatch.setattr(launcher, "container_args", container_args)
    # The schemas pin the production names (`cr_<hex>`): on the host, this
    # run's prefixed names are checked as those (in the container, the
    # bring-up refuses them and stays off, which this test does not need).
    from columba import schemas

    for name in ("validate_env", "validate_env_status"):
        real = getattr(schemas, name)

        def relaxed(data, real=real):
            return real(json.loads(json.dumps(data).replace(f"{RUN}_", "")))

        monkeypatch.setattr(schemas, name, relaxed)

    roots: list[Path] = []
    killed = threading.Event()

    def kill_after_the_static_checkpoint():
        """The container dies once the watcher took the static checkpoint."""
        deadline = time.monotonic() + 600
        while time.monotonic() < deadline and not killed.is_set():
            if roots:
                out = roots[0] / "attempts" / "1" / "out"
                current = session.current_checkpoint(out)
                if current is not None:
                    meta = json.loads((current / session.CHECKPOINT_META).read_text())
                    if meta["kind"] == "static":
                        job = json.loads((roots[0] / "job.json").read_text())
                        subprocess.run(
                            ["docker", "kill", f"columba-review-{job['review_id']}"],
                            capture_output=True,
                        )
                        killed.set()
                        return
            time.sleep(1)

    killer = threading.Thread(target=kill_after_the_static_checkpoint, daemon=True)
    killer.start()
    head = PullHead(
        repo=REPO,
        number=7,
        head_sha=head_sha,
        head_repo=f"CompassionCH/{REPO}",
        head_ref="pr",
        author="t75",
        author_is_bot=False,
        base="18.0",
        base_sha=base_sha,
        draft=False,
        labels=frozenset(),
        title="t75: a live session killed",
    )
    state = State(cfg.db_path)
    deps = launcher.E2EDeps(pg, lambda s, c: NoTemplate())
    started = time.monotonic()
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
        e2e_deps=deps,
        final_signals=Signals(),
        on_review_dir=roots.append,
    )
    killer.join(5)
    print(
        f"\nreview {result.review_id}: {result.outcome}, stop {result.stop}"
        f" in {time.monotonic() - started:.0f} s"
    )
    assert killed.is_set(), "the static checkpoint was never taken"
    assert (result.outcome, result.stop) == ("ok", "session_failed"), result
    assert result.cleanup == ()
    collected = roots[0] / "collected"
    assert json.loads((collected / "stop.json").read_text()) == {
        "schema_version": 1,
        "stop": "session_failed",
        "wrap_up": None,
        "minutes": cfg.review.timeout_minutes,
    }
    assert json.loads((collected / "findings.json").read_text()) == findings
    meta = json.loads((collected / session.CHECKPOINT_META).read_text())
    assert (meta["kind"], meta["attempt"]) == ("static", 1)
    assert (collected / "env-status.json").is_file()
    # the loader of story 7.6 reads it as an unfinished live result
    from columba.controller import report

    loaded = report.load(collected, report.read_env(collected))
    assert not isinstance(loaded, report.Refused), loaded
    assert loaded.stop == "session_failed"
    # the databases and the role are gone
    left = pg.psql(
        f"SELECT datname FROM pg_database WHERE datname LIKE '{LIKE_RUN}';",
        what="this run's databases",
    )
    assert left == []
