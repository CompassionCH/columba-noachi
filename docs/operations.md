# Operating Columba

For the people who run and maintain Columba. What it is and why: the
[README](../README.md); what gets built: [`prd.md`](prd.md),
[`design.md`](design.md), [`adr/`](adr/), [`stories/`](stories/).

## Set up

Needs [uv](https://docs.astral.sh/uv/) and Docker. The secrets are files in
`~/.config/columba/` (or `$COLUMBA_SECRETS_DIR`), each readable by its owner
only: `github-app.pem` (the GitHub App's private key), `anthropic.key`,
`context7.key`. Settings are in [`config/columba.yaml`](../config/columba.yaml).

```sh
uv sync
uv run columba check-setup   # App, installed repos, scoped tokens, roster
uv run columba image-build   # the review image, with the latest tools
uv run columba poll --once   # the PRs Columba would review; writes nothing
uv run pytest && uv run ruff check .
```

## Run the controller

```sh
uv run columba run           # poll, queue, review and publish until stopped
uv run columba run --once    # one iteration, wait for its reviews, then exit
```

`columba run` is one process: it serves the metering proxy on a background
thread and, every `poll_interval_seconds`, polls the watched repos, queues the
eligible heads whose latest push a roster member made, admits them under the
monthly budget, reviews each in its container and publishes the result. A
second `columba run` (or a `review-local` while it runs) refuses to start.

- **Listed PRs only until go-live.** Only PRs listed in their repo's
  `live_prs` in the config get reviews, in every mode. Other eligible PRs are
  polled and logged, never queued, so no money is spent on them.
- **Where the results go.** In `live` mode a listed PR gets its started
  comment, its check and one `COMMENT` review on GitHub. In `dry-run` mode
  they are files under `<state_dir>/dry-run/<repo>/<pr>/<sha>/` instead.
- **Alerts.** The 75% monthly spend alert is a file in
  `<state_dir>/alerts/`.
- **Stopping.** Ctrl-C or `SIGTERM` once: no new polls or reviews; the
  running reviews finish and publish, then it exits. A second signal exits at
  once; the next start recovers what was running (a review that already spent
  is paused, never given a second budget).

## Look inside

```sh
uv run columba queue    # unfinished jobs: state, estimate, budget, reason
uv run columba money    # the month's budget position and the 75% alert
uv run columba spend    # model spend per review this month
```

A review held by the large-review gate waits for a comment
`/columba go <full head sha>` on the PR from an account in
`github.gate_approvers`.

## The Odoo stack and odoo-run (E2E)

The end-to-end tests run Odoo 18 in the review image on Columba's own
checkout of the stack: `odoo/` and the two parent repos
`addons-compassion-base` and `addons-compassion-switzerland` with their
submodules, in `e2e.stack_dir`.

```sh
uv run columba stack sync    # clone or fetch the stack at e2e.stack_branch
```

The trees are shallow; the submodules are at the SHAs the parents pin.
CompassionCH repos are read with a short-lived read-only App token, revoked
at the end. `revisions.json` in the stack records each tree's and submodule's
SHA. **The stack follows the branch for now**, not production's deployed
revisions: sync before a test session. Sync only when no review runs: a
sync changes the trees under a running review, and a failed one leaves no
`revisions.json`.

`columba odoo-run` runs Odoo in the review image, hardened as a review
container, on a database of Columba's PostgreSQL without real data (a dev or
fixture database; it refuses review clones and the template). It connects as
`columba_build`, whose password is `columba-build.password` in the secrets
directory:

```sh
uv run columba odoo-run --db dev_web --create --init website_crm_request
uv run columba odoo-run --db dev_web --test-tags /website:TestUi.test_04_website_navbar_menu
uv run columba odoo-run --db dev_web --serve --screenshot login.png
uv run columba odoo-run --db dev_web --update my_module --pr-head ../my-checkout
```

The tour run ends with `0 failed, 0 error(s) of 1 tests` in Odoo's log.
On a Linux host the container's uid 1000 must be able to read the 0600
password file; setting that up is part of the dedicated machine's setup.
`--pr-head DIR` replaces the first watched repo's submodule with `DIR`.
Each step prints how long it took. Drop a database you no longer need with
`docker exec columba-pg dropdb -U columba NAME`.
