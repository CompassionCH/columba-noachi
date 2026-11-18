# Spec — Round 1 — 2026-11-18
# Persona: Skeptic

The draft PRD traces every requirement to a brief decision, and Codex's review
tightened it. What isn't written yet is the one thing that justifies the build:
how you'll know v1 beats what you already do by hand. If that bar isn't set
before building, "better" becomes whatever ships. The other four questions
change what gets built.

Reply: <!-- `ok` = accept every default · `ok, Q2 b` = override some -->

## Research annex (agent-verified, cited)

- **Your harness is the competitor.** Today an agent you launch upgrades a
  test copy of the DB, drives the pages in a real browser, pays in the
  payment provider's public sandbox, and reports pass/fail per scenario with
  screenshots. (evidence.md, 2026-11-18)
- **The pilot's critical tours sit in one module.** The donation and contact
  tours live in `my_compassion`, so a change in another module can break them.
  The PRD now picks tours by affected flow, not by touched module.
  (evidence.md, 2026-11-18)
- **Screenshots can't go on the PR.** GitHub has no official API to attach
  images to a comment, and screenshots of the anonymized copy must stay home
  anyway. The PR gets the steps and outcomes; screenshots stay on the machine
  for 14 days. ([GitHub CLI changelog](https://github.blog/changelog/2026-09-01-github-cli-media-in-issues-pull-requests-and-comments))
- **Pilot volume:** ≈24 merged PRs per 30 days; `18.0` already requires one
  human approval to merge. (evidence.md, 2026-11-18)

## Go-live

**Q1. [KEY]** G2 says v1 must "find what he finds, test more than he would by hand". What test proves it before going live?
→ Default: **(a) replay 20 past pilot PRs without posting; on those you reviewed (e.g. CompassionCH/compassion-website#443), Columba raises your blocking issues and runs at least one useful test you didn't. Then live.** · (b) go live once E2E works; judge on live PRs
A1:

## What gets built

**Q2. [KEY]** FR25: "for the PRs the triage selects, Claude drives the changed flow in a real browser". Which PRs?
→ Default: **(a) any change to what a visitor or back-office user sees or does (views, templates, controllers, JS, models behind a form); text, translation, docs and CI changes get the scripted tours only** · (b) only donation, checkout and payment changes · (c) every PR
A2:

**Q3. [KEY]** FR27: payments on test runs. Your harness pays in the provider's sandbox; anonymized data must not leave for the sandbox.
→ Default: **(a) fixture runs pay in the public sandbox with invented data; anonymized-copy runs use a stub** · (b) a stub everywhere, no outside call
A3:

**Q4. [KEY]** NFR2: "full review including E2E within 60 minutes for up to 500 changed lines". After how long is a review too late to help the author?
→ Default: **(a) 60 minutes** · (b) 2 hours · (c) same day
A4:

**Q5.** FR38: alerts (anonymized-copy build failed, test runner broken, 75% spend). Where do they go?
→ Default: **(a) an issue in the private columba-noachi repo, so the IT team sees it; your existing monitoring notices if Columba stops** · (b) e-mail to you only
A5:
