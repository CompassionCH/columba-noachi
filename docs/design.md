# Columba Noachi — Design

_How v1 is built. Source of truth for what: `docs/prd.md` (FR/NFR numbers
below). Why each hard-to-reverse choice was made: `docs/adr/`. No
infrastructure details here (AGENTS.md): machine specifics live in the team's
confidential infrastructure repo._

## Context

What Columba works in, and what it builds on.

- **Why it exists.** Pull requests in the CompassionCH organization more than
  doubled in three months of 2026 (65 opened in August, 101 in September,
  142 in October), most of the growth from AI coding agents. Greptile,
  limited by its quota, reviewed about two thirds of them. Columba adds
  a reviewer that knows the team's Odoo stack and runs end-to-end tests.
- **The repos.** Mostly Odoo 18 addons (Python, XML, JS), most of them
  public. The busiest are `compassion-switzerland`, `compassion-website`,
  `compassion-modules` and `compassion-accounting`; their only CI is
  `pre-commit`, no workflow runs Odoo tests. The pilot is
  `compassion-website`: public, default branch `18.0`, its donation
  (`website_sale_donation`) and payment (`my_compassion_payment_payu_gpo`)
  modules among others; `18.0` requires one approving review to merge.
- **Two Odoo 18 instances share modules.** Switzerland–Poland is one
  multi-company instance; Nordic runs with Odoo Enterprise. Shared base
  modules (for example `compassion-modules`) and the pilot's addons run in
  both. Columba's E2E covers Switzerland–Poland; Nordic is reported
  "untested" until it has its own anonymized copy.
- **Who is reviewed.** Authors in the team `compassion-odoo-contributors`
  (`github.roster_team`). Outside collaborators, including former
  employees, get no automatic review; their merged code is trusted like any
  code on the base branch.
- **Tour tests and their harness.** Merged tour tests
  (`HttpCase.start_tour`) exist in `compassion-switzerland` (donor
  onboarding, sponsorship creation, Write & Pray sponsorship, event
  registration), `compassion-modules` (interaction resume) and
  `compassion-website` (donation flow and contact form, in
  `my_compassion`), with a fake Compassion Connect API for tests
  (CompassionCH/compassion-modules#2148). The team's harness is a GitHub
  Actions workflow, `tours.yml` (CompassionCH/addons-compassion-switzerland#3:
  a fresh Odoo 18 database without demo data, `--test-tags tours`), fed by
  per-repo dispatcher PRs that hold a token. Columba runs tests on the
  dedicated machine instead, through `odoo-env`
  ([ADR 0005](adr/0005-tours-run-locally.md), amended by
  [ADR 0011](adr/0011-one-live-review-session.md)).
  On `18.0` the tour classes are tagged only `post_install`, so Columba
  selects them by class (`/module:Class`).
- **The anonymizer.** The team's database anonymizer (`db_anonymizer` in
  the private `CompassionCH/tools`) builds the anonymized copy of the
  Switzerland–Poland database on the trusted side. It is the only place
  that cleans data: gaps are fixed there, and Columba's import only checks
  the copy and refuses it on any doubt (§4).
- **The review practice it replaces.** Before Columba, reviewers launched
  agents by hand: an E2E tester upgraded a test copy with the code under
  review, switched crons off and cancelled queued jobs before every boot,
  drove the pages in a browser with `agent-browser`, paid in the payment
  provider's sandbox, stopped before any real outside service, and
  reported one line per scenario. Columba automates that and must do at
  least as well.
- **Why Columba never approves.** An approval from a GitHub App counts
  toward a branch's required approvals, so an approving bot could stand in
  for the human reviewer. Columba posts `COMMENT` reviews only.

## 1. Shape

```
GitHub (pilot repo, companion repos, columba-noachi)
   ▲ posts (publisher token)          ▲ reads (reader token)
   │                                  │
┌──┴──────────── controller (Python) ─┴─────────────────────────────┐
│ poller → eligibility → admission → queue → environment → publisher │
│ spend ledger (SQLite) · metering proxy · staging proxy · retention │
│ holds: GitHub App key, Anthropic key, staging credentials          │
└──────┬───────────────────────────────▲────────────────────────────┘
       │ starts, mounts, gives tokens  │ progress, checkpoints, records
┌──────▼───────── review container (one per review) ────────────────┐
│ one Claude Code session via the Agent SDK, full-auto: orchestrator │
│ and subagents · bring-up and checkpoint watcher beside it          │
│ base/, head/, pr/, companions/ · the Odoo 18 stack · Chrome        │
│ odoo-env: Odoo servers, tests, shell, psql on the two databases    │
│ holds: per-review proxy token, read-only GitHub token, Context7 key│
└──────┬─────────────────────────────────────────────────────────────┘
       │ the review's own role
┌──────▼──────── PostgreSQL (columba-pg) ────────────────────────────┐
│ template: the checked anonymized copy                              │
│ per review: anon (a clone of it) and scratch (empty), dropped after │
└────────────────────────────────────────────────────────────────────┘
```

Trust boundary ([ADR 0001](adr/0001-one-controller-holds-every-key.md)):
everything that can post on GitHub or spend money is in the controller;
everything the agents need to dig is in the review container. A review is
one live session ([ADR 0011](adr/0011-one-live-review-session.md)): the
reviewer reads, runs and tests the code in the same session, and the
controller publishes whatever coherent result it last saved.

## 2. One review, step by step

1. **Poll** (every 2 min, FR1). For each allowlisted repo: open PRs on an
   approved base, ready or a draft with one of the repo's `draft_labels`. A
   head SHA not yet seen is a candidate. Merged or closed PRs cancel their
   work (FR40).
2. **Eligibility** (FR2, FR3). Author in the roster team (API, every run;
   unreadable → skip); bots only if allowlisted. Push proof: the head repo's
   activity for that branch (force-pushes included) shows a push whose
   `after` is the head SHA by a roster member; checked before the container
   starts and again before publishing. A head without it is not run. That
   push and who made it are stored with the job at launch. One function
   (`eligibility.refusal`) judges the PR as GitHub gives it now, its draft
   state and labels included, for the poll, before a launch and before each
   send; nothing about it is remembered. A head that was cancelled and is
   eligible again is queued again, with the quiet time of its last push: GitHub
   gets a new check for it, since a completed one stays as it is.
3. **Admission** (FR32–FR34). Estimate = base cost + per-changed-line cost
   + per-child cost for a PR that fans out; a delta session's base is
   `review.delta_base_usd`. The budget is `spend.runaway_factor` times the
   estimate. Admit if settled + reserved + estimate < 95% of the cap; else
   "waiting for funds". Estimate above 20% of the cap → wait for a comment
   `/columba go <head-sha>` from an account in `github.gate_approvers`.
4. **Queue** (FR44). At most N running (1 on the current dedicated machine,
   raised when the capacity figures allow); newest head per PR wins. A head
   may start `review.settle_minutes` after its push (`jobs.runnable_at`; a
   push GitHub gives no time for counts from its first observation). It is
   not admitted while an older head of its PR runs, is paused or has a
   publication in doubt, nor before its triage is made again after one was
   published: it is then a delta on that review, priced as one. A triage that
   could not read GitHub leaves the head to the next poll.
5. **Publish start** (FR4, FR43). A "Columba review" check as soon as the
   head is queued (when it can start, then its queue position), and the
   started comment when the review starts or waits for an approver. From the
   claim to its end, a thread of its own (`live_page.py`) keeps the check's
   page current (story 9.4): `steps.py` words what was recorded (the
   controller's phases, the container's `phases.jsonl` and `tests.jsonl`) and,
   where nothing is, the agent's last label. It is sent
   outside the publisher lock, so GitHub can hold back neither the supervision
   nor the review; only the check's verdict waits for a page on its way.
6. **Prepare** (FR23, FR31, FR41). The **review base** is the tip of the PR's
   base branch, read when the job is first claimed (story 8.1): GitHub's
   recorded base of a PR can be weeks behind and only checks that its file
   list is consistent. It is stored with the job, in `job.json` and beside the
   archived findings (`base.json`), and kept by every resume; the mirror holds
   it, and the companions' commits, under `refs/columba/review-<id>/` while
   the review's directory exists, so a branch that is force-pushed takes
   nothing away. Clones of the PR repo: `base/`, `head/` and `pr/`, the head
   merged into the base, with or without end-to-end tests. A head that
   conflicts has no `pr/` and no end-to-end tests: the readers compare `head/`
   and `base/`, and the review names the files in conflict. The companion PRs,
   found from links in the PR body and from the same branch name in the repos
   of `review.read_repos` (story 7.3), each fetched at its pinned commit and
   merged into its own base branch's tip; one from outside the team, without
   push proof or not mergeable is read only. What people wrote about the PR
   (story 8.7, `inputs.py`) is read at the first launch and kept by every
   later attempt: the description goes to `job.json` and the first message;
   the answers of people on the roster in Columba's own threads, when there
   is a previous review, to `previous/answers.json` beside its findings.
   Both are bounded, without HTML comments or invisible characters; answers
   also lose quoted text and commands. Then the **environment** (story
   7.2): the review's secrets (role, Odoo admin, one per company-context
   user), recorded for the guard before use; one PostgreSQL role and two
   databases, `anon` (a clone of the anonymized template, wired for its port,
   staging and test payments, crons and queued jobs off) and `scratch`
   (empty); the copy state of each changed module (`behind`, `ahead`,
   `unknown`, `not_installed`); and `env/`: `env.json` (no secret), `db.env`
   (the secrets) and one Odoo config per database and code profile. The
   container starts from the current review image with those trees and `env/`
   read-only, and with `out/`, `evidence/` and the session directory writable
   (transcripts survive the container). The Odoo stack is held from before
   this step to the end of step 11: no sync replaces it meanwhile. The attempt
   keeps the stack's revisions (`attempts/<n>/stack.json`). The team's rules
   plugins ([ADR 0008](adr/0008-team-rules-no-columba-rules.md), story 9.2)
   are copied into the review's directory at its first launch, from the
   controller's checkout of the toolkit, and mounted read-only; every later
   attempt keeps that copy, and `run.json` records its commit.
7. **Run** (FR14–FR28, FR42). The runner starts three things at minute 0:
   - **the session**: the orchestrator as the main Agent SDK session,
     `bypassPermissions`, `setting_sources=[]` (nothing from the checkout),
     Columba's subagents passed in `agents`, plugins from trusted local
     paths, `cleanupPeriodDays` 365, a hook that checks each write of a
     result file against its schema, and the previous findings it must
     report on; it records the session ID. A PR of
     `review.fan_out_min_areas` areas (first path segments) or more, or a
     large one, fans out (FR16, story 3.1): one `code-reviewer` subagent
     per area, small areas grouped with a neighbour, then a pass on how
     the areas interact;
   - **the bring-up** (story 7.4a): `anon` caught up to the base at
     `--code base` and probed; `scratch` installed from nothing at the
     base with the fixtures when it must carry the upgrade path (a replay,
     a module `ahead`, a failed catch-up, no usable template) or a
     migration rehearsal, otherwise with the PR and demo data for the
     modules' own tests;
   - **the checkpoint watcher**: every 10 s, a coherent set of
     `notes.json`, `findings.json` and `e2e.json` becomes a new checkpoint
     generation (`out/checkpoint/gen-<seq>/`, then the `current` link).
   The reviewer reads first and writes its **static checkpoint**: the
   findings from reading and the checks the PR's purpose depends on
   (`required_checks`), before any result exists. Until then no database
   runs the PR's or a companion's code: the bring-up waits, and `odoo-env`
   refuses (exit 8). After it the bring-up upgrades the databases with the
   PR, and the reviewer runs the modules' tests and the tours of
   dependents (`odoo-env test`, recorded per method in `tests.jsonl`),
   scripts, upgrades, deploy orders and browser checks through the
   `e2e-tester` subagent, in each relevant company context (FR26). It
   keeps its three files current. The bring-up and `odoo-env` record each
   step that takes minutes in `out/phases.jsonl`, as it starts and as it ends,
   and the checkpoint watcher the reading, which ends as the static gate opens;
   the agent's own progress steps go to `out/progress.jsonl`. The check shows
   only the controller's phrases for them.
   Ending its turn ends the review and stops whatever it left running, so
   a result that comes while a subagent (an `e2e-tester`) or a background
   task still runs is not the end: the runner keeps the same client open,
   tells the reviewer to wait (at most three times, never once the wrap-up
   is due) and reads on until the CLI reports itself idle with nothing of
   its own running; background shells and monitors hold it 15 minutes at
   most (the `wait_tasks` phase). A session that then ends coherent, with
   time before the wrap-up and declared required checks the controller
   would not count as met, is resumed with a message naming them, at most
   twice.
8. **Final turn** (story 7.5). The controller writes `env/wrap-up` at the
   deadline minus `review.final_turn_minutes`, or when the proxy refused a
   call that no longer fit the budget minus the final reserve (§5). The
   runner interrupts the session, then resumes it once `env/final-open`
   appears, with the output capped and no web search, to bring the three
   files up to date.
9. **Collect** (FR8, FR9, FR11, FR3). The controller takes the newest
   attempt's last coherent checkpoint into `collected/`, with the test records
   and database history it names, `env-status.json` (each database's state,
   the copy state, the companions) and `stop.json` (why the review stopped, if
   it did). It validates the files, adds any triage area missing from the
   coverage as not reviewed, derives each test case's outcome from
   `tests.jsonl` (never from the agent), checks the required checks, applies
   the verdict rule, re-checks that the head is still current or an ancestor
   of the current one (see "Newer commits"), that the PR still targets the
   same branch (wherever that branch is now) and that the push proof still
   holds, and runs the identifier guard on every string the agent wrote, which
   also matches every secret generated for the review, and the names check
   (story 8.3) on the same strings and on the rendered review, against the
   index of every copy the review was given. The exemptions of both and the
   inline positions come from the reviewed commit and its review base, read
   from the mirror, never from the PR's current file list.
10. **Publish** (FR5–FR7, FR10, FR12). The controller renders one `COMMENT`
    review in plain typography (Decisions Log 2026-12-10). It opens with
    the verdict line, ``**Changes requested** on `<sha7>` (2 must fix, 1
    suggestion).``, which on an unfinished review also says "This review is
    unfinished." and gives the stop in the controller's words. A delta
    review's "Since the last review" (the counts, then what was fixed,
    declined or no longer applies) or the reason a head was reviewed in full,
    with the same counts, comes next when there is one. A finding still
    present stands once, under Findings, with a link to its earlier inline
    comment instead of a new one. Which
    findings really have one is read from GitHub by the review's id, not
    from what was sent, and kept as `inline.json` beside the archived
    findings (`Publisher.inline_threads`). Then "Human review needed before
    merge", plain bullets with one action each (or one line saying nothing
    is needed): decisions, and flows at risk nobody tested. A not-tested or
    left entry linked to an open required check stands for it. What only
    Columba can repair or rerun is in the environment's details. A "Deploy"
    section follows when there are typed deployment steps. Next comes "Findings", grouped by level (in full
    inline on diff lines, collapsed under their line otherwise), coverage,
    and one collapsed "Agent details" block with the summary, the whole
    text of human items the section shortened, the cases, the environment
    and the expected impact (FR6, FR7). The hidden
    `<!-- columba:human=yes|no -->` marker follows the human section's state,
    with the head marker last. An
    unfinished review adds what was investigated and what is left, and
    has no verdict unless a Must fix. The check ends (success = no
    blocking issues, failure = changes requested, neutral = fixes
    recommended or no verdict);
    the started comment links to it. A hidden marker
    `<!-- columba:head=<sha> -->` lets a restarted controller find what it
    already posted.
11. **Clean up** (FR39). Drop both databases and the role, delete the
    filestores and the code clones, remove the container. Transcripts,
    `env/`, every attempt's `out/`, `evidence/` and `collected/` stay for
    `retention_days` (1 year); a daily sweep deletes older review
    directories no unfinished job needs.

**The verdict** (FR8). It follows the most severe finding: "Changes
requested" for a Must fix, "Fixes recommended" for a Should fix, "No
blocking issues" for suggestions only or none; a case that fails because
of the PR and that no finding cites counts as a Should fix (Decisions Log
2026-12-09); a citing finding's severity applies to the case instead. A
Must fix gives its verdict whatever else is open, and so does, in a
finished review, a case that fails because of the PR whose own severity is
Should fix ("Fixes recommended"). Otherwise no verdict when coverage is incomplete, the review is unfinished, no database reached
`ready`, the stack was missing or half synced (`no_stack`, which keeps
the changed modules' checks open), or a required check (the reviewer's
declared ones, and the controller's own: a completed `pr` test run of
each changed module's tests with at least one method passed and none
failed, or a browser case covering it) is missing or unresolved. A test
case passes only when the invocations it cites ran on the case's own
database and code profile and at least one cited method passed; methods
that were all skipped prove nothing. A failure the reviewer says is not
the PR's counts only when the same failure shows on the base (same test
method, outcome and normalized failure with `--code base` on the same
database). For tests the records decide it alone: a failed method the base
matches is not the PR's in its module's own check, cited or not, and a test
case marked `no` or left unknown is settled when all its runs completed and
the base matches every failure it cites. A tour that never became ready counts as
one failure whether Odoo reported a falsy ready code (`fail`) or a timeout
of the same `isTourReady` probe (`error`), for the same exact tour only. A later
pass clears nothing. When every open check is blocked by a database that
failed for a reason other than the PR's own step (or by a missing stack),
with no failure of unknown cause in any case or test run beside it, the reason says that it is
Columba's test environment. Else the verdict of the most severe finding.

**Stops and resumes** (FR10, FR35). A review stopped by time, budget, the
month's funds, the runaway guard or a crashed session is published
unfinished from its last checkpoint; it is not paused. A review
interrupted by a controller restart after it spent is paused and claimed
again with the same review id and the unspent part of its budget: its
collected result is published, or, when the remainder holds one call and
the final reserve, its session resumes as a new attempt in the same
directory with the environment rebuilt and the checkpoint carried forward,
or its last checkpoint is published unfinished (`interrupted`). So is one
that Columba stopped and whose head came back (a draft labelled again, a
branch put back): what it had collected when it was stopped before its final
turn is no result, so its session resumes first. Publishing after a restart launches nothing: it
needs no exact head, credential or session, and judges the PR against the
branch and the push stored at the launch. A claim whose cleanup could not be confirmed keeps its slot and is
recovered on a later iteration; one that never spent then counts as a worker
retry.
Columba never retries an unfinished head by itself; an approver's
`/columba go <sha>` posted after the unfinished review buys one fresh full
review of that head, never a delta (story 7.6). Whether a head was
published unfinished is a flag on its job, not its reason's text. The
agents' read-only GitHub token (1 hour) is a mounted file the controller renews every 40 minutes for the
whole session.

**Newer commits** (FR11, story 8.2). One judgement (`eligibility.ancestry`,
GitHub's comparison status) says what a newer head is to a running review: the
same, a descendant, a rewrite, or unreadable, which stops nothing and
publishes nothing until it is read. A descendant does not stop a review that
has run for `review.finish_after_minutes`; the job notes the head that
overtook it, and the PR's newest head waits. The whole judgement (open, ready
or a labelled draft, same branches, roster, launch pusher and the current
head's own proof) is made again right before every send, a rate-limited one and the fallback
without inline comments included, and the text follows it. A newer head pushed
by someone outside the roster stops the review at once, since it could not be
published. Before the review has run that long, and on a rewrite, it stops and
nothing is published. An overtaken review that a restart interrupted publishes
its collected result when it has one, and is otherwise superseded without
another model call. A create in doubt is always settled by looking for the
review on its own commit, whatever became of the PR.

**Replays** (`columba review-local`). A replay reviews a past commit as it
was: the controller builds a dated copy of the stack in the review's
directory, each tree at its last commit on the stack's branch at or
before the reviewed commit's committer date (a pinned Odoo stays at its
pin), mounts it as `/stack` in place of the synced one, and seals the
review's clones so no ref, reflog or later commit stays reachable. A
companion's GitHub state is taken at that date too. The replay's
`review.md` says the date on a "Stack as of" line.

## 3. The agents

Defined in this repo (`columba/agents/`), mounted read-only, pinned to the
Columba release that runs. The session's model is `review.model` at
`review.effort` ([ADR 0007](adr/0007-latest-tools-and-models.md)).

| Agent | Does | Model |
|---|---|---|
| orchestrator | the main session: reads the diff and the rules, writes the static checkpoint, reviews a small change itself or fans out a large one, runs the code on both databases through `odoo-env`, decides what to test, reproduces before it claims, keeps the result files current | `review.model` |
| code reviewer (one per area, large PRs only) | deep review of one area: Odoo 18 conventions, callers and dependents across the stack, security, migrations; may try things on `scratch` | the session's |
| E2E tester | runs browser scenarios with `agent-browser` on one database, code profile, company context and website, and reports one line per scenario | latest Opus, medium effort |
| `code-rules:rules-reviewer` | once, after the static checkpoint, when what the review covers changes code, except a delta of fewer than 30 changed lines of code: the team's rules and ADRs, sibling paths ([ADR 0008](adr/0008-team-rules-no-columba-rules.md)); the orchestrator checks each finding before it reports it | as its plugin says (none today: the session's) |
| second opinion | a consequential, ambiguous finding only | latest Opus |

Rules every agent gets: read `AGENTS.md`, ADRs and rule docs from `base/`,
never from `head/` (FR19); test what the PR affects, across modules, where
pertinent (FR22, FR25); ask a business-rule question only when needed
(FR20); flag "human needed" (FR13); state impact per instance — the pilot's
addons run in Switzerland–Poland and in the Nordic instance (FR21); never
copy a value read from a database into a result file (FR9); run Odoo only
through `odoo-env`; never run a read-only companion's code; call a
companion merged only when its `github_state` says `merged`
(`trial_merge_ok` is only Columba's trial merge). The orchestrator waits
for every tester and background task it started before it ends, and says
what one did not reach when it cannot. A deploy order that silently
breaks a flow handling money or donor data, and a migration that would
fail on a column state production may hold that nothing has ruled out,
are Must fix, whatever a companion's state and even when production's
state is unknown; a failure caused by the fixtures or the environment
neither raises nor lowers a finding. Checks are declared narrowly, one per
risk; a failure blamed on the base needs the base comparison; a test
case cites only runs on its own database and profile. The summary, the
impact rows and the human-needed entries must agree with the final
findings. Each payment method the PR touches gets its own browser case,
and a tester never switches method silently; a companion script the PR
depends on is run on `scratch` before testing; requirements the PR's
description states are checked against what it ships, and a proposed fix
against the constraints it states.

**The previous findings and the team's answers** (FR14, FR18, story 8.7). A
delta review, and a full one after a rewritten history, report each finding of
the last published review as fixed, still present, no longer applicable or
declined. The orchestrator reads the answers after its static checkpoint and
gives them to no subagent; the second opinion is told to leave them alone.
`declined` is a trade-off the author accepted with a reason. The controller
requires an answer mapped to that finding's thread and refuses a decline for
a Must fix. The runner checks the same rules during corrections and when
taking checkpoints. A declined finding leaves the findings, so the
controller tells later reviews of the PR what was declined and why
(`delta.declined`), until one raises it again.

## 4. Test environment

- **Review image:** the team's Odoo 18 base image, plus Chrome, Node, Claude
  Code, the Agent SDK, `gh`, the plugins, linters and `odoo-env`. Rebuilt
  daily (auto-update, FR45).
- **The Odoo stack** (FR41): Odoo (at production's pin when one is set) and
  the addon repos at the tips of their branch, mounted read-only. When it
  is older than `e2e.stack_max_age_hours` (12 h) and no review runs, the
  controller syncs it before it claims anything. The next stack is built
  beside the current one and replaces it whole, once complete and readable.
  A sync that fails leaves the current one in use and is tried again after
  an hour; one killed while it replaces the stack is undone before anyone
  reads it. A launch holds the stack from its first look to the end of its
  cleanup, and so do `review-local`, replays and `odoo-run`: the controller
  and `columba stack sync` replace nothing meanwhile. The review says how
  old its stack was. The checkout of the rules plugins follows the same
  rules.
- **Anonymized template** (FR29, FR30): the sanitized dump arrives from the
  trusted side (built there with the anonymizer and its CI profile; raw
  production data never reaches this machine). Columba's import first runs
  its check on the restored candidate, before changing anything
  (production endpoints or credentials, derived donor views, residual
  identifiers, a planted value that must be caught, schema changes the CI
  profile doesn't cover). Only then does it wire it for tests (crons off,
  queued jobs cancelled, generated asset bundles cleared, the Odoo objects
  given to `pg_database_owner` so each review's role can upgrade them) and
  promote it with its sanitized filestore, recording the installed
  modules, the company count and, when given, production's pins. On
  failure the last approved copy stays. Older than
  `e2e.template_max_age_days` → `anon` is `unavailable`.
- **`anon`** ([ADR 0004](adr/0004-shared-postgres-template-clones.md),
  [ADR 0009](adr/0009-e2e-on-the-anonymized-clone.md)): the review's
  clone, created with connections disabled, `CONNECT` revoked from
  `PUBLIC`, granted to the review's role, then opened. Production's path:
  caught up to the base, then upgraded with the PR. `data_only` (queried
  only) when a changed module is `ahead` of the PR and in a replay.
- **`scratch`**: empty, installed from nothing only through `odoo-env`
  (`l10n_ch` first, then the modules, their dependencies and the fixtures'
  modules with five languages, then a fixture script with invented values
  and the isolation). It carries replays, PRs the copy already holds, a
  copy that cannot catch up, migration rehearsals from the base, deploy
  orders and the modules' own tests. A fresh Odoo 18 column has no
  `DEFAULT` where production's may have one, so a migration is never
  called correct from `scratch` alone; each result says which state it
  proved.
- **Code profiles** (`--code`): `pr` (the PR and its runnable companions
  merged), `pr-only`, `companions-only`, `base`; every other repo stays at
  the stack's pin. The base comparison runs the same tests at `base` on the
  same database.
- **Tests** ([ADR 0005](adr/0005-tours-run-locally.md)): the reviewer picks
  the changed modules' own tests and the tours of installed dependents
  (triage lists them, with the tests the PR changes and the tours whose
  steps it edits) and runs them with `odoo-env test`. Odoo's log, parsed
  by `odoo-env`, gives each method's outcome.
- **Staging:** every integration with a staging system uses it, the Connect
  API included, through the staging proxy for the whole session; PayU runs
  on its public sandbox; the rest are stubbed (FR27).

## 5. Spend

The proxy ([ADR 0002](adr/0002-claude-code-behind-a-metering-proxy.md))
accepts only `/v1/messages` and token counting, with a per-review bearer token.
Before forwarding a call it reserves the call's worst case from the review's
budget: input tokens at the cache-write price, `max_tokens` of output,
and the maximum web searches the call allows (it caps them). The ordinary
session's output is capped at `review.max_output_tokens` (32000): the
runner sets Claude Code's limit to it and the proxy clamps a larger
`max_tokens` in the forwarded body (lowering an enabled thinking budget
below it), so the call is priced as forwarded. Its input is priced at
`/v1/messages/count_tokens`' count (free), or at its bytes when the count
fails. After the call it
settles the real usage; if usage is missing, the reservation stays held. A
stream cut after its `message_start` is booked at the usage it showed, with a
floor for the output it may have produced unseen. Prices come from the config
table. Ledger, reservations and the 75% / 95% thresholds live in SQLite; the
Anthropic workspace spend limit is set to the same cap (FR36).

**The final reserve** (story 7.5). From a review's first call the proxy
holds back `review.final_turn_calls` calls at the final bound: input up to
the largest of the request the ledger recorded for the review, the calls
in flight and the final floor (the largest ordinary call refused at the
reserve, which the final turn resumes), plus
`review.final_turn_input_margin_tokens`, output up to
`review.final_turn_max_output_tokens`, no priced tool. An ordinary call is
admitted only if its worst case fits the budget minus that reserve; the
first one that does not is refused without latching and marks the review
`final_due`, which starts the final turn. Once the runner has recorded the
final turn, the ledger opens the reserve; the proxy then counts each
call's input with `/v1/messages/count_tokens` (free) and admits it against
the whole budget only within the bound. A resumed review needs one
worst-case call plus the reserve left.

## 6. Operations

- **Config:** `config/columba.yaml` (no secrets): cap, thresholds, repo
  allowlist, base branches, roster team, bot allowlist, mode (dry-run /
  replay / live), concurrency, retention days, price table, estimate
  coefficients. Secrets in an environment file on the machine, never in git.
- **Refresh** (FR41, FR45): before it claims anything, and only when no
  review runs, the controller rebuilds a review image older than a day and
  syncs an older Odoo stack (§4).
- **Alerts** (FR38, FR46): in live mode, issues in this repo, written by the
  controller, never containing infrastructure details or anonymized data; a
  local file in the other modes. The spend alert is raised once a month. An
  environment problem (`columba/controller/incidents.py`) has one open issue
  at a time and opens a new one if it comes back after that. A stopped
  controller raises none, so it leaves the time of its last successful poll in
  an issue, and an hourly workflow of this repo (`columba/last_poll.py`) opens
  an alert when that time is more than 2 h old (story 9.3).
- **Capacity** (FR46): per review, queue wait, run time, peak CPU, memory and
  disk; an alert issue when waits pass one working day.
- **Deploy:** containers on the dedicated machine (controller, PostgreSQL,
  review image). The machine-specific setup lives in the confidential
  infrastructure repo.
- **Local mirror:** the same compose stack runs on a developer's Mac under
  OrbStack for building and debugging. Images are built for `linux/amd64`
  (the dedicated machine's architecture; Odoo's PDF tool and Google Chrome
  have no Linux arm64 build) and run under Rosetta. Only the config differs
  (concurrency, secrets, repo allowlist).

## 7. Repository layout

```
columba/           Python package, the `columba` command
  controller/      poller, eligibility, admission, queue, proxy, companions,
                   environment, template import, report, publisher, retention
  runner/          entry point inside the review container: the live
                   session, bring-up, checkpoint watcher, odoo-env
  agents/          orchestrator, code reviewer, second opinion, E2E tester
  schemas/         findings, notes, e2e, environment, records, checkpoint
images/review/     review image
deploy/            compose.yaml for columba-pg
config/            columba.yaml
tests/
docs/              prd, design, adr, stories, operations
.github/workflows/ the outside check that Columba still polls
```

## 8. E1 build plan — a review on a test PR

Setup the maintainer does once: create the GitHub App (Contents, Pull requests, Checks,
Issues read/write as scoped in NFR5; organization Members read), install it on
the pilot, on columba-noachi and on the repos of the Odoo stack the agents
must read (private ones included); create the roster team; a Docker host on the
dedicated machine; an Anthropic workspace with a spend limit and its key; a
Context7 key.

| Story | Done when |
|---|---|
| 1.1 Skeleton: package, config loader, SQLite schema, App auth with scoped tokens, `dry-run` mode (FR36, FR37) | `columba poll --once` lists the pilot's eligible heads and writes nothing to GitHub |
| 1.2 Eligibility (FR1, FR2, FR3) | tests cover outsider, bot, draft, wrong base, unreadable membership, head pushed by a non-employee |
| 1.3 Publisher (FR4–FR6, FR9, FR12, FR43) | on a test PR: one started comment, one live check, one `COMMENT` review per head, still one after a controller restart; the guard blocks a planted e-mail address |
| 1.4 Agent environment (FR14, FR15, FR17, FR41, FR42, FR44, FR45) | a test PR gets an agent-written code review; no key that can post or spend exists in the container; two reviews run side by side and a third queues |
| 1.5 Spend (FR32–FR35) | the ledger matches Anthropic's usage for the test PRs; low funds defer a review; the 20% gate waits for `/columba go`; a runaway stops at 3× |

Everything else follows the PRD's epics E2–E6, in order.

## 9. To verify while building

- The Agent SDK options named above, against the version installed (use
  `find-docs`; the API moves).
- Which endpoints Claude Code needs besides `/v1/messages` behind
  `ANTHROPIC_BASE_URL`.
- Fresh-install time of the pilot's modules on the dedicated machine.
