# Operating Columba

For the people who run and maintain Columba. What it is and why: the
[README](../README.md); what gets built: [`prd.md`](prd.md),
[`design.md`](design.md), [`adr/`](adr/), [`stories/`](stories/).

## Set up

Needs [uv](https://docs.astral.sh/uv/) and Docker. The secrets are files in
`~/.config/columba/` (or `$COLUMBA_SECRETS_DIR`), each readable by its owner
only: `github-app.pem` (the GitHub App's private key), `anthropic.key`,
`context7.key`, `columba-pg.password` for Columba's PostgreSQL, and
`staging.yaml` for staging Connect (see below). Settings are in
[`config/columba.yaml`](../config/columba.yaml).

```sh
uv sync
uv run columba check-setup   # secrets, Anthropic, PostgreSQL, App, repos, tokens, roster
uv run columba image-build   # the review image, with the latest tools
uv run columba stack sync    # Columba's checkouts of the Odoo stack and the rules plugins
uv run columba poll --once   # the PRs Columba would review; writes nothing
uv run pytest && uv run ruff check .
```

`check-setup` prints one line per check and exits 1 if any fails. Besides
the secrets, the App and the roster, it checks that Columba's PostgreSQL
answers and holds a usable template, and that the App is installed on every
repo of `review.read_repos`, since companion PRs are looked for and fetched
there.

The config loader refuses keys it does not know. E7 removed
`review.memory`, `e2e.timeout_minutes` and `e2e.http_port`: delete them
from an older config. It added `review.target_minutes`,
`final_turn_minutes`, `final_turn_calls`, `final_turn_max_output_tokens`,
`final_turn_input_margin_tokens`, `delta_timeout_minutes` and
`max_companions`, and `e2e.http_ports`, `max_servers` and the bring-up
timeouts (`clone_timeout_minutes`, `catch_up_timeout_minutes`,
`upgrade_timeout_minutes`, `install_timeout_minutes`,
`fixtures_timeout_minutes`, `server_start_timeout_minutes`); each has a
default. `review.timeout_minutes` is now the live session's hard stop
(120), `e2e.memory` the whole container's memory (9g), and
`review.delta_base_usd` the base of a delta session's estimate (3.5). E9
replaced `review.plugin_dirs` with `review.plugins_repo` and
`review.plugins` (see "The rules plugins").

## Run the controller

```sh
uv run columba run           # poll, queue, review and publish until stopped
uv run columba run --once    # one iteration, wait for its reviews, then exit
                             # (a head pushed less than review.settle_minutes ago waits)
```

`columba run` is one process: it serves the metering proxy and the staging
proxy on background threads and, every `poll_interval_seconds`, polls the
watched repos, queues the eligible heads whose latest push a roster member
made, admits them under the monthly budget, reviews each in its container
and publishes the result. Once a day it also deletes old review directories
(see "Retention"). A second `columba run` (or a `review-local` while it
runs) refuses to start.

- **Which PRs get reviews.** A repo's `live_prs` in the config decides, in
  every mode: `all` reviews every eligible PR (compassion-website since
  go-live, 2026-12-08); a list of PR numbers, for a staged rollout, reviews
  only those, and other eligible PRs are polled and logged, never queued, so
  no money is spent on them. Eligibility and the money rules apply either
  way.
- **Drafts.** A draft is eligible while it has one of its repo's
  `draft_labels` (compassion-website: `on-stage`, which a workflow of that
  repo sets when the PR's commits reach `stage`); empty or left out, no draft
  is. `stage-required` is left out on purpose: a person sets it while the
  author still pushes. Taking the label off a draft stops its review. Setting
  it again, or marking the PR ready, queues the same head again with a new
  check, and a review that had started goes on with the money it had. A head
  already reviewed is not reviewed again.
- **A head already reviewed is adopted.** When the controller first sees an
  eligible head with no job in its state, it looks on GitHub for the App's
  reviews of that commit. If any finished, it records the highest finished
  rerun as done and logs "adopted the review already on GitHub". If all
  were unfinished, it queues a full review with the next rerun number.
- **Where the results go.** In `live` mode a covered PR gets its started
  comment, its check and one `COMMENT` review on GitHub. In `dry-run` mode
  they are files under `<state_dir>/dry-run/<repo>/<pr>/<sha>/` instead.
  `publish-test --findings sample` uses its own GitHub markers and check
  `external_id`, and keeps its local records under `<state_dir>/samples/`.
  Samples posted before this change used regular review markers and can
  still be picked up by adoption.
- **Alerts.** In `live` mode they are issues in `github.alerts_repo`; in
  the other modes, files in `<state_dir>/alerts/`. The 75% spend alert comes
  once a month. The others say that Columba's own environment fails: the
  production copy or the scratch database does not come up for a reason that
  is not the PR's, a review's environment cannot be prepared, the stack is
  missing, or the sync of the stack or of the rules plugins or the image
  build has failed for a day. Such
  an issue names the failed step, the module and the first review that met
  it, whose directory has the logs (`evidence/odoo/`). Nothing is added
  while it is open. Close it once the cause is fixed: if the problem comes
  back, a new issue is opened. (Deleting the file does the same for a local
  one.) One alert does not come from the controller: "Columba has stopped
  polling" (below).
- **Stopping.** Ctrl-C or `SIGTERM` once: no new polls or reviews; the
  running reviews finish and publish, then it exits. A second signal exits
  at once, and the next start recovers what was running (see "When a
  review stops").

When moving the controller mid-month, carry its SQLite ledger over after
stopping the old controller. If the new controller starts with fresh state,
record the old ledger's current UTC month spend before the first paid run.
Use the `Total booked` figure from `columba spend` on the old controller.
It includes the opening balance and all settled and incomplete spend.

```sh
uv run columba spend opening --month 2026-12 --usd 200.00 --note "Spend before move"
uv run columba money
```

Setting a month again replaces its balance. The balance counts alongside
locally recorded spend toward the monthly admission limit and spend alert.
Set it only for spend missing from the new ledger.

A review held by the large-review gate waits for a comment
`/columba go <full head sha>` on the PR from an account in
`github.gate_approvers`. The same comment, posted after a review of that
head was published unfinished, asks for one fresh full review of the head
(see "When a review stops").

## How a review runs

A review is one Agent SDK session in one container (ADR 0011;
[`design.md`](design.md) §2 has the steps). Before the container starts,
the controller finds the companion PRs, prepares the review's environment
(the `environment` phase) and writes it to the review directory's `env/`.
From the session's first minute the reviewer has the PR merged into its
base (`/review/pr`), its companion PRs, the stack and two databases, and
runs Odoo on them only through `odoo-env`.

The reviewer reads first. Until it has saved what it found by reading, with
the checks the PR's purpose depends on (its static checkpoint), no database
runs the PR's or a companion's code: the bring-up prepares the databases at
the base, and `odoo-env` refuses every command that would run the PR's code
(exit 8). After that checkpoint the bring-up upgrades the databases with the
PR, and the reviewer runs the modules' tests, scripts, upgrades, deploy
orders and browser checks. It keeps `notes.json`, `findings.json` and
`e2e.json` in its `out/` current; a watcher in the container keeps each
coherent set as a checkpoint generation, and whatever stops the review, the
controller publishes the last one.

Ending its turn ends the review, so the session does not end while work
the reviewer started is still running. When its turn ends with an
`e2e-tester`, another subagent or a background command still running, the
runner keeps the session open, tells the reviewer to wait (at most three
times, never once the wrap-up is due) and reads on until the tasks have
finished and their results are used; background shells and monitors hold
it for 15 minutes at most in all. The wait is the `wait_tasks` phase.
When the session then ends coherent, with time before the wrap-up and
declared required checks that the controller's report would not count as
met, the runner resumes it with a message naming them, at most twice; a
check whose cases cite an earlier attempt's records is left to the
controller.

The session aims at `review.target_minutes` (60) and stops at
`review.timeout_minutes` (120); a delta session at
`review.delta_timeout_minutes` (60), with a target in the same proportion.
A live review costs more and takes longer than reviews before E7: spike 7.0's
session cost about 3 USD, and the estimate's base (`spend.estimate_base_usd`,
5) leaves room for the final reserve until the acceptance runs recalibrate
it.

### The final turn and the budget

The final turn is how a review writes up what it found before it is cut
off. The controller signals it by writing `env/wrap-up` in two cases: when
the deadline minus `review.final_turn_minutes` is reached, or when the
proxy refuses an ordinary call because it no longer fits the budget minus
the final reserve. The runner then interrupts the session, records the
`final_turn` phase, and waits for `env/final-open`, which the controller
writes once the ledger has opened the reserve (at most 120 seconds; without
it there is no final turn and the last checkpoint stands). It resumes the
same session with `session.FINAL_TURN_MESSAGE`, the output capped and no
web search, and allows up to two schema corrections.

The final reserve is held back from the review's budget from its first
call: `review.final_turn_calls` (3) calls, each of at most the largest input
seen for the review (the largest request the ledger recorded, the calls
being admitted or in flight, and the largest ordinary call the proxy
refused at the reserve, kept as the review's final floor) plus
`review.final_turn_input_margin_tokens` (40000) of input and
`review.final_turn_max_output_tokens` (8000) of output. Until it opens,
an ordinary call is admitted only if its worst case fits the budget minus
the reserve.

The ordinary session's output is capped at `review.max_output_tokens`
(32000): the runner sets Claude Code's output limit to it, and the proxy
lowers a larger `max_tokens` in the body it forwards (and a thinking
budget with it), so it reserves what it sends rather than what the client
is assumed to obey. An ordinary call's worst case is priced at its input
as the free token-counting endpoint counted it (its bytes when the count
fails) and its `max_tokens` as forwarded. After the reserve opens, the
proxy counts each call's input and admits only calls within the bound,
their output clamped to the final turn's cap.
A review that hits its budget this way is published unfinished with stop
`budget` rather than paused.

### When a review stops

A review that ends on its own with a coherent, complete checkpoint is
published with a verdict. Any other ending publishes the last coherent
checkpoint as an **Unfinished review**, with the stop in the controller's
words (`session.STOP_TEXTS`), every finding so far, what was investigated
and what is left, and no verdict unless a Must fix. The stop reasons are:

| Stop | When |
|---|---|
| `time_limit` | the final turn was called by time, or the hard deadline passed |
| `budget` | the final reserve was reached |
| `funds` | the same, in a grant the month's room had cut, or the latch fired for want of funds |
| `runaway` | the runaway latch fired (`spend.runaway_factor` times the estimate) |
| `interrupted` | the controller stopped and the review could not resume |
| `session_failed` | the container or the session died, or ended without a usable checkpoint |

The reason and the deadline are in the review directory's
`collected/stop.json`. A run whose final turn was called is unfinished even
when its files are complete. A newer head or a closed PR stops the
container too (stop `stopped`), but then nothing is published: the newer
head's review takes over. A review that has run for
`review.finish_after_minutes` (10) is not stopped by newer commits on top of
its own: it finishes and is published for its own commit, and the newer head
waits for it (story 8.2). A result whose files are not coherent at all
fails (`invalid findings`), or stays paused when the latch fired.

A review interrupted by a controller restart after it spent is paused,
then claimed again with the same review id and the unspent part of its
budget, at most `review.max_resumes` times. A collected result is
published without a model call. Otherwise, when the remainder still holds
one worst-case call and the final reserve and the session's transcript is
on disk, the session resumes in a new attempt (`attempts/<n>/`): the
environment is rebuilt (new role, passwords and databases), the earlier
checkpoint is carried into the new `out/`, and earlier test runs are named
with their attempt (`a1:T3`). When it cannot resume, its last checkpoint is
published as unfinished with stop `interrupted`. When newer commits were
pushed meanwhile, only a collected result is published; any other
interrupted review is superseded.

A review whose container could not be confirmed removed, or whose proxy
token not revoked, keeps its slot (`cleanup unresolved` in
`uv run columba queue`). Columba tries again on every iteration and opens an
incident after 30 minutes; check that Docker answers.

Columba never retries an unfinished head by itself: the next push gets a
delta session that reviews in full the areas the unfinished review did not
reach, with the full review's limits and estimate. To review the same head
again, an approver posts `/columba go <full head sha>` on the PR after the
unfinished review was published. Each such comment reopens the job once
for one fresh full review (never a delta, even when the unfinished review
was one) with a new review id and budget; it posts a new
review beside the unfinished one (its markers carry `rerun=<n>`). An edited
comment, an older one, or the comment that approved the head's spending
does not count.

## When Columba has stopped polling

In `live` mode the controller writes the time of its last successful poll
into the issue "Columba: last poll" of `github.alerts_repo`, at most every 30
minutes. The workflow
[`outside-check.yml`](../.github/workflows/outside-check.yml), scheduled every
hour, reads it with its own token. The first successful check that finds the
recorded poll more than 2 hours old, or missing, opens the issue "Columba has
stopped polling". The record can be half an hour behind the last poll, so this
can come before 2 hours without a poll. `github.alerts_repo` must stay the
repository that holds the workflow.

When that issue opens:

1. See whether the dedicated machine answers and `columba run` is running on
   it. If it stopped, its log says why; start it again.
2. If it runs, look in its log for `poll failed`. `GitHub connection failed`
   is the network or GitHub itself. An HTTP status is the App, its key, its
   installation or the roster team: `uv run columba check-setup` says which.
3. If polls succeed but the log says `sign of life failed`, reviews go on and
   only the issue could not be written: check that the App may still write
   issues in `github.alerts_repo`.
4. If "Columba: last poll" is up to date all the same, the check does not take
   it for Columba's: it counts only when the App in `COLUMBA`
   (`columba/last_poll.py`) wrote it, so a renamed App needs its new login
   there.

The issue closes by itself at the next successful check after Columba polls
again; to check at once, start the workflow "Outside check" from the
repository's Actions tab. While Columba is stopped on purpose, leave it open:
closed by hand, it is opened again at the next successful check.

GitHub promises no time for a scheduled workflow, and runs some of them hours
late (story 9.3, "Measured"); the Actions tab shows when the check really ran.
When the check itself fails, GitHub mails the person who last changed its
schedule.

## Look inside

```sh
uv run columba queue    # unfinished jobs: state, estimate, budget, reason
uv run columba money    # the month's budget position and the 75% alert
uv run columba spend    # model spend per review this month
uv run columba stats    # time and cost per phase of the last reviews
uv run columba stats --review <id>   # one review's phases
```

`stats` lists the controller's phases (`queue`, `prepare`, `environment`,
`review`, `check`, `publish`, `cleanup`, `resume`) and the container's:
`reading` (until the static checkpoint), the runs of Odoo, each with its
database or test run (`catch_up`, `upgrade`, `install`, `fixtures`,
`rehearsal`, `order`, `test`), then `final_turn` and `wait_tasks`. A step that
never reached its end has no duration. Phases only older reviews recorded are
listed after them.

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

Each review has a directory `<state_dir>/reviews/<review id>/`, readable
by the IT team and never published. It holds `job.json`, the session's
transcripts in `session/`, `env/` (`env.json`, the Odoo configs and the
review's generated passwords in `db.env`), each attempt's `out/` under
`attempts/<n>/` (the agent's files, `tests.jsonl`, `db-history.jsonl`,
`env-setup.json`, progress and phases, and `checkpoint/` with every
generation), `evidence/` (Odoo logs under `odoo/`, scripts, screenshots),
and `collected/`, what the controller took to publish: the chosen
checkpoint's files, the records it names per attempt (`a<n>/`),
`env-status.json` and `stop.json`. The clones of the code and the
filestores are deleted at the end of the run.

## Retention

Once per UTC day `columba run` deletes the review directories under
`<state_dir>/reviews/` older than `retention_days` (365), counted from the
newest entry directly inside each, except those of a job that is not yet
done, superseded, cancelled or failed. It never follows a link and never
touches anything outside that folder; the log says how many it deleted.
Replays under `<state_dir>/replay/`, dry-run results and the state
database are not swept.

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
Its companion PRs are found as for a live review; a companion runs only at
a commit that is one of its own PR's commits, and its state on GitHub
(`github_state`: open, merged or closed) is the one it had at the reviewed
commit's date.

A replay sees the stack as it was, not as `columba stack sync` left it:
each tree of the stack (the parents, their submodules with the PR's own
repo and its companions' among them, and the Nordic checkout) is taken at
its last commit on the stack's branch (its first-parent line) at or
before the reviewed commit's committer date, each submodule at its
parent's gitlink. A pinned Odoo stays at its pin, and the "Stack as of"
line says so. The replay's own clones (`base/`, `head/`, `pr/` and each
companion's trees) keep only what their HEAD reaches: their refs and
reflogs are dropped and the rest pruned. The controller builds that stack in the review's own
directory (`stack/`), reading `e2e.stack_dir` without writing to it and
fetching the older history it lacks with the reader's token; trees that
did not move are hard-linked, and the dated trees hold no `.git`. It is
the container's `/stack` and the source of every addons path, profile and
inventory of the replay, and it is removed with the review's clones. A
stack that cannot be dated stops the replay before anything is issued.
The date is in `/stack/revisions.json` (`stack_as_of`), in the review
directory's `stack-as-of.json`, and in the replay's `review.md` ("Stack as
of ...") and `verdict.json`.

A replay is one live session like any review. Its `anon` database is
`data_only` (the copy already holds what the PR later shipped), so `scratch`
carries the PR's upgrade path, installed from nothing at the base with the
fixtures. It is paid like any review: it goes through the queue, the money
rules and the runaway guard, and its job has the mode `replay`, which
`columba run` never claims. Its budget is the claim's grant,
`spend.runaway_factor` times its estimate within the month's room, as for
every review; a replay that needs more needs a higher factor.

Nothing is posted on GitHub. The review as the publisher would have posted
it, with each comment it would have put on a line written in the body
under its file:line, is `review.md` in
`<state_dir>/replay/<repo>/<pr>/<sha>/`, beside `findings.json`,
`verdict.json` and the collected files of the run (`notes.json`,
`e2e.json`, `env-status.json`, `stop.json` among them); the command prints
the path at the end. A replay that stopped early is written as the
unfinished review it would have published. A review the publication guard
would have held gets no `review.md`: its `verdict.json` says
`"held": true` and the command says so. A replay asked again replaces the
last one, with a new budget. A replay never supersedes, changes or runs a
job of the controller: a commit that already has one is not replayed.

## The end-to-end test database

Every review's databases live on Columba's own PostgreSQL, the
`columba-pg` container of [`deploy/compose.yaml`](../deploy/compose.yaml). It
holds only checked templates and the reviews' databases, publishes no host
port, and the controller reaches it through `docker exec`. Start it once:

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
uv run columba template import var/pg-import/<dump> --revisions <file>
uv run columba template status                        # dataset, age, counts
uv run columba template names                         # index its names again
uv run columba template promote <db> --as <name> --dataset fixture
```

The import restores the dump into a candidate database and counts what the
anonymizer must have cleared (`CHECKS` in `columba/controller/template.py`);
it never cleans anything itself. Any count above 0, a checked column gone
from the schema, a missing or failed audit: the candidate is dropped, the
refusal is recorded, and the current template stays in use. A passing
candidate gets its test wiring (local URLs, crons, mail servers and queue
jobs off, `admin` login) and becomes the template; the one it replaces is
kept as `<name>_prev`. A template older than
`e2e.template_max_age_days`, counted from the dump's `created_at`, is not
cloned: the review's `anon` is `unavailable` and `scratch` carries the
tests. At approval Columba also records the installed module names and
company count for the Switzerland–Poland impact estimate, and, with
`--revisions`, production's pins (a JSON map of repo path to SHA, shaped
like the stack's `revisions.json`), which help tell whether the copy is
behind or ahead of a PR. Templates approved before this was introduced show
an unknown inventory until the next import.

Before the promotion the import also indexes the copy's person names and
numbered address lines, as keyed hashes in `<state_dir>/names/` (with the
key beside them; FR9, story 8.3). For a copy with some hundred thousand
names that takes a few seconds and tens of megabytes at most; the scan of a
review takes a fraction of a second, and a few seconds more when something
matches and the public text is read. A review that was given
the copy is held when it contains one of them, and also when the index is
missing or unusable: `check-setup` and `template status` say so. For a
template approved before this check, or after the `names/` directory was
lost, build the index with `columba template names`. It reads a temporary
clone, made and dropped by the command, so it needs free disk for one more
copy of the template, and takes as long as a review's clone, a minute or
two. Keep
`names/` with the rest of the state directory when it is moved. An old
index is deleted at the next import or `template names` once no unfinished
review needs it. A held review's log line names the kind (`name`,
`address`) and the field, never the text.

When this check is first deployed, let the running and interrupted reviews
finish before the update: what a review begun before it has seen is not
recorded, so its result would be held.

## The review's databases and odoo-env

Each review gets one PostgreSQL role and two databases owned by it, named
from the review id; the role cannot create other databases.

- `anon` (`cr_<hex>`) is a clone of the anonymized template, the main
  database. The controller wires it before the container starts (URLs for
  its port, the Connect dummies, PayU's sandbox, crons off, queued jobs
  cancelled, the admin password) and reads where it stands for each changed
  module (`copy_state`: `behind`, `ahead`, `unknown`, `not_installed`,
  from the module versions, a schema probe and production's pins). In the
  container the bring-up catches it up to the PR's base at `--code base`
  from minute 0, and after the static checkpoint upgrades or installs the
  PR's modules at `--code pr`. It is `data_only`, queried and never served
  or upgraded, when a changed module is `ahead`, and always in a replay;
  it is `unavailable` when the template is missing or too old.
  `odoo-env psql anon` is read-only, and `anon` is never reset.
- `scratch` (`cs_<hex>`) starts empty with `pg_trgm` and `unaccent`. Every
  install there goes through `odoo-env`: `l10n_ch` first, then the
  requested modules, their dependencies and the fixtures' modules in one
  `-i` with five languages, then the fixture script (invented values only:
  a Poland company, a MyCompassion website per company, a PayU test
  provider, funds, an available and a departed child, active currencies,
  titles on the public forms, no default sales tax), then the isolation. It carries
  the PR's upgrade path when `anon` cannot (a replay, `ahead`, a failed
  base step, `unavailable`), the migration rehearsal when a migration needs
  one, deploy-order experiments and the modules' own tests (a `--demo`
  install). A pass on `scratch` proves a fresh install's state, not
  production's.

A database's state is `ready`, `data_only`, `empty`, `failed` or
`unavailable`. Each review's result says which database state each case
proved, and the published E2E section shows each database's state, the
copy's age and the copy state of each changed module.

The agent runs Odoo only through `odoo-env`, a command in the review image.
It never sees a password on its command line: `env/db.env` holds the
role's, the Odoo admin's and one per company-context login, and `env.json`
the rest. The commands it uses most:

```sh
odoo-env status                       # databases, states, bring-up, copy_state, servers, holds
odoo-env wait anon                    # until anon's bring-up has ended
odoo-env test anon --tags /module:Class [--code base]   # tests, recorded as T<n>
odoo-env serve scratch --code pr      # serve on its port; prints the URL
odoo-env psql anon -- -c '\d res_partner'   # read-only on anon
odoo-env shell scratch script.py      # odoo-bin shell; the script kept in evidence
odoo-env fresh scratch -i m1,m2 --demo   # reset scratch, install from nothing
odoo-env rehearse                     # the migration rehearsal on scratch
odoo-env order scratch --first pr     # one deploy order on a clean scratch
odoo-env login anon ch_donor_on_pl_site  # a company-context user
odoo-env hold anon / release anon     # reserve a database for a series
```

`--code` chooses the trees Odoo sees: `pr` (the default: the PR and its
runnable companions merged into their bases), `pr-only`,
`companions-only` and `base`. At most `e2e.max_servers` (2) Odoo servers run
at once, each database on its port from `e2e.http_ports`; `odoo-env test`
runs on the spare port (8069), one run at a time. The exit codes are 0 ok,
1 failed, 2 usage, 3 busy (held, no server slot, or another test run, after
10 minutes), 4 timeout, 5 not ready,
6 refused, 7 stack failed (a module no PR changes failed to install), 8
gated (the PR's code before the static checkpoint) and 70 internal. Each
command prints the path of its Odoo log under `evidence/odoo/`.

Test outcomes come from `odoo-env`'s records of Odoo's log
(`tests.jsonl`), never from the agent: a test case of `e2e.json` cites its
invocations, and the controller derives the outcome. `db-history.jsonl`
records every command that changed a database and `env-setup.json` the
bring-up's steps. Each bring-up step has its own timeout in the `e2e`
section (catch-up, upgrade, install, fixtures, server start), and the
controller's clone of the template has `e2e.clone_timeout_minutes`. At the
end of the run both databases and the
role are dropped; a database a crash left behind is dropped on the
controller's next poll.

## The Odoo stack and odoo-run (E2E)

The review container runs Odoo 18 on Columba's own checkout of the stack,
mounted read-only as `/stack`: `odoo/` and the two parent repos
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
Odoo. A malformed file stops sync before it does anything.

The parent repos follow `e2e.stack_branch` and their submodules follow the
SHAs the parents pin. CompassionCH repos are read with a short-lived
read-only App token, revoked at the end. `revisions.json` in the stack
records each tree's and submodule's SHA, `odoo_source` as `pinned` or
`branch`, and `synced_at`, when a sync last found the stack current.

`columba run` syncs the stack by itself when it is older than
`e2e.stack_max_age_hours` (12) and no review runs; run the command only to
have it sooner. Both build the next stack beside the current one
(`.stack.next`) and replace it once complete and readable, so a sync that
fails or is stopped leaves the current stack in use. With nothing new, only
`synced_at` changes. Files that did not change are hard links, so a sync
needs little more disk than what changed. The command is refused while
a review, `review-local` or `odoo-run` uses the stack, and while a review's
cleanup is not confirmed; a review that starts during the sync keeps the
current stack, and the sync is then refused at the end. To start again from
nothing, remove the stack's directory while no review runs, then sync.

A review that finds no stack at all runs without end-to-end tests
(`no_stack`): it says the stack was missing on Columba's side, keeps the
changed modules' checks open and never says "No blocking issues". Each
attempt keeps the revisions it used in `attempts/<n>/stack.json`, and the
review's environment details say how long before it the stack was synced.

`columba odoo-run` runs Odoo in the review image, hardened as a review
container, on a database of Columba's PostgreSQL without real data (a dev or
fixture database; it refuses the reviews' `cr_*` and `cs_*` databases and
the template). It is the maintainer's tool; review agents use `odoo-env`.
It connects as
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

## The rules plugins

Every review gets the team's plugins of `review.plugins`, taken from
`plugins/` in the org's public repository `review.plugins_repo` (its default
branch). Columba keeps a clone in `<state_dir>/toolkit/`, with its commit in
`revisions.json`. `columba run` refreshes it at the same age as the stack
and under the same rules, and `columba stack sync` after the stack; run it
by hand once on a machine that only does `review-local` or replays. A
sync that fails leaves the current clone in use. It also fails when a plugin
brings anything but skills and agents (hooks, an MCP server, settings),
holds a symbolic link, or lacks a file the prompt names (`USED` in
`plugins.py`): the log says which. Fix it in the toolkit, or remove the
plugin from `review.plugins`.

A review copies the plugins to its directory (`plugins/`) when it starts and
keeps that version through its resumes. A replay uses today's rules. The
commit is in `run.json` (`tool_versions`, `rules-plugins`). A review that
finds no usable clone goes on without them, and the log says "no rules
plugins".

## Staging Connect (E2E)

A review reaches Compassion's staging Connect API through the staging
proxy that `columba run` and `review-local` serve beside the metering
proxy, on `e2e.staging_proxy_port`. The review container reaches it at
`e2e.staging_url_in_container`. Its credentials are `staging.yaml` in the
secrets directory, readable by its owner only, with these keys under
`connect:`: `connect_url`, `connect_api_key`, `connect_client`,
`connect_secret` and `connect_token_server` (`connect_token_cert` may be
there too; reviews do not use it). They never enter the review container:
the databases get the dummy `columba-dummy` for the API key, client and
secret (on `anon` from the controller's wiring, on `scratch` from
`odoo-env isolate`), and the proxy puts the real values back on the way
out (ADR 0010). Without the file, or with a key missing or empty, the
proxy stays off and reviews keep `connect_fake`. The controller says so
once at start.

A review's token opens staging for the whole session: the window opens
right before the container starts and closes when the run ends. Every call
is forwarded (all writes are allowed on staging), and the proxy answers 429
after `e2e.staging_max_calls` calls of one review.

To tell whether a review ran against staging, look at `wiring.staging` in
the review's `env/env.json`, `staging` or `connect_fake`. The controller
log also has `staging window open` and `staging window closed after N
call(s)` for the review, and one `staging review=<id> <method> <route>
<status> <seconds>` line per call.
