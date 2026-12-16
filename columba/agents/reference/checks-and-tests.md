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

Declare one check per risk. Name the flow, test classes or methods that
exercise the change, since unrelated failures can leave a whole-suite
check unresolved. Add more checks later as needed and keep every check
you declare. Each case that answers a check names it in
`required_check`. A check that cannot run is still reported, as a case with
outcome `blocked`; it stays unresolved.

## Columba's own check

Columba adds a check of its own: each changed module of the pull request
and of each companion with eligibility `run` (`env.json` `changed_modules`)
needs its own tests run at `--code pr` (a completed invocation with at
least one of its methods and no failure among them), or a browser case
whose `modules` include it.

## The base comparison

Run one base comparison per failure. On the same database, rerun what
failed with `--code base` or repeat the case with `code: base` and
record the comparison in the case's `base`. Rerun at the base only the
methods that failed, not the class or the suite: a whole suite repeats
waits this session already paid for. Rerun the class when the failure
sits in its setup, its order or its shared state, since only the whole
class shows those failures. Columba needs a matching
failure to accept `caused_by_pr: no`. If a specific prerequisite that
prevented a valid comparison has changed since the first base run, such
as a browser service coming back up, make one targeted base rerun.
Stop when environmental failures repeat under unchanged conditions. If
the comparison leaves the cause unknown, including when the two
revisions fail for different environmental reasons, record why the check
is unresolved in `notes.json` `left`.

## Running tests

- Before a `fresh`, look at `odoo-env status`: when the bring-up's
  `pr_install` step left `scratch` ready at `pr` and nothing replaced
  that installation since, it already has demo data and is ready for
  the tests, so installing again only spends time; wait while that
  step still runs. An upgrade rehearsal leaves `scratch` without demo
  data, so after one the tests still need the `fresh`.
- Run the changed modules' relevant tests (progress step "running the
  modules' tests") on a `scratch` installed with demo data
  (`odoo-env fresh scratch -i <modules> --demo`). Use `odoo-env test scratch`
  with `--tags` selecting the classes or methods that exercise the change.
  Use `/<module>` when the change warrants the whole suite. Odoo 18 runs
  both at-install and post-install tests with or without `-u`/`-i`. Add
  `-u <module>` only when the database is not yet at the code you test.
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

When a browser, shell or script scenario is repeated after its setup
was corrected, update its case and say in `checked` what was corrected;
the failed first attempt is not a case of its own, since Columba counts
cases as answers and would count one scenario twice.
