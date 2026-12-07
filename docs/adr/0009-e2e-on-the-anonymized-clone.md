# E2E runs on a clone of the anonymized copy; fresh installs only when a PR needs one

A review's end-to-end tests run on its own clone of the cleaned anonymized copy of the production database, close to production in installed modules and data. The review upgrades the modules its PR changes and installs the ones it adds, as a deployment would, then runs the relevant tour tests and the agent's browser checks there. A from-scratch install runs only when a PR adds a module or changes what runs at install time (manifest dependencies, data files, install hooks), on a fixture template built once per stack revision and cloned per review. This is a first approach (2026-11-23): other set-ups, including one chosen per PR, stay open as we learn.

**Considered options:** a fresh fixture database installed per review (the design of 2026-11-18), rejected because installing the PR's dependency chain every time is slow and tests a path production never takes; production is always upgraded in place.

**Consequences:** supersedes the per-review fresh install in [0004](0004-shared-postgres-template-clones.md) and the fresh database step of [0005](0005-tours-run-locally.md). E2E depends on the anonymized copy being cleaned and checked first (design §4), so nothing E2E runs until that check passes. Tour tests written for a clean database may clash with existing data; those fall back to the fixture template.

**Superseded in part (2026-12-07):** the phase split is gone and the fixture template is dropped; a review gets a clone of the anonymized copy and an empty database for installs from nothing (replays, new modules, a copy that cannot catch up, deployment orders, migration rehearsals from the base); see [0011](0011-one-live-review-session.md).
