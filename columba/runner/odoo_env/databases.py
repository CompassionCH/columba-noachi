"""`odoo-env`'s databases and servers: every command but `test` (story
7.4a). The contract (commands, arguments, exit codes, `Runtime`) is in
`columba.runner.odoo_env`; story 7.4a replaces these two bodies."""

from __future__ import annotations

import argparse

from columba.runner.odoo_env import Runtime


def load_runtime() -> Runtime:
    """Read env/env.json (schema-checked) and db.env; the Runtime every
    command uses."""
    raise NotImplementedError


def run(args: argparse.Namespace, runtime: Runtime) -> int:
    """Run `args.command` (any but `test`); return an exit code."""
    raise NotImplementedError
