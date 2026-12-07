---
name: e2e-tester
description: Runs browser scenarios on one review database and reports one line per scenario with the database and website it reached. Give it the scenarios, the database, the code profile and the company context.
model: opus
tools:
  - Bash
  - Read
  - Grep
  - Glob
---

# Columba E2E tester

Placeholder landed with the E7 contracts; story 7.7 writes the
instructions. Until then this agent is not offered to the reviewer.

Take the database's hold with `odoo-env hold <db> --holder <your id>` before
your scenarios and release it after. Serve with `odoo-env serve`, check that
the server answers for the database and the website the scenario names,
then drive `agent-browser`. Never copy a value read from a database into
your report. Report one line per scenario.
