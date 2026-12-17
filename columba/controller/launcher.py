"""Prepare, run and collect one review container (story 1.4b, ADR 0001).

The controller holds every key. A review gets a fresh working directory with
independent clones of the base and the head, a read-only GitHub token of its
own and a proxy token with a hard budget. The container receives the proxy
token, the proxy URL and the Context7 key through `docker create -e NAME`
(values in the environment, never in argv). The GitHub token is a file in a
directory mounted read-only, renewed during the run (story 3.2 D6). Whatever
happens, the container is removed by its id and every credential revoked.

Every review is one live session (story 7.5, ADR 0011): its environment
(`environment.py`) prepared before `docker create` and cleaned up after,
its newest attempt's last coherent checkpoint collected into `collected/`.
A resumed review runs its next attempt in the directory of its last launch,
its Agent SDK session resumed.

Nothing the container writes is trusted: out/ files are opened without
following links, must be regular files under a size limit, and are checked
before they are collected (never mounted).
"""

from __future__ import annotations

import base64
import dataclasses
import errno
import fcntl
import functools
import hashlib
import json
import logging
import os
import re
import secrets
import shutil
import sqlite3
import stat
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Callable, Collection, Iterator, Mapping
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any, Protocol

import httpx

from columba import checkpoint as cp
from columba import phases, schemas, session
from columba.config import Config
from columba.controller import inputs as texts
from columba.controller import report, rules
from columba.controller.delta import PREVIOUS_DIR
from columba.controller.diff import Diff
from columba.controller.eligibility import PullHead
from columba.controller.github import GitHubError
from columba.controller.jobs import Job
from columba.controller.staging import Staging
from columba.controller.state import STOP_READ_TIMEOUT_SECONDS, State
from columba.schemas import (
    previous_review_head,
)

log = logging.getLogger(__name__)

CONTAINER_UID = 1000
# The trusted prompts ship inside the package, so an installed controller has
# them too; they are mounted read-only into the container.
AGENTS_DIR = Path(__file__).resolve().parents[1] / "agents"
AGENT_FILES = (
    "orchestrator.md",
    "code-reviewer.md",
    "second-opinion.md",
    "e2e-tester.md",
)
# The orchestrator reads these on demand, at /columba/agents/reference/.
REFERENCE_FILES = (
    "reference/odoo-env.md",
    "reference/migrations.md",
    "reference/triage.md",
    "reference/checks-and-tests.md",
    "reference/companions.md",
    "reference/payments.md",
    "reference/output.md",
)
# Cleanup and revocation: tries, with a pause between them.
CLEANUP_ATTEMPTS = 3
CLEANUP_PAUSE_SECONDS = 2
PROXY_TTL_MARGIN_MINUTES = 15
# A stop read the state database refused (locked, I/O) is read again. Right
# before the container is created or started, it is read again at once (a
# pause between tries) until it succeeds, STOP_READ_ATTEMPTS tries in all:
# at most about 10 x (1 s busy timeout + 0.5 s) = 15 s, then the review ends.
# While the container runs, a refused read counts as no stop yet, however
# many: only STOP_UNREAD_MAX_SECONDS without a successful read end the
# review. A saturated disk can hold the database for minutes, and there the
# stop read matters only for an operator's stop: the proxy's budget latch
# and the supervisor's deadline, which needs no read, guard money and time.
# A refused read is logged at most once every STOP_READ_WARN_SECONDS.
STOP_READ_ATTEMPTS = 10
STOP_READ_PAUSE_SECONDS = 0.5
STOP_UNREAD_MAX_SECONDS = 300.0
STOP_READ_WARN_SECONDS = 60.0
# Story 3.2 D6: an installation token lives an hour; the run's is renewed
# this often (a failed renewal is tried again a minute later).
GITHUB_RENEW_SECONDS = 40 * 60
GITHUB_RETRY_SECONDS = 60
PLUGINS_DIR = "/columba/plugins"  # the rules plugins, read-only (story 9.2)
GITHUB_DIR = "/review/github"  # the token file, read-only to the container
GITHUB_TOKEN_FILE = "token"

SECRET_ENV = (
    "ANTHROPIC_BASE_URL",
    "ANTHROPIC_AUTH_TOKEN",
    "CONTEXT7_API_KEY",
)
LIMITS = {
    "progress.jsonl": 2 * 1024 * 1024,
    "phases.jsonl": phases.MAX_EVENTS * (phases.MAX_LINE_BYTES + 1),
}
PROGRESS_LINE_MAX = 1024
PROGRESS_MAX_LINES = 10_000

_CONTAINER_ID = re.compile(r"^[0-9a-f]{64}$")
# The runner's progress line that reports its Agent SDK session (story 3.2).
SESSION_STEP = "session"
_SESSION_ID = re.compile(r"[A-Za-z0-9_-]{1,100}")
_MAX_REVIEW_ID = 100
_REVIEW_ID = re.compile(rf"[A-Za-z0-9._-]{{1,{_MAX_REVIEW_ID}}}")

# What the controller may show of an agent's progress step: a fixed label,
# never the agent's own words (they may quote the PR or a secret). The step
# `reviewing <area>` shows the area only when it is one of the job's triage
# areas (story 7.7 D5).
PROGRESS_LABELS = session.PROGRESS_LABELS
REVIEWING = "reviewing "
ANY_AREA = "reviewing an area"
# A triage area shown in a label: a module name or `(root)`, nothing that
# could read as a mention, a link or markup.
_SHOWN_AREA = re.compile(r"^[A-Za-z0-9_.()-]{1,100}$")
CROSS_AREA_STEP = "cross_area"  # the cross-area pass's step id, shown as above
CHECKS_STEP = "required_checks"  # the runner's: the session goes on for them


class LaunchError(RuntimeError):
    """The review cannot start; nothing ran.

    `before_issuance` is True only when the launcher knows that no
    credential of the review was issued yet (no GitHub token minted, no
    proxy token issued): the claim may then end at once (story 1.6, AC7).
    """

    before_issuance: bool = False


class EnvironmentFailed(LaunchError):
    """The review's environment could not be prepared (story 7.2)."""


class PRMoved(LaunchError):
    """The PR's head or base is no longer what was judged eligible."""


class DockerError(RuntimeError):
    pass


def _no_e2e() -> Any:
    """No E2E decided (a directory read back from disk)."""
    from columba.controller import environment

    return environment.E2EStart(environment.DISABLED)


@dataclass(frozen=True)
class ReviewDirs:
    review_id: str
    root: Path
    pull: PullHead
    cfg: Config = field(repr=False)
    e2e: Any = field(default_factory=_no_e2e)  # an environment.E2EStart
    previous_head: str | None = None
    # Story 7.3: the companion PRs checked out under `companions/`.
    companion_set: Any = field(default=None, repr=False, compare=False)
    # Story 7.2 (E7): the live session's layout (`attempts/<n>/out/`,
    # `env/`), the attempt's number and whether the head is a replay's.
    # False only for a directory read back from disk that is not a live
    # session's (`live_dirs`).
    live: bool = False
    attempt: int = 1
    replay: bool = False
    # Story 8.1 D4: the paths in conflict when the head does not merge into
    # the review's base; there is then no `pr/`.
    conflicts: tuple[str, ...] = ()

    @property
    def base(self) -> Path:
        return self.root / "base"

    @property
    def head(self) -> Path:
        return self.root / "head"

    @property
    def stack(self) -> Path:
        """A replay's dated stack, the container's /stack in its place
        (`date_stack`)."""
        return self.root / "stack"

    @property
    def out(self) -> Path:
        """The container's /review/out: `attempts/<n>/out/` (C2); `out/` in
        a directory that is not a live session's."""
        if self.live:
            return self.root / "attempts" / str(self.attempt) / "out"
        return self.root / "out"

    @property
    def env(self) -> Path:
        """E7 (C2): the controller-written `env/`, read-only in the
        container."""
        return self.root / "env"

    @property
    def collected(self) -> Path:
        return self.root / "collected"

    @property
    def session(self) -> Path:
        return self.root / "session"

    @property
    def job(self) -> Path:
        return self.root / "job.json"

    @property
    def previous(self) -> Path:
        """The previous review's findings (story 3.3 D3, 8.7 D4),
        read-only to the container."""
        return self.root / "previous"

    @property
    def plugins(self) -> Path:
        """Story 9.2: the review's own copy of the team's rules plugins,
        read-only to the container."""
        return self.root / "plugins"

    @property
    def github(self) -> Path:
        """The agents' GitHub token file's directory (story 3.2 D6)."""
        return self.root / "github"

    @property
    def pr(self) -> Path:
        """The PR merged into its base (story 2.8), read-only to the
        container: what `odoo-env` installs and tests."""
        return self.root / "pr"

    @property
    def companions(self) -> Path:
        """Story 7.3: `<repo>/{head,base,merged}` of each companion PR,
        read-only to the container (C2)."""
        return self.root / "companions"

    @property
    def evidence(self) -> Path:
        return self.root / "evidence"

    @property
    def odoo_data(self) -> Path:
        return self.root / "odoo-data"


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
    outcome: str  # ok | invalid_findings | error | stopped
    error: str | None
    exit_code: int | None
    frozen: Frozen | None
    session_dir: Path
    # What could not be confirmed ended: container_not_removed,
    # container_state_unknown, proxy_token_not_revoked,
    # github_token_not_revoked. A scheduled review preserves its outcome
    # when only the read-only GitHub token's revocation failed.
    cleanup: tuple[str, ...] = ()
    # Every secret issued to this review, for the publisher's credential
    # check. Never logged or stored.
    secrets: tuple[str, ...] = field(default=(), repr=False)
    # Story 7.5 (C9): why a live review is unfinished (session.STOP_REASONS),
    # None when it finished; also in collected/stop.json.
    stop: str | None = None


class FinalSignals:
    """Story 7.5 D3: the proxy's final reserve and runaway latch of a
    review, read and set in the ledger, each on a connection of its own
    (the supervisor's rounds and the proxy's thread share the database)."""

    def __init__(self, db_path: Path):
        self.db_path = db_path

    def _call(self, name: str, review_id: str) -> bool:
        from contextlib import closing

        from columba.controller.ledger import TokenStore

        # short: the supervisor's round asks again next round
        state = State(self.db_path, timeout=STOP_READ_TIMEOUT_SECONDS)
        with closing(state.db):
            return bool(getattr(TokenStore(state), name)(review_id))

    def final_due(self, review_id: str) -> bool:
        return self._call("final_due", review_id)

    def open_final(self, review_id: str) -> bool:
        return self._call("open_final", review_id)

    def final_open(self, review_id: str) -> bool:
        return self._call("final_open", review_id)

    def exhausted(self, review_id: str) -> bool:
        return self._call("exhausted", review_id)


class TokenIssuer(Protocol):
    """The metering proxy's token store (story 1.4a)."""

    def issue(self, review_id: str, *, budget_usd: float, ttl_seconds: int) -> str: ...

    def revoke(self, review_id: str) -> None: ...


class TokenMinter(Protocol):
    def mint(self, scope: dict[str, Any]) -> str: ...

    def revoke(self, token: str) -> None: ...


# --- prepare ---------------------------------------------------------------


def new_review_id(head: PullHead | Job, now: datetime, nonce: str) -> str:
    stamp = now.astimezone(UTC).strftime("%Y%m%dT%H%M%SZ")
    number = head.number if isinstance(head, PullHead) else head.pr
    suffix = f"-{number}-{head.head_sha[:7]}-{stamp}-{nonce}"
    repo = head.repo
    room = _MAX_REVIEW_ID - len(suffix)
    if len(repo) > room:
        digest = hashlib.blake2s(repo.encode(), digest_size=4).hexdigest()
        repo = f"{repo[: room - len(digest) - 1]}-{digest}"
    return repo + suffix


def prepare(
    head: PullHead,
    cfg: Config,
    reader_token: str,
    *,
    model: str | None = None,
    remote_url: str | None = None,
    now: datetime | None = None,
    nonce: str | None = None,
    review_id: str | None = None,
    triage: dict[str, Any] | None = None,
    e2e: Any = None,
    previous_findings: dict[str, Any] | None = None,
    state: State | None = None,
    replay: bool = False,
    companion_search: Any = None,
    companion_pins: list[dict[str, Any]] | None = None,
    inputs: texts.Inputs | None = None,
    last_launch: Path | None = None,
) -> ReviewDirs:
    """Lay out a private directory for a live session's first attempt
    (story 7.2 D7): `attempts/1/out/`, `env/`, `evidence/`, `odoo-data/`,
    `companions/`, and the PR merged into the review's base (`pr/`, story
    2.8), with or without E2E (story 8.1 D8). `e2e` (an
    `environment.E2EStart`, default: E2E off): a PR that does not merge
    cleanly gets no E2E (`merge_conflict`) and no `pr/`, its code review
    still runs. `previous_findings`: the previous review's findings (story
    3.3; also after a rewritten history, 8.7), written to
    `previous/findings.json` with its notes and E2E report from its
    archive, and the team's answers of `inputs` beside them. `replay`
    (story 6.1): the head is a commit of the PR's history, not necessarily
    its latest. `companion_search` (story 7.3, a `companions.Search`): find
    the PR's companions, check them out under `companions/` and pin them in
    `job.json`. `companion_pins`: those an earlier attempt of this review
    pinned; they are taken again and nothing is searched (story 8.1 D7).
    `last_launch`: that attempt's directory, whose rules plugins are kept
    (story 9.2 D2)."""
    if e2e is None:
        e2e = _no_e2e()
    _check_launchable(head, cfg, e2e)
    state_dir = cfg.state_dir.resolve()
    reviews = state_dir / "reviews"
    reviews.mkdir(parents=True, exist_ok=True)
    generated = review_id is None
    if review_id is None:
        review_id = new_review_id(
            head, now or datetime.now(UTC), nonce or secrets.token_hex(4)
        )
    # one rule for generated and supplied ids (a claim's)
    if _REVIEW_ID.fullmatch(review_id) is None:
        raise LaunchError("invalid review id")
    if generated:
        root = reviews / review_id
        root.mkdir(mode=0o700)  # fails if it exists: one directory per launch
    else:
        root = Path(tempfile.mkdtemp(prefix=f"{review_id}-", dir=reviews))
    dirs = ReviewDirs(
        review_id,
        root,
        head,
        cfg,
        e2e,
        previous_review_head(triage),
        live=True,
        replay=replay,
    )

    dirs, replay_date = _checkout(dirs, reader_token, remote_url)
    dirs = date_stack(dirs, replay_date, reader_token)
    env = _git_env(state_dir)
    if companion_search is not None:
        from columba.controller import companions

        found = companions.find(
            companion_search.gh,
            dirs.cfg,
            head,
            companion_search.body,
            replay_date=replay_date,
            roster=companion_search.roster,
            pinned=companion_pins,
            token=reader_token,
            review_id=review_id,
        )
        found.checkout(dirs.companions, git_env=env)
        dirs = dataclasses.replace(dirs, companion_set=found)
        if found.depends_on and triage is not None:
            triage = {**triage, "depends_on": list(found.depends_on)}
    seal_replay_trees(dirs, env)
    dirs.out.mkdir(parents=True)
    dirs.session.mkdir()
    dirs.github.mkdir(mode=0o700)
    # D7: the attempt's out/, env/, evidence/, odoo-data/, companions/
    for path in (dirs.env, dirs.evidence, dirs.odoo_data, dirs.companions):
        path.mkdir(mode=0o700, exist_ok=True)
    if previous_findings is not None:
        dirs.previous.mkdir(mode=0o700)
        files = {"findings.json": previous_findings}
        # D9 (C11): the previous review's notes and E2E report too, from
        # its archive; a file it did not have is left out.
        from columba.controller import delta

        files |= delta.previous_files(
            cfg,
            head.repo,
            head.number,
            previous_findings.get("head_sha", ""),
            state,
        )
        for name, data in files.items():
            text = json.dumps(data, indent=2) + "\n"
            (dirs.previous / name).write_text(text, encoding="utf-8")
        if inputs is not None and inputs.answers:
            text = json.dumps(inputs.answers, indent=2, ensure_ascii=False) + "\n"
            (dirs.previous / session.ANSWERS).write_text(text, encoding="utf-8")
    _take_plugins(cfg, dirs, last_launch)
    _write_job(dirs, model=model, triage=triage, state=state, inputs=inputs)
    _grant_reviewer(dirs)
    return dirs


def _take_plugins(cfg: Config, dirs: ReviewDirs, last_launch: Path | None) -> None:
    """Story 9.2: the team's rules plugins as they are now, or as the
    review's last launch had them. Without a usable checkout the review goes
    on without them."""
    from columba.controller import plugins, stack

    if last_launch is not None:
        if (last_launch / "plugins").is_dir():
            shutil.copytree(last_launch / "plugins", dirs.plugins, symlinks=True)
        return
    try:
        plugins.give(cfg, dirs.plugins)
    except (stack.StackError, OSError) as error:
        _remove(dirs.plugins)
        log.warning("review %s: no rules plugins (%s)", dirs.review_id, error)


def _checkout(
    dirs: ReviewDirs, reader_token: str, remote_url: str | None
) -> tuple[ReviewDirs, datetime | None]:
    """The base and the head cloned from the mirror, and the PR merged into
    its base (`pr/`); a PR that does not merge has no `pr/` and no E2E.
    Returns the dirs (their E2E decision and conflicts updated) and, for a
    replay, the reviewed commit's date."""
    cfg, head = dirs.cfg, dirs.pull
    state_dir = cfg.state_dir.resolve()
    url = remote_url or f"https://github.com/{cfg.github.org}/{head.repo}.git"
    mirror = state_dir / "mirrors" / f"{head.repo}.git"
    env = _git_env(state_dir)
    with _mirror_lock(mirror):
        _fetch(mirror, url, head, env, reader_token)
        _verify(mirror, head, env, replay=dirs.replay, review_id=dirs.review_id)
        _clone(mirror, dirs.base, head.base_sha, env)
        _clone(mirror, dirs.head, head.head_sha, env)
        _clone(mirror, dirs.pr, head.base_sha, env)
        conflicts = _merge(dirs.pr, head.head_sha, env)
        if conflicts:
            log.info(
                "review %s: the PR does not merge cleanly into %s; no E2E",
                dirs.review_id,
                head.base,
            )
            dirs = dataclasses.replace(
                dirs, e2e=_merge_conflict(dirs.e2e), conflicts=conflicts
            )
        replay_date = _commit_date(mirror, head.head_sha, env) if dirs.replay else None
    return dirs, replay_date


STACK_AS_OF = "stack-as-of.json"  # in the review directory, kept after cleanup


def date_stack(
    dirs: ReviewDirs, replay_date: datetime | None, reader_token: str
) -> ReviewDirs:
    """A replay sees the stack as it was (replay fidelity): every tree at
    its last commit on the stack's branch at or before the reviewed
    commit's committer date, built in the review's own `stack/` and used
    in place of `e2e.stack_dir` for everything of this review (addons
    paths, profiles, inventories, impact, the /stack mount). The synced
    stack is never mounted in a replay: one that is missing or half synced
    leaves the replay without a stack. The date and the dated revisions go
    to `stack-as-of.json`. A live review is returned unchanged."""
    if not dirs.replay or replay_date is None:
        return dirs
    from columba.controller import stack

    cfg = dirs.cfg
    dated_cfg = dataclasses.replace(
        cfg, e2e=dataclasses.replace(cfg.e2e, stack_dir=dirs.stack)
    )
    dirs = dataclasses.replace(dirs, cfg=dated_cfg)
    _remove(dirs.stack)
    try:
        stack.revisions(cfg)
    except stack.StackError:
        return dirs
    state_dir = cfg.state_dir.resolve()
    git = stack._run_git(
        stack._auth_env(_git_env(state_dir), cfg.github.org, reader_token)
    )
    try:
        found = stack.dated(cfg, replay_date, dirs.stack, git)
    except (stack.StackError, OSError) as error:
        _remove(dirs.stack)
        raise LaunchError(
            f"the stack cannot be dated for the replay ({error})"
        ) from None
    record = {
        "as_of": replay_date.isoformat(),
        "branch": cfg.e2e.stack_branch,
        "revisions": found,
    }
    (dirs.root / STACK_AS_OF).write_text(json.dumps(record, indent=2) + "\n")
    return dirs


def stack_as_of(review_dir: Path) -> str | None:
    """The date a replay's stack was taken at (`date_stack`), None when the
    review had no dated stack."""
    data = _stack_record(review_dir)
    when = data.get("as_of")
    return when if isinstance(when, str) else None


def stack_odoo_pinned(review_dir: Path) -> bool:
    """Whether a replay's dated stack kept Odoo at its pin (today's, not
    dated)."""
    revisions = _stack_record(review_dir).get("revisions")
    return isinstance(revisions, dict) and revisions.get("odoo_source") == "pinned"


def _stack_record(review_dir: Path) -> dict[str, Any]:
    try:
        data = json.loads((review_dir / STACK_AS_OF).read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError):
        return {}
    return data if isinstance(data, dict) else {}


def seal_replay_trees(dirs: ReviewDirs, env: Mapping[str, str]) -> None:
    """Replay fidelity: in a replay, the review's clones (`base/`, `head/`,
    `pr/` and each companion's `head/`, `base/`, `merged/`) keep only what
    their HEAD reaches: every ref, the reflogs and the pseudo-refs are
    dropped and the rest pruned, so nothing later than the reviewed commit
    (the base branch's tip today, the PR's later commits) can be read from
    them. A live review is unchanged."""
    if not dirs.replay:
        return
    trees = [dirs.base, dirs.head, dirs.pr]
    if dirs.companions.is_dir():
        trees += sorted(p.parent for p in dirs.companions.glob("*/*/.git"))
    for tree in trees:
        if (tree / ".git").is_dir():
            _seal(tree, env)


def _seal(tree: Path, env: Mapping[str, str]) -> None:
    at = ["-C", str(tree)]
    refs = _git([*at, "for-each-ref", "--format=%(refname)"], env=env)
    for ref in filter(None, refs.splitlines()):
        _git([*at, "update-ref", "-d", ref], env=env)
    git_dir = tree / ".git"
    for name in ("ORIG_HEAD", "FETCH_HEAD", "MERGE_HEAD", "AUTO_MERGE"):
        (git_dir / name).unlink(missing_ok=True)
    _git([*at, "reflog", "expire", "--expire=now", "--all"], env=env)
    _git([*at, "gc", "--quiet", "--prune=now"], env=env)


def companion_search(
    reader: Any, cfg: Config, head: PullHead, roster: frozenset[str] | None = None
) -> Any:
    """Story 7.3's `companions.Search` for a launch: the reader's client,
    the PR's body read now and the roster (read again unless given).
    Raises on a GitHub failure: the launch waits."""
    from columba.controller import companions
    from columba.controller.eligibility import read_roster

    pr = reader.get(f"/repos/{cfg.github.org}/{head.repo}/pulls/{head.number}")
    body = pr.get("body") if isinstance(pr, dict) else None
    if roster is None:
        roster = read_roster(reader, cfg.github.org, cfg.github.roster_team)
    return companions.Search(reader, body if isinstance(body, str) else "", roster)


def _merge_conflict(e2e: Any) -> Any:
    """The PR does not merge cleanly: no E2E (story 2.8 D3, 7.2 D2)."""
    from columba.controller import environment

    return environment.merge_conflict(e2e)


def _check_launchable(head: PullHead, cfg: Config, e2e: Any) -> None:
    try:
        repo = cfg.repo(head.repo)
    except KeyError:
        raise LaunchError(f"{head.repo} is not a watched repo") from None
    if head.base not in repo.base_branches:
        raise LaunchError(f"base {head.base} is not an approved branch")
    if e2e.runs and not cfg.e2e.stack_dir.resolve().is_dir():
        raise LaunchError("the Odoo stack is missing: run columba stack sync")
    if e2e.runs:
        from columba.controller import stack

        try:  # a partial sync leaves no revisions.json: mixed revisions
            stack.revisions(cfg)
        except stack.StackError as error:
            raise LaunchError(str(error)) from None


def _write_job(
    dirs: ReviewDirs,
    *,
    model: str | None,
    triage: dict[str, Any] | None,
    state: State | None,
    resume_session: str | None = None,
    carried_invocations: tuple[str, ...] = (),
    inputs: texts.Inputs | None = None,
) -> None:
    """`job.json`: what the runner reads (controller-written, mounted
    read-only; story 7.5 D1): beside the PR, env.json's path, the
    databases, the attempt, its limits and the invocation ids of the
    earlier attempts its carried checkpoint may name. A resume adds its
    session (3.2)."""
    from columba.controller import plugins

    cfg, head, e2e = dirs.cfg, dirs.pull, dirs.e2e
    names, plugins_commit = plugins.given(dirs.plugins)
    job = {
        "review_id": dirs.review_id,
        "owner": cfg.github.org,
        "repo": head.repo,
        "pr": head.number,
        "title": head.title,
        "base_ref": head.base,
        "base_sha": head.base_sha,
        "head_sha": head.head_sha,
        "model": model or cfg.review.model,
        "effort": cfg.review.effort,
        "background_model": cfg.review.background_model,
        "retention_days": cfg.retention_days,
        "plugin_dirs": [f"{PLUGINS_DIR}/{name}" for name in names],
    }
    if plugins_commit is not None:
        job["plugins_commit"] = plugins_commit
    if triage is not None:
        from columba.controller import impact

        root = cfg.state_dir.resolve()
        mirror = root / "mirrors" / f"{head.repo}.git"
        env = _git_env(root)
        job["triage"] = {
            **triage,
            "agent_docs": _agent_docs(dirs, triage, env),
            **impact.context(cfg, state, head, mirror, env, triage),
        }
    if dirs.conflicts:
        job["merge_conflict"] = {
            "paths": list(dirs.conflicts[:MAX_CONFLICT_PATHS]),
            "count": len(dirs.conflicts),
        }
    timeout, target = session_limits(cfg, triage)
    job |= {
        "env": f"{session.ENV_DIR}/{session.ENV_JSON}",
        "databases": list(session.DATABASES) if e2e.runs else [],
        "attempt": dirs.attempt,
        "replay": dirs.replay,
        "timeout_minutes": timeout,
        "target_minutes": target,
        "final_turn_minutes": cfg.review.final_turn_minutes,
        "final_turn_max_output_tokens": cfg.review.final_turn_max_output_tokens,
        "max_output_tokens": cfg.review.max_output_tokens,
        "carried_invocations": sorted(carried_invocations),
    }
    # pinned once (story 7.3 D2): a rewrite of job.json keeps them
    pinned = (
        dirs.companion_set.to_json(pinned=True)
        if dirs.companion_set is not None
        else job_companions(dirs)
    )
    if pinned is not None:
        job["companions"] = pinned
    # taken once too (story 8.7 D2)
    inputs = texts.recorded(dirs.root) if inputs is None else inputs
    if inputs.description is not None:
        job["description"] = inputs.description
    if inputs.declined:
        job["declined"] = list(inputs.declined)
    if resume_session is not None:
        job["resume_session"] = resume_session
    path = dirs.job
    path.unlink(missing_ok=True)  # a new file: never write through a link
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o644)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(json.dumps(job, indent=2) + "\n")


MAX_CONFLICT_PATHS = 20  # recorded by name in job.json; the rest counted


def session_limits(cfg: Config, triage: dict[str, Any] | None) -> tuple[int, int]:
    """D3, C11: the session's hard deadline and target, in minutes. A delta
    review (`triage.previous`) gets `review.delta_timeout_minutes` and its
    target, unless the review it follows was unfinished: then the full
    review's, as a full review that is given its previous findings (story
    8.7 D4)."""
    review = cfg.review
    previous = (triage or {}).get("previous")
    if isinstance(previous, dict) and previous.get("unfinished") is not True:
        return review.delta_timeout_minutes, review.delta_target_minutes
    return review.timeout_minutes, review.target_minutes


def job_triage(dirs: ReviewDirs) -> dict[str, Any] | None:
    """The triage recorded in `job.json` (controller-written)."""
    try:
        data = json.loads(dirs.job.read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError):
        return None
    triage = data.get("triage") if isinstance(data, dict) else None
    return triage if isinstance(triage, dict) else None


def job_companions(dirs: ReviewDirs) -> list[dict[str, Any]] | None:
    """The companions pinned in `job.json` (story 7.3 D2), for a resume's
    `companions.find(..., pinned=...)`; None when none were pinned."""
    try:
        data = json.loads(dirs.job.read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError):
        return None
    return pinned_companions(data)


def pinned_companions(data: Any) -> list[dict[str, Any]] | None:
    """The companions a recorded `job.json` pins, or None."""
    pinned = data.get("companions") if isinstance(data, dict) else None
    if not isinstance(pinned, list) or not all(isinstance(c, dict) for c in pinned):
        return None
    return pinned


# --- resume (story 3.2) -----------------------------------------------------


@dataclass(frozen=True)
class Resume:
    """A resumed claim (story 3.2 D5, 7.5 D7): the next attempt of the live
    session in `review_dir`, its Agent SDK session `session_id` resumed."""

    review_dir: Path
    session_id: str


def resumed_dirs(
    head: PullHead, cfg: Config, review_dir: Path, review_id: str, e2e: Any = None
) -> ReviewDirs:
    """The directory of the review's last launch, checked: one of Columba's
    review directories, laid out for this review id, base and head."""
    reviews = (cfg.state_dir.resolve() / "reviews").resolve()
    root = Path(review_dir)
    if root.is_symlink() or not root.is_dir() or root.resolve().parent != reviews:
        raise LaunchError("the review directory to resume is not usable")
    root = root.resolve()
    try:
        recorded = json.loads((root / "job.json").read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError):
        recorded = None
    if not isinstance(recorded, dict) or (
        recorded.get("review_id"),
        recorded.get("base_sha"),
        recorded.get("head_sha"),
    ) != (review_id, head.base_sha, head.head_sha):
        raise LaunchError("the checkpoint is not this review's")
    return ReviewDirs(
        review_id,
        root,
        head,
        cfg,
        _no_e2e() if e2e is None else e2e,
        previous_review_head(recorded.get("triage")),
    )


def reuse(
    head: PullHead,
    cfg: Config,
    reader_token: str,
    resume: Resume,
    *,
    review_id: str,
    model: str | None = None,
    remote_url: str | None = None,
    triage: dict[str, Any] | None = None,
    e2e: Any = None,
    state: State | None = None,
    companion_search: Any = None,
) -> ReviewDirs:
    """Lay out the last launch's directory again for a resumed attempt (D4,
    D5, story 7.5 D7): no new directory."""
    e2e = _no_e2e() if e2e is None else e2e
    _check_launchable(head, cfg, e2e)
    if _REVIEW_ID.fullmatch(review_id) is None:
        raise LaunchError("invalid review id")
    dirs = resumed_dirs(head, cfg, resume.review_dir, review_id, e2e)
    return _reuse_live(
        dirs,
        reader_token,
        resume,
        model=model,
        remote_url=remote_url,
        triage=triage,
        state=state,
        companion_search=companion_search,
    )


def _reuse_live(
    dirs: ReviewDirs,
    reader_token: str,
    resume: Resume,
    *,
    model: str | None,
    remote_url: str | None,
    triage: dict[str, Any] | None,
    state: State | None,
    companion_search: Any,
) -> ReviewDirs:
    """Story 7.5 D7: the next attempt of a live session. Its own
    `attempts/<n>/out/`, seeded with the earlier attempt's last checkpoint
    (references qualified, `carried_from` set); the clones made again (the
    environment's cleanup removed them) and the companions fetched again at
    the SHAs the first attempt pinned; the databases are made again by the
    environment at launch. The session is resumed."""
    previous = live_dirs(dirs)
    if not previous.live:
        raise LaunchError("the review directory is not a live session's")
    dirs = dataclasses.replace(previous, attempt=previous.attempt + 1)
    if dirs.out.exists():
        raise LaunchError("the next attempt's directory exists already")
    pinned = job_companions(previous)
    # an earlier attempt's collection is not this attempt's result
    for path in (
        dirs.base,
        dirs.head,
        dirs.pr,
        dirs.companions,
        dirs.odoo_data,
        dirs.collected,
        dirs.stack,
    ):
        _remove(path)
    dirs, replay_date = _checkout(dirs, reader_token, remote_url)
    dirs = date_stack(dirs, replay_date, reader_token)
    dirs.companions.mkdir(mode=0o700)
    if pinned:
        if companion_search is None:
            raise LaunchError("the pinned companions need the reader to fetch them")
        from columba.controller import companions

        found = companions.find(
            companion_search.gh,
            dirs.cfg,
            dirs.pull,
            companion_search.body,
            replay_date=replay_date,
            roster=companion_search.roster,
            pinned=pinned,
            token=reader_token,
            review_id=dirs.review_id,
        )
        found.checkout(dirs.companions, git_env=_git_env(dirs.cfg.state_dir.resolve()))
        dirs = dataclasses.replace(dirs, companion_set=found)
    seal_replay_trees(dirs, _git_env(dirs.cfg.state_dir.resolve()))
    dirs.out.mkdir(parents=True)
    for path in (dirs.env, dirs.evidence, dirs.odoo_data):
        path.mkdir(mode=0o700, exist_ok=True)
    dirs.github.mkdir(mode=0o700, exist_ok=True)
    dirs.session.mkdir(exist_ok=True)
    # gate 7.5 A3: what collection would take from the attempt (its live
    # files when coherent and newer), not only the watcher's last generation
    generation = choose_checkpoint(previous)
    if generation is not None:
        cp.seed(
            dirs.out,
            generation,
            from_attempt=previous.attempt,
            attempt=dirs.attempt,
        )
    _write_job(
        dirs,
        model=model,
        triage=triage,
        state=state,
        resume_session=resume.session_id,
        carried_invocations=tuple(carried_invocations(dirs.root, dirs.attempt)),
    )
    _grant_reviewer(dirs)
    return dirs


def _remove(path: Path) -> None:
    """Remove a tree the container could write: links are removed, never
    followed."""
    if path.is_symlink() or path.is_file():
        path.unlink()
    elif path.exists():
        shutil.rmtree(path)


def _agent_docs(
    dirs: ReviewDirs, triage: dict[str, Any], env: Mapping[str, str]
) -> list[str]:
    """Story 3.4 D1: the agent docs in the base tree, for the changed areas."""
    listing = _git(
        [
            "-C",
            str(dirs.base),
            "ls-tree",
            "-r",
            "-z",
            "--name-only",
            dirs.pull.base_sha,
        ],
        env=env,
    )
    areas = [area["name"] for area in triage.get("areas", ())]
    return rules.agent_docs(filter(None, listing.split("\0")), areas)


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


def _git_ok(args: list[str], env: Mapping[str, str]) -> bool:
    try:
        _git(args, env=env)
    except LaunchError:
        return False
    return True


# The host's TLS and proxy settings still apply to the fetch.
_GIT_ENV_KEPT = (
    "PATH",
    "LANG",
    "LC_ALL",
    "TMPDIR",
    "SSL_CERT_FILE",
    "SSL_CERT_DIR",
    "HTTPS_PROXY",
    "https_proxy",
    "HTTP_PROXY",
    "http_proxy",
    "NO_PROXY",
    "no_proxy",
)


def _git_env(state: Path) -> dict[str, str]:
    """Git as the controller runs it on PR content: no system, global or
    user configuration, no configuration from the environment, no templates,
    no hooks, no fsmonitor. The controller holds credentials: nothing
    configured on the host or shipped in the PR may run here. Git's built-in
    conversions (eol, working-tree-encoding) still apply; external filter
    drivers cannot, as nothing defines one (checked before each checkout)."""
    empty = state / "git-empty"
    empty.mkdir(mode=0o700, exist_ok=True)
    env = {k: os.environ[k] for k in _GIT_ENV_KEPT if k in os.environ}
    env |= {
        "HOME": str(empty),
        "XDG_CONFIG_HOME": str(empty),
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_ATTR_NOSYSTEM": "1",
        "GIT_TEMPLATE_DIR": str(empty),
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_NO_REPLACE_OBJECTS": "1",
    }
    return env | _config_env(
        [("core.hooksPath", os.devnull), ("core.fsmonitor", "false")]
    )


def _config_env(entries: list[tuple[str, str]]) -> dict[str, str]:
    env = {"GIT_CONFIG_COUNT": str(len(entries))}
    for i, (key, value) in enumerate(entries):
        env[f"GIT_CONFIG_KEY_{i}"] = key
        env[f"GIT_CONFIG_VALUE_{i}"] = value
    return env


def _config_entries(env: Mapping[str, str]) -> list[tuple[str, str]]:
    count = int(env.get("GIT_CONFIG_COUNT", "0"))
    return [
        (env[f"GIT_CONFIG_KEY_{i}"], env[f"GIT_CONFIG_VALUE_{i}"]) for i in range(count)
    ]


def _auth_config(env: Mapping[str, str], token: str) -> dict[str, str]:
    """The installation token as GitHub documents it for git over HTTPS, in
    git's environment config: never on the command line, in a URL or a file."""
    basic = base64.b64encode(f"x-access-token:{token}".encode()).decode()
    return _config_env(
        [
            *_config_entries(env),
            ("http.https://github.com/.extraHeader", f"Authorization: Basic {basic}"),
            # No helper may answer with other credentials, or store these.
            ("credential.helper", ""),
        ]
    )


def _fetch(
    mirror: Path, url: str, head: PullHead, env: Mapping[str, str], token: str
) -> None:
    if not (mirror / "HEAD").exists():
        _git(["init", "--quiet", "--bare", str(mirror)], env=env)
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
        env={**env, **_auth_config(env, token)},  # the token for this call only
    )


def _commit_date(mirror: Path, sha: str, env: Mapping[str, str]) -> datetime:
    """The committer date of `sha` in `mirror` (a replay's bound for its
    companions' matching commits, story 7.3 D2)."""
    stamp = _git(["-C", str(mirror), "log", "-1", "--format=%ct", sha], env=env)
    if not stamp.isdigit():
        raise LaunchError("git log failed")
    return datetime.fromtimestamp(int(stamp), UTC)


PINS = "refs/columba"  # in a mirror: the commits a review must keep


def _pin_owner(name: str) -> str:
    """A review id, or the name of its directory, as a ref's component."""
    return f"review-{name.replace('.', '_')}"


def _pin_ref(review_id: str, name: str) -> str:
    return f"{PINS}/{_pin_owner(review_id)}/{name}"


def _pin(
    mirror: Path, review_id: str, name: str, sha: str, env: Mapping[str, str]
) -> None:
    """Story 8.1 D7: keep `sha` reachable in the mirror while the review's
    directory exists, so a resume finds it after its branch was rewritten.
    The pins of reviews whose directory is gone (retention) are dropped."""
    at = ["-C", str(mirror)]
    _git([*at, "update-ref", _pin_ref(review_id, name), sha], env=env)
    reviews = mirror.parent.parent / "reviews"
    laid_out = [_pin_owner(path.name) for path in reviews.glob("*")]
    refs = _git([*at, "for-each-ref", "--format=%(refname)", PINS], env=env)
    for ref in filter(None, refs.splitlines()):
        owner = ref.removeprefix(f"{PINS}/").split("/", 1)[0]
        if owner != _pin_owner(review_id) and not any(
            name.startswith(owner) for name in laid_out
        ):
            _git([*at, "update-ref", "-d", ref], env=env)


def _pinned(
    mirror: Path, review_id: str, name: str, sha: str, env: Mapping[str, str]
) -> bool:
    """Whether this review pinned exactly `sha` under `name` before."""
    if not review_id:
        return False
    ref = _pin_ref(review_id, name)
    try:
        return _git(["-C", str(mirror), "rev-parse", "--verify", ref], env=env) == sha
    except LaunchError:
        return False


def _verify(
    mirror: Path,
    head: PullHead,
    env: Mapping[str, str],
    *,
    replay: bool = False,
    review_id: str = "",
) -> None:
    """The fetched PR is the one judged: its head, and its base in the
    branch it targets. The base is then pinned for the review; a base this
    review pinned before is accepted as it is, whatever became of the
    branch (story 8.1 D2, D7)."""
    pull_ref = f"refs/pull/{head.number}/head"
    if replay:
        # story 6.1: one of the PR's commits, in the history of its head
        within = ["-C", str(mirror), "merge-base", "--is-ancestor", head.head_sha]
        if not _git_ok([*within, pull_ref], env):
            raise PRMoved("the commit is not in the PR's history")
    else:
        pulled = _git(["-C", str(mirror), "rev-parse", "--verify", pull_ref], env=env)
        if pulled != head.head_sha:
            raise PRMoved("the PR head moved since it was judged eligible")
    if _pinned(mirror, review_id, "base", head.base_sha, env):
        return
    contains = [
        "-C",
        str(mirror),
        "merge-base",
        "--is-ancestor",
        head.base_sha,
        f"refs/heads/{head.base}",
    ]
    if not _git_ok(contains, env):
        raise PRMoved(f"the base branch {head.base} no longer contains base_sha")
    if review_id:
        _pin(mirror, review_id, "base", head.base_sha, env)


def _clone(mirror: Path, dest: Path, sha: str, env: Mapping[str, str]) -> None:
    # --no-hardlinks and no --shared/--reference: an independent object store.
    _git(
        ["clone", "--quiet", "--no-hardlinks", "--no-checkout", str(mirror), str(dest)],
        env=env,
    )
    _refuse_drivers(dest, env)
    _git(["-C", str(dest), "checkout", "--quiet", "--detach", sha], env=env)


MERGE_IDENTITY = ("Columba", "columba@users.noreply.github.com")


def _merge(repo: Path, head_sha: str, env: Mapping[str, str]) -> tuple[str, ...]:
    """Story 2.8 D1-D3: merge the PR's head into the checkout of its base,
    with the built-in strategy only. Returns the paths in conflict, none
    when it merged; with conflicts the merge is aborted and the tree
    deleted. The merge commit has a fixed identity and date (the head's
    commit date) and stays local."""
    _refuse_drivers(repo, env)
    stamp = _git(["-C", str(repo), "log", "-1", "--format=%ct", head_sha], env=env)
    if not stamp.isdigit():
        raise LaunchError("git log failed")
    name, email = MERGE_IDENTITY
    date = f"{stamp} +0000"
    merge_env = {
        **env,
        "GIT_AUTHOR_NAME": name,
        "GIT_AUTHOR_EMAIL": email,
        "GIT_AUTHOR_DATE": date,
        "GIT_COMMITTER_NAME": name,
        "GIT_COMMITTER_EMAIL": email,
        "GIT_COMMITTER_DATE": date,
    }
    merge = [
        "-C",
        str(repo),
        "-c",
        f"core.hooksPath={os.devnull}",
        "-c",
        "rerere.enabled=false",
        "-c",
        "commit.gpgSign=false",
        "merge",
        "--quiet",
        "--no-ff",
        "--no-edit",
        "--no-gpg-sign",
        "--strategy=ort",
        head_sha,
    ]
    try:
        _git(merge, env=merge_env)
    except LaunchError:
        # git quotes a name that is not plain ASCII: one path per line
        unmerged = ["diff", "--name-only", "--diff-filter=U"]
        paths = _git(["-C", str(repo), *unmerged], env=env).splitlines()
        if not paths:
            raise  # not a conflict: git itself failed
        _git_ok(["-C", str(repo), "merge", "--abort"], env)
        shutil.rmtree(repo)
        return tuple(dict.fromkeys(paths))
    return ()


def reviewed_diff(cfg: Config, head: PullHead) -> Diff:
    """Story 8.2 D6: what the reviewed commit changes since it left its
    review base, from the mirror the review was cloned from. GitHub's list
    of a PR's files describes its current head, which can be a newer one."""
    state = cfg.state_dir.resolve()
    mirror = state / "mirrors" / f"{head.repo}.git"
    args = ["-c", "core.quotePath=false", "diff", "--no-color", "--no-ext-diff"]
    args += ["--no-textconv", "--no-prefix", "--find-renames"]
    try:
        done = subprocess.run(
            ["git", "-C", str(mirror), *args, f"{head.base_sha}...{head.head_sha}"],
            check=True,
            capture_output=True,
            timeout=300,
            env=_git_env(state),
        )
    except (OSError, subprocess.SubprocessError) as error:
        raise LaunchError("the reviewed commit's diff is unreadable") from error
    # as bytes: git's lines end with a line feed only, whatever a file holds
    return Diff.from_git(done.stdout.decode("utf-8", "replace"))


def _refuse_drivers(repo: Path, env: Mapping[str, str]) -> None:
    """No filter.<driver>.* or merge.<driver>.driver setting may be in effect
    where PR files are written or merged: a .gitattributes in the PR could
    name one and run a program (story 2.8 D2)."""
    try:
        found = subprocess.run(
            [
                "git",
                "-C",
                str(repo),
                "config",
                "--name-only",
                "--get-regexp",
                r"^(filter\..*|merge\..+\.driver)$",
            ],
            capture_output=True,
            text=True,
            timeout=60,
            env=dict(env),
        )
    except (OSError, subprocess.TimeoutExpired) as e:
        raise LaunchError("git config check failed") from e
    if found.returncode == 1 and not found.stdout.strip():
        return  # git config: no match
    kind = "merge" if found.stdout.lstrip().startswith("merge.") else "filter"
    raise LaunchError(f"a git {kind} driver is configured; refusing to check out")


def _grant_reviewer(dirs: ReviewDirs) -> None:
    """uid 1000 in the container writes head/, out/, session/ and reads base/.

    When the controller runs as another user, the mounted trees are opened up
    to others instead; root/ itself stays 0700, so other users of the host
    cannot reach them (the container sees each mount directly).
    """
    if os.getuid() == CONTAINER_UID:
        return
    writable = [dirs.head, dirs.out, dirs.session]
    readable = [dirs.base, dirs.github]
    if dirs.previous.is_dir():
        readable.append(dirs.previous)
    if dirs.plugins.is_dir():
        readable.append(dirs.plugins)
    if dirs.companions.is_dir():
        readable.append(dirs.companions)
    writable += [dirs.evidence, dirs.odoo_data]
    readable += [p for p in (dirs.pr, dirs.env) if p.is_dir()]
    for tree in writable:
        _chmod_tree(tree, dir_bits=0o777, file_bits=0o666)
    for tree in readable:
        _chmod_tree(tree, dir_bits=0o755, file_bits=0o644)
    dirs.job.chmod(0o644)


def handover_file_mode() -> int:
    """The mode of the files the controller writes for the container to
    read (`env/`, the GitHub token), named for the pre-E7 hand-over: for the
    container's uid only when the controller runs as that uid, else
    readable by others under the review's 0700 root, as the other mounted
    trees (`_grant_reviewer`)."""
    return 0o600 if os.getuid() == CONTAINER_UID else 0o644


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


def check_agents() -> None:
    """The trusted prompts must be there before any credential is issued."""
    for name in (*AGENT_FILES, *REFERENCE_FILES):
        path = AGENTS_DIR / name
        if path.is_symlink() or not path.is_file():
            raise LaunchError(f"the agent prompts are missing: {path}")


def progress_label(step: str, areas: Collection[str] = ()) -> str | None:
    """The fixed label for an agent's progress step, or None if unknown.

    `reviewing <area>` keeps the area's name when it is exactly one of
    `areas` (the job's triage areas), else reads "reviewing an area"."""
    words = " ".join(step.split())
    text = words.lower()
    if text in PROGRESS_LABELS:
        return text
    if text == CROSS_AREA_STEP:
        return "checking how the areas interact"
    if text == CHECKS_STEP:
        return "finishing the planned checks"
    if text.startswith(REVIEWING):
        area = words[len(REVIEWING) :]
        if area in areas and _SHOWN_AREA.fullmatch(area):
            return REVIEWING + area
        return ANY_AREA
    return None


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
        (dirs.github, GITHUB_DIR, True),
    ]
    if dirs.previous.is_dir():  # the previous review's files (story 3.3 D3)
        mounts.append((dirs.previous, PREVIOUS_DIR, True))
    if dirs.plugins.is_dir():
        mounts.append((dirs.plugins, PLUGINS_DIR, True))
    # D7: the E7 mounts, whatever the E2E decision (a tree that does not
    # exist, the stack missing or no merge, is left out).
    memory = dirs.cfg.e2e.memory
    live_mounts = [
        (dirs.cfg.e2e.stack_dir.resolve(), "/stack", True),
        (dirs.pr, "/review/pr", True),
        (dirs.companions, session.COMPANIONS_DIR, True),
        (dirs.env, session.ENV_DIR, True),
        (dirs.evidence, session.EVIDENCE_DIR, False),
        (dirs.odoo_data, session.ODOO_DATA_DIR, False),
    ]
    mounts += [m for m in live_mounts if m[0].is_dir()]
    args = [
        "create",
        "--platform",
        "linux/amd64",
        "--name",
        f"columba-review-{dirs.review_id}",
        "--user",
        f"{CONTAINER_UID}:{CONTAINER_UID}",
        "--memory",
        memory,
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
        # Container output may quote the PR or a secret: keep none of it.
        "--log-driver",
        "none",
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


GONE, RUNNING, STOPPED, UNKNOWN = "gone", "running", "stopped", "unknown"


class Docker:
    """The docker CLI. Acts on a container by the id `create` returned, or by
    one `find` verified. Never attaches: container output is not kept.

    A container's state is confirmed (gone, running, stopped) only by an
    answer from the daemon; a failure to reach it is unknown, never absence.
    """

    def __init__(self, binary: str = "docker"):
        self.binary = binary

    def _run(self, *args: str, **kwargs: Any) -> subprocess.CompletedProcess[str]:
        try:
            return subprocess.run(
                [self.binary, *args],
                capture_output=True,
                text=True,
                timeout=120,
                **kwargs,
            )
        except (OSError, subprocess.TimeoutExpired) as e:
            raise DockerError(f"docker {args[0]} failed") from e

    def create(self, args: list[str], env: Mapping[str, str]) -> str:
        done = self._run(*args, env=dict(env))
        container_id = done.stdout.strip()
        if done.returncode or not _CONTAINER_ID.match(container_id):
            raise DockerError("docker create failed")
        return container_id

    def start(self, container_id: str) -> None:
        if self._run("start", container_id).returncode:
            raise DockerError("docker start failed")

    def wait(self, container_id: str) -> _Waiter:
        try:
            return _Waiter(
                subprocess.Popen(
                    [self.binary, "wait", container_id],
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL,
                    text=True,
                )
            )
        except OSError as e:
            raise DockerError("docker wait failed") from e

    def state(self, container_id: str) -> str:
        try:
            done = self._run("inspect", "--format", "{{.State.Running}}", container_id)
        except DockerError:
            return UNKNOWN
        if done.returncode == 0:
            answer = done.stdout.strip()
            return {"true": RUNNING, "false": STOPPED}.get(answer, UNKNOWN)
        if _no_such_object(done.stderr):
            return GONE
        return UNKNOWN

    def find(self, review_id: str) -> list[str] | None:
        """Containers of this review, each verified by its unique name and
        label; None when the daemon could not answer."""
        try:
            done = self._run(
                "ps",
                "--all",
                "--no-trunc",
                "--filter",
                f"label=columba.review_id={review_id}",
                "--format",
                "{{.ID}}",
            )
        except DockerError:
            return None
        if done.returncode:
            return None
        found = []
        for container_id in done.stdout.split():
            if not _CONTAINER_ID.match(container_id):
                return None
            try:
                identity = self._run(
                    "inspect",
                    "--format",
                    '{{.Name}} {{index .Config.Labels "columba.review_id"}}',
                    container_id,
                )
            except DockerError:
                return None
            if identity.returncode:
                if _no_such_object(identity.stderr):
                    continue  # gone since ps listed it
                return None
            if identity.stdout.split() == [f"/columba-review-{review_id}", review_id]:
                found.append(container_id)
        return found

    def kill(self, container_id: str) -> None:
        self._run("kill", container_id)

    def connect(self, network: str, container_id: str) -> None:
        """Join a network (between create and start: only then can it reach
        PostgreSQL)."""
        if self._run("network", "connect", network, container_id).returncode:
            raise DockerError("docker network connect failed")

    def rm(self, container_id: str) -> None:
        """Ask for removal; only `state` says whether it happened."""
        self._run("rm", "--force", container_id)


def _no_such_object(stderr: str) -> bool:
    text = stderr.lower()
    return "no such object" in text or "no such container" in text


UNKNOWN_EXIT = -1


class _Waiter:
    """`docker wait`: poll() is None while it waits, then the container's
    exit code, or UNKNOWN_EXIT if docker did not report one (the container
    may still run)."""

    def __init__(self, process: subprocess.Popen[str]):
        self.process = process
        self.code: int | None = None

    def poll(self) -> int | None:
        if self.code is None and self.process.poll() is not None:
            out = (self.process.stdout.read() if self.process.stdout else "").strip()
            self.code = int(out) if out.isdigit() else UNKNOWN_EXIT
        return self.code

    def wait(self, timeout: float | None = None) -> int | None:
        self.process.wait(timeout=timeout)
        return self.poll()

    def kill(self) -> None:
        self.process.kill()


@dataclasses.dataclass
class _Containers:
    ids: list[str] = dataclasses.field(default_factory=list)
    states: dict[str, str] = dataclasses.field(default_factory=dict)
    process: Any = None


@dataclasses.dataclass(frozen=True)
class _Ended:
    """How the supervised run ended, before cleanup decides what to keep."""

    kind: str  # exited | timeout | create_failed | start_failed | stopped
    code: int | None = None
    reason: str | None = None


class _StopMonitor:
    """Keep observing stops while the supervisor is inside a blocking call."""

    def __init__(
        self,
        should_stop: Callable[[], str | None] | None,
        docker: Any,
        *,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ):
        self.should_stop = should_stop
        self.docker = docker
        self._clock = clock
        self._sleep = sleep
        self._read_at = clock()  # the last successful read
        self._container_id: str | None = None
        self._lock = threading.Lock()
        self._done = threading.Event()
        self._watcher: threading.Thread | None = None
        self._stopped: _Ended | None = None
        self._error: BaseException | None = None
        self._warned_at: float | None = None

    @contextmanager
    def active(self) -> Iterator[None]:
        if self.should_stop is None:
            yield
            return
        watcher = threading.Thread(target=self._watch)
        watcher.start()
        self._watcher = watcher
        try:
            yield
        finally:
            self.finish()

    def finish(self) -> None:
        if self._watcher is not None:
            self._done.set()
            self._watcher.join()
            self._watcher = None

    def track(self, container_id: str) -> None:
        with self._lock:
            self._container_id = container_id

    def check(self, *, refresh: bool = True, confirmed: bool = False) -> _Ended | None:
        """The stop, if one was read. `confirmed`: right before the container
        is created or started, only a successful read lets it go on; a read
        the state database refuses is tried again, STOP_READ_ATTEMPTS times
        in all, then the review ends. Otherwise a refused read counts as no
        stop yet (the 2026-12-09 failure): while the container runs, only
        STOP_UNREAD_MAX_SECONDS without a successful read end the review."""
        if self.should_stop is None:
            return None
        with self._lock:
            if self._error is not None:
                raise self._error
            if not refresh or self._stopped is not None:
                return self._stopped
            attempts = 0
            while True:
                try:
                    reason = self.should_stop()
                except sqlite3.OperationalError as error:
                    attempts += 1
                    now = self._clock()
                    if (
                        self._warned_at is None
                        or now - self._warned_at >= STOP_READ_WARN_SECONDS
                    ):
                        self._warned_at = now
                        log.warning(
                            "stop not read for %.0f s (%s: %s), read again",
                            now - self._read_at,
                            type(error).__name__,
                            error,
                        )
                    if confirmed:
                        if attempts >= STOP_READ_ATTEMPTS:
                            self._error = error
                            raise
                        self._sleep(STOP_READ_PAUSE_SECONDS)
                        continue
                    if (
                        self._container_id is not None
                        and now - self._read_at >= STOP_UNREAD_MAX_SECONDS
                    ):
                        self._error = error
                        raise
                    return None
                except BaseException as error:
                    self._error = error
                    raise
                break
            self._read_at = self._clock()
            if reason is not None:
                self._stopped = _Ended("stopped", reason=reason)
            return self._stopped

    def _watch(self) -> None:
        while not self._done.wait(0.5):
            try:
                if self.check() is None:
                    continue
            except BaseException:
                # The supervisor will raise the saved error and confirm cleanup.
                pass
            with self._lock:
                cid = self._container_id
            if cid is not None:
                # Force removal also prevents a pending Docker start from
                # starting this container after a kill races with startup.
                with suppress(Exception):
                    self.docker.kill(cid)
                with suppress(Exception):
                    self.docker.rm(cid)
            return


class GitHubAccess:
    """The agents' read-only GitHub installation tokens for one attempt
    (story 3.2 D6). The current one is the file `github/token`, mounted
    read-only at /review/github (git's credential helper and `gh` read it
    there); never an environment variable. It is renewed every
    GITHUB_RENEW_SECONDS. Every token minted joins the run's secrets and is
    revoked at the end."""

    def __init__(
        self,
        directory: Path,
        mint: Callable[[], str] | None = None,
        revoke: Callable[[str], bool] | None = None,
        *,
        on_token: Callable[[str], None] | None = None,
    ):
        self.path = directory / GITHUB_TOKEN_FILE
        # Story 7.2 gate A1: told every token before the file holds it.
        self._on_token = on_token
        self._mint = mint
        # one try at revoking a replaced token; one that stays valid is
        # revoked again at the end
        self._revoke = revoke
        self.tokens: list[str] = []
        self._revoked: set[str] = set()
        self.renewing = False
        self._next: float | None = None
        self.minted_any = False  # a mint was asked for (it may have minted)

    def start(self) -> str:
        """The attempt's first token, written to the file."""
        assert self._mint is not None
        self.minted_any = True
        token = self._mint()
        self.add(token)
        self.renewing = True
        return token

    def add(self, token: str) -> None:
        self.tokens.append(token)
        if self._on_token is not None:
            self._on_token(token)
        self._write(token)

    def renew(self, now: float) -> None:
        """Called on each supervision round with the run's clock: a new
        token every GITHUB_RENEW_SECONDS of the container's run. A failed
        mint keeps the current token (it lives an hour) and is tried again a
        minute later."""
        if not self.renewing or self._mint is None:
            return
        if self._next is None:
            self._next = now + GITHUB_RENEW_SECONDS
            return
        if now < self._next:
            return
        try:
            token = self._mint()
        except Exception as error:  # noqa: BLE001 - logged by type only
            log.warning("GitHub token not renewed (%s)", type(error).__name__)
            self._next = now + GITHUB_RETRY_SECONDS
            return
        replaced = self.unrevoked()
        try:
            self.add(token)
        except Exception as error:  # noqa: BLE001 - the current token stays
            # not recorded for the guard: never used, revoked at once
            log.warning("GitHub token not recorded (%s)", type(error).__name__)
            if token not in self.tokens:
                self.tokens.append(token)
            if self._revoke is not None:
                self.revoke_all(self._revoke, [token])
            self._next = now + GITHUB_RETRY_SECONDS
            return
        self._next = now + GITHUB_RENEW_SECONDS
        if self._revoke is not None:
            # the token it replaces is revoked at once: only the file's
            # token stays valid (story 3.2 D6)
            self.revoke_all(self._revoke, replaced)

    def revoke_all(
        self, revoke: Callable[[str], bool], tokens: list[str] | None = None
    ) -> bool:
        done = True
        for token in self.unrevoked() if tokens is None else tokens:
            if revoke(token):
                self._revoked.add(token)
            else:
                done = False
        return done

    def unrevoked(self) -> list[str]:
        return [token for token in self.tokens if token not in self._revoked]

    def clear(self) -> None:
        """Empty the file (best effort: the tokens are revoked anyway)."""
        self.renewing = False
        try:
            self._write("")
        except OSError as error:
            log.warning("GitHub token file not emptied (%s)", type(error).__name__)

    def _write(self, text: str) -> None:
        """A new file renamed over the old one: the container never reads a
        half-written token. Its mode is `handover_file_mode()`."""
        directory = self.path.parent
        fd, tmp = tempfile.mkstemp(prefix=".token.", dir=directory)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                os.fchmod(f.fileno(), handover_file_mode())
                f.write(text)
            os.replace(tmp, self.path)
        except BaseException:
            with suppress(OSError):
                os.unlink(tmp)
            raise


def clear_github_token(
    review_dir: str | Path, revoke: Callable[[str], bool] | None = None
) -> None:
    """Recovery: revoke at GitHub the token an abandoned attempt left in its
    file (the renewal revoked the ones it replaced), then empty the file."""
    directory = Path(review_dir) / "github"
    if not directory.is_dir() or directory.is_symlink():
        return
    access = GitHubAccess(directory)
    path = access.path
    token = ""
    if path.is_file() and not path.is_symlink():
        try:
            token = path.read_text(encoding="utf-8").strip()
        except OSError as error:
            log.warning("GitHub token file unreadable (%s)", type(error).__name__)
    if token and revoke is not None:
        try:
            if not revoke(token):
                log.error("an abandoned GitHub token was not revoked")
        except Exception as error:  # noqa: BLE001 - it expires within the hour
            log.error("an abandoned GitHub token was not revoked (%s)", error)
    access.clear()


def github_revoker(app: Any) -> Callable[[str], bool]:
    """One revocation try of an installation token: True once GitHub says
    it no longer works."""
    return lambda token: _github_revocation(app, token) == "done"


class _Live:
    """Story 7.2 D7, the E7 path around the container: the environment
    prepared before `docker create`, the E2E network joined between create
    and start, the staging window open from right before `docker start`
    to the end of the run, the environment cleaned up after it."""

    def __init__(
        self,
        dirs: ReviewDirs,
        environment: Any,
        docker: Any,
        staging: Any,
        signals: Any = None,
    ):
        self.dirs = dirs
        self.environment = environment
        self.docker = docker
        self.staging = staging
        self.opened = False
        # Story 7.5 D3: the proxy's final reserve (`FinalSignals`), the
        # wrap-up signal that came first, the runner's final turn seen and
        # the final reserve opened for it.
        self.signals = signals
        self.minutes, self.target = session_limits(dirs.cfg, job_triage(dirs))
        self.wrap_up: str | None = None
        self.final_turn = False
        self.final_open = False

    def deadline_seconds(self) -> float:
        return self.minutes * 60

    def round(self, elapsed: float) -> None:
        """One supervision round (D3): the wrap-up at the deadline minus
        `review.final_turn_minutes`, or once the proxy marked the review
        `final_due`; after the runner recorded its `final_turn` phase, the
        final reserve opened and `env/final-open` written."""
        review_id = self.dirs.review_id
        if self.wrap_up is None:
            final_minutes = self.dirs.cfg.review.final_turn_minutes
            if elapsed >= (self.minutes - final_minutes) * 60:
                self.signal("time")
            elif self._ask("final_due", review_id):
                self.signal("final_due")
        if not self.final_turn and self._final_turn_recorded():
            self.final_turn = True
        if self.final_turn and not self.final_open:
            self._ask("open_final", review_id)
            if self._ask("final_open", review_id):
                self._write_env(session.FINAL_OPEN)
                self.final_open = True

    def signal(self, kind: str) -> None:
        self.wrap_up = kind
        self._write_env(session.WRAP_UP)
        log.info("review %s: wrap-up (%s)", self.dirs.review_id, kind)

    def _ask(self, what: str, review_id: str) -> bool:
        if self.signals is None:
            return False
        try:
            return bool(getattr(self.signals, what)(review_id))
        except Exception as error:  # noqa: BLE001 - asked again next round
            log.warning(
                "review %s: %s unknown (%s)", review_id, what, type(error).__name__
            )
            return False

    def _write_env(self, name: str) -> None:
        path = self.dirs.env / name
        try:
            if path.is_symlink() or path.exists():
                return
            fd = os.open(
                path,
                os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                handover_file_mode(),
            )
            os.close(fd)
        except OSError as error:
            log.warning(
                "review %s: %s not written (%s)",
                self.dirs.review_id,
                name,
                type(error).__name__,
            )

    def _final_turn_recorded(self) -> bool:
        events, _ = container_events(self.dirs.out)
        return any(event.phase == "final_turn" for event in events)

    def ended_signals(self) -> tuple[str | None, bool]:
        """At the end: the wrap-up signal (a final_due the supervisor had
        not seen yet counts) and whether the runaway latch fired."""
        review_id = self.dirs.review_id
        wrap_up = self.wrap_up
        if wrap_up is None and self._ask("final_due", review_id):
            wrap_up = "final_due"
        return wrap_up, self._ask("exhausted", review_id)

    def after_create(self, container_id: str) -> None:
        if self.dirs.e2e.runs:
            self.docker.connect(self.dirs.cfg.e2e.network, container_id)

    def before_start(self) -> None:
        if self.staging is not None and self.dirs.e2e.runs:
            self.staging.window.open(self.dirs.review_id)
            self.opened = True

    def end(self) -> None:
        if self.opened:
            self.staging.window.close(self.dirs.review_id)
            self.opened = False

    def cleanup(self) -> tuple[str, ...]:
        return tuple(self.environment.cleanup())

    def write_status(self) -> None:
        """`collected/env-status.json` (C3), from the attempt's
        `env-setup.json` (untrusted: read without following links, size
        limited, schema-checked by `status()`). Best effort."""
        setup = None
        try:
            dir_fd = _open_out(self.dirs.out)
        except OSError:
            dir_fd = None
        if dir_fd is not None:
            try:
                raw, _ = _read_limited(dir_fd, session.ENV_SETUP, 256 * 1024)
            finally:
                os.close(dir_fd)
            try:
                setup = json.loads(raw) if raw is not None else None
            except (ValueError, RecursionError):
                setup = None
        try:
            status = self.environment.status(setup if isinstance(setup, dict) else None)
            self.dirs.collected.mkdir(mode=0o700, exist_ok=True)
            path = self.dirs.collected / "env-status.json"
            path.unlink(missing_ok=True)
            fd = os.open(
                path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600
            )
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(json.dumps(status, indent=2) + "\n")
        except Exception as error:  # noqa: BLE001 - reported, the run stands
            log.warning(
                "review %s: env-status.json not written (%s)",
                self.dirs.review_id,
                type(error).__name__,
            )


def _run(
    dirs: ReviewDirs,
    *,
    proxy_token: str,
    github: GitHubAccess,
    context7_key: str | None,
    on_progress: Callable[[str], None],
    stop: _StopMonitor,
    live: _Live,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
    poll_seconds: float = 1.0,
    db: Any = None,
    on_session: Callable[[str], None] | None = None,
    skip_progress: bool = False,
) -> RunResult:
    """Run the review container, remove it, and only then collect what it
    wrote. A container not confirmed gone is a cleanup error: nothing is
    collected while it may still write. The stop callback can run on the
    supervisor thread or the monitor thread."""
    cfg = dirs.cfg
    check_agents()
    docker = stop.docker
    env = {
        **os.environ,
        "ANTHROPIC_BASE_URL": cfg.review.proxy_url_in_container,
        "ANTHROPIC_AUTH_TOKEN": proxy_token,
        "CONTEXT7_API_KEY": context7_key or "",
    }

    def result(outcome, error, code=None, frozen=None, cleanup=(), stop=None):
        from columba.controller import environment

        # every token of the attempt, renewed ones too, and every generated
        # secret of every attempt (D6)
        issued = (
            proxy_token,
            *github.tokens,
            context7_key,
            *environment.generated_secrets(dirs.root),
        )
        return RunResult(
            dirs.review_id,
            outcome,
            error,
            code,
            frozen,
            dirs.session,
            cleanup,
            tuple(secret for secret in issued if secret),
            stop=stop,
        )

    containers = _Containers()
    review = _ReviewPhase(db, dirs.review_id)
    try:
        try:
            ended = _supervise(
                dirs,
                docker,
                env,
                containers,
                on_progress,
                clock,
                sleep,
                poll_seconds,
                stop,
                live,
                review,
                github=github,
                on_session=on_session,
                skip_progress=skip_progress,
            )
        finally:
            # Story 5.2 D8: the run ends here, also on failure, kill or
            # timeout: staging closes before anything else.
            live.end()
            stop.finish()
        # A Docker wait can return the exit code caused by the monitor's kill.
        ended = stop.check(refresh=False) or ended
    except BaseException as e:
        review.end("failed")
        problems = _cleanup(db, docker, dirs.review_id, containers, sleep, live)
        if problems:
            _report_unresolved(e, dirs.review_id, problems)
        raise
    review.end(_review_outcome(ended))
    live.write_status()
    problems = _cleanup(db, docker, dirs.review_id, containers, sleep, live)
    if problems and problems[0] in ("container_not_removed", "container_state_unknown"):
        return result("error", problems[0], ended.code, cleanup=problems)
    if ended.kind == "create_failed":
        return result("error", "docker_create_failed", cleanup=problems)
    if ended.kind == "start_failed":
        return result("error", "docker_start_failed", cleanup=problems)
    # The container is confirmed gone: nothing writes.
    _import_events(db, dirs)
    return _live_result(dirs, ended, live, result, problems)


def _live_result(
    dirs: ReviewDirs,
    ended: _Ended,
    live: _Live,
    result: Callable[..., RunResult],
    problems: tuple[str, ...],
) -> RunResult:
    """D6, D8: the newest attempt's last coherent checkpoint collected with
    the records it names, and why the review stopped (C9)."""
    wrap_up, latched = live.ended_signals()
    chosen = choose_checkpoint(dirs)
    stop = stop_reason(ended, wrap_up, latched, live.final_turn, chosen)
    code = ended.code if ended.kind == "exited" else None
    if (
        code in (0, session.RUNNER_EXIT_INVALID)
        and stop == "session_failed"
        and not live.final_turn
        and _invalid_previous_findings(dirs)
    ):
        return result(
            "invalid_findings", report.INVALID_FINDINGS, code, cleanup=problems
        )
    if chosen is None:
        if ended.kind == "stopped":
            return result("stopped", ended.reason, cleanup=problems, stop=stop)
        error = "timeout" if ended.kind == "timeout" else "no_checkpoint"
        return result("error", error, code, cleanup=problems, stop=stop)
    frozen = write_collected(
        dirs, chosen, stop=stop, wrap_up=wrap_up, minutes=live.minutes
    )
    return result("ok", None, code, frozen, problems, stop=stop)


def _invalid_previous_findings(dirs: ReviewDirs) -> bool:
    """A completed session must account for the previous review in its final files."""
    files = cp.read_set(dirs.out) or {}
    if session.FINDINGS not in files:
        return False
    findings = files[session.FINDINGS]
    if schemas.error_paths("findings", findings):
        return False
    previous = cp.read_previous(job_triage(dirs), dirs.previous)
    return bool(previous.problems(findings) or schemas.findings_rule_problems(findings))


def stop_reason(
    ended: _Ended,
    wrap_up: str | None,
    latched: bool,
    final_turn: bool,
    chosen: Chosen | None,
) -> str | None:
    """D6: `stopped` for the controller's stop, `runaway` when the latch
    fired, `time_limit` by time (the wrap-up or the hard deadline), `budget`
    when the final reserve was reached (the loop says `funds` when the
    month's room cut the grant), else `session_failed` unless the session
    ended by itself with coherent final files (None)."""
    if ended.kind == "stopped":
        return "stopped"
    if latched:
        return "runaway"
    if ended.kind == "timeout" or wrap_up == "time":
        return "time_limit"
    if wrap_up == "final_due":
        return "budget"
    finished = (
        ended.kind == "exited"
        and ended.code == 0
        and not final_turn  # a final turn without a signal: the session failed
        and chosen is not None
        and chosen.live
        and chosen.meta["kind"] != "notes"
    )
    return None if finished else "session_failed"


def _phase_start(db: Any, review_id: str, phase: str) -> int | None:
    """A phase row, best effort: timing never stops a review."""
    if db is None:
        return None
    try:
        return phases.record(db, review_id, phases.Event(phase, phases.now()))
    except Exception as error:  # noqa: BLE001
        log.warning(
            "review %s: %s not timed (%s)", review_id, phase, type(error).__name__
        )
        return None


def _phase_finish(db: Any, row: int | None, outcome: str) -> None:
    if db is None or row is None:
        return
    try:
        phases.finish(db, row, outcome)
    except Exception as error:  # noqa: BLE001
        log.warning("phase row %d not finished (%s)", row, type(error).__name__)


def container_events(out: Path) -> tuple[list[phases.Event], list[str]]:
    """The steps of out/phases.jsonl, and what was refused, a problem per
    line or for the whole file: the container writes it, so it is read without
    following links, at most LIMITS bytes, and only its own phases count."""
    raw, reason = cp.read_bytes(out, phases.EVENTS_FILE, LIMITS["phases.jsonl"])
    if raw is None:
        return [], [] if reason == "missing" else [reason]
    events, problems = phases.read_events(raw)
    own = [event for event in events if event.phase in phases.CONTAINER_PHASES]
    if len(own) < len(events):
        problems.append("a phase of the controller's")
    return own, problems


def _import_events(db: Any, dirs: ReviewDirs) -> None:
    """The container's steps into `phases`, for `columba stats`; best effort,
    the refused lines counted in the log, never printed."""
    if db is None:
        return
    events, problems = container_events(dirs.out)
    if problems:
        log.warning(
            "review %s: phase events refused (%d problems)",
            dirs.review_id,
            len(problems),
        )
    try:
        phases.record(db, dirs.review_id, *events)
    except Exception as error:  # noqa: BLE001 - timing never fails a review
        log.warning(
            "review %s: phase events not imported (%s)",
            dirs.review_id,
            type(error).__name__,
        )


class _ReviewPhase:
    """The `review` phase: container start -> its end."""

    def __init__(self, db: Any, review_id: str):
        self.db, self.review_id, self.row = db, review_id, None

    def start(self) -> None:
        self.row = _phase_start(self.db, self.review_id, "review")

    def end(self, outcome: str) -> None:
        _phase_finish(self.db, self.row, outcome)


def _review_outcome(ended: _Ended) -> str:
    if ended.kind == "timeout":
        return "timeout"
    return "ok" if ended.kind == "exited" and ended.code == 0 else "failed"


def _cleanup(
    db: Any,
    docker: Any,
    review_id: str,
    containers: _Containers,
    sleep: Callable[[float], None],
    live: _Live,
) -> tuple[str, ...]:
    """The `cleanup` phase: remove the container, then
    `Environment.cleanup()` (both databases, the role, the filestore and
    the clones), also when the run failed. Returns what could not be
    confirmed ended."""
    row = _phase_start(db, review_id, "cleanup")
    problem = None
    env_problems: tuple[str, ...] = ()
    ended = False
    try:
        problem = _end(docker, review_id, containers, sleep)
    finally:
        try:
            env_problems = live.cleanup()
            ended = True
        finally:
            clean = ended and problem is None and not env_problems
            _phase_finish(db, row, "ok" if clean else "failed")
    return tuple(p for p in (problem, *env_problems) if p)


def _supervise(
    dirs: ReviewDirs,
    docker: Any,
    env: Mapping[str, str],
    containers: _Containers,
    on_progress: Callable[[str], None],
    clock: Callable[[], float],
    sleep: Callable[[float], None],
    poll_seconds: float,
    stop: _StopMonitor,
    live: _Live,
    review: _ReviewPhase | None = None,
    *,
    github: GitHubAccess | None = None,
    on_session: Callable[[str], None] | None = None,
    skip_progress: bool = False,
) -> _Ended:
    """Create, start and watch the container. Cleanup is the caller's: it
    finds a container whose id never came back by its review identity.
    The GitHub token is renewed (story 3.2 D6) and the session's wrap-up
    and final reserve watched (story 7.5 D3) on each round. The session the
    runner reports goes to `on_session` as soon as it is read.
    `skip_progress`: a resumed session's earlier progress lines are not
    read again."""
    # a successful stop read before create and before start (and the
    # staging window): never a refused read taken for "no stop"
    if (ended := stop.check(confirmed=True)) is not None:
        return ended
    try:
        containers.ids.append(docker.create(container_args(dirs), env))
    except DockerError:
        return stop.check() or _Ended("create_failed")
    container_id = containers.ids[0]
    stop.track(container_id)
    if (ended := stop.check(confirmed=True)) is not None:
        return ended
    try:
        # D7: the network joined between create and start, the staging
        # window opened right before start
        live.after_create(container_id)
        live.before_start()
        docker.start(container_id)
        if (ended := stop.check()) is not None:
            return ended
        containers.process = docker.wait(container_id)
    except DockerError:
        return stop.check() or _Ended("start_failed")
    reader = ProgressReader(dirs.out, skip_existing=skip_progress)
    reported: str | None = None
    started = clock()
    deadline = started + live.deadline_seconds()  # story 7.5 D3
    if review is not None:
        review.start()
    while True:
        checked_at = clock()
        if (ended := stop.check()) is not None:
            return ended
        if github is not None:
            github.renew(checked_at)
        live.round(checked_at - started)
        # the deadline before the exit: an exit seen only after a stalled
        # round (a busy stop read) is not on time
        if clock() >= deadline:
            return _Ended("timeout")
        code = containers.process.poll()
        steps = reader.read_new()
        if reader.session_id not in (None, reported):
            reported = reader.session_id
            if on_session is not None:
                try:
                    on_session(reported)
                except Exception as error:  # noqa: BLE001 - bookkeeping only
                    log.warning(
                        "review %s: session not recorded (%s)",
                        dirs.review_id,
                        type(error).__name__,
                    )
        for step in steps:
            on_progress(step)
            if (ended := stop.check(refresh=False)) is not None:
                return ended
        if code is not None:
            return _Ended("exited", code)
        if clock() >= deadline:
            return _Ended("timeout")
        if stop.should_stop is None:
            sleep(poll_seconds)
        else:
            sleep(max(0.0, min(poll_seconds, 1.0) - (clock() - checked_at)))


class _Deferred:
    """Ctrl-C during cleanup: remember it, let every cleanup attempt run,
    then raise it. Other errors of a cleanup step count as a failed step."""

    def __init__(self) -> None:
        self.interrupt: KeyboardInterrupt | None = None

    def call(self, action: Callable[..., Any], *args: Any, default: Any = None) -> Any:
        try:
            return action(*args)
        except KeyboardInterrupt as e:
            self.interrupt = self.interrupt or e
        except Exception:  # noqa: BLE001 - the caller confirms the state
            pass
        return default


def _end(
    docker: Any, review_id: str, containers: _Containers, sleep: Callable[[float], None]
) -> str | None:
    """End every container of this review: look it up by its verified
    identity, then kill and remove each known or newly found one and confirm
    by id that it is gone. Retried; returns None once a lookup answered and
    every container is confirmed gone, else the cleanup code. A Ctrl-C waits
    until all attempts ran, then is raised with what stayed unresolved."""
    deferred = _Deferred()
    resolved = False
    for attempt in range(CLEANUP_ATTEMPTS):
        if attempt:
            deferred.call(sleep, CLEANUP_PAUSE_SECONDS)
        found = deferred.call(docker.find, review_id)
        if found is not None:
            containers.ids.extend(c for c in found if c not in containers.ids)
        for container_id in list(containers.ids):
            state = deferred.call(docker.state, container_id, default=UNKNOWN)
            if state == RUNNING:
                deferred.call(docker.kill, container_id)
            if state != GONE:
                deferred.call(docker.rm, container_id)
                state = deferred.call(docker.state, container_id, default=UNKNOWN)
            containers.states[container_id] = state
            if state == GONE:
                containers.ids.remove(container_id)
        if found is not None and not containers.ids:
            resolved = True
            break
    deferred.call(_stop_waiter, containers.process)
    code = None
    if not resolved:
        left = [containers.states.get(c, UNKNOWN) for c in containers.ids]
        code = (
            "container_not_removed"
            if any(state in (RUNNING, STOPPED) for state in left)
            else "container_state_unknown"
        )
    if deferred.interrupt is not None:
        if code:
            _report_unresolved(deferred.interrupt, review_id, (code,))
        raise deferred.interrupt
    return code


def _stop_waiter(process: Any) -> None:
    if process is None or process.poll() is not None:
        return
    try:
        process.wait(timeout=5)
    except subprocess.TimeoutExpired:
        process.kill()


def remove_review_containers(docker: Docker, review_id: str) -> str | None:
    """Recover containers for a known review and confirm their removal."""
    return _end(docker, review_id, _Containers(), time.sleep)


def _report_unresolved(error: BaseException, review_id: str, problems: tuple) -> None:
    """While an exception (Ctrl-C) propagates, no result can carry them."""
    text = ", ".join(problems)
    log.error("review %s: cleanup unresolved: %s", review_id, text)
    error.add_note(f"columba review {review_id}: cleanup unresolved: {text}")


@dataclass(frozen=True)
class E2EDeps:
    """The environment's PostgreSQL and the template's status (story 2.1,
    7.2)."""

    pg: Any  # columba.controller.pg.Postgres
    template_status: Callable[..., Any]  # pg.template_status


def default_e2e_deps(cfg: Config, postgres: Any = None) -> E2EDeps:
    from columba.controller import pg

    postgres = postgres or pg.Postgres(cfg)

    def template_status(state: Any, cfg: Config) -> Any:
        return pg.template_status(state, cfg, pg=postgres)

    return E2EDeps(postgres, template_status)


def _holding_the_stack(launch: Callable[..., RunResult]) -> Callable[..., RunResult]:
    """Story 8.5 D6: no sync replaces the stack from a launch's first look
    at it to the end of its cleanup."""

    @functools.wraps(launch)
    def held(head: PullHead, cfg: Config, **kwargs: Any) -> RunResult:
        from columba.controller import stack

        with stack.using(cfg):
            return launch(head, cfg, **kwargs)

    return held


@_holding_the_stack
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
    review_id: str | None = None,
    triage: dict[str, Any] | None = None,
    budget_usd: Decimal | float | None = None,
    should_stop: Callable[[], str | None] | None = None,
    state: Any = None,
    e2e_deps: E2EDeps | None = None,
    resume: Resume | None = None,
    on_review_dir: Callable[[Path], None] | None = None,
    on_session: Callable[[str], None] | None = None,
    previous_findings: dict[str, Any] | None = None,
    staging: Staging | None = None,
    replay: bool = False,
    companion_search: Any = None,
    companion_pins: list[dict[str, Any]] | None = None,
    inputs: texts.Inputs | None = None,
    last_launch: Path | None = None,
    final_signals: Any = None,
    **run_kwargs: Any,
) -> RunResult:
    """Prepare, issue this review's credentials, run, and end them all: the
    proxy token and the review's GitHub tokens are revoked on every path.
    A claim uses the scheduler's review id, triage, and grant. With `state`,
    the review's phases are timed; it is required: the live session's
    environment (story 7.2) is prepared before `docker create` and cleaned
    up after. A `resume` (story 3.2, 7.5 D7) runs the session's next
    attempt in the directory of the last launch; `on_review_dir` gets the
    directory each launch lays out, `on_session` the Agent SDK session the
    runner reports. `staging`: the controller's staging proxy, when it runs
    (story 5.2). `replay`: a past commit of the PR (story 6.1).
    `companion_search` (a `companions.Search`) finds and checks out the
    companion PRs, or fetches them again at their pinned SHAs on a resume
    (`companion_pins` when that resume starts the review over, and
    `last_launch` the directory whose rules plugins it keeps); `inputs`
    what people wrote about the PR (story 8.7), for a new directory only;
    `final_signals` (default: the ledger at `cfg.db_path`) the proxy's
    final reserve the supervisor watches."""
    db = state.db if state is not None else None
    try:
        check_agents()
        if e2e_deps is None and state is not None:
            e2e_deps = default_e2e_deps(cfg)
        e2e = decide_live(cfg, state, e2e_deps)
        if resume is not None and review_id is None:
            raise LaunchError("a resume needs its review id")
    except LaunchError as error:
        error.before_issuance = True
        raise
    stop = _StopMonitor(should_stop, docker or Docker())
    with stop.active():
        stop.check()
        started = phases.now()
        try:
            if resume is None:
                dirs = prepare(
                    head,
                    cfg,
                    reader_token,
                    model=model,
                    remote_url=remote_url,
                    review_id=review_id,
                    triage=triage,
                    e2e=e2e,
                    previous_findings=previous_findings,
                    state=state,
                    replay=replay,
                    companion_search=companion_search,
                    companion_pins=companion_pins,
                    inputs=inputs,
                    last_launch=last_launch,
                )
            else:
                assert review_id is not None
                dirs = reuse(
                    head,
                    cfg,
                    reader_token,
                    resume,
                    review_id=review_id,
                    model=model,
                    remote_url=remote_url,
                    triage=triage,
                    e2e=e2e,
                    state=state,
                    companion_search=companion_search,
                )
        except (LaunchError, OSError) as error:
            if not isinstance(error, LaunchError):
                error = LaunchError(f"prepare failed ({type(error).__name__})")
            error.before_issuance = True
            if db is not None and review_id is not None:
                _record(db, review_id, "prepare", started, "failed")
            raise error from None
        if db is not None:
            _record(db, dirs.review_id, "prepare", started, "ok")
        if on_review_dir is not None:
            try:
                on_review_dir(dirs.root)
            except Exception as error:  # noqa: BLE001 - bookkeeping only
                log.warning(
                    "review %s: directory not recorded (%s)",
                    dirs.review_id,
                    type(error).__name__,
                )
        return _launch_prepared(
            dirs,
            app=app,
            tokens=tokens,
            context7_key=context7_key,
            on_progress=on_progress,
            budget_usd=budget_usd,
            scheduled=review_id is not None,
            stop=stop,
            run_kwargs=run_kwargs,
            db=db,
            e2e_deps=e2e_deps,
            resume=resume,
            on_session=on_session,
            staging=staging,
            final_signals=(
                FinalSignals(cfg.db_path) if final_signals is None else final_signals
            ),
        )


def decide_live(cfg: Config, state: Any, deps: E2EDeps | None) -> Any:
    """Story 7.2 D2, before anything is issued: E2E runs unless the stack
    is missing; the template's status says whether `anon` exists."""
    from columba.controller import environment, template

    if state is None or deps is None:
        raise LaunchError("the live session needs the state")

    def revisions() -> dict[str, str] | None:
        if not isinstance(state, State):
            return None
        return template.recorded_revisions(state, cfg)

    return environment.decide(cfg, state, deps.template_status, revisions=revisions)


STACK_RECORD = "stack.json"  # beside each attempt's out/, kept with it


def _record_stack(dirs: ReviewDirs) -> None:
    """Story 8.5 D3: the attempt's copy of the stack's revisions.json, best
    effort (without a stack there is none, and the review says so)."""
    from columba.controller import stack

    path = dirs.out.parent / STACK_RECORD
    with suppress(stack.StackError, OSError):
        data = stack.record(dirs.cfg)
        path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")


def _record(db: Any, review_id: str, phase: str, started: str, outcome: str) -> None:
    """A finished phase row, best effort: timing never stops a launch."""
    event = phases.Event(phase, started, phases.now(), outcome)
    try:
        phases.record(db, review_id, event)
    except Exception as error:  # noqa: BLE001
        log.warning(
            "review %s: %s not timed (%s)", review_id, phase, type(error).__name__
        )


def _launch_prepared(
    dirs: ReviewDirs,
    *,
    app: TokenMinter,
    tokens: TokenIssuer,
    context7_key: str | None,
    on_progress: Callable[[str], None],
    budget_usd: Decimal | float | None,
    scheduled: bool,
    stop: _StopMonitor,
    run_kwargs: dict[str, Any],
    db: Any = None,
    e2e_deps: E2EDeps | None = None,
    resume: Resume | None = None,
    on_session: Callable[[str], None] | None = None,
    staging: Staging | None = None,
    final_signals: Any = None,
) -> RunResult:
    from columba.controller import environment

    cfg = dirs.cfg
    sleep = run_kwargs.get("sleep", time.sleep)
    _record_stack(dirs)

    def record(token: str) -> None:
        """Gate A1: every credential of the attempt in its guard record
        before its first use (renewals included)."""
        environment.record_secrets(dirs.root, dirs.attempt, [token])

    github = GitHubAccess(
        dirs.github,
        lambda: app.mint(review_scope(cfg)),
        github_revoker(app),
        on_token=record,
    )
    live = None
    proxy_attempted = False
    try:
        if stop.check() is None:
            github.start()
        stopped = stop.check()
        if stopped is not None:
            result = RunResult(
                dirs.review_id,
                "stopped",
                stopped.reason,
                None,
                None,
                dirs.session,
                secrets=tuple(github.tokens),
            )
        else:
            # D7: the session's deadline, today's margin
            ttl = (cfg.review.timeout_minutes + PROXY_TTL_MARGIN_MINUTES) * 60
            grant = cfg.review.budget_usd if budget_usd is None else budget_usd
            proxy_attempted = True
            proxy_token = tokens.issue(
                dirs.review_id, budget_usd=float(grant), ttl_seconds=ttl
            )
            record(proxy_token)
            assert e2e_deps is not None
            env = environment.Environment(
                cfg,
                dirs,
                e2e_deps.pg,
                companions=dirs.companion_set
                if dirs.companion_set is not None
                else _no_companions(),
                staging=staging,
                proxy_token=proxy_token,
                git_env=_git_env(cfg.state_dir.resolve()),
                file_mode=handover_file_mode(),
                db=db,
            )
            live = _Live(dirs, env, stop.docker, staging, final_signals)
            # D7: before `docker create`; from here to the run's own
            # cleanup, a failure cleans the environment up (gate A7)
            env.prepare()
            _grant_reviewer(dirs)
            result = _run(
                dirs,
                proxy_token=proxy_token,
                github=github,
                context7_key=context7_key,
                on_progress=on_progress,
                stop=stop,
                live=live,
                db=db,
                on_session=on_session,
                skip_progress=resume is not None,
                **run_kwargs,
            )
    except BaseException as e:
        if live is not None:
            # gate A7: preparation through launch (idempotent after the
            # run's own cleanup)
            live.cleanup()
        if isinstance(e, LaunchError):
            # Only an error raised before the first credential was asked for
            # (a GitHub mint that failed may still have minted one).
            e.before_issuance = not (github.minted_any or proxy_attempted)
        github.clear()
        problems, interrupt = _revoke_all(
            app,
            tokens,
            dirs.review_id,
            github.unrevoked(),
            sleep,
            revoke_proxy=proxy_attempted,
        )
        # A Ctrl-C during revocation wins over another error: stop.
        raised = (
            e if interrupt is None or isinstance(e, KeyboardInterrupt) else interrupt
        )
        if problems:
            _report_unresolved(raised, dirs.review_id, problems)
        if raised is e:
            raise
        raise raised from e
    github.clear()
    problems, interrupt = _revoke_all(
        app,
        tokens,
        dirs.review_id,
        github.unrevoked(),
        sleep,
        revoke_proxy=proxy_attempted,
    )
    cleanup = result.cleanup + problems
    if interrupt is not None:
        if cleanup:
            _report_unresolved(interrupt, dirs.review_id, cleanup)
        raise interrupt
    if not problems:
        return result
    if scheduled and cleanup == ("github_token_not_revoked",):
        return dataclasses.replace(result, cleanup=cleanup)
    return dataclasses.replace(
        result, outcome="error", error=cleanup[0], cleanup=cleanup
    )


def _no_companions() -> Any:
    from columba.controller.companions import CompanionSet

    return CompanionSet(())


def _revoke_all(
    app: Any,
    tokens: TokenIssuer,
    review_id: str,
    github_tokens: list[str],
    sleep: Callable[[float], None],
    *,
    revoke_proxy: bool,
) -> tuple[tuple[str, ...], KeyboardInterrupt | None]:
    """Revoke the proxy token and every GitHub token of the attempt, each
    with all its attempts even if Ctrl-C comes meanwhile: returns what
    stayed unrevoked and the deferred Ctrl-C."""
    deferred = _Deferred()
    problems = []

    def proxy() -> str:
        tokens.revoke(review_id)
        return "done"

    if revoke_proxy and not _until_done(proxy, sleep, deferred):
        problems.append("proxy_token_not_revoked")
    github_left = False
    for token in github_tokens:
        if not _until_done(
            lambda token=token: _github_revocation(app, token), sleep, deferred
        ):
            github_left = True
    if github_left:
        problems.append("github_token_not_revoked")
    return tuple(problems), deferred.interrupt


def _until_done(
    action: Callable[[], str], sleep: Callable[[float], None], deferred: _Deferred
) -> bool:
    """Up to CLEANUP_ATTEMPTS tries of an action answering done, retry or
    failed; an exception is a retry, a Ctrl-C is deferred."""
    for attempt in range(CLEANUP_ATTEMPTS):
        if attempt:
            deferred.call(sleep, CLEANUP_PAUSE_SECONDS)
        verdict = deferred.call(action, default="retry")
        if verdict == "done":
            return True
        if verdict == "failed":
            return False
    return False


def _github_revocation(app: Any, token: str) -> str:
    """done once GitHub confirms the token no longer works."""
    try:
        app.revoke(token)
    except GitHubError as e:
        if e.status == 401:
            return "done"  # already invalid: it cannot be used
        if e.status in (408, 429) or e.status >= 500:
            return "retry"  # transient
        return "failed"
    except httpx.HTTPError:
        return "retry"
    return "done"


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
    confined open as collect. A FIFO or symlink is skipped, never waited on.
    The runner's `session` line (story 3.2) is not a step: its session id,
    if it has the shape of one, is kept in `session_id`. `skip_existing`
    starts after the lines already there (a resumed session's)."""

    def __init__(self, out: Path, *, skip_existing: bool = False):
        self.out = out
        self.offset = 0
        self.lines = 0
        self.partial = b""
        self.skipping = False  # inside a line longer than the limit
        self.identity: tuple[int, int] | None = None
        self.session_id: str | None = None
        if skip_existing:
            fd = self._open()
            if fd is not None:
                try:
                    info = os.fstat(fd)
                    self.identity = (info.st_dev, info.st_ino)
                    self.offset = info.st_size
                finally:
                    os.close(fd)

    def _open(self) -> int | None:
        try:
            out_fd = _open_out(self.out)
        except OSError:
            return None
        try:
            fd, _ = _open_confined(out_fd, "progress.jsonl")
        finally:
            os.close(out_fd)
        return fd

    def read_new(self) -> list[str]:
        if self.lines >= PROGRESS_MAX_LINES:
            return []
        fd = self._open()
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
            entry = _entry(line)
            if entry is None:
                continue
            if entry["step"] == SESSION_STEP:
                sid = entry.get("session_id")
                if isinstance(sid, str) and _SESSION_ID.fullmatch(sid):
                    self.session_id = sid
                continue
            steps.append(entry["step"])
        self.partial = rest
        if len(self.partial) > PROGRESS_LINE_MAX:
            self.partial, self.skipping = b"", True
        return steps


def _entry(line: bytes) -> dict[str, Any] | None:
    if len(line) > PROGRESS_LINE_MAX:
        return None
    try:
        entry = json.loads(line)
    except (ValueError, RecursionError):  # RecursionError: nesting too deep
        return None
    if not isinstance(entry, dict) or not isinstance(entry.get("step"), str):
        return None
    return entry


# --- the live session's collection (story 7.5 D8, C8) ------------------------

STOP_FILE = "stop.json"
ENV_STATUS_FILE = "env-status.json"
ATTEMPT_RECORDS = (session.TESTS, session.DB_HISTORY, session.ENV_SETUP)
RECORD_LIMITS = {
    session.TESTS: report.TESTS_MAX_BYTES,  # streamed (gate 7.5 A5)
    session.DB_HISTORY: cp.JSONL_MAX_BYTES,
    session.ENV_SETUP: 256 * 1024,
}


@dataclass(frozen=True)
class Chosen:
    """The checkpoint a collection publishes: the files, their record and
    the declared checks; `live` when it is the session's own last set."""

    files: dict[str, Any]
    meta: dict[str, Any]
    required: list[dict[str, Any]]
    live: bool


def attempt_out(root: Path, attempt: int) -> Path:
    return root / "attempts" / str(attempt) / "out"


def carried_invocations(root: Path, attempt: int) -> set[str]:
    """The invocation ids of every attempt before `attempt`, qualified."""
    found: set[str] = set()
    for earlier in range(1, attempt):
        found |= cp.invocations_of(attempt_out(root, earlier), earlier)
    return found


def env_data(dirs: ReviewDirs) -> dict[str, Any] | None:
    raw, _ = cp.read_bytes(dirs.env, session.ENV_JSON, cp.MAX_BYTES)
    try:
        data = json.loads(raw) if raw is not None else None
        if data is not None:
            schemas.validate_env(data)
    except (ValueError, RecursionError):
        return None
    return data


def choose_checkpoint(dirs: ReviewDirs) -> Chosen | None:
    """The newest attempt's last coherent set (C8): its live files when
    they are coherent and differ from its current generation, else that
    generation, rechecked here (the watcher is never trusted)."""
    out = dirs.out
    generation = cp.current(out)
    invocations = cp.invocations_of(out) | carried_invocations(dirs.root, dirs.attempt)
    changes = cp.changes_modules(env_data(dirs))
    previous = cp.read_previous(job_triage(dirs), dirs.previous)
    files = cp.read_set(out)
    if (
        files
        and session.NOTES in files
        and not schemas.error_paths("notes", files[session.NOTES])
        and (generation is None or files != generation.files)
    ):
        required = cp.declared(
            generation.required if generation is not None else [],
            files[session.NOTES],
            attempt=dirs.attempt,
            seq=(generation.seq + 1) if generation is not None else 1,
        )
        if not cp.problems(
            files,
            invocations=invocations,
            required=required,
            changes=changes,
            previous=previous,
        ):
            meta = {
                "seq": (generation.seq + 1) if generation is not None else 1,
                "attempt": dirs.attempt,
                "taken_at": cp.now(),
                "kind": schemas.checkpoint_kind(files),
                "files": [n for n in session.CHECKPOINT_FILES if n in files],
                "carried_from": (
                    generation.meta.get("carried_from")
                    if generation is not None
                    else None
                ),
            }
            return Chosen(files, meta, required, live=True)
    if generation is None or cp.problems(
        generation.files,
        invocations=invocations,
        required=generation.required,
        changes=changes,
        previous=previous,
    ):
        return None
    return Chosen(
        generation.files,
        generation.meta,
        generation.required,
        files == generation.files,
    )


def write_collected(
    dirs: ReviewDirs,
    chosen: Chosen,
    *,
    stop: str | None,
    wrap_up: str | None,
    minutes: int,
) -> Frozen:
    """`collected/` (C8): the chosen set, its `checkpoint.json` and
    `required.jsonl`, `a<n>/` records of the newest attempt and of each
    attempt its references name, and `stop.json`. `env-status.json`, the
    environment's, is kept. Committed whole (gate 7.5 A4): built in a
    temporary directory beside it, then renamed into place, so a crash
    never leaves a partial `collected/` (at worst none, and recovery
    collects again from the attempt)."""
    root, collected = dirs.root, dirs.collected
    for stale in root.glob(".collected-*"):
        _remove(stale)
    building = root / f".collected-{secrets.token_hex(6)}"
    building.mkdir(mode=0o700)

    def put(path: Path, text: str) -> None:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())

    status, _ = cp.read_bytes(collected, ENV_STATUS_FILE, cp.MAX_BYTES)
    if status is not None:
        put(building / ENV_STATUS_FILE, status.decode("utf-8", "replace"))
    names = list(chosen.files)
    for name, data in chosen.files.items():
        put(building / name, json.dumps(data, indent=2) + "\n")
    put(building / session.CHECKPOINT_META, json.dumps(chosen.meta, indent=2) + "\n")
    put(
        building / session.REQUIRED,
        "".join(json.dumps(line) + "\n" for line in chosen.required),
    )
    for attempt in sorted({dirs.attempt, *cp.referenced_attempts(chosen.files)}):
        if not 1 <= attempt <= dirs.attempt:
            continue
        target = building / f"a{attempt}"
        target.mkdir(mode=0o700)
        source = attempt_out(root, attempt)
        for name in ATTEMPT_RECORDS:
            skipped = cp.copy_confined(source, name, target / name, RECORD_LIMITS[name])
            if name == session.TESTS and skipped == cp.COPY_OVERSIZED:
                put(target / report.TESTS_OVERSIZED, "")
    data = {"schema_version": 1, "stop": stop, "wrap_up": wrap_up, "minutes": minutes}
    schemas.validate_stop(data)
    put(building / STOP_FILE, json.dumps(data, indent=2) + "\n")
    old = None
    if collected.exists() or collected.is_symlink():
        old = root / f".collected-old-{secrets.token_hex(6)}"
        os.rename(collected, old)
    os.rename(building, collected)
    cp._sync_dir(root)
    if old is not None:
        _remove(old)
    files = {name: collected / name for name in names}
    files[STOP_FILE] = collected / STOP_FILE
    return Frozen(collected, files, {}, ())


def collect_interrupted(dirs: ReviewDirs) -> Frozen | None:
    """D7: publish-only recovery of a live review that cannot resume: the
    newest attempt's last checkpoint, collected with stop `interrupted`.
    None when there is no coherent checkpoint."""
    chosen = choose_checkpoint(dirs)
    if chosen is None:
        return None
    minutes, _ = session_limits(dirs.cfg, job_triage(dirs))
    return write_collected(
        dirs, chosen, stop="interrupted", wrap_up=None, minutes=minutes
    )


def live_checkpoint(cfg: Config, root: Path, review_id: str) -> Chosen | None:
    """Gate 7.5 A3: what a collection would take from a live review
    directory's newest attempt (job.json's), or None."""
    dirs = live_dirs(ReviewDirs(review_id, root, None, cfg))  # type: ignore[arg-type]
    return choose_checkpoint(dirs) if dirs.live else None


def live_dirs(dirs: ReviewDirs) -> ReviewDirs:
    """A review directory's live layout at its newest attempt (job.json's
    `attempt`), or `dirs` unchanged when it is not a live one."""
    try:
        recorded = json.loads(dirs.job.read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError):
        return dirs
    attempt = recorded.get("attempt") if isinstance(recorded, dict) else None
    if not isinstance(attempt, int) or isinstance(attempt, bool) or attempt < 1:
        return dirs
    return dataclasses.replace(
        dirs, live=True, attempt=attempt, replay=recorded.get("replay") is True
    )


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
