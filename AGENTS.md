# AGENTS.md — columba-noachi

## Methodology: project-builder

Weight: light <!-- light | standard | heavy — scales personas and the
evidence bar; see playbook → "Project weight". Change only with a dated
Decisions Log entry in the brief. -->

This project follows the studio playbook. Run `/discover` to drive phase 1 —
async Q&A rounds land in `docs/_questions/`, the brief at `docs/brief.md`. The
phase skills (`/discover`, `/spec`, …) are installed machine-wide and resolve
their own method assets; this project only needs the `## Methodology:
project-builder` marker above to opt in.

<!-- The brief/docs are the source of truth for project context, NOT Claude's
     memory. Because this is its own git repo, its memory, sessions, and AGENTS.md
     are isolated from every other project — nothing bleeds in or out. -->

## Project Overview

An always-on AI pull-request reviewer for Compassion Switzerland's GitHub organization (CompassionCH), private and public repos — in the spirit of CodeRabbit/Greptile — that relieves the Greptile quota bottleneck created by the growing volume of AI-agent-authored PRs, within a ~200 USD/month Anthropic API budget, and handles untrusted public-repo contributions safely.

<!-- Fill the rest in as discovery sharpens it. Suggested sections below; delete
     what you don't need yet. -->

## Tech Stack

- Python 3.12 controller with SQLite; review agents are Claude Code via the
  Python Agent SDK; PostgreSQL and Odoo 18 for tests; containers on the
  dedicated machine. See `docs/design.md`.
- Decisions: `docs/adr/`. Read the ADR of an area before changing its pattern
  or deviating from it.

## Coding Conventions

- ruff for lint and format; pytest for tests.
- Library and SDK APIs (Agent SDK, GitHub, Anthropic) change fast: check them
  with `find-docs` before writing code against them.

## Git

- Branch + commit conventions: TBD per project.
- Agents may commit and push. `.claude/settings.json` denies only destructive
  git (force-push, rebase, hard reset, force-clean, branch -D, PR merge/close).

## Methodology deviations

(Document any divergence from the playbook here, explicitly. Silent deviation
is forbidden — see the playbook.)

- **2026-11-18 — No kill criteria and no success metric (for now).** The
  playbook makes ≥2 kill criteria mandatory even at light weight. Noé dropped
  them: management is asking for the tool and Greptile already showed gains,
  so "it can only be beneficial". Discover's exit check treats "Kill criteria"
  as waived by this entry. Revisit if the monthly cap becomes the bottleneck
  or Greptile is to be turned off.
- **2026-11-18 — Shorter question rounds allowed.** A round may carry fewer
  than the playbook's 8–12 questions: only those whose answer changes the design.
  Noé's standing feedback (2026-11-09): rounds were too nitpicky; he answers
  inline in chat.
- **2026-11-18 — Design written directly, without a `/design` skill.** The
  playbook's Design phase has no skill yet; Noé: "no need to over engineer".
  `docs/design.md` and `docs/adr/` are the phase's output; no Q&A rounds.
- **2026-11-18 — Design debated before Design.** Big architecture decisions
  were settled during Discover in a Claude ⇄ Codex debate, because they drive
  scope and security. The debate notes stay local (`docs/_collab/`, gitignored);
  the brief's Tech section holds the result; ADRs come in the Design phase.

## Confidentiality

This repo is pushed to the CompassionCH organization. Commit only docs that
help agents working on the project. **Never** write infrastructure details
(machine names, addresses, specs, network or backup layout) here; refer to
"the dedicated on-premises machine" and the like. Infrastructure sources are
confidential and read-only for agents. Describe security weaknesses of
internal tools by what must be true, not as an exploit list.
