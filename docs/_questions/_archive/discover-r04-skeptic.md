# Discover — Round 4 — 2026-11-18
# Persona: Skeptic

The rotation restarts on the weakest answers. Round 3 settled maintenance,
spend, the verdict and outsiders' PRs. Two gaps remain. "E2E in v1" doesn't say
whether anyone gets a review before E2E works. Round 3's Q3 came back as a
question, so it is re-asked in plainer words.

Reply: answered in chat 2026-11-18 (see A-lines).

## Research annex (agent-verified, cited)

- **The quota pain doesn't need E2E.** Greptile reviewed ≈68% of PRs in
  October (96/142). A static review alone covers the rest. (evidence.md,
  2026-11-04)
- **E2E has fix-first work before its first result.** On `18.0` the tour test
  classes aren't tagged, so the harness selects nothing until they are. The
  anonymized database also needs its CI profile and an audit that actually
  fails, before any agent touches it. (evidence.md, 2026-11-18)

## Scope

**Q1. [KEY]** E2E is in v1, but the static review will work weeks before E2E does. Does it go live on compassion-website meanwhile?
→ Default: **(a) yes: the static review goes live as soon as it works; v1 is complete when E2E runs too** · (b) no: nothing goes live until E2E works
A1: (b). Noé already reviews with agents + E2E from his own harness, launched by hand; he needs something better and automated, not something worse.

## Business rules

**Q2. [KEY]** (Re-asked: "slips" meant "arrives late".) Say your docs system ships three months later than planned. Until then Columba has no written rules: where do the rule questions it raises go?
→ Default: **(a) asked in the review, and also kept in one list per repo that your docs system imports as its first content** · (b) asked in the review only, nothing kept
A2: (b). Columba keeps no business rules of its own (they would drift from the ones developers' agents write); it asks only when the question is pertinent and needed. The per-repo docs will be in-repo and agent-friendly, so they should work with no extra configuration.
