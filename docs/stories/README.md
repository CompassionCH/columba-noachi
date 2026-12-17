# Stories

One file per story: a builder reads its story file, this README's section
for its epic, and the code. E1's plan is in `docs/design.md` §8.

| Story | Status | Depends on |
|---|---|---|
| 1.1 Skeleton, App auth, dry-run poll | Done (f500c8c) | — |
| 1.2 Eligibility and push proof | Done (c642ad4) | 1.1 |
| [1.3 Publisher](1.3-publisher.md) | Done (9179484) | 1.1, 1.2 |
| [1.4a Metering proxy](1.4a-metering-proxy.md) | Done (809c00b) | 1.1 |
| [1.4b Review image and runner](1.4b-review-image-runner.md) | Done (804143c) | 1.1, 1.2, 1.4a |
| [1.4c Triage and queue](1.4c-triage-queue.md) | Done (c606c62) | 1.4b |
| [1.5 Money rules](1.5-money-rules.md): admission, 75% alert, 20% gate, runaway guard | Done (b24a98c) | 1.4a, 1.4c |
| [1.6 Controller loop](1.6-controller-loop.md) and E1 acceptance on compassion-website#456 | Done (b7bf55b); E1 acceptance passed 2026-11-23 | all |
| [1.7 A review that reads well](1.7-review-format.md): human needed at the top, Done by line, tone | Done (this merge) | 1.6 |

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

## E2: first end-to-end tests

Goal (PRD epic E2, ADR 0009): the review of a test PR shows the result of
the tours its change can affect and of the agent's own browser checks, run
on a clone of the anonymized copy of production with the PR's code, and
how long each phase took. Acceptance on compassion-website#456.

| Story | Builder | Status | Depends on |
|---|---|---|---|
| [2.1 Columba's PostgreSQL and the template import](2.1-template-import.md) | Opus 5.5 high | Done (dd879b4) | contracts |
| [2.2 Odoo and Chrome in the review image, the stack](2.2-odoo-image-stack.md) | Opus 5.5 medium | Done (a23f6cd) | contracts |
| [2.3 Hand-over and phase B](2.3-handover-phase-b.md) | Opus 5.5 high | Done (b3b8e9b, 26e5fd5) | 2.1, 2.2 (interfaces below) |
| [2.4 Tours](2.4-tours.md) | Opus 5.5 medium | Done (3cb9452) | 2.3 |
| [2.5 Browser checks](2.5-browser-checks.md) | Opus 5.5 medium | Done (12e55dc) | 2.3 |
| [2.6 E2E section, verdict and timing](2.6-e2e-section-timing.md) | Opus 5.5 medium | Done (423b335) | contracts |
| [2.7 Bring the clone up to the stack](2.7-catch-up-upgrade.md) | Opus 5.5 medium | Done (8fefff8) | 2.1–2.6 |
| [2.8 Test the PR merged into its base branch](2.8-test-the-merge.md) | Opus 5.5 high | Done (939fd4a) | 2.7 |

**Acceptance run, 2026-11-25, compassion-website#456 at a0c2126** (milestone
fixes 699133d, template from the anonymized copy of 2026-11-11): one COMMENT
review, "Changes requested", with an E2E section. Both browser checks
confirmed the planted bugs (a visitor can choose the request's
responsible; a bad `assign_to` gives a server error). The tour
`TestContactUs` failed in the back office because the stack (18.0 branch) is
ahead of production's database: story 2.7. Phases: review 2.5 min,
clone 35 s, upgrade 26 s, tours 4.5 min, browser 3.8 min; 12.5 min and
1.27 $ in all (`columba stats`).

**Re-run after 2.7, c8c3801:** the catch-up of the 12 modules behind the
18.0 branch failed on the copy in `partner_communication_compassion`'s
18.0.1.0.7 end-migration (CompassionCH/compassion-modules#2224): with no
child to prepare, `with_delay_sh(..., split=50)` delays an empty job group
and queue_job raises `ValueError: Expecting jobs`. The review said so as
the environment's failure ("not caused by this PR"), blocked the cases and
kept "Changes requested" from the must-fix finding. The guard is merged
(CompassionCH/compassion-modules#2227) and the pin bumped in
addons-compassion-base (8a3922e).

**Run 3, 19c818d (2026-11-26):** the catch-up (14 modules) and the tour
passed, but every page then answered 500: the PR branch is 5 commits
behind 18.0, the catch-up brought `theme_compassion_2025` up with the base
code (a new website field used by the footer), and phase B served the
head's older tree without it. Story 2.8: phase B tests the PR merged into
its base, and a server that answers errors fails fast.

**Run 4, 0e8a354 (2026-11-26), same stale branch: E2 accepted.** The code
under test was the PR merged into 18.0; catch-up 83 s, upgrade 27 s, server
up in 8 s, tour passed, both browser checks ran and failed at the planted
bugs (forged `assign_to` sets the responsible; a non-numeric one gives a
server error). 10.7 min and 1.15 $ in all (review 0.38 $, browser checks
0.76 $).

Wave 1 builds 2.1, 2.2, 2.3 and 2.6 in parallel; 2.3 codes against the
interfaces below with fakes and merges main once 2.1 and 2.2 are in. Wave 2
builds 2.4 and 2.5. Landed on main first (the contracts): the `e2e` config
section (`columba/config.py`, `config/columba.yaml`, off by default), the
`phases` and `templates` tables (migrations 8 and 9), `columba/phases.py`,
the schemas `e2e-plan` and `cases` with samples, the plan section of
`columba/agents/orchestrator.md`, and `deploy/compose.yaml`.

### The shape of a review with E2E

1. **Phase A, as in E1, no database.** The orchestrator reviews the code and
   writes `out/findings.json`, then `out/e2e-plan.json`: the tours to run,
   its own browser checks (title and steps) and what remains for a human.
   The plan is written before the agent sees any data, so its words may
   reach GitHub (ADR 0006). `/stack` (the Odoo stack) is mounted read-only
   so it can find tours in other modules.
2. **Hand-over** (controller). When the runner says phase A is done, the
   controller freezes `findings.json` and `e2e-plan.json`, computes on the
   host, from the code, the trusted inventory (the modules to upgrade or
   install and the expected tour methods), clones the template into a
   database owned by a new role for this review only, writes the Odoo
   config, the database access, the inventory and the deadline into
   `/review/handover/`, revokes the review's GitHub token, connects the
   container to the `columba-e2e` network (only now can it reach
   PostgreSQL), and says go.
3. **Phase B** (runner, in the same container). Code, not the agent, does
   the deterministic steps: upgrade the PR's modules (install new ones)
   from `/review/pr`, a read-only checkout of the head merged into
   `base_sha` (2.8: the database is brought up to the base, so the code is
   the base plus the PR; phase A may have changed `/review/head`, for
   example with pre-commit fixers), run the
   planned tours and record each method's result and time, start the Odoo
   server. Then the same agent session continues and runs its
   planned browser checks with `agent-browser`, recording each outcome
   through a tool. The runner writes `out/cases.json` (IDs, enums and
   numbers only) and `out/phases.jsonl`.
4. **Check and publish** (controller). After the hand-over the controller
   collects only phase B's files: the frozen phase A files are never
   replaced. Cases are checked against the frozen plan and the trusted
   inventory, and names shown on GitHub come from those, not from
   `cases.json`; the review gets an E2E section and the FR8 verdict rule;
   the clone and the role are dropped. Screenshots, logs and transcripts
   stay on the machine.

A PR that changes no module and plans no case needs no hand-over: its E2E
section says "not applicable" and why (FR7).

Rules that hold everywhere:

- **Columba's PostgreSQL holds only checked templates and review clones**
  (`deploy/compose.yaml`, container `columba-pg`, network `columba-e2e`, no
  host port; the controller works through `docker exec columba-pg ...`).
  No builder or agent connects to any other database server: real data
  lives outside Columba. Only the conductor imports the anonymized copy.
- **Nothing seen in phase B reaches GitHub.** GitHub gets plan text written
  in phase A, module and test names from the code, enums and numbers.
- The review container never gets the PostgreSQL superuser password; it
  gets one role that owns its own clone. That role can connect to its clone
  and to the empty `postgres` database (Odoo checks there that the database
  exists), and to nothing else: no template, candidate, `_prev`, other clone
  or the `columba` database.
- What the template holds (`anonymized` or `fixture`) comes only from its
  `templates` row (`template_status(...).dataset`), never from config.
- **Tests:** unit tests with fakes for logic; integration tests against
  `columba-pg` are marked `e2e` (`pytest -m e2e`, skipped when the container
  is not running) and use databases named after the story (`t21_*`,
  `t22_*`, ...), dropped at the end.
- No paid model calls by builders: the conductor runs live reviews.

### Interfaces between the stories

**2.1 → 2.3** `columba/controller/pg.py`:

```python
@dataclass(frozen=True)
class ReviewDb:
    dbname: str  # e.g. "cr_<16 hex of sha256(review_id)>"
    user: str  # the review's role, LOGIN, no other rights
    password: str  # random; never logged, never in an exception message
    host: str  # cfg.e2e.postgres_host
    port: int  # cfg.e2e.postgres_port


class Postgres:
    def __init__(
        self, cfg: Config, run: Callable[..., CompletedProcess] | None = None
    ): ...
    def create_review_db(self, review_id: str) -> ReviewDb: ...
    def drop_review_db(self, review_id: str) -> None: ...  # idempotent
    def orphan_review_dbs(
        self, running: set[str]
    ) -> list[str]: ...  # names, for cleanup


@dataclass(frozen=True)
class TemplateStatus:
    usable: bool
    reason: str | None  # "template_missing" | "template_too_old"
    dataset: str | None
    approved_at: str | None
    age_days: float | None


def template_status(
    state: State, cfg: Config, now: datetime | None = None
) -> TemplateStatus: ...
```

**2.2 → 2.3** `columba/controller/stack.py`:

```python
def addons_path(cfg: Config, pr_repo: str) -> str:
    """Odoo's addons_path as the container sees it: /stack/... entries, with
    the PR repo's submodule replaced by /review/pr (the read-only head)."""
def revisions(cfg: Config) -> dict[str, str]:  # path in the stack -> SHA
```

The image (2.2) provides `/opt/odoo/bin/python` (Odoo's dependencies),
`agent-browser` on `PATH`, Chrome with `ODOO_BROWSER_BIN` set, and expects
the stack mounted read-only at `/stack` (`/stack/odoo/odoo-bin`).

**2.3 → 2.4, 2.5** `columba/runner/e2e.py` calls, in this order:

```python
tours.run(ctx: PhaseB) -> list[dict]     # columba/runner/tours.py (2.4)
browser.run(ctx: PhaseB) -> list[dict]   # columba/runner/browser.py (2.5)
```

`PhaseB` (defined by 2.3) carries the job, the frozen plan (read from
`/review/handover/plan.json`, never from `out/`), the trusted inventory
(`/review/handover/expected.json`: the modules to upgrade and install, and
for each planned tour the expected methods with `expected` or
`skipped_in_base`), the paths, the Odoo config path, the clone's name, the
HTTP port, the absolute deadline (`/review/handover/deadline`: the runner
writes `cases.json` before it), a `phase(name, case_id)` context manager
that appends to `out/phases.jsonl`, and, for 2.5, the agent session to
continue. Each returns case objects of
`cases.schema.json`, and also records each case the moment it is
finished with `ctx.record(case)`, so a cutoff at the deadline keeps the
cases already done. 2.3 ships stubs that report every planned case as
`skipped`; 2.4 and 2.5 replace them.

**2.3 → 2.6** the run's E2E status, `frozen/e2e.json` written by the
controller after the run:

```json
{"enabled": true, "dataset": "anonymized", "blocked": null,
 "not_applicable": null, "template_age_days": 3.2,
 "base_ref": "18.0", "base_sha": "<40 hex>"}
```

`base_ref` and `base_sha` (2.8) name the base the PR was merged into for
phase B (or did not merge into); absent in files written before 2.8.

`blocked` is null or one of: `template_missing`, `template_too_old`,
`findings_invalid`, `plan_invalid`, `handover_failed`, `catch_up_failed`
(2.7: the clone could not be brought up to the stack; the environment's,
not the PR's), `upgrade_failed`, `upgrade_timeout`, `server_failed`,
`server_error` (2.8: Odoo listened but `/web/login` answered 5xx on 10
polls in a row; `cases.json`'s `setup.server` is then `error`),
`phase_b_timeout`, `phase_b_interrupted`, `results_invalid`.
`not_applicable` is null or `no_module_no_case` (nothing to upgrade,
nothing planned), `modules_not_installed` (2.7: every module of the PR is
one production has not installed, and nothing is planned) or
`merge_conflict` (2.8: the PR does not merge cleanly into `base_sha`, so
there is no phase B; the PR's state, no verdict change). With E2E
disabled the file says `{"enabled": false}` and the review is an E1 review.
2.3 also writes `frozen/expected.json` (and the same file as
`handover/expected.json`), the trusted inventory, which 2.4 maps results
onto and 2.6 checks the cases against:

```json
{"schema_version": 1, "head_sha": "<40 hex>",
 "upgrade": ["website_crm_request"], "install": [],
 "catch_up": ["hr_switzerland"], "not_installed": [], "missing_in_stack": [],
 "tours": {"T1": {"test_contact_us": "expected", "test_old": "skipped_in_base"},
           "T2": {}}}
```

The three lists come from story 2.7, read at the hand-over from what the
clone has installed (`ir_module_module`: name, state, `latest_version`):
`catch_up` holds the installed modules the stack (the PR's repo at its
base) has in a higher version, upgraded in phase B before the PR's
modules; `not_installed` the PR's modules production has not installed
(taken out of `upgrade`, not tested); `missing_in_stack` the installed
modules the stack lacks (reported only). `cases.json`'s `setup` has
`catch_up` (a step value) next to `upgrade` and `server`.

Every planned tour ID is a key of `tours`. `{}` means the class was not
found: the case is `T2` alone, expected `missing`. A method is `expected`
or `skipped_in_base`.

**Phases** (`columba/phases.py`): 2.3 times `prepare`, `review`,
`handover`, `clone`, `cleanup` and writes the container's `upgrade`,
`odoo_start` (2.7 adds `catch_up`, before `upgrade`); 2.4 `tours` and each `tour`; 2.5 `browser` and each
`browser_case`; 2.6 `queue`, `check`, `publish` and the report.

## E3: complete code review

Goal (PRD epic E3): every listed PR gets a complete code review, whatever
its size and however many heads it goes through. A survey of the code on
2026-11-26 found FR11 (supersede) done, FR10, FR13, FR15, FR19 and FR20
partial, and FR16, FR18 and FR21 missing; the stories cover those gaps
only.

| Story | Builder | Status | Depends on |
|---|---|---|---|
| [3.1 Fan-out with a cross-area pass](3.1-fan-out.md) | Opus 5.5 high | Done (ac12eda) | E2 |
| [3.2 Resume paused and interrupted reviews](3.2-resume.md) | Opus 5.5 high | Done (ee2494e) | E2 |
| [3.3 Delta review on a new head](3.3-delta-review.md) | Opus 5.5 medium | Done (6977bd8) | 3.1 |
| [3.4 Rules from the base, questions, human-needed](3.4-rules-and-human-needed.md) | Opus 5.5 medium | Done (ebd3dfa) | E2 |
| [3.5 Impact per instance, multi-company hints](3.5-instance-impact.md) | Opus 5.5 medium | Done (349631b) | 3.1, 3.4 |
| [3.6 Odoo core at production's revision, neutral wording](3.6-odoo-pin-and-wording.md) | Opus 5.5 medium | Done (9e017b5) | 3.5 |
| [3.7 A cut call costs what it used](3.7-cut-calls.md) | Opus 5.5 medium | Done (merged 2026-12-02) | E3 runs 5-6 |

Waves: 3.1 and 3.2 in parallel (prompt, triage and render against queue,
loop and launcher); 3.4 started early beside 3.2 and merged before 3.3
(findings schema version 3 for 3.4, version 4 for 3.3); then 3.5, then
3.6.

Shared rules for E3:

- **Children, deltas and resumes stay inside one review.** One job row,
  one `review_id`, one proxy token, one reservation per head (ADR 0001,
  story 1.5, story 1.6 D8). Nothing in E3 gives a head a second budget or a
  second review.
- **Controller text, not model text,** for every reason, note or label the
  controller adds (coverage completion, human-needed patterns, resume
  states).
- **Triage JSON is the contract with the agent.** New keys: `fan_out`,
  per-area `files` and `changed_lines` (3.1); `previous` and the delta's
  files (3.3); `agent_docs`, `agent_docs_changed` (3.4); `instances`,
  `companies`, `mc_hints` (3.5). The orchestrator prompt names each key it
  uses.
- **The findings schema** gets one version bump per story that changes it
  (3.1 coverage rule, 3.3 `previous` and `rechecked`, 3.4 questions,
  3.5 `impact`); samples and the publisher's validation follow.
- **Acceptance.** E3 is accepted when, on test PRs: a multi-module PR fans
  out with coverage per area (3.1); a controller killed mid-review resumes
  the same review (3.2); a fix pushed for one planted bug is reported fixed
  in a delta review (3.3); the human-needed block shows the controller's
  path reason (3.4); a shared-module change shows expected impact per
  instance (3.5).

**Acceptance runs on compassion-website#456 (2026-11-26).** Run 5
(278240b, three new modules): killed after spending, resumed from its
session under the same review id and finished once (3.2); the result was
held by the guard, whose e-mail pattern read a quoted `@api.depends` as an
address (fixed). Run 6 (ea9708f): published with the delta block (3.3),
controller human-needed reasons for payment and crowdfunding paths (3.4),
the expected-impact table for both instances (3.5), coverage per area with
the untouched module carried forward (3.1), and E2E on the merged code.
The ledger booked about 9 USD per run, but most of it was the
worst-case reservation of four cut streams; Anthropic's cost export shows
about 2 USD per run (story 3.7 books a cut call at the usage it showed).
Run 7 (a970965, 2026-12-02): a fix for two findings (the deadline guard and
the end-of-file newlines) was reported "Fixed" in the delta block, the three
others "Still present", the three changed areas re-checked in full; 1.70
USD and 12 minutes (3.3). **E3 accepted on 2026-12-02.**


## E5: complete end-to-end tests

Goal (PRD epic E5, Decisions Log 2026-12-02): phase B tests what a PR
affects across modules and companies, and reaches staging systems without
any real credential in the review container (ADR 0010). E5 takes from E4
the staging wiring and the cancelling of jobs queued during an upgrade.
Cut for now: the fixture template per stack revision (FR23's fresh install;
new modules keep getting `-i` on the anonymized clone) and draft tour
tests (FR28).

| Story | Builder | Status | Depends on |
|---|---|---|---|
| [5.1 Queued jobs off, test mode, every provider credential cleared](5.1-phase-b-hygiene.md) | pi | Done (merged 2026-12-02) | E3 |
| [5.2 Staging Connect through a host proxy](5.2-staging-connect-proxy.md) | Opus 5.5 medium | Done (merged 2026-12-02) | 5.1 |
| [5.3 Payments through PayU's sandbox](5.3-payu-sandbox.md) | pi | Done (merged 2026-12-02) | 5.1 |
| [5.4 Tests by affected flow](5.4-tests-by-affected-flow.md) | Opus 5.5 medium | Done (merged 2026-12-02) | E3 |
| [5.5 Company contexts](5.5-company-contexts.md) | Opus 5.5 medium | Done (merged 2026-12-02) | 5.4 |

Waves: 5.1 and 5.4 in parallel; then 5.2 and 5.3 (both after 5.1) and 5.5
(after 5.4); 5.2 and 5.5 touch different files.

Shared rules for E5:

- **No real credential in the container.** Staging credentials live in
  `$COLUMBA_SECRETS_DIR/staging.yaml` and are used only by the controller's
  staging proxy (5.2). The clone holds dummies (Connect) or public sandbox
  values (PayU, 5.3). PostFinance gets nothing until a test space exists.
- **Test mode is set by Columba** after every catch-up and upgrade (5.1),
  whatever the PR's data does.
- **Controller text, not model text,** for every new reason, label and
  limit (5.4's tour-edit reason, 5.5's context labels and blocked reasons,
  5.2 and 5.3's `e2e.json` states).
- **Only enums reach GitHub** (ADR 0006): company contexts are `ch_only`,
  `pl_only`, `both_ch`, `both_pl`, never names read from the clone.

Shared contracts, landed on `main` before builders start (milestone
review 2026-12-02, `docs/_collab/e5/milestone-1-decisions.md`):

- **C1 Schemas accept both versions during E5.**
  `columba/schemas/e2e-plan.schema.json` and `cases.schema.json` take
  `"schema_version": {"enum": [1, 2]}`; every new field is optional. The
  runner keeps writing version 1 until 5.5 switches it to 2, so no live
  review breaks between the contract commit and 5.5's merge. Version 2
  adds: on plan tour and browser items an optional `contexts` array (enum
  `ch_only`, `pl_only`, `both_ch`, `both_pl`; tours take only `both_*`);
  on a case an optional `context` (that enum or null) and an `id` that may
  end in `@<context>`; on the cases file an optional `setup.contexts`
  (C4).
- **Triage keys (5.4).** In `triage.triage()` (stored in the job row):
  `tests_changed`, `tests_changed_more`. In `impact.context` (`job.json`
  only): `dependents` (null without an approved inventory),
  `dependents_more`, `tour_edits`. The controller reads `tour_edits` from
  the recorded `job.json`, never from the queue row.
- **C2 Inventory (`expected.json`) version 2 (5.4).** `tours` (the method
  map) is unchanged; a sibling key gives each tour's files. Readers accept
  version 1 without it.

  ```json
  {
    "schema_version": 2,
    "tours": {"T1": {"test_contact_us": "expected"}},
    "tour_files": {
      "T1": {
        "file": "my_compassion/tests/test_contact_us.py",
        "js_files": ["my_compassion/static/tests/tours/contact_us.js"],
        "source": "base"
      }
    }
  }
  ```
- **C3 `handover/wiring.json` (5.2, 5.3).** Written by the hand-over in
  the hand-over directory, read by `PhaseB`, copied into the final
  `e2e.json`. Controller enums only. `e2e-browser.md` gets two
  placeholders, `{{connect}}` (filled by 5.2) and `{{payments}}` (filled
  by 5.3); the contract commit adds them with today's texts (Connect is
  faked; nothing about payments) so `main` works before either story.

  ```json
  {
    "staging": "staging",
    "payments": {"payu": "sandbox", "postfinance": "no_credentials"}
  }
  ```

  `staging` is `"staging"` or `"connect_fake"`; each `payments` key is
  `null` when its module is not installed on the clone.
- **C4 Effective runs in `expected.json` (5.5).** The hand-over, which
  gets the job's triage, writes the contexts it kept per plan item and
  why it dropped the others; the runner and `e2e._slots` expand case ids
  only from it. The runner reports each context's status in the cases
  file.

  ```json
  "contexts": {
    "B1": {"runs": ["ch_only", "pl_only"], "dropped": {}},
    "T1": {"runs": [], "dropped": {"both_ch": "no_company_hint"}}
  }
  ```

  and in the cases file: `"setup": {"contexts": {"ch_only": "ok",
  "pl_only": "company_not_found"}}`. An item absent from `contexts` runs
  once with no context.
- 5.4 merges before 5.5: both edit the orchestrator's "End-to-end plan"
  section and `render.py`'s `_case_line` and `e2e_section`. 5.2 and 5.3
  each fill only their own key of C3 and their own placeholder.

Acceptance: on the test PR, a PR touching a shared module runs tours of a
dependent module, and a JS-only edit of a tour's steps is flagged and its
case marked "changed by this PR" (5.4); a company-dependent change is
tested in the CH and PL contexts and the report names them (5.5); a page
that searches children or shows a beneficiary summary calls staging
Connect through the proxy (5.2); a PL donation is paid with a PayU sandbox
card (5.3); no queued job runs after the upgrade and every provider is in
test mode (5.1).

**Acceptance runs on compassion-website#456 (2026-12-02).** Run 8
(dcebc73, a tour step dropped and the PayU provider lookup without its
company): the tour-edit reason under "Human review needed", `T1` marked
"changed by this PR" (5.4); the planted company bug a Must fix, confirmed by
a failed browser check on the Swiss website because the Polish PayU
provider is now published on the clone, the Polish check passing (5.3,
5.1); `wiring.json` with `payu: sandbox` and `postfinance:
no_credentials`. Runs 9 and 10 (the child search with its age bounds
swapped): company contexts ran for a browser check (5.5), but the planner
left the Connect flow to a human tester; the browser and planner texts now
say that every call to staging Connect is allowed (Decisions Log
2026-12-02). Run 11 (cb842e6): 11 calls through the staging proxy (token,
child searches, an e-commerce hold, child details, all 200), the sponsorship
search check failing for the planted bug (5.2), the donation tour in both
company contexts (5.5). About 1.8 to 2.8 USD and 13 to 19 minutes per run.
**E5 accepted on 2026-12-02.** Not yet seen live: a PayU sandbox card
payment, and a back-office company context (`ch_only`, `pl_only`).

## E7: one live review session

Goal (ADR 0011; Decisions Log 2026-12-02 and 2026-12-03): a review is one
Agent SDK session in one container. From its first minute the reviewer has
the PR merged into its base, the companion PRs it depends on, two
PostgreSQL databases owned by the review's role and full power on them
through one command, `odoo-env`. It reads first and writes what it found by
reading before any database runs the PR's code (the static gate); then it
runs the modules' tests, scripts, upgrades, deploy orders and browser
checks, and keeps its findings, notes and test report current as a
coherent checkpoint. Whatever stops it, the controller publishes the last
coherent checkpoint. The freeze of phase A, the hand-over and phase B go.

The two databases (no demo database, 2026-12-03):

- `anon` (`cr_<hex>`): a clone of the anonymized template, the main
  database. A live PR's base step (catch-up at `--code base`) runs from
  minute 0; after the static gate the PR's modules are upgraded (`-u`) or
  installed (`-i`) at `--code pr`. It is `data_only` (queried, never
  served) when its changed modules are `ahead`, and always in a replay.
- `scratch` (`cs_<hex>`): empty, with `pg_trgm` and `unaccent`. Every
  install there goes through `odoo-env`: `l10n_ch` first, then the
  requested modules, their dependencies and the fixtures' modules in one
  `-i`, with `--load-language en_US,de_DE,fr_CH,it_IT,pl_PL`, then the
  fixture script, then the isolation. It carries the PR's upgrade path when
  `anon` cannot (a replay, `ahead`, a failed base step, `unavailable`),
  the migration rehearsal, deploy orders and the agent's experiments.

A review says which database state each result proved: the copy's, or a
fresh install's. A fresh Odoo 18 Boolean column has no `DEFAULT`
(spike 7.0), so a migration is never called correct from `scratch` alone.

| Story | Builder | Status | Depends on |
|---|---|---|---|
| 7.0 Spike on the dedicated machine | conductor | Done 2026-12-03 (no code) | — |
| 7.1 Demo template | — | Dropped 2026-12-03 (number kept) | — |
| [7.2 The review environment](7.2-review-environment.md) | Opus 5.5 medium | Done 2026-12-07 (49359b5) | contracts |
| [7.3 Companion PRs](7.3-companion-prs.md) | Opus 5.5 medium | Done 2026-12-07 (3f4e2c9) | contracts |
| [7.4a `odoo-env`: databases and servers](7.4a-odoo-env-databases.md) | Opus 5.5 medium | Done 2026-12-07 (9850acb) | contracts |
| [7.4b `odoo-env test`: execution and records](7.4b-odoo-env-test.md) | Opus 5.5 medium | Done 2026-12-07 (1f88a28) | contracts (C4's `Runtime`, faked) |
| [7.5 One live session: runner, launcher, proxy](7.5-live-session.md) | Opus 5.5 medium, Opus high review at the gate | Done 2026-12-08 (0a39f38) | 7.2, 7.4a, 7.4b |
| [7.6 Results, verdict, unfinished review, guard](7.6-results-verdict.md) | Opus 5.5 medium | Done 2026-12-07 (3958d76) | contracts |
| [7.7 Prompts](7.7-prompts.md) | Opus 5.5 medium; the maintainer reviews | Done 2026-12-08 (0a39f38, with 7.5) | contracts; merged right after 7.5 |
| [7.8 Dead code removal](7.8-dead-code.md) | pi (small local model) | Done 2026-12-08 (252c0f8) | 7.5, 7.6, 7.7 merged |
| [7.9 Retention and disk](7.9-retention.md) | pi (small local model) | Done 2026-12-07 (313718c) | contracts |

Waves: wave 1 in parallel, 7.3, 7.4a, 7.4b, 7.6 and 7.9; wave 2, 7.2 then
7.5, with 7.7 alongside; then 7.8, then the docs (the conductor's:
`docs/design.md`, the README's shape of a review, AGENTS.md's ADR 0006
rule, `docs/operations.md`).

Shared rules for E7:

- **Nothing that runs today breaks until 7.5 switches.** New schema
  versions are read beside the old ones, new config keys have defaults,
  the migration is additive, `stack.addons_path` still takes a repo name.
  Each wave-1 story adds its code beside the two-phase pipeline and is
  wired in by 7.5 (runner, launcher, proxy) or 7.6 (loader, render, loop);
  7.8 removes the old path.
- **Controller text, not model text,** for every stop reason, E2E reason,
  environment line, copy-state line, companion line and progress label
  (`columba/session.py`). The agent's prose (findings, notes, e2e report)
  reaches GitHub only through the identifier guard, which also matches
  exactly every secret the controller generated for the review (ADR 0011).
- **Real data stays out of tracked files and tests.** Unit tests use fakes
  and the samples in `columba/schemas/`; `-m e2e` tests run on
  `columba-pg` with databases and roles named after the story (`t72_*`,
  `t74a_*`, ...), dropped at the end, and never on the anonymized template
  except by cloning it the way the controller does.
- **No paid model calls and no GitHub writes by builders.** Read-only
  GitHub calls are allowed in 7.3's integration test.
- **Contract files are the conductor's.** A builder who needs a change in
  `columba/session.py`, `columba/schemas/*`, `columba/runner/odoo_env/__init__.py`,
  `columba/config.py`, `config/columba.yaml`, `columba/phases.py` or the
  migrations asks the conductor instead of editing them.

### Contracts (landed on `e7/contracts` before any builder)

- **C1 Old and new side by side.** `findings.schema.json` reads versions 1
  to 6; `e2e-plan` and `cases` stayed until 7.8, which removed them.
  `phases.CONTROLLER_PHASES` and `CONTAINER_PHASES` were the union of the
  two-phase path's and E7's until 7.8; they are now E7's own lists
  (`LIVE_CONTROLLER_PHASES`, `LIVE_CONTAINER_PHASES`), and `columba stats`
  sorts older phase rows after them. `contexts.CONTEXTS` is unchanged and
  `LIVE_CONTEXTS` adds the two cross-site contexts. `e2e.timeout_minutes`,
  `e2e.http_port` and `review.memory` stayed until 7.8, which removed them
  (the config loader refuses them now). `config/columba.yaml` carries E7's values for keys that exist today
  (`review.timeout_minutes` 120, `review.delta_base_usd` 3.5, `e2e.memory`
  9g, `tools` in `review.read_repos`); their dataclass defaults change with
  the story that switches their meaning (7.5 for the timeout, 7.2 for the
  other two). `spend.monthly_cap_usd` stays 200 until go-live (250).
- **C2 Paths and files** (`columba/session.py`). In the container:
  `/review/base` (ro), `/review/head` (rw), `/review/pr` (ro, the head
  merged into `base_sha`), `/review/companions/<repo>/{head,base,merged}`
  (ro), `/stack` (ro), `/review/env` (ro, controller-written: `env.json`,
  `db.env`, `odoo-<db>-<profile>.conf` per database and profile, `wrap-up`
  when the final turn is due, `final-open` once the ledger has opened the
  final reserve), `/review/evidence` (rw), `/review/odoo-data`
  (rw), `/review/out` (rw, this attempt's), `/review/session` (rw),
  `/review/previous` (ro, delta reviews), `/review/github/token` (ro). On
  the host, per review directory: `attempts/<n>/out/` per attempt
  (mounted as `/review/out`), `env/`, `evidence/`, `odoo-data/`,
  `companions/`, `collected/` (replaces `frozen/`) and
  `generated-secrets.json` (0600, C3). The files of `out/` are
  `session.OUT_FILES`; the checkpoint lives in `out/checkpoint/` (C8).
  `agents/e2e-tester.md` exists and is in `launcher.AGENT_FILES` from the
  contracts on (a placeholder 7.7 fills).
- **C3 `env.json` version 1, `db.env` and the generated secrets.**
  `columba/schemas/env.schema.json` and `env-sample.json`: the review id
  and attempt, `replay`, the role, PostgreSQL's host and port, each
  database (name, port from `e2e.http_ports` in the order `anon`,
  `scratch`, dataset, state, reason, template age, production's pins or
  null, the conf file per profile, URLs), `changed_modules` (repo, the
  profiles whose trees hold it, installed on `anon`), `copy_state` per
  changed module with its basis (`versions`, `probe`, `pin`) and versions,
  `partition` (on `anon`, per profile, `install` and `upgrade`),
  `catch_up`, `not_installed`, `missing_in_stack`, `rehearsal_needed` and
  its reasons, `ports` (the pool of `e2e.http_ports`), `probe_columns`
  (the stored columns of the fields the PR's diff adds, retypes or makes
  company-dependent, and those its migrations touch: module, model, field,
  table, column, why), `profiles` (per profile, the tree and SHA of the PR repo and
  each companion repo), `companions` (repo, number, SHAs, `github_state`
  open/merged/closed at the review's time (a replay's: at the reviewed
  commit's date), `trial_merge_ok` (the trial merge into its own base had
  no conflict, not a GitHub merge; null when none was tried),
  eligibility `run`/`read_only`/`not_readable`, reason, in the stack,
  found by), `wiring` (no secret: staging, payments, and in `public`
  the values `odoo-env isolate` writes: PayU's public sandbox values
  `payu_gpo_pos_id`, `payu_gpo_client_id`, `payu_gpo_client_secret`,
  `payu_gpo_second_key`, put on the PL company's `payu_gpo` provider of
  `anon` when `payments.payu` is `sandbox` and of `scratch` always, and
  Connect's `connect_api_key`, `connect_client`, `connect_secret`, the
  dummy where absent), `limits` and `contexts`. No password: `db.env` holds the secrets as
  `KEY=value` lines, 0600 for uid 1000: `PGHOST`, `PGPORT`, `PGUSER`,
  `PGPASSWORD` (the role), `ODOO_ADMIN_PASSWORD`, and one
  `CONTEXT_PASSWORD_<CONTEXT>` per context (upper case, e.g.
  `CONTEXT_PASSWORD_CH_DONOR_ON_PL_SITE`). The admin password is in the
  databases too: 7.2 sets `base.user_admin`'s password on `anon` during
  preparation, and 7.4a's isolation sets it on `scratch` after every
  install or reset (and on `anon` after its upgrade). Logins: `admin`, the users of
  `contexts.USERS`, and `columba_ch_donor`, `columba_pl_donor` for the
  cross-site contexts. The controller generates every secret before launch
  and appends them to `<review dir>/generated-secrets.json`
  (`{"attempts": {"1": ["<secret>", ...]}}`, 0600, never logged); the guard
  matches every secret of every attempt. After the run the controller
  writes `collected/env-status.json` (`env-status.schema.json` and
  `env-status-sample.json`; `copy_state` has `env.json`'s object form,
  `{"state", "basis"}` per module). `e2e` is `runs`, `merge_conflict`,
  `no_stack` (the stack missing or half synced: the known module checks
  stay, unmet, and "No blocking issues" is withheld, milestone 2 V2) or
  `disabled` (E2E off in the config), `merge` is `ok` or
  `conflict`; each database's state is the last one of `env-setup.json`
  (C5) or, if the bring-up never wrote it, the launch state; a failed one
  has its `step` and `module`, and `stack_age_hours` says how old the stack
  was (story 8.5); `reason` is
  one of `template_missing`, `template_too_old`, `ahead`, `replay`,
  `base_step_failed`, `pr_step_failed`, `stack_failed` or null. 7.2 writes
  it and 7.6 reads it, both validating it.
- **C4 `odoo-env`** (`columba/runner/odoo_env/__init__.py`): the commands
  and arguments (`parse()`, which hands everything after the first `--` to
  `run` and `psql` untouched, then `build_parser()`), the exit codes (0 ok,
  1 failed, 2 usage, 3 busy, 4 timeout, 5 not ready, 6 refused, 7 stack
  failed, 8 gated, 69 not built yet, 70 internal: `main()` turns any
  unexpected exception into 70), the errors that carry them, the `Runtime`
  protocol that 7.4a implements (`databases.load_runtime()`) and 7.4b's
  `test` uses, and the module split: `databases.py` is 7.4a's (every
  command but `test`), `testing.py` is 7.4b's, `__init__.py` and
  `__main__.py` are the contract's. Locks, holds and servers: at most
  `e2e.max_servers` servers, each database on its own port; `serve`
  detaches its server (its own session, `setsid`), so it outlives the Bash
  call; a `serve` past the limit stops a running server only if its
  database is not held, otherwise waits up to `BUSY_WAIT_SECONDS`, then
  exits busy. A hold is recorded with a holder id (`--holder`, else
  `$ODOO_ENV_HOLDER`, which the runner sets to the session id), not a
  process: it lasts until `release` with the same id or the session's end
  (the runner clears the holds then); while it lasts, `upgrade`, `test`,
  `fresh`, `order`, `rehearse`, a `serve` with another profile and the
  eviction of its server wait for another holder, then exit busy; the
  holder's own commands pass. `fresh`, `fixtures`, `order` and `rehearse`
  run on `scratch` only. `test` leases a port of the pool for Odoo's HTTP
  server (`Runtime.lease_port()`: a port no running server uses, locked by
  an exclusive flock on `STATE_DIR/ports/<port>.lock` held until the test
  exits, so two tests never share one), and without `-u`/`-i`
  needs a database it could serve (a `data_only` `anon` exits 5). `psql`
  on `anon` is read-only (`PSQL_OPTIONS`) and never waits for the bring-up
  or the gate. The static gate (ADR 0011) is `static_gate_open(out)`: true
  once the current checkpoint generation's `checkpoint.json` says
  `static` or `full`. Before it, the bring-up runs no step with the PR's
  code, and `main()` refuses (exit 8) the agent's commands that would run
  the PR's or a companion's code (`gated()`: `order` and `rehearse`
  always; `run`, `shell`, `upgrade`, `test`, `serve` and `fresh` unless
  `--code base`); reading and `--code base` work stay open. `wait
  --timeout <s>` waits at most that long and exits 4 (timeout) while the
  bring-up still runs, stopping nothing. Long commands:
  the runner sets `session.BASH_TIMEOUT_ENV` (Bash tool default 30
  minutes, the longest foreground command being an install from nothing
  with its fixtures after a busy wait, 28 minutes; maximum 40); on SIGTERM
  a command stops Odoo and records its step `cancelled` or its test run
  `interrupted`. The fixture step's modules, languages and
  records are constants of the module (`FIXTURE_MODULES`, `LANGUAGES`,
  `FIXTURES`).
- **C5 Runtime records**, written only by `odoo-env` and the bring-up:
  `tests.jsonl` (`test-record.schema.json`: one `invocation` record per
  `odoo-env test`, id `T<n>`, then one `method` record per test method,
  and one with `method: null`, outcome `error`, per class whose setup
  failed; `phases` is both `at_install` and `post_install` with or without
  `-u`/`-i`, as Odoo 18 runs them, and each method record carries its own
  phase), `db-history.jsonl` (`db-history.schema.json`: one record per
  command that changes a database, with the trees' SHAs and the modules
  installed and upgraded; `order` records carry `first`) and
  `env-setup.json` (`env-setup.schema.json`: the static gate, each
  database's state, path and steps, and `probe`, the shape of each
  `probe_columns` column on that database at the code it was read: type,
  default, NOT NULL). Samples in `columba/schemas/`;
  `schemas.read_jsonl()` checks a JSON Lines file line by line.
- **C6 Profiles and companions** (`columba/controller/stack.py`):
  `stack.profile(name, pr_repo, companions)` and
  `stack.addons_path(cfg, profile)`; `pr` puts `/review/pr` and the
  companions' `merged` trees, `pr-only` `/review/pr` and their own `base`,
  `companions-only` `/review/base` and `merged`, `base` `/review/base` and
  their own `base`; every other repo stays at the stack's pin. Only
  companions with eligibility `run`, a merged tree and a repo in the stack
  are passed. `stack.companion_tree(repo, tree)` gives
  `/review/companions/<repo>/{head,base,merged}`; a repo outside the stack
  (`tools`) has `head` and `base` only. In a replay,
  `launcher.date_stack` builds the review's own `stack/` (each tree at its
  last first-parent commit on `e2e.stack_branch` at or before the reviewed
  commit's committer date, submodules at their parent's gitlink, a pinned
  Odoo at its pin, no `.git`), which replaces `e2e.stack_dir` for every
  path, profile and inventory of the review and is the container's
  `/stack`; the date is `stack_as_of` in its `revisions.json` and `as_of`
  in the review directory's `stack-as-of.json`, and `review.md` and
  `verdict.json` carry it. A stack that cannot be dated is a launch error.
  `launcher.seal_replay_trees` then drops every ref, reflog and pseudo-ref
  of the replay's clones and prunes them. A live review is unchanged.
- **C7 The agent's files**: `findings.schema.json` version 6 (each finding
  has `verified`: `state` `reproduced`/`read`/`not_reproduced`, `how` when
  reproduced, `cases` naming `E<n>` cases; no free-text evidence),
  `notes.schema.json` version 1 (`investigated`, `now`, `left`,
  `required_checks` with ids `R<n>`), `e2e.schema.json` version 1
  (`databases_used`, `cases` with `id`, `kind`, `database`, `code`,
  `context`, `modules`, `required_check`, `title`, `checked`, `outcome`,
  `issue`, `caused_by_pr`, `finding`, `test_refs` and, for a browser case,
  `reached`; `not_tested`). A `test_refs` entry is `T3`, `a1:T3` (carried
  from attempt 1) or either narrowed to `/Class` or `/Class.method`
  (`session.TEST_REF`). A test case's outcome is derived by the controller
  from `tests.jsonl`, never taken from the agent: `pass` only if the
  invocation completed on the case's `database` with its `code` as profile
  (milestone 2 V1) and every referenced method passed, at least one of
  them (all skipped proves nothing, V3).
- **C8 The checkpoint.** `schemas.checkpoint_problems(files,
  invocations=, declared=, changes_modules=)` is the coherence rule both
  the watcher (7.5) and the controller (7.6) apply: `notes.json` first,
  `findings.json` (version 6) before `e2e.json`, every present file
  schema-valid, one head, a finding's `verified.cases` naming cases of
  `e2e.json`, a case's `finding` naming a finding's title, its `test_refs`
  naming known invocations, its `required_check` a declared check (in
  `notes.json` or `required.jsonl`), unique ids, and at least one declared
  check (in `notes.json` or retained in `required.jsonl`) at the static
  checkpoint when the PR or a companion changes Odoo modules. The watcher
  polls `out/` every 10 s. Each coherent set becomes a generation:
  `out/checkpoint/gen-<seq>/` (`session.generation_name`) gets
  `notes.json`, `findings.json`, `e2e.json`, `required.jsonl` (the previous
  generation's lines plus each newly declared check,
  `required.schema.json`; it only grows) and `checkpoint.json` last
  (`checkpoint.schema.json`: `seq`, `attempt`, `taken_at`, `kind`
  `notes`/`static`/`full`, `files`, `carried_from`); the generation is
  validated again, then `out/checkpoint/current`, a symbolic link to it, is
  switched in one rename (`current.tmp`, then `os.replace`). A generation
  is never modified; every reader goes through
  `session.current_checkpoint(out)`. A resumed attempt's `out/` and a
  first generation of its `out/checkpoint/` are seeded with the earlier
  attempt's current checkpoint, its `test_refs` qualified (`a1:T3`). At
  collection the controller copies to `collected/`: the chosen checkpoint's
  `notes.json`, `findings.json`, `e2e.json`, `checkpoint.json` and
  `required.jsonl`, plus `collected/a<n>/tests.jsonl`, `db-history.jsonl`
  and `env-setup.json` for the newest attempt and each attempt its
  references name, and `collected/env-status.json` and `collected/stop.json`.
- **C9 Stops, reasons and the verdict** (`columba/session.py`):
  `STOP_TEXTS` (`time_limit`, `budget`, `funds`, `runaway`,
  `interrupted`, `session_failed`, `stopped`; `stop_text(reason,
  minutes)`), the heading "Unfinished review", the new E2E reasons
  `env_failed`, `stack_failed`, `required_check_missing`,
  `required_check_unresolved` with their texts. The launcher writes
  `collected/stop.json` (`stop.schema.json`, `stop-sample.json`: `stop`,
  `wrap_up` `time`/`final_due`/null, `minutes`, the deadline); a run whose
  wrap-up was signalled is unfinished even when its files are complete. The verdict
  rule (7.6): "Changes requested" for a `must_fix` finding or a case that
  fails with `caused_by_pr: yes`; otherwise no verdict when coverage is
  incomplete, the review is unfinished, no database reached `ready`
  (`env_failed`), a required check is missing (`required_check_missing`)
  or blocked, interrupted or failed with `caused_by_pr: unknown`
  (`required_check_unresolved`), or the stack was missing or half synced
  (`render.Reason.E2E_NO_STACK`, milestone 2 V2); a failure with `caused_by_pr: no` counts
  only when the base comparison shows the same failure: for a test, the
  same method (module, class, method) in a completed invocation with
  profile `base` on the same database has the same outcome and the same
  normalized `failure` (`session.failure_id`: the exception class and the
  first message line with numbers, ids and addresses replaced, written by
  `odoo-env test` on every `fail` and `error` method record); for another
  kind, the same case (same id) carries a `base` run (`e2e.json`
  `cases[].base`) that failed at the same `failed_step` with the same
  `issue`; else it counts as `unknown`; otherwise "No blocking issues". The declared checks are
  `schemas.declared_checks(required.jsonl, collected notes.json)`, so a
  check declared in the last write is not lost. The controller's own
  required checks: for each changed Odoo module (the PR's, and with profile
  `pr` the companions'), a completed invocation with profile `pr` that ran
  at least one method of that module that passed (all skipped is
  `required_check_unresolved`, milestone 2 V3), with no `fail` or `error`
  among them
  (an upgrade alone, or tags that select another module's tests, do not
  count), or a browser case whose `modules` include it; when that
  module's methods failed, the check is met only by a case that cites the
  invocation with `caused_by_pr` set, and is `required_check_unresolved`
  without one.
- **C10 Labels, phases, contexts, final turn.** `session.PROGRESS_LABELS`
  (the step `reviewing <area>` shows the area when it is a triage area,
  else "reviewing an area"); `phases.LIVE_CONTAINER_PHASES` (`bring_up`,
  `catch_up`, `rehearsal`, `upgrade`, `odoo_start`, `test`,
  `browser_case`, `final_turn`; `case_id` a database, `T<n>` or `E<n>`;
  and `wait_tasks`, without `case_id`: the live session held open for the
  subagents and background tasks it left running, outcome `ok`, `timeout`,
  `skipped` or `failed`) and the controller's new `environment`; `contexts.LIVE_CONTEXTS` with
  `ch_donor_on_pl_site` and `pl_donor_on_ch_site`;
  `session.FINAL_TURN_MESSAGE` and `MAX_CORRECTIONS` (2). The session's
  end (`columba/runner/live.py`): the CLI runs with
  `CLAUDE_CODE_EMIT_SESSION_STATE_EVENTS=1` and a result is final only
  with the CLI `idle` and no task of its own running (the Stop hook's
  `background_tasks`, else the stream's task messages); the agent is told
  to wait (`wait_message`) at most `MAX_WAITS` (3) times, never once the
  wrap-up is due. If shells or monitors are still running, the message
  asks the agent to resume polling in bounded calls every 3 to 4 minutes
  until completion or wrap-up. Subagents and workflows may keep the
  session open until wrap-up. `SHELL_WAIT_SECONDS` (900) applies to time
  spent idle between turns while waiting for shells or monitors. A
  session that ends coherent before the wrap-up with declared required
  checks that `report.load` would not count as met gets `checks_message`,
  at most `MAX_CHECK_TURNS` (2) times; checks whose cases cite an earlier
  attempt are left to the controller. The progress steps `wait_tasks`
  and `required_checks` stay in `progress.jsonl` (no check label).
- **C11 The delta session (FR18).** Hard stop
  `review.delta_timeout_minutes` (60), target
  `review.delta_target_minutes` (30), a property derived from the full
  review's target in the same proportion, not a config key; the same final
  turn; estimate `review.delta_base_usd` (3.5) in place of
  `spend.estimate_base_usd`, plus the per-line price of the delta, capped
  at the full estimate (`triage.py`, 7.2); `/review/previous/` holds
  `session.PREVIOUS_FILES` (findings, notes, e2e report) of the previous
  published review (7.2; 7.6 archives `notes.json`, `e2e.json` and
  `stop.json` beside the archived `findings.json` at publication); after an
  unfinished review (the archive's `stop.json` names a stop) the triage's
  `previous` gets `"unfinished": true` and the full estimate (7.2),
  `carry_coverage()` carries only `reviewed` areas, and the session gets
  the full review's limits (7.5).
- **C12 Money: the final reserve.** Config: `review.final_turn_calls` 3,
  `final_turn_max_output_tokens` 8000, `final_turn_input_margin_tokens`
  40000 (raised from 20000 at 7.5's gate), `final_turn_minutes` 15,
  `target_minutes` 60, `timeout_minutes` 120, `spend.estimate_base_usd` 5
  (in `config/columba.yaml` and the dataclass default, milestone 2 L1),
  `review.max_output_tokens` 32000 (milestone 2 M2: the runner sets
  `CLAUDE_CODE_MAX_OUTPUT_TOKENS` to it for the ordinary session; the final
  turn keeps its own cap; `proxy.clamp_output` lowers a larger
  `max_tokens` in the forwarded body to it, or to the final turn's cap
  once `final_open`, and an enabled thinking budget below it). Migration 13 adds `final_due_at` and
  `final_open_at` to `proxy_tokens`; migration 15 adds `final_floor_tokens`
  (M1: the largest input of an ordinary call refused at the reserve, and
  of each later one refused while `final_due` is set that may pass it,
  counted or estimated; it only grows, and stays across a resume). The final bound: input tokens =
  the largest of the request the ledger recorded for the review
  (`input_tokens + cache_write_5m_tokens + cache_write_1h_tokens +
  cache_read_tokens` of one call), the floor and the calls being admitted
  or in flight, plus the margin; output = the cap; no priced tool. The reserve =
  `final_turn_calls` x `worst_case_usd` of one call at that bound. Before
  `final_open`, a call is admitted only if its worst case (M2: its input
  as count_tokens counted it, else its bytes, and its `max_tokens` as
  forwarded, at most `max_output_tokens`) fits the budget minus the reserve sized
  with its input (M3: when its count fails, a third of its bytes, at least
  the recorded bound; a failed count never refuses it by itself); one that does not is refused
  without latching and sets `final_due_at`, and so is every later ordinary
  call and every expired WAIT. The runner records the `final_turn` phase;
  the supervisor then sets `final_open_at` and writes `env/final-open`
  (`session.FINAL_OPEN`); the runner sends no final-turn call before that
  file exists, and skips the final turn if it does not appear within
  `session.FINAL_OPEN_WAIT_SECONDS` (120; the last checkpoint stands).
  After `final_open_at`, the proxy measures each call's input with a
  `/v1/messages/count_tokens` request (free) built only from the call's
  `session.COUNT_TOKENS_FIELDS` (`model`, `system`, `messages`, `tools`,
  `tool_choice`, `thinking`, `output_config`: the input fields of the
  installed anthropic SDK's `MessageCountTokensParams`, 2.10.0; never
  `max_tokens` or `stream`) and admits it, against the full
  budget, only within the bound (input at most the bound, `max_tokens` at
  most the cap, no web search), reserved at its counted input plus its
  `max_tokens` (refused without latching outside the bound; a call within
  it that does not fit latches).
- **C13 Bring-up timeouts and servers** (`e2e` config): clone of the
  anonymized template 10 minutes (controller), catch-up 15, upgrade 10,
  install from nothing 15 (the fixtures' modules included), fixture script
  3, server start 3; `http_ports` 8070, 8071, 8069 (`anon`, `scratch`,
  then the spare, the only one `odoo-env test` runs on; story 8.4), `max_servers` 2, `memory` 9g;
  `review.max_companions` 4.
- **C14 A fresh review of an unfinished head** (Decisions Log
  2026-12-03, built by 7.6 D11). Migration 14: `jobs.reruns` and
  `jobs.rerun_comment_id`; `posts` keyed by `(repo, pr, head_sha, kind,
  rerun)`, existing posts carried with `rerun` 0; `State.get_post`,
  `save_post` and `discard_pending_post` take `rerun=` (default 0, today's
  behaviour). `/columba go <sha>` by an approver on a head published
  unfinished reopens its job once per command for a full review, never a
  delta (even when the unfinished one was); its review posts with the new
  `rerun`. Whether a head was published unfinished is the job's
  `published_unfinished` flag (migration 16, milestone 2 V4), never its
  reason's text. For `rerun` n of 1 or more, the remote markers and ids carry
  it (review marker `<!-- columba:head=<sha> rerun=<n> -->`, started marker
  likewise, check `external_id` `<repo>#<pr>@<sha>~r<n>`; rerun 0 keeps
  today's), and reconciliation and recovery match the exact marker or id
  of the job's current rerun, so a rerun never adopts the unfinished
  review's GitHub post. Only a command posted after the unfinished review
  was published counts, and its comment id is consumed atomically with the
  requeue (one `UPDATE jobs ... WHERE state = 'done' AND
  published_unfinished = 1 AND
  (rerun_comment_id IS NULL OR rerun_comment_id < :comment_id)`, the new
  id stored); the head's original spending approval and any older command
  never count. When an eligible head has no local job, the controller
  scans the App's reviews of that commit. It records the highest finished
  rerun and its post ID together, or queues a full review with the next
  rerun number if the head has only unfinished reviews. Sample publication
  uses ` sample` in the comment and review markers, `~sample` in the check
  `external_id`, and the local `samples/` directory. Regular publication
  and adoption match the regular markers and check IDs.
- **C15 Opening balance for monthly spend.** Migration 17 stores one
  opening balance per UTC month in `month_openings`. `columba spend opening
  --month YYYY-MM --usd AMOUNT [--note TEXT]` replaces that month's balance.
  The ledger counts it toward admission and alerts alongside the month's
  booked call costs. `spend`, `money` and the `stats` summary show it.

Acceptance (in this order, on `anon` and `scratch` only; replays write
`review.md` locally, the live run is the only GitHub write): replay #442
(CompassionCH/compassion-accounting#298 at its matching commit, both deploy
orders on a clean `scratch`, the PR-first order failing in the hook the PR
overrides: a must fix reproduced by `deploy_order`, "Changes requested");
replay #419 (on `scratch` by default, the PR's upgrade held until the
static checkpoint, the jsonb cast in the static findings from reading, the
pass on `scratch` not called correct, the column's state on `anon`
reported, a cross-company case, a count on `anon`); replay #443
(CompassionCH/tools#31 read and its script run on `scratch`, consent links,
a forced post, an edited footer from base to PR, the destination documents
against the requirement, a later condition reported as a deployment
condition); three "nothing is lost" runs (stop `budget` without a latch,
stop `time_limit`, the container killed after the static checkpoint:
`session_failed`); a live run on compassion-website#456 and a delta review
on its next push, the estimate recalibrated.

## E8: what the first live week taught

Columba went live on the pilot on 2026-12-09. The first week's reviews found
real problems, but reviews started while people were still pushing, some
were thrown away, most ran without the production copy because the stack
had not been refreshed, and two gave no verdict because of Columba's own
environment. E8 fixes the causes (Decisions Log 2026-12-16).

| Story | Builder | Status | Depends on |
|---|---|---|---|
| [8.1 Review against the base branch as it is now](8.1-live-base.md) | Opus 5.5 high | Done 2026-12-16 (d878b60) | — |
| [8.2 Start when the work has settled, finish what was started](8.2-when-to-start.md) | Opus 5.5 high | Done 2026-12-16 (d878b60) | 8.1 |
| [8.3 Hold a name or an address from the copy](8.3-names-guard.md) | Opus 5.5 high | Done 2026-12-16 (4896d73) | — |
| [8.4 A test database the modules' own tests can pass on](8.4-test-database.md) | Opus 5.5 medium | Done 2026-12-16 (becb5b5) | — |
| [8.5 A fresh stack, and an alert when the environment fails](8.5-fresh-stack-alerts.md) | Opus 5.5 medium | Done 2026-12-16 (d073695) | — |
| [8.6 A verdict our own environment does not block](8.6-verdict-and-layout.md) | Opus 5.5 high | Done 2026-12-16 (f4ed768) | — |
| [8.7 The description, the answers and the previous review](8.7-reviewer-inputs.md) | Opus 5.5 high, fixes by Sol 6.2 | Done 2026-12-16 (038bba8) | 8.2, 8.6 |
| [8.8 Prompts that waste less time](8.8-prompt-economy.md) | pi (local Qwen) | Done 2026-12-16 (3b59adb) | — |

Every story is reviewed by Astra before it merges. Each story adds its own
configuration keys with their defaults and its own migration; the conductor
numbers migrations at the merge. No story changes which PRs are reviewed.

## E9: finish v1

Agreed 2026-12-17 (PRD, Epic list and Decisions Log). Three small stories,
built in parallel, then 9.4, asked for the same day. Each is reviewed before it
merges.

| Story | Builder | Status | Depends on |
|---|---|---|---|
| [9.1 Review the drafts that are on stage](9.1-drafts-on-stage.md) | Opus 5.5 high | Done 2026-12-17 (a51ce3b) | — |
| [9.2 The team's rules plugins](9.2-rules-plugins.md) | Opus 5.5 medium | Done 2026-12-17 (fa6224c) | — |
| [9.3 An outside check that Columba still polls](9.3-outside-check.md) | Opus 5.5 medium | Done 2026-12-17 (d36384d) | — |
| [9.4 The check says where a review is](9.4-step-list.md) | Opus 5.5 high | Done 2026-12-17 (33f1071) | — |
