# Migrations: production's column, and which state a result proves

The orchestrator reads this when the pull request has a pre- or
post-migration or changes how a field is stored. A migration that works on
a fresh install and fails on production's column blocks the deploy, and
replays showed that the easy evidence (a fresh install, the copy) misleads
in both directions.

## Establish production's column

For each pre- or post-migration and each field whose storage changes,
establish the column as production has it: type, default, indexes, NOT
NULL, and for a field that becomes `company_dependent` its conversion to
jsonb. Take it from `anon`'s schema (`odoo-env psql anon -- -c '\d
<table>'`, or the probe in `odoo-env status`) or from the module's history
(which version created the column, and how). Record the source and any
schema observations from `anon` in `/review/evidence/`, because even a
missing default reveals a detail of the copy.

A fresh install's DDL does not settle it: a Boolean created by Odoo 18 has
no `DEFAULT`, while earlier versions and other paths gave one, and
`ALTER COLUMN ... TYPE jsonb` fails on a default it cannot cast.

When the module's `copy_state` is `ahead` (always so in a replay), `anon`
already holds the pull request or a later version. Its schema shows the
copy's later state, so it cannot establish production's column at the
base. Reconstruct the base column from the module's history and code.
Explain the migration risk in the published finding using that history,
the code, or an invented case on `scratch`.

A migration that fails on a state production may hold is a finding from
reading, before anything runs.

## Which state a result proves

A pass on `scratch` proves a fresh install's state, not production's.
Never call a migration correct from it alone, because production's columns
were created by older versions and other paths. To prove a migration,
reshape the column on `scratch` as production has it (`odoo-env psql
scratch` after a base install) and run the upgrade, or run it on `anon`
when its `copy_state` is `behind`. Say in the case's `checked`, in the
finding and in the summary which state you proved by naming the test
setup and its outcome. Identify the test as an upgrade on the copy, a
fresh install, or a rehearsal on `scratch` with an invented column state.
Keep the schema observed on `anon` in `/review/evidence/`.
