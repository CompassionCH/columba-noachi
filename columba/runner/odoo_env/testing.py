"""`odoo-env test`: execution and records (story 7.4b). The contract is in
`columba.runner.odoo_env`; story 7.4b replaces this body, using only the
`Runtime` it is given."""

from __future__ import annotations

import argparse

from columba.runner.odoo_env import Runtime


def run(args: argparse.Namespace, runtime: Runtime) -> int:
    """Run `odoo-env test`; write tests.jsonl and one db-history record;
    return an exit code."""
    raise NotImplementedError
