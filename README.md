<picture>
  <source media="(prefers-reduced-motion: no-preference)" srcset="docs/brand/readme-banner.svg#return-flight">
  <img src="docs/brand/readme-banner.svg" alt="A white dove carries a forked sprig over a blue river that splits and rejoins.">
</picture>

# Columba Noachi

_Noah's dove, flying ahead of every merge._

When the flood began to recede, Noah sent a dove out over the water. The
first time, it found nowhere to land and came back with nothing. A week
later it came back with a fresh olive leaf in its beak, and Noah knew the
ground was there: it was safe to step out.

Columba does that job for our pull requests. Before anyone merges, it flies
ahead over the change, reads it closely, and comes back with what it found:
either the olive leaf (*no blocking issues*, safe to land) or a clear account
of what still needs fixing. And when the water is too deep for a machine to
judge, it says so plainly: a human needs to look before the merge.

(On the banner, the river splits and joins again, like a branch and its
merge. Columba Noachi is also the old name of a small constellation in the
southern sky.)

## Why it exists

In August 2026 our GitHub organization opened 65 pull requests. In
September, 101. In October, 142. Most of that growth came from AI coding
agents: they write changes much faster than people can read them, and code
review became the bottleneck. Greptile helped, but its quota runs out
quickly, and a generic reviewer doesn't know our Odoo stack, our two
instances or our rules.

So I built Columba: an always-on reviewer, made for Compassion Switzerland.

## What it does on a pull request

When a team member opens a pull request or pushes to one, Columba:

1. posts a short comment saying it has started, and a **Columba review**
   check that shows each step as it happens;
2. reviews the change in an isolated container with Claude Code, like a
   senior Odoo 18 developer would: correctness, security, Odoo
   conventions, the code that calls what changed, and the effect on each
   instance (Switzerland–Poland and Nordic);
3. publishes one review on the PR:
   - a plain verdict: *No blocking issues* or *Changes requested*;
   - **Human review needed before merge**, only when a person really has
     to decide something (a business rule, a public donation or
     sponsorship flow, a question only the team can answer);
   - the findings, ranked **Must fix**, **Should fix** and **Suggestion**,
     each written on the exact line with what is wrong, why it matters and
     how to fix it;
   - who did the work and what it cost, for example
     `Done by: Claude Opus 5.5 · high effort · Claude Code 2.1.330 · 0.68 $`.

It never approves, never merges and never uses GitHub's "request changes"
state: people stay in charge of the merge. A new push replaces the review of
the previous commit.

## Made for Compassion Switzerland

- **Our rules, not its own.** Columba reads each repository's own agent
  docs, ADRs and the team's code rules, and uses the team's levels. It keeps
  no business rules of its own; when a change touches one, it asks.
- **Team members only.** It reviews pull requests from the team, and only
  runs code from a branch whose latest push came from a team member, so
  outside contributions to public repositories can't reach anything
  sensitive.
- **Keys stay outside.** The review agents get no key that can post on
  GitHub or spend money freely: every model call goes through a metering
  proxy that holds each review to its own budget.
- **Personal data stays home.** End-to-end tests will run on an anonymized
  copy of the database, and nothing derived from it ever reaches GitHub.
- **A fixed budget.** About 200 $ a month, with an alert at 75% and an
  explicit OK for any unusually large review. A review costs well under a
  dollar today.

## Where it stands

- **Done:** the first full slice. Polling, the queue, the money rules,
  reviews in containers, publication and restart safety, tested end to end
  on a test PR and then, on 23 November 2026, as a preview on four real
  `compassion-website` pull requests.
- **Next:** end-to-end tests. Odoo runs the PR's code on an anonymized copy
  of the database, the tour tests run, and an agent drives a real browser
  through the flows the change touches.
- Until go-live, Columba only reviews the pull requests it is told to.

## For maintainers

- How to set it up, run it and look inside: [`docs/operations.md`](docs/operations.md).
- What gets built and why: [`docs/brief.md`](docs/brief.md),
  [`docs/prd.md`](docs/prd.md),
  [`docs/design.md`](docs/design.md), [`docs/adr/`](docs/adr/) and the build
  stories in [`docs/stories/`](docs/stories/).
- Instructions for AI agents working here: [`AGENTS.md`](AGENTS.md).
