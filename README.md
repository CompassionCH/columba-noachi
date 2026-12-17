<picture>
  <source media="(prefers-reduced-motion: no-preference)" srcset="docs/brand/readme-banner.svg#return-flight">
  <img src="docs/brand/readme-banner.svg" alt="A white dove carries a forked sprig over a blue river that splits and rejoins.">
</picture>

# Columba Noachi

<sub>*Latin for "Noah's dove"*</sub>

**An AI code reviewer that reads your changes, tests them in Odoo and reports back before you merge.**

In the well-known Bible story, after the flood, Noah sent a dove out over
the water, and the bird came back with a leaf, so Noah knew the land was
dry. Columba Noachi has the same purpose. It is sent into each proposed code
change, across our ocean of code, to see whether it is safe, and it comes
back with what it found before anyone merges.

## How a review runs

**Live since 8 December 2026** on [compassion-website](https://github.com/CompassionCH/compassion-website).

Columba reviews open pull requests targeting [`18.0`](https://github.com/CompassionCH/compassion-website/tree/18.0). Both the author and the person who pushed the latest commit must belong to the `compassion-odoo-contributors` team. Drafts also need the `on-stage` label.

Related changes in other repositories are called *companion PRs*.

<picture>
  <source media="(max-width: 600px) and (prefers-reduced-motion: reduce)" srcset="docs/illustrations/review-flight-phone.svg#still">
  <source media="(max-width: 600px)" srcset="docs/illustrations/review-flight-phone.svg">
  <source media="(prefers-reduced-motion: reduce)" srcset="docs/illustrations/review-flight.svg#still">
  <img src="docs/illustrations/review-flight.svg" width="100%" alt="Columba verifies the push and budget, queues the commit, and merges the PR and its companions in a test checkout. It saves findings and required checks at the static checkpoint, then tests the upgrade on an anonymized copy and the installation on a fresh database. The controller verifies the evidence and posts one GitHub review.">
</picture>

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

## What you see on GitHub

Follow the *Columba review* check on your pull request to see which step is running.

Columba posts one review with a verdict, comments on the lines you changed and a summary of the checks. If time or budget runs out, it tells you what it couldn’t check.

When you push again, Columba reviews what changed. Your team decides whether to approve and merge.

<details>
<summary>Check review progress with the GitHub CLI</summary>

Replace `<repo>` with the repository name and `<number>` with the pull request number.

```sh
gh api "repos/CompassionCH/<repo>/commits/pull/<number>/head/check-runs?check_name=Columba%20review" \
  --jq '.check_runs[0].output | .title, .summary'
```

</details>

## Explore further

| Guide | What you'll find |
| --- | --- |
| [System design](docs/design.md) | How Columba works under the hood |
| [Operations](docs/operations.md) | How to deploy and maintain Columba |
| [Requirements](docs/prd.md) | What Columba promises to do |
| [Decisions](docs/adr/) | Why Columba works the way it does |
| [Build stories](docs/stories/) | How the project evolved |
| [Contributing](AGENTS.md) | How to work on the codebase |
