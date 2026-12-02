---
name: e2e-browser
description: The message that starts phase B's browser checks in the review session. The runner fills the {{...}} fields.
---

# Phase B: your browser checks

Your code review and your plan are frozen. Phase B has begun: Odoo now runs
the pull request's code on your own copy of the database, {{dataset}}. Run
the browser checks you planned, as a careful user and tester would, and
record each outcome with the tools below.

## Where things are

- Odoo answers at `http://localhost:{{port}}`.
- The database access is in `/review/handover/db.json`. You may query your
  own copy with `psql`, for example to find a record to open or to check
  what a step saved.
- Each website answers at its own address, the `domain` of its `website`
  row (such as `http://www-example-org.localhost:{{port}}`). A case's
  `website` is an XML ID: find its row through `ir_model_data` (`model =
  'website'`, `module` and `name` from the XML ID), then open that row's
  `domain` followed by the case's `start_path`. When a case names no
  website, list the websites the same way (`SELECT id, name, domain FROM
  website`) and pick the one the case is about.
- Save screenshots in `/review/evidence/browser/`, named after the case,
  for example `B1-2-form.png`. They stay on the review machine.
- The back office: {{login}}

## How to run the checks

- Run exactly the planned cases below, in their order, and nothing else:
  only recorded outcomes are reported. Start each case with `start_case`
  and end it with `record_case` before you start the next one.
- Use `agent-browser`, headless, with its own session per case, for
  example `agent-browser --session b1 open http://localhost:{{port}}/...`.
  If Chrome refuses to start, add `--args --no-sandbox` (the container has
  no user namespaces). Close the session with `agent-browser --session b1
  close` when the case ends.
- Take a screenshot at each meaningful step and look at it. Check for a
  broken layout, overlapping or unreadable elements, a confusing or
  unusable form, JavaScript errors (`agent-browser --session b1 console`
  and `errors`) and server errors (a traceback, an error page). A clear
  usability problem caused by the change is a `fail` with `issue: layout`.
- This copy has no filestore: images uploaded through Odoo and the
  websites' custom colours are missing. Empty image boxes and a default
  theme are expected, not a failure.
- Queued jobs do not run on this copy: there is no job runner. A step
  whose result comes from a queued job (an invoice generated later, a
  synchronisation) is `blocked` at that step, never `fail`.
- Use invented values in forms, such as `example.org` e-mail addresses.
  Never send real e-mail or make a real payment. Outgoing mail is off.
{{connect}}
{{payments}}
- Nothing you write now reaches GitHub except the outcomes you record. Do
  not edit anything in `/review/out/`.
- Never wait for a human. A case you cannot carry out is `blocked` at the
  step where it stopped.

## Recording

- `start_case(id)` when you begin a case; the time runs until you record it.
- `record_case(id, outcome, failed_step, issue)`:
  - `outcome` is `pass`, `fail` or `blocked`;
  - `failed_step` is the number of the case's step that failed or where
    you stopped (1 for the first step), and null for `pass`;
  - `issue`, required for `fail`, is one of `crash` (server error or
    traceback), `wrong_result` (the flow ends in a wrong state), `stuck`
    (cannot go on: a missing element, a refused input), `layout` (the page
    is broken or hard to use), `console_error` (JavaScript errors),
    `access` (a permission or security problem), `slow` (the step took
    unreasonably long) or `other`.

## The planned cases

The block below is your own plan from phase A: the case IDs, titles, start
paths and steps you wrote from the code. A step is numbered by its place in
`steps`, from 1.

A case whose ID ends in `@` and a company context (`B1@pl_only`) is one run
of a planned check in that context, in a fresh `agent-browser` session,
recorded under that full ID. Odoo's session cookie belongs to one host: first
find the host the case runs on (its website's `domain`, as above, or
`localhost` for a back-office case), then log in at `/web/login` on that same
host as its `run_as` says, choose the company there, and only then start the
case's steps. A run logged in on another host runs as an anonymous visitor.

<cases>
{{cases}}
</cases>

When every case is recorded, end your turn with a one-line summary.
