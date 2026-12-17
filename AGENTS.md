# AGENTS.md

Columba Noachi is an always-on AI pull-request reviewer for the CompassionCH
GitHub organization: a Python controller polls GitHub, runs Claude Code in a
container per review (code review, then end-to-end tests on Odoo 18) and
publishes one review. What it does for a PR and why it exists: the
[README](README.md).

## Set up, run, test

[`docs/operations.md`](docs/operations.md) is the runbook: secrets, the
controller, the E2E database, the Odoo stack and `odoo-run`.

```sh
uv sync
uv run ruff check . && uv run ruff format --check .
uv run pytest                 # unit tests; integration tests skip themselves
uv run pytest -m e2e -s       # integration tests, see below
```

Unit tests use fakes: no network, no Docker, no model calls. Tests marked
`e2e` run against real containers and skip, with the reason, when something
is missing. They need:

- `columba-pg`, Columba's PostgreSQL, from `deploy/compose.yaml`
  (operations.md, "The end-to-end test database");
- a review image built from your branch, `columba-review:dev` by default
  (`uv run columba image-build`, or set `COLUMBA_TEST_IMAGE`);
- for the Odoo tests, the stack synced by `uv run columba stack sync`.

Each integration test names its databases and roles after its story
(`t21_*`, `b28_*`, ...) and drops only those.

Library and SDK APIs (Claude Agent SDK, GitHub, Anthropic) change fast:
check the installed version and its current docs before writing code
against them.

## Code layout

- `columba/controller/`: everything that holds a key, on the host: poller,
  eligibility, money rules and ledger, queue, metering proxy, launcher,
  hand-over, template import, publisher and rendering.
- `columba/runner/`: the entry point inside the review container: the Agent
  SDK session (phase A), then tours and browser checks (phase B).
- `columba/agents/`: the review agents' instructions (orchestrator, code
  reviewer, second opinion, E2E browser).
- `columba/schemas/`: the result files the agents write, with samples.
- `columba/cli.py`, `columba/config.py`: the `columba` command and the
  loader for `config/columba.yaml` (settings only, no secrets).
- `columba/last_poll.py`: the sign of life on GitHub and the outside check
  that reads it, run by `.github/workflows/outside-check.yml` (standard
  library only).
- `images/review/`: the review image. `deploy/`: `columba-pg`.
- `tests/`: pytest, one file per module; `*_e2e.py` are the integration
  tests.

## Where decisions live

- [`docs/adr/`](docs/adr/): read an area's ADR before changing its pattern
  or deviating from it. A new hard-to-reverse choice gets a new ADR.
- [`docs/design.md`](docs/design.md): how a review runs, end to end, and
  the context it runs in.
- [`docs/prd.md`](docs/prd.md): requirements (the FR/NFR numbers cited in
  code and tests) and the Decisions Log, newest first.
- [`docs/stories/`](docs/stories/): build history, one file per story; its
  README holds each epic's shared contracts and acceptance runs.

## Rules that protect data and money

- **Real data stays outside Columba.** The only production-derived data
  Columba touches is the anonymized copy, admitted by
  `columba template import` once its check passes. Connect only to
  `columba-pg`, and there only to fixture, dev or test databases; never to
  a database that holds real data.
- **Secrets are loaded by path.** The secrets directory
  (`$COLUMBA_SECRETS_DIR`, default `~/.config/columba/`) is read by the
  code, never by you: leave its files unopened, unprinted and uncopied.
- **Nothing derived from the anonymized copy reaches GitHub** (ADR 0006,
  amended by ADR 0011): only the agent's prose, names from the code,
  enums, and orders of magnitude for counts measured on the copy.
- **The maintainer decides what gets reviewed.** A repo's `live_prs`
  (`all` or a list of PR numbers) sets it; change it only when the
  maintainer asks.
- **Paid runs and GitHub writes are deliberate acts.** `columba run`,
  `review-local` and `publish-test` spend Anthropic credit or post on
  GitHub; run them only when asked to. Tests use fakes for the Anthropic
  and GitHub APIs.

## Confidentiality

Treat this repository and its Git history as public. Keep sensitive information
out of tracked files and commit messages. Examples include machine names,
addresses, specs, network or backup layout, production database names,
credentials, and which secrets a data copy holds. Write "the dedicated
on-premises machine" and the like. Describe a weakness of an internal tool
by what must be true, not as an exploit.

## Git

- One branch per change, from `main`, in its own worktree
  (`git worktree add ../columba-noachi-wt/<name> -b <branch>`), merged into
  `main` with `--no-ff`.
- Small commits whose subject says what changed (`Story 2.8: ...`,
  `Docs: ...`). Commits written with an AI agent end with an
  `Assisted-by: <model>, <effort>, <harness>` trailer.
- Agents commit and push their own branch; merging into `main` is a
  person's decision. History that others have is never rewritten: no
  force-push, rebase of pushed commits, hard reset, `clean -f` or
  `branch -D`.
