# Required checks and tests

The orchestrator reads this before it declares its required checks at the
static checkpoint.

## Declaring required checks

At the static checkpoint, declare in `notes.json` `required_checks` the
checks the pull request's purpose depends on, before you have their
results: an `id` (`R1`, `R2`, ...), the `modules`, the `kind` (`test`,
`browser`, `shell`, `upgrade`, `deploy_order`) and `what` the check must
show. Declaring them before the results is what keeps the review honest:
Columba keeps the session going while a declared check is unresolved, and
the review reports each one.

Declare them narrowly, one check per risk, naming the tests or the flow
that matter rather than "the whole suite" when only some tests bear on the
change, because a broad check rarely resolves. Add more later; a declared
check is never withdrawn. Each case that answers a check names it in
`required_check`. A check that cannot run is still reported, as a case with
outcome `blocked`; it stays unresolved.

## Columba's own check

Columba adds a check of its own: each changed module of the pull request
and of each companion with eligibility `run` (`env.json` `changed_modules`)
needs its own tests run at `--code pr` (a completed invocation with at
least one of its methods and no failure among them), or a browser case
whose `modules` include it.

## The base comparison

A failure you attribute to something other than the pull request needs the
base comparison: the same tests with `--code base` on the same database,
or the same case run again at `code: base` and recorded in the case's
`base`. Run it for every failing test or case you attribute to the base;
without it the cause stays unknown and the check stays unresolved. A
failure may come from the data (no available child, a setting of the copy),
and this comparison is how you tell it from a real one.

## Running tests

- The changed modules' own tests (progress step "running the modules'
  tests") run on a `scratch` installed with demo data
  (`odoo-env fresh scratch -i <modules> --demo`):
  `odoo-env test scratch --tags /<module>`. Odoo 18 runs both at-install
  and post-install tests with or without `-u`/`-i`; add `-u <module>` only
  when the database is not yet at the code you test.
- The tours of dependents run on `anon` when it is `ready`, or on `scratch`
  after a `fresh -i` that names them. `triage.dependents` gives, for each
  changed module, the modules installed in production that depend on it
  (when it is `null`, search `/stack/`). Always consider the tests in
  `triage.tests_changed`, which the pull request adds, changes or deletes.
  `triage.tour_edits` lists the existing tours whose own steps the pull
  request changes: a passing tour may no longer test what it did, so check
  the base version's intent in the browser when it matters. Select with
  tags such as `/module:Class` or `/module:Class.test_method`.
- When the pull request depends on a companion script (a setup or data
  script in another repository that its description or code says must
  run), run it on `scratch` through `odoo-env shell` and test with its
  result, since testing without it tests a state the deploy never has.

## Test cases in `e2e.json`

A test case cites its invocations in `test_refs` (`T3`, `T3/TestClass`,
`T3/TestClass.test_method`). Columba derives its outcome from
`tests.jsonl`, so report the outcome the records show. Its `test_refs`
name only invocations run on the case's own database with its own code
profile; a comparison with the base goes in the case's `base` run, never
as a reference of the PR's case.
