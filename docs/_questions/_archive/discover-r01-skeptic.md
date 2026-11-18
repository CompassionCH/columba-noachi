# Discover — Round 1 — 2026-11-04
# Persona: Skeptic

Greptile already comments on two PRs out of three, CodeRabbit reviews public
repos for free, and Anthropic sells the same product. You want to build a
fourth reviewer with 200 USD a month. Before anything gets built: what is
missing, and why is building it cheaper than buying it?

Reply: answered in chat 2026-11-09 (see A-lines) <!-- `ok` = accept every default · `ok, Q3 b, Q7: <text>` = override some -->

## Research annex (agent-verified, cited)

Full entries with sources: `docs/evidence.md` → Research findings.

- **Volume:** 65 → 101 → 142 PRs opened per month (Aug → Oct 2026); 124 merged in Oct.
- **Greptile reach today:** greptile-apps[bot] commented on 96/142 Oct PRs (≈68%).
- **Greptile price:** reported ~1 USD per review credit, org-pooled since Oct 2026
  (heavier tiers 3–10 credits). 200 USD ≈ 200 Greptile reviews/month.
- **CodeRabbit:** free on public repos; 40 of our 57 repos are public, including the
  four busiest (compassion-switzerland, compassion-website, compassion-modules,
  compassion-accounting).
- **Anthropic Claude Code Review:** ~15–25 USD per PR → 2,100–3,500 USD/month at our
  volume. Off the table at this budget.
- **Our own budget math:** ~350 review passes/month → ~0.57 USD per pass. A diff-only
  Sonnet 5.5 review costs ~0.37 USD, Opus 5.5 ~0.70 USD (estimate). An E2E run with a
  live Odoo instance costs several times that.
- **Authors:** 9 public org members; AlexandrePhilibert (23 PRs) and loris-fab (13)
  are not public members — either outside collaborators or hidden membership.
- **Your manual reviews** (e.g. CompassionCH/compassion-website#443): 3 rounds, each
  with "what we tested", plus a correction. That is the quality bar the bot would be
  compared against.

## Premise

**Q1. [KEY]** "Greptile limits are reached" — is the pain the quota (PRs left
unreviewed) or the quality (reviews that miss what your manual ones catch)?
→ Default: **(c) both, quota first** · (a) quota only · (b) quality only
A1: a

**Q2. [KEY]** 200 USD buys ~200 Greptile reviews/month — about what the bot
could do itself. What would Columba do that Greptile cannot?
→ Default: **(a) Odoo/Compassion-aware review + run the module's tests** · (b) same as Greptile, just cheaper · (c) E2E testing on a live instance
A2: a — and the 200 USD are free Anthropic credits we receive; they can only be spent on the Anthropic API.

**Q3.** CodeRabbit is free on the 40 public repos. Do you trial it in parallel as
the baseline the bot must beat?
→ Default: **(a) yes, 4-week trial on the 4 busiest public repos** · (b) no, keep Greptile only · (c) replace Greptile on public repos with it
A3: b — no week-long trials; I want a long-term solution we can iterate on and build to fit our needs.

## Scope

**Q4. [KEY]** Your manual reviews have three layers. Which does v1 do?
→ Default: **(a) diff review + run existing unit tests; E2E later** · (b) diff review only · (c) all three, including E2E on a live Odoo
A4: a — unit tests could just be part of CI (could be integrated, not necessary here). E2E with a live Odoo for sure in v2; would be even better in v1.

**Q5. [KEY]** At ~0.57 USD per pass, reviewing on every push breaks the budget.
When does the bot review?
→ Default: **(a) on PR open/ready-for-review + on demand (`/columba review` comment or label)** · (b) every push · (c) on demand only
A5: Only when a PR is ready to be reviewed. Some PRs may not need the whole pipeline — not sure how to handle that; an intelligent system.

**Q6.** Advisory or gate? A bot that blocks merges gets disabled the first busy Friday.
→ Default: **(a) advisory comments only; never approves, never blocks** · (b) required check on private repos · (c) can approve trivial PRs
A6: At some point reliable enough to merge itself, but not now: only reviews, and it can say whether it approves or requests changes.

## Trust

**Q7. [KEY]** Public repos take outside PRs. Who gets an automatic review?
→ Default: **(a) org members + an allowlist of outside collaborators; anyone else only after a member labels the PR** · (b) members only · (c) everyone, read-only diff, no secrets in reach
A7: Not everyone — only org members. We have a lot of outside collaborators, not trustable.

**Q8.** AI-written PRs reviewed by AI share blind spots. What keeps the review independent?
→ Default: **(a) reviewer reads repo conventions + runs tests; a human still approves every merge** · (b) use a different model family than the author's agent · (c) accept the risk
A8: a for now, but reviews should flag when a human is needed: changes publicly visible on a critical system (e.g. donation platform), or changes to business rules. Purely technical changes (optimisations etc.) may need no human eventually — but not in v1; human stays in the loop in v1.

## Success, failure, owner

**Q9.** What number proves it works, 8 weeks after launch?
→ Default: **≥90% of eligible PRs reviewed within 30 min, ≥60% of bot comments marked useful (👍), spend ≤200 USD every month**
A9: Average time a PR waits from review to merge should fall drastically — reviews are currently the bottleneck, to the point we started semi-automated reviews.

**Q10.** If this dies within a year, what killed it?
→ Default: **(a) noise — the team stops reading** · (b) a bought tool got cheap enough · (c) nobody maintained it
A10: c

**Q11.** Kill criteria, decided now.
→ Default: **useful rate <40% at 2026-02-01, or spend >200 USD two months running → stop and buy Greptile credits instead**
A11: If it's not pertinent enough, or if with 200 USD/month we can't do something great.

**Q12.** Who maintains it, how many hours a week, and which 3 teammates will you
interview (evidence bar) by when?
→ Default: **Noe, ≤4 h/week; interview danpa32, Danielgergely, ecino by 2026-11-18**
A12: IT team of Compassion Switzerland, for now mainly me (Noé). No interviews — they would be noise; I want us to build.
