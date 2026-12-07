# Tour tests run on the dedicated machine, not on GitHub Actions

The team's tour harness (`tours.yml`, CompassionCH/addons-compassion-switzerland#3) is a GitHub Actions workflow. Columba keeps its test steps (fresh Odoo 18 database, tour tests by class, the fake Connect API where staging is not wanted) but runs them inside the review container, so no Actions token exists, anonymized data never touches a GitHub runner, and test logs never land on public GitHub.

**Considered options:** GitHub Actions with a self-hosted runner on the machine, rejected because a self-hosted runner on public repos runs code GitHub schedules, and logs would still be uploaded.

**Consequences:** the per-repo dispatcher PRs (CompassionCH/compassion-switzerland#1827, CompassionCH/compassion-modules#2159) and their tokens are retired; tour classes are selected by name (`/module:Class`) because they are not tagged `tours` on `18.0`.

**Superseded in part (2026-11-23):** tours run on a clone of the anonymized copy, a fresh database only when a PR needs one; see [0009](0009-e2e-on-the-anonymized-clone.md).

**Superseded in part (2026-12-07):** tests and tours are no longer planned and run by the runner; the reviewer chooses them and runs them through `odoo-env` during its live session, still on the dedicated machine; see [0011](0011-one-live-review-session.md).
