# Only checked, structured results reach GitHub

The agents finish by writing result files that follow Columba's schemas: findings (level, file, line, what, why, fix) and coverage, then E2E cases (ID, layer, dataset, company context, step, outcome). The controller validates it and renders the review itself; agents never write to GitHub. Because the pilot repos are public and an anonymization gap must never become a published donor record, a review runs in two phases: prose (findings, explanations) is written and frozen before the agents get the anonymized clone; after that, only case IDs, predeclared step names and outcomes can reach GitHub. The controller also rejects frozen prose that contains an e-mail address, phone number, IBAN or other identifier not present in the PR's diff.

**Considered options:** an identifier filter alone, rejected because a donor's name passes it.

**Consequences:** a bug seen only on the anonymized copy shows on GitHub as a failed case and step; its details are in the transcript on the machine. Screenshots, logs and transcripts stay on the machine (1 year, FR39); the PR gets steps and outcomes. Findings outside the diff go in the review body, not inline.

**Superseded in part (2026-12-07):** the two phases and the freeze are gone, and the rule that only IDs and step names reach GitHub after the clone is replaced by the identifier guard over all prose and the exact match of every generated secret; structured results, controller rendering and the guard stay; see [0011](0011-one-live-review-session.md).
