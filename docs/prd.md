# Columba Noachi — PRD

_What v1 must do. The FR and NFR numbers are cited in the design, the code
and the tests; how it is built is in `docs/design.md`. Decisions that changed
this document are in the Decisions Log at the end, newest first. **[H]**
marks a default or assumption still to be confirmed, **[E]** a measured
fact. No infrastructure details in this repo (see AGENTS.md)._

## Goals & context

- **G1 — Every eligible PR gets a full review with nobody launching agents.**
  Code review plus end-to-end tests, posted on the PR.
- **G2 — Better than the team's hand-launched reviews today.** Reviewers
  launch agents and E2E by hand from their own workspace (design.md,
  Context). v1 must find what they find, test more than they would by hand,
  and run on its own; nothing ships without E2E. Go-live check: 3 past pilot
  PRs the maintainer reviewed, adjust, then judge on live PRs.
- **G3 — Safe on public repos.** Employees only, one trust boundary, nothing
  from the anonymized DB on GitHub.
- **G4 — Inside the monthly API cap, never a half review.**
- **G5 — Odoo- and Compassion-aware.** Odoo 18 conventions, the repo's own
  agent docs, multi-company and shared-module impact.
- **G6 — Cheap to build and run.** ≤4 h/week of the maintainer while building,
  ≤1 h/week once running; the IT team's agents maintain it from this repo.

## Functional requirements

### Trigger and eligibility

- **FR1** — Columba watches the repos on its allowlist (v1:
  `CompassionCH/compassion-website`) and starts work when a PR becomes
  eligible (FR2) or an eligible PR gets a new head.
- **FR2** — Columba works on a PR only if its author is in the employee roster
  (a GitHub team, read through the API on every run), the PR is open and ready
  for review, and its base is an approved branch (v1: `18.0`). A draft counts
  as ready while it has one of its repo's `draft_labels` (`on-stage` on the
  pilot: its code is being tested on stage and barely moves). The review never
  looks at `stage`: it runs on the base branch's tip at the moment it is first
  claimed; the branch advancing afterwards changes nothing, while a PR that
  targets another branch is triaged and reviewed again. Bots are refused
  unless allowlisted. If membership can't be read, Columba does nothing. An
  ineligible PR gets no model call and no comment. A head whose review was
  cancelled because its PR was not eligible is queued again once it is: an
  interrupted review goes on with the money it had, and nothing reviewed is
  reviewed twice.
- **FR3** — Columba runs PR code (any E2E) only if, on top of FR2, the latest
  push of that exact repo, branch and head SHA came from a roster member; it
  re-checks this before starting E2E and again before publishing. Neither
  check asks that the base branch stood still. The push that proved the head
  at launch is kept with the job. A review published after newer commits
  (FR11) needs its author and that pusher still on the roster, and the PR's
  current head, on the same branch, proven by its own push.

### What the PR receives

- **FR4** — A waiting head has only its check: when its review can start, then
  its place in the queue or the budget it waits for. When the review starts,
  or when an approver must release it, Columba posts one comment naming the
  head SHA. It edits that same comment from then on (paused, waiting again,
  superseded by a newer head, finished) and never deletes it. A head queued
  again after its review had ended gets a new check, and its comment is edited
  again.
- **FR5** — Columba publishes one final `COMMENT` review per completed head.
  It never approves, never uses GitHub's "request changes" state, and never
  merges; the pilot branch already requires one human approval to merge.
- **FR6** — The review opens with one plain verdict line: the verdict
  ("Changes requested", "Fixes recommended" or "No blocking issues", or
  "No verdict" and why) on the short head SHA, with the count of findings
  per level; an unfinished review says so and why on the same line. A delta
  review's "Since the last review" or the reason for a full review may
  follow it: the counts, then only the previous findings that are fixed,
  were declined (with the team's reason, paraphrased) or no longer apply. A finding still present stands once, under Findings,
  marked as such; when its earlier inline comment is confirmed on this PR,
  the line links to it and the comment is not posted again. "Human review
  needed before merge" lists what needs a person as plain bullets, one action each and without tags: decisions (with
  legacy items without a kind), questions, the flows at risk that nobody
  tested (what to try, also for a declared check without a clear result
  that is not a test) and an unfinished review's work left. A not-tested or
  left entry linked to an open required check through its `required_check`
  stands for it; any other entry stays its own item. The critical paths of
  `review.human_needed` are one line naming what the PR touches. What only
  Columba can repair or run again (its environment, a failure the base
  shows too, module tests without a clear result) is in the test
  environment's details of FR7, never here; when nothing else is asked and
  such a check is open, the one item is to decide whether to merge without
  it. Agent text there is cut after a whole sentence, never inside a word; the whole text goes to the collapsed
  block, also when the review is shortened to fit. Shortening to fit
  GitHub's size limit cuts human items only when they alone exceed it. When there is nothing, the review shows "No human
  review needed before merge." Typed deployment instructions appear as
  plain bullets under "Deploy" immediately after the human section, with
  the heading shown only when steps exist. "Findings" groups the findings
  under Must fix, Should fix and Suggestions (the levels of the team's
  `code-rules`, empty groups left out), one plain bullet each with its
  file and lines, a case failing because of the PR that no finding cites
  among the Should fix, then the collapsed block of FR7. A hidden marker
  `<!-- columba:human=yes|no -->`, just before the head marker, records
  whether the human section has items. Deployment alone leaves the marker
  at `no`. Each finding says what is wrong, why (the convention, rule
  or risk), and how to fix it, with file and line, in its inline comment
  (collapsed under its line when it is on no line of the diff). The body,
  its collapsed blocks and its inline comments use plain typography: no
  emojis, middle dots, dashes as separators, check or cross marks, or bold
  labels before text, also in the agent's and archived prose, which the
  controller normalizes outside code spans and URLs; no mentions, links or
  images produced by the model;
  the reviewer's summary never states the verdict.
- **FR7** — The review ends with one collapsed "Agent details" block whose
  title counts the end-to-end checks by outcome and cause. It holds the
  reviewer's summary; the whole text of human items the human section
  shortened or merged; the cases failing because of the PR, in full with
  their steps; the other cases, one plain sentence each where the data
  allows; the environment (head SHA, each database's state, the anonymized
  copy's age and copy state, the companion PRs at their pinned commits, the
  deploy orders tried, the required checks without a clear result and the
  reviewer's notes on the environment); and the expected impact per
  instance. Each case gives its kind (test, browser, shell, script, upgrade, deploy order),
  database (anonymized copy or scratch), code profile and company context;
  outcome (pass, fail, blocked) or "not applicable" with the reason; and
  which database state a result proved (the copy's or a fresh install's).
  What was not tested, and why, is an item of the human section (E7, ADR
  0011).
- **FR8** — The verdict follows the most severe finding: a Must fix gives
  "Changes requested", a Should fix "Fixes recommended", suggestions only
  or no finding "No blocking issues". A case that fails because of the PR
  takes the severity of the most severe finding that cites it, Should fix
  when none does. "Fixes recommended"
  and "No blocking issues" require full coverage and every required check
  answered: the controller's own (each changed module's own tests, or a
  browser case covering it) and those the reviewer declared at its static
  checkpoint, before their results existed; a declared check is never
  withdrawn. A Must fix is enough for "Changes requested", and in a
  finished review a case that fails because of the PR, with Should fix as
  its own severity, is enough for "Fixes recommended"; another finding's
  severity never combines with it. If a required check is missing, blocked,
  interrupted or failed with an unknown cause, if no database was brought
  up, or if the review is unfinished, Columba publishes no verdict and says
  why. A failure the base comparison shows is not the PR's is reported and
  does not withhold the verdict. For a test this is read from the records:
  the same method failing the same way at the base on the same database,
  whether or not a case cites it or the reviewer left its cause unknown. A
  later pass never clears a failure. When the records show that only
  Columba's test environment kept the open checks from running, the verdict
  line says so, and that nothing found blocks the merge when nothing else
  is open.
- **FR9** — Nothing copied from the anonymized DB reaches GitHub: not in
  reviews, comments, alert issues, logs or artifacts. The reviewer is told
  never to copy a value read from a database into its result files (counts,
  model, field and module names and invented examples only); every string
  it writes passes the identifier guard, which also matches exactly every
  secret the controller generated for the review, and a hit holds the
  result on the machine. Screenshots, logs and transcripts never reach
  GitHub. Before posting a review, the controller holds it locally if its
  prose or its rendered text contains a complete personal name (a partner
  who is a person, a child, in either order) or a street or post-box line
  with its number taken from any copy the review was given, unless the
  phrase is public already in the repository. The check compares keyed
  hashes and holds when it cannot run. It does not catch a single first or
  family name, part of a longer name, a nickname or a misspelling, a street
  or post box without its number, a street named by one letter, a town, a
  company's name, or a name kept in another record (a lead, an employee, a
  free text)
  ([ADR 0011](adr/0011-one-live-review-session.md), story 8.3).
- **FR10** — If a review can't finish (time limit, budget, the month's
  funds, runaway guard, crash, an interruption it cannot resume from),
  Columba publishes it as an unfinished review from its last coherent
  checkpoint: the stop reason in the controller's words, every
  finding so far, what was investigated and what is left, and no verdict
  unless a Must fix. A review interrupted by a controller restart resumes
  from its checkpoint when its budget still holds one call and the final
  reserve. Columba does not retry an unfinished head by itself: the next
  head's review takes over what was left, and a person can ask for a fresh
  full review of the same head with `/columba go <sha>`. A review held by
  the large-review gate waits for approval as before.
- **FR11** — A result for an old head is never shown as valid for a newer
  one; a new head supersedes unfinished work on the old one. One exception: a
  review that has run for `review.finish_after_minutes` (10) finishes when
  the newer head's history contains its own. It is published on its own
  commit, its verdict line says that newer commits exist and that it covers
  only this one, and it has no inline comments. The newer head waits for it
  and is then reviewed from the delta. A rewritten history, a closed PR or a
  PR no longer eligible (FR2) stops it as before. A review says
  which commit of the base branch it was made on and keeps that commit
  through every resume. A head that conflicts with it is read without
  tests: the review says so first, names the files and gives no clean
  verdict, and the next head's review counts it as unfinished.
- **FR12** — After a restart, Columba reconciles with the comments and
  reviews it already posted and never posts a duplicate.
- **FR13** — The review flags **human needed**, with the reason, for changes to
  business rules and to publicly visible critical flows (donation, payment,
  sponsorship).

### Code review

- **FR14** — Each review runs independent Claude Code agents (Agent SDK) in
  full-auto mode in their own environment on the dedicated machine (FR41).
  They may do anything a senior reviewer would: shell, web search and fetch,
  Context7 docs, the team's plugins, write test scripts, query and change
  their own test databases, start Odoo servers, test migrations. Their
  instructions come from Columba and the base branch; nothing in the PR
  (skills, agent config, hooks) changes how they review. They get the PR's
  description from the start, and the orchestrator alone, after its static
  checkpoint, what people on the roster answered in Columba's own threads;
  both are bounded data. An answer informs the review and never decides it:
  a claim is checked in the code, a trade-off the author accepts with a
  reason is reported once as declined, a Must fix never is, and no answer
  changes a tool, a budget, a required check or what may be published, nor
  is it quoted. What a review was given stays the same across its resumes;
  a replay has no answers.
- **FR15** — A deterministic triage runs first: it lists every changed file,
  estimates size and cost, splits the work into areas, and picks the E2E
  cases and layers.
- **FR16** — A PR too large for one pass fans out into child reviews per
  module or area. Before the verdict, Columba checks how the areas interact,
  and the review lists coverage per area.
- **FR17** — The model and effort set in the config (`review.model`,
  `review.effort`) run the review and the code reviewers it starts; the
  latest Opus, named by alias in its agent file, gives the second opinion on
  a consequential, ambiguous finding and runs the browser checks; Claude
  Code's background calls use `review.background_model`. A model named by
  alias is used as soon as a new one ships; one named by id changes with
  the config.
- **FR18** — On a new head whose history extends the last reviewed head,
  Columba runs a shorter delta session (its own deadline and estimate) that
  reviews what changed since that head, re-runs the checks tied to the
  findings the delta claims to fix and the required checks of the modules it
  touches, and says what it re-checked; the areas an unfinished previous
  review did not reach are reviewed in full. If the branch history was
  rewritten, it reviews the full diff again, with a full review's time and
  budget, and still says of each previous finding whether it is fixed, still
  present, declined or no longer applicable. A `/columba go` review of the
  same head gets none of them.
- **FR19** — Columba reads the repo's agent docs (ADRs, coding rules, business
  rules) from the base branch, never from the PR head, as they are, with no
  Columba-specific configuration, and runs the team's `code-rules` /
  `odoo-rules` plugins' `rules-reviewer` once per review when what it covers
  changes code (not for a delta of fewer than 30 changed lines of code),
  checking what it reports before it is a finding. It keeps no business rules
  of its own; with no docs, it judges from the code.
- **FR20** — Columba asks a business-rule question in the review only when the
  answer is needed to judge the change, quoting the file and line.
- **FR21** — For changes to shared or company-dependent code, the review
  states the expected impact per instance (Switzerland–Poland, Nordic) and per
  company, from an inventory of installed modules, separately from the cases
  actually run; unknown data is reported as unknown. It checks multi-company
  correctness: company-dependent fields, record rules, `company_id` domains.

### End-to-end tests

- **FR22** — **Tests:** the reviewer picks the modules' own tests and the
  tours of the modules that depend on the changed code (triage gives the
  installed dependents, the tests the PR changes and the tours whose steps it
  edits), pertinent tests only, and runs them through `odoo-env test`. The
  outcome of each test method comes from Odoo's log, recorded by `odoo-env`,
  never from the agent. A PR that edits a tour's own assertions is
  flagged.
- **FR23** — Each review gets two databases: a clone of the anonymized
  copy, brought to the PR's base and upgraded with the PR's code
  (production's path), and a scratch database where only the changed
  modules and their dependencies are installed from nothing, with scripted
  fixtures (replays, new modules, a copy that cannot catch up, deploy
  orders, migration rehearsals from the base). A review says which database
  state each result proved.
- **FR24** — Tests run locally on the dedicated machine through
  `odoo-env` (no GitHub Actions, no Actions token, no test logs on GitHub),
  with explicit test selection and per-method results.
- **FR25** — **Agent-driven layer, on every PR:** the reviewer decides
  what to test: what the PR affects, across modules, dependencies, companion
  PRs and edge cases, where pertinent, without over-testing. It queries and
  changes its own databases (shell scripts, upgrades, deploy orders), and an
  E2E tester subagent drives the flow in a real browser (`agent-browser`)
  after checking that the server answers for the database and website the
  scenario names. Each case is reported in one line with what it checked.
- **FR26** — E2E of shared or company-dependent code runs in each relevant
  company context of the Switzerland–Poland instance: a user limited to each
  company, a user allowed both with each company active in turn, and a donor
  of one company on the other company's website. The report names the
  contexts that ran; Nordic is reported "untested".
- **FR27** — E2E never reaches a production system. Test databases (scratch
  and the anonymized copy) are staging databases: the payment provider is its
  staging system, as on the team's dev databases, on both datasets;
  anonymized data may reach staging systems. Crons and queued jobs are off
  before the first boot and after every upgrade. Every integration with a
  staging system uses it, Compassion's Connect API included;
  only an integration with no staging system is stubbed.
- **FR28** — Dropped 2026-12-17 (number kept): draft tour tests written from
  the agent's checks. Never built, and no review needed them.

### Anonymized database

- **FR29** — Weekly, on the trusted side, a job builds an anonymized copy of
  the Switzerland–Poland DB with the team's anonymizer plus a CI profile. It
  promotes the copy only if the audit passes **and** a separate check of the
  restored copy finds none of the known gaps (production credentials or
  endpoints in system parameters, derived donor views, residual identifiers)
  and its integrations point at staging systems. A planted
  forbidden value must make the check fail, and a schema change the CI profile
  doesn't cover blocks promotion. On failure the last approved copy stays in
  use and its age is reported.
- **FR30** — E2E on the anonymized copy stops when the approved copy is older
  than 4 weeks.
- **FR31** — Every review gets its own databases (a clone of the
  anonymized copy and an empty scratch database), destroyed afterwards;
  the agents have full access to their own databases and none to other
  reviews' databases.

### Spend

- **FR32** — Every model call is recorded in a spend ledger. Before work on a
  head starts, Columba reserves its estimated cost (children, retries and the
  final pass included) and admits it only if settled spend + open
  reservations + this reservation stays under 95% of the monthly cap. Each
  call's maximum cost is covered before it is sent; if the reservation runs
  short, the work checkpoints (FR10).
- **FR33** — Columba alerts when the month's spend reaches 75% of the cap.
- **FR34** — A review estimated above 20% of the monthly cap waits for an
  approver's OK: a comment from an account in `github.gate_approvers` on that
  PR, for that head.
- **FR35** — A runaway guard stops a run that costs more than 3× its estimate
  [H] (default) and checkpoints it.
- **FR36** — The monthly cap, thresholds, repo allowlist, roster team and mode
  are values in one config file; changing them needs no code change. The
  Anthropic workspace spend limit is set to match the cap.

### Running it

- **FR37** — Modes: **dry run** writes nothing to GitHub (no comments,
  reviews or issues) and saves reviews to local files; **replay** runs past PR
  revisions through the same logic locally, judging eligibility as it was at
  the time.
- **FR38** — Columba alerts when the anonymized-copy build fails, when a
  review's database does not come up for a reason other than the PR (even if
  its other database does), when the refresh of the Odoo stack or of the
  review image has failed for a day, when a review slot stays taken because
  its cleanup has not been confirmed for 30 minutes, when the roster can't be
  read, and at
  75% spend. An outside check alerts about Columba itself, at the first
  successful scheduled check that finds its recorded poll over 2 h old or
  missing. An environment problem has one open issue at a time, whatever the
  number of reviews it hits; if it comes back after its issue was closed, a
  new one is opened (story 8.5). Alerts are issues in the private columba-noachi repo,
  so the IT team sees them; the outside check is a scheduled workflow of that
  repo, which reads the time of the last successful poll the controller leaves
  there (story 9.3). Alerts carry no infrastructure details and nothing from
  the anonymized DB.
- **FR39** — Agent transcripts, E2E evidence (screenshots, logs, query
  results), review results and the spend ledger are kept 1 year on the
  machine by default (config), then deleted. Claude Code's own 30-day
  transcript cleanup is overridden.
- **FR40** — Work on a PR stops when it is merged or closed.

### Agent environment

- **FR41** — A review's environment holds: the PR at base and head; the full
  Odoo 18 stack the pilot runs with (Odoo at production's pin when one is
  set, Compassion and OCA addons at the tips of the stack's branch, synced
  again when older than `e2e.stack_max_age_hours`, 12 h; the review says how
  old it was); a read-only GitHub token for the organization's repos;
  a Context7 API key; open web access; the shared database server. It holds no
  GitHub write token and no Anthropic key: model calls go through Columba's
  metering proxy, and Columba posts. No sudo unless a task needs it.
- **FR42** — Agents never wait for a human: no permission prompt, no
  approval question; anything they can't do is reported as blocked in the
  review.
- **FR43** — While a review runs, the PR shows a GitHub check ("Columba
  review") updated about every minute with its steps, the time each took, what
  runs now and the last activity, in the controller's fixed words only (story
  9.4); it ends with the verdict. The full agent transcripts stay on the machine, readable by the
  IT team, kept per FR39. While queued, the check shows the queue position.
  Step names carry nothing from the anonymized DB.
- **FR44** — Reviews share one database server and run at most N at a time
  (config; 1 on the current machine [H]); further reviews wait in a queue, newest head
  first per PR. A head may start `review.settle_minutes` (20) after the push
  that brought it, without holding back those behind it; a resume and a
  `/columba go` rerun do not wait. A slot is freed only when the review's
  cleanup is confirmed: an unconfirmed one is tried again on every iteration
  and raises an alert after 30 minutes. No deadline makes waiting acceptable.
- **FR45** — Claude Code, its plugins and the agents' tools update
  automatically (at least daily [H]); every review records the tool versions
  and models it used. Spend is priced per model from a price table in config;
  a model not yet in the table is priced as the most expensive known model
  until it is added.
- **FR46** — Columba records, per review, its queue wait and run time. When
  queue waits pass one working day, it opens an alert issue with those
  figures, so a bigger machine can be justified (the alert is built with the
  second repo, E11). Peak CPU, memory and disk use are not recorded (dropped
  2026-12-17).

## Non-functional requirements

- **NFR1 — Spend.** Monthly Anthropic spend never exceeds the cap (300 USD
  since 2026-12-10, config). Alert at 75%, admission stops at 95%.
- **NFR2 — Speed.** The head's check within 5 minutes of the trigger [H]
  (default), saying when its review can start; the comment when it starts.
  No deadline for the full review: it is useful until the PR is
  merged.
- **NFR3 — Volume.** ≈24 merged PRs per 30 days on the pilot (87 merged
  2026-08-01 → 2026-11-18), plus unmerged PRs and repeated heads, not yet
  measured. [E] (GitHub search, 2026-11-18)
- **NFR4 — Availability.** Best effort, no guarantee; an alert at the first
  successful scheduled check that finds the recorded poll over 2 h old or
  missing (FR38). The record can be half an hour behind the last poll, and
  GitHub can run the check late.
- **NFR5 — Security.** Zero Columba secrets or workflows in source repos.
  GitHub access only through App installation tokens (1-hour lifetime): the
  reader has Contents, Pull requests and Members read (agents get a read-only
  token); the publisher has Pull requests and Checks write on the pilot, plus
  Issues write on columba-noachi for alerts. No Actions token; the outside
  check (FR38) runs on its own workflow token, with no secret. The GitHub
  App keys and the Anthropic key are never in the agents' environment. The
  dedicated machine has no route to production systems or the internal
  network; the open web is reachable.
- **NFR6 — Data.** Anonymized-DB content goes to Anthropic through the
  Messages API (never Managed Agents or the Files API) and to staging
  systems; never to GitHub or production. Accepted risk: an agent with open
  web access could put some in a web request. Transcripts, evidence and
  ledger kept 1 year (config).
- **NFR7 — Publishing correctness.** Exactly one started comment and at most
  one final review per head; zero model calls for ineligible PRs.
- **NFR8 — Freshness.** Anonymized copy rebuilt weekly; never used when older
  than 4 weeks.
- **NFR9 — People's time.** ≤4 h/week of the maintainer while building,
  ≤1 h/week once running [H] accepted risk; second maintainers: the IT team, through this
  repo's docs.
- **NFR10 — Confidentiality.** No infrastructure details in this repo.

## Epic list

Build order. Nothing is live on real PRs before E6: until then
Columba reviews only the maintainer's listed test PRs, live (Decisions Log
2026-11-23; real PRs are no longer dry-run reviewed). A
real browser result arrives in E2, before the code review is complete.
If time runs short, cut first: the draft tour tests (FR28), then the
per-instance module inventory (FR21; reviews still flag shared-module impact
from the code).

1. **E1 — Walking skeleton: a code review on a test PR.** The maintainer opens
   a test PR
   on the pilot and gets a started comment and a review.
   1.1 GitHub App and controller skeleton, config file, dry-run mode (FR36,
   FR37) · 1.2 Polling, roster and eligibility (FR1, FR2) · 1.3 Publisher:
   started comment, live check, one review per head, reconciliation (FR4,
   FR5, FR6, FR9, FR12, FR43) · 1.4 Review agent environment, metering proxy,
   full-auto Claude Code, auto-update, triage (FR14, FR15, FR17, FR41, FR42,
   FR44, FR45) ·
   1.5 Spend ledger, admission, large-review gate (FR32–FR35).
2. **E2 — First E2E: one tour and one browser check on fixture data.** The
   test PR's review shows the donation tour's result and a browser check of
   the checkout. 2.1 Adopt `tours.yml` as a local runner: test selection,
   per-case results (FR22, FR24) · 2.2 Fixture DB on the shared database
   server, push check (FR3, FR23, FR31) ·
   2.3 One browser check of checkout with the staging payment provider
   (FR25, FR27) ·
   2.4 E2E section and verdict rule (FR7, FR8).
3. **E3 — Complete code review.** Large PRs, new heads, docs, multi-company.
   3.1 Fan-out with cross-area check (FR16) · 3.2 Checkpoint, resume,
   supersede (FR10, FR11) · 3.3 Delta reviews (FR18) · 3.4 Agent docs from
   the base branch, rule questions (FR19, FR20) · 3.5 Module inventory and
   multi-company impact (FR21) · 3.6 Human-needed flag (FR13).
4. **E4 — Anonymized copy.** 4.1 Fix the anonymizer's audit exit code
   (`CompassionCH/tools`) · 4.2 CI profile closing the known gaps · 4.3 Weekly
   build, separate check, planted value, schema block, age (FR29, FR30) ·
   4.4 Per-run clone, read-only user, crons and jobs off, staging wiring
   (FR27, FR31).
5. **E5 — Complete E2E.** 5.1 Case selection by affected flow across modules
   (FR22) · 5.2 Scripted and browser E2E on the clone (FR23, FR25) ·
   5.3 Company contexts (FR26) · 5.4 Draft tour tests (FR28).
6. **E6 — Go live on compassion-website.** 6.1 Replay 3 past pilot PRs the
   maintainer reviewed (e.g. CompassionCH/compassion-website#443): Columba
   raises the blocking issues found then and runs at least one useful test
   that review didn't; cost per PR noted; adjust if needed (FR37) · 6.2 Switch to live, judge on
   live PRs; alerts; retention; capacity figures (FR38, FR39, FR40, FR46) · 6.3 Close the per-repo
   dispatcher PRs CompassionCH/compassion-switzerland#1827 and
   CompassionCH/compassion-modules#2159 (a human).
7. **E7 — One live review session, built before E6's go-live** (Decisions
   Log 2026-12-02 and 2026-12-03, ADR 0011). 7.2 The review environment:
   two databases, one role (FR23, FR31) · 7.3 Companion PRs · 7.4a, 7.4b
   `odoo-env`: databases, servers and tests (FR22, FR24, FR25) · 7.5 One
   session, checkpoints, final turn (FR10, FR18) · 7.6 Results, verdict,
   unfinished review, guard (FR7, FR8, FR9) · 7.7 Prompts · 7.8 Dead code ·
   7.9 Retention (FR39).
8. **E8 — What the first live week taught.** Done 2026-12-16
   ([stories](stories/README.md)).
9. **E9 — Finish v1** (December 2026). 9.1 Review the drafts that are on
   stage (FR2) · 9.2 The team's rules plugins (FR19) · 9.3 An outside check
   that Columba still polls (FR38) · The repository made public.
10. **E10 — A fresh anonymized copy without anyone's help** (January 2027):
   what is left of E4 (FR29, FR30). The copy in use is refused from
   2027-02-09; reviews then run on a fresh database only.
11. **E11 — Cheaper reviews, then the other Odoo repositories** (from
   February 2027). First the savings the December cost audit points to, each
   measured on replays: fewer turns spent waiting, a cheaper model for small
   low-risk changes. Then compassion-switzerland, compassion-modules,
   compassion-accounting and compassion-nordic, one at a time through
   `live_prs`.
12. **E12 — Nordic, and a verdict that counts towards merging** (2027). An
   anonymized Nordic copy with its Enterprise setup (FR26) · Columba's
   verdict as a condition to merge, then merging low-risk changes without a
   person. The first step there is a human section that is empty when nothing
   needs a person: all the reviews that record it so far asked for one.

## Out of scope (v1 anti-scope)

- **Approving or merging.** Self-merge is the long-term direction, not v1.
- **`/columba review` on outsiders' PRs.**
- **Repos other than compassion-website.** They come with E11.
- **Nordic E2E.** It needs its own anonymized DB and the Enterprise setup
  (E12); until then reviews mark Nordic "untested".
- **A static-only release or fallback.** Nothing ships without E2E.
- **Columba-owned business rules.**
- **Anything about Greptile.** It is managed separately.
- **Webhooks.** Polling first.
- **Automating the manual layer.** Humans keep testing "human needed" PRs;
  Columba hands over what it tested.
- **Screenshots on GitHub.** No official API to attach images, and they could
  show anonymized data.
- **Metrics dashboards, success or kill criteria.**

## Open Questions

- [ ] Anthropic credit renewal date and workspace spend cap (the
  maintainer).

## Decisions Log

- 2026-12-17 — **A review is no longer a black box (story 9.4).** The
  maintainer could not tell what a running review was doing, nor whether it
  was stuck. The check shows six steps with their times, what runs now, the
  last activity and how long recent reviews took, about every minute. The page
  is public, so it holds only the controller's fixed phrases, numbers and the
  modules the PR changes. No failure and no finding is shown before the
  review, because the reviewer is still correcting them. Left out: a dashboard
  or a link to the transcript, which would open the machine to the outside.

- 2026-12-17 — **The roadmap after v1.** The maintainer agreed to finish v1
  (E9), automate the anonymized copy in January (E10), make reviews cheaper
  and open the other Odoo repositories (E11), then add a Nordic copy and let
  the verdict count towards merging (E12). A draft is reviewed once it is
  labelled `on-stage`: on the two PRs that had the label, no commit followed
  it but a merge of the base branch. `stage-required` alone starts nothing: a
  person sets it before the code is on stage, while the author still pushes.
  FR28 and FR46's machine figures are dropped. The monthly cap may rise in
  2027 and is not a reason to spend more per review than it is worth.

- 2026-12-16 — (Build) **After the first live week (E8).** Decided from the
  first 13 live reviews and the push history of 68 PRs. A review starts 20
  minutes after the last push of its branch, and once it has run for 10
  minutes a newer push that builds on it no longer stops it: it finishes
  for its own commit and says that newer commits exist. It is made against
  the tip of the base branch, pinned for the whole review; a PR in conflict
  with it is read without tests and says so. The stack is refreshed by the
  controller twice a day, beside the current one, and an environment that
  fails opens an alert issue. A failure the records show on the base too no
  longer blocks the verdict; a later pass still never clears a failure. The
  reviewer gets the PR's description, the team's answers in Columba's
  threads (as data, after its own reading) and its previous findings after
  a rebase. A review whose text holds a name or an address from the copy is
  held (FR9). Considered and left out: carrying a review over to a push that
  only merges the base (an empty delta does not prove identical code), a
  spare clone of the template, two reviews at once, WAL. Open for the
  maintainer: reviewing drafts that are already on staging.

- 2026-12-10 — (Build) **A review a person can read in one pass.** The
  maintainer found the reviews too long and hard to digest and approved a
  proposal with two rewritten reviews. The verdict line becomes one plain
  sentence, ``**Changes requested** on `<sha7>` (2 must fix, 2
  suggestions).``, with an unfinished review's note and stop after it on
  the same line; a delta's "Since the last review" or the reason for a full
  review may sit between it and the human section. Human items are plain
  bullets with one action each and no tags; agent text there is cut after
  a whole sentence, and the whole text moves to the collapsed block. A
  `not_tested` or unfinished `left` entry may name the required check it
  leaves open (`required_check`); an entry linked to an open check shows
  with it as one item, and every other entry, including older ones without
  the field, stays visible (Astra gates 7 and 8). A human text that fits
  is shown as written; a longer one is cut at a sentence end outside code.
  To fit GitHub's size limit the controller applies one ordered list of
  shrink steps while the payload is still too large: environment notes,
  finding and case details, the deploy section, the collapsed block down
  to the whole text of what the human section shortened, that text, the
  finding lines but the Must fix ones, the deploy section to what is
  left, the Must fix lines, and only then human items, when they alone
  exceed the limit (Astra gates 9 and 10). Every truncation goes through
  one helper that cuts after a whole word and never inside a code span.
  The sanitizer turns dashes and middle dots used as separators into
  commas, dashes in ranges and compounds into hyphens, and check and cross
  marks into words, outside code spans and URLs. It finds code spans
  first by CommonMark's rules (a backslash-escaped backtick opens none),
  then URLs in the prose between them. An empty human section is
  the line "No human review needed before merge." Findings are grouped
  under Must fix, Should fix and Suggestions. The collapsed block is titled
  "Agent details: N checks (...)" in plain words, its cases are plain
  sentences, and the whole body, its collapsed blocks and the inline
  comments drop middle dots, dashes as separators, check and cross marks
  and bold labels before text; the footer separates its parts with commas.
  What is reported, the verdict rule, the data rules and the hidden markers
  are unchanged; `unfinished_review` reads both the new verdict line and
  the headline posted before.

- 2026-12-09 — (Build, layout revised 2026-12-10) **Human review,
  deployment and findings.** After the verdict, "Human review needed
  before merge" holds decisions, manual tests, required checks to rerun
  and unfinished work, or one line saying nothing is needed. Legacy
  `human_needed` items without a kind stay there with the Review tag.
  Agents often deploy, so typed deployment instructions appear as plain
  bullets under "Deploy" when present. "Findings" follows with the findings
  and collapsed blocks, which hold the test environment details. The hidden
  `<!-- columba:human=yes|no -->` marker records whether the human section
  has items and sits before the head marker at the end. A failing case
  takes the severity of the findings that cite it. An archive with no
  stored verdict is finalized by the rule it was posted under. Environment
  notes share one size allowance and are cut first when fitting the review.

- 2026-12-09 — (Build) **The verdict follows the most severe finding,
  and the review is laid out for the merge decision.** Posted reviews
  said "Changes requested" while the reviewer's summary said no issue was
  blocking: the controller requested changes for any case failing because
  of the PR, the reviewer judged by severity. The maintainer decided that
  the verdict follows the most severe finding: Must fix gives "Changes
  requested", Should fix only "Fixes recommended", suggestions only or
  none "No blocking issues". A case failing because of the PR that no
  finding cites counts as a Should fix; in a finished review such a case
  still gives a verdict while a check is open, now "Fixes recommended".
  The other outcomes without a verdict are unchanged. The check run
  fails only on "Changes requested"; "Fixes recommended" ends it neutral,
  like no verdict, its title telling them apart. The controller owns the
  verdict: the reviewer's summary never states one. The body, in order:
  the verdict line with the count per level and one line on what the
  tests ran on (a problem of Columba's environment is said there once);
  one "Before merging" checklist, merging the old "Human review needed"
  and "Still for a human tester" lists, each item tagged Decision, Deploy
  (`human_needed` by its new `kind`) or Manual test (`not_tested`), and
  `human_needed` of kind `environment` moved to the environment's
  details; the findings, one line each; one collapsed block titled with
  the case counts, holding the summary, the cases failing because of the
  PR in full, the other cases in one line each, the environment and the
  expected impact. The footer and every hidden marker are unchanged.

- 2026-12-08 — (Build) **Go-live on compassion-website: every eligible PR,
  250 USD a month.** The maintainer lifted the listed-PRs rule. A repo's
  `live_prs` is now `all` or a list of PR numbers (kept for a staged
  rollout of another repo); compassion-website is `all`, so every PR that
  passes eligibility (roster push proof, not a draft, a watched base
  branch) gets a review on GitHub. The monthly cap is 250 USD. The money
  rules are unchanged: admission under the cap, the 75% alert, and
  `/columba go` for a review estimated above `gate_ratio` of the cap.
  A head Columba first sees, with no job in its state, whose finished
  Columba review is already on GitHub (another machine, or a lost state) is
  recorded as done without a launch, a spend or a post; a started comment
  or an unfinished review alone does not count.

- 2026-12-08 — (Build) **Counts measured on the anonymized copy are
  published as orders of magnitude.** Compassion publishes its volumes,
  but exact figures can still be sensitive in some contexts, so the
  review agents never write an exact count or amount measured on the
  copy (an invented example: "612 transactions in 30 days"); they say
  "none", "a few", "dozens", "hundreds", "about a thousand" or "tens of
  thousands". A conditional finding is still sized on the copy, by its
  magnitude. Counts from the code, the diff, tests and the agents' own
  fixtures stay exact.
- 2026-12-08 — (Build) **A replay sees the stack and its clones as of the
  reviewed commit's date.** The acceptance replay of #419 saw fixes merged
  after the reviewed commit, in the synced stack and in its clones' refs.
  A replay now runs on its own copy of the stack, each tree at its last
  commit on the stack's branch at or before the reviewed commit's date (a
  pinned Odoo stays at its pin), and its clones keep nothing later than
  the reviewed commit. Its review says the date on a "Stack as of" line,
  and a companion's state on GitHub is the one it had at that date. Live
  reviews are unchanged.
- 2026-12-08 — (Build) **The ordinary session's output is capped at 32000
  tokens and calls are priced as forwarded.** `review.max_output_tokens`
  limits each ordinary call's output; the proxy lowers a larger request in
  the body it forwards, so it reserves what it sends, and prices a call at
  its counted input and that output. The final reserve also covers the
  largest call it refused, since the final turn resumes that conversation.
- 2026-12-08 — (Build) **The session waits for its running testers and is
  resumed while declared required checks are unresolved.** The #442
  acceptance replay ended with its browser tester on its first page. A
  session no longer ends while subagents or background tasks it started
  still run: it is told to wait (at most three times, background shells at
  most 15 minutes) and reads on until their results are used. A session
  that ends with time left and declared required checks still without a
  clear result is resumed with those checks named, at most twice. Neither
  happens once the wrap-up is due.
- 2026-12-08 — (Build) **A `/columba go` rerun is a full review.** The
  fresh review an approver asks for on an unfinished head is always a
  full review, even when the unfinished one was a delta, and whether a
  head was published unfinished is recorded as a flag on its job.

- 2026-12-03 — (Build) **No full demo database; the anonymized copy stays the
  main database.** A review clones the anonymized copy, brings it to the
  PR's base and upgrades it with the PR: the only path that shows
  production's real state. A scratch database, with only the changed modules
  and their dependencies installed, covers what the copy cannot: replays of
  old PRs, fresh installs of new modules, a copy that cannot catch up. A
  review says which database state it proved. The full demo database built
  from every production module is dropped (simpler, closer to a release).

- 2026-12-03 — (Build) **A fresh full review of an unfinished head, on
  request.** A review stopped before the end is published as unfinished and
  Columba does not retry that head by itself; the next push gets a review
  that takes over what was left. A person can also ask for a fresh full
  review of the same head with `/columba go <sha>`, which spends a new
  budget. The GitHub App is now installed on the tools repository, so
  companion pull requests there can be read.

- 2026-12-02 — (Build) **The live session's limits and what is never lost.**
  The reviewer works up to 60 minutes (target) with a hard stop at 120;
  Opus 5.5 high reviews, Sonnet reviews areas, Opus medium drives the
  browser. Its work is never lost: it keeps its findings and its
  investigation notes current as it goes, gets a final turn before the hard
  stop or the budget runs out, and a stopped review is published as
  unfinished with everything found so far, what was investigated and what
  is left (no verdict unless a Must fix). The agent creates no database
  beyond the three it is given; companion pull requests from outside the
  team are read, never run; the read-only GitHub token stays live during
  the session. Monthly budget at go-live: 250 USD; the per-review estimate
  comes from measured sessions. A hold on names and addresses from the
  copy was deferred. See FR9 and the 2026-12-10 amendment to ADR 0011
  for the current publication requirement.
- 2026-12-02 — (Build) **One live review session; no freeze.** The replay
  of three past pull requests showed that a reviewer who runs the code
  (scripts, the modules' tests, a real browser, on the anonymized copy and a
  fresh database) finds what a static review misses. Columba's review becomes
  one live session with full power on its databases from the start; the
  freeze of phase A before any data is seen is dropped. GitHub is protected
  by an instruction (never copy values from a database) and the publication
  guard. The maintainer accepts the residual risk: a leak would be an
  anonymizer gap to fix in `CompassionCH/tools`.
- 2026-12-02 — (Build) **Everything is allowed on staging Connect.**
  End-to-end tests may write to staging Connect (e-commerce holds and any
  other call); the staging proxy refuses nothing on that ground.
- 2026-12-02 — (Build) **E5 comes before the rest of E4.** E5 (complete
  end-to-end tests) is built next and takes from E4 the staging wiring
  (E4.4) and the cancelling of jobs queued during an upgrade. E4's import
  checks (wider credential and endpoint counts, schema block, planted value
  per build) wait for the automated dumps. E4.4's "read-only user" is
  dropped: each review already gets a throwaway clone it owns (FR31).
- 2026-12-02 — (Build) **Staging systems use staging credentials, payments
  always in test mode.** End-to-end tests reach staging Connect and the
  payment providers with the team's staging credentials.
  Some providers have one set of credentials for both test and live use,
  told apart only by test mode, so these credentials never reach the agent
  or its clone, and every payment provider runs in test mode, enforced by
  Columba, not only by the copy's settings.
- 2026-12-02 — (Build) **An older test copy is accepted until the dumps are
  automated.** The template from the 2026-11-11 dump stays in use past
  FR30's 28 days (`template_max_age_days: 90`); no fresh dump is made by
  hand. Automating anonymized dumps is complex and comes later, with E4.
- 2026-11-26 — (Build) **A review resumes only after an interruption, not
  after its money latch.** FR10 is narrowed: a review interrupted by a
  controller restart resumes from its checkpoint within the money it was
  already given (story 3.2); a review stopped by its runaway or funds latch
  stays paused until a newer head, because clearing the latch would undo
  the spending guard of story 1.5. Raised by the E3 milestone review.
- 2026-11-26 — (Build) **End-to-end tests run on the PR merged into its
  base branch.** The test copy is brought up to the base branch first, so
  the code under test must be the base plus the PR, as after a merge; a PR
  that does not merge cleanly gets no end-to-end tests, with the reason
  (story 2.8, after run 3 on the test PR served an older module than the
  database expected).
- 2026-11-26 — (Build) **Production deploys from the parent repos' pins.**
  Both instances run each submodule at the SHA its parent repo pins, so
  Columba's stack keeps following the parents' pins rather than each
  submodule's branch head.

- 2026-11-25 — (Build) **Record ids stay unchanged in the test
  copies.** Changed ids would break tests against staging Connect.
  Columba's own copy holds no Connect credentials (entry below) and phase B
  uses the fake Connect.
- 2026-11-25 — (Build) **Columba's own copy holds no staging Connect
  credentials.** A review agent can read its own clone, and no credential
  for an outside service may be readable there, so Columba's import wiring
  deletes the Connect key, client, secret and delivery-service key from its
  template; phase B uses the fake Connect. How E2E reaches staging Connect
  (FR27) is decided with E4.4.
- 2026-11-25 — (Build) **Columba's copy holds no payment provider API
  credentials either.** For the same reason, Columba's import wiring clears
  the payment providers' API credentials, whatever the copy holds; the
  staging payment provider for E2E (FR27) comes with E4.4.
- 2026-11-25 — (Build) **The anonymizer is the only place that cleans
  data.** Gaps found in the anonymized copy are fixed by PRs to the
  team's anonymizer (`CompassionCH/tools`), so the pipeline stays
  reproducible. Columba's import step only checks the result and fails
  closed, then wires the copy for tests (crons off, queued jobs cancelled,
  stored asset bundles cleared so pages render from the PR's code). Keep the
  map and geocoding keys; drop the push-notification credentials and
  device tokens (no staging push service) (the maintainer).
- 2026-11-25 — (Build) **Every review records how long each phase took.**
  Queue wait, clone, Odoo start and upgrade, each tour case, browser checks,
  the agent's code review and publication are stored with their duration and
  cost, so tests, models and budgets can be tuned from data (the maintainer).
- 2026-11-23 — (Build) **Preview on real PRs before E6.** After the E1
  acceptance, Columba posts code reviews (no E2E yet) on four open pilot PRs
  (compassion-website #448, #444, #440, #433), listed in `live_prs`, with
  Opus 5.5 at high effort; the maintainer tells the team it is the preview of a test
  phase. Other real PRs stay unreviewed until E6 (the 2026-11-23 rule below).
- 2026-11-23 — (Build) **Until go-live (E6) only the listed test PRs are
  reviewed.** The controller loop enqueues only heads of PRs in a repo's
  `live_prs`; real PRs get no dry-run review, so no money is spent on them
  before E6 (the maintainer). This replaces "dry-run mode on real PRs" in the Epic
  list. E6 lifts it together with the write restriction; the 3-PR replay
  (6.1) is its own path.
- 2026-11-19 — (Build) **FR32 reserves a review's whole budget, not only its
  estimate.** A review's proxy token may spend up to `runaway_factor` × its
  estimate (FR35), so admission reserves that whole budget, capped by the
  room left under the admission ratio; the running reviews can then never
  spend past 95% of the cap together. With one review at a time on the
  dedicated machine it costs no throughput (the maintainer). Revisit if it holds
  reviews back once concurrency rises.
- 2026-11-19 — (Build) **FR33/FR38 alerts stay a local file during E1–E5.**
  Until go-live (E6) Columba writes to GitHub only on the maintainer's test PRs, so the
  75% alert goes to `<state_dir>/alerts/`; the issue version is built and
  tested, and is switched on at go-live (the maintainer).
- 2026-11-19 — (Build) The FR2 roster is the visible team **Compassion Odoo
  Contributors** (`compassion-odoo-contributors`), rather than a secret
  team (the maintainer). The App reads it with its Members permission.
- 2026-11-18 — (Design) FR6 levels aligned with the team's `code-rules`
  (Must fix / Should fix / Suggestion); FR19 names the `code-rules` /
  `odoo-rules` plugins and `rules-reviewer` Columba will run (docs/design.md,
  ADR 0008).
- 2026-11-18 — **Requirements settled.** The design followed directly in
  `docs/design.md` and `docs/adr/`.
- 2026-11-18 — **Accepted risk: tools and models change between reviews.**
  An unattended reviewer on auto-updated tools and models can change
  behavior or cost between two reviews of the same PR with nobody noticing,
  on one modest machine holding a year of the only copy of its transcripts.
  Acceptable because every review records its versions and models (FR45),
  spend stays capped and priced pessimistically for unknown models, a human
  still approves every merge, and capacity problems surface as alert issues
  with figures (FR46).
- 2026-11-18 — Cut order if time halves: FR28, then FR21's inventory.
  Reviews queue, then a bigger machine comes when waits pass a working day,
  with the bottleneck made visible (FR46). Latest tools and models,
  auto-updated (FR17, FR45). Transcripts and evidence are kept 1 year, as
  data to improve Columba later (FR39, FR43, NFR6).
- 2026-11-18 — **Accepted risk: open web access and unmeasured capacity.**
  Full-auto agents with open web access, a shell and the anonymized copy
  could leak anonymized data to any site, and the dedicated machine's
  capacity for parallel Odoo and browser runs is unmeasured. Acceptable
  because authors are team members only, the anonymization is fail-closed,
  keys stay outside the agents' environment, and the queue absorbs slow
  runs (no deadline).
- 2026-11-18 — **Accepted risk: a thin go-live sample.** The go-live bar
  rests on 3 replayed PRs. Acceptable because v1 is then judged on live PRs
  and a human still approves every merge.
- 2026-11-18 — **Agents are independent and not limited:** shell, web,
  Context7 with its key, full-auto Claude Code, test scripts, SQL, Odoo
  servers, migrations (FR14, FR41, FR42). Tours run locally, no Actions
  token (FR24, NFR5); live progress as a GitHub check, transcripts on the
  machine (FR43); one shared database server and a review queue for the
  machine's capacity (FR44); every integration with staging uses it,
  Connect API included (FR27); agents get full access to their own clones
  (FR31). An earlier design split the agents into two credential-free
  sandboxes (code review; E2E with clone access); it is dropped for one
  unlimited environment per review, because a reviewer that can't dig gives
  bad reviews. The GitHub-text rule (FR9) stays.
- 2026-11-18 — Go-live after a 3-PR replay, then judged live (G2, 6.1); the
  browser agent on every PR, testing what the PR affects where pertinent
  (FR22, FR25); test databases are staging databases, payments on the
  provider's staging (FR27, NFR5, NFR6); no review deadline while unmerged
  (NFR2, FR40); alerts as issues in columba-noachi (FR38).
- 2026-11-18 — An independent review of the draft folded in: verdict only
  when required E2E ran, wider disclosure boundary (stub payments on clone
  runs), separate check of the restored copy, case selection by affected
  flow, funded calls, an approver-only large-review OK, replay mode,
  explicit App permissions, base-revision reads, a real browser result in
  E2, corrected volume.
- 2026-11-18 — Static-only fallback retired: nothing ships without E2E.
- 2026-11-18 — PRD drafted from the discovery notes, with the team's
  hand-launched agent reviews as the bar to beat. The notes are no longer in
  the repo; their lasting facts are in `docs/design.md`, Context.
