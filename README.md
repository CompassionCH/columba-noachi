<picture>
  <source media="(prefers-reduced-motion: no-preference)" srcset="docs/brand/readme-banner.svg#return-flight">
  <img src="docs/brand/readme-banner.svg" alt="A white dove carries a forked sprig over a blue river that splits and rejoins.">
</picture>

# Columba Noachi

_Noah's dove: sent out over the water, it comes back with something useful._

An always-on AI reviewer for pull requests in the
[CompassionCH](https://github.com/CompassionCH) GitHub organization, private
and public repositories, in the spirit of CodeRabbit or Greptile.

> **Status: building the first slice (E1).** The controller polls the pilot
> repo in dry-run mode and posts nothing yet. What gets built and why:
> [`docs/prd.md`](docs/prd.md), [`docs/design.md`](docs/design.md),
> [`docs/adr/`](docs/adr/).

## Run it locally

Needs [uv](https://docs.astral.sh/uv/). The secrets are files in
`~/.config/columba/` (or `$COLUMBA_SECRETS_DIR`), each readable by their owner
only: `github-app.pem` (the GitHub App's private key), `anthropic.key`,
`context7.key`. Settings are in [`config/columba.yaml`](config/columba.yaml).

```sh
uv sync
uv run columba check-setup   # App, installed repos, scoped tokens, roster
uv run columba poll --once   # the PRs Columba would review (dry run)
uv run pytest && uv run ruff check .
```

## Why

- **Volume.** The organization opened 65 PRs in August 2026, 101 in September
  and 142 in October. AI coding agents make PRs faster than people review them.
- **Quota.** Greptile already reviews about two PRs out of three, and its
  limits are reached quickly.
- **Depth.** Semi-automated reviews (launching AI agents by hand to review a
  PR and run E2E tests) work well, but they depend on someone launching them.
  The goal is a reviewer that never sleeps.

## Constraints

- **Budget:** about 200 USD/month of Anthropic API credits — roughly
  0.50–0.60 USD per review pass at today's volume.
- **Public repositories:** anyone can open a PR, so the reviewer must not let
  untrusted PR content reach secrets or run untrusted code. One option is to
  review automatically only PRs by organization members.
- **Advisory:** the reviewer helps people decide; humans keep approving merges.

## How this repo works

The project follows a phased playbook: **Discover → Spec → Design → Shard →
Implement → Review → Launch**. Each phase is driven by short, async question
rounds, each written in the voice of one critical persona (Skeptic,
Strategist, Engineer, Operator, Marketer, Cynic).

| Path | What it is |
|---|---|
| [`docs/brief.md`](docs/brief.md) | The living brief: vision, users, tech, ops, numbers, risks, kill criteria, decisions log. |
| [`docs/evidence.md`](docs/evidence.md) | External facts only: team conversations, pilot results, cited research. |
| [`docs/_questions/`](docs/_questions/) | The active question round. Answered rounds move to `_archive/`. |
| [`AGENTS.md`](AGENTS.md) | Instructions for AI agents working in this repo. |

### Answering a round

Open the active file in `docs/_questions/`. Every question has a recommended
default.

- Write `ok` on the `Reply:` line to accept all defaults, or
  `ok, Q3 b, Q7: <your answer>` to override some.
- Or write a longer answer after `A<n>:`.
- `LATER` defers a question to the next round.

The next run integrates the answers into the brief and writes the next round.
