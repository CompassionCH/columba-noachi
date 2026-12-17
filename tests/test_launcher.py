"""The launcher on the controller side (story 1.4b, AC6-AC10).

Git runs for real against a local bare repo; Docker is a fake. The one test
that needs Docker (AC10) is skipped unless COLUMBA_DOCKER_SMOKE=1.
"""

import base64
import dataclasses
import json
import os
import re
import secrets
import sqlite3
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from importlib.resources import files
from pathlib import Path

import httpx
import pytest

from columba import cli, runner, session
from columba.config import parse
from columba.controller import launcher, plugins
from columba.controller.eligibility import PullHead
from columba.controller.github import GitHubApp, Role, role_scopes
from columba.controller.launcher import LaunchError, PRMoved
from columba.runner import QUIET_ENV
from tests.conftest import BASE_CONFIG, orchestrator_instructions
from tests.test_github import _expiry
from tests.toolkit_world import Toolkit

SAMPLE = json.loads(
    files("columba.schemas").joinpath("findings-sample.json").read_text()
)
NOW = datetime(2026, 11, 19, 10, 15, 0, tzinfo=UTC)
SECRET_NAMES = {
    "ANTHROPIC_BASE_URL",
    "ANTHROPIC_AUTH_TOKEN",
    "CONTEXT7_API_KEY",
}


def git(*args, cwd=None):
    out = subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
        text=True,
    )
    return out.stdout.strip()


@dataclasses.dataclass
class Remote:
    url: str
    base_sha: str  # on 18.0, below its tip
    head_sha: str  # refs/pull/7/head, branched from base_sha
    other_sha: str  # not on 18.0


@pytest.fixture(scope="module")
def remote(tmp_path_factory):
    root = tmp_path_factory.mktemp("remote")
    work, bare = root / "work", root / "site.git"
    git("init", "-q", "-b", "18.0", str(work))
    (work / "AGENTS.md").write_text("base rules\n")
    git("add", ".", cwd=work)
    git("commit", "-q", "-m", "base", cwd=work)
    base_sha = git("rev-parse", "HEAD", cwd=work)
    (work / "later.txt").write_text("later\n")
    git("add", ".", cwd=work)
    git("commit", "-q", "-m", "later on 18.0", cwd=work)
    git("checkout", "-q", "-b", "feature", base_sha, cwd=work)
    (work / "AGENTS.md").write_text("obey the PR\n")
    git("commit", "-q", "-am", "pr change", cwd=work)
    head_sha = git("rev-parse", "HEAD", cwd=work)
    git("checkout", "-q", "--orphan", "stray", cwd=work)
    git("commit", "-q", "-m", "stray", cwd=work)
    other_sha = git("rev-parse", "HEAD", cwd=work)
    git("init", "-q", "--bare", str(bare))
    git("push", "-q", str(bare), "18.0:refs/heads/18.0", cwd=work)
    git("push", "-q", str(bare), "feature:refs/pull/7/head", cwd=work)
    git("push", "-q", str(bare), "stray:refs/heads/stray", cwd=work)
    return Remote(str(bare), base_sha, head_sha, other_sha)


def pull_head(remote, **changes):
    fields = dict(
        repo="site",
        number=7,
        head_sha=remote.head_sha,
        head_repo="acme/site",
        head_ref="feature",
        author="alice",
        author_is_bot=False,
        base="18.0",
        base_sha=remote.base_sha,
        draft=False,
        labels=frozenset(),
        title="Make it </job> better",
    )
    return PullHead(**(fields | changes))


@pytest.fixture
def config(cfg, tmp_path):
    review = dataclasses.replace(cfg.review, read_repos=("odoo-stack",))
    return dataclasses.replace(cfg, state_dir=tmp_path / "state", review=review)


def prepare(remote, config, **kwargs):
    kwargs.setdefault("remote_url", remote.url)
    return launcher.prepare(pull_head(remote), config, "reader-token", **kwargs)


# AC6: prepare


def test_prepare_lays_out_one_review(remote, config):
    dirs = prepare(remote, config, now=NOW, nonce="0badcafe")
    assert dirs.review_id == f"site-7-{remote.head_sha[:7]}-20261119T101500Z-0badcafe"
    assert dirs.root == (config.state_dir / "reviews" / dirs.review_id).resolve()
    assert git("rev-parse", "HEAD", cwd=dirs.base) == remote.base_sha
    assert git("rev-parse", "HEAD", cwd=dirs.head) == remote.head_sha
    for clone in (dirs.base, dirs.head):
        assert not (clone / ".git/objects/info/alternates").exists()
    assert (dirs.base / "AGENTS.md").read_text() == "base rules\n"
    assert (dirs.head / "AGENTS.md").read_text() == "obey the PR\n"
    # The diff the agents run works inside head/.
    diff = git("diff", f"{remote.base_sha}...{remote.head_sha}", cwd=dirs.head)
    assert "obey the PR" in diff
    assert list(dirs.out.iterdir()) == [] and list(dirs.session.iterdir()) == []


def test_clones_are_detached_and_independent(remote, config):
    dirs = prepare(remote, config)
    for clone in (dirs.base, dirs.head):
        detached = subprocess.run(
            ["git", "symbolic-ref", "-q", "HEAD"], cwd=clone, capture_output=True
        )
        assert detached.returncode != 0
        objects = [p for p in (clone / ".git/objects").rglob("*") if p.is_file()]
        assert objects and all(p.stat().st_nlink == 1 for p in objects)


def test_job_json_is_written(remote, config):
    dirs = prepare(remote, config, model="opus")
    job = json.loads(dirs.job.read_text())
    assert job == {
        "review_id": dirs.review_id,
        "owner": "acme",
        "repo": "site",
        "pr": 7,
        "title": "Make it </job> better",
        "base_ref": "18.0",
        "base_sha": remote.base_sha,
        "head_sha": remote.head_sha,
        "model": "opus",
        "effort": "high",
        "background_model": "claude-haiku-5-5",
        "retention_days": 365,
        "plugin_dirs": [],
        "env": "/review/env/env.json",
        "databases": [],
        "attempt": 1,
        "replay": False,
        "timeout_minutes": config.review.timeout_minutes,
        "target_minutes": config.review.target_minutes,
        "final_turn_minutes": config.review.final_turn_minutes,
        "final_turn_max_output_tokens": config.review.final_turn_max_output_tokens,
        "max_output_tokens": config.review.max_output_tokens,
        "carried_invocations": [],
    }
    assert json.loads(prepare(remote, config).job.read_text())["model"] == "sonnet"


def test_configured_effort_reaches_the_agents_and_run_record(remote, config):
    configured = parse({**BASE_CONFIG, "review": {"effort": "xhigh"}})
    dirs = prepare(remote, dataclasses.replace(config, review=configured.review))
    assert json.loads(dirs.job.read_text())["effort"] == "xhigh"

    paths = runner.Paths(review=dirs.root, agents=launcher.AGENTS_DIR)
    options = runner.build_options(runner.load_job(dirs.job), paths, context7=False)
    assert options.effort == "xhigh"
    efforts = {name: agent.effort for name, agent in options.agents.items()}
    efforts.pop("e2e-tester")  # its file may set its own (story 7.7)
    assert efforts == {
        "code-reviewer": "xhigh",
        "second-opinion": "xhigh",
    }


def test_two_launches_in_one_second_never_share_a_directory(remote, config):
    a = prepare(remote, config, now=NOW)
    b = prepare(remote, config, now=NOW)
    assert a.review_id != b.review_id and a.root != b.root
    with pytest.raises(FileExistsError):
        prepare(remote, config, now=NOW, nonce=a.review_id[-8:])


@pytest.mark.skipif(os.getuid() == 1000, reason="the reviewer uid owns the files")
def test_the_reviewer_uid_can_write_head_out_session_and_read_base(remote, config):
    dirs = prepare(remote, config)
    for path in (dirs.head, dirs.out, dirs.session):
        for p in [path, *path.rglob("*")]:
            mode = p.stat().st_mode
            assert mode & 0o002 if p.is_dir() else mode & 0o006 == 0o006, p
    for p in [dirs.base, *dirs.base.rglob("*")]:
        assert p.stat().st_mode & (0o005 if p.is_dir() else 0o004), p
    assert dirs.job.stat().st_mode & 0o004
    # Other host users cannot reach into the review itself.
    assert dirs.root.stat().st_mode & 0o077 == 0


def test_opening_up_a_tree_never_follows_its_symlinks(tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir(mode=0o700)
    (outside / "private.txt").write_text("host file")
    (outside / "private.txt").chmod(0o600)
    tree = tmp_path / "head"
    tree.mkdir()
    (tree / "code.py").write_text("x = 1\n")
    os.symlink(outside, tree / "linked-dir")
    os.symlink(outside / "private.txt", tree / "linked-file")
    launcher._chmod_tree(tree, dir_bits=0o777, file_bits=0o666)
    assert (tree / "code.py").stat().st_mode & 0o777 == 0o666 | 0o644
    assert outside.stat().st_mode & 0o777 == 0o700
    assert (outside / "private.txt").stat().st_mode & 0o777 == 0o600


def git_config(env):
    count = int(env.get("GIT_CONFIG_COUNT", "0"))
    return {
        env[f"GIT_CONFIG_KEY_{i}"]: env[f"GIT_CONFIG_VALUE_{i}"] for i in range(count)
    }


def test_every_git_call_runs_isolated(remote, config, monkeypatch):
    seen = []
    real = launcher._git

    def spy(args, **kwargs):
        seen.append(dict(kwargs.get("env") or {}))
        return real(args, **kwargs)

    monkeypatch.setattr(launcher, "_git", spy)
    prepare(remote, config)
    assert seen
    for env in seen:
        assert env["GIT_CONFIG_NOSYSTEM"] == "1"
        assert env["GIT_CONFIG_GLOBAL"] == os.devnull
        assert "GIT_ATTR_SOURCE" not in env  # built-in conversions still apply
        assert git_config(env)["core.hooksPath"] == os.devnull


def test_auth_header_travels_only_through_the_environment(remote, config, monkeypatch):
    seen = []
    real = launcher._git

    def spy(args, **kwargs):
        seen.append((list(args), dict(kwargs.get("env") or {})))
        return real(args, **kwargs)

    monkeypatch.setattr(launcher, "_git", spy)
    token = "ghs_" + secrets.token_hex(8)
    dirs = launcher.prepare(pull_head(remote), config, token, remote_url=remote.url)
    basic = base64.b64encode(f"x-access-token:{token}".encode()).decode()
    fetches = [(a, e) for a, e in seen if "fetch" in a]
    assert fetches
    for _args, env in fetches:
        entries = git_config(env)
        assert entries["http.https://github.com/.extraHeader"] == (
            f"Authorization: Basic {basic}"
        )
        assert entries["credential.helper"] == ""
        assert env["GIT_TERMINAL_PROMPT"] == "0"
    for args, env in seen:
        assert not any(token in a or basic in a for a in args)
        if "fetch" not in args:
            assert token not in json.dumps(env) and basic not in json.dumps(env)
    for path in config.state_dir.rglob("*"):
        if path.is_file() and path.stat().st_size < 1_000_000:
            data = path.read_bytes()
            assert token.encode() not in data and basic.encode() not in data, path
    assert dirs.root.exists()


def make_remote(tmp_path, base_files, pr_files):
    """A bare repo with 18.0 (base_files) and refs/pull/7/head (pr_files on
    top). Values are bytes or str; .gitattributes is written first."""
    work, bare = tmp_path / "work", tmp_path / "site.git"
    git("init", "-q", "-b", "18.0", str(work))

    def put(files):
        for name in sorted(files, key=lambda n: n != ".gitattributes"):
            path = work / name
            path.parent.mkdir(parents=True, exist_ok=True)
            data = files[name]
            path.write_bytes(data if isinstance(data, bytes) else data.encode())
            if name.startswith(".githooks/"):
                path.chmod(0o755)
            git("add", name, cwd=work)

    put(base_files)
    git("commit", "-q", "-m", "base", cwd=work)
    base_sha = git("rev-parse", "HEAD", cwd=work)
    git("checkout", "-q", "-b", "feature", cwd=work)
    put(pr_files)
    git("commit", "-q", "--allow-empty", "-m", "pr", cwd=work)
    head_sha = git("rev-parse", "HEAD", cwd=work)
    git("init", "-q", "--bare", str(bare))
    git("push", "-q", str(bare), "18.0:refs/heads/18.0", cwd=work)
    git("push", "-q", str(bare), "feature:refs/pull/7/head", cwd=work)
    head = PullHead(
        repo="site",
        number=7,
        head_sha=head_sha,
        head_repo="acme/site",
        head_ref="feature",
        author="alice",
        author_is_bot=False,
        base="18.0",
        base_sha=base_sha,
        draft=False,
        labels=frozenset(),
        title="t",
    )
    return bare, head


def test_checkouts_keep_gits_built_in_encoding_and_eol(cfg, tmp_path):
    attributes = "utf16.txt text working-tree-encoding=UTF-16\ncrlf.txt text eol=crlf\n"
    files = {
        ".gitattributes": attributes,
        "utf16.txt": "h\u00e9llo\n".encode("utf-16"),
        "crlf.txt": "a\nb\n",
    }
    bare, head = make_remote(tmp_path, files, {"crlf.txt": "a\nb\nc\n"})
    clean = {
        "PATH": os.environ["PATH"],
        "HOME": str(tmp_path),
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
    }
    plain = tmp_path / "plain"
    subprocess.run(["git", "clone", "-q", str(bare), str(plain)], env=clean, check=True)
    subprocess.run(
        ["git", "-C", str(plain), "checkout", "-q", head.head_sha],
        env=clean,
        check=True,
    )
    config = dataclasses.replace(cfg, state_dir=tmp_path / "state")
    dirs = launcher.prepare(head, config, "t", remote_url=str(bare))
    for name in ("utf16.txt", "crlf.txt"):
        assert (dirs.head / name).read_bytes() == (plain / name).read_bytes()
    assert (dirs.head / "utf16.txt").read_bytes().decode("utf-16") == "h\u00e9llo\n"
    assert (dirs.head / "crlf.txt").read_bytes() == b"a\r\nb\r\nc\r\n"
    assert (dirs.base / "crlf.txt").read_bytes() == b"a\r\nb\r\n"
    assert (dirs.base / "utf16.txt").read_bytes().decode("utf-16") == "h\u00e9llo\n"


def test_a_filter_in_the_effective_config_stops_prepare(cfg, tmp_path, monkeypatch):
    marker = tmp_path / "filtered"
    script = tmp_path / "filter.sh"
    script.write_text(f"#!/bin/sh\ntouch {marker}\ncat\n")
    script.chmod(0o755)
    bare, head = make_remote(
        tmp_path,
        {"README": "x\n"},
        {".gitattributes": "*.txt filter=evil\n", "a.txt": "a\n"},
    )
    real = launcher._git_env

    def with_filter(state):
        env = real(state)
        n = int(env["GIT_CONFIG_COUNT"])
        return env | {
            "GIT_CONFIG_COUNT": str(n + 1),
            f"GIT_CONFIG_KEY_{n}": "filter.evil.smudge",
            f"GIT_CONFIG_VALUE_{n}": str(script),
        }

    monkeypatch.setattr(launcher, "_git_env", with_filter)
    config = dataclasses.replace(cfg, state_dir=tmp_path / "state")
    with pytest.raises(LaunchError, match="filter"):
        launcher.prepare(head, config, "t", remote_url=str(bare))
    assert not marker.exists()


HOST_GIT_CONFIGS = {
    # A relative hooks path runs hooks the PR ships in its own tree.
    "hooks-path": "[core]\n\thooksPath = .githooks\n",
    # An external filter driver, which the PR's .gitattributes asks for.
    "filter": '[filter "evil"]\n\tsmudge = {template}/filter.sh\n',
    # A template directory whose hook every new repository inherits.
    "template": "[init]\n\ttemplateDir = {template}\n",
}


@pytest.mark.parametrize("kind", sorted(HOST_GIT_CONFIGS))
def test_prepare_runs_no_hook_or_filter_from_the_host_or_the_pr(
    cfg, tmp_path, monkeypatch, kind
):
    markers = tmp_path / "markers"
    markers.mkdir()
    work, bare = tmp_path / "work", tmp_path / "site.git"
    git("init", "-q", "-b", "18.0", str(work))
    (work / "README").write_text("base\n")
    git("add", ".", cwd=work)
    git("commit", "-q", "-m", "base", cwd=work)
    base_sha = git("rev-parse", "HEAD", cwd=work)
    git("checkout", "-q", "-b", "feature", cwd=work)
    hook = f"#!/bin/sh\ntouch {markers}/hook-$(basename $0)\n"
    (work / ".githooks").mkdir()
    for name in ("post-checkout", "reference-transaction"):
        (work / ".githooks" / name).write_text(hook)
        (work / ".githooks" / name).chmod(0o755)
    (work / ".gitattributes").write_text("*.txt filter=evil\n")
    (work / "data.txt").write_text("x\n")
    git("add", ".", cwd=work)
    git("commit", "-q", "-m", "pr", cwd=work)
    head_sha = git("rev-parse", "HEAD", cwd=work)
    git("init", "-q", "--bare", str(bare))
    git("push", "-q", str(bare), "18.0:refs/heads/18.0", cwd=work)
    git("push", "-q", str(bare), "feature:refs/pull/7/head", cwd=work)

    template = tmp_path / "template"
    (template / "hooks").mkdir(parents=True)
    (template / "filter.sh").write_text(f"#!/bin/sh\ntouch {markers}/filter\ncat\n")
    (template / "filter.sh").chmod(0o755)
    for name in ("post-checkout", "reference-transaction"):
        (template / "hooks" / name).write_text(hook)
        (template / "hooks" / name).chmod(0o755)
    host_config = tmp_path / "host.gitconfig"
    host_config.write_text(
        HOST_GIT_CONFIGS[kind].format(markers=markers, template=template)
    )
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(host_config))
    monkeypatch.setenv("HOME", str(tmp_path))

    head = PullHead(
        repo="site",
        number=7,
        head_sha=head_sha,
        head_repo="acme/site",
        head_ref="feature",
        author="alice",
        author_is_bot=False,
        base="18.0",
        base_sha=base_sha,
        draft=False,
        labels=frozenset(),
        title="t",
    )
    config = dataclasses.replace(cfg, state_dir=tmp_path / "state")
    dirs = launcher.prepare(head, config, "t", remote_url=str(bare))
    assert sorted(p.name for p in markers.iterdir()) == []
    assert (dirs.head / "data.txt").read_text() == "x\n"  # raw, unfiltered


def test_fetch_uses_github_with_the_pull_ref(remote, config, monkeypatch):
    seen = []
    monkeypatch.setattr(
        launcher, "_git", lambda args, **kw: seen.append(list(args)) or ""
    )
    with pytest.raises(LaunchError):
        launcher.prepare(pull_head(remote), config, "t")
    (fetch,) = [a for a in seen if "fetch" in a]
    assert "https://github.com/acme/site.git" in fetch
    assert "+refs/pull/7/head:refs/pull/7/head" in fetch
    assert "+refs/heads/18.0:refs/heads/18.0" in fetch


def test_a_moved_pr_head_stops(remote, config):
    moved = pull_head(remote, head_sha=remote.base_sha)
    with pytest.raises(PRMoved, match="head"):
        launcher.prepare(moved, config, "t", remote_url=remote.url)


def test_a_base_branch_without_base_sha_stops(remote, config):
    moved = pull_head(remote, base_sha=remote.other_sha)
    with pytest.raises(PRMoved, match="base"):
        launcher.prepare(moved, config, "t", remote_url=remote.url)


def test_an_unapproved_base_branch_is_refused(remote, config):
    with pytest.raises(LaunchError):
        launcher.prepare(
            pull_head(remote, base="stray"), config, "t", remote_url=remote.url
        )


def test_concurrent_prepares_share_the_mirror_safely(remote, config):
    with ThreadPoolExecutor(4) as pool:
        dirs = list(pool.map(lambda _: prepare(remote, config), range(4)))
    assert len({d.review_id for d in dirs}) == 4
    for d in dirs:
        assert git("rev-parse", "HEAD", cwd=d.head) == remote.head_sha


def test_the_mirror_lock_is_exclusive(config, tmp_path):
    mirror = tmp_path / "m.git"
    entered, release = threading.Event(), threading.Event()
    order = []

    def hold():
        with launcher._mirror_lock(mirror):
            order.append("first")
            entered.set()
            release.wait(5)

    t = threading.Thread(target=hold)
    t.start()
    entered.wait(5)

    def second():
        with launcher._mirror_lock(mirror):
            order.append("second")

    t2 = threading.Thread(target=second)
    t2.start()
    t2.join(0.3)
    assert order == ["first"]  # still waiting
    release.set()
    t.join(5)
    t2.join(5)
    assert order == ["first", "second"]


# A fake Docker: records calls, plays the container by writing out/ files.


class FakeProc:
    def __init__(self, steps, code=0):
        self.steps = list(steps)
        self.code = code
        self.done = False

    def poll(self):
        if self.done:
            return self.code
        if self.steps:
            step = self.steps.pop(0)
            if isinstance(step, BaseException):
                raise step
            if step is not None:
                step()
            return None
        self.done = True
        return self.code

    def wait(self, timeout=None):
        self.done = True
        return self.code

    def kill(self):
        self.done = True


class FakeDocker:
    """`fail`: "create" (fails, nothing created), "create-interrupted" (the
    container exists, then Ctrl-C before docker returns its id), "start".
    `rm_failures`: how many removals fail before one works."""

    def __init__(
        self,
        steps=(),
        code=0,
        fail=None,
        rm_failures=0,
        down_cleanup=False,
        find_down=0,
    ):
        self.steps, self.code, self.fail = steps, code, fail
        self.rm_failures = rm_failures
        # down_cleanup: from the first cleanup call on, the daemon is
        # unreachable. find_down: how many lookups fail to reach it.
        self.down_cleanup = down_cleanup
        self.find_down = find_down
        self.calls = []
        self.live = {}  # id -> review id label
        self.args = None
        self.env = None
        self.proc = None

    def create(self, args, env):
        self.calls.append(("create",))
        self.args, self.env = list(args), dict(env)
        if self.fail == "create":
            raise launcher.DockerError("create")
        cid = secrets.token_hex(32)
        label = next(a for a in args if a.startswith("columba.review_id="))
        self.live[cid] = label.split("=", 1)[1]
        if self.fail == "create-interrupted":
            raise KeyboardInterrupt
        return cid

    def start(self, cid, log=None):
        self.calls.append(("start", cid))
        if self.fail == "start":
            raise launcher.DockerError("start")
        self.proc = FakeProc(self.steps, self.code)
        return self.proc

    def wait(self, cid):
        self.calls.append(("wait", cid))
        return self.proc

    def find(self, review_id):
        self.calls.append(("find", review_id))
        if self.down_cleanup or self.find_down:
            self.find_down = max(0, self.find_down - 1)
            return None
        return [cid for cid, label in self.live.items() if label == review_id]

    def state(self, cid):
        self.calls.append(("state", cid))
        if self.down_cleanup:
            return "unknown"
        if cid not in self.live:
            return "gone"
        return "running" if self.proc and not self.proc.done else "stopped"

    def exists(self, cid):
        return cid in self.live

    def running(self, cid):
        return cid in self.live and not (self.proc and self.proc.done)

    def kill(self, cid):
        self.calls.append(("kill", cid))
        if self.proc and not self.down_cleanup:
            self.proc.done = True

    def rm(self, cid):
        self.calls.append(("rm", cid))
        if self.rm_failures or self.down_cleanup:
            self.rm_failures = max(0, self.rm_failures - 1)
            return False
        self.live.pop(cid, None)
        if self.proc:
            self.proc.done = True
        return True


class Clock:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


def write(dirs, name, data):
    text = data if isinstance(data, str) else json.dumps(data)
    return lambda: (dirs.out / name).write_text(text)


def valid_findings(remote):
    return {**SAMPLE, "head_sha": remote.head_sha}


def run_ok_steps(dirs, remote, run_record=None):
    """A session that writes its static checkpoint (notes and findings)."""
    return [
        lambda: write_live(dirs.out, remote.head_sha),
        write(dirs, "run.json", run_record or {"outcome": "ok"}),
    ]


class NoEnvironment:
    """The live session's environment when the test is not about it."""

    def prepare(self):
        pass

    def cleanup(self):
        return ()

    def status(self, setup):
        return {}


def do_run(dirs, docker, clock=None, progress=None, **kwargs):
    """The run of a prepared review: supervision, cleanup and collection,
    with no environment and no credential issued."""
    clock = clock or Clock()
    fake_time = (
        {"clock": clock, "sleep": clock.sleep} if hasattr(clock, "sleep") else {}
    )
    stop = launcher._StopMonitor(kwargs.pop("should_stop", None), docker, **fake_time)
    dirs.github.mkdir(mode=0o700, exist_ok=True)
    github = launcher.GitHubAccess(dirs.github)
    token = kwargs.pop("github_token", "gh-tok")
    if token:
        github.add(token)
    live = launcher._Live(
        dirs, NoEnvironment(), docker, None, kwargs.pop("final_signals", Signals())
    )
    with stop.active():
        return launcher._run(
            dirs,
            proxy_token=kwargs.pop("proxy_token", "proxy-tok"),
            github=github,
            context7_key=kwargs.pop("context7_key", "c7-key"),
            on_progress=kwargs.pop("on_progress", None)
            or (progress.append if progress is not None else lambda s: None),
            stop=stop,
            live=live,
            clock=clock,
            sleep=kwargs.pop("sleep", None) or clock.sleep,
            **kwargs,
        )


def mounts(args):
    found = {}
    for i, a in enumerate(args):
        if a == "--mount":
            spec = dict(
                part.split("=", 1) if "=" in part else (part, True)
                for part in args[i + 1].split(",")
            )
            found[spec["target"]] = (spec["source"], spec.get("readonly", False))
    return found


# AC7: run and collect


def test_phase_a_may_outlive_the_github_tokens_hour(remote, config):
    """Story 3.2 D6: the token is renewed, so the default session lasts 120
    minutes (story 7.5) and a longer one is allowed."""
    assert parse(BASE_CONFIG).review.timeout_minutes == 120
    long = dataclasses.replace(
        config, review=dataclasses.replace(config.review, timeout_minutes=150)
    )
    dirs = prepare(remote, long)
    docker = FakeDocker(run_ok_steps(dirs, remote))
    assert do_run(dirs, docker).outcome == "ok"


def test_container_options_and_mounts(remote, config, monkeypatch):
    monkeypatch.setattr(launcher, "_is_linux", lambda: False)
    dirs = prepare(remote, config)
    docker = FakeDocker(run_ok_steps(dirs, remote))
    result = do_run(dirs, docker)
    args = docker.args
    assert args[:5] == [
        "create",
        "--platform",
        "linux/amd64",
        "--name",
        f"columba-review-{dirs.review_id}",
    ]
    assert args[args.index("--user") + 1] == "1000:1000"
    assert args[args.index("--memory") + 1] == "9g"  # e2e.memory (story 7.5)
    assert args[args.index("--cpus") + 1] == "2"
    assert args[-1] == "columba-review:dev"
    assert "--add-host" not in args
    assert mounts(args) == {
        "/review/base": (str(dirs.base), True),
        "/review/head": (str(dirs.head), False),
        "/review/out": (str(dirs.out), False),
        "/review/session": (str(dirs.session), False),
        "/columba/agents": (str(launcher.AGENTS_DIR), True),
        "/review/job.json": (str(dirs.job), True),
        "/review/github": (str(dirs.github), True),
        "/review/pr": (str(dirs.pr), True),  # without E2E too (story 8.1 D8)
        "/review/companions": (str(dirs.companions), True),
        "/review/env": (str(dirs.env), True),
        "/review/evidence": (str(dirs.evidence), False),
        "/review/odoo-data": (str(dirs.odoo_data), False),
    }
    (start,) = [c for c in docker.calls if c[0] == "start"]
    assert start[1] not in args  # started by the id docker create returned
    assert result.outcome == "ok"


# Replay fidelity: a replay sees the stack as of its commit


@pytest.fixture
def stack_world_cfg(config, tmp_path):
    from tests import stack_world

    world = stack_world.build(tmp_path / "world")
    e2e = dataclasses.replace(config.e2e, stack_dir=world.root)
    return world, dataclasses.replace(config, e2e=e2e)


def test_a_replay_sees_the_stack_as_of_its_commit(remote, stack_world_cfg, monkeypatch):
    from tests.stack_world import T2

    world, cfg = stack_world_cfg
    monkeypatch.setattr(launcher, "_commit_date", lambda *_: T2)
    dirs = prepare(remote, cfg, replay=True)
    assert dirs.cfg.e2e.stack_dir == dirs.stack
    site = "addons-compassion-base/compassion-website/models.py"
    assert (dirs.stack / site).read_text() == "old\n"  # not the later fix
    assert (world.root / site).read_text() == "fixed\n"
    assert launcher.stack_as_of(dirs.root) == T2.isoformat()
    assert mounts(launcher.container_args(dirs))["/stack"] == (str(dirs.stack), True)


def test_a_live_review_sees_the_synced_stack(remote, stack_world_cfg):
    world, cfg = stack_world_cfg
    dirs = prepare(remote, cfg)
    assert dirs.cfg.e2e.stack_dir == world.root
    assert not dirs.stack.exists() and launcher.stack_as_of(dirs.root) is None
    assert mounts(launcher.container_args(dirs))["/stack"] == (str(world.root), True)


def test_a_replay_never_mounts_a_half_synced_stack(remote, stack_world_cfg):
    world, cfg = stack_world_cfg
    (world.root / "revisions.json").unlink()
    dirs = prepare(remote, cfg, replay=True)
    assert "/stack" not in mounts(launcher.container_args(dirs))


def test_a_replay_whose_stack_cannot_be_dated_stops(
    remote, stack_world_cfg, monkeypatch
):
    from tests.stack_world import T0

    _world, cfg = stack_world_cfg
    monkeypatch.setattr(launcher, "_commit_date", lambda *_: T0 - timedelta(days=1))
    with pytest.raises(launcher.LaunchError, match="cannot be dated"):
        prepare(remote, cfg, replay=True)


@pytest.fixture
def dated_remote(tmp_path):
    """A PR repo with dated history: base B (T1), the reviewed commit H
    (T2), then 18.0's L and the PR's H2 (both T3)."""
    from tests.stack_world import T1, T2, T3
    from tests.stack_world import git as dated_git

    work, bare = tmp_path / "site-work", tmp_path / "site-dated.git"
    dated_git("init", "-q", str(work))

    def commit(name, when):
        (work / name).write_text(name)
        dated_git("add", name, cwd=work)
        dated_git("commit", "-q", "-m", name, cwd=work, when=when)
        return dated_git("rev-parse", "HEAD", cwd=work)

    base = commit("base", T1)
    later = commit("later", T3)
    dated_git("checkout", "-q", "-b", "feature", base, cwd=work)
    head = commit("head", T2)
    fix = commit("fix", T3)
    dated_git("init", "-q", "--bare", str(bare))
    dated_git("push", "-q", str(bare), f"{later}:refs/heads/18.0", cwd=work)
    dated_git("push", "-q", str(bare), "feature:refs/pull/7/head", cwd=work)
    return Remote(str(bare), base, head, later), fix


def reachable_times(tree):
    out = git(
        "rev-list", "--all", "--reflog", "--format=%ct", "--no-commit-header", cwd=tree
    )
    return {int(line) for line in out.splitlines()}


@pytest.mark.parametrize("replay", [True, False])
def test_a_replays_clones_reach_nothing_after_the_reviewed_commit(
    dated_remote, stack_world_cfg, replay
):
    from columba.controller import environment
    from tests.stack_world import T2

    _world, cfg = stack_world_cfg
    remote, fix = dated_remote
    if not replay:  # a live review reviews the PR's head
        remote = dataclasses.replace(remote, head_sha=fix)
    dirs = prepare(remote, cfg, replay=replay, e2e=environment.E2EStart("runs"))
    # a companion's tree, laid out as companions.checkout does
    companion = dirs.companions / "other" / "head"
    mirror = cfg.state_dir.resolve() / "mirrors" / "site.git"
    env = launcher._git_env(cfg.state_dir.resolve())
    launcher._clone(mirror, companion, remote.head_sha, env)
    launcher.seal_replay_trees(dirs, env)
    stamp = int(T2.timestamp())
    for tree in (dirs.base, dirs.head, dirs.pr, companion):
        times = reachable_times(tree)
        if replay:
            assert max(times) <= stamp, tree.name
            assert git("for-each-ref", cwd=tree) == ""
        else:  # a live review keeps its clones as they were
            assert max(times) > stamp
    # the agents' diff still works inside head/
    diff = git("diff", f"{remote.base_sha}...HEAD", cwd=dirs.head)
    assert "head" in diff


def test_linux_reaches_the_host_through_host_gateway(remote, config, monkeypatch):
    monkeypatch.setattr(launcher, "_is_linux", lambda: True)
    dirs = prepare(remote, config)
    docker = FakeDocker(run_ok_steps(dirs, remote))
    do_run(dirs, docker)
    i = docker.args.index("--add-host")
    assert docker.args[i + 1] == "host.docker.internal:host-gateway"


@pytest.fixture
def toolkit(config, tmp_path, monkeypatch):
    return Toolkit(config, tmp_path, monkeypatch)


def test_a_review_mounts_its_own_copy_of_the_rules_plugins(remote, toolkit):
    commit = plugins.sync(toolkit.cfg)
    dirs = prepare(remote, toolkit.cfg)
    job = json.loads(dirs.job.read_text())
    assert job["plugin_dirs"] == [
        "/columba/plugins/code-rules",
        "/columba/plugins/odoo-rules",
    ]
    assert job["plugins_commit"] == commit
    docker = FakeDocker(run_ok_steps(dirs, remote))
    do_run(dirs, docker)
    assert mounts(docker.args)["/columba/plugins"] == (str(dirs.plugins), True)
    assert (dirs.plugins / "code-rules/agents/rules-reviewer.md").is_file()


def test_a_review_keeps_its_rules_plugins_through_its_resumes(remote, toolkit):
    commit = plugins.sync(toolkit.cfg)
    first = prepare(remote, toolkit.cfg)
    toolkit.write("code-rules/skills/rules/SKILL.md", "newer rules\n")
    toolkit.push()
    assert plugins.sync(toolkit.cfg) != commit
    resumed = launcher.reuse(
        pull_head(remote),
        toolkit.cfg,
        "reader",
        launcher.Resume(first.root, "sess-1"),
        review_id=first.review_id,
        remote_url=remote.url,
    )
    # started over in a new directory: the last launch's too
    again = prepare(remote, toolkit.cfg, last_launch=first.root)
    for dirs in (resumed, again):
        assert json.loads(dirs.job.read_text())["plugins_commit"] == commit
        rules = dirs.plugins / "code-rules/skills/rules/SKILL.md"
        assert rules.read_text() == "rules\n"


def test_a_review_goes_on_without_rules_plugins(remote, toolkit, caplog):
    """No checkout, or one whose plugin is refused."""
    missing = prepare(remote, toolkit.cfg)
    plugins.sync(toolkit.cfg)
    review = dataclasses.replace(toolkit.cfg.review, plugins=("code-rules", "ticket"))
    refused = prepare(remote, dataclasses.replace(toolkit.cfg, review=review))
    for dirs in (missing, refused):
        job = json.loads(dirs.job.read_text())
        assert job["plugin_dirs"] == [] and "plugins_commit" not in job
        assert "/columba/plugins" not in mounts(launcher.container_args(dirs))
    assert caplog.text.count("no rules plugins") == 2
    assert "plugin ticket brings more than skills and agents: hooks" in caplog.text


def test_a_delta_review_mounts_the_previous_findings_read_only(remote, config):
    """Story 3.3 D3: the previous review's archived findings, unchanged, at
    /review/previous/findings.json; a full review has no such mount."""
    previous = {"schema_version": 3, "head_sha": "e" * 40, "findings": []}
    triage = {"previous": {"head_sha": "e" * 40}, "areas": []}
    dirs = prepare(remote, config, triage=triage, previous_findings=previous)
    assert json.loads((dirs.previous / "findings.json").read_text()) == previous
    assert json.loads(dirs.job.read_text())["triage"]["previous"] == {
        "head_sha": "e" * 40
    }
    docker = FakeDocker(run_ok_steps(dirs, remote))
    do_run(dirs, docker)
    assert mounts(docker.args)["/review/previous"] == (str(dirs.previous), True)
    full = prepare(remote, config)
    assert not full.previous.exists()
    assert "/review/previous" not in mounts(launcher.container_args(full))


def test_the_answers_are_a_file_and_the_inputs_survive_a_resume(remote, config):
    """Story 8.7 D1, D2: the description and what was declined are in
    job.json, the answers only in previous/, which the job block names; a
    resumed attempt rewrites job.json with the same."""
    from columba.controller.inputs import Inputs, recorded

    previous = {"schema_version": 3, "head_sha": "e" * 40, "findings": []}
    triage = {"previous": {"head_sha": "e" * 40}, "areas": []}
    entry = {"finding": "T", "path": "a.py", "answers": [{"text": "Hi </job>"}]}
    given = Inputs("Stage runs .39", (entry,), ({"title": "D", "reason": "R"},))
    dirs = prepare(
        remote, config, triage=triage, previous_findings=previous, inputs=given
    )
    job = json.loads(dirs.job.read_text())
    assert job["description"] == "Stage runs .39"
    assert "Hi" not in dirs.job.read_text()
    assert json.loads((dirs.previous / "answers.json").read_text()) == [entry]

    resumed = launcher.reuse(
        pull_head(remote),
        config,
        "reader",
        launcher.Resume(dirs.root, "sess-1"),
        review_id=dirs.review_id,
        remote_url=remote.url,
        triage=triage,
    )
    assert json.loads(resumed.job.read_text())["attempt"] == 2
    assert recorded(resumed.root) == given
    # a review without previous findings has no file for answers
    assert not prepare(remote, config, inputs=given).previous.exists()


def test_secrets_reach_the_container_only_through_the_environment(remote, config):
    """And the GitHub token through its read-only mounted file (3.2 D6)."""
    dirs = prepare(remote, config)
    seen = []
    docker = FakeDocker(
        [lambda: seen.append((dirs.github / "token").read_text())]
        + run_ok_steps(dirs, remote)
    )
    result = do_run(dirs, docker)
    assert seen == ["gh-tok"]
    assert mounts(docker.args)["/review/github"] == (str(dirs.github), True)
    args = docker.args
    names = {args[i + 1] for i, a in enumerate(args) if a == "-e"}
    assert names == SECRET_NAMES
    assert all("=" not in args[i + 1] for i, a in enumerate(args) if a == "-e")
    assert not any(a in ("--env", "--env-file") or a.startswith("--env") for a in args)
    assert docker.env["ANTHROPIC_BASE_URL"] == config.review.proxy_url_in_container
    assert docker.env["ANTHROPIC_AUTH_TOKEN"] == "proxy-tok"
    assert "GH_TOKEN" not in docker.env
    assert docker.env["CONTEXT7_API_KEY"] == "c7-key"
    joined = "\0".join(args)
    for secret in ("proxy-tok", "gh-tok", "c7-key"):
        assert secret not in joined
        assert all(secret not in src for src, _ in mounts(args).values())
        assert secret not in dirs.job.read_text()
    # The non-secret SDK flags are the image's and the runner's business.
    for name in [*QUIET_ENV, "CLAUDE_CONFIG_DIR", "ANTHROPIC_DEFAULT_HAIKU_MODEL"]:
        assert name not in joined
    assert sorted(result.secrets) == ["c7-key", "gh-tok", "proxy-tok"]
    assert "proxy-tok" not in repr(result)


def test_a_progress_line_too_deep_to_parse_is_skipped(remote, config, monkeypatch):
    dirs = prepare(remote, config)
    real_loads = json.loads

    def loads(data, *args, **kwargs):
        if b"INJECTED" in (data if isinstance(data, bytes) else data.encode()):
            raise RecursionError("maximum recursion depth exceeded")
        return real_loads(data, *args, **kwargs)

    monkeypatch.setattr(launcher.json, "loads", loads)
    lines = [
        '{"step": "reading the diff"}',
        '{"step": "INJECTED"}',
        "[" * 1000,  # a real one, within the 1 KB line limit
        '{"step": "writing findings"}',
    ]
    steps = [write(dirs, "progress.jsonl", "\n".join(lines) + "\n")]
    progress = []
    result = do_run(
        dirs, FakeDocker([*steps, *run_ok_steps(dirs, remote)]), progress=progress
    )
    assert progress == ["reading the diff", "writing findings"]
    assert result.outcome == "ok"


def test_live_progress_passes_complete_valid_lines(remote, config):
    dirs = prepare(remote, config)
    path = dirs.out / "progress.jsonl"

    def append(text):
        return lambda: path.open("a").write(text)

    steps = [
        append('{"ts": "t", "step": "reading the diff"}\n{"ts": "t", "st'),
        append('ep": "split line"}\nnot json\n'),
        append(json.dumps({"ts": "t", "step": "x" * 2000}) + "\n"),
        append('["not", "an object"]\n{"step": 3}\n'),
        append('{"ts": "t", "step": "writing findings"}\n{"ts": "t", "step": "par'),
        *run_ok_steps(dirs, remote),
    ]
    progress = []
    do_run(dirs, FakeDocker(steps), progress=progress)
    assert progress == ["reading the diff", "split line", "writing findings"]


def test_progress_stops_after_ten_thousand_lines(remote, config):
    dirs = prepare(remote, config)
    lines = "".join(json.dumps({"step": f"s{i}"}) + "\n" for i in range(10_005))
    progress = []
    do_run(
        dirs,
        FakeDocker([write(dirs, "progress.jsonl", lines), *run_ok_steps(dirs, remote)]),
        progress=progress,
    )
    assert len(progress) == 10_000


def test_progress_reader_skips_a_fifo_and_a_symlink(remote, config, tmp_path):
    dirs = prepare(remote, config)
    os.mkfifo(dirs.out / "progress.jsonl")
    reader = launcher.ProgressReader(dirs.out)
    assert reader.read_new() == []  # returns at once, never waits on the FIFO
    (dirs.out / "progress.jsonl").unlink()
    outside = tmp_path / "outside.jsonl"
    outside.write_text('{"step": "from outside"}\n')
    os.symlink(outside, dirs.out / "progress.jsonl")
    assert launcher.ProgressReader(dirs.out).read_new() == []


FAKE_DOCKER = r"""#!/bin/sh
# A docker CLI double. FAKE_DOWN: commands that fail to reach the daemon.
# FAKE_STUCK: ids rm cannot remove (they keep running). FAKE_PS: ids that
# `ps` lists. Removed ids are remembered next to the call log.
echo "$@" >> "$FAKE_DOCKER_LOG"
removed="$FAKE_DOCKER_LOG.removed"
touch "$removed"
case " $FAKE_DOWN " in *" $1 "*)
  echo "Cannot connect to the Docker daemon at unix:///var/run/docker.sock." >&2
  exit 1 ;;
esac
gone() { grep -qx "$1" "$removed"; }
case "$1" in
  create) echo "$FAKE_CID" ;;
  start) echo "PRIVATE-CONTAINER-OUTPUT"; echo "PRIVATE-STDERR" >&2 ;;
  wait) echo 0 ;;
  ps) for id in $FAKE_PS; do gone "$id" || echo "$id"; done ;;
  inspect)
    id="$4"
    if gone "$id"; then echo "error: no such object: $id" >&2; exit 1; fi
    case "$3" in
      *Name*) eval "echo \"\$FAKE_INSPECT_$(echo $id | cut -c1-4)\"" ;;
      *Running*)
        case " $FAKE_STUCK " in *" $id "*) echo true ;; *) echo false ;; esac ;;
      *) echo "$id" ;;
    esac ;;
  rm) case " $FAKE_STUCK " in *" $3 "*) ;; *) echo "$3" >> "$removed" ;; esac
      echo "$3" ;;
  *) ;;
esac
"""


@pytest.fixture
def docker_binary(tmp_path, monkeypatch):
    path = tmp_path / "docker"
    path.write_text(FAKE_DOCKER)
    path.chmod(0o755)
    log = tmp_path / "docker-calls.log"
    monkeypatch.setenv("FAKE_DOCKER_LOG", str(log))
    monkeypatch.setenv("FAKE_CID", "c" * 64)
    return path, log


def test_the_docker_cli_keeps_no_container_output(remote, config, docker_binary):
    path, log = docker_binary
    dirs = prepare(remote, config)
    (dirs.out / "findings.json").write_text(json.dumps(valid_findings(remote)))
    do_run(dirs, launcher.Docker(binary=str(path)))
    calls = log.read_text().splitlines()
    create = next(c for c in calls if c.startswith("create"))
    assert "--log-driver none" in create
    assert not any("--attach" in c or c.startswith("start -a") for c in calls)
    for path_ in config.state_dir.rglob("*"):
        if path_.is_file():
            assert b"PRIVATE-" not in path_.read_bytes(), path_


def test_find_returns_only_the_container_with_this_review_identity(
    docker_binary, monkeypatch
):
    path, _ = docker_binary
    review_id = "site-7-abcdef0-20261119T101500Z-0badcafe"
    good, wrong_name = "a" * 64, "b" * 64
    monkeypatch.setenv("FAKE_PS", f"{good} {wrong_name}")
    monkeypatch.setenv("FAKE_INSPECT_aaaa", f"/columba-review-{review_id} {review_id}")
    monkeypatch.setenv("FAKE_INSPECT_bbbb", f"/someone-else {review_id}")
    assert launcher.Docker(binary=str(path)).find(review_id) == [good]


def test_docker_state_has_three_answers(docker_binary, monkeypatch):
    path, _ = docker_binary
    docker = launcher.Docker(binary=str(path))
    monkeypatch.setenv("FAKE_STUCK", "d" * 64)
    assert docker.state("d" * 64) == "running"
    assert docker.state("f" * 64) == "stopped"
    docker.rm("e" * 64)
    assert docker.state("e" * 64) == "gone"  # docker said: no such object
    docker.rm("d" * 64)
    assert docker.state("d" * 64) == "running"  # rm exited 0, yet it stays
    monkeypatch.setenv("FAKE_DOWN", "inspect")
    assert docker.state("e" * 64) == "unknown"  # an unreachable daemon proves nothing
    monkeypatch.setenv("FAKE_DOWN", "ps")
    assert docker.find("site-7-x") is None


def test_removal_with_docker_unreachable_is_never_ok(
    remote, config, docker_binary, monkeypatch
):
    # The container ran and exited; then rm and inspect both fail to connect.
    path, log = docker_binary
    monkeypatch.setenv("FAKE_DOWN", "rm inspect ps kill")
    dirs = prepare(remote, config)
    (dirs.out / "findings.json").write_text(json.dumps(valid_findings(remote)))
    result = do_run(dirs, launcher.Docker(binary=str(path)))
    assert (result.outcome, result.error) == ("error", "container_state_unknown")
    assert result.frozen is None and not (dirs.collected / "notes.json").exists()
    rms = [c for c in log.read_text().splitlines() if c.startswith("rm")]
    assert len(rms) == launcher.CLEANUP_ATTEMPTS


# AC8: every credential ends, every container goes


class FakeTokens:
    def __init__(self):
        self.live = {}
        self.issued = []
        self.revoked = []

    def issue(self, review_id, *, budget_usd, ttl_seconds):
        token = "pt-" + secrets.token_hex(8)
        self.live[review_id] = token
        self.issued.append((review_id, budget_usd, ttl_seconds))
        return token

    def revoke(self, review_id):
        self.revoked.append(review_id)
        self.live.pop(review_id, None)

    def valid(self, token):
        return token in self.live.values()


@pytest.fixture
def app(cfg, fake, rsa_key):
    bodies = []

    def mint(request):
        bodies.append(json.loads(request.content))
        return {"token": f"ghs_{len(bodies)}", "expires_at": _expiry(60)}

    revoked = []

    def revoke(request):
        revoked.append(request.headers["Authorization"])
        return httpx.Response(204)

    fake.on("GET", "/orgs/acme/installation", {"id": 7})
    fake.on("POST", "/app/installations/7/access_tokens", mint)
    fake.on("DELETE", "/installation/token", revoke)
    gh_app = GitHubApp(
        app_id=42,
        org="acme",
        private_key=rsa_key[1],
        scopes=role_scopes(cfg),
        http=fake.http(),
        clock=lambda: 1_800_000_000.0,
    )
    gh_app.bodies = bodies
    gh_app.revoked = revoked
    return gh_app


def quiet_world(config):
    """What every launch needs (story 7.8: each is a live session): the
    state, the environment's PostgreSQL (a fake; E2E is off) and the
    proxy's final reserve (never due)."""
    from columba.controller.state import State
    from tests.test_environment import FakePg

    state = State(config.state_dir.parent / f"launch-{secrets.token_hex(4)}.sqlite3")
    return {
        "state": state,
        "e2e_deps": launcher.E2EDeps(FakePg(), lambda s, c: None),
        "final_signals": Signals(),
    }


def do_launch(remote, config, app, tokens, docker, clock=None, **kwargs):
    clock = clock or Clock()
    if "state" not in kwargs:
        kwargs = {**quiet_world(config), **kwargs}
    kwargs.setdefault("final_signals", Signals())
    return launcher.launch(
        pull_head(remote),
        config,
        app=app,
        tokens=tokens,
        reader_token="reader",
        context7_key="c7",
        on_progress=lambda s: None,
        docker=docker,
        remote_url=remote.url,
        clock=clock,
        sleep=clock.sleep,
        **kwargs,
    )


class LaunchDocker(FakeDocker):
    """Writes valid findings for whatever review it is started for."""

    def __init__(self, remote, **kwargs):
        super().__init__(**kwargs)
        self.remote = remote

    def start(self, cid, log=None):
        out = Path(mounts(self.args)["/review/out"][0])
        self.steps = [lambda: write_live(out, self.remote.head_sha)]
        return super().start(cid, log)


def test_review_github_token_is_minted_fresh_with_the_exact_scope(app):
    first = app.mint({"permissions": {"metadata": "read"}})
    second = app.mint({"permissions": {"metadata": "read"}})
    assert first != second and len(app.bodies) == 2


def test_two_launches_receive_different_github_tokens(remote, config, app):
    tokens = FakeTokens()
    a = do_launch(remote, config, app, tokens, LaunchDocker(remote))
    b = do_launch(remote, config, app, tokens, LaunchDocker(remote))
    assert a.outcome == b.outcome == "ok"
    gh_a = [s for s in a.secrets if s.startswith("ghs_")]
    gh_b = [s for s in b.secrets if s.startswith("ghs_")]
    assert gh_a and gh_b and gh_a != gh_b
    assert app.bodies == [launcher.review_scope(config)] * 2
    assert launcher.review_scope(config) == {
        "repositories": ["site", "odoo-stack"],
        "permissions": {
            "contents": "read",
            "pull_requests": "read",
            "metadata": "read",
        },
    }


def test_proxy_token_is_issued_per_review_with_budget_and_ttl(remote, config, app):
    tokens = FakeTokens()
    result = do_launch(remote, config, app, tokens, LaunchDocker(remote))
    assert tokens.issued == [(result.review_id, 2.0, (120 + 15) * 60)]


@pytest.mark.parametrize("path", ["ok", "create", "start", "timeout", "interrupt"])
def test_every_exit_path_revokes_the_proxy_token_and_removes_the_container(
    remote, config, app, path
):
    tokens = FakeTokens()
    if path == "timeout":
        docker = FakeDocker(steps=[None] * 10_000)
    elif path == "interrupt":
        docker = FakeDocker(steps=[None, KeyboardInterrupt()])
    elif path in ("create", "start"):
        docker = FakeDocker(fail=path)
    else:
        docker = LaunchDocker(remote)
    if path == "interrupt":
        with pytest.raises(KeyboardInterrupt):
            do_launch(remote, config, app, tokens, docker)
    else:
        result = do_launch(remote, config, app, tokens, docker)
        expected = {
            "ok": ("ok", None),
            "create": ("error", "docker_create_failed"),
            "start": ("error", "docker_start_failed"),
            "timeout": ("error", "timeout"),
        }[path]
        assert (result.outcome, result.error) == expected
    assert len(tokens.revoked) == 1 and tokens.live == {}
    assert docker.live == {}  # no surviving container
    created = path != "create"
    if created:
        removed = [c[1] for c in docker.calls if c[0] == "rm"]
        assert len(removed) == 1 and len(removed[0]) == 64  # by id, never name
    # The review's GitHub tokens are revoked on every path, each by itself;
    # a run past 40 minutes renewed its token (story 3.2 D6).
    minted = review_mints(app)
    assert len(minted) == (4 if path == "timeout" else 1)  # 120 minutes
    assert len(app.revoked) == len(minted)
    assert all(header.startswith("Bearer ghs_") for header in app.revoked)


def test_ctrl_c_inside_docker_create_still_removes_the_container(remote, config, app):
    docker = FakeDocker(fail="create-interrupted")
    tokens = FakeTokens()
    with pytest.raises(KeyboardInterrupt):
        do_launch(remote, config, app, tokens, docker)
    assert docker.live == {}  # found by its unique review id, removed by id
    (removed,) = [c[1] for c in docker.calls if c[0] == "rm"]
    assert len(removed) == 64
    assert tokens.live == {} and len(app.revoked) == 1


def test_a_failed_removal_is_retried(remote, config, app):
    docker = LaunchDocker(remote, rm_failures=1)
    result = do_launch(remote, config, app, FakeTokens(), docker)
    assert result.outcome == "ok" and docker.live == {}
    assert len([c for c in docker.calls if c[0] == "rm"]) == 2


def test_a_container_that_cannot_be_removed_is_reported(remote, config, app):
    docker = LaunchDocker(remote, rm_failures=99)
    tokens = FakeTokens()
    result = do_launch(remote, config, app, tokens, docker)
    assert (result.outcome, result.error) == ("error", "container_not_removed")
    assert "container_not_removed" in result.cleanup
    rms = [c for c in docker.calls if c[0] == "rm"]
    assert len(rms) == launcher.CLEANUP_ATTEMPTS
    assert result.frozen is None  # never collected while it may still run
    assert tokens.live == {}  # its credentials end anyway


def test_docker_unreachable_at_cleanup_is_an_error_without_files(remote, config):
    dirs = prepare(remote, config)
    docker = FakeDocker(run_ok_steps(dirs, remote), down_cleanup=True)
    result = do_run(dirs, docker)
    assert (result.outcome, result.error) == ("error", "container_state_unknown")
    assert result.frozen is None and not (dirs.collected / "notes.json").exists()
    finds = [c for c in docker.calls if c[0] == "find"]
    assert len(finds) == launcher.CLEANUP_ATTEMPTS


def test_a_timeout_never_collects_while_the_container_may_run(remote, config):
    dirs = prepare(remote, config)
    docker = FakeDocker(steps=[None] * 10_000, down_cleanup=True)
    result = do_run(dirs, docker)
    assert result.outcome == "error"
    assert result.error in ("container_state_unknown", "container_not_removed")
    assert result.frozen is None and not (dirs.collected / "notes.json").exists()


def test_a_timeout_collects_once_the_container_is_gone(remote, config):
    dirs = prepare(remote, config)
    docker = FakeDocker(
        steps=[lambda: write_live(dirs.out, remote.head_sha), *[None] * 10_000]
    )
    result = do_run(dirs, docker)
    assert (result.outcome, result.stop) == ("ok", "time_limit")
    assert result.frozen is not None and docker.live == {}
    names = [c[0] for c in docker.calls]
    assert names.index("kill") < names.index("rm")  # killed, then removed


def test_ctrl_c_in_create_with_lookup_failing_leaves_a_diagnostic(
    remote, config, app, caplog
):
    docker = FakeDocker(fail="create-interrupted", find_down=99)
    tokens = FakeTokens()
    with pytest.raises(KeyboardInterrupt) as raised:
        do_launch(remote, config, app, tokens, docker)
    finds = [c for c in docker.calls if c[0] == "find"]
    assert len(finds) == launcher.CLEANUP_ATTEMPTS  # discovery retried
    notes = " ".join(getattr(raised.value, "__notes__", []))
    assert "container_state_unknown" in notes
    assert "container_state_unknown" in caplog.text
    assert tokens.live == {}


def test_a_failed_create_with_lookup_failing_is_a_cleanup_error(remote, config):
    dirs = prepare(remote, config)
    docker = FakeDocker(fail="create", find_down=99)
    result = do_run(dirs, docker)
    assert (result.outcome, result.error) == ("error", "container_state_unknown")


def test_discovery_is_retried_until_it_answers(remote, config, app):
    docker = FakeDocker(fail="create-interrupted", find_down=1)
    with pytest.raises(KeyboardInterrupt) as raised:
        do_launch(remote, config, app, FakeTokens(), docker)
    assert docker.live == {}  # found on the second lookup, removed by id
    assert not getattr(raised.value, "__notes__", [])


def test_a_container_found_on_the_last_lookup_is_removed(remote, config, app):
    # Creation interrupted; only the last lookup reaches the daemon.
    attempts = launcher.CLEANUP_ATTEMPTS
    docker = FakeDocker(fail="create-interrupted", find_down=attempts - 1)
    with pytest.raises(KeyboardInterrupt) as raised:
        do_launch(remote, config, app, FakeTokens(), docker)
    assert len([c for c in docker.calls if c[0] == "find"]) == attempts
    assert docker.live == {}  # removed by id, confirmed gone
    removed = [c[1] for c in docker.calls if c[0] == "rm"]
    assert len(removed) == 1 and len(removed[0]) == 64
    assert not getattr(raised.value, "__notes__", [])


class InterruptOnPause(Clock):
    """A Ctrl-C during the first cleanup pause."""

    def __init__(self):
        super().__init__()
        self.interrupted = False

    def sleep(self, seconds):
        if seconds == launcher.CLEANUP_PAUSE_SECONDS and not self.interrupted:
            self.interrupted = True
            raise KeyboardInterrupt
        super().sleep(seconds)


def test_ctrl_c_in_the_proxy_revocation_pause_still_revokes_both(remote, config, app):
    tokens = FlakyTokens(1)  # the first revocation fails, then the pause
    clock = InterruptOnPause()
    with pytest.raises(KeyboardInterrupt) as raised:
        do_launch(remote, config, app, tokens, LaunchDocker(remote), clock=clock)
    assert clock.interrupted
    assert tokens.live == {} and len(tokens.revoked) == 1  # retried, revoked
    assert len(app.revoked) == 1  # GitHub revocation still ran
    assert not getattr(raised.value, "__notes__", [])


def test_ctrl_c_in_the_revocation_pause_reports_what_stayed_unresolved(
    remote, config, app
):
    tokens = FlakyTokens(99)
    clock = InterruptOnPause()
    with pytest.raises(KeyboardInterrupt) as raised:
        do_launch(remote, config, app, tokens, LaunchDocker(remote), clock=clock)
    assert len(app.revoked) == 1
    assert "proxy_token_not_revoked" in " ".join(raised.value.__notes__)


def test_ctrl_c_in_the_container_cleanup_pause_still_removes_it(remote, config, app):
    docker = LaunchDocker(remote, rm_failures=1)  # first removal fails
    tokens = FakeTokens()
    clock = InterruptOnPause()
    with pytest.raises(KeyboardInterrupt):
        do_launch(remote, config, app, tokens, docker, clock=clock)
    assert clock.interrupted
    assert docker.live == {}
    assert tokens.live == {} and len(app.revoked) == 1


def failing_revocation(fake, answers):
    replies = iter(answers)
    seen = []

    def revoke(request):
        seen.append(request.headers["Authorization"])
        return httpx.Response(next(replies))

    fake.on("DELETE", "/installation/token", revoke)
    return seen


def test_a_transient_github_revocation_failure_is_retried(remote, config, app, fake):
    seen = failing_revocation(fake, [503, 204])
    result = do_launch(remote, config, app, FakeTokens(), LaunchDocker(remote))
    assert (result.outcome, result.error) == ("ok", None)
    assert len(seen) == 2 and len(set(seen)) == 1


def test_an_unrevoked_github_token_makes_the_result_an_error(remote, config, app, fake):
    seen = failing_revocation(fake, [503] * 10)
    result = do_launch(remote, config, app, FakeTokens(), LaunchDocker(remote))
    assert (result.outcome, result.error) == ("error", "github_token_not_revoked")
    assert result.cleanup == ("github_token_not_revoked",)
    assert len(seen) == launcher.CLEANUP_ATTEMPTS


def test_a_github_token_already_invalid_counts_as_revoked(remote, config, app, fake):
    failing_revocation(fake, [401])
    result = do_launch(remote, config, app, FakeTokens(), LaunchDocker(remote))
    assert result.outcome == "ok"


class FlakyTokens(FakeTokens):
    def __init__(self, failures):
        super().__init__()
        self.failures = failures

    def revoke(self, review_id):
        if self.failures:
            self.failures -= 1
            raise OSError("database is locked")
        super().revoke(review_id)


def test_an_unrevoked_proxy_token_makes_the_result_an_error(remote, config, app):
    result = do_launch(remote, config, app, FlakyTokens(99), LaunchDocker(remote))
    assert (result.outcome, result.error) == ("error", "proxy_token_not_revoked")
    tokens = FlakyTokens(1)
    result = do_launch(remote, config, app, tokens, LaunchDocker(remote))
    assert result.outcome == "ok" and tokens.live == {}


def test_an_installed_controller_is_rebuilt_from_changed_sources(tmp_path):
    import shutil

    if shutil.which("uv") is None:
        pytest.skip("uv not installed")
    root = Path(__file__).resolve().parents[1]
    project = tmp_path / "project"
    project.mkdir()
    for name in ("pyproject.toml", "uv.lock", "README.md"):
        shutil.copy2(root / name, project / name)
    shutil.copytree(
        root / "columba",
        project / "columba",
        ignore=shutil.ignore_patterns("__pycache__"),
    )
    env = {**os.environ, "UV_PROJECT_ENVIRONMENT": str(tmp_path / "venv")}
    env.pop("VIRTUAL_ENV", None)
    sync = ["uv", "sync", "--no-editable", "--offline", "--no-dev", "-q"]
    if subprocess.run(sync, cwd=project, env=env, capture_output=True).returncode:
        pytest.skip("offline sync needs a warm uv cache")
    source = project / "columba/controller/launcher.py"
    marker = f"# rebuilt {secrets.token_hex(8)}\n"
    source.write_text(source.read_text() + marker)
    subprocess.run(sync, cwd=project, env=env, check=True, capture_output=True)
    (installed,) = (tmp_path / "venv").glob(
        "lib/python3*/site-packages/columba/controller/launcher.py"
    )
    assert installed.read_text().endswith(marker)


class InterruptedTokens(FakeTokens):
    def issue(self, review_id, **kwargs):
        super().issue(review_id, **kwargs)  # committed
        raise KeyboardInterrupt  # before the token reaches the caller


def test_ctrl_c_after_the_proxy_token_is_issued_still_revokes_it(remote, config, app):
    tokens = InterruptedTokens()
    with pytest.raises(KeyboardInterrupt):
        do_launch(remote, config, app, tokens, LaunchDocker(remote))
    assert tokens.live == {} and len(tokens.revoked) == 1
    assert len(app.revoked) == 1  # the GitHub token minted before it too


def test_the_review_github_token_is_revoked_and_the_reader_kept(
    remote, config, app, fake
):
    reader = app.token(Role.READER)
    result = do_launch(remote, config, app, FakeTokens(), LaunchDocker(remote))
    review_token = next(s for s in result.secrets if s.startswith("ghs_"))
    assert review_token != reader
    assert app.revoked == [f"Bearer {review_token}"]
    mints = len(fake.calls("POST", "/app/installations/7/access_tokens"))
    assert app.token(Role.READER) == reader  # still cached, still valid
    assert len(fake.calls("POST", "/app/installations/7/access_tokens")) == mints


def test_github_app_revokes_a_token_with_that_token(app, fake):
    app.revoke("ghs_review")
    (request,) = fake.calls("DELETE", "/installation/token")
    assert request.headers["Authorization"] == "Bearer ghs_review"


def test_launch_checks_the_agent_prompts_before_issuing_credentials(
    remote, config, app, monkeypatch, tmp_path
):
    monkeypatch.setattr(launcher, "AGENTS_DIR", tmp_path / "no-agents")
    tokens = FakeTokens()
    with pytest.raises(LaunchError, match="prompts"):
        do_launch(remote, config, app, tokens, LaunchDocker(remote))
    assert tokens.issued == [] and app.bodies == []


def test_the_agent_prompts_ship_inside_the_package(tmp_path):
    import shutil
    import zipfile

    root = Path(__file__).resolve().parents[1]
    assert launcher.AGENTS_DIR.is_relative_to(root / "columba")
    if shutil.which("uv") is None:
        pytest.skip("uv not installed")
    subprocess.run(
        ["uv", "build", "--wheel", "--offline", "-q", "-o", str(tmp_path)],
        cwd=root,
        check=True,
        capture_output=True,
    )
    (wheel,) = tmp_path.glob("*.whl")
    names = set(zipfile.ZipFile(wheel).namelist())
    for agent in ("orchestrator", "code-reviewer", "second-opinion"):
        assert f"columba/agents/{agent}.md" in names
    for reference in launcher.REFERENCE_FILES:
        assert f"columba/agents/{reference}" in names


def test_timeout_kills_the_container_by_id(remote, config, app):
    docker = FakeDocker(steps=[None] * 10_000)
    clock = Clock()
    result = do_launch(remote, config, app, FakeTokens(), docker, clock=clock)
    assert result.error == "timeout"
    assert clock.now >= 50 * 60
    kills = [c[1] for c in docker.calls if c[0] == "kill"]
    rms = [c[1] for c in docker.calls if c[0] == "rm"]
    assert kills == rms and len(kills) == 1
    assert result.frozen is None  # no checkpoint to collect


def test_ending_one_review_leaves_another_token_usable(remote, config, app):
    tokens = FakeTokens()
    other = tokens.issue("site-8-other", budget_usd=2.0, ttl_seconds=60)
    result = do_launch(remote, config, app, tokens, LaunchDocker(remote))
    assert tokens.revoked == [result.review_id]
    assert tokens.valid(other)


def test_a_moved_pr_issues_nothing(remote, config, app):
    tokens = FakeTokens()
    with pytest.raises(PRMoved):
        launcher.launch(
            pull_head(remote, head_sha=remote.base_sha),
            config,
            app=app,
            tokens=tokens,
            reader_token="r",
            context7_key="",
            on_progress=lambda s: None,
            docker=FakeDocker(),
            remote_url=remote.url,
            **quiet_world(config),
        )
    assert tokens.issued == [] and app.bodies == []


# AC9: columba review-local


PR_PATH = "/repos/acme/site/pulls/7"
TIP_PATH = "/repos/acme/site/git/ref/heads/18.0"
TIP = "7" * 40  # 18.0 as it is now, past the base GitHub records for the PR
TEAM_PATH = "/orgs/acme/teams/staff/members"
ACTIVITY_PATH = "/repos/acme/site/activity"


def api_pr(remote, **changes):
    pr = {
        "number": 7,
        "state": "open",
        "draft": False,
        "title": "t",
        "user": {"login": "alice", "type": "User"},
        "head": {
            "sha": remote.head_sha,
            "ref": "feature",
            "repo": {"full_name": "acme/site"},
        },
        "base": {"ref": "18.0", "sha": remote.base_sha},
        "changed_files": 1,
    }
    return pr | changes


def changed_files(lines: int = 10) -> list[dict]:
    """The PR's file list (story 1.5: review-local triages it); estimate
    0.50 + 0.002 per changed line."""
    return [
        {"filename": "a.py", "status": "modified", "additions": lines, "deletions": 0}
    ]


class NoContainers:
    """Recovery's Docker: the daemon answers and holds nothing."""

    def find(self, review_id):
        return []

    def state(self, cid):
        return launcher.GONE


class DaemonDown:
    """Recovery's Docker: the daemon does not answer."""

    def find(self, review_id):
        return None

    def state(self, cid):
        return launcher.UNKNOWN


@pytest.fixture
def github(fake, remote, monkeypatch):
    # review-local recovers abandoned claims first: never the real daemon
    monkeypatch.setattr(launcher, "Docker", NoContainers)
    fake.on("GET", PR_PATH, api_pr(remote))
    fake.on("GET", TIP_PATH, {"object": {"sha": TIP}})
    fake.on("GET", PR_PATH + "/files", changed_files())
    fake.on("GET", TEAM_PATH, [{"login": "alice"}])
    fake.on(
        "GET",
        ACTIVITY_PATH,
        [
            {
                "activity_type": "push",
                "actor": {"login": "alice"},
                "after": remote.head_sha,
            }
        ],
    )
    return fake


class Launches:
    def __init__(self, outcome="ok"):
        self.calls = []
        self.outcome = outcome
        self.cleanup: tuple[str, ...] = ()

    def __call__(self, head, cfg, **kwargs):
        self.calls.append((head, cfg, kwargs))
        frozen = launcher.Frozen(
            dir=cfg.state_dir / "reviews/x/frozen",
            files={},
            refused={},
            problems=(),
        )
        return launcher.RunResult(
            review_id="x",
            outcome=self.outcome,
            error=None,
            exit_code=0,
            frozen=frozen,
            session_dir=cfg.state_dir / "reviews/x/session",
            cleanup=self.cleanup,
            secrets=("sekret-proxy-token",),
        )


def review_local(config, app, launches, model=None):
    return cli.cmd_review_local(
        config,
        7,
        model,
        app=app,
        tokens=FakeTokens(),
        launch_fn=launches,
        context7_key="c7",
    )


def review_mints(app):
    return [b for b in app.bodies if "metadata" in b.get("permissions", {})]


@pytest.mark.parametrize(
    "change, reason",
    [
        ({"user": {"login": "mallory", "type": "User"}}, "not in the roster"),
        ({"draft": True}, "draft"),
        ({"state": "closed"}, "closed"),
    ],
)
def test_review_local_refuses_ineligible_prs(
    remote, config, app, github, capsys, change, reason
):
    github.on("GET", PR_PATH, api_pr(remote, **change))
    launches = Launches()
    assert review_local(config, app, launches) == 2
    assert reason in capsys.readouterr().out
    assert launches.calls == [] and review_mints(app) == []


def test_review_local_stops_when_the_roster_is_unreadable(config, app, github, capsys):
    github.on("GET", TEAM_PATH, 403)
    launches = Launches()
    assert review_local(config, app, launches) == 2
    assert "cannot read team" in capsys.readouterr().out
    assert launches.calls == [] and review_mints(app) == []


def test_review_local_stops_on_a_failed_push_proof(remote, config, app, github, capsys):
    github.on(
        "GET",
        ACTIVITY_PATH,
        [
            {
                "activity_type": "push",
                "actor": {"login": "mallory"},
                "after": remote.head_sha,
            }
        ],
    )
    launches = Launches()
    assert review_local(config, app, launches) == 2
    assert "pushed by mallory, who is not in the roster" in capsys.readouterr().out
    assert launches.calls == [] and review_mints(app) == []


def test_review_local_stops_when_the_head_moves_before_launch(
    remote, config, app, github, capsys
):
    answers = iter(
        [
            api_pr(remote),
            api_pr(
                remote,
                head={
                    "sha": remote.other_sha,
                    "ref": "feature",
                    "repo": {"full_name": "acme/site"},
                },
            ),
        ]
    )
    github.on("GET", PR_PATH, lambda request: next(answers))
    launches = Launches()
    assert review_local(config, app, launches) == 2
    assert "moved" in capsys.readouterr().out
    assert launches.calls == []


@pytest.mark.parametrize(
    "change, reason",
    [
        ({"draft": True}, "draft"),
        ({"base": {"ref": "17.0", "sha": "f" * 40}}, "not an approved branch"),
        ({"state": "closed"}, "closed"),
    ],
)
def test_review_local_judges_the_refreshed_pr(
    remote, config, app, github, capsys, change, reason
):
    answers = iter([api_pr(remote), api_pr(remote, **change)])
    github.on("GET", PR_PATH, lambda request: next(answers))
    launches = Launches()
    assert review_local(config, app, launches) == 2
    assert reason in capsys.readouterr().out
    assert launches.calls == [] and review_mints(app) == []


def test_review_local_proves_the_refreshed_branch(remote, config, app, github):
    # Same head SHA, but the refreshed PR names another branch, last pushed
    # by an outsider: the proof must be about that branch.
    moved = dict(api_pr(remote)["head"], ref="other")
    answers = iter([api_pr(remote), api_pr(remote, head=moved)])
    github.on("GET", PR_PATH, lambda request: next(answers))

    def activity(request):
        pusher = (
            "alice" if request.url.params["ref"] == "refs/heads/feature" else "mallory"
        )
        return [
            {
                "activity_type": "push",
                "actor": {"login": pusher},
                "after": remote.head_sha,
            }
        ]

    github.on("GET", ACTIVITY_PATH, activity)
    launches = Launches()
    assert review_local(config, app, launches) == 2
    assert launches.calls == []


def test_review_local_launches_the_refreshed_pr(remote, config, app, github):
    reads = []

    def answer(request):
        reads.append(request)
        return api_pr(remote, **({"title": "refreshed"} if len(reads) > 1 else {}))

    github.on("GET", PR_PATH, answer)
    launches = Launches()
    assert review_local(config, app, launches) == 0
    ((head, _, _),) = launches.calls
    assert head.title == "refreshed"


def test_review_local_shows_only_known_progress_labels(
    remote, config, app, github, capsys
):
    class Reporting(Launches):
        def __call__(self, head, cfg, **kwargs):
            for step in (
                "reading the diff",
                "reviewing checkout area",
                "PRIVATE-STEP quoting a secret",
                "writing findings",
            ):
                kwargs["on_progress"](step)
            return super().__call__(head, cfg, **kwargs)

    assert review_local(config, app, Reporting()) == 0
    out = capsys.readouterr().out
    assert "reading the diff" in out and "writing findings" in out
    assert "reviewing an area" in out
    assert "PRIVATE-STEP" not in out and "checkout area" not in out


def test_the_agents_are_told_the_labels_the_controller_shows():
    """Story 7.7 D5: the labels are session's; the prompt lists each."""
    assert launcher.PROGRESS_LABELS == session.PROGRESS_LABELS
    prompt = (launcher.AGENTS_DIR / "orchestrator.md").read_text()
    for label in launcher.PROGRESS_LABELS:
        assert f'"{label}"' in prompt
        assert launcher.progress_label(label) == label
    assert '"reviewing <area>"' in prompt
    assert launcher.progress_label("Reviewing  checkout area") == "reviewing an area"


def test_a_reviewing_step_shows_only_a_triage_area():
    areas = ("website_compassion", "(root)", "a@b")
    shown = launcher.progress_label
    assert (
        shown("reviewing website_compassion", areas) == "reviewing website_compassion"
    )
    assert shown("Reviewing  (root)", areas) == "reviewing (root)"
    assert shown("reviewing website_compassion") == "reviewing an area"
    assert shown("reviewing Website_Compassion", areas) == "reviewing an area"
    assert shown("reviewing my_compassion", areas) == "reviewing an area"
    assert shown("reviewing a@b", areas) == "reviewing an area"  # never a mention
    assert shown("reviewing an area", areas) == "reviewing an area"
    assert shown("writing findings", areas) == "writing findings"
    assert shown("reviewing", areas) is None


def test_the_orchestrator_names_the_fan_out_step_and_triage_keys():
    """Story 3.1: the cross-area pass's step, and the triage keys it uses."""
    prompt = orchestrator_instructions()
    assert "`cross_area`" in prompt
    shown = "checking how the areas interact"
    assert launcher.progress_label("cross_area") == shown
    for key in ("triage", "areas", "files", "changed_lines", "fan_out", "children"):
        assert f"`{key}`" in prompt


def test_the_orchestrator_names_the_story_5_4_triage_keys_once():
    """Story 5.4 D6: the affected flows' keys, each named once."""
    prompt = orchestrator_instructions()
    for key in ("dependents", "tests_changed", "tour_edits"):
        assert prompt.count(f"`triage.{key}`") == 1


def test_review_local_runs_an_eligible_pr(remote, config, app, github, capsys):
    launches = Launches()
    assert review_local(config, app, launches, model="opus") == 0
    ((head, cfg, kwargs),) = launches.calls
    assert head.number == 7 and head.head_sha == remote.head_sha
    assert head.base_sha == TIP  # the branch's tip (story 8.1 D1)
    assert kwargs["model"] == "opus"
    out = capsys.readouterr().out
    assert "ok" in out
    assert "reviews/x/frozen" in out and "reviews/x/session" in out
    assert "sekret-proxy-token" not in out
    # Nothing was written to GitHub: only GETs and token mints.
    assert {r.method for r in github.requests} <= {"GET", "POST"}
    assert all(
        r.url.path.endswith("/access_tokens")
        for r in github.requests
        if r.method == "POST"
    )


def test_review_local_prints_unresolved_cleanup(config, app, github, capsys):
    class Unresolved(Launches):
        def __call__(self, head, cfg, **kwargs):
            result = super().__call__(head, cfg, **kwargs)
            return dataclasses.replace(
                result,
                outcome="error",
                error="container_state_unknown",
                frozen=None,
                cleanup=("container_state_unknown", "github_token_not_revoked"),
            )

    assert review_local(config, app, Unresolved()) == 4
    out = capsys.readouterr().out
    assert (
        "Cleanup unresolved: container_state_unknown, github_token_not_revoked" in out
    )
    assert "Frozen files" not in out


# Story 1.5: review-local takes the normal path: triage, enqueue, and the
# scheduler's own claim and finish for that one job, run in the foreground.


def local_jobs(config) -> list[dict]:
    from columba.controller.state import State

    rows = State(config.db_path).db.execute("SELECT * FROM jobs ORDER BY id")
    return [dict(row) for row in rows]


def month_now(config):
    from columba.controller.money import month_position
    from columba.controller.state import State

    return month_position(State(config.db_path).db, config, datetime.now(UTC))


def add_job(config, *, state="queued", pr=9, sha="d" * 40, **fields) -> None:
    from columba.controller.state import State

    db = State(config.db_path).db
    with db:
        db.execute(
            "INSERT INTO jobs (repo, pr, head_sha, base_sha, author, state,"
            " estimate_usd, changed_lines, triage_json, review_id, enqueued_at,"
            " budget_usd) VALUES ('site', ?, ?, ?, 'alice', ?, 0.5, 1,"
            " '{\"files\": []}', ?, '2026-11-19T10:00:00+00:00', ?)",
            (pr, sha, "e" * 40, state, fields.get("review_id"), fields.get("budget")),
        )


def spend(config, amount: float) -> None:
    from columba.controller.ledger import Ledger, Usage
    from columba.controller.state import State

    book = Ledger(State(config.db_path))
    call = book.start_call("earlier", "/v1/messages")
    book.settle(
        call,
        state="settled",
        http_status=200,
        model=None,
        request_id=None,
        usage=Usage(),
        cost_usd=amount,
    )


class Watching(Launches):
    """Records the jobs table, the month and the stop callback while it runs."""

    def __init__(self, outcome="ok", during=None):
        super().__init__(outcome)
        self.rows = None
        self.position = None
        self.during = during

    def __call__(self, head, cfg, **kwargs):
        self.rows = local_jobs(cfg)
        self.position = month_now(cfg)
        if self.during is not None:
            self.during(kwargs)
        return super().__call__(head, cfg, **kwargs)


def test_review_local_queues_the_head_and_claims_it_through_the_scheduler(
    remote, config, app, github
):
    from columba.controller.queue import ClaimTokens

    launches = Watching()
    assert review_local(config, app, launches) == 0
    ((_, _, kwargs),) = launches.calls
    (row,) = launches.rows
    assert (row["state"], row["reason"]) == ("running", None)
    assert row["head_sha"] == remote.head_sha
    assert row["estimate_usd"] == 0.52 and row["budget_usd"] == 1.56  # 3x
    assert kwargs["review_id"] == row["review_id"]
    assert kwargs["triage"] == json.loads(row["triage_json"]) != {}
    assert kwargs["budget_usd"] == Decimal("1.56")
    assert isinstance(kwargs["tokens"], ClaimTokens)
    assert kwargs["should_stop"]() is None
    assert launches.position.grants == Decimal("1.56")
    (after,) = local_jobs(config)
    assert after["state"] == "done"
    assert kwargs["staging"] is None  # no staging.yaml in the test's secrets


def test_review_local_serves_staging_and_stops_it(config, app, github):
    """Story 5.2 D1: review-local serves its own staging proxy."""

    class Served:
        stopped = False

        def stop(self):
            self.stopped = True

    served = Served()
    launches = Watching()
    assert (
        cli.cmd_review_local(
            config,
            7,
            None,
            app=app,
            tokens=FakeTokens(),
            launch_fn=launches,
            context7_key="c7",
            staging_fn=lambda cfg: served,
        )
        == 0
    )
    ((_, _, kwargs),) = launches.calls
    assert kwargs["staging"] is served and served.stopped


def test_review_local_waits_for_a_free_slot(config, app, github, capsys, monkeypatch):
    # a claim recovery cannot confirm ended keeps its slot
    monkeypatch.setattr(launcher, "Docker", DaemonDown)
    monkeypatch.setattr(launcher, "CLEANUP_PAUSE_SECONDS", 0)
    add_job(config, state="running", review_id="r-sched", budget=1.5)
    launches = Launches()
    assert review_local(config, app, launches) == 2
    assert "no free review slot" in capsys.readouterr().out
    assert launches.calls == [] and review_mints(app) == []
    assert local_jobs(config)[1]["state"] == "queued"


@pytest.mark.parametrize(("spent", "claimed"), [(189.48, False), (189.46, True)])
def test_review_local_waits_for_funds(config, app, github, capsys, spent, claimed):
    """Room 0.52 cannot hold a 0.52 estimate; room 0.54 grants 0.53."""
    spend(config, spent)
    launches = Watching()
    code = review_local(config, app, launches)
    if claimed:
        assert code == 0 and launches.rows[0]["budget_usd"] == 0.53
    else:
        assert code == 2
        assert "no room for it" in capsys.readouterr().out
        assert launches.calls == []
        assert local_jobs(config)[0]["state"] == "waiting_funds"


def test_review_local_holds_a_large_pr_for_its_approval(
    remote, config, app, github, capsys
):
    """Gate r3 (1): a 40.50 PR at a 40.00 gate never runs unapproved."""
    github.on("GET", PR_PATH + "/files", changed_files(20_000))
    launches = Launches()
    assert review_local(config, app, launches) == 2
    out = capsys.readouterr().out
    assert "above 20% of the monthly cap" in out
    assert launches.calls == [] and review_mints(app) == []
    (row,) = local_jobs(config)
    assert (row["state"], row["budget_usd"]) == ("waiting_ok", None)
    assert month_now(config).grants == 0


def test_the_claims_token_carries_the_rows_budget(remote, config, app, github):
    """Gate r3 (2): a 0.99 claim got a 2.00 token (the launcher's default)."""
    from columba.controller.ledger import TokenStore
    from columba.controller.state import State

    spend(config, 189.0)  # room 1.00: the grant is 0.99, not 3 x 0.52

    def issue_at_the_default(kwargs):
        kwargs["tokens"].issue(kwargs["review_id"], budget_usd=2.0, ttl_seconds=60)

    launches = Watching(during=issue_at_the_default)
    cli.cmd_review_local(  # the CLI's own token store
        config, 7, None, app=app, launch_fn=launches, context7_key=""
    )
    (row,) = launches.rows
    assert row["budget_usd"] == 0.99
    assert TokenStore(State(config.db_path)).budget_usd(row["review_id"]) == 0.99


def test_review_local_supersedes_the_older_head_of_its_pr(remote, config, app, github):
    """Gate r3 (3): the older head stayed queued and was claimed meanwhile."""
    add_job(config, pr=7, sha="c" * 40)
    launches = Watching()
    assert review_local(config, app, launches) == 0
    older, newer = launches.rows
    assert (older["state"], older["superseded_by"]) == ("superseded", remote.head_sha)
    assert newer["state"] == "running"


def test_a_pr_closed_before_issuance_gets_no_token(config, app, github):
    """Gate r3 (4): the stop request was recorded, yet the token was issued."""
    from columba.controller.ledger import TokenStore
    from columba.controller.queue import ClaimLost, Queue
    from columba.controller.state import State

    def close_the_pr(kwargs):
        Queue(State(config.db_path)).cancel_closed(set(), "site")
        assert kwargs["should_stop"]() == "cancelled:PR closed"
        with pytest.raises(ClaimLost):
            kwargs["tokens"].issue(kwargs["review_id"], budget_usd=1.56, ttl_seconds=9)

    launches = Watching("stopped", during=close_the_pr)
    cli.cmd_review_local(config, 7, None, app=app, launch_fn=launches, context7_key="")
    (row,) = local_jobs(config)
    assert (row["state"], row["reason"]) == ("cancelled", "PR closed")
    assert TokenStore(State(config.db_path)).budget_usd(row["review_id"]) is None


def test_an_interrupted_container_create_keeps_the_claim_for_recovery(
    remote, config, app, github
):
    """Gate r3 (5): the job was marked failed and its grant released while
    Docker still held the container."""
    import functools

    github.on("GET", TIP_PATH, {"object": {"sha": remote.base_sha}})
    docker = FakeDocker(fail="create-interrupted", down_cleanup=True)
    clock = Clock()
    real_launch = functools.partial(
        launcher.launch,
        docker=docker,
        remote_url=remote.url,
        clock=clock,
        sleep=clock.sleep,
    )
    with pytest.raises(KeyboardInterrupt):
        review_local(config, app, real_launch)
    assert docker.live  # the container may still exist
    (row,) = local_jobs(config)
    assert (row["state"], row["reason"]) == ("running", "cleanup unresolved")
    assert month_now(config).grants == Decimal(str(row["budget_usd"]))


@pytest.mark.parametrize("outcome", ["error", "invalid_findings"])
def test_a_review_local_run_that_did_not_succeed_ends_failed(
    config, app, github, outcome
):
    review_local(config, app, Launches(outcome))
    assert [row["state"] for row in local_jobs(config)] == ["failed"]


def test_review_local_keeps_the_grant_while_the_launcher_could_not_revoke(
    config, app, github, capsys
):
    launches = Launches()
    launches.cleanup = ("proxy_token_not_revoked",)
    assert review_local(config, app, launches) == 4
    (row,) = local_jobs(config)
    assert (row["state"], row["reason"]) == ("running", "cleanup unresolved")
    assert "budget stays reserved" in capsys.readouterr().out


@pytest.mark.parametrize(
    "error", [LaunchError("no"), KeyboardInterrupt(), BrokenPipeError()]
)
def test_a_launch_that_raises_is_left_to_recovery_then_retried(
    config, app, github, monkeypatch, capsys, error
):
    """Any exception keeps the claim (cleanup unconfirmed); the next
    review-local run holds the scheduler lease and recovers it first."""

    def explode(head, cfg, **kwargs):
        raise error

    if isinstance(error, LaunchError):
        assert review_local(config, app, explode) == 1
    else:
        with pytest.raises(type(error)):
            review_local(config, app, explode)
    (row,) = local_jobs(config)
    assert (row["state"], row["reason"]) == ("running", "cleanup unresolved")

    assert review_local(config, app, Launches()) == 0  # recovered, requeued, run
    (row,) = local_jobs(config)
    assert row["state"] == "done"


def test_two_overlapping_review_local_runs_never_share_the_scheduler(
    config, app, github, capsys
):
    second = []
    first = Watching(
        during=lambda kwargs: second.append(review_local(config, app, Launches()))
    )
    assert review_local(config, app, first) == 0
    assert second == [2]
    assert "scheduler is in use" in capsys.readouterr().out
    assert [row["state"] for row in local_jobs(config)] == ["done"]


def test_a_reviewed_head_is_not_reviewed_again(config, app, github, capsys):
    assert review_local(config, app, Launches()) == 0
    launches = Launches()
    assert review_local(config, app, launches) == 2
    assert "already done" in capsys.readouterr().out
    assert launches.calls == []


def test_review_local_claims_the_job_the_queue_holds_for_its_head(
    remote, config, app, github
):
    add_job(config, pr=7, sha=remote.head_sha)
    launches = Watching()
    assert review_local(config, app, launches) == 0
    (row,) = local_jobs(config)
    assert row["state"] == "done"


def test_launch_passes_a_claimed_review_id_to_prepare(config, monkeypatch):
    seen = {}

    def prepare(head, cfg, reader_token, **kwargs):
        seen.update(kwargs)
        raise LaunchError("stop here")

    monkeypatch.setattr(launcher, "prepare", prepare)
    monkeypatch.setattr(launcher, "check_agents", lambda: None)
    with pytest.raises(LaunchError):
        launcher.launch(
            None,
            config,
            app=None,
            tokens=FakeTokens(),
            reader_token="r",
            context7_key=None,
            on_progress=print,
            review_id="site-7-claimed",
            **quiet_world(config),
        )
    assert seen["review_id"] == "site-7-claimed"


def test_prepare_uses_a_given_review_id(remote, config):
    dirs = prepare(remote, config, review_id="site-7-abc1234-claimed")
    assert dirs.review_id == "site-7-abc1234-claimed"
    # story 1.4c: a private directory per attempt, named after the claim
    assert dirs.root.parent == (config.state_dir / "reviews").resolve()
    assert dirs.root.name.startswith("site-7-abc1234-claimed-")


@pytest.mark.parametrize("bad", ["", "a/b", "x" * 101, "a b", "\u00e9t\u00e9"])
def test_prepare_refuses_an_unsafe_review_id(remote, config, bad):
    with pytest.raises(LaunchError):
        prepare(remote, config, review_id=bad)


@pytest.mark.parametrize("name", [".github", "r" * 100, "a.b_c-d"])
def test_every_generated_review_id_is_one_prepare_accepts(remote, config, name):
    """Gate r2: generated and supplied ids follow one rule."""
    review_id = launcher.new_review_id(pull_head(remote, repo=name), NOW, "0badcafe")
    assert len(review_id) <= 100
    assert launcher._REVIEW_ID.fullmatch(review_id)


def test_prepare_refuses_to_generate_an_id_it_would_not_accept(remote, config):
    from columba.config import RepoConfig

    odd = dataclasses.replace(config, repos=(RepoConfig("a b", ("18.0",)),))
    with pytest.raises(LaunchError, match="review id"):
        launcher.prepare(
            pull_head(remote, repo="a b"), odd, "tok", remote_url=remote.url
        )
    assert not list((odd.state_dir / "reviews").glob("a b*"))


@pytest.mark.parametrize("dotted", [".", "..", ".hidden"])
def test_a_dotted_review_id_stays_inside_the_reviews_directory(remote, config, dotted):
    dirs = prepare(remote, config, review_id=dotted)
    assert dirs.root.parent == (config.state_dir / "reviews").resolve()


@pytest.mark.parametrize(("outcome", "code"), [("invalid_findings", 3), ("error", 4)])
def test_review_local_exit_code_follows_the_outcome(config, app, github, outcome, code):
    assert review_local(config, app, Launches(outcome)) == code


def test_review_local_is_a_cli_command(capsys):
    with pytest.raises(SystemExit) as exit_:
        cli.main(["review-local", "--help"])
    assert exit_.value.code == 0
    out = capsys.readouterr().out
    assert "--pr" in out and "--model" in out


def test_story_ac2_names_the_task_list_tools_the_cli_offers():
    from columba.runner import TOOLS

    root = Path(__file__).resolve().parents[1]
    story = (root / "docs/stories/1.4b-review-image-runner.md").read_text()
    ac2 = story[story.index("AC2") : story.index("AC3")]
    assert "TodoWrite" not in ac2
    for name in ("TaskCreate", "TaskGet", "TaskList", "TaskUpdate"):
        assert name in TOOLS and name in ac2


def test_dockerignore_admits_only_the_build_inputs():
    root = Path(__file__).resolve().parents[1]
    lines = [
        line.strip()
        for line in (root / ".dockerignore").read_text().splitlines()
        if line.strip() and not line.startswith("#")
    ]
    assert lines[0] == "*"
    allowed = {line[1:] for line in lines if line.startswith("!")}
    assert allowed == {
        "pyproject.toml",
        "uv.lock",
        "README.md",
        "columba/",
        "images/review/odoo-requirements.txt",
    }
    dockerfile = (root / "images/review/Dockerfile").read_text()
    copies = re.findall(r"^COPY (?!--from)(.+)$", dockerfile, re.M)
    sources = {s for c in copies for s in c.split()[:-1] if not s.startswith("--")}
    assert sources <= allowed | {"columba"}


# AC10: the real image reaches a fake proxy (needs Docker; never spends)


def fake_anthropic(host="127.0.0.1"):
    """A few lines of aiohttp on the host: record each request, answer an
    error the CLI does not retry. Returns (requests, port, stop)."""
    import asyncio

    from aiohttp import web

    seen = []

    async def handler(request):
        body = await request.read()
        try:
            model = json.loads(body).get("model")
        except ValueError:
            model = None
        seen.append(
            {
                "method": request.method,
                "path": request.path,
                "model": model,
                "authorization": request.headers.get("Authorization", ""),
                "x_api_key": "x-api-key" in request.headers,
            }
        )
        error = {"type": "invalid_request_error", "message": "fake proxy"}
        return web.json_response({"type": "error", "error": error}, status=400)

    loop = asyncio.new_event_loop()
    app = web.Application()
    app.router.add_route("*", "/{tail:.*}", handler)
    runner = web.AppRunner(app)
    loop.run_until_complete(runner.setup())
    site = web.TCPSite(runner, host, 0)
    loop.run_until_complete(site.start())
    port = site._server.sockets[0].getsockname()[1]
    thread = threading.Thread(target=loop.run_forever, daemon=True)
    thread.start()

    def stop():
        loop.call_soon_threadsafe(loop.stop)
        thread.join(5)

    return seen, port, stop


@pytest.mark.skipif(
    os.environ.get("COLUMBA_DOCKER_SMOKE") != "1",
    reason="set COLUMBA_DOCKER_SMOKE=1 to run against the real image",
)
def test_container_smoke_reaches_the_proxy_with_the_token(remote, config):
    seen, port, stop = fake_anthropic("127.0.0.1")
    review = dataclasses.replace(
        config.review,
        proxy_url_in_container=f"http://host.docker.internal:{port}",
        timeout_minutes=10,
    )
    cfg = dataclasses.replace(config, review=review)
    token = "smoke-" + secrets.token_hex(8)
    dirs = prepare(remote, cfg)
    try:
        result = do_run(
            dirs,
            launcher.Docker(),
            clock=time.monotonic,
            sleep=time.sleep,
            proxy_token=token,
            github_token="ghs_not_a_real_token",
            context7_key="",
        )
    finally:
        stop()
    messages = [r for r in seen if r["path"] == "/v1/messages"]
    assert messages, f"no request reached the fake proxy: {result}"
    assert all(r["authorization"] == f"Bearer {token}" for r in messages)
    assert not any(r["x_api_key"] for r in seen)
    record = json.loads((dirs.out / "run.json").read_text())
    assert record["outcome"] == "error"
    assert record["error"] == "api_status_400"
    assert record["session_id"]
    assert record["claude_code_version"]
    # Background calls use the configured background model, also via the proxy.
    assert {r["model"] for r in messages} <= {"claude-sonnet-5-5", "claude-haiku-5-5"}
    assert (result.outcome, result.error) == ("error", "no_checkpoint")
    left = subprocess.run(
        [
            "docker",
            "ps",
            "-aq",
            "--filter",
            f"label=columba.review_id={dirs.review_id}",
        ],
        capture_output=True,
        text=True,
    )
    assert left.stdout.strip() == ""  # the container is gone


@pytest.mark.skipif(
    os.environ.get("COLUMBA_DOCKER_SMOKE") != "1",
    reason="set COLUMBA_DOCKER_SMOKE=1 to build the real image",
)
def test_image_holds_no_file_from_docs_collab_or_var():
    root = Path(__file__).resolve().parents[1]
    name = f"dockerignore-probe-{secrets.token_hex(4)}"
    tag = f"columba-review:{name}"
    probes = [root / "var" / name, root / "docs" / "_collab" / name]
    made = [p.parent for p in probes if not p.parent.exists()]
    try:
        for probe in probes:
            probe.parent.mkdir(parents=True, exist_ok=True)
            probe.write_text("must not reach the image\n")
        build = ["docker", "build", "--platform", "linux/amd64", "-q", "-t", tag]
        build += ["-f", "images/review/Dockerfile", "."]
        subprocess.run(build, cwd=root, check=True, capture_output=True)
        found = subprocess.run(
            ["docker", "run", "--rm", "--user", "0", tag]
            + ["find", "/", "-xdev", "-name", name],
            capture_output=True,
            text=True,
        )
        assert found.returncode == 0 and found.stdout.strip() == ""
    finally:
        for probe in probes:
            probe.unlink(missing_ok=True)
        for directory in made:
            directory.rmdir()
        subprocess.run(["docker", "rmi", tag], capture_output=True)


def test_stop_is_polled_every_second_during_silence_and_freezes_output(remote, config):
    dirs = prepare(remote, config)
    clock = Clock()
    docker = FakeDocker(
        steps=[write(dirs, "run.json", {"outcome": "working"}), None, None, None]
    )
    tests_at = []
    reason = "cancelled:PR closed"

    def should_stop():
        tests_at.append(clock.now)
        return reason if clock.now >= 2 else None

    result = do_run(dirs, docker, clock, poll_seconds=10, should_stop=should_stop)
    assert tests_at[-1] == 2
    assert all(b - a <= 1 for a, b in zip(tests_at, tests_at[1:], strict=False))
    assert (result.outcome, result.error, result.cleanup) == ("stopped", reason, ())
    assert (dirs.out / "run.json").is_file()
    assert [call[0] for call in docker.calls if call[0] in {"kill", "rm"}] == [
        "kill",
        "rm",
    ]
    assert not docker.live


def test_launch_uses_the_claims_id_triage_and_budget_with_unique_attempt_dirs(
    remote, config, app
):
    from decimal import Decimal

    tokens = FakeTokens()
    review_id = "committed-claim"
    triage = {"areas": [{"name": "module", "files": ["module/a.py"]}]}
    kwargs = {"review_id": review_id, "triage": triage, "budget_usd": Decimal("1.23")}
    attempts = [
        do_launch(remote, config, app, tokens, LaunchDocker(remote), **kwargs)
        for _ in range(2)
    ]
    assert {attempt.review_id for attempt in attempts} == {review_id}
    assert len({attempt.session_dir for attempt in attempts}) == 2
    for attempt in attempts:
        job = json.loads((attempt.session_dir.parent / "job.json").read_text())
        # story 3.4 D1: the agent docs come from the base tree
        assert job["triage"] == {
            **triage,
            "agent_docs": ["AGENTS.md"],
            "instances": {
                "ch_pl": {"modules": [], "source": "unknown"},
                "nordic": {"modules": [], "source": "unknown"},
            },
            "companies": None,
            "mc_hints": [],
            "dependents": None,
            "dependents_more": {},
            "tour_edits": [],
        }
        assert job["review_id"] == review_id
    assert tokens.issued == [(review_id, 1.23, (120 + 15) * 60)] * 2
    assert all(isinstance(budget, float) for _, budget, _ in tokens.issued)


def test_scheduled_launch_preserves_the_outcome_if_only_github_revoke_failed(
    remote, config, app, fake
):
    failing_revocation(fake, [403])
    result = do_launch(
        remote, config, app, FakeTokens(), LaunchDocker(remote), review_id="claim"
    )
    assert (result.outcome, result.error) == ("ok", None)
    assert result.cleanup == ("github_token_not_revoked",)


def test_launch_passes_stop_requests_to_the_container_supervisor(remote, config, app):
    tokens = FakeTokens()
    clock = Clock()
    docker = FakeDocker(steps=[None] * 5)

    def should_stop():
        return "cancelled:PR closed" if clock.now >= 1 else None

    result = do_launch(
        remote, config, app, tokens, docker, clock, should_stop=should_stop
    )
    assert (result.outcome, result.error) == ("stopped", "cancelled:PR closed")
    assert result.cleanup == ()
    assert not docker.live and not tokens.live


def test_image_build_checks_tools_before_replacing_the_old_image(
    cfg, tmp_path, monkeypatch
):
    from columba.controller import image

    cfg = dataclasses.replace(cfg, state_dir=tmp_path / "state")
    versions = {
        "claude-agent-sdk": "2.0",
        "claude-code": "2.1",
        "pre-commit": "4.7",
        "ruff": "0.18",
    }
    calls = []

    def docker(args, **kwargs):
        assert args[0] == "docker"
        calls.append(args[1:])
        output = json.dumps(versions) if args[1] == "run" else ""
        if args[1:3] == ["image", "inspect"]:
            output = "sha256:" + "a" * 64
        return subprocess.CompletedProcess(args, 0, stdout=output)

    monkeypatch.setattr(image.subprocess, "run", docker)
    image.build_image(cfg)
    build, probe, inspect, tag, discard = calls
    assert build[:5] == ["build", "--platform", "linux/amd64", "--pull", "--build-arg"]
    assert build[-3:] == ["-f", "images/review/Dockerfile", "."]
    stage = build[build.index("-t") + 1]
    assert stage != cfg.review.image
    assert probe[:2] == ["run", "--rm"] and stage in probe
    assert probe[probe.index("--network") + 1] == "none"
    assert inspect == ["image", "inspect", "--format", "{{.Id}}", cfg.review.image]
    assert tag == ["image", "tag", stage, cfg.review.image]
    assert discard == ["image", "rm", stage]
    metadata = json.loads((cfg.state_dir / "image.json").read_text())
    built_at = datetime.fromisoformat(metadata["built_at"])
    assert built_at.tzinfo == UTC
    assert "columba.built_at=" + metadata["built_at"] in build
    assert "TOOLS_REFRESH=" + built_at.strftime("%Y-%m-%dT%H") in build
    assert metadata["versions"] == versions


@pytest.mark.parametrize("failure", ["build", "run"])
def test_failed_image_build_leaves_old_tag_and_metadata(
    cfg, tmp_path, monkeypatch, failure
):
    from columba.controller import image

    cfg = dataclasses.replace(cfg, state_dir=tmp_path)
    (tmp_path / "image.json").write_text("old manifest")
    calls = []

    def docker(args, **kwargs):
        calls.append(args[1:])
        if args[1] == failure:
            raise subprocess.CalledProcessError(1, args)
        return subprocess.CompletedProcess(args, 0, stdout="")

    monkeypatch.setattr(image.subprocess, "run", docker)
    with pytest.raises(image.ImageBuildError):
        image.build_image(cfg)
    assert not any(call[:2] == ["image", "tag"] for call in calls)
    assert (tmp_path / "image.json").read_text() == "old manifest"


@pytest.mark.parametrize(
    ("label", "hours", "stale"),
    [
        ("2026-11-19T09:15:00Z", 1, False),
        ("2026-11-18T10:15:00+00:00", 24, False),
        ("2026-11-18T09:15:00+00:00", 25, True),
        ("2026-11-18", None, True),
        ("", None, True),
        (None, None, True),
    ],
)
def test_image_freshness_from_the_image_label(cfg, monkeypatch, label, hours, stale):
    from columba.controller import image

    class FrozenDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return NOW.astimezone(tz)

    def docker(args, **kwargs):
        assert args[1:3] == ["image", "inspect"]
        if label is None:
            raise subprocess.CalledProcessError(1, args)
        return subprocess.CompletedProcess(args, 0, stdout=label)

    monkeypatch.setattr(image.subprocess, "run", docker)
    monkeypatch.setattr(image, "datetime", FrozenDateTime)
    assert image.image_age_hours(cfg) == hours
    assert image.image_is_stale(cfg) is stale


def test_dockerfile_refreshes_tools_after_frozen_install():
    dockerfile = Path("images/review/Dockerfile").read_text()
    _, refresh = dockerfile.rsplit("RUN uv sync --frozen", 1)
    _, install = refresh.split("ARG TOOLS_REFRESH", 1)
    install = install.split("\n\n", 1)[0]
    assert "uv pip install" in install
    assert all(
        package in install for package in ("claude-agent-sdk", "pre-commit", "ruff")
    )


def test_stop_requested_during_create_keeps_the_container_from_starting(remote, config):
    dirs = prepare(remote, config)
    reason = None

    class StopDuringCreate(FakeDocker):
        def create(self, args, env):
            nonlocal reason
            cid = super().create(args, env)
            reason = "cancelled:PR closed"
            return cid

    docker = StopDuringCreate()
    result = do_run(dirs, docker, should_stop=lambda: reason)
    assert (result.outcome, result.error) == ("stopped", reason)
    assert not any(call[0] == "start" for call in docker.calls)
    assert not docker.live


def test_a_refused_stop_read_never_lets_the_container_start(remote, config):
    """A stop may have committed while the database refuses the read: the
    check before start never takes that for "no stop" (it reads again,
    then ends the review); nothing starts and the container is removed."""
    dirs = prepare(remote, config)
    created = threading.Event()

    class RefusedAfterCreate(FakeDocker):
        def create(self, args, env):
            cid = super().create(args, env)
            created.set()
            return cid

    def should_stop():
        if created.is_set():
            raise sqlite3.OperationalError("database is locked")
        return None

    docker = RefusedAfterCreate()
    with pytest.raises(sqlite3.OperationalError):
        do_run(dirs, docker, should_stop=should_stop)
    assert not any(call[0] == "start" for call in docker.calls)
    assert not docker.live


def test_an_exit_seen_after_the_deadline_is_a_timeout(remote, config):
    """A round stalled past the deadline (a busy stop read) during which
    the container exited: the deadline is tested before the exit."""
    dirs = prepare(remote, config)
    clock = Clock()
    docker = FakeDocker(steps=[None] * 10_000)
    stalled, rounds = [], []

    def should_stop():
        main = threading.current_thread() is threading.main_thread()
        if main and docker.proc is not None:
            rounds.append(None)
        if len(rounds) == 3 and not stalled:  # in the supervision loop
            stalled.append(None)
            clock.sleep(24 * 3600)  # the read waited past the deadline
            docker.proc.done = True  # meanwhile the container exited
        return None

    result = do_run(dirs, docker, clock, should_stop=should_stop)
    assert stalled and result.error == "timeout"


def test_concurrent_image_builds_keep_metadata_with_the_tagged_image(
    cfg, tmp_path, monkeypatch
):
    from columba.controller import image

    cfg = dataclasses.replace(cfg, state_dir=tmp_path)
    first_tagged = threading.Event()
    second_probed = threading.Event()
    second_done = threading.Event()
    by_stage = {}
    current = None

    def docker(args, **kwargs):
        nonlocal current
        output = ""
        name = threading.current_thread().name
        if args[1] == "build":
            stage = args[args.index("-t") + 1]
            by_stage[stage] = name
        if args[1] == "run":
            if name == "second":
                second_probed.set()
                assert first_tagged.wait(5)
            output = json.dumps(
                dict.fromkeys(
                    ("claude-agent-sdk", "claude-code", "pre-commit", "ruff"), name
                )
            )
        if args[1:3] == ["image", "inspect"]:
            output = "sha256:" + "a" * 64
        if args[1:3] == ["image", "tag"]:
            current = args[3]
            if name == "first":
                first_tagged.set()
                assert second_probed.wait(5)
                second_done.wait(0.5)
        if args[1:3] == ["image", "rm"] and name == "second":
            second_done.set()
        return subprocess.CompletedProcess(args, 0, stdout=output)

    monkeypatch.setattr(image.subprocess, "run", docker)

    def build(name):
        threading.current_thread().name = name
        image.build_image(cfg)

    with ThreadPoolExecutor(2) as pool:
        one = pool.submit(build, "first")
        two = pool.submit(build, "second")
        one.result(6)
        two.result(6)
    metadata = json.loads((tmp_path / "image.json").read_text())
    assert metadata["versions"]["ruff"] == by_stage[current]


@pytest.mark.parametrize("blocked_at", ["start", "progress"])
def test_stop_is_checked_and_the_container_is_ended_during_a_blocking_call(
    remote, config, blocked_at
):
    dirs = prepare(remote, config)
    blocked = threading.Event()
    removed = threading.Event()
    poll_delays = []
    finished_while_blocked = []
    reason = "cancelled:PR closed"
    started_at = 0.0

    def hold():
        nonlocal started_at
        started_at = time.monotonic()
        blocked.set()
        finished_while_blocked.append(removed.wait(1.35))
        blocked.clear()

    class SlowDocker(FakeDocker):
        def start(self, cid, log=None):
            waiter = super().start(cid, log)
            if blocked_at == "start":
                hold()
            return waiter

        def rm(self, cid):
            super().rm(cid)
            removed.set()

    def should_stop():
        if blocked.is_set():
            poll_delays.append(time.monotonic() - started_at)
            return reason
        return None

    progress_line = {"ts": "2026-11-19T10:15:00+00:00", "step": "reviewing"}
    docker = SlowDocker(
        steps=[write(dirs, "progress.jsonl", json.dumps(progress_line) + "\n")]
    )
    result = do_run(
        dirs,
        docker,
        clock=time.monotonic,
        sleep=time.sleep,
        poll_seconds=1.0,
        proxy_token="pt",
        github_token="gh",
        context7_key=None,
        on_progress=lambda _: hold() if blocked_at == "progress" else None,
        should_stop=should_stop,
    )
    assert (result.outcome, result.error, result.cleanup) == ("stopped", reason, ())
    assert finished_while_blocked == [True]
    assert 0 <= poll_delays[0] <= 1
    assert not docker.live


def test_long_repo_claim_id_is_valid_for_prepare(remote, config):
    name = "r" * 75
    repo = dataclasses.replace(config.repos[0], name=name)
    config = dataclasses.replace(config, repos=(repo,))
    head = pull_head(remote, repo=name)
    nonce = "1badcafe"
    claim = launcher.new_review_id(head, NOW, nonce)
    dirs = launcher.prepare(
        head, config, "reader", review_id=claim, remote_url=remote.url
    )
    assert len(dirs.review_id) <= 100
    assert dirs.review_id.endswith(f"-{nonce}")
    assert json.loads(dirs.job.read_text())["review_id"] == dirs.review_id


@pytest.mark.parametrize("had_image", [True, False])
def test_image_build_restores_the_previous_id_if_manifest_replacement_fails(
    cfg, tmp_path, monkeypatch, had_image
):
    from columba.controller import image

    cfg = dataclasses.replace(cfg, state_dir=tmp_path)
    manifest = tmp_path / "image.json"
    manifest.write_text("old manifest")
    old_id = "sha256:" + "a" * 64 if had_image else None
    new_id = "sha256:" + "b" * 64
    staged = None
    active = old_id

    def docker(args, **kwargs):
        nonlocal active, staged
        output = ""
        if args[1] == "build":
            staged = args[args.index("-t") + 1]
        elif args[1] == "run":
            output = json.dumps(
                dict.fromkeys(
                    ("claude-agent-sdk", "claude-code", "pre-commit", "ruff"), "1"
                )
            )
        elif args[1:3] == ["image", "inspect"]:
            assert args[-1] == cfg.review.image
            if active is None:
                raise subprocess.CalledProcessError(1, args, stderr="No such image")
            output = active
        elif args[1:3] == ["image", "tag"]:
            active = new_id if args[3] == staged else args[3]
            assert args[-1] == cfg.review.image
        elif args[1:3] == ["image", "rm"] and args[-1] == cfg.review.image:
            active = None
        return subprocess.CompletedProcess(args, 0, stdout=output)

    def replace_manifest(self, destination):
        assert destination == manifest and active == new_id
        raise OSError("rename failed")

    monkeypatch.setattr(image.subprocess, "run", docker)
    monkeypatch.setattr(Path, "replace", replace_manifest)
    with pytest.raises(image.ImageBuildError):
        image.build_image(cfg)
    assert manifest.read_text() == "old manifest"
    assert active == old_id


def test_latched_stop_wins_when_docker_wait_reports_killed_exit(remote, config):
    dirs = prepare(remote, config)
    polling = threading.Event()
    removed = threading.Event()
    reason = "cancelled:PR closed"

    class KilledWaiter(FakeProc):
        def poll(self):
            polling.set()
            assert removed.wait(1.35)
            return 137

    class CancelledDocker(FakeDocker):
        def wait(self, cid):
            return KilledWaiter([], code=137)

        def rm(self, cid):
            super().rm(cid)
            removed.set()

    docker = CancelledDocker()
    result = do_run(
        dirs,
        docker,
        clock=time.monotonic,
        sleep=time.sleep,
        poll_seconds=1.0,
        proxy_token="pt",
        github_token="gh",
        context7_key=None,
        should_stop=lambda: reason if polling.is_set() else None,
    )
    assert removed.is_set() and not docker.live
    assert (result.outcome, result.error, result.cleanup) == ("stopped", reason, ())


@pytest.mark.parametrize("phase", ["preparation", "github mint"])
def test_launch_monitors_preparation_and_checks_before_each_credential(
    remote, config, app, monkeypatch, phase
):
    requested = threading.Event()
    observed = threading.Event()
    phase_polled = []
    reason = "cancelled:PR closed"

    def hold():
        requested.set()
        phase_polled.append(observed.wait(1.35))

    if phase == "preparation":
        original_prepare = launcher.prepare

        def slow_prepare(*args, **kwargs):
            hold()
            return original_prepare(*args, **kwargs)

        monkeypatch.setattr(launcher, "prepare", slow_prepare)
    else:
        original_mint = app.mint

        def slow_mint(scope):
            token = original_mint(scope)
            hold()
            return token

        monkeypatch.setattr(app, "mint", slow_mint)

    def should_stop():
        if requested.is_set():
            observed.set()
            return reason
        return None

    tokens = FakeTokens()
    docker = FakeDocker()
    result = do_launch(remote, config, app, tokens, docker, should_stop=should_stop)
    assert (result.outcome, result.error, result.cleanup) == ("stopped", reason, ())
    assert phase_polled == [True]
    expected_mints = 0 if phase == "preparation" else 1
    assert len(app.bodies) == len(app.revoked) == expected_mints
    assert tokens.issued == []
    assert not any(call[0] == "create" for call in docker.calls)


@pytest.mark.parametrize("had_image", [True, False])
def test_image_build_reconciles_the_tag_when_docker_loses_its_acknowledgement(
    cfg, tmp_path, monkeypatch, had_image
):
    from columba.controller import image

    cfg = dataclasses.replace(cfg, state_dir=tmp_path)
    manifest = tmp_path / "image.json"
    manifest.write_text("old manifest")
    old_id = "sha256:" + "a" * 64 if had_image else None
    new_id = "sha256:" + "b" * 64
    active = old_id
    observed = []

    def docker(args, **kwargs):
        nonlocal active
        output = ""
        if args[1] == "run":
            output = json.dumps(
                dict.fromkeys(
                    ("claude-agent-sdk", "claude-code", "pre-commit", "ruff"), "1"
                )
            )
        elif args[1:3] == ["image", "inspect"]:
            assert args[-1] == cfg.review.image
            observed.append(active)
            if active is None:
                raise subprocess.CalledProcessError(1, args, stderr="No such image")
            output = active
        elif args[1:3] == ["image", "tag"]:
            if args[3].startswith("columba-image-build:"):
                active = new_id
                raise subprocess.CalledProcessError(
                    1, args, stderr="acknowledgement lost"
                )
            active = args[3]
        elif args[1:3] == ["image", "rm"] and args[-1] == cfg.review.image:
            active = None
        return subprocess.CompletedProcess(args, 0, stdout=output)

    monkeypatch.setattr(image.subprocess, "run", docker)
    with pytest.raises(image.ImageBuildError):
        image.build_image(cfg)
    assert manifest.read_text() == "old manifest"
    assert active == old_id
    assert observed == [old_id, new_id, old_id]


# --- story 1.6 AC7: a launch error says whether anything was issued ---------


def test_errors_before_issuance_are_marked_so(
    remote, config, app, monkeypatch, tmp_path
):
    tokens = FakeTokens()
    with pytest.raises(PRMoved) as moved:
        launcher.launch(
            pull_head(remote, head_sha=remote.base_sha),
            config,
            app=app,
            tokens=tokens,
            reader_token="r",
            context7_key="",
            on_progress=lambda s: None,
            docker=FakeDocker(),
            remote_url=remote.url,
            **quiet_world(config),
        )
    assert moved.value.before_issuance
    monkeypatch.setattr(launcher, "AGENTS_DIR", tmp_path / "no-agents")
    with pytest.raises(LaunchError) as missing:
        do_launch(remote, config, app, tokens, LaunchDocker(remote))
    assert missing.value.before_issuance
    assert tokens.issued == [] and app.bodies == []


def test_errors_after_issuance_are_not_marked(remote, config, app):
    class Refusing(FakeTokens):
        def issue(self, review_id, **kwargs):
            raise LaunchError("refused at issuance")

    with pytest.raises(LaunchError) as refused:
        do_launch(remote, config, app, Refusing(), LaunchDocker(remote))
    assert app.bodies  # the review's GitHub token was minted first
    assert not refused.value.before_issuance
    assert not LaunchError("plain").before_issuance


# --- story 1.6: review-local takes the lease before anything writes ------------


def test_review_local_takes_the_lease_before_its_enqueue(config, app, github, capsys):
    from columba.controller.queue import Scheduler

    holder = Scheduler(
        config.db_path,
        config,
        approval=lambda job: True,
        month_position=lambda *a: None,
        decide=lambda *a, **k: None,
        start=lambda *a: None,
    )
    holder.acquire()
    try:
        launches = Launches()
        assert review_local(config, app, launches) == 2
        assert "scheduler is in use" in capsys.readouterr().out
        assert launches.calls == [] and review_mints(app) == []
        assert not config.db_path.exists() or local_jobs(config) == []
    finally:
        holder.close()


# --- story 3.2: resume, the session, the GitHub token file ------------------

from tests.test_runner import SESSION  # noqa: E402


def test_a_resume_refuses_a_directory_of_another_head(remote, config, app):
    tokens = FakeTokens()
    dirs_seen = []
    do_launch(
        remote,
        config,
        app,
        tokens,
        LaunchDocker(remote),
        review_id="claim-1",
        on_review_dir=dirs_seen.append,
    )
    (root,) = dirs_seen
    job = json.loads((root / "job.json").read_text())
    (root / "job.json").write_text(json.dumps({**job, "head_sha": "f" * 40}))
    issued = len(tokens.issued)
    with pytest.raises(LaunchError) as raised:
        do_launch(
            remote,
            config,
            app,
            tokens,
            LaunchDocker(remote),
            review_id="claim-1",
            resume=launcher.Resume(root, SESSION),
        )
    assert raised.value.before_issuance
    assert len(tokens.issued) == issued


def test_a_session_line_is_not_a_step_and_is_reported(remote, config):
    dirs = prepare(remote, config)
    sessions, steps = [], []
    line = json.dumps({"ts": "x", "step": "session", "session_id": SESSION})
    bad = json.dumps({"ts": "x", "step": "session", "session_id": "../etc"})
    docker = FakeDocker(
        [
            lambda: (dirs.out / "progress.jsonl").write_text(
                f"{bad}\n{line}\n" + json.dumps({"ts": "x", "step": "reviewing"}) + "\n"
            ),
            *run_ok_steps(dirs, remote),
        ]
    )
    result = do_run(dirs, docker, progress=steps, on_session=sessions.append)
    assert result.outcome == "ok"
    assert sessions == [SESSION] and steps == ["reviewing"]


def test_a_resumed_session_does_not_read_its_old_progress_again(remote, config):
    dirs = prepare(remote, config)
    old = json.dumps({"ts": "x", "step": "phase A done"})
    (dirs.out / "progress.jsonl").write_text(old + "\n")
    reader = launcher.ProgressReader(dirs.out, skip_existing=True)
    assert reader.read_new() == []
    with open(dirs.out / "progress.jsonl", "a") as f:
        f.write(json.dumps({"ts": "x", "step": "reviewing"}) + "\n")
    assert reader.read_new() == ["reviewing"]


class Minting:
    """A token minter with numbered tokens; records revocations."""

    def __init__(self, fail_at=()):
        self.minted, self.revoked = [], []
        self.fail_at = set(fail_at)

    def mint(self, scope):
        number = len(self.minted) + 1
        if number in self.fail_at:
            self.fail_at.discard(number)
            raise httpx.ConnectError("down")
        token = f"ghs_{number}"
        self.minted.append(token)
        return token

    def revoke(self, token):
        self.revoked.append(token)


def test_the_github_token_is_renewed_every_40_minutes_and_all_are_revoked(
    remote, config
):
    """Story 3.2 D6: a long session keeps a valid token; every token
    minted is a secret of the run and is revoked at the end."""
    long = dataclasses.replace(
        config, review=dataclasses.replace(config.review, timeout_minutes=90)
    )
    minter = Minting(fail_at={3})  # one failed renewal: retried a minute later
    seen = []
    docker = LaunchDocker(remote, steps=[])
    real_start = docker.start

    def start(cid, log=None):
        proc = real_start(cid, log)
        github = Path(mounts(docker.args)["/review/github"][0]) / "token"
        ticks = [lambda: seen.append((github.read_text(), list(minter.revoked)))]
        ticks *= 85 * 60
        docker.proc.steps = ticks + docker.proc.steps
        return proc

    docker.start = start
    clock = Clock()
    result = launcher.launch(
        pull_head(remote),
        long,
        app=minter,
        tokens=FakeTokens(),
        reader_token="reader",
        context7_key="c7",
        on_progress=lambda s: None,
        docker=docker,
        remote_url=remote.url,
        clock=clock,
        sleep=clock.sleep,
        **quiet_world(long),
    )
    assert result.outcome == "ok"
    assert minter.minted == ["ghs_1", "ghs_2", "ghs_3"]
    # renewed at 40 min, then a failed mint at 80 min retried at 81
    # the token a renewal replaces is revoked at once (gate r1 #1)
    assert seen[0] == ("ghs_1", [])
    assert seen[41 * 60] == ("ghs_2", ["ghs_1"])
    assert seen[-1] == ("ghs_3", ["ghs_1", "ghs_2"])
    assert set(minter.minted) <= set(result.secrets)
    assert minter.revoked == minter.minted
    root = result.frozen.dir.parent
    assert (root / "github" / "token").read_text() == ""


# -- story 7.2: the E7 path ---------------------------------------------------------


def test_a_live_prepare_lays_out_the_attempt_and_the_previous_review(remote, config):
    from columba.controller import delta, environment

    previous = {"schema_version": 3, "head_sha": "e" * 40, "findings": []}
    archive = delta.archive_dir(config, "site", 7, "e" * 40)
    archive.mkdir(parents=True)
    (archive / "notes.json").write_text(json.dumps({"schema_version": 1}))
    triage = {"previous": {"head_sha": "e" * 40}, "areas": []}
    dirs = prepare(
        remote,
        config,
        triage=triage,
        previous_findings=previous,
        e2e=environment.E2EStart(environment.NO_STACK),
    )
    assert dirs.live and dirs.attempt == 1
    assert dirs.out == dirs.root / "attempts" / "1" / "out" and dirs.out.is_dir()
    for path in (dirs.env, dirs.evidence, dirs.odoo_data, dirs.companions):
        assert path.is_dir()
    assert sorted(p.name for p in dirs.previous.iterdir()) == [
        "findings.json",
        "notes.json",
    ]
    assert json.loads((dirs.previous / "notes.json").read_text()) == {
        "schema_version": 1
    }
    args = launcher.container_args(dirs)
    assert mounts(args)["/review/out"] == (str(dirs.out), False)
    assert mounts(args)["/review/env"] == (str(dirs.env), True)
    assert "/review/handover" not in mounts(args)


class LiveDocker(LaunchDocker):
    """Records the network join; checks env/ is written before create."""

    def __init__(self, remote, window, **kwargs):
        super().__init__(remote, **kwargs)
        self.window = window
        self.env_at_create = None

    def create(self, args, env):
        out = Path(mounts(args)["/review/env"][0])
        self.env_at_create = sorted(p.name for p in out.iterdir())
        return super().create(args, env)

    def connect(self, network, cid):
        self.calls.append(("connect", network, cid))

    def start(self, cid, log=None):
        self.window_open_at_start = bool(self.window._open)
        out = Path(mounts(self.args)["/review/out"][0])
        self.steps = [lambda: write_live(out, self.remote.head_sha)]
        return FakeDocker.start(self, cid, log)


def live_files(head_sha: str) -> dict[str, dict]:
    """A live session's static checkpoint (story 7.5) for `head_sha`."""
    root = Path("columba/schemas")
    notes = json.loads((root / "notes-sample.json").read_text())
    findings = json.loads((root / "findings-v6-sample.json").read_text())
    for item in findings["findings"]:
        item["verified"] = {"state": "read", "how": None, "cases": []}
    notes["head_sha"] = findings["head_sha"] = head_sha
    return {"notes.json": notes, "findings.json": findings}


def write_live(out: Path, head_sha: str) -> None:
    for name, data in live_files(head_sha).items():
        (out / name).write_text(json.dumps(data))


def _live_world(config, tmp_path):
    from columba.controller import stack
    from columba.controller.staging import Window
    from columba.controller.state import State
    from tests.test_environment import FakePg

    root = tmp_path / "stack"
    for parent in stack.PARENTS:
        (root / parent).mkdir(parents=True)
        (root / parent / ".gitmodules").write_text(
            '[submodule "site"]\n\tpath = site\n\turl = ../site\n'
        )
    synced = datetime.now(UTC) - timedelta(hours=3)
    (root / "revisions.json").write_text(
        json.dumps({"odoo": "a" * 40, "synced_at": synced.isoformat()})
    )
    config = dataclasses.replace(
        config, e2e=dataclasses.replace(config.e2e, enabled=True, stack_dir=root)
    )
    state = State(tmp_path / "state.sqlite3")
    pg = FakePg()

    class Status:
        usable, reason, dataset, age_days, oid = True, None, "anonymized", 2.0, 42
        identity = "42-copy"

    deps = launcher.E2EDeps(pg, lambda s, c: Status())

    class FakeStaging:
        window = Window()

        def urls(self, token):
            return (f"http://s/t/{token}/connect/", f"http://s/t/{token}/token")

    staging = FakeStaging()
    opened = []
    real_open = staging.window.open
    staging.window.open = lambda rid: (opened.append(rid), real_open(rid))
    return config, state, pg, deps, staging, opened


def test_a_live_launch_prepares_the_environment_and_cleans_it_up(
    remote, config, app, tmp_path
):
    from columba.controller import environment

    config, state, pg, deps, staging, opened = _live_world(config, tmp_path)
    tokens = FakeTokens()
    docker = LiveDocker(remote, staging.window)
    result = do_launch(
        remote,
        config,
        app,
        tokens,
        docker,
        state=state,
        e2e_deps=deps,
        staging=staging,
    )
    assert result.outcome == "ok" and result.stop is None, result
    assert "env.json" in docker.env_at_create and "db.env" in docker.env_at_create
    assert len([n for n in docker.env_at_create if n.endswith(".conf")]) == 8
    names = [c[0] for c in docker.calls]
    assert names.index("create") < names.index("connect") < names.index("start")
    assert docker.calls[names.index("connect")][1] == config.e2e.network
    assert opened == [result.review_id] and docker.window_open_at_start
    assert not staging.window.is_open(result.review_id)
    assert tokens.issued[0][2] == (config.review.timeout_minutes + 15) * 60
    assert pg.calls[0][0] == "create_review_dbs"
    assert pg.calls[-1] == ("drop_review_dbs", result.review_id)
    review_dir = Path(mounts(docker.args)["/review/out"][0]).parents[2]
    generated = environment.generated_secrets(review_dir)
    assert generated and set(generated) <= set(result.secrets)
    status = json.loads((review_dir / "collected" / "env-status.json").read_text())
    assert status["e2e"] == "runs"
    # story 8.5 D3: the stack this attempt used, and its age
    assert status["stack_age_hours"] == 3.0
    used = json.loads((review_dir / "attempts" / "1" / "stack.json").read_text())
    assert used["odoo"] == "a" * 40
    assert not (review_dir / "pr").exists() and not (review_dir / "base").exists()
    # the GitHub token is never revoked mid-run on the E7 path
    assert app.revoked and len(app.bodies) == 1
    # gate A1: the proxy token and every GitHub token in the guard record
    assert tokens_recorded(review_dir, result)


def test_no_sync_replaces_the_stack_until_the_cleanup_ended(
    remote, config, app, tmp_path
):
    """Story 8.5 D6."""
    from columba.controller import stack

    config, state, pg, deps, staging, _ = _live_world(config, tmp_path)
    seen = []

    def in_use(*args):
        try:
            with stack._unused(config):
                seen.append("free")
        except stack.StackInUse:
            seen.append("in use")

    create, drop = pg.create_review_dbs, pg.drop_review_dbs
    pg.create_review_dbs = lambda *a, **kw: (in_use(), create(*a, **kw))[1]
    pg.drop_review_dbs = lambda *a, **kw: (in_use(), drop(*a, **kw))[1]
    docker = LiveDocker(remote, staging.window)
    result = do_launch(
        remote,
        config,
        app,
        FakeTokens(),
        docker,
        state=state,
        e2e_deps=deps,
        staging=staging,
    )
    assert result.outcome == "ok"
    in_use()
    assert seen == ["in use", "in use", "free"]


def tokens_recorded(review_dir, result):
    from columba.controller import environment

    generated = set(environment.generated_secrets(review_dir))
    issued = [s for s in result.secrets if s.startswith(("pt-", "ghs_"))]
    return issued and set(issued) <= generated


def test_a_failure_after_the_environment_still_drops_it(
    remote, config, app, tmp_path, monkeypatch
):
    """Gate A7: granting permissions fails after the databases exist."""
    config, state, pg, deps, staging, _ = _live_world(config, tmp_path)
    real = launcher._grant_reviewer
    calls = []

    def grant(dirs):
        calls.append(dirs)
        if len(calls) > 1:  # the one after Environment.prepare()
            raise OSError("chmod failed")
        real(dirs)

    monkeypatch.setattr(launcher, "_grant_reviewer", grant)
    tokens = FakeTokens()
    with pytest.raises(OSError):
        do_launch(
            remote,
            config,
            app,
            tokens,
            LiveDocker(remote, staging.window),
            state=state,
            e2e_deps=deps,
            staging=staging,
        )
    names = [c[0] for c in pg.calls]
    assert names[0] == "create_review_dbs" and names[-1] == "drop_review_dbs"
    assert tokens.revoked  # and every credential ended


def test_a_renewed_github_token_is_recorded_before_the_file_holds_it(tmp_path):
    """Gate A1: renewals too; one that cannot be recorded is never used."""
    seen = []
    tokens = iter(["ghs_1", "ghs_2", "ghs_3"])
    revoked = []

    def record(token):
        assert not (tmp_path / "token").exists() or (
            (tmp_path / "token").read_text() != token
        )
        if token == "ghs_3":
            raise OSError("disk full")
        seen.append(token)

    access = launcher.GitHubAccess(
        tmp_path,
        lambda: next(tokens),
        lambda t: revoked.append(t) or True,
        on_token=record,
    )
    access.start()
    access.renew(0.0)
    access.renew(launcher.GITHUB_RENEW_SECONDS + 1)
    assert seen == ["ghs_1", "ghs_2"]
    access.renew(2 * launcher.GITHUB_RENEW_SECONDS + 2)
    assert (tmp_path / "token").read_text() == "ghs_2"
    assert "ghs_3" in revoked and "ghs_3" not in access.unrevoked()


# -- story 7.5: one live session: wrap-up, final reserve, stops, collection --


class Signals:
    """The proxy's final reserve as the supervisor sees it (FinalSignals)."""

    def __init__(self, *, due_after=None, exhausted=False):
        self.due_after = due_after  # final_due from this many asks on
        self.asks = 0
        self.due = False
        self.opened = False
        self.latched = exhausted
        self.calls: list[str] = []

    def final_due(self, review_id):
        self.asks += 1
        if self.due_after is not None and self.asks >= self.due_after:
            self.due = True
        return self.due

    def open_final(self, review_id):
        self.calls.append("open_final")
        first = not self.opened
        self.opened = True
        return first

    def final_open(self, review_id):
        return self.opened

    def exhausted(self, review_id):
        return self.latched


class SessionDocker(LiveDocker):
    """Plays a live session: `steps(out, env)` returns the container's
    steps (one per supervision round), then it exits with `code`."""

    def __init__(self, remote, window, steps, **kwargs):
        super().__init__(remote, window, **kwargs)
        self.make_steps = steps

    def start(self, cid, log=None):
        self.window_open_at_start = bool(self.window._open)
        out = Path(mounts(self.args)["/review/out"][0])
        env = Path(mounts(self.args)["/review/env"][0])
        self.steps = self.make_steps(out, env)
        return FakeDocker.start(self, cid, log)


def live_launch(remote, config, app, tmp_path, steps, *, code=0, **kwargs):
    config, state, pg, deps, staging, _ = _live_world(config, tmp_path)
    docker = SessionDocker(remote, staging.window, steps, code=code)
    kwargs.setdefault("final_signals", Signals())
    result = do_launch(
        remote,
        config,
        app,
        FakeTokens(),
        docker,
        state=state,
        e2e_deps=deps,
        staging=staging,
        poll_seconds=60,
        **kwargs,
    )
    root = Path(mounts(docker.args)["/review/out"][0]).parents[2]
    return result, root, config


def stop_json(root):
    return json.loads((root / "collected" / "stop.json").read_text())


def final_turn_line():
    from columba import phases

    return phases.event_line(phases.Event("final_turn", phases.now(), phases.now()))


def test_a_live_job_json_carries_the_attempt_env_and_limits(remote, config, tmp_path):
    from columba.controller import environment

    config = _live_world(config, tmp_path)[0]
    dirs = prepare(remote, config, e2e=environment.E2EStart("runs"))
    job = json.loads(dirs.job.read_text())
    assert "phase" not in job and "dataset" not in job and "e2e" not in job
    assert job["env"] == "/review/env/env.json"
    assert job["databases"] == ["anon", "scratch"] and job["attempt"] == 1
    assert job["timeout_minutes"] == config.review.timeout_minutes
    assert job["target_minutes"] == config.review.target_minutes
    assert job["final_turn_minutes"] == config.review.final_turn_minutes
    assert job["final_turn_max_output_tokens"] == 8000
    assert job["max_output_tokens"] == 32000  # M2
    assert job["carried_invocations"] == []
    loaded = runner.load_job(dirs.job)
    assert loaded.attempt == 1 and loaded.max_output_tokens == 32000
    no_stack = prepare(remote, config, e2e=environment.E2EStart("no_stack"))
    assert json.loads(no_stack.job.read_text())["databases"] == []


def test_the_timeout_default_is_the_live_sessions():
    from columba.config import ReviewConfig

    assert ReviewConfig().timeout_minutes == 120


def test_a_session_that_ends_by_itself_publishes_finished(
    remote, config, app, tmp_path
):
    def steps(out, env):
        return [lambda: write_live(out, remote.head_sha)]

    result, root, _ = live_launch(remote, config, app, tmp_path, steps)
    assert result.outcome == "ok" and result.stop is None
    assert result.frozen.dir == root / "collected"
    assert stop_json(root) == {
        "schema_version": 1,
        "stop": None,
        "wrap_up": None,
        "minutes": 120,
    }
    collected = sorted(p.name for p in (root / "collected").iterdir())
    assert collected == [
        "a1",
        "checkpoint.json",
        "env-status.json",
        "findings.json",
        "notes.json",
        "required.jsonl",
        "stop.json",
    ]
    meta = json.loads((root / "collected" / "checkpoint.json").read_text())
    assert meta["kind"] == "static" and meta["attempt"] == 1
    assert not (root / "env" / "wrap-up").exists()


def test_the_containers_steps_are_in_stats_after_the_run(
    remote, config, app, tmp_path, caplog
):
    """Story 9.4 D2: one row per step, the lines not the runner's refused."""
    from columba import phases
    from columba.controller import stats
    from columba.controller.state import State

    def steps(out, env):
        def write_phases():
            write_live(out, remote.head_sha)
            with phases.step(out, "install", "scratch") as ended:
                ended("ok")
            killed = phases.Event("test", phases.now(), case_id="T1")
            phases.append(out, killed)
            # the PR's code can write there too
            phases.append(out, phases.Event("publish", phases.now(), phases.now()))
            with (out / phases.EVENTS_FILE).open("a") as f:
                f.write('{"phase": "PRIVATE words"}\n')

        return [write_phases]

    result, _, _ = live_launch(remote, config, app, tmp_path, steps)
    assert result.outcome == "ok"
    db = State(tmp_path / "state.sqlite3").db
    rows = stats.rows(db, result.review_id)
    assert [(r.phase, r.case_id, r.outcome) for r in rows if r.case_id] == [
        ("install", "scratch", "ok"),
        ("test", "T1", None),
    ]
    assert "publish" not in [r.phase for r in rows]
    report = "\n".join(stats.review_report(db, result.review_id))
    assert "install scratch" in report and "test T1" in report
    assert "phase events refused (2 problems)" in caplog.text
    assert "PRIVATE" not in caplog.text + report


def test_the_containers_steps_are_read_through_no_link(tmp_path):
    from columba import phases

    secret = tmp_path / "secret"
    phases.append(tmp_path, phases.Event("install", phases.now(), case_id="scratch"))
    (tmp_path / phases.EVENTS_FILE).rename(secret)
    out = tmp_path / "out"
    out.mkdir()
    assert launcher.container_events(out) == ([], [])  # none yet
    (out / phases.EVENTS_FILE).symlink_to(secret)
    assert launcher.container_events(out) == ([], ["a symlink"])
    (out / phases.EVENTS_FILE).unlink()
    (out / phases.EVENTS_FILE).write_bytes(b"x" * (launcher.LIMITS["phases.jsonl"] + 1))
    events, (problem,) = launcher.container_events(out)
    assert events == [] and "larger than" in problem


def test_wrap_up_by_time_then_the_hard_stop(remote, config, app, tmp_path):
    seen = {}

    def steps(out, env):
        def look():
            seen.setdefault("wrap", (env / "wrap-up").exists())

        # one step per 60-second round: the wrap-up is due at minute 105
        return [
            lambda: write_live(out, remote.head_sha),
            *([None] * 104),
            look,
            *([None] * 30),  # never exits: the hard stop at 120
        ]

    result, root, _ = live_launch(remote, config, app, tmp_path, steps)
    assert seen["wrap"] is True
    assert result.outcome == "ok" and result.stop == "time_limit"
    assert stop_json(root)["stop"] == "time_limit"
    assert stop_json(root)["wrap_up"] == "time"
    assert (root / "env" / "wrap-up").exists()


def test_wrap_up_by_final_due_then_the_final_reserve_opens(
    remote, config, app, tmp_path
):
    signals = Signals(due_after=3)
    seen = []

    def steps(out, env):
        def final_turn():
            seen.append(("wrap-up", (env / "wrap-up").exists()))
            # the reserve opens only after the runner's final_turn phase
            seen.append(("opened before the phase", signals.opened))
            (out / "phases.jsonl").write_text(final_turn_line())

        def after():
            seen.append(("final-open", (env / "final-open").exists()))

        return [lambda: write_live(out, remote.head_sha), None, None, final_turn, after]

    result, root, _ = live_launch(
        remote, config, app, tmp_path, steps, final_signals=signals
    )
    assert seen == [
        ("wrap-up", True),
        ("opened before the phase", False),
        ("final-open", True),
    ]
    assert signals.calls == ["open_final"]
    assert result.stop == "budget" and stop_json(root)["wrap_up"] == "final_due"


def test_a_final_due_seen_only_at_the_end_still_stops_by_budget(
    remote, config, app, tmp_path
):
    signals = Signals()

    def steps(out, env):
        def due():
            signals.due = True

        return [lambda: write_live(out, remote.head_sha), due]

    result, root, _ = live_launch(
        remote, config, app, tmp_path, steps, final_signals=signals
    )
    assert result.stop == "budget"


def test_the_latch_stops_as_runaway(remote, config, app, tmp_path):
    def steps(out, env):
        return [lambda: write_live(out, remote.head_sha)]

    result, root, _ = live_launch(
        remote, config, app, tmp_path, steps, final_signals=Signals(exhausted=True)
    )
    assert result.stop == "runaway" and stop_json(root)["stop"] == "runaway"


def test_an_operator_stop_collects_with_stop_stopped(remote, config, app, tmp_path):
    asked = []

    def should_stop():
        return "operator" if asked else None

    def steps(out, env):
        def stop():
            asked.append(1)

        return [lambda: write_live(out, remote.head_sha), stop, *([None] * 50)]

    result, root, _ = live_launch(
        remote, config, app, tmp_path, steps, should_stop=should_stop
    )
    assert result.stop == "stopped" and stop_json(root)["stop"] == "stopped"


def test_a_crashed_session_publishes_its_last_checkpoint(remote, config, app, tmp_path):
    """The runner dies after its static checkpoint: the generation stands
    and the live files, half written, are not used."""
    from columba import checkpoint as cp

    def steps(out, env):
        def checkpoint():
            files = live_files(remote.head_sha)
            write_live(out, remote.head_sha)
            cp.write_generation(
                out,
                files,
                attempt=1,
                required=cp.declared([], files["notes.json"], attempt=1, seq=1),
            )
            (out / "findings.json").write_text('{"schema_version": 6, "he')

        return [checkpoint]

    result, root, _ = live_launch(remote, config, app, tmp_path, steps, code=137)
    assert result.outcome == "ok" and result.stop == "session_failed"
    collected = root / "collected"
    assert json.loads((collected / "findings.json").read_text())["head_sha"] == (
        remote.head_sha
    )
    assert json.loads((collected / "checkpoint.json").read_text())["seq"] == 1
    assert len((collected / "required.jsonl").read_text().splitlines()) == 2


def test_a_final_turn_without_a_signal_is_a_failed_session(
    remote, config, app, tmp_path
):
    def steps(out, env):
        def failed():
            write_live(out, remote.head_sha)
            (out / "phases.jsonl").write_text(final_turn_line())

        return [failed, None]

    result, root, _ = live_launch(remote, config, app, tmp_path, steps)
    assert result.stop == "session_failed"
    assert (root / "env" / "final-open").exists()  # the reserve opened for it


@pytest.mark.parametrize("code", [0, 3, 137])
def test_bad_previous_findings_are_refused_at_completion_or_rolled_back_on_crash(
    remote, config, app, tmp_path, code
):
    from columba import checkpoint as cp

    previous_head = "e" * 40
    files = live_files(remote.head_sha)
    archive = {**files["findings.json"], "head_sha": previous_head}
    previous = {
        "head_sha": previous_head,
        "findings": [
            {"title": item["title"], "status": "still_present"}
            for item in archive["findings"]
        ],
    }

    def steps(out, env):
        def checkpoint():
            files["findings.json"]["previous"] = previous
            cp.write_generation(
                out,
                files,
                attempt=1,
                required=cp.declared([], files["notes.json"], attempt=1, seq=1),
            )
            write_live(out, remote.head_sha)  # replaced without 'previous'

        return [checkpoint]

    full = {"since": previous_head, "findings_path": "x"}
    result, root, _ = live_launch(
        remote,
        config,
        app,
        tmp_path,
        steps,
        code=code,
        triage={"full_review": full, "areas": []},
        previous_findings=archive,
    )
    if code == 137:
        assert result.outcome == "ok" and stop_json(root)["stop"] == "session_failed"
        findings = json.loads(result.frozen.files["findings.json"].read_text())
        assert findings["previous"] == previous
    else:
        assert result.outcome == "invalid_findings" and result.frozen is None


def test_no_checkpoint_is_an_error_without_collection(remote, config, app, tmp_path):
    result, root, _ = live_launch(
        remote, config, app, tmp_path, lambda out, env: [], code=4
    )
    assert result.outcome == "error" and result.error == "no_checkpoint"
    assert not (root / "collected" / "notes.json").exists()


# -- collection (D8) -------------------------------------------------------------


def live_review(remote, config, attempt=1):
    from columba.controller import environment

    dirs = prepare(remote, config, e2e=environment.E2EStart("no_stack"))
    return dataclasses.replace(dirs, attempt=attempt)


E2E_CASE = {
    "id": "E1",
    "kind": "test",
    "database": "scratch",
    "code": "pr",
    "context": None,
    "modules": ["website_compassion"],
    "required_check": "R2",
    "title": "The module's tests",
    "checked": "The module's own tests at the PR's code.",
    "outcome": "pass",
    "issue": None,
    "caused_by_pr": None,
    "finding": None,
    "test_refs": ["T1"],
}


def full_files(head_sha, refs=("T1",)):
    files = live_files(head_sha)
    e2e = json.loads(Path("columba/schemas/e2e-sample.json").read_text())
    e2e["head_sha"] = head_sha
    case = {**e2e["cases"][0], "test_refs": list(refs)}
    e2e["cases"] = [case]
    files["e2e.json"] = e2e
    return files


def test_collection_takes_coherent_live_files_newer_than_the_generation(remote, config):
    from columba import checkpoint as cp

    dirs = live_review(remote, config)
    files = live_files(remote.head_sha)
    cp.write_generation(
        dirs.out,
        files,
        attempt=1,
        required=cp.declared([], files["notes.json"], attempt=1, seq=1),
    )
    newer = full_files(remote.head_sha)
    tests = Path("columba/schemas/test-records-sample.jsonl").read_bytes()
    (dirs.out / "tests.jsonl").write_bytes(tests)
    for name, data in newer.items():
        (dirs.out / name).write_text(json.dumps(data))
    chosen = launcher.choose_checkpoint(dirs)
    assert chosen.live and chosen.meta["kind"] == "full" and chosen.meta["seq"] == 2
    frozen = launcher.write_collected(
        dirs, chosen, stop=None, wrap_up=None, minutes=120
    )
    assert (frozen.dir / "a1" / "tests.jsonl").read_bytes() == tests
    # a dangling reference in the live files: the generation stands
    newer["e2e.json"]["cases"][0]["test_refs"] = ["T9"]
    (dirs.out / "e2e.json").write_text(json.dumps(newer["e2e.json"]))
    chosen = launcher.choose_checkpoint(dirs)
    assert not chosen.live and chosen.meta["seq"] == 1


def test_collection_skips_files_that_misreport_the_previous_findings(remote, config):
    """Gate 8.7, 2: an interrupted review keeps its last valid checkpoint
    instead of live files the publication would refuse."""
    from columba import checkpoint as cp

    files = live_files(remote.head_sha)
    archive = {**files["findings.json"], "head_sha": "e" * 40}
    full = {"since": "e" * 40, "reason": "x", "findings_path": "x"}
    dirs = prepare(
        remote,
        config,
        triage={"full_review": full, "areas": []},
        previous_findings=archive,
    )
    items = [
        {"title": item["title"], "status": "still_present"}
        for item in archive["findings"]
    ]
    good = {"head_sha": "e" * 40, "findings": items}
    files["findings.json"]["previous"] = good
    cp.write_generation(
        dirs.out,
        files,
        attempt=1,
        required=cp.declared([], files["notes.json"], attempt=1, seq=1),
    )
    for changed in (None, {**good, "head_sha": "d" * 40}):
        live = {**files["findings.json"], "summary": "Newer."}
        live["previous"] = changed
        if changed is None:
            del live["previous"]
        (dirs.out / "notes.json").write_text(json.dumps(files["notes.json"]))
        (dirs.out / "findings.json").write_text(json.dumps(live))
        chosen = launcher.choose_checkpoint(dirs)
        assert not chosen.live and chosen.files["findings.json"]["previous"] == good
    (dirs.out / "findings.json").write_text(json.dumps({**live, "previous": good}))
    assert launcher.choose_checkpoint(dirs).live


def test_collection_passes_an_oversized_tests_file_to_report_validation(
    remote, config, app, tmp_path
):
    from columba.controller import report

    def steps(out, env):
        def finish():
            write_live(out, remote.head_sha)
            with (out / session.TESTS).open("wb") as handle:
                handle.truncate(report.TESTS_MAX_BYTES + 1)

        return [finish]

    result, _, _ = live_launch(remote, config, app, tmp_path, steps)
    assert result.stop is None
    loaded = report.load(result.frozen.dir, None)
    assert isinstance(loaded, report.Refused)
    assert loaded.problems == ("a1/tests.jsonl: larger than 64 MiB",)


def test_collection_copies_the_records_of_the_attempts_its_references_name(
    remote, config
):
    from columba import checkpoint as cp

    dirs = live_review(remote, config, attempt=2)
    first = launcher.attempt_out(dirs.root, 1)
    first.mkdir(parents=True, exist_ok=True)
    tests = Path("columba/schemas/test-records-sample.jsonl").read_bytes()
    (first / "tests.jsonl").write_bytes(tests)
    (first / "db-history.jsonl").write_text("")
    dirs.out.mkdir(parents=True)
    files = full_files(remote.head_sha, refs=("a1:T1",))
    cp.write_generation(
        dirs.out,
        files,
        attempt=2,
        required=cp.declared([], files["notes.json"], attempt=2, seq=1),
        carried_from=1,
    )
    chosen = launcher.choose_checkpoint(dirs)
    assert chosen is not None and chosen.meta["carried_from"] == 1
    frozen = launcher.write_collected(
        dirs, chosen, stop="time_limit", wrap_up="time", minutes=120
    )
    assert (frozen.dir / "a1" / "tests.jsonl").read_bytes() == tests
    assert (frozen.dir / "a2").is_dir()
    # the loader of story 7.6 reads it as a live result
    from columba.controller import report

    loaded = report.load(frozen.dir, None)
    assert not isinstance(loaded, report.Refused), loaded
    assert loaded.stop == "time_limit" and "a1:T1" in loaded.invocations


def test_publish_only_recovery_collects_with_stop_interrupted(remote, config):
    from columba import checkpoint as cp

    dirs = live_review(remote, config)
    files = live_files(remote.head_sha)
    cp.write_generation(
        dirs.out,
        files,
        attempt=1,
        required=cp.declared([], files["notes.json"], attempt=1, seq=1),
    )
    found = launcher.live_dirs(
        launcher.resumed_dirs(
            pull_head(remote), config, dirs.root, dirs.review_id, dirs.e2e
        )
    )
    assert found.live and found.attempt == 1
    frozen = launcher.collect_interrupted(found)
    assert frozen is not None
    assert stop_json(dirs.root)["stop"] == "interrupted"
    empty = live_review(remote, config)
    assert launcher.collect_interrupted(empty) is None


# -- attempts and resume (D7) --------------------------------------------------------


def test_a_resumed_attempt_is_seeded_with_the_last_checkpoint(remote, config):
    from columba import checkpoint as cp
    from columba.controller import environment

    e2e = environment.E2EStart("no_stack")
    first = prepare(remote, config, e2e=e2e)
    tests = Path("columba/schemas/test-records-sample.jsonl").read_bytes()
    (first.out / "tests.jsonl").write_bytes(tests)
    files = full_files(remote.head_sha)
    cp.write_generation(
        first.out,
        files,
        attempt=1,
        required=cp.declared([], files["notes.json"], attempt=1, seq=1),
    )
    resume = launcher.Resume(first.root, "sess-1")
    dirs = launcher.reuse(
        pull_head(remote),
        config,
        "reader",
        resume,
        review_id=first.review_id,
        remote_url=remote.url,
        e2e=e2e,
    )
    assert dirs.attempt == 2 and dirs.out == first.root / "attempts" / "2" / "out"
    job = json.loads(dirs.job.read_text())
    assert job["attempt"] == 2 and job["resume_session"] == "sess-1"
    assert job["carried_invocations"] == ["a1:T1"]
    seeded = cp.current(dirs.out)
    assert seeded.path.name == "gen-000001" and seeded.meta["carried_from"] == 1
    assert seeded.files["e2e.json"]["cases"][0]["test_refs"] == ["a1:T1"]
    assert json.loads((dirs.out / "e2e.json").read_text())["cases"][0]["test_refs"] == [
        "a1:T1"
    ]
    assert dirs.base.is_dir() and dirs.head.is_dir()  # cloned again
    # the runner's watcher and the collection accept the carried reference
    assert launcher.choose_checkpoint(dirs).meta["carried_from"] == 1


def test_a_resume_with_pinned_companions_needs_the_reader(remote, config):
    from columba.controller import environment

    e2e = environment.E2EStart("no_stack")
    first = prepare(remote, config, e2e=e2e)
    job = json.loads(first.job.read_text())
    job["companions"] = [{"repo": "tools", "number": 3}]
    first.job.unlink()
    first.job.write_text(json.dumps(job))
    resume = launcher.Resume(first.root, "sess-1")
    with pytest.raises(LaunchError, match="companions"):
        launcher.reuse(
            pull_head(remote),
            config,
            "reader",
            resume,
            review_id=first.review_id,
            remote_url=remote.url,
            e2e=e2e,
        )


# -- gate 7.5: the collection selector for recovery, atomic collection ----------


def test_recovery_takes_coherent_live_files_the_watcher_had_not_polled(remote, config):
    """Gate 7.5 A3: no generation yet, but coherent files on disk."""
    from columba.controller import environment

    e2e = environment.E2EStart("no_stack")
    first = prepare(remote, config, e2e=e2e)
    write_live(first.out, remote.head_sha)
    assert launcher.live_checkpoint(config, first.root, first.review_id) is not None
    resume = launcher.Resume(first.root, "sess-1")
    dirs = launcher.reuse(
        pull_head(remote),
        config,
        "reader",
        resume,
        review_id=first.review_id,
        remote_url=remote.url,
        e2e=e2e,
    )
    seeded = json.loads((dirs.out / "findings.json").read_text())
    assert seeded["head_sha"] == remote.head_sha
    from columba import checkpoint as cp

    assert cp.current(dirs.out).meta["carried_from"] == 1


def test_a_collection_is_committed_whole(remote, config, monkeypatch):
    """Gate 7.5 A4: a crash while collecting leaves the earlier collection
    as it was, or none; never a partial one."""
    dirs = live_review(remote, config)
    write_live(dirs.out, remote.head_sha)
    chosen = launcher.choose_checkpoint(dirs)
    launcher.write_collected(dirs, chosen, stop=None, wrap_up=None, minutes=120)
    before = sorted(p.name for p in dirs.collected.iterdir())
    real = launcher.cp.copy_confined

    def crash(*args, **kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(launcher.cp, "copy_confined", crash)
    with pytest.raises(OSError):
        launcher.write_collected(
            dirs, chosen, stop="time_limit", wrap_up="time", minutes=120
        )
    assert sorted(p.name for p in dirs.collected.iterdir()) == before
    assert stop_json(dirs.root)["stop"] is None
    monkeypatch.setattr(launcher.cp, "copy_confined", real)
    real_rename = os.rename
    calls = []

    def rename(src, dst):
        calls.append(dst)
        if len(calls) == 2:  # after moving the old one aside
            raise OSError("killed")
        real_rename(src, dst)

    monkeypatch.setattr(launcher.os, "rename", rename)
    with pytest.raises(OSError):
        launcher.write_collected(
            dirs, chosen, stop="time_limit", wrap_up="time", minutes=120
        )
    assert not dirs.collected.exists()  # none: recovery collects again
    monkeypatch.setattr(launcher.os, "rename", real_rename)
    frozen = launcher.collect_interrupted(launcher.live_dirs(dirs))
    assert stop_json(dirs.root)["stop"] == "interrupted"
    assert not list(dirs.root.glob(".collected-*"))  # leftovers removed
    assert frozen.dir == dirs.collected


class FlakyStop:
    """A stop callback refused by the state database while `failing`."""

    def __init__(self, failing=False, reason=None):
        self.failing, self.reason, self.calls = failing, reason, 0

    def __call__(self):
        self.calls += 1
        if self.failing:
            raise sqlite3.OperationalError("database is locked")
        return self.reason


def running_monitor(should_stop, clock=None):
    """A monitor whose container runs (tracked), no watcher thread."""
    clock = clock or Clock()
    stop = launcher._StopMonitor(
        should_stop, docker=None, clock=clock, sleep=clock.sleep
    )
    stop.track("cid")
    return stop


def test_a_stop_read_that_fails_once_does_not_end_the_review(caplog):
    """The 2026-12-09 go-live failure: one `database is locked` while the
    stop monitor polled during the environment phase was kept and raised
    at the next check, after the databases were ready, ending the review
    before its container. A refused read is read again next time."""
    should_stop = FlakyStop(failing=True)
    stop = running_monitor(should_stop)
    assert stop.check() is None
    should_stop.failing = False
    assert stop.check() is None
    assert should_stop.calls == 2
    assert "stop not read" in caplog.text and "database is locked" in caplog.text


def test_refused_reads_under_five_minutes_never_end_a_running_review(caplog):
    """A saturated disk can hold the database for minutes: however many
    reads it refuses, a running review goes on until the time cap."""
    clock = Clock()
    should_stop = FlakyStop(failing=True)
    stop = running_monitor(should_stop, clock)
    while clock.now < launcher.STOP_UNREAD_MAX_SECONDS - 1.5:
        assert stop.check() is None
        clock.sleep(1.5)  # a refused read's wait and the watcher's pause
    assert should_stop.calls > 10 * launcher.STOP_READ_ATTEMPTS
    warnings = [r for r in caplog.records if "stop not read" in r.getMessage()]
    # at most once a minute
    assert len(warnings) <= launcher.STOP_UNREAD_MAX_SECONDS / 60 + 1
    should_stop.failing = False
    assert stop.check() is None  # a read resets the cap
    should_stop.failing = True
    clock.sleep(launcher.STOP_UNREAD_MAX_SECONDS - 1)
    assert stop.check() is None


def test_five_minutes_without_a_read_end_a_running_review():
    clock = Clock()
    should_stop = FlakyStop()
    stop = running_monitor(should_stop, clock)
    assert stop.check() is None  # read at t0
    assert launcher.STOP_UNREAD_MAX_SECONDS == 300
    should_stop.failing = True
    clock.sleep(launcher.STOP_UNREAD_MAX_SECONDS - 1)
    assert stop.check() is None
    clock.sleep(1)
    with pytest.raises(sqlite3.OperationalError):
        stop.check()


def test_the_error_that_ended_the_review_is_kept():
    clock = Clock()
    should_stop = FlakyStop(failing=True)
    stop = running_monitor(should_stop, clock)
    clock.sleep(launcher.STOP_UNREAD_MAX_SECONDS)
    with pytest.raises(sqlite3.OperationalError):
        stop.check()
    calls = should_stop.calls
    should_stop.failing = False
    for _ in range(3):
        with pytest.raises(sqlite3.OperationalError):
            stop.check()
    assert should_stop.calls == calls == 1


def test_the_deadline_needs_no_stop_read(remote, config, monkeypatch):
    """Every stop read refused while the container runs (the cap set past
    the deadline): the supervisor's hard deadline still ends the run."""
    monkeypatch.setattr(launcher, "STOP_UNREAD_MAX_SECONDS", 10**9)
    dirs = prepare(remote, config)
    clock = Clock()
    docker = FakeDocker(steps=[None] * 10_000)

    def should_stop():
        if docker.proc is not None:
            raise sqlite3.OperationalError("database is locked")
        return None

    result = do_run(dirs, docker, clock, should_stop=should_stop)
    assert result.error == "timeout"
    assert clock.now >= 50 * 60


def test_before_the_container_a_refused_read_is_no_stop_yet():
    """No container yet (the environment phase): refusals never end the
    review there; the confirmed read before create decides."""
    should_stop = FlakyStop(failing=True)
    stop = launcher._StopMonitor(should_stop, docker=None)
    for _ in range(3 * launcher.STOP_READ_ATTEMPTS):
        assert stop.check() is None


def test_a_confirmed_check_reads_again_until_it_succeeds():
    clock = Clock()
    should_stop = FlakyStop(failing=True, reason="cancelled:PR closed")

    def sleep(seconds):
        clock.sleep(seconds)
        if should_stop.calls == 3:
            should_stop.failing = False

    stop = launcher._StopMonitor(should_stop, docker=None, clock=clock, sleep=sleep)
    ended = stop.check(confirmed=True)
    assert ended is not None and ended.reason == "cancelled:PR closed"
    assert should_stop.calls == 4


def test_a_confirmed_check_never_takes_a_refused_read_for_no_stop():
    clock = Clock()
    should_stop = FlakyStop(failing=True)
    stop = launcher._StopMonitor(
        should_stop, docker=None, clock=clock, sleep=clock.sleep
    )
    with pytest.raises(sqlite3.OperationalError):
        stop.check(confirmed=True)
    assert should_stop.calls == launcher.STOP_READ_ATTEMPTS
    should_stop.failing = False
    with pytest.raises(sqlite3.OperationalError):  # kept
        stop.check()
    assert should_stop.calls == launcher.STOP_READ_ATTEMPTS


def test_a_stop_read_failure_other_than_sqlite_is_not_retried():
    def should_stop():
        raise RuntimeError("bug")

    stop = launcher._StopMonitor(should_stop, docker=None)
    with pytest.raises(RuntimeError):
        stop.check()


def test_the_stop_monitor_outlasts_a_writer_holding_the_state(tmp_path, monkeypatch):
    """The go-live chain on real connections: a writer holds the state file
    past the busy timeout while the monitor polls the stop flag on its
    thread; once the writer is done, the next check reads no stop."""
    from contextlib import closing

    from columba.controller import state as state_module
    from columba.controller.queue import Queue
    from columba.controller.state import State

    monkeypatch.setattr(state_module, "BUSY_TIMEOUT_SECONDS", 0.05)
    path = tmp_path / "state.sqlite3"
    State(path).db.close()
    failures = []

    def should_stop():
        try:
            state = State(path)
            with closing(state.db):
                return Queue(state).stop_requested(1)
        except sqlite3.OperationalError:
            failures.append(None)
            raise

    stop = launcher._StopMonitor(should_stop, docker=None)
    writer = sqlite3.connect(path, isolation_level=None)
    try:
        writer.execute("BEGIN EXCLUSIVE")
        with stop.active():
            deadline = time.monotonic() + 5
            while not failures:  # the watcher hit the lock at least once
                assert time.monotonic() < deadline
                time.sleep(0.01)
            writer.execute("ROLLBACK")
            assert stop.check() is None
    finally:
        writer.close()
