# Databases and `odoo-env`

The orchestrator reads this before its first `odoo-env` command other than
`status` or `wait`.

## The two databases

`anon` is a clone of the anonymized copy of production, the main database.
`scratch` starts empty; every install there goes through `odoo-env`
(`l10n_ch` first, then the modules with the fixtures).

A database's `state` is one of:

- `ready`: brought up to the pull request's code;
- `data_only`: queryable, never upgraded or served (a changed module is
  `ahead`, or this is a replay);
- `empty`;
- `failed`: `odoo-env status` names the step that failed;
- `unavailable`.

Each changed module has a `copy_state`:

- `behind`: the copy is older, so its upgrade is production's path;
- `ahead`: the copy already holds a later version, so a pass on `anon` says
  nothing about the upgrade path;
- `unknown`: say so in your results;
- `not_installed`.

## The bring-up

The bring-up runs from minute 0 (progress step "preparing the databases"):
the catch-up of `anon` at `--code base`, then, after your static checkpoint,
the pull request's upgrade ("upgrading the test databases"). When `anon`
cannot carry the upgrade path (a replay, `ahead`, a failed base step,
`unavailable`), `scratch` carries it. `odoo-env wait <db>` blocks until a
database's bring-up has ended; while its next step waits for your static
checkpoint it exits 5 at once ("waiting for your static checkpoint"), so
write the checkpoint, then wait.

Before your static checkpoint, every command that would run the pull
request's or a companion's code exits 8 (gated), for any profile but
`base`. Reading and `--code base` work.

When `rehearsal_needed`, `scratch` installs the base and upgrades it to the
pull request's code. If that fails, record the failure as an `upgrade` case
(and a finding when the pull request caused it), then run
`odoo-env fresh scratch -i <modules> --code pr` to go on testing.

## Fixtures and resets

The fixtures on `scratch` hold invented values only: a Poland company, one
MyCompassion website per company, the five languages, a PayU test provider
with BLIK for the Poland company, a fund with suggested amounts per
company, an available child and one no longer available, EUR and every
company's and pricelist's currency active, the titles Mister and Madam on
the public forms, and no default sales tax on new products. Do not rebuild them for the modules' own tests.

`fresh`, `order` and `rehearse` reset `scratch`, so plan their sequence
(for example the upgrade path first, then a `--demo` install for the
modules' tests, then the deploy orders) and record each result before the
next reset.

## Servers and holds

At most two servers run at once, each database on its own port;
`odoo-env test` uses a third port, 8069, which some tours expect. Only one
test run at a time has it: a second one waits for it, then exits 3 (busy).

`odoo-env hold <db>` reserves a database for a series of commands. Your
commands act for your session's holder id by default; an `e2e-tester`
holds with its own id. While another holder holds a database, `upgrade`,
`test`, `fresh`, `order`, `rehearse` and a `serve` with another profile
wait, then exit 3 (busy). To clear a hold left by a tester that stopped,
read its holder in `odoo-env status`, then run
`odoo-env release <db> --holder <that id>`.

Never hold a database whose bring-up step is still running: the bring-up
waits for every hold, without limit, so such a hold stalls it until the
review's time runs out. Check `odoo-env status` first, and release a hold
before you run `odoo-env wait` on that database.

## Commands

Databases are `anon` and `scratch`. `--code` chooses the trees Odoo sees:
`pr` (default: the pull request and the companions merged), `pr-only` (the
pull request, companions at their base), `companions-only` (the base,
companions merged), `base` (both at their base).

- `odoo-env status`: databases, states, bring-up steps, `copy_state`, the
  schema probe, servers, profiles with SHAs, URLs, holds.
- `odoo-env wait [db] [--timeout s]`: block until a database's bring-up
  has ended, or at most `s` seconds (then exit 4, still running); exit 5
  while it waits for your static checkpoint.
- `odoo-env run <db> [--code P] -- <odoo-bin args>`: the escape hatch (no
  `-d`, no `--addons-path`).
- `odoo-env shell <db> [--code P] [script]`: `odoo-bin shell`, a script by
  path or on stdin, copied to `/review/evidence/scripts/`.
- `odoo-env upgrade <db> [--code P] [-u m,..] [-i m,..]`: upgrade or
  install, then isolate; with neither, the database's planned set.
- `odoo-env test <db> --tags <tags> [--code P] [-u m,..|-i m,..]`: run
  Odoo's tests; prints the invocation id `T<n>` and records each method in
  `tests.jsonl`.
- `odoo-env serve <db> [--code P]`: serve the database on its port, check
  it, print the URL.
- `odoo-env stop <db>`: stop its server.
- `odoo-env psql <db> -- <psql args>`: psql as your role; read-only on
  `anon`.
- `odoo-env isolate <db>`: crons off, queued jobs cancelled, providers in
  test mode, Connect to staging, URLs for the port.
- `odoo-env login <db> <context>`: set up a company-context user; prints
  the login, its password and the host to use.
- `odoo-env fresh scratch -i m,.. [--code P] [--demo|--no-demo]`: reset
  `scratch` and install from nothing, with the fixtures.
- `odoo-env fixtures scratch`: the fixture step alone.
- `odoo-env rehearse [--from base]`: the migration rehearsal on `scratch`.
- `odoo-env order scratch --first pr|companions`: reset `scratch`, install
  the base, upgrade only the first side, and stop there, half-deployed.
- `odoo-env hold <db> [--holder id]` and `odoo-env release <db> [--holder
  id]`: hold and release a database.

Exit codes: 0 ok, 1 failed (the Odoo step, or a test failed), 2 usage, 3
busy, 4 timeout, 5 not ready (the database's state does not allow it, or
"no database in this review"), 6 refused, 7 stack failed (a module no pull
request changes failed to install), 8 gated (before your static
checkpoint). Each command prints the path of its log under
`/review/evidence/odoo/`: read it.
