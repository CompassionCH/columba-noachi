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

> Our team went from 65 pull requests in August 2026 to 142 in October. AI coding agents could write changes faster than we could review them. I built Columba to help us keep up with a reviewer that knows our stack.
>
> _Noé Berdoz_

## How a review runs

**Live since 8 December 2026** on `compassion-website`. Columba picks up open pull requests targeting `18.0`, drafts only once they are labelled `on-stage`, when the author and whoever pushed the latest commit both belong to the `compassion-odoo-contributors` team. Related changes in other repositories are called *companion PRs*.

<picture>
  <source media="(max-width: 600px) and (prefers-reduced-motion: reduce)" srcset="docs/illustrations/review-flight-phone.svg#still">
  <source media="(max-width: 600px)" srcset="docs/illustrations/review-flight-phone.svg">
  <source media="(prefers-reduced-motion: reduce)" srcset="docs/illustrations/review-flight.svg#still">
  <img src="docs/illustrations/review-flight.svg" width="100%" alt="Columba verifies the push and budget, queues the commit, and merges the PR and its companions in a test checkout. It saves findings and required checks at the static checkpoint, then tests the upgrade on an anonymized copy and the installation on a fresh database. The controller verifies the evidence and posts one GitHub review.">
</picture>

Columba can merge a donation-form change and its linked payment-addon change into their respective bases, then try the combined checkout in Odoo 18 with sandbox payments. The controller holds the publishing credentials and caps spending per review and per month. After publication it removes the container and drops both working databases.

## The review team

<picture>
  <source media="(max-width: 600px) and (prefers-reduced-motion: reduce)" srcset="docs/illustrations/review-team-phone.svg#still">
  <source media="(max-width: 600px)" srcset="docs/illustrations/review-team-phone.svg">
  <source media="(prefers-reduced-motion: reduce)" srcset="docs/illustrations/review-team.svg#still">
  <img src="docs/illustrations/review-team.svg" width="100%" alt="One orchestrator uses the Task tool to delegate to code reviewers by area group, seek a second opinion on a consequential finding, or run a browser tester on each database. Each specialist returns its evidence to the orchestrator.">
</picture>

<details>
<summary>How delegation works</summary>

The orchestrator usually reads a small change itself. An area is a top-level directory, usually an Odoo module. Files at the repository root form their own area. At three or more top-level areas or over 1,500 changed lines, it launches one code reviewer per area group and reads alongside them. Areas under 30 changed lines join a neighbor. For example, modules with 80, 60 and 12 changed lines produce two parallel reviewers. Each receives the files and the base and head commits.

A second opinion gets the disputed finding and its evidence. A browser tester gets a database, company context, scenario steps, and expected behavior. It uses `odoo-env` and `agent-browser` and runs the scenarios for its database in sequence. The orchestrator combines the replies, checks how the affected areas interact, and investigates failures.

</details>

## What comes back to GitHub

One review gives the verdict, ranks findings on the changed lines, and records which checks ran. Here’s an illustrative excerpt for the donation form.

### Changes requested

- **Must fix** · Preserve the donor’s choice when redisplaying the form after a validation error.
- **Browser check** · Selected *Monthly*, left a required field empty, and submitted. The form reopened with *One-time* selected.

While a review runs, its check lists the steps, their times and what runs now. An agent reads the same page with `gh api "repos/CompassionCH/<repo>/commits/pull/<number>/head/check-runs?check_name=Columba%20review" --jq '.check_runs[0].output | .title, .summary'`.

A new push gets a review of what changed. If time or budget runs out, Columba posts its findings so far and says what remains unchecked. A person decides whether to approve and merge.

[Operations](docs/operations.md) · [System design](docs/design.md) · [Requirements](docs/prd.md) · [Decisions](docs/adr/) · [Build stories](docs/stories/) · [Contributor instructions](AGENTS.md)
