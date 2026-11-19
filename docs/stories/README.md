# Stories

One file per story, self-contained: a builder reads only its story file
(and the code). E1's plan is in `docs/design.md` §8; this folder breaks the
rest of E1 into buildable pieces.

| Story | Status | Depends on |
|---|---|---|
| 1.1 Skeleton, App auth, dry-run poll | Done (f500c8c) | — |
| 1.2 Eligibility and push proof | Done (c642ad4) | 1.1 |
| [1.3 Publisher](1.3-publisher.md) | Ready | 1.1, 1.2 |
| [1.4a Metering proxy](1.4a-metering-proxy.md) | Ready | 1.1 |
| [1.4b Review image and runner](1.4b-review-image-runner.md) | Ready | 1.1, 1.2; 1.4a's `TokenStore` (stubbed until merged) |
| 1.4c Triage, queue, image rebuild | Written after wave 1 | 1.3, 1.4b |
| 1.5 Spend: monthly admission, 75% alert, 20% gate, runaway guard (per-call reservation is in 1.4a) | Written after wave 1 | 1.4a |
| E1 acceptance: the controller loop on a test PR | After wave 2 | all |

```
1.1 ─ 1.2 ─┬─ 1.3 ──────────────┐
           ├─ 1.4a ─┬─ 1.5 ─────┼─ E1 acceptance
           │        └─ 1.4b ─┬──┤
           └─────────────────┴─ 1.4c
```

Landed on main before wave 1, so parallel builders never edit them:
the findings schema (`columba/schemas/`), all config sections
(`columba/config.py`, `config/columba.yaml`), and the migrations for
`posts` (1.3) and `proxy_tokens` / `calls` (1.4a). Each builder adds only
its own subparser to `columba/cli.py`; the conductor merges the parsers
and regenerates `uv.lock` once.

Interfaces between wave-1 stories: the launcher (1.4b) uses
`columba.controller.ledger.TokenStore` (1.4a); the publisher (1.3) gets raw
progress steps and the review's issued secrets from the launcher's
`RunResult` and decides what may be shown. Paid model calls are the
conductor's only.

How a story is built: one builder in its own git worktree and branch, tests
first; an independent reviewer checks it against the story file and runs
the tests; the conductor merges into main.
