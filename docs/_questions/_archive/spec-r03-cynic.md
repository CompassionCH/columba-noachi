# Spec — Round 3 — 2026-11-18
# Persona: Cynic

The PRD now describes the reviewer you actually want: unlimited agents, every
PR, staging everywhere, nothing live before E2E works. That is the most you can
ask of one modest machine and one busy owner. This round asks what happens when
reality pushes back. These are the last questions of the Spec phase.

Reply: answered in chat 2026-11-18 (see A-lines).

Also answered in chat: keep agent transcripts and E2E evidence longer than 14 days, as "golden data" for improving Columba → 1 year (FR39).

## Research annex (agent-verified, cited)

- **Full-auto has one trap.** In the Agent SDK, `bypassPermissions` skips
  prompts, but an `ask` rule in settings still stops the agent, and subagents
  inherit the parent's mode. So the review machine must not inherit
  interactive guardrails meant for developers' laptops.
  ([Agent SDK permissions](https://code.claude.com/docs/en/agent-sdk/permissions))
- **Claude Code changes weekly.** An unattended reviewer that auto-updates can
  change behavior between two reviews of the same PR, and turning off
  non-essential traffic also turns off auto-update.
  ([Claude Code data usage](https://code.claude.com/docs/en/data-usage))
- **Pilot load:** ≈24 merged PRs per 30 days, plus follow-up pushes; every one
  now gets agents, Odoo servers and a browser. (evidence.md, 2026-11-18)

## When reality pushes back

**Q1. [KEY]** The build takes twice as long as hoped. Which requirement goes first so v1 still ships?
→ Default: **(a) the draft tour tests (FR28) and the per-instance module inventory (FR21; the review still flags shared-module impact from the code)** · (b) the company-by-company E2E runs (FR26)
A1: (a).

**Q2. [KEY]** FR44: "at most N at a time (default 2)". The machine turns out too small and reviews queue for a day. Then?
→ Default: **(a) keep queueing; if the queue regularly passes one working day, you provide a bigger machine** · (b) plan a bigger machine before go-live
A2: (a), and the bottleneck must be easy to see, so Noé can provide or buy a bigger machine if justified → FR46.

**Q3. [KEY]** Claude Code and the plugins update often. Unattended agents on "latest" can change behavior silently.
→ Default: **(a) versions pinned in this repo, bumped on purpose (by you or the IT team's agents)** · (b) always the latest version
A3: (b), risk accepted: tools and AI move fast; he wants auto-update, e.g. a new Opus model used as soon as it's out.
