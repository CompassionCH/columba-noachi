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
  per-repo dispatcher PRs that hold a token. Columba runs its steps on the
  dedicated machine instead ([ADR 0005](adr/0005-tours-run-locally.md)).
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
GitHub (pilot repo, columba-noachi)
   ▲ posts (publisher token)          ▲ reads (reader token)
   │                                  │
┌──┴──────────── controller (Python) ─┴─────────────────────────────┐
│ poller → eligibility → admission → queue → publisher               │
│ spend ledger (SQLite) · metering proxy · alerts · retention        │
│ holds: GitHub App key, Anthropic key                                │
└──────┬───────────────────────────────▲────────────────────────────┘
       │ starts, mounts, gives tokens  │ progress events, result files 
┌──────▼───────── review container (one per review) ────────────────┐
│ Claude Code via Agent SDK, full-auto: orchestrator + subagents     │
│ base/ and head/ worktrees · full Odoo 18 stack · Chrome            │
│ shell, web, Context7, plugins · Odoo servers on its own clones     │
│ holds: per-review proxy token, read-only GitHub token, Context7 key│
└──────┬─────────────────────────────────────────────────────────────┘
       │ own DB role
┌──────▼──────── PostgreSQL (shared) ───────────────────────────────┐
│ templates: fixture (per base SHA), anonymized staging copy (weekly)│
│ per review: clones, dropped at the end                             │
└────────────────────────────────────────────────────────────────────┘
```

Trust boundary ([ADR 0001](adr/0001-one-controller-holds-every-key.md)):
everything that can post on GitHub or spend money is in the controller;
everything the agents need to dig is in the review container.

## 2. One review, step by step

1. **Poll** (every 2 min, FR1). For each allowlisted repo: open, non-draft PRs
   on an approved base. A head SHA not yet seen is a candidate. Merged or
   closed PRs cancel their work (FR40).
2. **Eligibility** (FR2, FR3). Author in the roster team (API, every run;
   unreadable → skip); bots only if allowlisted. Push proof: the head repo's
   activity for that branch (force-pushes included) shows a push whose
   `after` is the head SHA by a roster member; checked before the runner
   starts and again before publishing. Without it the review runs code
   review only and the started comment says E2E is blocked (FR8).
3. **Admission** (FR32–FR34). Estimate = base cost + per-changed-line cost
   + per-child cost for a PR that fans out (config, recalibrated after the
   replay). Admit if settled + reserved +
   estimate < 95% of the cap; else "waiting for funds". Estimate above 20% of
   the cap → wait for a comment `/columba go <head-sha>` from an account in
   `github.gate_approvers`.
4. **Queue** (FR44). At most N running (1 on the current dedicated machine,
   raised when the capacity figures allow); newest head per PR wins.
5. **Publish start** (FR4, FR43). Started comment and a "Columba review"
   check (queued → in progress, queue position while waiting).
6. **Prepare** (FR23, FR31, FR41). Create the review's databases for a
   fresh role: an empty fixture database, and a clone of the anonymized
   template with its own copy of the sanitized filestore. Start the container
   from the current review image with: `base/` and `head/` worktrees of the PR
   repo, the stack from the deployment's addon aggregator at its deployed
   revisions with the PR repo swapped for `head/`, an empty `out/`, and a
   session directory on the host (transcripts survive the container).
7. **Run** (FR14–FR28, FR42). The runner starts the orchestrator as the
   main Agent SDK session: `bypassPermissions`, `setting_sources=[]` (nothing
   from the checkout), Columba's subagents passed in `agents`, plugins loaded
   from trusted local paths, `cleanupPeriodDays` 365; it records the session
   ID. A PR of `review.fan_out_min_areas` areas (first path segments) or
   more, or a large one, fans out (FR16, story 3.1): triage plans one
   `code-reviewer` subagent per area, small areas grouped with a neighbour;
   the orchestrator runs them in parallel in the same session, merges their
   findings and then checks how the areas interact. Two phases, for the
   public-text rule
   ([ADR 0006](adr/0006-only-structured-results-reach-github.md)):
   - **Phase A, no anonymized data:** code review, linters, rules review,
     fixture E2E. Ends with `out/findings.json` (prose allowed), which the
     controller freezes.
   - **Phase B, anonymized clone:** the clone's credentials are handed over
     only now. Results are case IDs, steps from a predeclared list and
     outcomes, in `out/cases.json`; no new prose reaches GitHub.
   Progress events go to `out/progress.jsonl` (free text in phase A,
   predeclared step names in phase B).
8. **Check** (FR8, FR9, FR11, FR3). The controller validates both files
   against their schemas, adds any triage area missing from the coverage as
   not reviewed, applies the verdict rule, re-checks that the head
   is still current and the push proof still holds, and runs the identifier
   guard on the frozen phase-A prose.
9. **Publish** (FR5–FR7, FR12). The controller renders one `COMMENT` review
   (no model writes it): verdict, findings inline on diff lines (others in
   the body), E2E section, coverage. The check
   ends (success = no blocking issues, failure = changes requested, neutral =
   no verdict); the started comment links to it. A hidden marker
   `<!-- columba:head=<sha> -->` lets a restarted controller find what it
   already posted.
10. **Clean up** (FR39). Archive transcripts, progress, results and E2E
    evidence for 1 year, then drop the databases and the role and remove the
    container.

A review that runs out of reservation or trips the runaway guard (3× the
estimate) is **paused** until a newer head replaces it (FR35, FR11): its
latch is the money rule. A review interrupted by a controller restart after
it spent is paused too, and resumes on its own (FR10, story 3.2): the
scheduler claims it again like any job, with the same review id and the
unspent part of its budget, from the checkpoint in the review directory of
its last launch. Phase A's frozen results are published or phase B runs
again; otherwise the Agent SDK session is resumed by ID in the same
directory, or phase A starts over. The agents' read-only GitHub token
(1 hour) is a mounted file the controller renews every 40 minutes during
phase A and empties at the hand-over.

## 3. The agents

Defined in this repo (`columba/agents/`), mounted read-only, pinned to the Columba
release that runs. Models by alias ([ADR 0007](adr/0007-latest-tools-and-models.md)).

| Agent | Does | Model |
|---|---|---|
| orchestrator | reads the diff; reviews a small change itself, splits a large one into areas (triage decides, FR15–FR16); decides what to test; reconciles cross-area effects; writes the result files | latest Sonnet |
| code reviewer (one per area, large PRs only) | deep review: Odoo 18 conventions, callers and dependents across the stack, security, migrations; runs linters with the base branch's config | latest Sonnet |
| `code-rules:rules-reviewer` | the team's rules and ADRs, sibling paths ([ADR 0008](adr/0008-team-rules-no-columba-rules.md)) | as its plugin says |
| E2E tester | runs the selected tours, starts Odoo servers on its clones, drives `agent-browser` per company context, tries migrations, reports one line per case | latest Sonnet |
| second opinion | a consequential, ambiguous finding only | latest Opus |

Rules every agent gets: read `AGENTS.md`, ADRs and rule docs from `base/`,
never from `head/` (FR19); test what the PR affects, across modules, where
pertinent (FR22, FR25); ask a business-rule question only when needed
(FR20); flag "human needed" (FR13); state impact per instance — the pilot's
addons run in Switzerland–Poland and in the Nordic instance (FR21).

## 4. Test environment

- **Review image:** the team's Odoo 18 base image, plus Chrome, Node, Claude
  Code, the Agent SDK, `gh`, the plugins, linters. Rebuilt daily
  (auto-update, FR45) and whenever the aggregator's deployed revisions change.
- **Fixture database** (rebuilt once per stack revision, cloned per review;
  [ADR 0009](adr/0009-e2e-on-the-anonymized-clone.md)): fresh database, the
  stack's modules installed, no demo data, as in the team's tour harness. Used
  only when a PR adds a module or changes what runs at install time, and for
  tour tests that need a clean database.
- **Anonymized staging template** (weekly, FR29): the sanitized dump arrives
  from the trusted side (built there with the anonymizer and its CI profile;
  raw production data never reaches this machine). Columba's import step
  first runs the separate check on the restored candidate, before changing
  anything (production endpoints or credentials, derived donor views,
  residual identifiers, a planted value that must be caught, schema changes
  the CI profile doesn't cover). Only then does it write the staging
  configuration (staging endpoints and staging-only credentials kept on the
  machine), switch crons off, cancel queued jobs, clear generated asset
  bundles, give the Odoo objects to `pg_database_owner` (so each clone's role
  can upgrade them), and promote it with its sanitized filestore. On failure
  the last approved copy stays. Older than 4 weeks → anonymized runs stop
  (FR30).
- **Clones** ([ADR 0004](adr/0004-shared-postgres-template-clones.md)):
  created with connections disabled, `CONNECT` revoked from `PUBLIC`, granted
  to the review's role, then opened.
- **Tours** ([ADR 0005](adr/0005-tours-run-locally.md)): a runner script made
  from `tours.yml`'s steps. The expected cases are the **base branch's** tour
  tests and JS tour assets, run against the head's code; each expected method
  is matched to its result, and one that didn't run is "missing" even if
  Odoo exits 0. Tests the PR adds or edits run too and are reported apart
  (FR22). They run on the review's clone of the anonymized copy after the
  PR's modules are upgraded (new ones installed); a fresh install on the
  fixture template only when the PR needs one (FR23, ADR 0009).
- **Staging:** every integration with a staging system uses it, the Connect
  API included; the rest are stubbed (FR27).

## 5. Spend

The proxy ([ADR 0002](adr/0002-claude-code-behind-a-metering-proxy.md))
accepts only `/v1/messages` and token counting, with a per-review bearer token.
Before forwarding a call it reserves the call's worst case from the review's
reservation: input tokens at the cache-write price, `max_tokens` of output,
and the maximum web searches the call allows (it caps them). After the call it
settles the real usage; if usage is missing, the reservation stays held. A
stream cut after its `message_start` is booked at the usage it showed, with a
floor for the output it may have produced unseen. Prices come from the config
table. Ledger, reservations and the 75% / 95% thresholds live in SQLite; the
Anthropic workspace spend limit is set to the same cap (FR36).

## 6. Operations

- **Config:** `config/columba.yaml` (no secrets): cap, thresholds, repo
  allowlist, base branches, roster team, bot allowlist, mode (dry-run /
  replay / live), concurrency, retention days, price table, estimate
  coefficients. Secrets in an environment file on the machine, never in git.
- **Alerts** (FR38, FR46): issues in this repo, written by the controller,
  never containing infrastructure details or anonymized data. A health status
  (last successful poll) for the team's existing monitoring.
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
  controller/      poller, eligibility, admission, queue, proxy, hand-over,
                   template import, publisher
  runner/          entry point inside the review container: Agent SDK
                   session, tours, browser checks
  agents/          orchestrator, code reviewer, second opinion, E2E browser
  schemas/         findings, E2E plan and cases schemas
images/review/     review image
deploy/            compose.yaml for columba-pg
config/            columba.yaml
tests/
docs/              prd, design, adr, stories, operations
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
