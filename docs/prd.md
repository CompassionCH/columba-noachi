# Columba Noachi — PRD

_Living document. First drafted whole by the planner from `brief.md` +
`evidence.md`, then sharpened by `/spec` rounds: the agent integrates answers,
the human decides. Same grading as the brief: **[E]** / **[H]**, vibes never
land. Phase: Spec — COMPLETE 2026-11-18 (weight: light).
No infrastructure details in this repo (see AGENTS.md)._

## Goals & context

- **G1 — Every eligible PR gets a full review with nobody launching agents.**
  Code review plus end-to-end tests, posted on the PR. (← brief Vision;
  evidence 2026-11-04 "semi-automated reviews")
- **G2 — Better than Noé's own review today.** He reviews with agents and E2E
  from his own workspace, launched by hand (evidence 2026-11-18). v1 must find
  what he finds, test more than he would by hand, and run on its own; nothing
  ships without E2E. Go-live check: 3 past pilot PRs he reviewed, adjust,
  then judge on live PRs (spec r1 Q1). (← brief Tech, r4 Q1)
- **G3 — Safe on public repos.** Employees only, one trust boundary, nothing
  from the anonymized DB on GitHub. (← brief Legal)
- **G4 — Inside the monthly API cap, never a half review.** (← brief Numbers,
  Tech)
- **G5 — Odoo- and Compassion-aware.** Odoo 18 conventions, the repo's own
  agent docs, multi-company and shared-module impact. (← brief Vision wedge)
- **G6 — Cheap to build and run.** ≤4 h/week of Noé while building, ≤1 h/week
  once running; the IT team's agents maintain it from this repo. (← brief Ops)

## Functional requirements

### Trigger and eligibility

- **FR1** — Columba watches the repos on its allowlist (v1:
  `CompassionCH/compassion-website`) and starts work when a PR becomes ready
  for review or a ready PR gets a new head. (← brief ICP trigger)
- **FR2** — Columba works on a PR only if its author is in the employee roster
  (a GitHub team, read through the API on every run), the PR is open and not a
  draft, and its base is an approved branch (v1: `18.0`). Bots are refused
  unless allowlisted. If membership can't be read, Columba does nothing. An
  ineligible PR gets no model call and no comment. (← brief Tech Eligibility,
  ICP disqualifier)
- **FR3** — Columba runs PR code (any E2E) only if, on top of FR2, the latest
  push of that exact repo, branch and head SHA came from a roster member; it
  re-checks this before starting E2E and again before publishing. (← brief
  Tech Eligibility)

### What the PR receives

- **FR4** — When work on a head starts, Columba posts one comment saying the
  review has started, naming the head SHA. It edits that same comment to show
  any wait or blocker (funds, Noé's OK, E2E blocked, superseded by a newer
  head). (← brief Legal/UX Started notice)
- **FR5** — Columba publishes one final `COMMENT` review per completed head.
  It never approves, never uses GitHub's "request changes" state, and never
  merges; the pilot branch already requires one human approval to merge
  (evidence 2026-11-18). (← brief Tech Advisory, r3 Q7)
- **FR6** — The review opens with a plain-word verdict ("No blocking issues"
  or "Changes requested"), then findings ranked Must fix, Should fix,
  Suggestion (the levels of the team's `code-rules`). Each finding says what is wrong, why (the
  convention, rule or risk), and how to fix it, with file and line. No emojis;
  no mentions, links or images produced by the model. (← brief Tone)
- **FR7** — The review ends with an E2E section: head SHA; each case with its
  layer, dataset (fixture or anonymized copy) and company context; outcome
  (pass, fail, missing, blocked) or "not applicable" with the reason; and what
  remains for a human tester. A fixture-only pass says so. (← brief Tech E2E)
- **FR8** — "No blocking issues" requires every required E2E case to have
  run. A confirmed failure is enough for "Changes requested". If a required
  case can't run (head pushed by a non-employee, anonymized copy too old,
  case blocked), Columba publishes no verdict; the started comment says what
  is missing and why. (← brief Tech "never a half review")
- **FR9** — Nothing derived from the anonymized DB reaches GitHub: not in
  reviews, comments, alert issues, logs or artifacts. GitHub gets case names,
  outcomes, and explanations derived from source code or fixture runs only.
  (← brief Legal)
- **FR10** — If a review can't finish (funds, the large-review gate, the
  runaway guard), Columba keeps the finished parts, shows the reason in the
  started comment, and resumes on the same head. (← brief Tech)
- **FR11** — A result for an old head is never shown as valid for a newer
  one; a new head supersedes unfinished work on the old one. (← brief Tech)
- **FR12** — After a restart, Columba reconciles with the comments and
  reviews it already posted and never posts a duplicate. (← brief Tech)
- **FR13** — The review flags **human needed**, with the reason, for changes to
  business rules and to publicly visible critical flows (donation, payment,
  sponsorship). (← brief Legal/UX)

### Code review

- **FR14** — Each review runs independent Claude Code agents (Agent SDK) in
  full-auto mode in their own environment on the dedicated machine (FR41).
  They may do anything a senior reviewer would: shell, web search and fetch,
  Context7 docs, the team's plugins, write test scripts, query and change
  their own test databases, start Odoo servers, test migrations. Their
  instructions come from Columba and the base branch; nothing in the PR
  (skills, agent config, hooks) changes how they review. (← spec r2 Q1,
  brief Tech "Review agents")
- **FR15** — A deterministic triage runs first: it lists every changed file,
  estimates size and cost, splits the work into areas, and picks the E2E
  cases and layers. (← brief Tech)
- **FR16** — A PR too large for one pass fans out into child reviews per
  module or area. Before the verdict, Columba checks how the areas interact,
  and the review lists coverage per area. (← brief Tech "never a half review")
- **FR17** — The latest Sonnet runs the review and its children; the latest
  Opus is called for a second opinion on a consequential, ambiguous finding.
  Models are named by alias, so a new model is used as soon as it ships.
  (← brief Tech, spec r3 Q3)
- **FR18** — On a new head, Columba reviews what changed since its last
  reviewed head and says what it re-checked; if the branch history was
  rewritten, it reviews the full diff again. (← brief Tech)
- **FR19** — Columba reads the repo's agent docs (ADRs, coding rules, business
  rules) from the base branch, never from the PR head, as they are, with no
  Columba-specific configuration, and runs the team's `code-rules` /
  `odoo-rules` plugins and their `rules-reviewer` once released. It keeps no
  business rules of its own; with no docs, it judges from the code. (← brief Tech Business rules, r4 Q2)
- **FR20** — Columba asks a business-rule question in the review only when the
  answer is needed to judge the change, quoting the file and line. (← r4 Q2)
- **FR21** — For changes to shared or company-dependent code, the review
  states the expected impact per instance (Switzerland–Poland, Nordic) and per
  company, from an inventory of installed modules, separately from the cases
  actually run; unknown data is reported as unknown. It checks multi-company
  correctness: company-dependent fields, record rules, `company_id` domains.
  (← brief Tech Multi-company)

### End-to-end tests

- **FR22** — **Scripted layer:** Columba picks the Odoo tour tests
  (`HttpCase.start_tour`) from the base branch by the flows the change
  affects: other modules that call or depend on the changed code, and the
  edge cases it opens (the donation and contact tours live in
  `my_compassion`). Pertinent tests only, no over-testing (Noé). It runs them
  by class name and records pass, fail, missing or blocked per case. A PR that edits a
  tour's own assertions is flagged. (← brief Tech E2E; evidence 2026-11-18)
- **FR23** — Scripted runs install the PR's modules on a fresh database with
  fixture data and, once the anonymized copy exists, upgrade a disposable
  clone of it with the PR's code. (← brief Tech E2E)
- **FR24** — The scripted runner is Alexandre's `tours.yml`, adopted into
  Columba: its test steps run locally on the dedicated machine (no GitHub
  Actions, no Actions token, no test logs on GitHub), with explicit test
  selection and per-case results. (← r3 Q2, spec r2 Q2)
- **FR25** — **Agent-driven layer, on every PR** (spec r1 Q2): the agent
  always has the browser and decides what to test: what the PR affects,
  across modules, dependencies and edge cases, where pertinent, without
  over-testing. Claude drives the flow in a real browser (`agent-browser`) and
  queries its own database clones, on fixture data and on an
  anonymized clone, and reports one line per case with what it checked.
  (← brief Tech E2E)
- **FR26** — E2E of shared or company-dependent code runs in each relevant
  company context of the Switzerland–Poland instance: a user limited to each
  company, then a user allowed both with each company active in turn. The
  report names the contexts that ran; Nordic is reported "untested". (← brief
  Tech Multi-company)
- **FR27** — E2E never reaches a production system. Test databases (fixture
  and anonymized copy) are staging databases: the payment provider is its
  staging system, as on Noé's dev databases (spec r1 Q3), on both datasets;
  anonymized data may reach staging systems. Crons and queued jobs are off
  before the first boot and after every upgrade. Every integration with a
  staging system uses it, Compassion's Connect API included (spec r2 Q3);
  only an integration with no staging system is stubbed. (← brief Legal
  staging DB)
- **FR28** — Agent-driven checks worth keeping are written as local draft tour
  tests with invented values. [H] (default) (← brief Tech E2E)

### Anonymized database

- **FR29** — Weekly, on the trusted side, a job builds an anonymized copy of
  the Switzerland–Poland DB with the team's anonymizer plus a CI profile. It
  promotes the copy only if the audit passes **and** a separate check of the
  restored copy finds none of the known gaps (production credentials or
  endpoints in system parameters, derived donor views, residual identifiers)
  and its integrations point at staging systems. A planted
  forbidden value must make the check fail, and a schema change the CI profile
  doesn't cover blocks promotion. On failure the last approved copy stays in
  use and its age is reported. (← brief Ops; evidence 2026-11-18 anonymizer)
- **FR30** — E2E on the anonymized copy stops when the approved copy is older
  than 4 weeks. (← brief Ops)
- **FR31** — Every review gets its own clones (fixture and anonymized),
  destroyed afterwards; the agents have full access to their own clones and
  none to other reviews' databases. (← brief Legal anonymized data, spec
  r2 Q1)

### Spend

- **FR32** — Every model call is recorded in a spend ledger. Before work on a
  head starts, Columba reserves its estimated cost (children, retries and the
  final pass included) and admits it only if settled spend + open
  reservations + this reservation stays under 95% of the monthly cap. Each
  call's maximum cost is covered before it is sent; if the reservation runs
  short, the work checkpoints (FR10). (← brief Numbers)
- **FR33** — Columba alerts when the month's spend reaches 75% of the cap.
  (← brief Numbers)
- **FR34** — A review estimated above 20% of the monthly cap waits for Noé's
  OK: a comment from his account on that PR, for that head. (← r3 Q5)
- **FR35** — A runaway guard stops a run that costs more than 3× its estimate
  [H] (default) and checkpoints it. (← brief Tech)
- **FR36** — The monthly cap, thresholds, repo allowlist, roster team and mode
  are values in one config file; changing them needs no code change. The
  Anthropic workspace spend limit is set to match the cap. (← brief Numbers)

### Running it

- **FR37** — Modes: **dry run** writes nothing to GitHub (no comments,
  reviews or issues) and saves reviews to local files; **replay** runs past PR
  revisions through the same logic locally, judging eligibility as it was at
  the time. (← brief Numbers 20-PR replay)
- **FR38** — Columba alerts when the anonymized-copy build fails, when the
  scripted runner fails for a reason other than the PR, when the roster can't
  be read, and at 75% spend; an outside check notices when Columba itself has
  not polled for 2 h. Alerts are issues in the private columba-noachi repo,
  so the IT team sees them; Noé's existing monitoring watches that Columba is
  alive (spec r1 Q5). Alerts carry no infrastructure details and nothing from
  the anonymized DB. (← brief Ops)
- **FR39** — Agent transcripts, E2E evidence (screenshots, logs, query
  results), review results and the spend ledger are kept 1 year on the
  machine by default (config), then deleted. Claude Code's own 30-day
  transcript cleanup is overridden. (← brief Legal retention, spec r3:
  "golden data")
- **FR40** — Work on a PR stops when it is merged or closed. (← spec r1 Q4)

### Agent environment

- **FR41** — A review's environment holds: the PR at base and head; the full
  Odoo 18 stack the pilot runs with (Odoo, Compassion and OCA addons at their
  deployed versions); a read-only GitHub token for the organization's repos;
  a Context7 API key; open web access; the shared database server. It holds no
  GitHub write token and no Anthropic key: model calls go through Columba's
  metering proxy, and Columba posts. No sudo unless a task needs it.
  (← spec r2 Q1, brief Tech)
- **FR42** — Agents never wait for a human: no permission prompt, no
  approval question; anything they can't do is reported as blocked in the
  review. (← spec r2 Q1)
- **FR43** — While a review runs, the PR shows a GitHub check ("Columba
  review") updated live with the current step (e.g. "installing modules",
  "running donation tour", "browser: checkout as a Polish user"); it ends with
  the verdict. The full agent transcripts stay on the machine, readable by the
  IT team, kept per FR39. While queued, the check shows the queue position.
  Step names carry nothing from the anonymized DB.
  (← spec r2 Q2 "no magic black box")
- **FR44** — Reviews share one database server and run at most N at a time
  (config; 1 on the current machine [H]); further reviews wait in a queue, newest head first
  per PR. No deadline makes waiting acceptable. (← spec r2 Q1 machine
  capacity, spec r1 Q4)
- **FR45** — Claude Code, its plugins and the agents' tools update
  automatically (at least daily [H]); every review records the tool versions
  and models it used. Spend is priced per model from a price table in config;
  a model not yet in the table is priced as the most expensive known model
  until it is added. (← spec r3 Q3)
- **FR46** — Columba records, per review, its queue wait, run time and the
  machine's peak CPU, memory and disk use. When queue waits pass one working
  day, it opens an alert issue with those figures, so a bigger machine can be
  justified. (← spec r3 Q2)

## Non-functional requirements

- **NFR1 — Spend.** Monthly Anthropic spend never exceeds the cap (200 USD
  today, config). Alert at 75%, admission stops at 95%. (← brief Numbers)
- **NFR2 — Speed.** Started comment within 5 minutes of the trigger [H]
  (default). No deadline for the full review: it is useful until the PR is
  merged (Noé, spec r1 Q4).
- **NFR3 — Volume.** ≈24 merged PRs per 30 days on the pilot (87 merged
  2026-08-01 → 2026-11-18), plus unmerged PRs and repeated heads, not yet
  measured. [E] (evidence 2026-11-18)
- **NFR4 — Availability.** Best effort, no guarantee; an alert after 2 h
  without a successful poll. (← brief Ops)
- **NFR5 — Security.** Zero Columba secrets or workflows in source repos.
  GitHub access only through App installation tokens (1-hour lifetime): the
  reader has Contents, Pull requests and Members read (agents get a read-only
  token); the publisher has Pull requests and Checks write on the pilot, plus
  Issues write on columba-noachi for alerts. No Actions token. The GitHub
  App keys and the Anthropic key are never in the agents' environment. The
  dedicated machine has no route to production systems or the internal
  network; the open web is reachable. (← brief Tech)
- **NFR6 — Data.** Anonymized-DB content goes to Anthropic through the
  Messages API (never Managed Agents or the Files API) and to staging
  systems; never to GitHub or production. Accepted risk: an agent with open
  web access could put some in a web request. Transcripts, evidence and
  ledger kept 1 year (config). (← brief Legal)
- **NFR7 — Publishing correctness.** Exactly one started comment and at most
  one final review per head; zero model calls for ineligible PRs. (← brief
  Tech)
- **NFR8 — Freshness.** Anonymized copy rebuilt weekly; never used when older
  than 4 weeks. (← brief Ops)
- **NFR9 — People's time.** ≤4 h/week of Noé while building, ≤1 h/week once
  running [H] accepted risk; second maintainers: the IT team, through this
  repo's docs. (← brief Ops)
- **NFR10 — Confidentiality.** No infrastructure details in this repo.
  (← AGENTS.md)

## Epic list

Build order. Nothing is live on real PRs before E6 (r4 Q1): until then
Columba reviews only Noé's listed test PRs, live (Decisions Log
2026-11-23; real PRs are no longer dry-run reviewed). A
real browser result arrives in E2, before the code review is complete.
If time runs short, cut first: the draft tour tests (FR28), then the
per-instance module inventory (FR21; reviews still flag shared-module impact
from the code) (spec r3 Q1).

1. **E1 — Walking skeleton: a code review on a test PR.** Noé opens a test PR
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
6. **E6 — Go live on compassion-website.** 6.1 Replay 3 past pilot PRs Noé
   reviewed (e.g. CompassionCH/compassion-website#443): Columba raises his
   blocking issues and runs at least one useful test he didn't; cost per PR
   noted; adjust if needed (FR37, spec r1 Q1) · 6.2 Switch to live, judge on
   live PRs; alerts; retention; capacity figures (FR38, FR39, FR40, FR46) · 6.3 Close the per-repo
   dispatcher PRs CompassionCH/compassion-switzerland#1827 and
   CompassionCH/compassion-modules#2159 (a human; r3 Q2).

## Out of scope (v1 anti-scope)

- **Approving or merging.** Self-merge is the long-term direction, not v1.
  (← brief Vision, Tech Advisory)
- **`/columba review` on outsiders' PRs.** (← r3 Q8)
- **Repos other than compassion-website.** Next repos come after the pilot.
  (← brief pilot)
- **Nordic E2E.** It needs its own anonymized DB and the Enterprise setup;
  until then reviews mark Nordic "untested". (← brief Tech Multi-company)
- **A static-only release or fallback.** Nothing ships without E2E. (← r4 Q1)
- **Columba-owned business rules.** (← r4 Q2)
- **Anything about Greptile.** Noé manages it. (← r3 Q6)
- **Webhooks.** Polling first. (← brief Tech)
- **Automating the manual layer.** Humans keep testing "human needed" PRs;
  Columba hands over what it tested. (← brief Tech E2E)
- **Turning draft tour tests into repo PRs.** After go-live. (← FR28)
- **Screenshots on GitHub.** No official API to attach images, and they could
  show anonymized data. (← evidence 2026-11-18, brief Legal)
- **Metrics dashboards, success or kill criteria.** (← AGENTS.md deviation)

## Open Questions

- [ ] Anthropic credit renewal date and workspace spend cap (Noé, no round
  needed).

## Decisions Log

- 2026-11-25 — (Build) **Real child and supporter ids stay in the
  anonymized copies.** Noé closed the id scramble (CompassionCH/tools#41):
  the copies stay with people who already have production access, and
  scrambled ids break any test that looks a child up on staging Connect.
  For Columba this is safe because its own copy holds no Connect
  credentials (entry below) and phase B uses the fake Connect. This
  replaces the "counts-only check decides" clause of the first 2026-11-25
  entry.
- 2026-11-25 — (Build) **Staging Connect credentials stay in the
  anonymized copy; Columba's own copy drops them.** The anonymizer keeps
  them: dev and stage environments need them (Noé). Staging Connect returns
  production's children under the same ids (counts-only check: 45 of 46
  answered ids matched the real child), and a review agent can read its
  own clone, so Columba's import wiring deletes the Connect key, client,
  secret and delivery-service key from its template; phase B uses the fake
  Connect. How E2E reaches staging Connect (FR27) is decided with E4.4.
- 2026-11-25 — (Build) **Columba's copy holds no payment provider API
  credentials either.** The copies built today still carried production's
  PostFinance user, space and key (the neutralization script missed v18's
  columns; the tools orchestrator fixed the script, staging values are for
  Noé to fill in). The providers are disabled, but a review agent reads its
  own clone, so Columba's import wiring clears the payment providers' API
  credentials; the staging payment provider for E2E (FR27) comes with E4.4.
- 2026-11-25 — (Build) **The anonymizer is the only place that cleans
  data.** Gaps found in the anonymized copy (production secrets and tokens,
  personal data in derived views and free-text fields) are fixed by PRs to
  the team's anonymizer (`CompassionCH/tools`), so the pipeline stays
  reproducible. Columba's import step only checks the result and fails
  closed, then wires the copy for tests (crons off, queued jobs cancelled,
  stored asset bundles cleared so pages render from the PR's code). Keep the
  Google Maps and geocoding keys; drop the Firebase push credentials and
  device tokens (no staging Firebase). Child and supporter ids stay only if
  staging Connect does not return the real child for a production id (a
  counts-only check decides) (Noé).
- 2026-11-25 — (Build) **Every review records how long each phase took.**
  Queue wait, clone, Odoo start and upgrade, each tour case, browser checks,
  the agent's code review and publication are stored with their duration and
  cost, so tests, models and budgets can be tuned from data (Noé).
- 2026-11-23 — (Build) **Preview on real PRs before E6.** After the E1
  acceptance, Columba posts code reviews (no E2E yet) on four open pilot PRs
  (compassion-website #448, #444, #440, #433), listed in `live_prs`, with
  Opus 5.5 at high effort; Noé tells the team it is the preview of a test
  phase. Other real PRs stay unreviewed until E6 (the 2026-11-23 rule below).
- 2026-11-23 — (Build) **Until go-live (E6) only the listed test PRs are
  reviewed.** The controller loop enqueues only heads of PRs in a repo's
  `live_prs`; real PRs get no dry-run review, so no money is spent on them
  before E6 (Noé). This replaces "dry-run mode on real PRs" in the Epic
  list. E6 lifts it together with the write restriction; the 3-PR replay
  (6.1) is its own path.
- 2026-11-19 — (Build) **FR32 reserves a review's whole budget, not only its
  estimate.** A review's proxy token may spend up to `runaway_factor` × its
  estimate (FR35), so admission reserves that whole budget, capped by the
  room left under the admission ratio; the running reviews can then never
  spend past 95% of the cap together. With one review at a time on the
  dedicated machine it costs no throughput (Noé). Revisit if it holds
  reviews back once concurrency rises.
- 2026-11-19 — (Build) **FR33/FR38 alerts stay a local file during E1–E5.**
  Until go-live (E6) Columba writes to GitHub only on Noé's test PRs, so the
  75% alert goes to `<state_dir>/alerts/`; the issue version is built and
  tested, and is switched on at go-live (Noé).
- 2026-11-19 — (Build) The FR2 roster is the visible team **Compassion Odoo
  Contributors** (`compassion-odoo-contributors`), not the secret `employees`
  team (Noé). The App reads it with its Members permission.
- 2026-11-18 — (Design) FR6 levels aligned with the team's `code-rules`
  (Must fix / Should fix / Suggestion); FR19 names the `code-rules` /
  `odoo-rules` plugins and `rules-reviewer` Columba will run (docs/design.md,
  ADR 0008).
- 2026-11-18 — **Spec COMPLETE.** Next phase: Design (written directly, no
  `/design` skill — AGENTS.md deviation).
- 2026-11-18 — **Cynic signs off.** Strongest surviving objection: an
  unattended reviewer on auto-updated tools and models can change behavior or
  cost between two reviews of the same PR with nobody noticing, on one modest
  machine holding a year of the only copy of its transcripts. Proceeding is
  acceptable because every review records its versions and models (FR45),
  spend stays capped and priced pessimistically for unknown models, a human
  still approves every merge, and capacity problems surface as alert issues
  with figures (FR46).
- 2026-11-18 — **Spec round 3 integrated** (Noé, in chat): cut order if time
  halves (FR28, then FR21's inventory); queue, then a bigger machine when
  waits pass a working day, with the bottleneck made visible (FR46); latest
  tools and models, auto-updated (FR17, FR45); retention raised to 1 year
  for transcripts and evidence, "golden data" (FR39, FR43, NFR6; brief
  updated upstream).
- 2026-11-18 — **Engineer signs off.** Strongest surviving objection:
  full-auto agents with open web access, a shell and the anonymized copy can
  leak anonymized data to any site, and the dedicated machine's capacity for
  parallel Odoo + browser runs is unmeasured. Proceeding is acceptable
  because authors are employees only, the anonymization is fail-closed, keys
  stay outside the agents' environment, and the queue absorbs slow runs (no
  deadline).
- 2026-11-18 — **Skeptic signs off.** Strongest surviving objection: the
  go-live bar rests on 3 replayed PRs, a thin sample. Proceeding is
  acceptable because v1 is then judged on live PRs and a human still
  approves every merge.
- 2026-11-18 — **Spec round 2 integrated** (Noé, in chat): agents are
  independent and not limited — shell, web, Context7 with its key, full-auto
  Claude Code, test scripts, SQL, Odoo servers, migrations (FR14, FR41,
  FR42; brief updated upstream); tours run locally, no Actions token (FR24,
  NFR5); live progress as a GitHub check, transcripts on the machine (FR43);
  shared database server and a review queue for the machine's capacity
  (FR44); every integration with staging uses it, Connect API included
  (FR27); agents get full access to their own clones (FR31). The two-sandbox
  split from the Claude + Codex design is dropped: Noé wants one unlimited
  environment per review; the GitHub-text rule (FR9) stays.
- 2026-11-18 — Agent tools debated by Claude and Codex (notes local): they
  agree on Claude Code via the Agent SDK in two credential-free sandboxes
  (code; E2E with clone access), a metering proxy holding the key,
  public-identifier docs lookups, tours run locally. Put to Noé as spec
  round 2 Q1–Q2.
- 2026-11-18 — **Spec round 1 integrated** (Noé, in chat): go-live after a
  3-PR replay, then judged live (G2, 6.1); browser agent on every PR, testing
  what the PR affects where pertinent (FR22, FR25); test DBs are staging DBs,
  payments on the provider's staging (FR27, NFR5, NFR6; brief updated
  upstream); no review deadline while unmerged (NFR2, new FR40); alerts as
  issues in columba-noachi (FR38). His wish for unlimited agent tools
  conflicts with the brief's "no shell, no web tools" → spec round 2 Q1.
- 2026-11-18 — Codex reviewed the draft independently (13 findings); folded
  in: verdict only when required E2E ran, wider disclosure boundary (stub
  payments on clone runs), separate check of the restored copy, case
  selection by affected flow, funded calls, Noé-only large-review OK, replay
  mode, explicit App permissions, base-revision reads, a real browser result
  in E2, corrected volume. Its three questions for Noé merged into round 1.
- 2026-11-18 — Static-only fallback retired (follows r4 Q1); brief Tech
  updated upstream.
- 2026-11-18 — PRD drafted whole from the brief (Discover COMPLETE
  2026-11-18) and the evidence log; Noé's own review workspace read as the bar
  to beat (evidence 2026-11-18).
