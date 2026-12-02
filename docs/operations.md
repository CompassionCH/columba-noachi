# Operating Columba

For the people who run and maintain Columba. What it is and why: the
[README](../README.md); what gets built: [`prd.md`](prd.md),
[`design.md`](design.md), [`adr/`](adr/), [`stories/`](stories/).

## Set up

Needs [uv](https://docs.astral.sh/uv/) and Docker. The secrets are files in
`~/.config/columba/` (or `$COLUMBA_SECRETS_DIR`), each readable by its owner
only: `github-app.pem` (the GitHub App's private key), `anthropic.key`,
`context7.key`, and `staging.yaml` for staging Connect (see below).
Settings are in [`config/columba.yaml`](../config/columba.yaml).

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
  is paused, never given a second budget, and resumes on its own within the
  budget it has left, at most `review.max_resumes` times).

## Look inside

```sh
uv run columba queue    # unfinished jobs: state, estimate, budget, reason
uv run columba money    # the month's budget position and the 75% alert
uv run columba spend    # model spend per review this month
```

`spend` shows settled and incomplete calls apart. An incomplete call's
answer did not finish. When the proxy saw the call's usage before the cut
(the stream's `message_start`), it books that usage at the settled prices,
with at least `spend.incomplete_output_floor_tokens` of output for what the
model may have written after the cut; the controller log's settle line says
`incomplete (usage seen)`. Every other incomplete call costs its worst-case
reservation and the line says `incomplete (reservation)`: no usage seen (no
answer, a cut or unreadable JSON answer, a malformed stream, a row a crash
left pending), and cut streams whose later server-side rounds the proxy may
not have seen (a request with a web search tool, or usage with iterations).

A review held by the large-review gate waits for a comment
`/columba go <full head sha>` on the PR from an account in
`github.gate_approvers`.

## Replay a past pull request

```sh
uv run columba proxy         # first, in a second terminal: the metering proxy
uv run columba review-local --pr 442 --sha <full commit sha>
uv run columba review-local --pr 442 --sha <full sha> --base-sha <full sha>
```

`review-local` runs only while `columba run` is stopped, and it does not
serve the metering proxy that `columba run` serves: without
`columba proxy` running (on `proxy.listen_host:listen_port`), the review's
model calls have nowhere to go. Stop the proxy with Ctrl-C once the replay
is done. `review-local` serves the staging proxy itself.

`review-local --sha` reviews one commit of a PR of the first watched repo,
whether the PR is open, closed or merged, so that Columba's review can be
compared with one written by hand. The commit must be one of the PR's own
commits and the PR's author must be on the roster; there is no push proof
and no `live_prs` check. Anything else stops it with the reason before
anything is queued or spent. The commit is reviewed, and tested, against
the merge-base of the commit and the PR's base branch (for a PR merged with
a merge commit, which that branch now holds, the base GitHub recorded for
the PR), or against `--base-sha`. It is always a full review, never a delta.

A replay is paid like any review: it goes through the queue, the money
rules and the runaway guard, and its job has the mode `replay`, which
`columba run` never claims. Its budget is the claim's grant,
`spend.runaway_factor` times its estimate within the month's room, as for
every review; a replay that needs more needs a higher factor.

Nothing is posted on GitHub. The review as the publisher would have posted
it, with each comment it would have put on a line written in the body
under its file:line, is `review.md` in
`<state_dir>/replay/<repo>/<pr>/<sha>/`, beside `findings.json`,
`verdict.json` and the frozen files of the run (the E2E results among
them); the command prints the path at the end. A review the publication
guard would have held gets no `review.md`: its `verdict.json` says
`"held": true` and the command says so. A replay asked again replaces the
last one, with a new budget. A replay never supersedes, changes or runs a
job of the controller: a commit that already has one is not replayed.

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
At approval Columba also records the installed module names and company
count for the Switzerland–Poland impact estimate. Templates approved before
this was introduced show an unknown inventory until the next import.

## The Odoo stack and odoo-run (E2E)

The end-to-end tests run Odoo 18 in the review image on Columba's own
checkout of the stack: `odoo/` and the two parent repos
`addons-compassion-base` and `addons-compassion-switzerland` with their
submodules, in `e2e.stack_dir`.
The stack also carries `compassion-nordic` at `18.0`. Its manifests and the
shared addons' manifests supply the Nordic impact estimate.

```sh
uv run columba stack sync
```

To match production's Odoo core, get the commit SHA from the maintainers and
write `odoo: <full 40-character SHA>` to `<state_dir>/stack-pins.yaml`.
Keep this file local. The default `state_dir` is the gitignored `var/`.
Sync fetches the pinned commit and checks it out with a detached HEAD. If
Git refuses the direct fetch, sync fetches the configured branch history and
checks out the same pin. Without the file, sync uses `e2e.stack_branch` for
Odoo. A malformed file stops sync before it changes the stack.

The parent repos follow `e2e.stack_branch` and their submodules follow the
SHAs the parents pin. CompassionCH repos are read with a short-lived
read-only App token, revoked at the end. `revisions.json` in the stack
records each tree's and submodule's SHA and `odoo_source` as `pinned` or
`branch`. Sync before a test session, while no review is running. Sync
changes the checked-out trees and invalidates `revisions.json` until the
new stack is ready.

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
Never use `--pr-head` on code from outside the team: Odoo runs that code in
a container where the build role's password is readable.
Each step prints how long it took. Drop a database you no longer need with
`docker exec columba-pg dropdb -U columba NAME`.

## Staging Connect (E2E)

Phase B reaches Compassion's staging Connect API through the staging
proxy that `columba run` and `review-local` serve beside the metering
proxy, on `e2e.staging_proxy_port`. The review container reaches it at
`e2e.staging_url_in_container`. Its credentials are `staging.yaml` in the
secrets directory, readable by its owner only, with these keys under `connect:`: `connect_url`, `connect_api_key`,
`connect_client`, `connect_secret` and `connect_token_server`
(`connect_token_cert` may be there too; phase B does not use it). They never
enter the review container: the clone gets the dummy `columba-dummy` for the
API key, client and secret, and the proxy puts the real values back on the
way out (ADR 0010). Without the file, or with a key missing or empty, the
proxy stays off and phase B keeps `connect_fake`. The controller says so once
at start.

A review's token opens staging only from the hand-over's `go` until phase B
ends. Every call is forwarded (all writes are allowed on staging), and the
proxy answers 429 after
`e2e.staging_max_calls` calls of one review.

To tell whether a review ran against staging, look at `wiring.staging` in
the review's `frozen/e2e.json`, `staging` or `connect_fake`. The controller
log also has `staging window open` and `staging window closed after N
call(s)` for the review, and one `staging review=<id> <method> <route>
<status>` line per call.
