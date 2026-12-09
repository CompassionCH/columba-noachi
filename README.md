<picture>
  <source media="(prefers-reduced-motion: no-preference)" srcset="docs/brand/readme-banner.svg#return-flight">
  <img src="docs/brand/readme-banner.svg" alt="A white dove carries a forked sprig over a blue river that splits and rejoins.">
</picture>

# Columba Noachi

<sub>*Latin for "Noah's dove"*</sub>

In the well-known Bible story, after the flood, Noah sent a dove out over
the water, and the bird came back with a leaf, so Noah knew the land was
dry. Columba Noachi has the same purpose. It is sent into each proposed code
change, across our ocean of code, to see whether it is safe, and it comes
back with what it found before anyone merges.

## Why it exists

Our GitHub organization opened 65 pull requests in August 2026, 101 in
September and 142 in October. Most of that growth came from AI coding agents,
which write changes much faster than people can review them, so review became
our bottleneck. Greptile helped, but its quota runs out quickly, and a generic
reviewer doesn't know our Odoo stack, our two instances or how we work.

So I built Columba, an always-on reviewer made for Compassion Switzerland.

*Noé Berdoz*

## What it does on a pull request

When a team member opens a pull request or pushes to one, Columba posts a
short comment to say it has started. It reviews the change in an isolated
container with Claude Code, the way a senior Odoo 18 developer would, and
follows the team's own rules: each repository's agent docs, its ADRs and the
team's code rules. The reviewer gets the pull request merged into its base,
the pull requests in other repositories it ships with, and two databases of
its own: an anonymized copy of production and an empty one. It reads the
code first and notes what it found, then runs it: it upgrades the copy, runs
the modules' tests and the tours that matter, tries migrations and deploy
orders, and has an agent drive a real browser through the flows the change
touches, in each company where it matters.

It publishes one review, laid out for the merge decision. A plain verdict
comes first (**Changes requested**, **Fixes recommended** or **No blocking
issues**, from the most severe finding), with a line on what the tests ran
on. **Needs human attention** lists only what an agent cannot do: a
decision, a deploy step, a manual test, a required check to rerun, or work
an unfinished review left; when there is none, it says so in one line.
**For the author's agent** follows: the findings, ranked **Must fix**,
**Should fix** and **Suggestion**, in full on the lines they are about, and
a collapsed block with the summary and the end-to-end tests, the failures
this pull request causes first. The last line says who did the work, what
it cost and how long it took, for
example `Done by: Claude Opus 5.5 · high effort · Claude Code 2.1.332 ·
1.84 $ · 13 min`. A new push gets a shorter review of what changed since the
last one. If time or budget runs out, Columba still publishes what the
reviewer had found, marked as an unfinished review with what is left.

Columba never approves and never merges: people stay in charge.

## Safe by design

Columba reviews pull requests from team members only, and runs code only
from a branch whose latest push came from a team member. The review agents
hold no key that could post on GitHub or spend money freely: every model
call goes through a metering proxy that keeps each review within its budget
and the whole system within a monthly budget. Real credentials never enter
the review container, payments run only in their providers' test systems,
and nothing derived from the anonymized data ever reaches GitHub.

## Where it stands

Columba reviews code, follows a pull request from push to push, and tests
it end to end on the anonymized copy, with staging Connect, PayU's sandbox
and both companies. A review aims to finish within an hour and stops at
two. Since 2026-12-08 it reviews every eligible pull request on
`compassion-website`.

## For maintainers

[`docs/operations.md`](docs/operations.md) explains how to set it up, run it
and look inside. The requirements, design and decisions live in
[`docs/prd.md`](docs/prd.md), [`docs/design.md`](docs/design.md) and
[`docs/adr/`](docs/adr/), and the build stories in
[`docs/stories/`](docs/stories/). AI agents working here
start with [`AGENTS.md`](AGENTS.md).
