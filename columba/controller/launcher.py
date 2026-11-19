"""Prepare, run and collect one review container (story 1.4b, ADR 0001).

The controller holds every key. A review gets a fresh working directory with
independent clones of the base and the head, a read-only GitHub token of its
own and a proxy token with a hard budget. The container receives those two
tokens, the proxy URL and the Context7 key through `docker create -e NAME`
(values in the environment, never in argv). Whatever happens, the container
is removed by its id and the proxy token revoked.

Nothing the container writes is trusted: out/ files are opened without
following links, must be regular files under a size limit, are copied into
frozen/ (never mounted) and checked there.
"""

from __future__ import annotations

import base64
import errno
import fcntl
import json
import os
import re
import secrets
import stat
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Protocol

from columba.config import Config
from columba.controller.eligibility import PullHead
from columba.schemas import SchemaError, validate_findings

CONTAINER_UID = 1000
AGENTS_DIR = Path(__file__).resolve().parents[2] / "agents"
MAX_TIMEOUT_MINUTES = 55  # the GitHub token lives an hour (renewal: story 3.2)
PROXY_TTL_MARGIN_MINUTES = 15

SECRET_ENV = (
    "ANTHROPIC_BASE_URL",
    "ANTHROPIC_AUTH_TOKEN",
    "GH_TOKEN",
    "CONTEXT7_API_KEY",
)
LIMITS = {
    "findings.json": 1024 * 1024,
    "run.json": 64 * 1024,
    "progress.jsonl": 2 * 1024 * 1024,
}
EXIT_INVALID_FINDINGS = 3  # the runner's exit codes: 0 ok, 3 invalid, 4 error
PROGRESS_LINE_MAX = 1024
PROGRESS_MAX_LINES = 10_000

_CONTAINER_ID = re.compile(r"^[0-9a-f]{64}$")


class LaunchError(RuntimeError):
    """The review cannot start; nothing ran."""


class PRMoved(LaunchError):
    """The PR's head or base is no longer what was judged eligible."""


class DockerError(RuntimeError):
    pass


@dataclass(frozen=True)
class ReviewDirs:
    review_id: str
    root: Path
    pull: PullHead
    cfg: Config = field(repr=False)

    @property
    def base(self) -> Path:
        return self.root / "base"

    @property
    def head(self) -> Path:
        return self.root / "head"

    @property
    def out(self) -> Path:
        return self.root / "out"

    @property
    def session(self) -> Path:
        return self.root / "session"

    @property
    def job(self) -> Path:
        return self.root / "job.json"

    @property
    def frozen(self) -> Path:
        return self.root / "frozen"

    @property
    def log(self) -> Path:
        return self.root / "container.log"


@dataclass(frozen=True)
class Frozen:
    """The container's files, copied out of its reach and checked."""

    dir: Path
    files: dict[str, Path]  # name -> frozen copy
    refused: dict[str, str]  # name -> why it was not copied
    problems: tuple[str, ...]  # why the findings are not valid; empty if valid

    @property
    def findings_ok(self) -> bool:
        return "findings.json" in self.files and not self.problems


@dataclass(frozen=True)
class RunResult:
    review_id: str
    outcome: str  # ok | invalid_findings | error
    error: str | None
    exit_code: int | None
    frozen: Frozen | None
    session_dir: Path
    # Every secret issued to this review, for the publisher's credential
    # check. Never logged or stored.
    secrets: tuple[str, ...] = field(default=(), repr=False)


class TokenIssuer(Protocol):
    """The metering proxy's token store (story 1.4a)."""

    def issue(self, review_id: str, *, budget_usd: float, ttl_seconds: int) -> str: ...

    def revoke(self, review_id: str) -> None: ...


class TokenMinter(Protocol):
    def mint(self, scope: dict[str, Any]) -> str: ...


# --- prepare ---------------------------------------------------------------


def new_review_id(head: PullHead, now: datetime, nonce: str) -> str:
    stamp = now.astimezone(UTC).strftime("%Y%m%dT%H%M%SZ")
    return f"{head.repo}-{head.number}-{head.head_sha[:7]}-{stamp}-{nonce}"


def prepare(
    head: PullHead,
    cfg: Config,
    reader_token: str,
    *,
    model: str | None = None,
    remote_url: str | None = None,
    now: datetime | None = None,
    nonce: str | None = None,
) -> ReviewDirs:
    """Lay out <state_dir>/reviews/<review_id>/ for one launch attempt."""
    try:
        repo = cfg.repo(head.repo)
    except KeyError:
        raise LaunchError(f"{head.repo} is not a watched repo") from None
    if head.base not in repo.base_branches:
        raise LaunchError(f"base {head.base} is not an approved branch")
    review_id = new_review_id(
        head, now or datetime.now(UTC), nonce or secrets.token_hex(4)
    )
    state = cfg.state_dir.resolve()
    root = state / "reviews" / review_id
    root.parent.mkdir(parents=True, exist_ok=True)
    root.mkdir(mode=0o700)  # fails if it exists: one directory per launch
    dirs = ReviewDirs(review_id, root, head, cfg)

    url = remote_url or f"https://github.com/{cfg.github.org}/{head.repo}.git"
    mirror = state / "mirrors" / f"{head.repo}.git"
    with _mirror_lock(mirror):
        _fetch(mirror, url, head, reader_token)
        _verify(mirror, head)
        _clone(mirror, dirs.base, head.base_sha)
        _clone(mirror, dirs.head, head.head_sha)
    dirs.out.mkdir()
    dirs.session.mkdir()

    plugin_dirs = [f"/columba/plugins/{i}" for i in range(len(cfg.review.plugin_dirs))]
    job = {
        "review_id": review_id,
        "owner": cfg.github.org,
        "repo": head.repo,
        "pr": head.number,
        "title": head.title,
        "base_ref": head.base,
        "base_sha": head.base_sha,
        "head_sha": head.head_sha,
        "model": model or cfg.review.model,
        "background_model": cfg.review.background_model,
        "retention_days": cfg.retention_days,
        "phase": "A",
        "plugin_dirs": plugin_dirs,
    }
    dirs.job.write_text(json.dumps(job, indent=2) + "\n", encoding="utf-8")
    _grant_reviewer(dirs)
    return dirs


_lock_guard = threading.Lock()
_thread_locks: dict[Path, threading.Lock] = {}


@contextmanager
def _mirror_lock(mirror: Path) -> Iterator[None]:
    """Exclusive per mirror, across processes (flock) and threads."""
    mirror.parent.mkdir(parents=True, exist_ok=True)
    with _lock_guard:
        local = _thread_locks.setdefault(mirror, threading.Lock())
    with local, open(mirror.with_name(mirror.name + ".lock"), "a") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(f, fcntl.LOCK_UN)


def _git(args: list[str], **kwargs: Any) -> str:
    """Run git; raise LaunchError without its output (it may name URLs)."""
    try:
        done = subprocess.run(
            ["git", *args],
            check=True,
            capture_output=True,
            text=True,
            timeout=1800,
            **kwargs,
        )
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as e:
        raise LaunchError(f"git {args[0] if args else ''} failed") from e
    return done.stdout.strip()


def _git_ok(args: list[str]) -> bool:
    try:
        _git(args)
    except LaunchError:
        return False
    return True


def _auth_env(token: str) -> dict[str, str]:
    """The installation token as GitHub documents it for git over HTTPS, in
    git's environment config: never on the command line, in a URL or a file."""
    basic = base64.b64encode(f"x-access-token:{token}".encode()).decode()
    return {
        **os.environ,
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_CONFIG_COUNT": "2",
        "GIT_CONFIG_KEY_0": "http.https://github.com/.extraHeader",
        "GIT_CONFIG_VALUE_0": f"Authorization: Basic {basic}",
        # No helper may answer with other credentials, or store these.
        "GIT_CONFIG_KEY_1": "credential.helper",
        "GIT_CONFIG_VALUE_1": "",
    }


def _fetch(mirror: Path, url: str, head: PullHead, token: str) -> None:
    if not (mirror / "HEAD").exists():
        _git(["init", "--quiet", "--bare", str(mirror)])
    _git(
        [
            "-C",
            str(mirror),
            "fetch",
            "--quiet",
            "--no-tags",
            "--",
            url,
            f"+refs/heads/{head.base}:refs/heads/{head.base}",
            f"+refs/pull/{head.number}/head:refs/pull/{head.number}/head",
        ],
        env=_auth_env(token),
    )


def _verify(mirror: Path, head: PullHead) -> None:
    pulled = _git(
        ["-C", str(mirror), "rev-parse", "--verify", f"refs/pull/{head.number}/head"]
    )
    if pulled != head.head_sha:
        raise PRMoved("the PR head moved since it was judged eligible")
    contains = [
        "-C",
        str(mirror),
        "merge-base",
        "--is-ancestor",
        head.base_sha,
        f"refs/heads/{head.base}",
    ]
    if not _git_ok(contains):
        raise PRMoved(f"the base branch {head.base} no longer contains base_sha")


def _clone(mirror: Path, dest: Path, sha: str) -> None:
    # --no-hardlinks and no --shared/--reference: an independent object store.
    _git(
        ["clone", "--quiet", "--no-hardlinks", "--no-checkout", str(mirror), str(dest)]
    )
    _git(["-C", str(dest), "checkout", "--quiet", "--detach", sha])


def _grant_reviewer(dirs: ReviewDirs) -> None:
    """uid 1000 in the container writes head/, out/, session/ and reads base/.

    When the controller runs as another user, the mounted trees are opened up
    to others instead; root/ itself stays 0700, so other users of the host
    cannot reach them (the container sees each mount directly).
    """
    if os.getuid() == CONTAINER_UID:
        return
    for tree in (dirs.head, dirs.out, dirs.session):
        _chmod_tree(tree, dir_bits=0o777, file_bits=0o666)
    _chmod_tree(dirs.base, dir_bits=0o755, file_bits=0o644)
    dirs.job.chmod(0o644)


def _chmod_tree(tree: Path, *, dir_bits: int, file_bits: int) -> None:
    """Add bits inside `tree` only: a PR may commit symlinks pointing out of
    it, so links are never followed or changed."""
    for top, _dirs, files in os.walk(tree, followlinks=False):
        _add_bits(top, dir_bits)
        for name in files:
            _add_bits(os.path.join(top, name), file_bits)


def _add_bits(path: str, bits: int) -> None:
    mode = os.lstat(path).st_mode
    if stat.S_ISLNK(mode):
        return
    if not stat.S_ISDIR(mode):
        bits &= 0o666
    os.chmod(path, stat.S_IMODE(mode) | bits)


# --- run -------------------------------------------------------------------


def review_scope(cfg: Config) -> dict[str, Any]:
    """The agents' GitHub token: read-only, watched repos plus read_repos."""
    repos = [repo.name for repo in cfg.repos]
    repos += [r for r in cfg.review.read_repos if r not in repos]
    return {
        "repositories": repos,
        "permissions": {
            "contents": "read",
            "pull_requests": "read",
            "metadata": "read",
        },
    }


def check_timeout(cfg: Config) -> None:
    if cfg.review.timeout_minutes >= MAX_TIMEOUT_MINUTES:
        raise LaunchError(
            f"review.timeout_minutes must stay below {MAX_TIMEOUT_MINUTES}: "
            "the GitHub token lives an hour"
        )


def _is_linux() -> bool:
    return sys.platform.startswith("linux")


def container_args(dirs: ReviewDirs) -> list[str]:
    """`docker create` arguments. No secret: those go as -e NAME only."""
    review = dirs.cfg.review
    mounts = [
        (dirs.base, "/review/base", True),
        (dirs.head, "/review/head", False),
        (dirs.out, "/review/out", False),
        (dirs.session, "/review/session", False),
        (AGENTS_DIR, "/columba/agents", True),
        (dirs.job, "/review/job.json", True),
    ]
    for i, plugin in enumerate(review.plugin_dirs):
        mounts.append((Path(plugin).resolve(), f"/columba/plugins/{i}", True))
    args = [
        "create",
        "--platform",
        "linux/amd64",
        "--name",
        f"columba-review-{dirs.review_id}",
        "--user",
        f"{CONTAINER_UID}:{CONTAINER_UID}",
        "--memory",
        review.memory,
        "--cpus",
        f"{float(review.cpus):g}",
        "--pids-limit",
        "4096",
        "--security-opt",
        "no-new-privileges",
        "--cap-drop",
        "ALL",
        "--label",
        f"columba.review_id={dirs.review_id}",
    ]
    if _is_linux():
        args += ["--add-host", "host.docker.internal:host-gateway"]
    for source, target, readonly in mounts:
        if "," in str(source):
            raise LaunchError("a mount path contains a comma")
        spec = f"type=bind,source={source},target={target}"
        args += ["--mount", spec + (",readonly" if readonly else "")]
    for name in SECRET_ENV:
        args += ["-e", name]
    args.append(review.image)
    return args


class Docker:
    """The docker CLI. Acts on a container by the id `create` returned."""

    def __init__(self, binary: str = "docker"):
        self.binary = binary

    def _run(self, *args: str, **kwargs: Any) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [self.binary, *args], capture_output=True, text=True, timeout=120, **kwargs
        )

    def create(self, args: list[str], env: Mapping[str, str]) -> str:
        try:
            done = self._run(*args, env=dict(env))
        except (OSError, subprocess.TimeoutExpired) as e:
            raise DockerError("docker create failed") from e
        container_id = done.stdout.strip()
        if done.returncode or not _CONTAINER_ID.match(container_id):
            raise DockerError("docker create failed")
        return container_id

    def start(self, container_id: str, log: Path) -> subprocess.Popen[bytes]:
        try:
            with open(log, "ab") as f:
                return subprocess.Popen(
                    [self.binary, "start", "--attach", container_id],
                    stdin=subprocess.DEVNULL,
                    stdout=f,
                    stderr=subprocess.STDOUT,
                )
        except OSError as e:
            raise DockerError("docker start failed") from e

    def running(self, container_id: str) -> bool:
        done = self._run("inspect", "--format", "{{.State.Running}}", container_id)
        return done.returncode == 0 and done.stdout.strip() == "true"

    def kill(self, container_id: str) -> None:
        self._run("kill", container_id)

    def rm(self, container_id: str) -> None:
        self._run("rm", "--force", container_id)


def run(
    dirs: ReviewDirs,
    *,
    proxy_token: str,
    github_token: str,
    context7_key: str | None,
    on_progress: Callable[[str], None],
    docker: Any = None,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
    poll_seconds: float = 1.0,
) -> RunResult:
    """Run the review container to its end, then collect what it wrote."""
    cfg = dirs.cfg
    check_timeout(cfg)
    docker = docker or Docker()
    issued = tuple(s for s in (proxy_token, github_token, context7_key) if s)
    env = {
        **os.environ,
        "ANTHROPIC_BASE_URL": cfg.review.proxy_url_in_container,
        "ANTHROPIC_AUTH_TOKEN": proxy_token,
        "GH_TOKEN": github_token,
        "CONTEXT7_API_KEY": context7_key or "",
    }

    def result(outcome: str, error: str | None, code: int | None, frozen=None):
        return RunResult(
            dirs.review_id, outcome, error, code, frozen, dirs.session, issued
        )

    container_id: str | None = None
    process = None
    ended = False
    try:
        try:
            container_id = docker.create(container_args(dirs), env)
        except DockerError:
            return result("error", "docker_create_failed", None)
        try:
            process = docker.start(container_id, dirs.log)
        except DockerError:
            return result("error", "docker_start_failed", None)
        reader = ProgressReader(dirs.out)
        deadline = clock() + cfg.review.timeout_minutes * 60
        code = None
        while True:
            code = process.poll()
            for step in reader.read_new():
                on_progress(step)
            if code is not None:
                break
            if clock() >= deadline:
                break
            sleep(poll_seconds)
        if code is None:
            ended = True
            _end(docker, container_id, process)  # before collect: no more writes
            return result("error", "timeout", None, collect(dirs))
        frozen = collect(dirs)
        # ok needs both the frozen check and a clean exit; the runner's exit
        # code can only make a result worse, never good.
        if frozen.findings_ok and code == 0:
            return result("ok", None, code, frozen)
        if code in (0, EXIT_INVALID_FINDINGS):
            return result("invalid_findings", "findings_invalid", code, frozen)
        return result("error", f"runner_exit_{code}", code, frozen)
    finally:
        if container_id is not None and not ended:
            _end(docker, container_id, process)


def _end(docker: Any, container_id: str, process: Any) -> None:
    """Kill the container if it still runs, then remove it, by id."""
    try:
        if docker.running(container_id):
            docker.kill(container_id)
    finally:
        docker.rm(container_id)
        if process is not None and process.poll() is None:
            try:
                process.wait(timeout=30)
            except subprocess.TimeoutExpired:
                process.kill()


def launch(
    head: PullHead,
    cfg: Config,
    *,
    app: TokenMinter,
    tokens: TokenIssuer,
    reader_token: str,
    context7_key: str | None,
    on_progress: Callable[[str], None],
    docker: Any = None,
    model: str | None = None,
    remote_url: str | None = None,
    **run_kwargs: Any,
) -> RunResult:
    """Prepare, issue this review's credentials, run, and end them all."""
    check_timeout(cfg)
    dirs = prepare(head, cfg, reader_token, model=model, remote_url=remote_url)
    github_token = app.mint(review_scope(cfg))
    ttl = (cfg.review.timeout_minutes + PROXY_TTL_MARGIN_MINUTES) * 60
    proxy_token = tokens.issue(
        dirs.review_id, budget_usd=cfg.review.budget_usd, ttl_seconds=ttl
    )
    try:
        return run(
            dirs,
            proxy_token=proxy_token,
            github_token=github_token,
            context7_key=context7_key,
            on_progress=on_progress,
            docker=docker,
            **run_kwargs,
        )
    finally:
        tokens.revoke(dirs.review_id)


# --- reading what the container wrote --------------------------------------


def _open_out(out: Path) -> int:
    return os.open(out, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)


def _open_confined(dir_fd: int, name: str) -> tuple[int | None, str | None]:
    """Open out/<name> without following links or waiting on a FIFO, and
    require a regular file. Returns (fd, None) or (None, reason)."""
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    try:
        fd = os.open(name, flags, dir_fd=dir_fd)
    except FileNotFoundError:
        return None, "missing"
    except OSError as e:
        return None, "a symlink" if e.errno == errno.ELOOP else "unreadable"
    if not stat.S_ISREG(os.fstat(fd).st_mode):
        os.close(fd)
        return None, "not a regular file"
    return fd, None


class ProgressReader:
    """New complete lines of out/progress.jsonl, read through the same
    confined open as collect. A FIFO or symlink is skipped, never waited on."""

    def __init__(self, out: Path):
        self.out = out
        self.offset = 0
        self.lines = 0
        self.partial = b""
        self.skipping = False  # inside a line longer than the limit
        self.identity: tuple[int, int] | None = None

    def read_new(self) -> list[str]:
        if self.lines >= PROGRESS_MAX_LINES:
            return []
        try:
            out_fd = _open_out(self.out)
        except OSError:
            return []
        try:
            fd, _ = _open_confined(out_fd, "progress.jsonl")
        finally:
            os.close(out_fd)
        if fd is None:
            return []
        try:
            info = os.fstat(fd)
            identity = (info.st_dev, info.st_ino)
            if self.identity not in (None, identity):
                self.lines = PROGRESS_MAX_LINES  # replaced: stop reading it
                return []
            self.identity = identity
            end = min(info.st_size, LIMITS["progress.jsonl"])
            if end <= self.offset:
                return []
            data = os.pread(fd, end - self.offset, self.offset)
        finally:
            os.close(fd)
        self.offset += len(data)
        return self._lines(data)

    def _lines(self, data: bytes) -> list[str]:
        steps = []
        *complete, rest = (self.partial + data).split(b"\n")
        for line in complete:
            if self.skipping:
                self.skipping = False
                continue
            if self.lines >= PROGRESS_MAX_LINES:
                break
            self.lines += 1
            step = _step(line)
            if step is not None:
                steps.append(step)
        self.partial = rest
        if len(self.partial) > PROGRESS_LINE_MAX:
            self.partial, self.skipping = b"", True
        return steps


def _step(line: bytes) -> str | None:
    if len(line) > PROGRESS_LINE_MAX:
        return None
    try:
        entry = json.loads(line)
    except ValueError:
        return None
    if not isinstance(entry, dict) or not isinstance(entry.get("step"), str):
        return None
    return entry["step"]


def collect(dirs: ReviewDirs) -> Frozen:
    """Copy out/ into frozen/ through confined reads, then check the findings
    there, whatever run.json claims."""
    frozen_dir = dirs.frozen
    frozen_dir.mkdir(mode=0o700, exist_ok=True)
    files: dict[str, Path] = {}
    refused: dict[str, str] = {}
    try:
        out_fd = _open_out(dirs.out)
    except OSError:
        return Frozen(frozen_dir, {}, {"out": "not a directory"}, ("out/ refused",))
    try:
        for name, limit in LIMITS.items():
            data, reason = _read_limited(out_fd, name, limit)
            if data is None:
                if reason != "missing":
                    refused[name] = reason or "unreadable"
                continue
            target = frozen_dir / name
            fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "wb") as f:
                f.write(data)
            files[name] = target
    finally:
        os.close(out_fd)
    problems = _check_frozen(files.get("findings.json"), dirs.pull.head_sha)
    if "findings.json" in refused:
        problems = (f"findings.json refused: {refused['findings.json']}",)
    return Frozen(frozen_dir, files, refused, problems)


def _read_limited(dir_fd: int, name: str, limit: int) -> tuple[bytes | None, str]:
    fd, reason = _open_confined(dir_fd, name)
    if fd is None:
        return None, reason or "unreadable"
    try:
        if os.fstat(fd).st_size > limit:
            return None, f"larger than {limit} bytes"
        chunks, size = [], 0
        while size <= limit:
            chunk = os.read(fd, min(65536, limit + 1 - size))
            if not chunk:
                break
            chunks.append(chunk)
            size += len(chunk)
    finally:
        os.close(fd)
    if size > limit:
        return None, f"larger than {limit} bytes"
    return b"".join(chunks), ""


def _check_frozen(path: Path | None, head_sha: str) -> tuple[str, ...]:
    if path is None:
        return ("findings.json missing",)
    try:
        data = json.loads(path.read_bytes())
    except ValueError:
        return ("findings.json is not valid JSON",)
    try:
        validate_findings(data)
    except SchemaError:
        return ("findings.json does not match the schema",)
    if data.get("head_sha") != head_sha:
        return ("findings.json head_sha is not the reviewed head",)
    return ()
