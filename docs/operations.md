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

## The end-to-end test database

Reviews with E2E clone a template on Columba's own PostgreSQL, the
`columba-pg` container of [`deploy/compose.yaml`](../deploy/compose.yaml). It
holds only checked templates and review clones, publishes no host port, and
the controller reaches it through `docker exec`. Start it once:

```sh
umask 077; openssl rand -hex 24 > ~/.config/columba/columba-pg.password
docker compose -f deploy/compose.yaml up -d
uv run columba check-setup   # server reachable, template, dataset, age
```

Columba creates the roles it needs on first use: `columba_import` (owns
candidates only) and `columba_build` (builds fixtures; its password is
`columba-build.password`, next to the superuser's).

A template comes from a `pg_dump -Fc` of the anonymized copy, put in
`var/pg-import/` with its provenance file `<dump>.json`, written on the
trusted side: `{"created_at": ..., "anonymizer": ..., "audit": "passed"}`.

```sh
uv run columba template import var/pg-import/<dump>   # check, wire, promote
uv run columba template status                        # dataset, age, counts
uv run columba template promote <db> --as <name> --dataset fixture
```

The import restores the dump into a candidate database and counts what the
anonymizer must have cleared (`CHECKS` in `columba/controller/template.py`);
it never cleans anything itself. Any count above 0, a checked column gone
from the schema, a missing or failed audit: the candidate is dropped, the
refusal is recorded, and the current template stays in use. A passing
candidate gets its test wiring (local URLs, crons, mail servers and queue
jobs off, `admin` login) and becomes the template; the one it replaces is
kept as `<name>_prev`. Reviews refuse a template older than
`e2e.template_max_age_days`, counted from the dump's `created_at`.
