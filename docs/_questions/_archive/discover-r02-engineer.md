# Discover — Round 2 — 2026-11-09
# Persona: Engineer

The premise survived: free API-only credits make building the only way to
spend them, and members-only closes the worst injection door. Now the system.
Two answers bounced for lacking a number ("drastically", "not pertinent
enough") — they come first. Then: where it runs, what it may approve, and how
it decides how much to spend on a PR.

Reply: answered in chat 2026-11-18 (see A-lines); architecture settled in a Claude ⇄ Codex design debate and accepted by Noé.

## Research annex (agent-verified, cited)

Full entries with sources: `docs/evidence.md` → Research findings.

- **Baseline (Oct 2026, 125 merged PRs):** open → merge median **3.1 h**,
  p75 **41 h**, p90 **94 h**. The median is already fast; the pain sits in the
  tail. That is where the success metric belongs.
- **Bot approvals:** an APPROVE from a **GitHub App** counts toward branch
  protection's "required approvals"; one from Actions' `GITHUB_TOKEN` does
  not. So "the bot can approve" plus "1 required approval" = the author can
  merge with no human. ([changelog](https://github.blog/changelog/2022-01-13-github-actions-prevent-github-actions-from-approving-pull-requests),
  [community #181487](https://github.com/orgs/community/discussions/181487))
- **No test CI exists:** the four busiest repos run only `pre-commit.yml`.
  "Tests are CI's job" means someone builds that CI. OCA's `oca-ci` image
  is the standard way to do it ([OCA/oca-ci](https://github.com/OCA/oca-ci)).
- **Outside collaborators:** AlexandrePhilibert (23 PRs) and loris-fab (13)
  are confirmed outside collaborators — members-only skips ≈13% of recent
  public-repo PRs.
- **Runtime options:** (a) GitHub Actions, one reusable workflow in a central
  repo, called from each repo (57 repos → org ruleset or a one-line caller
  per repo); runs on GitHub's runners, no server. (b) A GitHub App with a
  webhook server: one install covers every repo, but you host and monitor a
  service. Both can post as a GitHub App identity.

## Bounced from round 1 (vibes → numbers)

**Q1. [KEY]** "Wait time falls drastically" bounced: no number. The tail is
the pain (p75 41 h). What's the 8-week target?
→ Default: **p75 open → merge ≤ 12 h, and bot review posted ≤ 15 min after ready-for-review on ≥ 90% of eligible PRs** · (b) median ≤ 2 h · (c) <your number>
A1: No success target for now (management demand; Greptile already showed gains). Recorded as a methodology deviation.

**Q2. [KEY]** "Not pertinent enough" bounced: no threshold, no date. Buying
Greptile is no longer the fallback. What stops the project, checked when?
→ Default: **on 2027-03-01: < 50% of bot reviews get 👍 or a fix commit, or p75 merge time not down ≥ 50% → stop, keep Greptile only**
A2: No kill criteria for now, same reason. Methodology deviation.

## System

**Q3. [KEY]** Where does it run?
→ Default: **(a) GitHub Actions reusable workflow + a CompassionCH GitHub App as the posting identity** · (b) GitHub App + webhook server on our infra · (c) <other>
A3: Superseded: one controller on a dedicated on-premises machine Noé provides, separate from production; holds every credential; source repos hold no Columba secret.

**Q4. [KEY]** If the App approves and a repo requires 1 approval, the bot alone
unlocks the merge — that's self-merge by the back door. What does "approve" post?
→ Default: **(a) verdict in a COMMENT review (✅ / ❌); REQUEST_CHANGES allowed, real APPROVE not in v1** · (b) real APPROVE, and branch protection requires 1 human approval besides the bot · (c) real APPROVE, accept it
A4: Not answered — rolls into round 3.

**Q5. [KEY]** "An intelligent system" decides how much pipeline a PR gets. Define it.
→ Default: **(a) rules skip trivial PRs (dependabot, `.po` only, docs only); Haiku 5.5 classifies the rest as light (Sonnet 5.5) or full (Opus 5.5, also any "human needed" PR)** · (b) always full · (c) author picks with a label
A5: Deterministic triage, Sonnet review with focused subagents, rare Opus second opinion; budget scales with PR size, never a half review.

**Q6.** Credits run out on the 22nd. Then what?
→ Default: **soft alert at 150 USD, hard stop at 190 USD: no more reviews that month, one comment per PR saying so** · (b) downgrade everything to Sonnet light · (c) no guard
A6: Monthly cap is config (200 USD now, adjustable, e.g. 250); atomic admission at 95%, alert at 75%; work that can't fit is deferred.

**Q7.** "Odoo-aware" needs context beyond the diff. How does the reviewer get it?
→ Default: **(a) read-only checkout; the agent reads files on demand (manifest, dependent modules, repo `AGENTS.md`), capped at N turns** · (b) diff + fixed context only (cheaper, shallower)
A7: (a)-like, with bounded controller-implemented tools reading the exact SHA; no shell, no PR-supplied skills.

## Scope edges

**Q8.** Tests are "CI's job", but no CI runs tests. Who builds that, and does it block v1?
→ Default: **(a) separate track, not blocking v1: add an `oca-ci` test workflow to the 4 busiest repos; the review reads its result when present** · (b) reviewer runs the tests itself · (c) out of scope
A8: Reuse Alexandre's Odoo tour harness (fixed) + agent-driven exploration + the manual process: three E2E layers. E2E on an anonymized copy of the real DB, on-prem.

**Q9.** "Human needed" = business rules or public critical systems. Name them,
or the flag is a guess.
→ Default: **a per-repo `.columba.yml` of critical paths; seed: compassion-website donation/payment modules, compassion-accounting, anything touching sponsorship/child data** · (b) let the model judge, no list
A9: Rules are in people's heads; Noé is building an agent-driven docs system per repo (ADR, coding rules, business rules). Columba reads it from the base branch and asks questions for missing rules.

**Q10.** Outside collaborators (≈13% of PRs) get nothing today. Can a member
trigger a review on their PR?
→ Default: **(a) yes: a member comments `/columba review`; the workflow runs from the base branch, diff-only, no code execution** · (b) no, never
A10: 9 org members = employees; Alexandre is an outside collaborator (former employee, merged work trusted). `/columba review` for outsiders not answered — rolls into round 3.
