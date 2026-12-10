<picture>
  <source media="(prefers-reduced-motion: no-preference)" srcset="docs/brand/readme-banner.svg#return-flight">
  <img src="docs/brand/readme-banner.svg" alt="A white dove carries a forked sprig over a blue river that splits and rejoins.">
</picture>

# Columba Noachi

Columba is Compassion Switzerland’s automated pull request reviewer. It reads the code against the team’s own rules, runs the checks the change calls for, and brings the evidence back to GitHub. The name is Latin for *Noah’s dove*.

Our team went from 65 pull requests in August 2026 to 142 in October. AI coding agents could write changes faster than we could review them. I built Columba to help us keep up with a reviewer that knows our stack. — Noé Berdoz

## How a review runs

**Live since 8 December 2026** on `compassion-website`. Columba picks up open, non-draft pull requests targeting `18.0` when the author and whoever pushed the latest commit both belong to the `compassion-odoo-contributors` team.

<img src="docs/illustrations/review-flight.svg" width="100%" alt="An eligible push starts a review. Columba reads the change, runs the relevant checks, and posts one review on GitHub.">

Take a change to the donation form. Columba reads it alongside any companion pull requests, records its first findings, then tries the affected flow. Today that means Odoo 18. Each review gets an isolated environment with an anonymized database copy for upgrades and a fresh database for installs and tests. A browser can follow the donor through checkout using sandbox payments.

The controller holds the publishing credentials, caps spending per review and per month, and checks the report for private data before posting.

## The review team

<img src="docs/illustrations/review-team.svg" width="100%" alt="A robotic dove represents the orchestrator. Three branches connect it to the code reviewers (owl), second opinion (raven), and browser tester (falcon). Each returns evidence to the same review.">

The **orchestrator** owns the review from the first read to the final findings. On a broad change, **code reviewers** each take an area, then the orchestrator checks how the pieces interact. It asks for a **second opinion** when a consequential finding is uncertain. The **browser tester** tries the user journey in each company the change affects.

## What comes back to GitHub

One review gives the verdict, ranks findings on the changed lines, and records which checks ran. Here’s an illustrative excerpt for the donation form.

### Changes requested

- **Must fix** · Preserve the donor’s choice when redisplaying the form after a validation error.
- **Browser check** · Selected *Monthly*, left a required field empty, and submitted. The form reopened with *One-time* selected.

A new push gets a review of what changed. If time or budget runs out, Columba posts its findings so far and says what remains unchecked. A person decides whether to approve and merge.

[Operations](docs/operations.md) · [System design](docs/design.md) · [Requirements](docs/prd.md) · [Decisions](docs/adr/) · [Build stories](docs/stories/) · [Contributor instructions](AGENTS.md)
