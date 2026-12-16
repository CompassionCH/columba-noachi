"""`odoo-env`: the review agent's only way to run Odoo (E7, ADR 0011).

This module is the contract (docs/stories/README.md "E7", C4): the command
list, their arguments, the exit codes, the errors that map to them, and the
`Runtime` that story 7.4a implements and story 7.4b's `test` command uses.
The module split is fixed here so the two builders never edit one file:

- `databases.py` (story 7.4a): every command but `test`, the `Runtime`
  (`load_runtime`), locks, holds, servers, isolation, the fixture step and
  `db-history.jsonl`;
- `testing.py` (story 7.4b): the `test` command and `tests.jsonl`;
- this file and `__main__.py`: parsing and dispatch, owned by the
  contracts. A builder who needs a change here asks the conductor.

`/usr/local/bin/odoo-env` runs `python -m columba.runner.odoo_env`.
"""

from __future__ import annotations

import argparse
import importlib
import json
import os
import re
import sys
from collections.abc import Sequence
from contextlib import AbstractContextManager
from pathlib import Path
from typing import Any, Protocol

from columba import session
from columba.contexts import LIVE_CONTEXTS

ENV_PATH = Path(session.ENV_DIR) / session.ENV_JSON
DB_ENV_PATH = Path(session.ENV_DIR) / session.DB_ENV
OUT = Path(session.OUT_DIR)
EVIDENCE = Path(session.EVIDENCE_DIR)
# Odoo logs: /review/evidence/odoo/<n>-<command>.log, printed by each command.
LOG_DIR = EVIDENCE / "odoo"
# odoo-env's own state (locks, holds, server pids), shared by every
# process in the container (the bring-up thread and each command).
STATE_DIR = Path(session.ODOO_DATA_DIR) / ".odoo-env"
ODOO_PYTHON = "/opt/odoo/bin/python"
ODOO_BIN = "/stack/odoo/odoo-bin"
# How long a command waits for a held database or a free server slot
# before it exits EXIT_BUSY.
BUSY_WAIT_SECONDS = 600
# The languages every install on scratch loads (spike 7.0: some modules'
# non-demo data needs them; en_US must stay active).
LANGUAGES = ("en_US", "de_DE", "fr_CH", "it_IT", "pl_PL")
# Installed first on scratch, then the fixtures' modules with the rest.
FIRST_MODULE = "l10n_ch"
FIXTURE_MODULES = (
    "my_compassion",
    "my_compassion_payment_payu_gpo",
    "theme_compassion_2025",
)
# What the fixture script makes (db-history.jsonl `fixtures`).
FIXTURES = (
    "pl_company",
    "websites",
    "languages",
    "payu_provider",
    "funds",
    "child",
    "currencies",
    "titles",
    "sale_taxes",
    "departed_child",
)

# --- exit codes ---------------------------------------------------------------

EXIT_OK = 0
EXIT_FAILED = 1  # the Odoo step failed, or a test failed or errored
EXIT_USAGE = 2  # bad arguments (argparse's own code), or -u of an absent module
EXIT_BUSY = 3  # the database is held, or no server slot, after the wait
EXIT_TIMEOUT = 4  # the step ran past its timeout and was stopped
EXIT_NOT_READY = 5  # the database's state does not allow it (data_only, ...)
EXIT_REFUSED = 6  # a rule forbids it (anon reset, read-only companion script)
EXIT_STACK_FAILED = 7  # an install failed in a module no PR changes
EXIT_GATED = 8  # the PR's or a companion's code before the static checkpoint
EXIT_NOT_BUILT = 69  # the command's story is not merged yet
EXIT_INTERNAL = 70

EXIT_CODES = {
    "ok": EXIT_OK,
    "failed": EXIT_FAILED,
    "usage": EXIT_USAGE,
    "busy": EXIT_BUSY,
    "timeout": EXIT_TIMEOUT,
    "not_ready": EXIT_NOT_READY,
    "refused": EXIT_REFUSED,
    "stack_failed": EXIT_STACK_FAILED,
    "gated": EXIT_GATED,
    "not_built": EXIT_NOT_BUILT,
    "internal": EXIT_INTERNAL,
}


class OdooEnvError(Exception):
    """A command refused or failed; the message is printed for the agent
    (no secret in it) and `code` is the exit code."""

    code = EXIT_FAILED


class UsageError(OdooEnvError):
    code = EXIT_USAGE


class Busy(OdooEnvError):
    code = EXIT_BUSY


class StepTimeout(OdooEnvError):
    code = EXIT_TIMEOUT


class NotReady(OdooEnvError):
    code = EXIT_NOT_READY


class Refused(OdooEnvError):
    code = EXIT_REFUSED


class StackFailed(OdooEnvError):
    code = EXIT_STACK_FAILED


class GateClosed(OdooEnvError):
    code = EXIT_GATED


# --- commands -----------------------------------------------------------------

# command -> the module (in this package) whose `run(args, runtime)` runs it.
OWNER = {
    "status": "databases",
    "wait": "databases",
    "run": "databases",
    "shell": "databases",
    "upgrade": "databases",
    "test": "testing",
    "serve": "databases",
    "stop": "databases",
    "psql": "databases",
    "isolate": "databases",
    "login": "databases",
    "fresh": "databases",
    "fixtures": "databases",
    "rehearse": "databases",
    "order": "databases",
    "hold": "databases",
    "release": "databases",
}
COMMANDS = tuple(OWNER)
# Commands that change a database: each appends a db-history.jsonl line.
CHANGING = ("run", "shell", "upgrade", "test", "isolate", "login")
CHANGING += ("fresh", "fixtures", "rehearse", "order")
# Commands that wait for a hold held by another holder (as `serve` with
# another profile and the eviction of a held database's server do). A
# command given the hold's own holder id passes through its hold.
WAIT_FOR_HOLD = ("upgrade", "test", "fresh", "order", "rehearse")
# Commands that run on scratch only.
SCRATCH_ONLY = ("fresh", "fixtures", "rehearse", "order")
# Holds (C4): `hold <db> --holder <id>` records the id the agent passes
# (or $ODOO_ENV_HOLDER, which the runner sets to the session id). A hold
# lasts until `release <db> --holder <id>` or the session's end (the runner
# clears STATE_DIR's holds then); it does not depend on any process. The
# holder's own commands (same id) are never blocked by its hold.
HOLDER_ENV = "ODOO_ENV_HOLDER"
HOLDER = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")
# The static gate (ADR 0011): until static_gate_open(), commands that would
# run the PR's or a companion's code exit EXIT_GATED. Reading (`status`,
# `wait`, `psql`, `stop`, `hold`, `release`) and work at `--code base` stay
# open. `order` and `rehearse` always run PR or companion code.
GATED_ALWAYS = ("order", "rehearse")
GATED_UNLESS_BASE = ("run", "shell", "upgrade", "test", "serve", "fresh")
# `psql` on anon is read-only and never waits for the bring-up or the gate.
PSQL_OPTIONS = {session.ANON: "-c default_transaction_read_only=on"}
# Commands whose arguments after the first `--` go to the program as they
# are (main() splits argv there before parsing).
PASS_THROUGH = {"run": "odoo_args", "psql": "psql_args"}


def _modules(text: str) -> list[str]:
    names = [name.strip() for name in text.split(",") if name.strip()]
    for name in names:
        if not session.MODULE.fullmatch(name):
            raise argparse.ArgumentTypeError("not a module name")
    return names


def _seconds(text: str) -> int:
    try:
        seconds = int(text)
    except ValueError:
        seconds = 0
    if seconds < 1:
        raise argparse.ArgumentTypeError("a whole number of seconds, at least 1")
    return seconds


def build_parser() -> argparse.ArgumentParser:
    """Every command and argument (C4). Databases are `anon` and `scratch`,
    profiles `--code pr` (default), `pr-only`, `companions-only`, `base`."""
    parser = argparse.ArgumentParser(
        prog="odoo-env", description="Run Odoo on this review's databases."
    )
    sub = parser.add_subparsers(dest="command", required=True)

    def command(name: str, help_text: str) -> argparse.ArgumentParser:
        return sub.add_parser(name, help=help_text, description=help_text)

    def database(p: argparse.ArgumentParser, *, optional: bool = False) -> None:
        if optional:
            p.add_argument("database", nargs="?", choices=session.DATABASES)
        else:
            p.add_argument("database", choices=session.DATABASES)

    def scratch(p: argparse.ArgumentParser) -> None:
        p.add_argument("database", choices=(session.SCRATCH,))

    def code(p: argparse.ArgumentParser) -> None:
        p.add_argument(
            "--code", choices=session.PROFILES, default=session.DEFAULT_PROFILE
        )

    def modules(p: argparse.ArgumentParser) -> None:
        p.add_argument("-u", dest="update", type=_modules, default=[])
        p.add_argument("-i", dest="install", type=_modules, default=[])

    def holder(p: argparse.ArgumentParser) -> None:
        p.add_argument("--holder", type=_holder, default=None)

    command("status", "Databases, states, bring-up, servers, profiles, holds.")
    p = command(
        "wait",
        "Block until a database's bring-up has ended; with --timeout, at most"
        " that many seconds, then exit 4 if it is still running.",
    )
    database(p, optional=True)
    p.add_argument("--timeout", type=_seconds, default=None)
    p = command("run", "odoo-bin with these arguments (after --).")
    database(p)
    code(p)
    p.set_defaults(odoo_args=[])
    p = command("shell", "odoo-bin shell --no-http; a script on stdin or by path.")
    database(p)
    code(p)
    p.add_argument("script", nargs="?", type=Path)
    p = command("upgrade", "Upgrade (-u) or install (-i), then isolate.")
    database(p)
    code(p)
    modules(p)
    p = command("test", "Run tests (--test-enable --stop-after-init), records.")
    database(p)
    code(p)
    p.add_argument("--tags", required=True)
    modules(p)
    p = command("serve", "Serve a database on its port; prints the URL.")
    database(p)
    code(p)
    p = command("stop", "Stop a database's server.")
    database(p)
    p = command("psql", "psql as the review's role (after --).")
    database(p)
    p.set_defaults(psql_args=[])
    p = command("isolate", "Crons, jobs, providers, Connect and URLs isolated.")
    database(p)
    p = command("login", "Set up a company-context user; prints how to log in.")
    database(p)
    p.add_argument("context", choices=LIVE_CONTEXTS)
    p = command("fresh", "Reset scratch and install modules from nothing.")
    scratch(p)
    p.add_argument("-i", dest="install", type=_modules, required=True)
    code(p)
    demo = p.add_mutually_exclusive_group()
    demo.add_argument("--demo", dest="demo", action="store_true", default=False)
    demo.add_argument("--no-demo", dest="demo", action="store_false")
    p = command("fixtures", "The fixture step on scratch.")
    scratch(p)
    p = command("rehearse", "The migration rehearsal on scratch.")
    p.add_argument("--from", dest="start", choices=(session.BASE,), default="base")
    p = command("order", "One deploy order on a clean scratch.")
    scratch(p)
    p.add_argument("--first", choices=("pr", "companions"), required=True)
    p = command("hold", "Hold a database for a series of scenarios.")
    database(p)
    p = command("release", "Release a database's hold.")
    database(p)
    for name in (*WAIT_FOR_HOLD, "serve", "hold", "release"):
        holder(sub.choices[name])
    return parser


def _holder(text: str) -> str:
    if not HOLDER.fullmatch(text):
        raise argparse.ArgumentTypeError("a holder id is 1 to 64 of A-Z a-z 0-9 _ . -")
    return text


def holder_of(args: argparse.Namespace) -> str | None:
    """The holder id a command acts for: --holder, else $ODOO_ENV_HOLDER."""
    given = getattr(args, "holder", None) or os.environ.get(HOLDER_ENV)
    return given if given and HOLDER.fullmatch(given) else None


def gated(args: argparse.Namespace) -> bool:
    """Whether the command would run the PR's or a companion's code."""
    if args.command in GATED_ALWAYS:
        return True
    return (
        args.command in GATED_UNLESS_BASE
        and getattr(args, "code", session.BASE) != session.BASE
    )


def parse(argv: Sequence[str]) -> argparse.Namespace:
    """Parse argv, giving `run` and `psql` everything after the first `--`
    untouched (`odoo-env run anon --code base -- -u m`)."""
    argv = list(argv)
    rest: list[str] = []
    if "--" in argv:
        cut = argv.index("--")
        argv, rest = argv[:cut], argv[cut + 1 :]
    args = build_parser().parse_args(argv)
    if rest:
        if args.command not in PASS_THROUGH:
            build_parser().error(f"{args.command} takes no arguments after --")
        setattr(args, PASS_THROUGH[args.command], rest)
    return args


# --- the runtime 7.4a provides and 7.4b uses -------------------------------------


class Runtime(Protocol):
    """What `databases.load_runtime()` (story 7.4a) gives every command.
    Story 7.4b's `testing.run` uses only this, so it is tested with a fake."""

    env: dict[str, Any]  # env.json, schema-checked

    def odoo_argv(self, database: str, profile: str, args: Sequence[str]) -> list[str]:
        """[ODOO_PYTHON, ODOO_BIN, -c <conf of database and profile>,
        --max-cron-threads=0, *args]."""
        ...

    def odoo_environ(self) -> dict[str, str]:
        """The process environment without the review's secrets."""
        ...

    def log_path(self, command: str) -> Path:
        """A new /review/evidence/odoo/<n>-<command>.log (printed)."""
        ...

    def require(self, database: str, purpose: str) -> None:
        """Raise NotReady unless the database's state allows `purpose`:
        `read` (psql; never waits), `query` (shell or run without -u/-i),
        `serve` (also `test` without -u/-i: the code must match the
        database, so a data_only anon is refused), `change`. For `query`,
        `serve` and `change`, wait for a bring-up step running on it (not
        for one recorded `waiting_static`)."""
        ...

    def changing(
        self, database: str, profile: str, holder: str | None
    ) -> AbstractContextManager[None]:
        """Take the database's lock for a change (waits for a hold of
        another holder up to BUSY_WAIT_SECONDS, else Busy); stop its server
        while inside and restart it after if it ran (same profile)."""
        ...

    def using(self, database: str) -> AbstractContextManager[None]:
        """Take the database's lock shared, so no change (`fresh`, an
        upgrade, `rehearse`, `order`) runs under a command that only reads
        or runs the code (`test` without -u/-i); waits up to
        BUSY_WAIT_SECONDS for a change to end, else Busy."""
        ...

    def lease_port(self) -> AbstractContextManager[int]:
        """Lease the spare port of env.json's `ports` (the third) for
        `odoo-env test`'s own HTTP server: its lock
        (STATE_DIR/session.PORT_LEASE_DIR/<port>.lock, exclusive flock) is
        held until the block exits (the test process ended), so test runs
        go one at a time. Waits up to BUSY_WAIT_SECONDS, else Busy."""
        ...

    def partition(
        self,
        database: str,
        profile: str,
        update: Sequence[str],
        install: Sequence[str],
    ) -> tuple[list[str], list[str]]:
        """(-i list, -u list) for an explicit request, from env.json's
        changed_modules and the database's installed modules; an explicit
        -u of a module that is not installed raises UsageError naming it."""
        ...

    def isolate(self, database: str, profile: str) -> None:
        """`odoo-env isolate` (crons, jobs, providers, Connect, URLs)."""
        ...

    def shas(self, profile: str) -> dict[str, str]:
        """The SHA of each repo's tree the profile names."""
        ...

    def history(self, record: dict[str, Any]) -> None:
        """Append one db-history.jsonl record (schema db-history)."""
        ...


def static_gate_open(out: Path = OUT) -> bool:
    """True once the checkpoint watcher has taken a checkpoint holding
    findings.json (the current generation's checkpoint.json says `static`
    or `full`): before, no step runs the PR's code (C8)."""
    current = session.current_checkpoint(out)
    if current is None:
        return False
    try:
        kind = json.loads((current / session.CHECKPOINT_META).read_bytes()).get("kind")
    except (OSError, ValueError, AttributeError):
        return False
    return kind in ("static", "full")


def main(argv: Sequence[str] | None = None) -> int:
    args = parse(sys.argv[1:] if argv is None else argv)
    if gated(args) and not static_gate_open():
        print(
            f"odoo-env {args.command}: no database runs the pull request's or a"
            " companion's code before your static checkpoint (write"
            " findings.json first); --code base is open",
            file=sys.stderr,
        )
        return EXIT_GATED
    owner = importlib.import_module(f"{__name__}.{OWNER[args.command]}")
    try:
        databases = importlib.import_module(f"{__name__}.databases")
        runtime = databases.load_runtime()
        return int(owner.run(args, runtime))
    except NotImplementedError:
        story = "7.4b" if OWNER[args.command] == "testing" else "7.4a"
        print(
            f"odoo-env {args.command}: not built yet (story {story})", file=sys.stderr
        )
        return EXIT_NOT_BUILT
    except OdooEnvError as e:
        print(f"odoo-env {args.command}: {e}", file=sys.stderr)
        return e.code
    except Exception as e:  # a bug, not a failed Odoo step
        print(
            f"odoo-env {args.command}: internal error ({type(e).__name__})",
            file=sys.stderr,
        )
        return EXIT_INTERNAL
