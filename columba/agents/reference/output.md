# Writing findings and cases

The orchestrator reads this before its first write of `findings.json` or
`e2e.json`. The schemas under
`/opt/columba/lib/python3.12/site-packages/columba/schemas/` are the
authority on fields; this file says how to fill them.

## Findings

Use one finding when one fix removes both the root cause and its symptoms.
Give the file path from the repository root and the line in the head.

- `what` explains the mechanism in one sentence.
- `why` explains the concrete consequence in one or two sentences.
- `fix` gives one best fix in one or two sentences. Offer an alternative
  only when the author's intent is unclear. A suggested test names its
  expected outcome.

Each finding carries `verified`: `reproduced` with `how` and `cases`, `read`
for a finding from reading only, or `not_reproduced` with a `why` that says
it is uncertain.

Write the `summary` in one or two sentences about what changed and your
overall assessment, naming the database state your results proved. Keep
individual findings in the list, and leave out the PR title and its merge
notes.

## Coverage

In a full review, `coverage` names every triage area by its exact name,
one entry per area or one per child with the child's areas in `areas`.
Mark an area you or a child could not review fully `partial` or
`not_reviewed` with a note saying why. Columba adds a missing area as not
reviewed, and a review with an area not `reviewed` gets no "No blocking
issues" verdict.

## Questions and human review

Use `questions` only when the answer decides whether the change is right
and only a human can give it. Each question has the `path` of a file of the
diff (or of the base tree) and the `line` it is about, quotes that line in
the question, and names the base branch's doc that is silent or ambiguous
on the point when there is one. Columba drops a question whose file or line
does not exist.

Add a `human_needed` entry for changes to business rules and to public
critical flows (donation, payment, sponsorship). Columba adds its own
reasons for critical paths, so a list of paths there would only repeat it.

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
