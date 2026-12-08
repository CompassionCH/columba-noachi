"""Prepare, run and collect one review container (story 1.4b, ADR 0001).

The controller holds every key. A review gets a fresh working directory with
independent clones of the base and the head, a read-only GitHub token of its
own and a proxy token with a hard budget. The container receives the proxy
token, the proxy URL and the Context7 key through `docker create -e NAME`
(values in the environment, never in argv). The GitHub token is a file in a
directory mounted read-only, renewed during phase A and emptied at the
hand-over (story 3.2 D6). Whatever happens, the container is removed by its
id and every credential revoked.

A resumed review (story 3.2) runs again in the directory of its last
launch: its Agent SDK session resumed, or phase B again from phase A's
frozen files.

Nothing the container writes is trusted: out/ files are opened without
following links, must be regular files under a size limit, are copied into
frozen/ (never mounted) and checked there.

With E2E (story 2.3), one container run has two phases: when the runner says
phase A is done, the hand-over (`handover.py`) freezes phase A's files, and
only then gives the container its clone. After the run, only phase B's files
are collected: the frozen phase A copies are never replaced.
"""

from __future__ import annotations

import base64
import dataclasses
import errno
import fcntl
import hashlib
import json
import logging
import os
import re
import secrets
import shutil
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
from columba import contexts, phases, schemas, session
from columba.config import Config
from columba.controller import handover as handovers
from columba.controller import rules
from columba.controller.delta import PREVIOUS_DIR
from columba.controller.eligibility import PullHead
from columba.controller.github import GitHubError
from columba.controller.handover import DISABLED, E2EStart, Handover, PhaseAFrozen
from columba.controller.jobs import Job
from columba.controller.staging import Staging
from columba.controller.state import State
from columba.schemas import (
    SchemaError,
    previous_findings_problems,
    previous_review_head,
    read_findings_archive,
    validate_e2e_plan,
    validate_findings,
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
    "e2e-browser.md",
    "e2e-tester.md",  # E7: landed by the contracts, written by story 7.7
)
# Cleanup and revocation: tries, with a pause between them.
CLEANUP_ATTEMPTS = 3
CLEANUP_PAUSE_SECONDS = 2
PROXY_TTL_MARGIN_MINUTES = 15
# Story 3.2 D6: an installation token lives an hour; phase A's is renewed
# this often (a failed renewal is tried again a minute later).
GITHUB_RENEW_SECONDS = 40 * 60
GITHUB_RETRY_SECONDS = 60
GITHUB_DIR = "/review/github"  # the token file, read-only to the container
GITHUB_TOKEN_FILE = "token"

SECRET_ENV = (
    "ANTHROPIC_BASE_URL",
    "ANTHROPIC_AUTH_TOKEN",
    "CONTEXT7_API_KEY",
)
LIMITS = {
    "findings.json": 1024 * 1024,
    "run.json": 64 * 1024,
    "progress.jsonl": 2 * 1024 * 1024,
    "e2e-plan.json": 64 * 1024,
    "cases.json": 256 * 1024,
    "phases.jsonl": phases.MAX_EVENTS * (phases.MAX_LINE_BYTES + 1),
}
E1_FILES = ("findings.json", "run.json", "progress.jsonl")
# Frozen at the hand-over. Phase A's progress too: phase B's agent has seen
# the clone, so out/progress.jsonl is never collected after the hand-over.
PHASE_A_FILES = ("findings.json", "e2e-plan.json", "progress.jsonl")
PHASE_B_FILES = ("run.json", "cases.json", "phases.jsonl")
EXIT_INVALID_FINDINGS = 3  # the runner's exit codes: 0 ok, 3 invalid, 4 error
PROGRESS_LINE_MAX = 1024
PROGRESS_MAX_LINES = 10_000

_CONTAINER_ID = re.compile(r"^[0-9a-f]{64}$")
# The runner's progress line that reports its Agent SDK session (story 3.2).
SESSION_STEP = "session"
_SESSION_ID = re.compile(r"[A-Za-z0-9_-]{1,100}")
_MAX_REVIEW_ID = 100
_REVIEW_ID = re.compile(rf"[A-Za-z0-9._-]{{1,{_MAX_REVIEW_ID}}}")

# What the controller may show of an agent's progress step: a fixed label,
# never the agent's own words (they may quote the PR or a secret).
PROGRESS_LABELS = (
    "reading the rules",
    "reading the diff",
    "running linters",
    "reviewing",
    "checking how the areas interact",  # the cross-area pass (story 3.1)
    "asking a second opinion",
    "writing findings",
)
CROSS_AREA_STEP = "cross_area"  # the cross-area pass's step id, shown as above


class LaunchError(RuntimeError):
    """The review cannot start; nothing ran.

    `before_issuance` is True only when the launcher knows that no
    credential of the review was issued yet (no GitHub token minted, no
    proxy token issued): the claim may then end at once (story 1.6, AC7).
    """

    before_issuance: bool = False


# Story 7.7 D5's names for `progress_label` (7.7 defines them beside its
# PROGRESS_LABELS; story 7.5 needs `areas` before 7.7 merges).
REVIEWING = "reviewing "
ANY_AREA = "reviewing an area"
_SHOWN_AREA = re.compile(r"^[A-Za-z0-9_.()-]{1,100}$")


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
    e2e: E2EStart = DISABLED
    previous_head: str | None = None
    # Story 7.3: the companion PRs checked out under `companions/`.
    companion_set: Any = field(default=None, repr=False, compare=False)
    # Story 7.2 (E7): the live session's layout (`attempts/<n>/out/`,
    # `env/`), the attempt's number and whether the head is a replay's.
    live: bool = False
    attempt: int = 1
    replay: bool = False

    @property
    def base(self) -> Path:
        return self.root / "base"

    @property
    def head(self) -> Path:
        return self.root / "head"

    @property
    def out(self) -> Path:
        """The container's /review/out: `attempts/<n>/out/` on the E7 path
        (C2), else `out/`."""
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
    def frozen(self) -> Path:
        return self.root / "frozen"

    @property
    def previous(self) -> Path:
        """The previous review's findings in a delta review (story 3.3 D3),
        read-only to the container."""
        return self.root / "previous"

    @property
    def github(self) -> Path:
        """The agents' GitHub token file's directory (story 3.2 D6)."""
        return self.root / "github"

    # With E2E only (story 2.3 D2).
    @property
    def pr(self) -> Path:
        """The PR merged into its base (story 2.8), read-only to the
        container: what Odoo runs in phase B."""
        return self.root / "pr"

    @property
    def handover(self) -> Path:
        return self.root / "handover"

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
    # Phase A's results were frozen at the hand-over: they stand whatever
    # phase B did (a stop after it still publishes them, story 2.3 D8).
    handed_over: bool = False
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

        state = State(self.db_path)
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
    e2e: E2EStart = DISABLED,
    previous_findings: dict[str, Any] | None = None,
    state: State | None = None,
    replay: bool = False,
    companion_search: Any = None,
    live: bool = False,
) -> ReviewDirs:
    """Lay out a private directory for one launch attempt. With E2E, also
    the read-only tree for phase B, the PR merged into `base_sha` (story
    2.8), and the hand-over directories (D2). A PR that does not merge
    cleanly gets no E2E (`merge_conflict`); its code review still runs.
    `previous_findings`: a delta review's previous findings (story 3.3),
    written to `previous/findings.json`. `replay` (story 6.1): the head is
    a commit of the PR's history, not necessarily its latest.
    `companion_search` (story 7.3, a `companions.Search`): find the PR's
    companions, check them out under `companions/` and pin them in
    `job.json`. `live` (story 7.2, until 7.5 makes it the default): the E7
    layout, `e2e` an `environment.E2EStart`; the previous review's notes
    and E2E report join its findings in `previous/`."""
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
        live=live,
        replay=replay,
    )

    dirs, replay_date = _checkout(dirs, reader_token, remote_url)
    env = _git_env(state_dir)
    if companion_search is not None:
        from columba.controller import companions

        found = companions.find(
            companion_search.gh,
            cfg,
            head,
            companion_search.body,
            replay_date=replay_date,
            roster=companion_search.roster,
            token=reader_token,
        )
        found.checkout(dirs.companions, git_env=env)
        dirs = dataclasses.replace(dirs, companion_set=found)
        if found.depends_on and triage is not None:
            triage = {**triage, "depends_on": list(found.depends_on)}
    dirs.out.mkdir(parents=True)
    dirs.session.mkdir()
    dirs.github.mkdir(mode=0o700)
    if live:
        # D7: the attempt's out/, env/, evidence/, odoo-data/, companions/
        for path in (dirs.env, dirs.evidence, dirs.odoo_data, dirs.companions):
            path.mkdir(mode=0o700, exist_ok=True)
    elif dirs.e2e.runs:
        for path in (dirs.handover, dirs.evidence, dirs.odoo_data):
            path.mkdir(mode=0o700)
    if previous_findings is not None:
        dirs.previous.mkdir(mode=0o700)
        files = {"findings.json": previous_findings}
        if live:
            # D9 (C11): the previous review's notes and E2E report too,
            # from its archive; a file it did not have is left out.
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
    _write_job(dirs, model=model, triage=triage, state=state)
    _grant_reviewer(dirs)
    return dirs


def _checkout(
    dirs: ReviewDirs, reader_token: str, remote_url: str | None
) -> tuple[ReviewDirs, datetime | None]:
    """The base and the head cloned from the mirror, and with E2E the PR
    merged into its base (`pr/`); a PR that does not merge gets no E2E.
    Returns the dirs (their E2E decision updated) and, for a replay, the
    reviewed commit's date."""
    cfg, head = dirs.cfg, dirs.pull
    state_dir = cfg.state_dir.resolve()
    url = remote_url or f"https://github.com/{cfg.github.org}/{head.repo}.git"
    mirror = state_dir / "mirrors" / f"{head.repo}.git"
    env = _git_env(state_dir)
    with _mirror_lock(mirror):
        _fetch(mirror, url, head, env, reader_token)
        _verify(mirror, head, env, replay=dirs.replay)
        _clone(mirror, dirs.base, head.base_sha, env)
        _clone(mirror, dirs.head, head.head_sha, env)
        if dirs.e2e.runs:
            _clone(mirror, dirs.pr, head.base_sha, env)
            if not _merge(dirs.pr, head.head_sha, env):
                log.info(
                    "review %s: the PR does not merge cleanly into %s; no E2E",
                    dirs.review_id,
                    head.base,
                )
                dirs = dataclasses.replace(dirs, e2e=_merge_conflict(dirs.e2e))
        replay_date = _commit_date(mirror, head.head_sha, env) if dirs.replay else None
    return dirs, replay_date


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
    if isinstance(e2e, E2EStart):
        return handovers.merge_conflict(e2e)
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
    phase: str = "A",
    resume_session: str | None = None,
    carried_invocations: tuple[str, ...] = (),
) -> None:
    """`job.json`: what the runner reads (controller-written, mounted
    read-only). A resume adds its session or runs phase B only (3.2). The
    live session's (story 7.5 D1) has no phase and no dataset, but env.json's
    path, the databases, the attempt, its limits and the invocation ids of
    the earlier attempts its carried checkpoint may name."""
    cfg, head, e2e = dirs.cfg, dirs.pull, dirs.e2e
    plugin_dirs = [f"/columba/plugins/{i}" for i in range(len(cfg.review.plugin_dirs))]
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
        "phase": phase,
        "plugin_dirs": plugin_dirs,
    }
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
    if dirs.live:
        del job["phase"]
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
            "carried_invocations": sorted(carried_invocations),
        }
    elif e2e.runs:
        job["e2e"] = True
        job["dataset"] = e2e.dataset
    # pinned once (story 7.3 D2): a rewrite of job.json keeps them
    pinned = (
        dirs.companion_set.to_json(pinned=True)
        if dirs.companion_set is not None
        else job_companions(dirs)
    )
    if pinned is not None:
        job["companions"] = pinned
    if resume_session is not None:
        job["resume_session"] = resume_session
    path = dirs.job
    path.unlink(missing_ok=True)  # a new file: never write through a link
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o644)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(json.dumps(job, indent=2) + "\n")


def session_limits(cfg: Config, triage: dict[str, Any] | None) -> tuple[int, int]:
    """D3, C11: the session's hard deadline and target, in minutes. A delta
    review gets `review.delta_timeout_minutes` and its target, unless the
    review it follows was unfinished (`triage.previous.unfinished`): then
    the full review's."""
    review = cfg.review
    previous = (triage or {}).get("previous")
    if previous_review_head(triage) is not None and not (
        isinstance(previous, dict) and previous.get("unfinished") is True
    ):
        return review.delta_timeout_minutes, review.delta_target_minutes
    return review.timeout_minutes, review.target_minutes


def job_triage(dirs: ReviewDirs) -> dict[str, Any] | None:
    """The triage recorded in `job.json` (controller-written): the hand-over
    reads its company count and hints there (story 5.5 D7)."""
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
    pinned = data.get("companions") if isinstance(data, dict) else None
    if not isinstance(pinned, list) or not all(isinstance(c, dict) for c in pinned):
        return None
    return pinned


# --- resume (story 3.2) -----------------------------------------------------

PHASE_B_ONLY, SESSION = "phase_b", "session"  # resume.PHASE_B, resume.SESSION
# Results of an earlier phase B or of the run's end, removed before phase B
# runs again: only phase A's frozen files stay.
_AFTER_PHASE_A = (*PHASE_B_FILES, "e2e.json", "expected.json", "verdict.json")


@dataclass(frozen=True)
class Resume:
    """How a resumed claim runs (story 3.2 D5): `session` resumes the Agent
    SDK session in the same directory, `phase_b` runs phase B again from
    phase A's frozen files."""

    mode: str  # phase_b | session
    review_dir: Path
    session_id: str | None = None


def resumed_dirs(
    head: PullHead, cfg: Config, review_dir: Path, review_id: str, e2e: E2EStart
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
        review_id, root, head, cfg, e2e, previous_review_head(recorded.get("triage"))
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
    e2e: Any = DISABLED,
    state: State | None = None,
    live: bool = False,
    companion_search: Any = None,
) -> ReviewDirs:
    """Lay out the last launch's directory again for a resumed attempt (D4,
    D5): no new directory and no new clone of the base or the head. What
    the container may have written for phase B (hand-over, evidence, Odoo
    data) starts empty. Phase B again: `out/` empty, only phase A's frozen
    files kept. A session resume keeps `out/` and the session, and drops
    the freeze that did not hold."""
    _check_launchable(head, cfg, e2e)
    if _REVIEW_ID.fullmatch(review_id) is None:
        raise LaunchError("invalid review id")
    dirs = resumed_dirs(head, cfg, resume.review_dir, review_id, e2e)
    if live:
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
    state_dir = cfg.state_dir.resolve()
    url = remote_url or f"https://github.com/{cfg.github.org}/{head.repo}.git"
    mirror = state_dir / "mirrors" / f"{head.repo}.git"
    env = _git_env(state_dir)
    with _mirror_lock(mirror):
        _fetch(mirror, url, head, env, reader_token)
        _verify(mirror, head, env)
        if e2e.runs and not dirs.pr.is_dir():
            _clone(mirror, dirs.pr, head.base_sha, env)
            if not _merge(dirs.pr, head.head_sha, env):
                e2e = handovers.merge_conflict(e2e)
                dirs = dataclasses.replace(dirs, e2e=e2e)
    for path in (dirs.handover, dirs.evidence, dirs.odoo_data):
        _remove(path)
    if e2e.runs:
        for path in (dirs.handover, dirs.evidence, dirs.odoo_data):
            path.mkdir(mode=0o700)
    dirs.github.mkdir(mode=0o700, exist_ok=True)
    dirs.session.mkdir(exist_ok=True)
    if resume.mode == PHASE_B_ONLY:
        _remove(dirs.out)
        dirs.out.mkdir()
        for name in _AFTER_PHASE_A:
            (dirs.frozen / name).unlink(missing_ok=True)
        # the session, if still on disk, runs the browser checks (2.5)
        _write_job(
            dirs,
            model=model,
            triage=triage,
            state=state,
            phase="B",
            resume_session=resume.session_id,
        )
    elif resume.mode == SESSION and resume.session_id is not None:
        _remove(dirs.frozen)
        dirs.out.mkdir(exist_ok=True)
        _write_job(
            dirs,
            model=model,
            triage=triage,
            state=state,
            resume_session=resume.session_id,
        )
    else:
        raise LaunchError("unknown resume")
    _grant_reviewer(dirs)
    return dirs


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
    if resume.mode != SESSION or resume.session_id is None:
        raise LaunchError("a live session resumes its session only")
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
    ):
        _remove(path)
    dirs, replay_date = _checkout(dirs, reader_token, remote_url)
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
        )
        found.checkout(dirs.companions, git_env=_git_env(dirs.cfg.state_dir.resolve()))
        dirs = dataclasses.replace(dirs, companion_set=found)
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


def load_phase_a(dirs: ReviewDirs) -> PhaseAFrozen:
    """Phase A's frozen files as they are (a phase-B resume, D5.1): never
    frozen again from `out/`. frozen/ is the controller's, never mounted."""
    files = {
        name: dirs.frozen / name
        for name in PHASE_A_FILES
        if (dirs.frozen / name).is_file() and not (dirs.frozen / name).is_symlink()
    }
    head_sha = dirs.pull.head_sha
    return PhaseAFrozen(
        files,
        check_findings_file(files.get("findings.json"), head_sha, dirs.previous_head),
        check_plan_file(files.get("e2e-plan.json"), head_sha),
    )


_FROZEN_NAMES = (*PHASE_A_FILES, *PHASE_B_FILES, "e2e.json", "expected.json")


def frozen_result(
    dirs: ReviewDirs,
    *,
    blocked: str = "phase_b_interrupted",
    secrets: tuple[str | None, ...] = (),
) -> RunResult:
    """Publish what is frozen, with no container (D5.1). A run that ended
    already wrote `frozen/e2e.json`: it stands. Otherwise phase B did not
    finish: E2E says `blocked` (or `plan_invalid`), or E2E was off.
    `secrets`: the configured ones the agents had (the Context7 key), for
    the publisher's exact-value credential check; the tokens of earlier
    attempts are revoked."""
    phase_a = load_phase_a(dirs)
    if not (dirs.frozen / "e2e.json").exists():
        recorded = json.loads(dirs.job.read_text(encoding="utf-8"))
        start = DISABLED
        if recorded.get("e2e") is True:
            start = E2EStart(enabled=True, dataset=recorded.get("dataset"))
            blocked = "plan_invalid" if phase_a.plan_problems else blocked
        data = handovers.e2e_json(
            start, blocked=blocked, base_ref=dirs.pull.base, base_sha=dirs.pull.base_sha
        )
        path = dirs.frozen / "e2e.json"
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(json.dumps(data, indent=2) + "\n")
    files = {
        name: dirs.frozen / name
        for name in _FROZEN_NAMES
        if (dirs.frozen / name).is_file() and not (dirs.frozen / name).is_symlink()
    }
    frozen = Frozen(dirs.frozen, files, {}, phase_a.findings_problems)
    outcome, error = (
        ("ok", None)
        if frozen.findings_ok
        else (
            "invalid_findings",
            "findings_invalid",
        )
    )
    return RunResult(
        dirs.review_id,
        outcome,
        error,
        0,
        frozen,
        dirs.session,
        secrets=tuple(secret for secret in secrets if secret),
        handed_over=True,
    )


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


def _verify(
    mirror: Path, head: PullHead, env: Mapping[str, str], *, replay: bool = False
) -> None:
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


def _clone(mirror: Path, dest: Path, sha: str, env: Mapping[str, str]) -> None:
    # --no-hardlinks and no --shared/--reference: an independent object store.
    _git(
        ["clone", "--quiet", "--no-hardlinks", "--no-checkout", str(mirror), str(dest)],
        env=env,
    )
    _refuse_drivers(dest, env)
    _git(["-C", str(dest), "checkout", "--quiet", "--detach", sha], env=env)


MERGE_IDENTITY = ("Columba", "columba@users.noreply.github.com")


def _merge(repo: Path, head_sha: str, env: Mapping[str, str]) -> bool:
    """Story 2.8 D1-D3: merge the PR's head into the checkout of its base,
    with the built-in strategy only. False when it stops with conflicts:
    the merge is aborted and the tree deleted. The merge commit has a fixed
    identity and date (the head's commit date) and stays local."""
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
        unmerged = _git(["-C", str(repo), "ls-files", "--unmerged"], env=env)
        if not unmerged:
            raise  # not a conflict: git itself failed
        _git_ok(["-C", str(repo), "merge", "--abort"], env)
        shutil.rmtree(repo)
        return False
    return True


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
    if dirs.companions.is_dir():
        readable.append(dirs.companions)
    if dirs.live:
        writable += [dirs.evidence, dirs.odoo_data]
        readable += [p for p in (dirs.pr, dirs.env) if p.is_dir()]
    elif dirs.e2e.runs:
        writable += [dirs.evidence, dirs.odoo_data]
        readable += [dirs.pr, dirs.handover]
    for tree in writable:
        _chmod_tree(tree, dir_bits=0o777, file_bits=0o666)
    for tree in readable:
        _chmod_tree(tree, dir_bits=0o755, file_bits=0o644)
    dirs.job.chmod(0o644)


def handover_file_mode() -> int:
    """The hand-over's files: for the container's uid only when the
    controller runs as that uid, else readable by others under the
    review's 0700 root, as the other mounted trees (`_grant_reviewer`)."""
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
    for name in AGENT_FILES:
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
    if dirs.previous.is_dir():  # a delta review (story 3.3 D3)
        mounts.append((dirs.previous, PREVIOUS_DIR, True))
    for i, plugin in enumerate(review.plugin_dirs):
        mounts.append((Path(plugin).resolve(), f"/columba/plugins/{i}", True))
    memory = review.memory
    if dirs.live:
        # D7: the E7 mounts, whatever the E2E decision (a tree that does
        # not exist, the stack missing or no merge, is left out).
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
    elif dirs.e2e.runs:
        memory = dirs.cfg.e2e.memory
        mounts += [
            (dirs.cfg.e2e.stack_dir.resolve(), "/stack", True),
            (dirs.pr, "/review/pr", True),
            (dirs.handover, "/review/handover", True),
            (dirs.evidence, "/review/evidence", False),
            (dirs.odoo_data, "/review/odoo-data", False),
        ]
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
        """Join a network (the hand-over: only now can it reach PostgreSQL)."""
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

    def __init__(self, should_stop: Callable[[], str | None] | None, docker: Any):
        self.should_stop = should_stop
        self.docker = docker
        self._container_id: str | None = None
        self._lock = threading.Lock()
        self._done = threading.Event()
        self._watcher: threading.Thread | None = None
        self._stopped: _Ended | None = None
        self._error: BaseException | None = None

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

    def check(self, *, refresh: bool = True) -> _Ended | None:
        if self.should_stop is None:
            return None
        with self._lock:
            if self._error is not None:
                raise self._error
            if refresh and self._stopped is None:
                try:
                    reason = self.should_stop()
                except BaseException as error:
                    self._error = error
                    raise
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
    there); never an environment variable. During phase A it is renewed
    every GITHUB_RENEW_SECONDS; the hand-over stops that and empties the
    file before it revokes them. Every token minted joins the run's
    secrets and is revoked at the end."""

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
        # revoked again at the hand-over or the end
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
        token every GITHUB_RENEW_SECONDS of the container's run, until the
        hand-over. A failed mint keeps the current token (it lives an hour)
        and is tried again a minute later."""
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

    def end_phase_a(self, revoke: Callable[[str], bool]) -> bool:
        """The hand-over's step 5: no more renewal, the file emptied, then
        every token revoked. True when all are confirmed revoked."""
        self.renewing = False
        self.clear()
        return self.revoke_all(revoke)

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
        half-written token. Its mode follows the hand-over's files."""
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
        try:
            dir_fd = _open_out(self.dirs.out)
        except OSError:
            return False
        try:
            raw, _ = _read_limited(dir_fd, phases.EVENTS_FILE, LIMITS["phases.jsonl"])
        finally:
            os.close(dir_fd)
        if raw is None:
            return False
        events, _ = phases.read_events(raw)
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


def run(
    dirs: ReviewDirs,
    *,
    proxy_token: str,
    github_token: str | None,
    context7_key: str | None,
    on_progress: Callable[[str], None],
    docker: Any = None,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
    poll_seconds: float = 1.0,
    should_stop: Callable[[], str | None] | None = None,
    handover: Handover | None = None,
    db: Any = None,
    on_session: Callable[[str], None] | None = None,
) -> RunResult:
    """Run the review container, remove it, and only then collect what it
    wrote. A container not confirmed gone is a cleanup error: nothing is
    collected while it may still write. The stop callback can run on the
    supervisor thread or the monitor thread. The GitHub token given here
    is written to the mounted file and not renewed."""
    stop = _StopMonitor(should_stop, docker or Docker())
    dirs.github.mkdir(mode=0o700, exist_ok=True)
    github = GitHubAccess(dirs.github)
    if github_token:
        github.add(github_token)
    with stop.active():
        return _run(
            dirs,
            proxy_token=proxy_token,
            github=github,
            context7_key=context7_key,
            on_progress=on_progress,
            clock=clock,
            sleep=sleep,
            poll_seconds=poll_seconds,
            stop=stop,
            handover=handover,
            db=db,
            on_session=on_session,
        )


def _run(
    dirs: ReviewDirs,
    *,
    proxy_token: str,
    github: GitHubAccess,
    context7_key: str | None,
    on_progress: Callable[[str], None],
    stop: _StopMonitor,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
    poll_seconds: float = 1.0,
    handover: Handover | None = None,
    db: Any = None,
    on_session: Callable[[str], None] | None = None,
    skip_progress: bool = False,
    live: _Live | None = None,
) -> RunResult:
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
        # every token of the attempt, renewed ones too (D6)
        issued = (proxy_token, *github.tokens, context7_key)
        if live is not None:  # D6: every generated secret, every attempt
            from columba.controller import environment

            issued += tuple(environment.generated_secrets(dirs.root))
        return RunResult(
            dirs.review_id,
            outcome,
            error,
            code,
            frozen,
            dirs.session,
            cleanup,
            tuple(secret for secret in issued if secret),
            handed_over=handover is not None and handover.frozen is not None,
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
                handover,
                review,
                github=github,
                on_session=on_session,
                skip_progress=skip_progress,
                live=live,
            )
        finally:
            # Story 5.2 D8: phase B ends here, also on failure, kill or
            # timeout: staging closes before anything else.
            if handover is not None:
                handover.end_phase_b()
            if live is not None:
                live.end()
            stop.finish()
        # A Docker wait can return the exit code caused by the monitor's kill.
        ended = stop.check(refresh=False) or ended
    except BaseException as e:
        review.end("failed")
        problems = _cleanup(
            db, docker, dirs.review_id, containers, sleep, handover, live
        )
        if problems:
            _report_unresolved(e, dirs.review_id, problems)
        raise
    review.end(_review_outcome(ended))
    if live is not None:
        live.write_status()
    problems = _cleanup(db, docker, dirs.review_id, containers, sleep, handover, live)
    if problems and problems[0] in ("container_not_removed", "container_state_unknown"):
        return result("error", problems[0], ended.code, cleanup=problems)
    if ended.kind == "create_failed":
        return result("error", "docker_create_failed", cleanup=problems)
    if ended.kind == "start_failed":
        return result("error", "docker_start_failed", cleanup=problems)
    # The container is confirmed gone: nothing writes.
    if live is not None:
        return _live_result(dirs, ended, live, result, problems)
    if handover is not None and handover.frozen is not None:
        # Phase A was frozen at the hand-over: those copies stand, whatever
        # phase B did; a stop or timeout after it only ends phase B.
        frozen = collect_after_handover(dirs, handover.frozen)
        blocked = handovers.outcome_after_run(
            handover,
            ended=ended.kind,
            exit_code=ended.code,
            cases=frozen.files.get("cases.json"),
            run=frozen.files.get("run.json"),
        )
        _write_e2e(dirs, frozen, handover, blocked)
        if db is not None and handover.go:
            handovers.import_events(
                db, dirs.review_id, frozen.files.get("phases.jsonl")
            )
        if frozen.findings_ok:
            return result("ok", None, ended.code, frozen, problems)
        return result(
            "invalid_findings", "findings_invalid", ended.code, frozen, problems
        )
    frozen = collect(dirs)
    _write_e2e(dirs, frozen, handover, _blocked_without_freeze(handover, frozen))
    if ended.kind == "stopped":
        return result("stopped", ended.reason, frozen=frozen, cleanup=problems)
    if ended.kind == "timeout":
        return result("error", "timeout", None, frozen, problems)
    code = ended.code
    # ok needs both the frozen check and a clean exit; the runner's exit
    # code can only make a result worse, never good.
    if frozen.findings_ok and code == 0:
        return result("ok", None, code, frozen, problems)
    if code in (0, EXIT_INVALID_FINDINGS):
        return result("invalid_findings", "findings_invalid", code, frozen, problems)
    if code == UNKNOWN_EXIT:
        return result("error", "runner_exit_unknown", None, frozen, problems)
    return result("error", f"runner_exit_{code}", code, frozen, problems)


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
    if chosen is None:
        if ended.kind == "stopped":
            return result("stopped", ended.reason, cleanup=problems, stop=stop)
        error = "timeout" if ended.kind == "timeout" else "no_checkpoint"
        return result("error", error, code, cleanup=problems, stop=stop)
    frozen = write_collected(
        dirs, chosen, stop=stop, wrap_up=wrap_up, minutes=live.minutes
    )
    return result("ok", None, code, frozen, problems, stop=stop)


def stop_reason(
    ended: _Ended,
    wrap_up: str | None,
    latched: bool,
    final_turn: bool,
    chosen: Chosen | None,
) -> str | None:
    """D6: `stopped` for an operator's stop, `runaway` when the latch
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


class _ReviewPhase:
    """The `review` phase: container start -> phase A done (or its end)."""

    def __init__(self, db: Any, review_id: str):
        self.db, self.review_id, self.row = db, review_id, None

    def start(self) -> None:
        self.row = handovers.start(self.db, self.review_id, "review")

    def end(self, outcome: str) -> None:
        handovers.finish(self.db, self.row, outcome)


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
    handover: Handover | None,
    live: _Live | None = None,
) -> tuple[str, ...]:
    """The `cleanup` phase: remove the container, then drop the clone (or,
    on the E7 path, `Environment.cleanup()`: both databases, the role, the
    filestore and the clones), also when the run failed. Returns what could
    not be confirmed ended."""
    row = handovers.start(db, review_id, "cleanup")
    problem = clone = None
    env_problems: tuple[str, ...] = ()
    ended = False
    try:
        problem = _end(docker, review_id, containers, sleep)
    finally:
        try:
            clone = handover.cleanup() if handover is not None else None
            if live is not None:
                env_problems = live.cleanup()
            ended = True
        finally:
            clean = ended and problem is None and clone is None and not env_problems
            handovers.finish(db, row, "ok" if clean else "failed")
    return tuple(p for p in (problem, clone, *env_problems) if p)


def _blocked_without_freeze(handover: Handover | None, frozen: Frozen) -> str | None:
    """E2E ran but nothing was frozen at a hand-over: the runner asks for one
    only after valid findings and a valid plan (D3)."""
    if handover is None:
        return None
    if handover.blocked is not None:
        return handover.blocked
    return "plan_invalid" if frozen.findings_ok else "findings_invalid"


def _write_e2e(
    dirs: ReviewDirs, frozen: Frozen, handover: Handover | None, blocked: str | None
) -> None:
    """`frozen/e2e.json` (README, "2.3 -> 2.6"), and the inventory when the
    hand-over computed it. On the E7 path the environment's status is
    `collected/env-status.json` (story 7.2); this file says E2E is off
    until 7.6 reads the new one."""
    data = handovers.e2e_json(
        DISABLED if dirs.live else dirs.e2e,
        blocked=blocked,
        not_applicable=handover.not_applicable if handover else None,
        base_ref=dirs.pull.base,
        base_sha=dirs.pull.base_sha,
        wiring=handover.wiring if handover else None,
    )
    path = frozen.dir / "e2e.json"
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(json.dumps(data, indent=2) + "\n")
    frozen.files["e2e.json"] = path
    expected = frozen.dir / "expected.json"
    if handover is not None and expected.is_file():
        frozen.files["expected.json"] = expected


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
    handover: Handover | None = None,
    review: _ReviewPhase | None = None,
    *,
    github: GitHubAccess | None = None,
    on_session: Callable[[str], None] | None = None,
    skip_progress: bool = False,
    live: _Live | None = None,
) -> _Ended:
    """Create, start and watch the container. Cleanup is the caller's: it
    finds a container whose id never came back by its review identity.
    With E2E, the runner's `phase A done` step starts the hand-over, after
    which the run may go on to the whole deadline (phase B). Until then the
    GitHub token is renewed (story 3.2 D6). The session the runner reports
    goes to `on_session` as soon as it is read. `skip_progress`: a resumed
    session's earlier progress lines are not read again."""
    if (ended := stop.check()) is not None:
        return ended
    try:
        containers.ids.append(docker.create(container_args(dirs), env))
    except DockerError:
        return stop.check() or _Ended("create_failed")
    container_id = containers.ids[0]
    stop.track(container_id)
    if (ended := stop.check()) is not None:
        return ended
    try:
        if live is not None:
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
    deadline = started + dirs.cfg.review.timeout_minutes * 60
    if live is not None:  # story 7.5 D3: the session's own deadline
        deadline = started + live.deadline_seconds()
    if handover is not None:
        handover.begin()
    if review is not None:
        review.start()
    while True:
        checked_at = clock()
        if (ended := stop.check()) is not None:
            return ended
        if github is not None:
            github.renew(checked_at)
        if live is not None:
            live.round(checked_at - started)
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
            if step == handovers.PHASE_A_DONE:
                if handover is not None and not handover.requested:
                    if review is not None:
                        review.end("ok")
                    handover.run(container_id)
                    if handover.go:
                        total = handovers.total_minutes(dirs.cfg, dirs.e2e)
                        deadline = started + total * 60
            else:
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
    """Stories 2.1 and 2.2, through their README interfaces."""

    pg: Any  # columba.controller.pg.Postgres
    template_status: Callable[..., Any]  # pg.template_status
    addons_path: Callable[[Config, str], str]  # stack.addons_path
    # stack.pr_in_stack (story 2.7)
    pr_in_stack: Callable[[Config, str], Any] = lambda cfg, repo: ()


def default_e2e_deps(cfg: Config, postgres: Any = None) -> E2EDeps:
    from columba.controller import pg, stack

    postgres = postgres or pg.Postgres(cfg)

    def template_status(state: Any, cfg: Config) -> Any:
        return pg.template_status(state, cfg, pg=postgres)

    return E2EDeps(postgres, template_status, stack.addons_path, stack.pr_in_stack)


def decide_e2e(cfg: Config, state: Any, deps: E2EDeps | None) -> E2EStart:
    """D1, before anything is issued. A template status that cannot be read
    blocks E2E for this review only: the code review still runs."""
    if not cfg.e2e.enabled:
        return DISABLED
    if state is None or deps is None:
        raise LaunchError("E2E is enabled: the launch needs the state")
    try:
        return handovers.decide(cfg, state, deps.template_status)
    except Exception as error:  # noqa: BLE001 - logged by type only
        log.warning("template status unreadable (%s)", type(error).__name__)
        return E2EStart(enabled=True, blocked="template_missing")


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
    live: bool = False,
    companion_search: Any = None,
    final_signals: Any = None,
    **run_kwargs: Any,
) -> RunResult:
    """Prepare, issue this review's credentials, run, and end them all: the
    proxy token and the review's GitHub tokens are revoked on every path.
    A claim uses the scheduler's review id, triage, and grant. With `state`,
    the review's phases are timed and E2E can run (story 2.3). A `resume`
    (story 3.2) runs in the directory of the last launch; `on_review_dir`
    gets the directory each launch lays out, `on_session` the Agent SDK
    session the runner reports. `staging`: the controller's staging proxy,
    when it runs (story 5.2). `replay`: a past commit of the PR (story
    6.1). `live` (story 7.2; the controller's and `review-local`'s path
    since 7.5): the E7 path, its environment prepared before `docker
    create` and cleaned up after; `companion_search` (a `companions.Search`)
    finds and checks out the companion PRs, or fetches them again at their
    pinned SHAs on a resume; `final_signals` (default: the ledger at
    `cfg.db_path`) the proxy's final reserve the supervisor watches."""
    db = state.db if state is not None else None
    try:
        check_agents()
        if (cfg.e2e.enabled or live) and e2e_deps is None and state is not None:
            e2e_deps = default_e2e_deps(cfg)
        if live:
            e2e = decide_live(cfg, state, e2e_deps)
            if resume is not None and resume.mode != SESSION:
                raise LaunchError("a live session resumes its session only")
        else:
            e2e = decide_e2e(cfg, state, e2e_deps)
        if resume is not None and review_id is None:
            raise LaunchError("a resume needs its review id")
    except LaunchError as error:
        error.before_issuance = True
        raise
    if resume is not None and resume.mode == PHASE_B_ONLY and not e2e.runs:
        # D5.1: phase B cannot run now (no usable template): phase A's
        # frozen result is published, nothing is issued
        assert review_id is not None
        try:
            dirs = resumed_dirs(head, cfg, resume.review_dir, review_id, e2e)
            return frozen_result(dirs, secrets=(context7_key,))
        except (LaunchError, OSError, ValueError) as error:
            failed = LaunchError(f"the checkpoint is unusable ({type(error).__name__})")
            failed.before_issuance = True
            raise failed from None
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
                    live=live,
                    companion_search=companion_search,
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
                    live=live,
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
                final_signals
                if final_signals is not None or not live
                else FinalSignals(cfg.db_path)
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
    cfg = dirs.cfg
    sleep = run_kwargs.get("sleep", time.sleep)
    record = None
    if dirs.live:
        from columba.controller import environment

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
    # D6: a phase-B-only resume gets no GitHub token
    phase_b_only = resume is not None and resume.mode == PHASE_B_ONLY

    def revoke(token: str, deferred: _Deferred) -> bool:
        return _until_done(lambda: _github_revocation(app, token), sleep, deferred)

    def revoke_github() -> bool:
        """The hand-over's step 5: phase B gets no GitHub access. The
        renewal stops and the file is emptied first."""
        deferred = _Deferred()
        done = github.end_phase_a(lambda token: revoke(token, deferred))
        if deferred.interrupt is not None:
            raise deferred.interrupt
        return done

    try:
        if stop.check() is None and not phase_b_only:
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
            if dirs.live:  # D7: the session's deadline, today's margin
                minutes = cfg.review.timeout_minutes
            else:
                minutes = handovers.total_minutes(cfg, dirs.e2e)
            ttl = (minutes + PROXY_TTL_MARGIN_MINUTES) * 60
            grant = cfg.review.budget_usd if budget_usd is None else budget_usd
            proxy_attempted = True
            proxy_token = tokens.issue(
                dirs.review_id, budget_usd=float(grant), ttl_seconds=ttl
            )
            if record is not None:
                record(proxy_token)
            handover = None
            if dirs.live:
                from columba.controller import environment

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
            elif dirs.e2e.runs:
                assert e2e_deps is not None
                handover = Handover(
                    review_id=dirs.review_id,
                    cfg=cfg,
                    start=dirs.e2e,
                    pr_repo=dirs.pull.repo,
                    base_sha=dirs.pull.base_sha,
                    head_sha=dirs.pull.head_sha,
                    base_dir=dirs.base,
                    pr_dir=dirs.pr,
                    frozen_dir=dirs.frozen,
                    handover_dir=dirs.handover,
                    pg=e2e_deps.pg,
                    docker=stop.docker,
                    # D5.1: a phase-B resume takes phase A's frozen files as
                    # they are, never out/ again
                    freeze=(
                        (lambda: load_phase_a(dirs))
                        if phase_b_only
                        else (lambda: freeze_phase_a(dirs))
                    ),
                    revoke_github=revoke_github,
                    addons_path=e2e_deps.addons_path,
                    pr_in_stack=e2e_deps.pr_in_stack,
                    git_env=_git_env(cfg.state_dir.resolve()),
                    triage=lambda: job_triage(dirs),
                    db=db,
                    file_mode=handover_file_mode(),
                    stopped=lambda: stop.check(refresh=False) is not None,
                    staging=staging,
                    proxy_token=proxy_token,
                )
            result = _run(
                dirs,
                proxy_token=proxy_token,
                github=github,
                context7_key=context7_key,
                on_progress=on_progress,
                stop=stop,
                handover=handover,
                db=db,
                on_session=on_session,
                skip_progress=resume is not None and resume.mode == SESSION,
                live=live,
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


def collect(dirs: ReviewDirs) -> Frozen:
    """Copy out/ into frozen/ through confined reads, then check the findings
    there, whatever run.json claims."""
    copied = _copy_out(dirs, E1_FILES)
    if copied is None:
        return Frozen(dirs.frozen, {}, {"out": "not a directory"}, ("out/ refused",))
    files, refused = copied
    problems = check_findings_file(
        files.get("findings.json"), dirs.pull.head_sha, dirs.previous_head
    )
    if "findings.json" in refused:
        problems = (f"findings.json refused: {refused['findings.json']}",)
    return Frozen(dirs.frozen, files, refused, problems)


# --- the live session's collection (story 7.5 D8, C8) ------------------------

STOP_FILE = "stop.json"
ENV_STATUS_FILE = "env-status.json"
ATTEMPT_RECORDS = (session.TESTS, session.DB_HISTORY, session.ENV_SETUP)
RECORD_LIMITS = {
    session.TESTS: 64 * 1024 * 1024,  # streamed (gate 7.5 A5)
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


def _env_data(dirs: ReviewDirs) -> dict[str, Any] | None:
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
    changes = cp.changes_modules(_env_data(dirs))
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
            files, invocations=invocations, required=required, changes=changes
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
            cp.copy_confined(source, name, target / name, RECORD_LIMITS[name])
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


def freeze_phase_a(dirs: ReviewDirs) -> PhaseAFrozen:
    """The hand-over's freeze (D5.1): phase A's findings and plan, copied
    through the same confined reads and checked. Never copied again."""
    copied = _copy_out(dirs, PHASE_A_FILES)
    if copied is None:
        return PhaseAFrozen({}, ("out/ refused",), ("out/ refused",))
    files, refused = copied
    findings = check_findings_file(
        files.get("findings.json"), dirs.pull.head_sha, dirs.previous_head
    )
    if "findings.json" in refused:
        findings = (f"findings.json refused: {refused['findings.json']}",)
    plan = _check_plan(files.get("e2e-plan.json"), dirs.pull.head_sha)
    if "e2e-plan.json" in refused:
        plan = (f"e2e-plan.json refused: {refused['e2e-plan.json']}",)
    return PhaseAFrozen(files, findings, plan)


def collect_after_handover(dirs: ReviewDirs, phase_a: PhaseAFrozen) -> Frozen:
    """After a hand-over, only phase B's files (D7): the frozen phase A
    copies are never replaced, and the result points at them."""
    copied = _copy_out(dirs, PHASE_B_FILES)
    files, refused = copied if copied is not None else ({}, {"out": "not a directory"})
    files = {**files, **phase_a.files}
    return Frozen(dirs.frozen, files, refused, phase_a.findings_problems)


def _copy_out(
    dirs: ReviewDirs, names: tuple[str, ...]
) -> tuple[dict[str, Path], dict[str, str]] | None:
    """out/<name> -> frozen/<name> for each name; None if out/ is refused."""
    frozen_dir = dirs.frozen
    frozen_dir.mkdir(mode=0o700, exist_ok=True)
    files: dict[str, Path] = {}
    refused: dict[str, str] = {}
    try:
        out_fd = _open_out(dirs.out)
    except OSError:
        return None
    try:
        for name in names:
            data, reason = _read_limited(out_fd, name, LIMITS[name])
            if data is None:
                if reason != "missing":
                    refused[name] = reason or "unreadable"
                continue
            target = frozen_dir / name
            flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW
            fd = os.open(target, flags, 0o600)
            with os.fdopen(fd, "wb") as f:
                f.write(data)
            files[name] = target
    finally:
        os.close(out_fd)
    return files, refused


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


def check_findings_file(
    path: Path | None, head_sha: str, previous_head: str | None = None
) -> tuple[str, ...]:
    """Check the frozen findings against the reviewed head and mounted archive."""
    if path is None:
        return ("findings.json missing",)
    try:
        data = json.loads(path.read_bytes())
    except (ValueError, RecursionError):  # RecursionError: nesting too deep
        return ("findings.json is not valid JSON",)
    try:
        validate_findings(data)
    except (SchemaError, RecursionError):
        return ("findings.json does not match the schema",)
    if data.get("head_sha") != head_sha:
        return ("findings.json head_sha is not the reviewed head",)
    archive = (
        read_findings_archive(path.parent.parent / "previous" / "findings.json")
        if previous_head is not None
        else None
    )
    return tuple(previous_findings_problems(data, previous_head, archive))


def check_plan_file(path: Path | None, head_sha: str) -> tuple[str, ...]:
    """Why a frozen E2E plan is not valid for `head_sha`; empty if it is."""
    return _check_plan(path, head_sha)


def _check_plan(path: Path | None, head_sha: str) -> tuple[str, ...]:
    if path is None:
        return ("e2e-plan.json missing",)
    try:
        data = json.loads(path.read_bytes())
    except (ValueError, RecursionError):
        return ("e2e-plan.json is not valid JSON",)
    try:
        validate_e2e_plan(data)
    except (SchemaError, RecursionError):
        return ("e2e-plan.json does not match the schema",)
    if data.get("head_sha") != head_sha:
        return ("e2e-plan.json head_sha is not the reviewed head",)
    ids = [c["id"] for c in (*data["tours"], *data["browser"])]
    if len(ids) != len(set(ids)):
        return ("e2e-plan.json case ids are not unique",)
    if contexts.browser_runs(data) > contexts.MAX_BROWSER_RUNS:
        # Story 5.5 D2: checks times contexts, as a seventh check is refused
        return (
            f"e2e-plan.json asks for more than {contexts.MAX_BROWSER_RUNS}"
            " browser runs",
        )
    return ()
