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
| [1.4b Review image and runner](1.4b-review-image-runner.md) | Ready | 1.1; 1.4a for live runs |
| 1.4c Triage, queue, image rebuild | Written after wave 1 | 1.3, 1.4b |
| 1.5 Spend: reservations, admission, gate, runaway | Written after wave 1 | 1.4a |
| E1 acceptance: the controller loop on a test PR | After wave 2 | all |

```
1.1 ─ 1.2 ─┬─ 1.3 ──────────────┐
           ├─ 1.4a ─┬─ 1.5 ─────┼─ E1 acceptance
           │        └─ 1.4b ─┬──┤
           └─────────────────┴─ 1.4c
```

Shared contract: `columba/schemas/findings.schema.json` (written by the
runner, rendered by the publisher). Migrations are pre-assigned: 1.3 adds
index 1, 1.4a index 2; wave 2 gets the next ones.

How a story is built: one builder in its own git worktree and branch, tests
first; an independent reviewer checks it against the story file and runs
the tests; the conductor merges into main.
