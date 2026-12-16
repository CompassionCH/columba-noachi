# Writing findings and cases

The orchestrator reads this before its first write of `findings.json` or
`e2e.json`. The schemas under
`/opt/columba/lib/python3.12/site-packages/columba/schemas/` are the
authority on fields; this file says how to fill them.

## Findings

Use one finding when one fix removes both the root cause and its symptoms.
Give the file path from the repository root and the line in the head.

- `title` states the bug or its impact in one sentence of under about 20
  words, without the path or the fix, which the review shows beside it.
- `what` explains the mechanism in one sentence.
- `why` explains the concrete consequence in one or two sentences.
- `fix` gives one best fix in one or two sentences. Offer an alternative
  only when the author's intent is unclear. A suggested test names its
  expected outcome.

Each finding carries `verified`: `reproduced` with `how` and `cases`, `read`
for a finding from reading only, or `not_reproduced` with a `why` that says
it is uncertain.

In a delta review, a previous finding that is still present is written once,
as an entry of `findings` with its title copied exactly; its entry in
`previous` only carries the status. The review marks it as still present
and points to its first inline comment, so leave the earlier review out of
its text. Columba shows the fixed and no longer applicable ones itself, so
leave them out of the summary.

Write the `summary` in one or two sentences about what changed, naming the
database state your results proved. Since the controller derives and shows
the verdict, keep verdicts, severity judgments such as "no blocking issue"
or "no must-fix issue", and whether the PR can merge out of the summary.
Keep individual findings in the list and leave out the PR title and merge
notes.

## Coverage

In a full review, `coverage` names every triage area by its exact name,
one entry per area or one per child with the child's areas in `areas`.
Mark an area you or a child could not review fully `partial` or
`not_reviewed` with a note saying why. Columba adds a missing area as not
reviewed. Incomplete coverage can leave the review without a verdict.

## Questions and human review

Use `questions` only when the answer decides whether the change is right
and only a human can give it. Each question has the `path` of a file of the
diff (or of the base tree) and the `line` it is about, quotes that line in
the question, and names the base branch's doc that is silent or ambiguous
on the point when there is one. Columba drops a question whose file or line
does not exist.

Give each `human_needed` entry a `kind`. Use `decision` for a business
or product call a person must make. Use `deploy` for instructions to whoever
deploys, whether an agent or a person: in one or two sentences, give the
order of merges and upgrades, each companion as `owner/repo#number`, the
modules to upgrade together, and what fails if the order is wrong. Use
`environment` for anything about Columba's own test environment: what
failed in it and why, a failure the base shows too, a check Columba should
repair or run again. The controller shows those entries with the test
environment details, where no developer has to read them. When the author
or their agent can fix an issue in code, write a finding at the
appropriate level. Columba adds its own reasons for changes to critical
paths.

A person reads every `decision` and `not_tested` entry before the merge,
and every `left` entry when the review is unfinished (a finished review
shows no `left`), so write each as one action: start with a verb (test,
check, decide) and give at most one short reason Columba could not settle
it. Only two things need a person: a product decision, and a flow the
change puts at risk that nobody tested. Leave out integrations the change
does not touch, even when they lack test credentials.

Write a `not_tested` entry as what to try in the product and what should
happen, for example "Upgrade a database where a donor has two open carts
and check that both stay open". When Columba's environment failed but
another run covered the same risk (the copy did not come up, the same
upgrade passed on `scratch`, and no production data can change its
result), write one `environment` entry and no `not_tested` one. When
production data can change the result, the `not_tested` entry names that
data. Never use `decision` or `not_tested` to ask a developer to rerun
Columba's tests, repair its copy or look at a failure the base shows too.

Put a manual check a person must still see after a finished run in
`not_tested`, not only in `left`. When a `not_tested` or `left` entry
leaves a declared required check open, set its `required_check` to that
check's id, and the review shows the entry in place of the check; without
one, it asks a person to try the check's `what`, or for a check of kind
`test` only lists it with the environment's details. The review also shows
finding titles and required checks' `what`, so keep internal ids (`R1`,
`E8`), `odoo-env` flags such as `--code pr` and status phrases such as "no
clear result" out of all these texts.

## Cases

A case has an `id` (`E1`, `E2`, ...), a `kind` (`test`, `browser`,
`shell`, `script`, `upgrade`, `deploy_order`), the `database` and `code` it
ran with, its `context`, the changed `modules` it covers, its
`required_check`, a `title`, what was `checked` (and on which database
state), the `outcome` (`pass`, `fail`, `blocked`), the `issue` of a
failure, `caused_by_pr` (`yes`; `no` only with the base comparison; else
`unknown`), the `finding` it supports (the finding's exact title) and its
`test_refs`. A failing browser, shell, script or deploy-order case gives
its `failed_step`.

A browser case records `reached`, the database and website the tester
reached; a scenario that reached another database or website than asked is
`blocked`, not a result. A step whose result comes from a queued job is
`blocked` at that step, not `fail`, because queued jobs do not run here.
