"""The live review session's shared names (epic E7, ADR 0011).

One place for the enums, file names, paths and controller texts that the
E7 stories share (docs/stories/README.md, "E7", contracts C1 to C12): the
controller (environment, results, render), the runner (bring-up,
`odoo-env`, checkpoints, final turn) and the agents' instructions all use
these names, so no story redefines one. Behaviour lives in the stories;
this module holds no logic beyond formatting a controller text.

Everything here is controller text or an enum: it may reach GitHub.
"""

from __future__ import annotations

import os
import re
from pathlib import Path

RUNNER_EXIT_INVALID = 3

# --- databases (C3) ------------------------------------------------------------

# The two databases of a review, in the order of `e2e.http_ports`. `anon`
# clones the anonymized template; `scratch` starts empty (from template0,
# with pg_trgm and unaccent) and is installed from nothing by `odoo-env`.
ANON, SCRATCH = "anon", "scratch"
DATABASES = (ANON, SCRATCH)
# PostgreSQL name prefixes, each followed by the review's 16 hex
# (sha256 of the review id, as `pg.create_review_db` does today). The
# review's role is named like `anon`'s database.
DB_PREFIXES = {ANON: "cr_", SCRATCH: "cs_"}

# A database's state, in env.json, env-setup.json and `odoo-env status`.
DB_STATES = (
    "ready",  # brought up to the PR's code
    "data_only",  # queryable, never upgraded or served (ahead, or a replay)
    "empty",  # scratch before its first install
    "failed",  # a bring-up step failed (env-setup.json names it)
    "unavailable",  # the anonymized template is missing or too old
)

# Where the copy stands for one changed module (env.json `copy_state`).
COPY_STATES = ("behind", "ahead", "unknown", "not_installed")
# What a copy state rests on.
COPY_STATE_BASES = ("versions", "probe", "pin")

# --- code profiles (C6) --------------------------------------------------------

# The trees Odoo sees, per profile (`stack.addons_path(cfg, profile)`):
#   pr               PR repo /review/pr,   companions their `merged` tree
#   pr-only          PR repo /review/pr,   companions their own `base`
#   companions-only  PR repo /review/base, companions their `merged` tree
#   base             PR repo /review/base, companions their own `base`
PR, PR_ONLY, COMPANIONS_ONLY, BASE = "pr", "pr-only", "companions-only", "base"
PROFILES = (PR, PR_ONLY, COMPANIONS_ONLY, BASE)
DEFAULT_PROFILE = PR

# Companion eligibility (env.json `companions[].eligibility`, story 7.3).
COMPANION_ELIGIBILITY = ("run", "read_only", "not_readable")
# Why a companion is read only or not readable.
COMPANION_REASONS = (
    "outside_roster",  # its author is not on the roster
    "no_push_proof",  # live: no roster member's push proof on its head
    "not_own_commit",  # replay D2: the commit is not one of that PR's own
    "merge_conflict",  # it does not merge into its own base
    "app_not_installed",  # its repository is not in review.read_repos
    "outside_stack",  # never on the addons path (e.g. tools); may run as a script
    "other_branch",  # its base branch is not the stack's branch for that repo
)

# --- container paths and files (C2) ---------------------------------------------

REVIEW = "/review"
ENV_DIR = "/review/env"  # controller-written, read-only in the container
COMPANIONS_DIR = "/review/companions"  # <repo>/{head,base,merged}, read-only
COMPANION_TREES = ("head", "base", "merged")
EVIDENCE_DIR = "/review/evidence"  # logs, scripts, screenshots; never on GitHub
ODOO_DATA_DIR = "/review/odoo-data"  # filestores
OUT_DIR = "/review/out"  # this attempt's result files
PREVIOUS_DIR = "/review/previous"  # a delta review: the previous review's files

ENV_JSON = "env.json"  # C3
DB_ENV = "db.env"  # the generated secrets, 0600 for uid 1000
WRAP_UP = "wrap-up"  # appears in env/ when the final turn is due
# Written by the supervisor in env/ once the ledger has opened the final
# reserve (`final_open_at` set). The runner sends no final-turn call before
# it; without it after FINAL_OPEN_WAIT_SECONDS the runner skips the final
# turn and the last checkpoint stands (C12).
FINAL_OPEN = "final-open"
FINAL_OPEN_WAIT_SECONDS = 120  # four supervisor rounds and margin
# `odoo-env test` leases its HTTP port: an exclusive flock on
# STATE_DIR/ports/<port>.lock, taken before Odoo starts and held until the
# test process exits; a port is free only if no running server uses it and
# its lock can be taken.
PORT_LEASE_DIR = "ports"


def conf_name(database: str, profile: str) -> str:
    """The Odoo config the controller writes in env/ per database and
    profile."""
    if database not in DATABASES or profile not in PROFILES:
        raise ValueError("unknown database or profile")
    return f"odoo-{database}-{profile}.conf"


# Written by the agent, schema-checked, kept as a coherent set (C8).
FINDINGS, NOTES, E2E = "findings.json", "notes.json", "e2e.json"
CHECKPOINT_FILES = (NOTES, FINDINGS, E2E)
# Written only by `odoo-env` and the bring-up (C4, C5).
TESTS = "tests.jsonl"
DB_HISTORY = "db-history.jsonl"
ENV_SETUP = "env-setup.json"
# The runner's checkpoints (C8). Each coherent set is a generation, a
# directory `checkpoint/gen-<seq>/` written whole (notes, findings, e2e,
# required.jsonl, then checkpoint.json last) and validated; then the
# pointer `checkpoint/current`, a symbolic link to `gen-<seq>`, is switched
# in one rename (a new link `current.tmp`, then os.replace). Readers (the
# bring-up's gate, the controller's collection, a resume) go through the
# pointer only (`current_checkpoint`); a generation is never modified.
CHECKPOINT_DIR = "checkpoint"
CHECKPOINT_CURRENT = "current"
CHECKPOINT_META = "checkpoint.json"
REQUIRED = "required.jsonl"  # in each generation; grows, never shrinks
CHECKPOINT_POLL_SECONDS = 10
GENERATION = re.compile(r"^gen-[0-9]{6}$")


def generation_name(seq: int) -> str:
    return f"gen-{seq:06d}"


def current_checkpoint(out: Path) -> Path | None:
    """The generation `out/checkpoint/current` points to, or None when
    there is none or the pointer is not a link to a generation directory
    of the same `checkpoint/` (never followed anywhere else)."""
    root = out / CHECKPOINT_DIR
    try:
        target = os.readlink(root / CHECKPOINT_CURRENT)
    except OSError:
        return None
    if not GENERATION.fullmatch(target):
        return None
    path = root / target
    return path if path.is_dir() and not path.is_symlink() else None


# Every file the controller collects from an attempt's out/ (story 7.5).
OUT_FILES = (
    FINDINGS,
    NOTES,
    E2E,
    TESTS,
    DB_HISTORY,
    ENV_SETUP,
    "run.json",
    "progress.jsonl",
    "phases.jsonl",
)
# What launcher.prepare() writes in /review/previous/ for a delta (C11), or a
# full review after a rewritten history (story 8.7).
PREVIOUS_FILES = (FINDINGS, NOTES, E2E)
# The team's answers to earlier findings, beside them (story 8.7). Read after
# the static checkpoint, so it is named apart from PREVIOUS_FILES.
ANSWERS = "answers.json"

# --- ids (C7) -----------------------------------------------------------------

CASE_ID = re.compile(r"^E[0-9]{1,3}$")  # a case of e2e.json
REQUIRED_CHECK_ID = re.compile(r"^R[0-9]{1,3}$")  # declared in notes.json
INVOCATION_ID = re.compile(r"^T[0-9]{1,4}$")  # one `odoo-env test` run
# A case's test_refs entry: an invocation of this attempt (`T3`) or a
# carried one qualified by its attempt (`a1:T3`), optionally narrowed to
# one class or method (`T3/TestCheckout` or `T3/TestCheckout.test_pay`).
TEST_REF = re.compile(
    r"^(?:a(?P<attempt>[0-9]{1,2}):)?(?P<invocation>T[0-9]{1,4})"
    r"(?:/(?P<cls>[A-Za-z_][A-Za-z0-9_]{0,120})"
    r"(?:\.(?P<method>[A-Za-z_][A-Za-z0-9_]{0,120}))?)?$"
)
MODULE = re.compile(r"^[a-z0-9_]{1,100}$")

# A test failure's identifier for the base comparison (C9): the exception
# class, then the first line of its message with addresses, UUIDs, hex ids
# and numbers replaced, so the same failure on base and PR compares equal
# and a different assertion does not. `odoo-env test` writes it on each
# `fail` or `error` method record (`failure`).
_ADDRESS = re.compile(r"0x[0-9a-fA-F]+")
_UUID = re.compile(r"[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}")
_HEX = re.compile(r"\b[0-9a-fA-F]{12,}\b")
_NUMBER = re.compile(r"\d+(?:\.\d+)?")
FAILURE_MAX = 300
# A tour that never became ready (story 8.6 D2). Odoo reports it as a failed
# assertion or as a timeout of the same probe, at random. Its name stays
# exact in the identifier: `checkout_v1` is not `checkout_v2`.
_DEAD_TOUR = re.compile(
    r"AssertionError: False is not true : The ready"
    r" \"(?P<falsy>odoo\.isTourReady\('[^']+'\))\" code was always falsy$"
    r"|TimeoutError: Runtime\.evaluate\(\{'expression':"
    r" \"try \{ (?P<timeout>odoo\.isTourReady\('[^']+'\)) \} catch \{\}\""
)


def _dead_tour_probe(failure: str) -> str | None:
    match = _DEAD_TOUR.match(failure)
    return None if match is None else match["falsy"] or match["timeout"]


def dead_tour(failure: str) -> str | None:
    """The tour a failure identifier says never became ready, or None."""
    probe = _dead_tour_probe(failure)
    return None if probe is None else probe.split("'")[1]


def failure_id(exception: str, message: str) -> str:
    """`<ExceptionClass>: <first line, normalized>`, at most FAILURE_MAX."""
    first = (message.strip().splitlines() or [""])[0]
    probe = _dead_tour_probe(f"{exception.strip()}: {first}")
    if probe is not None:
        first = first.replace(probe, "\0")
    for pattern, token in (
        (_ADDRESS, "<addr>"),
        (_UUID, "<uuid>"),
        (_HEX, "<hex>"),
        (_NUMBER, "<n>"),
    ):
        first = pattern.sub(token, first)
    if probe is not None:
        first = first.replace("\0", probe)
    text = f"{exception.strip()}: {' '.join(first.split())}"
    return text[:FAILURE_MAX]


# --- results (C7) ---------------------------------------------------------------

CASE_KINDS = ("test", "browser", "shell", "script", "upgrade", "deploy_order")
CASE_OUTCOMES = ("pass", "fail", "blocked")
CAUSED_BY_PR = ("yes", "no", "unknown")
CASE_ISSUES = (
    "crash",
    "wrong_result",
    "stuck",
    "layout",
    "console_error",
    "access",
    "slow",
    "other",
)
REQUIRED_CHECK_KINDS = ("test", "browser", "shell", "upgrade", "deploy_order")
VERIFIED_STATES = ("reproduced", "read", "not_reproduced")
VERIFIED_HOW = ("test", "script", "shell", "browser", "upgrade", "deploy_order")
INVESTIGATION_PROGRESS = ("done", "partial", "started")
# Kinds of checkpoint that may be published (C8).
CHECKPOINT_KINDS = ("notes", "static", "full")

# --- stops (C9) -----------------------------------------------------------------

# Why a review is unfinished, in the controller's words. `time_limit`
# takes the review's deadline in minutes.
STOP_TEXTS = {
    "time_limit": "The review reached its {minutes}-minute limit.",
    "budget": (
        "The review used its budget and wrote what it had found in a final turn."
    ),
    "funds": "The month's review budget limited this review.",
    "runaway": "The review reached its spending limit.",
    "interrupted": "Columba was interrupted and could not resume this review.",
    "session_failed": "The review session stopped unexpectedly.",
    # The controller's own stop of a running review: its PR closed, a newer
    # head superseded it, the controller shut down, or the review's money
    # latch fired. Written to stop.json and read back, but never published:
    # the first three publish nothing, and the latch's result publishes as
    # `funds` or `runaway`. There is no operator stop.
    "stopped": "Columba stopped the review before it finished.",
}
STOP_REASONS = tuple(STOP_TEXTS)
UNFINISHED_HEADING = "Unfinished review"


def stop_text(reason: str, minutes: int) -> str:
    """The controller's sentence for a stop reason; `minutes` is the
    review's hard deadline (review.timeout_minutes, or
    review.delta_timeout_minutes for a delta)."""
    return STOP_TEXTS[reason].format(minutes=minutes)


# --- E2E reasons (C9) -----------------------------------------------------------

# New reasons that keep a verdict back (render.E2E_REASONS gains them in
# story 7.6; `plan_invalid`, `handover_failed`, `phase_b_*` and E2E's
# `findings_invalid` go in story 7.8). Lower-case clauses, as render's.
E2E_REASON_TEXTS = {
    "env_failed": "no test database could be brought up to the PR's code",
    "stack_failed": (
        "the scratch database could not be installed: a module this pull"
        " request does not change failed to install (a stack problem, not"
        " this pull request's)"
    ),
    "required_check_missing": "a required check has no result",
    "required_check_unresolved": (
        "a required check did not give a clear result (blocked, interrupted,"
        " or failed with an unknown cause)"
    ),
    # Story 8.6 D3: in place of the two above when the records show it.
    "required_check_environment": (
        "a required check could not run because of Columba's test"
        " environment, not because of this PR"
    ),
}
E2E_REASONS = tuple(E2E_REASON_TEXTS)

# --- progress labels and the final turn (C10) -------------------------------------

# The agent reports progress steps; the controller keeps only these, and
# `controller/steps.py` words them on the check. The step `reviewing <area>`
# keeps the area's name when it is one of the job's triage areas, else it is
# "reviewing an area".
PROGRESS_LABELS = (
    "preparing the databases",
    "reading the rules",
    "reading the diff",
    "reviewing an area",
    "checking how the areas interact",
    "upgrading the test databases",
    "running the modules' tests",
    "browser checks",
    "reproducing a finding",
    "trying a deployment order",
    "asking a second opinion",
    "writing findings",
)

# The message that opens the final turn (story 7.5).
FINAL_TURN_MESSAGE = (
    "Stop testing now. Bring `findings.json`, `notes.json` and `e2e.json` up"
    " to date with everything you found; put what you did not finish in"
    " `notes.json`'s `left` and in `not_tested`."
)
MAX_CORRECTIONS = 2  # schema corrections inside the final turn's window

# The body fields the proxy copies from a final-turn /v1/messages call into
# its /v1/messages/count_tokens request (C12): the input fields of the
# installed anthropic SDK's MessageCountTokensParams (2.10.0) that change
# the count. Everything else (max_tokens, stream, metadata, temperature,
# ...) is left out, since the endpoint refuses it.
COUNT_TOKENS_FIELDS = (
    "model",
    "system",
    "messages",
    "tools",
    "tool_choice",
    "thinking",
    "output_config",
)

# Claude Code's Bash tool timeouts for the session (C4): the default covers
# the longest odoo-env command run in the foreground, an install from
# nothing (15 min) with the fixture step (3 min) after a busy wait (10 min),
# 28 minutes, rounded up to 30; the maximum leaves 10 more for a test run
# with -i. Set by the runner in the session's environment.
BASH_TIMEOUT_ENV = {
    "BASH_DEFAULT_TIMEOUT_MS": "1800000",
    "BASH_MAX_TIMEOUT_MS": "2400000",
}
