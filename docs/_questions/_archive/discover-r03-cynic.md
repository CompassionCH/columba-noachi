# Discover — Round 3 — 2026-11-18
# Persona: Cynic

The design survived two personas and a two-model debate; it's good. That's the
danger: it now has a controller, a harness, a weekly anonymized DB, three E2E
layers and a docs-system dependency, all owned by one busy person. Columba won't
die of a bad idea. It'll die of upkeep. These questions are about that.

Reply: answered in chat 2026-11-18 (see A-lines). Q3 came back as a question and rolls into round 4.

## Research annex (agent-verified, cited)

- **The E2E harness already stalled once.** Alexandre's three CI PRs have sat
  open since 2026-09-17, blocked only on secrets setup, and their author has
  left. On `18.0` the tour test classes aren't tagged `tours`, so the harness
  would select nothing. Scripted E2E needs an owner, not just a merge.
  (evidence.md, 2026-11-18)
- **Anthropic keeps API data out of training, but stateful features keep it
  longer** (Managed Agents transcripts and Files persist until deleted), so the
  anonymized-DB path stays on the plain Messages API.
  ([API and data retention](https://platform.claude.com/docs/en/manage-claude/api-and-data-retention))
- **Greptile stays installed** on the pilot today (≈68% coverage in Oct). Two
  bots on one PR double the reading load, and developers react to noise by
  skimming both. (evidence.md, 2026-11-04)

## Upkeep

**Q1. [KEY]** Month 6: you're on another project and the weekly anonymized DB
has failed for three weeks; nobody noticed. Who besides you can fix Columba?
→ Default: **(a) one named employee co-owns it from slice 2 (you name them)** · (b) you alone, accepted risk
A1: Override. The Compassion IT team: the developers already have repo access, and with the documentation in the repo their agents can maintain and build on Columba.

**Q2. [KEY]** Alexandre's harness PRs are orphaned. Who adopts them, and in what form?
→ Default: **(a) Columba's slice 2 adopts `tours.yml` (fixed: tags, controller dispatch, no PATs) and the per-repo dispatcher PRs are closed** · (b) an employee merges them as they are now
A2: ok (a).

**Q3. [KEY]** Business rules wait on your docs system "coming soon". It slips three months. Then?
→ Default: **(a) Columba writes its unanswered business-rule questions to one file per repo that your docs system imports later** · (b) rule checks wait for the docs system
A3: Not answered. Noé asked what "slips 3 months" means → re-asked in plain words, round 4.

## Scope

**Q4. [KEY]** Three E2E layers plus multi-company is a year of weekends. When does E2E work start?
→ Default: **(a) after static review has run 2 weeks on compassion-website** · (b) in parallel from day one
A4: Override. "No, I want E2E in v1."

**Q5. [KEY]** "Never a half review" meets a 200 USD cap: one migration PR can eat a quarter of the month.
→ Default: **(a) a review estimated above 20% of the monthly cap waits for your OK (one PR comment)** · (b) always run it
A5: yes (a).

**Q6.** Two bots on one PR get skimmed. What happens to Greptile on repos where Columba runs?
→ Default: **(a) both on the pilot for 4 weeks to compare, then Greptile off there** · (b) keep both · (c) Greptile off from day one
A6: Override. Noé manages Greptile himself; out of Columba's scope. It is a free small review, fine to keep.

## Rolled from round 2 (unanswered)

**Q7.** If the bot can APPROVE and a repo needs one approval, the bot alone unlocks the merge.
→ Default: **(a) `COMMENT` reviews with a ✅/❌ verdict, never APPROVE in v1** · (b) APPROVE, plus one required human approval
A7: yes (a), with: no emojis; professional, pedagogical, well-crafted reviews.

**Q8.** An outsider's PR gets nothing. Can an employee request a review of it with `/columba review`?
→ Default: **(a) off in v1** · (b) yes: one static pass for that commit, never E2E
A8: ok (a), off in v1.
