# Columba Noachi — Evidence Log

_External reality only — the founder's own beliefs do not go here. This file is
what lets a brief claim earn its **[E]** grade; it is also what the Discover
evidence bar counts (see playbook → Project weight). Newest first in every
section._

## Conversations

_(One entry per conversation with a real person: date, who (and whether they
match the ICP — yes/no), the trigger quote **verbatim in their words**, what
they do today instead, what they said about price. Your summary of your own
pitch is not evidence; their words are.)_

_None yet. Standard weight needs ≥3 — here: IT-team members who author or
review PRs in CompassionCH, asked what they do with today's Greptile comments
and what a review would have to contain for them to act on it._

## Channel tests

_(For an internal tool: a pilot on a few repos, with the success number written
down before starting.)_

- **2026-11-23 — First reviews on real PRs, and a model calibration.** Live,
  Opus 5.5 high reviewed compassion-website #448, #444, #440 and #433 in about
  5 minutes each for 0.47–0.77 USD; on #440 it caught a real problem (the
  public photo route serves full originals with GPS metadata to anonymous
  visitors). The same five PRs (with the #456 test PR) were then reviewed in
  dry run with three setups:

  | Setup | Cost for 5 PRs | Average time | Important issues found |
  |---|---|---|---|
  | Sonnet 5.5, high effort | 0.77 USD | 2.6 min | the two security bugs (#456, #440); missed the portal-invitation issue (#433) and the translation issue (#444) |
  | Opus 5.5, high effort | 3.28 USD | 4.8 min | all of the above |
  | Opus 5.5, max effort | 16.94 USD | 14.1 min | the same as Opus high, nothing more |

  Opus 5.5 at high effort is the best value: max effort costs five times as
  much, takes three times as long and found nothing more. One review costs
  0.19–1.32 USD with Opus high. Source: Columba's ledger and the dry-run
  findings (`var/calib-*`, local). Confidence: medium (five PRs).

## Research findings

- **2026-11-18 — Claude Code deletes its own transcripts after 30 days by
  default.** `cleanupPeriodDays` (default 30) removes session transcripts at
  startup; set it higher to keep them. Source:
  [Claude Code settings](https://code.claude.com/docs/en/settings); several
  user reports of silent deletion (e.g.
  [claude-code #62959](https://github.com/anthropics/claude-code/issues/62959)).
  Confidence: high.
- **2026-11-18 — Agent SDK full-auto mode.** `permissionMode:
  "bypassPermissions"` skips permission prompts and subagents inherit it; a
  matching `ask` rule in settings still routes to the approval callback. So an
  unattended reviewer must run without interactive ask rules. Source:
  [Agent SDK permissions](https://code.claude.com/docs/en/agent-sdk/permissions).
  Confidence: high.
- **2026-11-18 — Leading reviewers run the repo's own linters.** CodeRabbit
  runs ruff, ESLint, Semgrep and secret scanners in a sandbox on every PR,
  using the repo's configuration when present. Source:
  [CodeRabbit tools](https://docs.coderabbit.ai/tools/). Confidence: medium
  (vendor docs).
- **2026-11-18 — Claude Code can run without non-essential traffic.**
  `CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC` opts out of telemetry, error
  reporting, feedback and surveys at once (it also disables auto-update).
  Source: [Claude Code data usage](https://code.claude.com/docs/en/data-usage).
  Confidence: medium (verify against the pinned version).
- **2026-11-18 — Noé's own review practice today (the bar v1 must beat).**
  In his Odoo 18 workspace he launches agents by hand: an E2E tester (Opus)
  upgrades a test copy of the database with the code under test, switches
  crons off and cancels queued jobs before any boot and again after an
  upgrade, drives the real pages in a browser through `agent-browser`, runs
  payment flows in the provider's public sandbox, stops before any real
  external service, and reports one line per scenario (pass / fail / blocked)
  with screenshots. A review-comment triage agent (Sonnet, read-only) rates
  findings `info` / `concern` / `blocker` and proposes fixes. Source: the
  agent definitions in that workspace. Confidence: high.
- **2026-11-18 — Pilot repo facts.** `CompassionCH/compassion-website`:
  public, default branch `18.0`, 17 modules, among them donation
  (`website_sale_donation`) and a PayU payment module
  (`my_compassion_payment_payu_gpo`); tour tests in `my_compassion`
  (donation flow, contact us); 87 PRs merged 2026-08-01 → 2026-11-18 (≈24
  per 30 days). Branch protection on `18.0` requires 1 approving review (not
  enforced for admins). Source: `gh`. Confidence: high.
- **2026-11-18 — No official API attaches images to a PR comment.** GitHub
  has no REST or GraphQL endpoint for comment attachments; the CLI's
  `--attach` (gh 2.99) needs write permission on the repo. Sources:
  [GitHub CLI changelog 2026-09-01](https://github.blog/changelog/2026-09-01-github-cli-media-in-issues-pull-requests-and-comments),
  [community #28219](https://github.com/orgs/community/discussions/28219).
  Confidence: medium.
- **2026-11-18 — Odoo selects tests by class without retagging.** The
  `--test-tags` spec is `[-][tag][/module][:class][.method]`, e.g.
  `/account:TestAccountMove.test_x`. So the harness can run named tour classes
  even though they are tagged only `post_install`. Sources:
  [Odoo 16 testing reference](https://cdn.odooapp.cn/documentation/16.0/developer/reference/backend/testing.html),
  [Odoo 17 unit-test tutorial](https://www.odoo.com/documentation/17.0/developer/tutorials/unit_tests.html),
  [Odoo 18 testing reference](https://www.odoo.com/documentation/18.0/developer/reference/backend/testing.html).
  Confidence: medium (spec unchanged 16 → 18; confirm on an 18.0 run).
- **2026-11-18 — GitHub App installation tokens expire after 1 hour.**
  Source: [Authenticating as a GitHub App installation](https://docs.github.com/en/enterprise-cloud@latest/apps/creating-github-apps/authenticating-with-a-github-app/authenticating-as-a-github-app-installation).
  Confidence: high.
- **2026-11-18 — Anthropic API data is not used for training by default;
  stateful features keep data longer.** "Retained data is never used for model
  training without your express permission." Zero-data-retention (ZDR)
  arrangements exist for eligible Messages API features; Claude Managed Agents
  (cloud) is not ZDR-eligible and "transcripts persist until you delete them";
  Files API files persist until deleted. Source:
  [API and data retention](https://platform.claude.com/docs/en/manage-claude/api-and-data-retention).
  Confidence: high.
- **2026-11-18 — Two Odoo 18 instances share modules.** Nordic (with Odoo
  Enterprise) and Switzerland–Poland (one multi-company instance); shared base
  modules (e.g. compassion-modules) run in both. Source: Noé (system owner),
  consistent with the org's repos (compassion-nordic, compassion-modules, the
  base aggregator). Confidence: high.
- **2026-11-18 — The team's DB anonymizer works on the real Odoo 18 DB, with
  known gaps.** `CompassionCH/tools` → `db_anonymizer`, merged f23eaf1
  (2026-09-23); verified on a full restore of the production DB on 2026-09-02
  (every policy step passed). Its handover lists gaps a CI copy must close
  (system parameters holding integration credentials, derived donor views,
  some residual identifiers). Its non-interactive `--audit` returns exit 0 even
  when the report says `AUDIT FAILED` (`anonymizer/cli.py`, both
  non-interactive paths), so automation can't rely on it as is. Source: the
  tool's code and its T1910 verification notes. Confidence: high.
- **2026-11-18 — Odoo tour tests and a CI harness already exist.** Merged tour
  tests (`HttpCase.start_tour`): compassion-switzerland (new donor onboarding,
  create a sponsorship, Write & Pray sponsorship, event registration),
  compassion-modules (interaction resume), compassion-website (donation flow,
  contact us), plus a fake Compassion Connect API for tests
  (CompassionCH/compassion-modules#2148). Open since 2026-09-17, blocked on
  secrets setup: CompassionCH/addons-compassion-switzerland#3 (`tours.yml`,
  `workflow_dispatch`, fresh Odoo 18 DB without demo, `--test-tags tours`),
  CompassionCH/compassion-switzerland#1827 and
  CompassionCH/compassion-modules#2159 (per-repo dispatchers holding a PAT).
  Gap: on `18.0` the tour test classes are tagged only
  `post_install`/`-at_install`, so `--test-tags tours` selects none. Source:
  `gh` and the files on `18.0`. Confidence: high.
- **2026-11-18 — A per-repo `pull_request` workflow can't protect a secret
  from a branch writer.** For same-repo branches the workflow definition comes
  from the PR head, so anyone with write access can edit it to read its
  secrets; fork PRs get no secrets. Source:
  [GitHub Actions secure use](https://docs.github.com/en/actions/reference/security/secure-use).
  Confidence: high.
- **2026-11-09 — Budget is free, API-only credits.** The 200 USD/month are
  Anthropic API credits granted to Compassion Switzerland; they cannot buy
  any other product (e.g. Greptile). Source: Noé (account owner), checkable
  in the Anthropic console. Confidence: high.
- **2026-11-09 — Baseline open → merge time (Oct 2026).** 125 merged PRs
  created in Oct: median 3.1 h, p75 41.3 h, p90 94.2 h, mean 31.6 h.
  Source: `gh search prs --owner CompassionCH --created 2026-10-01..2026-10-31
  --merged` (createdAt → closedAt; includes drafts' time as draft).
  Confidence: medium (open, not ready-for-review, is the start point).
- **2026-11-09 — AlexandrePhilibert and loris-fab are outside
  collaborators**, not private members (`orgs/CompassionCH/members/<login>`
  → 404; both listed in `outside_collaborators`, 28 in total). Source:
  GitHub API. Confidence: high.
- **2026-11-09 — No test CI.** The four busiest repos (compassion-switzerland,
  compassion-modules, compassion-website, compassion-accounting) have only
  `.github/workflows/pre-commit.yml`; no workflow runs Odoo tests. Source:
  GitHub contents API. Confidence: high.
- **2026-11-09 — Bot approvals and branch protection.** An approval from a
  GitHub App (or machine user) counts toward "required approvals"; one
  posted with Actions' `GITHUB_TOKEN` does not (GitHub blocked that in
  2022). Sources: [GitHub changelog 2022-01-13](https://github.blog/changelog/2022-01-13-github-actions-prevent-github-actions-from-approving-pull-requests),
  [community #181487](https://github.com/orgs/community/discussions/181487),
  [CodeRabbit approval policies](https://docs.coderabbit.ai/pr-reviews/approval-policies).
  Confidence: medium (forum + vendor docs; verify in Design).
- **2026-11-09 — OCA ships a CI image for Odoo tests.** `ghcr.io/oca/oca-ci/
  py3.x-odoo<ver>` runs as a GitHub Actions job container with a Postgres
  service; helper commands install addons, init the DB and run tests.
  Source: [OCA/oca-ci](https://github.com/OCA/oca-ci). Confidence: medium.
- **2026-11-04 — PR volume is growing fast.** CompassionCH opened 65 PRs in
  Aug 2026, 101 in Sep, 142 in Oct; 124 merged in Oct. Source: GitHub search
  API (`org:CompassionCH is:pr created:<month>`). Confidence: high.
- **2026-11-04 — Repos: 57 total, 40 public, 17 private.** Most active
  (Sep–Nov): compassion-switzerland (public), compassion-website (public),
  compassion-modules (public), compassion-accounting (public), tools (private).
  Source: `gh repo list CompassionCH`. Confidence: high.
- **2026-11-04 — Authors are a small, known set.** Since Aug 2026 on public
  repos: danpa32 88, Danielgergely 87, ecino 46, davidwul 30,
  AlexandrePhilibert 23, NoeBerdoz 14, loris-fab 13, jordyBSK 2, Copilot 2,
  dependabot 1. Org members (public list): Danielgergely, danpa32, davidwul,
  duvenhage, ecino, jordyBSK, lmarklund, NoeBerdoz, valentin-fmr —
  **AlexandrePhilibert and loris-fab are not public org members** (confirmed
  outside collaborators 2026-11-09, see above). Source: GitHub API. Confidence: high
  on counts, medium on membership (private memberships are hidden).
- **2026-11-04 — Greptile already covers most PRs.** greptile-apps[bot]
  commented on 96 of the 142 PRs opened in Oct 2026 (≈68%). Source: GitHub
  search `commenter:greptile-apps[bot]`. Confidence: high.
- **2026-11-04 — Manual reviews are deep and multi-round.** Example:
  CompassionCH/compassion-website#443 got three review rounds from NoeBerdoz
  (each with "what we tested"), a correction comment, author replies with
  fix commits, then approval. Source: PR reviews API. Confidence: high.
- **2026-11-04 — Greptile pricing: ~$1 per review credit** (reported move in
  Oct 2026 to org-pooled credits, no seat fee; earlier $30/seat for 50
  reviews + $1 overage). Heavier review tiers cost 3–10 credits. Sources:
  [usagepricing timeline](https://www.usagepricing.com/blueprint/activity/greptile-2026-10-23-pro-seat-fee-dropped),
  [usagepricing blueprint](https://www.usagepricing.com/blueprint/greptile),
  [dev.to review](https://dev.to/jovan_chan_9500711396d4e6/greptile-review-2026-82-bug-catch-rate-the-1review-trap-and-who-should-pay-30month-4jao).
  Confidence: medium (third-party trackers; verify on greptile.com/pricing).
- **2026-11-04 — CodeRabbit is free on public repos.** Private repos need a
  paid plan (~$24/dev/month yearly). Sources:
  [aicodereview.cc](https://aicodereview.cc/blog/is-coderabbit-free),
  [toolradar](https://toolradar.com/compare/coderabbit-vs-codex-cli).
  Confidence: medium (verify on coderabbit.ai/pricing).
- **2026-11-04 — Anthropic's own Claude Code Review costs ~$15–25 per PR**
  (token-billed, Team/Enterprise, GA reported 2026-10-15). At 142 PRs/month
  that is ~$2,100–3,500/month — 10–17× this project's budget. Sources:
  [The Register](https://www.theregister.com/2026/03/09/anthropic_debuts_code_review/),
  [aicodereview.cc](https://aicodereview.cc/blog/claude-code-review),
  [digitalapplied](https://www.digitalapplied.com/blog/claude-code-review-generally-available-levels-cost).
  Confidence: medium.
- **2026-11-04 — Claude API prices (per MTok, input/output):** Opus 5.5
  $4/$20 (cache read $0.20); Sonnet 5.5 $2/$10 (cache read $0.20); Haiku 5.5
  $0.10/$0.50. Batch API is 50% off (async). Source: Anthropic claude-api
  skill model table, cached 2026-10-06. Confidence: high.
- **2026-11-04 — Fork-PR secret safety.** `claude-code-action` on
  `pull_request` gets no secrets on fork PRs (safe, but skips community PRs);
  `pull_request_target` gets secrets and must never execute PR code. Common
  gating: author association MEMBER/OWNER. Sources:
  [stellar/actions#103](https://github.com/stellar/actions/pull/103),
  [Uniswap/docs#1139](https://github.com/Uniswap/docs/pull/1139),
  [systemprompt guide](https://systemprompt.io/guides/claude-code-github-actions).
  Confidence: medium (read the action's `docs/security.md` in Design).
