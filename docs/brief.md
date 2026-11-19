# Columba Noachi — Brief

_Living document. Sharpened by `/discover` rounds: the agent integrates answers,
the human decides. Claims are graded: **[E]** evidence-backed (cites
`evidence.md`), **[H]** hypothesis (carries a validation plan or accepted-risk
tag). Vibes never land here. Phase: Discover — COMPLETE 2026-11-18 (weight: light).
No infrastructure details in this repo (see AGENTS.md)._

## Vision

An always-on reviewer that posts a useful first review on every
ready-for-review pull request by an employee in the CompassionCH GitHub
organization, backed by end-to-end tests where the change needs them, so that
review stops being the bottleneck between "PR ready" and "PR merged".
_Columba noachi_ — Noah's dove: sent out, comes back with something.

- [E] PR volume more than doubled in three months (65 → 101 → 142 per month,
  Aug–Oct 2026), driven by AI-agent-assisted authoring.
- [E] The pain is **quota first**: Greptile covers ≈68% of PRs (96/142 in
  Oct). [H] Quality is the second pain — validated by comparing Columba's and
  Greptile's findings on the same PRs for 4 weeks after launch.
- [E] Reviews are already the bottleneck: the team started semi-automated
  reviews and E2E runs (agents launched by hand) to keep up.
- [E] Management is asking for it (Noé, 2026-11-18).
- [H] The wedge over Greptile: **Odoo/Compassion-aware** review (Odoo 18
  conventions, the repo's own rules, multi-company and shared-module impact,
  business rules) plus **E2E evidence** on the change. Validation: actionable
  findings vs Greptile on the pilot.
- [H] Long-term direction (not v1): self-merge for purely technical PRs once
  trust is earned. Accepted risk: v1 is designed so it can be added.

## ICP (Ideal Client Profile)

Internal tool: the "customer" is Compassion Switzerland's IT team.

- [E] Employees = the 8 members of the Compassion Odoo Contributors team
  (Danielgergely, danpa32, davidwul, duvenhage, ecino, jordyBSK, NoeBerdoz,
  valentin-fmr), the roster since 2026-11-19 (Noé). The ninth org member,
  lmarklund, is a Compassion Italy developer, not an employee. 28 outside
  collaborators are not employees.
- [H] Primary reader: the PR author (often driving an AI agent) who fixes
  what the review flags. Secondary: the human reviewer who decides to merge.
- [H] Trigger event: a PR moves to ready-for-review, or an eligible employee
  pushes a new head.
- [E] Disqualifier: PRs by non-employees get no automatic review (Q7,
  2026-11-09). Former employees count as outside collaborators: their merged
  work is trusted, their new PRs are not auto-reviewed (e.g. Alexandre
  Philibert, 2026-11-18).

## Tech

_Converged in a Claude ⇄ Codex design debate (2026-11-18), accepted by Noé.
Details live in the future Design phase (ADRs)._

- [E] Repos are mostly Odoo 18 addons (Python/XML/JS), 40 public / 17
  private; pilot default branch `18.0`.
- [E] **Two Odoo 18 instances share modules:** Nordic (with Odoo Enterprise)
  and Switzerland–Poland (one multi-company instance). Shared base modules run
  in both (evidence.md, 2026-11-18).
- [H] **One controller, one trust boundary.** A single service under Noé's
  control holds every credential (GitHub App keys, Anthropic workspace key),
  the policy and the spend ledger. Source repos hold no Columba secret and no
  Columba workflow: a branch writer can edit a per-repo workflow and read its
  secrets. Failure mode: the controller is down → reviews wait; alert when no
  successful poll for 2 h. Accepted risk.
- [H] **Where:** a dedicated on-premises machine Noé provides, separate from
  production and with no route to production systems or the internal
  network; the open web is reachable (agents read docs, Spec r2). Validation: measure its fit for the E2E workload before E2E runs
  on every head. No static-only fallback: nothing ships without E2E (r4 Q1).
- [H] **GitHub App permissions split:** reader (contents, PRs, members read;
  the agents get a read-only token), publisher (PR and checks write on the
  source repo only, issues write on columba-noachi for alerts), short-lived
  tokens. No Actions token: the tours run locally (Spec r2).
- [H] **Eligibility:** PR author on the employee roster (checked through the
  API, sees private membership; never `author_association` or fork status);
  open, non-draft, approved base. **Running PR code** additionally needs proof
  that an employee pushed the exact head SHA, re-checked before dispatch and
  before publication. No on-demand review of outsiders' PRs
  (`/columba review`) in v1.
- [E] **Review agents are independent and not limited** (Noé, 2026-11-18,
  Spec r2; supersedes "bounded tools, no shell, no web tools"): Claude Code
  through the Agent SDK, in full-auto mode, never blocked by a permission
  prompt, each review in its own environment on the dedicated machine. Shell,
  web search and fetch, Context7 (own API key), the team's plugins; they write
  test scripts, query the DB, start Odoo servers, test migrations. No sudo
  unless needed. Rationale: authors are employees only; a reviewer that can't
  dig gives bad reviews. [H] The GitHub App keys and the Anthropic key stay
  outside the agents' environment (a proxy meters model calls; Columba posts),
  which limits nothing the agents do. Review instructions come from Columba
  and the base branch, not from the PR. The latest Sonnet by default, the
  latest Opus as a second opinion on a consequential, ambiguous finding; tools
  and models update automatically, so a new model is used as soon as it ships
  (Noé, Spec r3: accepted risk of silent behavior change). Failure mode: model
  misses a bug → humans still approve every merge (accepted risk).
- [H] **Never a half review.** Budget per review scales with the PR's measured
  size; big PRs fan out per module and post once, with coverage per area. If a
  review can't finish (funds or a runaway guard), only a status notice is
  posted and the review resumes on the same head. A result for an old head
  never certifies a new one.
- [E] **E2E is part of v1, and nothing goes live without it** (Noé,
  2026-11-18). Noé already reviews PRs with agents and E2E from his own
  harness, launched by hand; v1 must be better than that, and automated. A
  static-only release would be a step back. [H] (default) v1 runs the
  scripted and agent-driven layers on the pilot, Switzerland–Poland context;
  the manual layer is today's process.
- [H] **E2E in three layers:**
  1. **Scripted** — the team's Odoo tour tests (`HttpCase.start_tour`) through
     Alexandre's CI harness. Columba adopts its central workflow (`tours.yml`)
     and runs its test steps locally on the dedicated machine (Spec r2), fixed
     (evidence.md): test selection, no tokens in source repos, per-case
     pass/fail/missing results. The per-repo dispatcher PRs are closed once
     this lands. Runs on a fresh fixture DB and on a clone of the anonymized
     DB.
  2. **Agent-driven** — available on every PR (Noé, 2026-11-18: the agent
     must not be limited); the agent tests what the PR affects, across
     modules, where pertinent, without over-testing. Sonnet explores the
     changed flow in a real browser and reads the DB, on fixture data and on a disposable clone
     of the anonymized DB. Checks worth keeping become candidate tour tests
     (recreated with invented values) that a human approves into the scripted
     layer.
  3. **Manual** — today's human process on production-derived copies, for
     "human needed" PRs; Columba hands over what it tested and what remains.
  Failure mode: E2E too slow or flaky on the machine → scripted layer first,
  measured before running on every head.
- [H] **Multi-company:** the review states expected impact per instance and
  company from an inventory of installed modules, separately from cases
  actually executed, and checks multi-company correctness. E2E covers
  Switzerland–Poland first, per company context; Nordic stays marked
  "untested" until its own anonymized DB and Enterprise setup exist (later).
- [H] **Business rules:** read from the per-repo agent-driven documentation
  Noé is building (ADRs, coding rules, business rules), always from the base
  branch, never the PR head. They live in each repo and are written for
  agents, so Columba reads them as they are, with no Columba-specific
  configuration. **Columba keeps no business rules of its own** (Noé,
  2026-11-18): a second copy would drift from the ones developers' agents
  maintain. It asks a business-rule question in the review only when the
  answer is needed to judge the change. Until the docs exist: model judgment
  on the code. Accepted risk: rule checks are shallow until then.
- [H] **Advisory:** Columba never merges and never approves in v1. It posts a
  `COMMENT` review carrying its verdict; a human approves every merge,
  enforced by required review on the repos. (An App's APPROVE would count
  toward required approvals; evidence.md.)
- [H] **Reuse:** `compassion-agent-toolkit` plugins (e.g. `agent-browser`)
  where they fit.

## Ops

- [H] Owner: Noé (IT team, Compassion Switzerland). Hours/week: [H] (default)
  ≤4 h/week while building, ≤1 h/week while running. Validation: track actual
  hours for the first 4 weeks.
- [E] **Second maintainers: the Compassion IT team** (Noé, 2026-11-18). The
  developers already have repo access; their agents maintain and extend
  Columba from the docs in this repo.
- [E] **Greptile is out of scope** (Noé, 2026-11-18): he manages it; it stays
  on as a free small review alongside Columba.
- [H] Bottleneck: the maintainer's time; cap: the monthly spend config. Every
  recurring chore (template refresh, harness upkeep, roster) must alert on
  failure rather than need watching.
- [E] **Machine capacity** (Noé, Spec r3): reviews queue when the machine is
  busy; Columba makes the bottleneck easy to see, and when queue waits pass a
  working day Noé provides or buys a bigger machine if justified.
- [H] (default) **Anonymized test DB:** rebuilt weekly on the trusted side with
  the team's anonymizer plus a CI profile that wires it to staging systems;
  promotion is fail-closed; on failure
  the last approved copy is kept and its age reported. Template-based E2E
  stops when the copy is older than 4 weeks.
- [E] Timing (Noé, 2026-11-18): a review is never too late while the PR is
  unmerged; no deadline. [H] (default) Service level: best effort; no
  guarantee. Reviews wait while
  the controller is down; an alert fires after 2 h without a successful poll.
- Refund trigger: N/A (internal tool).

## Legal / UX / Tone

- [E] Public repos accept outside PRs, so any automation that reads PR content
  with credentials in reach is a prompt-injection and secret-exfiltration
  surface → employees only (Q7), one trust boundary (Tech).
- [H] **Anonymized data and the model (decided by Noé, 2026-11-18):** the
  agent reads the anonymized DB in full; its content is processed by
  Anthropic's API (not used for training without permission; evidence.md).
  Prerequisites before first access: the CI profile closes the anonymizer's
  known gaps and the audit fails closed. Use the Messages API, not stateful
  features that keep transcripts (Managed Agents, Files API), for that
  content. Accepted risk.
- [E] **The anonymized copy is a staging database** (Noé, 2026-11-18): fully
  usable, its integrations point at staging systems (e.g. the payment
  provider's staging, as on Noé's dev databases; Compassion's Connect API
  staging too, Spec r2), never at production; only an integration with no
  staging system is stubbed. Anonymized data may reach those staging systems.
  [H] Accepted risk (Noé, Spec r2): agents with open web access could put
  anonymized data in a web request; the fail-closed anonymization is the
  protection.
- [H] **Nothing derived from the anonymized DB goes to GitHub** — no records,
  free text or generated scripts in PR comments (public repos!), logs or
  artifacts. The publisher posts scenario IDs, revisions and outcomes.
- [E] Retention (Noé, Spec r3: "golden data" to improve Columba later):
  agent transcripts, E2E evidence (screenshots, logs, query results) and
  review results kept 1 year by default (config) on the machine, like the
  spend ledger; Claude Code's own 30-day transcript cleanup is overridden. Anthropic-side retention per its commercial policy.
- [H] The review flags **"human needed"** for business-rule changes and
  publicly visible critical systems (e.g. the donation platform).
- [E] **Tone (Noé, 2026-11-18): professional, pedagogical, well-crafted; no
  emojis.** [H] Each finding says what is wrong, why (the convention, rule or
  risk behind it) and how to fix it, cites file and line, and is ranked by
  severity. The verdict is plain words (e.g. "No blocking issues" /
  "Changes requested"). No mentions, links or images from the model.
- [E] **Started notice** (Noé, 2026-11-18): when Columba starts a review, it
  posts a comment on the PR saying the review has started.
- Payment provider: N/A (internal tool, free credits).

## Numbers

Free internal project: time budget instead of revenue.

- [E] Budget: 200 USD/month in Anthropic API credits for now (API-only). It
  may grow if the benefit is clear and money is the bottleneck (Noé,
  2026-11-18) → the cap is a configuration value, not code.
- [E] Volume: 142 PRs opened in Oct 2026, growing.
- [E] Baseline (Oct 2026, 125 merged PRs): open → merge median 3.1 h,
  p75 41 h, p90 94 h.
- [H] Spend control: atomic admission against settled spend + reservations;
  alert at 75%, stop admitting new work at 95% of the cap; deferred work
  resumes when funds allow.
- [E] **Large-review gate** (Noé, 2026-11-18): a review estimated above 20% of
  the monthly cap waits for Noé's OK, given in one PR comment. The threshold
  is a share of the cap, so it follows any cap change.
- [H] Cost per PR: unknown under the "never a half review" policy. Validation:
  replay 3 past pilot PRs Noé reviewed, adjust, then judge on live PRs (Noé,
  2026-11-18); earlier estimates (≈ $1/PR static) are a lower bound.
- Success metric: none for now — deviation, see Kill criteria.

## Risks

1. [H] **Nobody maintains it** — severity high, likelihood medium. Several
   moving parts (controller, harness, weekly anonymized DB) and a busy owner.
   Mitigation: the IT team are second maintainers through the repo docs
   (Ops); recurring chores alert on failure instead of needing watching.
2. [H] **Anonymization gap leaks personal data to the model** — severity high,
   likelihood low once the CI profile exists. Mitigation: fail-closed audit
   with a negative control; prerequisite before any agent access.
3. [H] **Scope delays the first review** — severity medium, likelihood high.
   Nothing goes live until E2E works, and the scripted layer must be fixed
   before its first result (evidence.md). Accepted risk (Noé): the team
   already runs manual agent + E2E reviews, so a static-only release would be
   worse than today. Nordic comes later.
4. [H] **One large PR or a busy month uses up the cap** — severity medium,
   likelihood medium. Mitigation: atomic admission, 75% alert, the 20%
   large-review gate; the cap is config and can be raised.
5. [H] **Business-rule checks stay shallow** — severity medium, likelihood
   high until Noé's docs system ships. Accepted risk: the docs land in each
   repo, agent-friendly, and Columba reads them with no extra configuration;
   meanwhile "human needed" on business-rule changes.

The missing external quality baseline is accepted (Skeptic sign-off,
2026-11-09); the Greptile comparison is the check.

## Kill criteria

**None for now — explicit methodology deviation (AGENTS.md).** Noé,
2026-11-18: "we were already seeing gains from Greptile ... it can only be
beneficial and it's currently highly requested by management."

## Decisions Log

- 2026-11-18 — From Spec round 3 (Noé): retention of transcripts and E2E
  evidence raised from 14 days to 1 year (golden data); latest tools and
  models, auto-updated; machine capacity made visible, bigger machine when
  queue waits pass a working day.
- 2026-11-18 — From Spec round 2 (Noé): review agents are independent and
  not limited (shell, web, Context7, full-auto Claude Code) — supersedes the
  Tech line "bounded tools, no shell, no web tools"; tours run locally on the
  dedicated machine; every integration with a staging system uses it,
  Connect API included; open web access accepted as a residual data risk.
- 2026-11-18 — From Spec round 1 (Noé): the anonymized copy is a staging DB
  wired to staging systems; the browser agent is available on every PR and
  tests what the PR affects where pertinent; replay 3 past PRs, not 20; no
  review deadline while unmerged. Whether agents may use a shell and docs
  tools (Context7) is open (Spec round 2): it touches the Tech line "no
  shell ... no web tools".
- 2026-11-18 — Static-only fallback deployment retired: it follows from r4 Q1
  (nothing ships without E2E). Recorded during Spec.
- 2026-11-18 — **Discover COMPLETE.** Next phase: `/spec`.
- 2026-11-18 — **Cynic signs off.** Strongest surviving objection: nothing
  goes live until E2E works, and E2E is the part that already stalled once
  (Alexandre's harness), so a slow E2E means no automated review at all for a
  long time. Proceeding is acceptable because the team keeps its manual agent
  + E2E reviews meanwhile, and the IT team can carry the work through the
  repo docs.
- 2026-11-18 — **Columba keeps no business rules of its own** (r4 Q2 b): it
  reads the per-repo docs as they are and asks a rule question only when the
  answer is needed to judge the change.
- 2026-11-18 — **Nothing goes live before E2E works** (r4 Q1 b): v1 must beat
  Noé's manual agent + E2E reviews and be automated.
- 2026-11-18 — **Started notice:** Columba comments on the PR when a review
  starts (Noé).
- 2026-11-18 — Maintenance runbooks and the "second developer drill" removed
  as process overhead (Noé: ship the product, don't overengineer).
- 2026-11-18 — **Engineer signs off.** Strongest surviving objection: nobody
  has measured whether the dedicated machine can run Odoo, a browser and
  anonymized-DB clones per PR at the team's PR rate, and cost per PR under
  "never a half review" is unknown. Proceeding is acceptable because the
  scripted layer is measured before E2E runs on every head, the 20-PR replay
  precedes paid expansion, and admission control prevents overspending.
- 2026-11-18 — Round 3 Q3 (business-rule docs arrive late) came back as a
  question ("what do you mean by slips?") → re-asked in plain words, round 4.
- 2026-11-18 — **Bot verdict** (r3 Q7): `COMMENT` review with a plain-word
  verdict, never APPROVE in v1. No emojis; professional, pedagogical,
  well-crafted.
- 2026-11-18 — **`/columba review` on outsiders' PRs** (r3 Q8): off in v1.
- 2026-11-18 — **Greptile** (r3 Q6): out of scope, managed by Noé; stays on.
- 2026-11-18 — **Large-review gate** (r3 Q5): above 20% of the monthly cap,
  wait for Noé's OK.
- 2026-11-18 — **E2E is part of v1** (r3 Q4, override of "after 2 weeks of
  static review").
- 2026-11-18 — **Alexandre's harness** (r3 Q2): Columba adopts `tours.yml`,
  fixed; the per-repo dispatcher PRs are closed once it lands.
- 2026-11-18 — **Second maintainers: the IT team** (r3 Q1, override), through
  the repo docs and their agents.
- 2026-11-18 — **Kill criteria and success metric dropped** (Q1, Q2): Noé —
  management demand, Greptile already showed gains. Recorded as a methodology
  deviation in AGENTS.md.
- 2026-11-18 — **Architecture accepted** (Q3, Q5, Q7): one controller on a
  dedicated on-prem machine holding every credential; bounded-tool static
  review; GitHub App permission split; employee-push proof before running code.
  Converged by Claude and Codex.
- 2026-11-18 — **Never a half review** (Q6): no fixed per-PR ceiling; budget
  scales with PR size; monthly cap is config (200 USD now).
- 2026-11-18 — **E2E in three layers on an anonymized real DB** (Q8): scripted
  tours (Alexandre's harness, fixed), agent-driven exploration, manual. E2E
  moves from v2 into scope.
- 2026-11-18 — **Agent may read the anonymized DB in full**; content goes to
  Anthropic's API, never to GitHub. Prerequisite: CI profile + fail-closed
  audit.
- 2026-11-18 — **Business rules** (Q9): read from Noé's upcoming per-repo
  agent-driven docs; questions for missing rules in the review.
- 2026-11-18 — **Employees** (Q10, part): the 9 org members. Alexandre is an
  outside collaborator; his merged work is trusted.
- 2026-11-18 — **Pilot repo:** CompassionCH/compassion-website for both
  slices.
- 2026-11-18 — Multi-company and shared modules across two instances added
  to scope.
- 2026-11-09 — **Skeptic signs off.** Strongest surviving objection: there is
  no external baseline for quality (no interviews, no CodeRabbit trial), so
  "useful" rests on the team's own reactions. Proceeding is acceptable
  because the credits are free and API-only (building costs only time).
- 2026-11-09 — **Weight changed standard → light.** Noé: no interviews
  ("they would be noise; I want us to build"). Internal tool, single
  owner-user, free credits: light is the playbook's weight for this.
- 2026-11-09 — Q12: owner Noé (IT team); hours/week defaulted, see Ops.
- 2026-11-09 — Q10: most likely death = nobody maintains it → risk.
- 2026-11-09 — Q8: human approves every merge in v1; reviews flag
  "human needed" for business-rule changes and public critical systems.
- 2026-11-09 — Q7: automatic review for org members only.
- 2026-11-09 — Q6: advisory — verdict, never merges in v1; self-merge is a
  long-term goal.
- 2026-11-09 — Q5: trigger on ready-for-review, with a triage step scaling
  the pipeline per PR.
- 2026-11-09 — Q4: v1 = diff review; E2E on a live Odoo = v2. _(Superseded
  2026-11-18: E2E in scope.)_
- 2026-11-09 — Q3: no CodeRabbit trial; build a long-term, iterable tool.
- 2026-11-09 — Q2: wedge = Odoo/Compassion-aware review. Budget is free
  API-only Anthropic credits → buying Greptile with it is impossible.
- 2026-11-09 — Q1: pain = quota first, then quality.
- 2026-11-04 — Weight set to **standard** (default). _(Superseded
  2026-11-09.)_
- 2026-11-04 — Project scaffolded via `/new-idea`; Discover round 1 (Skeptic)
  written.

## Open Questions

- [ ] Anthropic credit renewal date and workspace spend cap (Noé, no round
  needed).
- [ ] Noé's own agent + E2E review harness: where it lives, what to reuse,
  and what "better" means against it (Spec).
