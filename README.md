<picture>
  <source media="(prefers-reduced-motion: no-preference)" srcset="docs/brand/readme-banner.svg#return-flight">
  <img src="docs/brand/readme-banner.svg" alt="A white dove carries a forked sprig over a blue river that splits and rejoins.">
</picture>

# Columba Noachi

> And the dove came in to him in the evening; and, lo, in her mouth was an
> olive leaf pluckt off: so Noah knew that the waters were abated from off
> the earth.
>
> Genesis 8:11

When the flood began to recede, Noah sent a dove out over the water. The
first time it found nowhere to rest and came back with nothing. A week later
it returned with a fresh olive leaf in its beak, and Noah knew there was dry
ground again and that it was safe to step out of the ark.

That dove gave the project its name. *Columba Noachi* is Latin for "Noah's
dove", *columba* being the dove and *Noachi* the genitive of *Noachus*, the
Latin form of Noah. In 1592 the cartographer Petrus Plancius gave the same
name to a small constellation of the southern sky, known today simply as
Columba.

Columba does that job for our pull requests. Before anyone merges, it flies
ahead over the change, reads it closely and comes back with what it found.
Sometimes that is the olive leaf, a review with no blocking issues that says
the change is safe to land. Sometimes it is a clear account of what still
needs fixing. And when the water is too deep for a machine to judge, it says
so plainly and asks for a human to look before the merge.

## Why it exists

In August 2026 our GitHub organization opened 65 pull requests, in September
101 and in October 142. Most of that growth came from AI coding agents,
which write changes much faster than people can read them, so code review
became the bottleneck. Greptile helped, but its quota runs out quickly, and
a generic reviewer doesn't know our Odoo stack, our two instances or the way
we work.

So I built Columba, an always-on reviewer made for Compassion Switzerland.

## What it does on a pull request

When a team member opens a pull request or pushes to one, Columba posts a
short comment to say it has started and adds a **Columba review** check that
shows each step as it happens. It then reviews the change in an isolated
container with Claude Code, the way a senior Odoo 18 developer would. It
looks at correctness, security and Odoo conventions, follows the code that
calls what changed, and checks the effect on each instance
(Switzerland–Poland and Nordic).

It then publishes one review on the pull request. The review opens with a
plain verdict, *No blocking issues* or *Changes requested*. Right below it
comes **Human review needed before merge**, but only when a person really
has to decide something, such as a business rule, a public donation or
sponsorship flow, or a question only the team can answer. The findings
follow, ranked **Must fix**, **Should fix** and **Suggestion**, each written
on the exact line it is about and explaining what is wrong, why it matters
and how to fix it. The last line says who did the work and what it cost,
for example `Done by: Claude Opus 5.5 · high effort · Claude Code 2.1.330 · 0.68 $`.

Columba never approves, never merges and never uses GitHub's "request
changes" state, so people stay in charge of the merge. A new push replaces
the review of the previous commit.

## Made for Compassion Switzerland

Columba follows our rules rather than its own. It reads each repository's
agent docs, ADRs and the team's code rules, ranks its findings with the
team's levels, and asks the team whenever a change touches a business rule.

It reviews pull requests from team members only, and it runs code only from
a branch whose latest push came from a team member, so an outside
contribution to a public repository can't reach anything sensitive.

The review agents never hold a key that could post on GitHub or spend money
freely. Every model call goes through a metering proxy that keeps each review
within its own budget, and the whole system stays within about 200 $ a
month, with an alert at 75% and an explicit OK for any unusually large
review. A review costs well under a dollar today.

Personal data stays at home too. The end-to-end tests will run on an
anonymized copy of the database, and nothing derived from it ever reaches
GitHub.

## Where it stands

The first full slice is done. Columba polls GitHub, queues and budgets the
work, reviews in containers, publishes, and recovers cleanly after a
restart. It was tested end to end on a test pull request and then, on
23 November 2026, previewed on four real `compassion-website` pull requests.

End-to-end tests come next. Odoo will run the pull request's code on an
anonymized copy of the database, the tour tests will run, and an agent will
drive a real browser through the flows the change touches.

Until go-live, Columba only reviews the pull requests it is told to.

## For maintainers

[`docs/operations.md`](docs/operations.md) explains how to set it up, run it
and look inside. The product brief, requirements, design and decisions live
in [`docs/brief.md`](docs/brief.md), [`docs/prd.md`](docs/prd.md),
[`docs/design.md`](docs/design.md) and [`docs/adr/`](docs/adr/), and the
build stories in [`docs/stories/`](docs/stories/). AI agents working here
start with [`AGENTS.md`](AGENTS.md).
