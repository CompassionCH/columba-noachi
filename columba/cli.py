"""Command line: `columba run`, `columba poll`, `columba review-local` and tools."""

from __future__ import annotations

import argparse
import dataclasses
import logging
import sys
import time

import anthropic
import httpx

from columba import config as config_mod
from columba.config import Config
from columba.controller.eligibility import (
    RosterUnreadable,
    branch_tip,
    read_roster,
)
from columba.controller.github import (
    GitHubApp,
    GitHubError,
    Role,
    SecretFileError,
    new_http_client,
    read_secret,
)
from columba.controller.poller import PushHistoryUnreadable, Verdict, poll_once
from columba.controller.state import State

log = logging.getLogger("columba")

SECRET_FILES = ("github-app.pem", "anthropic.key", "context7.key")


def _print_verdicts(verdicts: list[Verdict]) -> None:
    if not verdicts:
        print("No open PRs on the watched repos.")
        return
    for v in verdicts:
        h = v.head
        where = f"{h.repo}#{h.number} {h.head_sha[:7]} by {h.author}"
        if v.refusal:
            print(f"  skip      {where}: {v.refusal}")
        else:
            print(f"  {'NEW' if v.new else 'seen':9} {where}: {h.title}")
            if v.proof and v.proof.ok:
                print(f"            E2E allowed, {v.proof.reason}")
            elif v.proof:
                print(f"            code review only: {v.proof.reason}")


def cmd_poll(cfg: Config, once: bool) -> int:
    http = new_http_client()
    app = GitHubApp.from_config(cfg, http)
    reader = app.client(Role.READER)
    state = State(cfg.db_path)
    print(f"Mode: {cfg.mode}. Nothing is written to GitHub in dry-run.")
    while True:
        try:
            verdicts = poll_once(cfg, reader, state)
            _print_verdicts(verdicts)
        except RosterUnreadable as e:
            # FR2: membership unreadable -> do nothing. The alert comes with FR38.
            log.error("%s; doing nothing this poll", e)
            if once:
                return 2
        except (GitHubError, OSError, PushHistoryUnreadable) as e:
            log.error("poll failed: %s", e)
            if once:
                return 1
        if once:
            return 0
        time.sleep(cfg.poll_interval_seconds)


def _check_anthropic(cfg: Config) -> tuple[bool, str]:
    """Call the free models list with the key; report its workspace, not the key."""
    try:
        key = read_secret(cfg.secrets_dir / "anthropic.key").strip()
    except SecretFileError as e:
        return False, str(e)
    client = anthropic.Anthropic(api_key=key, max_retries=1)
    try:
        raw = client.models.with_raw_response.list(limit=1)
    except anthropic.AuthenticationError:
        return False, "key rejected: expired, deleted or not copied whole"
    except anthropic.PermissionDeniedError:
        return False, "key valid but not allowed to use the API"
    except anthropic.APIConnectionError:
        return False, "cannot reach the Anthropic API"
    except anthropic.APIStatusError as e:
        return False, f"Anthropic API answered {e.status_code}"
    workspace = raw.headers.get("anthropic-workspace-id", "unknown")
    return True, f"key works, runs in workspace {workspace}"


def _check_postgres(cfg: Config) -> list[tuple[bool, str]]:
    """The server, its password file and the template in use (story 2.1)."""
    from columba.controller.names import names_problem
    from columba.controller.pg import Postgres, template_status

    lines = []
    try:
        read_secret(cfg.postgres_password_path)
        lines.append((True, f"{cfg.postgres_password_path.name} present"))
    except SecretFileError as e:
        lines.append((False, str(e)))
    pg = Postgres(cfg)
    if not pg.reachable():
        return [*lines, (False, f"{cfg.e2e.postgres_container} not reachable")]
    lines.append((True, f"{cfg.e2e.postgres_container} reachable"))
    status = template_status(State(cfg.db_path), cfg, pg=pg)
    name = cfg.e2e.template
    if status.dataset is None:
        text = f"template {name}: none approved"
    else:
        text = f"template {name}: {status.dataset}, {status.age_days:.1f} days old"
    if status.reason:
        text += f" ({status.reason})"
    # Without E2E no review clones a template: a missing one is no problem.
    lines.append((status.usable or not cfg.e2e.enabled, text))
    if status.usable and status.identity is not None:
        # story 8.3: without it every review given this copy is held
        problem = names_problem(cfg, status.identity)
        text = "names index of the template"
        if problem:
            text += f": {problem} (run `columba template names`)"
        lines.append((problem is None, text))
    return lines


def _check_read_repos(cfg: Config, installed: set[str]) -> tuple[bool, str]:
    """Story 7.3 D5: every repo in review.read_repos is one the App is
    installed on, so companion PRs there can be found and fetched."""
    missing = [r for r in cfg.review.read_repos if r not in installed]
    if missing:
        return False, "read_repos the App is not installed on: " + ", ".join(missing)
    return True, f"all {len(cfg.review.read_repos)} read_repos are covered"


def cmd_check_setup(cfg: Config) -> int:
    """Check the one-time setup without printing any secret."""
    problems = 0

    def report(ok: bool, text: str) -> None:
        nonlocal problems
        problems += not ok
        print(f"  {'ok  ' if ok else 'FAIL'} {text}")

    print(f"Secrets in {cfg.secrets_dir}:")
    for name in SECRET_FILES:
        try:
            read_secret(cfg.secrets_dir / name)
            report(True, f"{name} present, readable by you only")
        except SecretFileError as e:
            report(False, str(e))

    print("Anthropic:")
    report(*_check_anthropic(cfg))

    print("Columba's PostgreSQL (end-to-end tests):")
    for ok, text in _check_postgres(cfg):
        report(ok, text)

    http = new_http_client()
    try:
        app = GitHubApp.from_config(cfg, http)
        info = app.app_info()
        report(True, f"GitHub App {info['name']!r} (ID {info['id']}) authenticates")
        installation = app.installation_id()
        report(True, f"installed on {cfg.github.org} (installation {installation})")
    except (SecretFileError, GitHubError) as e:
        report(False, f"GitHub App: {e}")
        return 1

    print("Repos the App can see:")
    inventory = app.client(Role.INVENTORY)
    seen = sorted(
        (r["name"], r["private"])
        for r in inventory.paginate("/installation/repositories", key="repositories")
    )
    for name, private in seen:
        print(f"    {name}{' (private)' if private else ''}")
    names = {name for name, _ in seen}
    for repo in cfg.repos:
        report(repo.name in names, f"watched repo {repo.name} is covered")
    alerts = cfg.github.alerts_repo
    report(alerts in names, f"alerts repo {alerts} is covered")
    report(*_check_read_repos(cfg, names))

    print("Scoped tokens:")
    for role in Role:
        try:
            app.token(role)
            report(True, f"{role} token minted")
        except GitHubError as e:
            report(False, f"{role} token: {e}")

    print("Roster:")
    try:
        roster = read_roster(
            app.client(Role.READER), cfg.github.org, cfg.github.roster_team
        )
        report(
            True,
            f"team {cfg.github.roster_team} readable, {len(roster)} members: "
            + ", ".join(sorted(roster)),
        )
    except (RosterUnreadable, GitHubError) as e:
        report(False, str(e))

    print("All good." if not problems else f"{problems} problem(s).")
    return 0 if not problems else 1


def cmd_proxy(cfg: Config) -> int:
    """Serve the metering proxy (story 1.4a) until interrupted."""
    from columba.controller import proxy

    try:
        proxy.serve(cfg)
    except (SecretFileError, ValueError, proxy.ProxyLockError) as e:
        log.error("proxy not started: %s", e)
        return 1
    return 0


def cmd_spend(cfg: Config) -> int:
    """Model spend of the current UTC month: settled and incomplete apart."""
    from contextlib import closing

    from columba.controller.ledger import Ledger

    state = State(cfg.db_path)
    with closing(state.db):
        totals = Ledger(state).month_totals()
    print(f"Model spend in {totals.month} (UTC), USD; incomplete = cut or unread")
    print(f"  Opening balance: {totals.opening_usd:.6f}")
    print(f"  Total booked:    {totals.booked_usd:.6f}")
    if not totals.reviews:
        print("  no calls")
        return 0
    print(f"  {'review':<40} {'calls':>5} {'settled':>10} {'incomplete':>10}")
    for r in totals.reviews:
        print(
            f"  {r.review_id:<40} {r.calls:>5}"
            f" {r.settled_usd:>10.4f} {r.incomplete_usd:>10.4f}"
        )
    calls = sum(r.calls for r in totals.reviews)
    print(
        f"  {'total':<40} {calls:>5}"
        f" {totals.settled_usd:>10.4f} {totals.incomplete_usd:>10.4f}"
    )
    return 0


def cmd_spend_opening(cfg: Config, month: str, amount: str, note: str | None) -> int:
    from contextlib import closing

    from columba.controller.ledger import Ledger

    state = State(cfg.db_path)
    with closing(state.db):
        try:
            stored = Ledger(state).set_month_opening(month, amount, note)
        except ValueError as error:
            print(error, file=sys.stderr)
            return 2
    print(f"Opening balance for {month} (UTC) set to {stored:.6f} USD.")
    return 0


def cmd_money(cfg: Config) -> int:
    """The month's money position, the 75% alert and what each unfinished job
    would get now (story 1.5). Reads only: no state change, no GitHub read."""
    import sqlite3
    from contextlib import closing
    from datetime import UTC, datetime

    from columba.controller.money import describe
    from columba.controller.state import MIGRATIONS

    if cfg.db_path.is_file():
        uri = cfg.db_path.resolve().as_uri() + "?mode=ro"
        conn = sqlite3.connect(uri, uri=True)
    else:
        conn = State(":memory:").db  # nothing recorded yet
    with closing(conn):
        conn.row_factory = sqlite3.Row
        if conn.execute("PRAGMA user_version").fetchone()[0] < len(MIGRATIONS):
            print("The state database is older than this Columba: run it once first.")
            return 1
        for line in describe(conn, cfg, datetime.now(UTC)):
            print(line)
    return 0


def cmd_publish_test(cfg: Config, args: argparse.Namespace) -> int:
    import json
    from dataclasses import replace
    from importlib.resources import files
    from pathlib import Path

    import httpx

    from columba.controller.eligibility import PullHead, refusal
    from columba.controller.publisher import Outcome, Publisher, valid_findings
    from columba.controller.render import Reason, Status, verdict, verdict_reason

    if not cfg.repos or args.pr < 1:
        print("A watched repository and a positive PR number are required.")
        return 2
    repo = cfg.repos[0]
    sample = args.findings == "sample"
    try:
        with new_http_client() as http:
            app = GitHubApp.from_config(cfg, http)
            reader = app.client(Role.READER)
            path = f"/repos/{cfg.github.org}/{repo.name}/pulls/{args.pr}"
            head = PullHead.from_api(repo.name, reader.get(path))
            try:
                roster = read_roster(reader, cfg.github.org, cfg.github.roster_team)
            except httpx.HTTPError:
                print("Cannot read the roster (GitHub connection failed).")
                return 2
            except RosterUnreadable as error:
                cause = error.__cause__
                if isinstance(cause, GitHubError):
                    print(f"Cannot read the roster (GitHub HTTP {cause.status}).")
                else:
                    print("Roster is empty.")
                return 2
            reason = (
                refusal(head, repo, roster, cfg.github.bot_allowlist)
                if head.state == "open"
                else "PR is closed"
            )
            if reason:
                print(reason)
                return 2

            if sample:
                findings_path = files("columba.schemas").joinpath(
                    "findings-sample.json"
                )
            else:
                cfg = replace(cfg, mode="dry-run")
                findings_path = Path(args.findings)
            try:
                data = json.loads(findings_path.read_text(encoding="utf-8"))
            except OSError:
                print("The findings file could not be read.")
                return 1
            except ValueError:
                data = None
            if sample and isinstance(data, dict):
                data["head_sha"] = head.head_sha

            state = State(
                cfg.state_dir / "samples" / cfg.db_path.name if sample else cfg.db_path
            )
            publisher = Publisher(
                cfg, app, state, allow_inline=not sample, sample=sample
            )
            try:
                if not valid_findings(head, data):
                    if (
                        not sample
                        and publisher.review_status(head, resume=False) is None
                    ):
                        publisher.start(head, 1)
                        publisher.finalize(
                            head, None, Reason.INVALID_RESULT, status=Status.FAILED
                        )
                    print("invalid")
                    return 1

                outcome = publisher.review_status(head) or publisher.start(head, 1)
                if outcome is None:
                    outcome = publisher.set_status(head, Status.RUNNING)
                if outcome is None:
                    for step in args.steps.split(","):
                        publisher.progress(head, step, secrets=(), diff_text="")
                    outcome = publisher.publish_review(head, data, secrets=())
                match outcome:
                    case Outcome.PUBLISHED:
                        result = verdict(data, ())
                        reason = verdict_reason(()) if result is None else None
                        outcome = (
                            publisher.finalize(
                                head,
                                result,
                                reason,
                                status=Status.DONE,
                                review_url=publisher.review_url(head),
                            )
                            or outcome
                        )
                    case Outcome.SUPERSEDED | Outcome.CLOSED:
                        reason = (
                            Reason.SUPERSEDED
                            if outcome == Outcome.SUPERSEDED
                            else Reason.PR_CLOSED
                        )
                        outcome = publisher.finalize(head, None, reason) or outcome
                    case Outcome.INVALID:
                        publisher.finalize(
                            head, None, Reason.INVALID_RESULT, status=Status.FAILED
                        )
            finally:
                publisher.cancel_progress(head)
                state.db.close()
    except GitHubError as error:
        log.error("Publication test failed (GitHub HTTP %d)", error.status)
        return 1
    except httpx.HTTPError:
        log.error("Publication test could not reach GitHub")
        return 1
    except (OSError, SecretFileError):
        log.error("Publication test could not access a local file")
        return 1

    print(outcome.value.replace("_", " "))
    return {Outcome.INVALID: 1, Outcome.PENDING: 3}.get(outcome, 0)


def cmd_review_local(
    cfg: Config,
    number: int,
    model: str | None,
    *,
    app=None,
    tokens=None,
    launch_fn=None,
    context7_key: str | None = None,
    staging_fn=None,
    sha: str | None = None,
    base_sha: str | None = None,
) -> int:
    """Review one PR of the first watched repo in a local container (story 1.4b).

    Posts nothing on GitHub. Refused, unreadable or unproven: exit 2 and no
    review credential issued. Otherwise 0 ok, 3 invalid findings, 4 error.
    With `sha`, a replay of that commit of the PR (story 6.1), on top of
    `base_sha` when given; its review is written to a directory.
    """
    from columba.controller import money, staging
    from columba.controller.queue import Scheduler

    app = app or GitHubApp.from_config(cfg, new_http_client())
    reader = app.client(Role.READER)
    run: dict = {}

    # Every paid entry point is bounded (story 1.5): the head joins the queue
    # (the same supersession), and the scheduler claims it by its own rules
    # (gate, approval, room, slot, stop) and runs it here, in the foreground.
    scheduler = Scheduler(
        cfg.db_path,
        cfg,
        approval=lambda queued: money.approval_is_current(reader, cfg, queued),
        month_position=money.month_position,
        decide=money.decide,
        start=lambda claim, should_stop: run["start"](claim, should_stop),
        record_approval=money.record_approval,
    )
    try:
        try:
            # the lease first, before anything writes (story 1.6)
            scheduler.acquire()
        except BlockingIOError:
            print("Not reviewed: the scheduler is in use (the controller runs)")
            return 2
        # Story 5.2: the staging proxy and its window live in this process.
        served = staging_fn(cfg) if staging_fn is not None else staging.start(cfg)
        try:
            return _review_local(
                cfg,
                number,
                model,
                app=app,
                reader=reader,
                scheduler=scheduler,
                run=run,
                tokens=tokens,
                launch_fn=launch_fn,
                context7_key=context7_key,
                staging=served,
                sha=sha,
                base_sha=base_sha,
            )
        finally:
            if served is not None:
                served.stop()
    finally:
        scheduler.close()


def _review_local(
    cfg: Config,
    number: int,
    model: str | None,
    *,
    app,
    reader,
    scheduler,
    run: dict,
    tokens,
    launch_fn,
    context7_key: str | None,
    staging=None,
    sha: str | None = None,
    base_sha: str | None = None,
) -> int:
    from decimal import Decimal

    from columba.controller import inputs, launcher
    from columba.controller import replay as replays
    from columba.controller.jobs import REPLAY, JobState, load_job
    from columba.controller.ledger import TokenStore
    from columba.controller.queue import ClaimTokens, Queue

    def not_reviewed(reason: str) -> int:
        print(f"Not reviewed: {reason}")
        return 2

    if sha is None:
        found = _review_local_head(cfg, number, reader, not_reviewed)
        if isinstance(found, int):
            return found
        head, triage, proof = found
    else:
        # story 6.1 D2: no push proof and no live_prs check
        repo = cfg.repos[0]
        try:
            roster = read_roster(reader, cfg.github.org, cfg.github.roster_team)
            target = replays.target(
                reader, cfg, repo, number, sha, base_sha=base_sha, roster=roster
            )
        except (RosterUnreadable, replays.Refused) as e:
            return not_reviewed(str(e))
        except GitHubError as e:
            print(f"Cannot read the PR: {e}")
            return 1
        head, triage = target.head, target.triage
    replay = sha is not None
    diff = target.diff if replay else None

    state = State(cfg.db_path)
    if context7_key is None:
        try:
            context7_key = read_secret(cfg.secrets_dir / "context7.key").strip()
        except SecretFileError as e:
            print(f"Context7 left out: {e}")
            context7_key = ""

    try:
        # story 7.5: the companion PRs, found with the reader's client
        search = launcher.companion_search(reader, cfg, head)
        # story 8.1 D1: a live head is reviewed on its base branch's tip
        review_base = None if replay else branch_tip(reader, cfg, head.repo, head.base)
    except (GitHubError, RosterUnreadable, httpx.HTTPError) as e:
        print(f"Cannot read the PR: {e}")
        return 1

    def show(step: str) -> None:
        # Only a fixed label: the agent's words may quote the PR or a secret.
        label = launcher.progress_label(step, areas=areas)
        if label:
            print(f"  ... {label}")

    job = Queue(state).enqueue(head, triage, mode=REPLAY if replay else None)
    areas = tuple(
        a["name"]
        for a in (job.triage or {}).get("areas") or ()
        if isinstance(a, dict) and isinstance(a.get("name"), str)
    )
    if replay and job.mode != REPLAY:
        # story 6.1: a replay never touches the controller's jobs
        return not_reviewed("this commit has a review job of its own; not replayed")
    what = "replay" if replay else "dry run"

    def start(claim, should_stop):
        worker = State(cfg.db_path)
        try:
            reviewed = head
            if review_base is not None:
                reviewed = dataclasses.replace(head, base_sha=review_base)
                Queue(worker).record_launch(claim, reviewed, proof)
            # the claim's issuance joins the worker's own transaction
            issuer = tokens if tokens is not None else TokenStore(worker)
            print(f"Reviewing {head.repo}#{number} at {head.head_sha[:7]} ({what}).")
            return (launch_fn or launcher.launch)(
                reviewed,
                cfg,
                app=app,
                tokens=ClaimTokens(worker, claim, issuer),
                reader_token=app.token(Role.READER),
                context7_key=context7_key,
                on_progress=show,
                model=model,
                review_id=claim.review_id,
                triage=claim.triage,
                budget_usd=Decimal(str(claim.budget_usd)),
                should_stop=should_stop,
                state=worker,
                staging=staging,
                companion_search=search,
                inputs=inputs.Inputs(inputs.description(search.body)),
                **({"replay": True} if replay else {}),
            )
        finally:
            worker.db.close()

    run["start"] = start
    try:
        # holding the scheduler's lease: any running claim has no live
        # owner, so it is recovered first, as the controller would
        scheduler.recover()
        ran = scheduler.run_one(job.id)
    except BlockingIOError:
        return not_reviewed("the scheduler is in use (the controller runs)")
    except launcher.PRMoved as e:
        return not_reviewed(str(e))
    except launcher.LaunchError as e:
        print(f"Cannot launch: {e}")
        return 1
    if ran.claim is None:
        if ran.state in (JobState.DONE, JobState.FAILED):
            return not_reviewed(f"this head is already {ran.state}")
        return not_reviewed(ran.reason or str(ran.state))
    result = ran.result
    assert result is not None
    print(f"Outcome: {result.outcome}" + (f" ({result.error})" if result.error else ""))
    if result.cleanup:
        print(f"Cleanup unresolved: {', '.join(result.cleanup)}")
    if result.frozen is not None:
        print(f"Frozen files: {result.frozen.dir}")
    print(f"Session: {result.session_dir}")
    ended = load_job(state, job.id)
    if ended is not None and ended.state == JobState.RUNNING:
        print("Its budget stays reserved until recovery confirms the cleanup.")
        return 4
    if replay and (result.outcome == "ok" or _live(result)):
        return _write_replay(cfg, state, ran.claim, head, result, diff)
    return {"ok": 0, "invalid_findings": 3}.get(result.outcome, 4)


def _live(result) -> bool:
    """Story 7.6 D10: a live result is replayed whatever stopped it."""
    from columba.controller import report

    frozen = result.frozen.dir if result.frozen is not None else None
    return report.collected_dir(frozen, result.session_dir) is not None


def _write_replay(cfg: Config, state: State, claim, head, result, diff) -> int:
    """Story 6.1 D5: the review as it would have been posted, in a
    directory; 3 when its findings do not pass the publication checks."""
    from columba.controller import replay as replays
    from columba.controller.loop import replay_review

    replayed = replay_review(cfg, state, claim, head, result, diff)
    if replayed is None:
        print("Findings invalid: no review written")
        return 3
    from columba.controller import report

    frozen = result.frozen.dir if result.frozen is not None else None
    source = report.collected_dir(frozen, result.session_dir) or frozen
    assert source is not None
    from columba.controller.launcher import stack_as_of, stack_odoo_pinned

    out = replays.directory(cfg, head)
    replays.write(
        out,
        source,
        body=None if replayed.payload is None else replayed.payload["body"],
        findings=replayed.findings,
        decision=replayed.decision.to_json(),
        stack_as_of=stack_as_of(result.session_dir.parent),
        odoo_pinned=stack_odoo_pinned(result.session_dir.parent),
    )
    if replayed.held:
        print(f"Held by the publication guard, no review body: {out}")
    else:
        print(f"Replay written: {out}")
    return 0


def _review_local_head(cfg: Config, number: int, reader, not_reviewed):
    """The PR's head, eligible and proven, with its triage; or the exit code."""
    from columba.controller.eligibility import PullHead, recheck, refusal
    from columba.controller.triage import TriageIncomplete, fetch_triage

    repo = cfg.repos[0]
    path = f"/repos/{cfg.github.org}/{repo.name}/pulls/{number}"
    try:
        head = PullHead.from_api(repo.name, reader.get(path))
        roster = read_roster(reader, cfg.github.org, cfg.github.roster_team)
    except RosterUnreadable as e:
        return not_reviewed(str(e))
    except GitHubError as e:
        print(f"Cannot read the PR: {e}")
        return 1

    if head.state != "open":
        return not_reviewed(head.state)
    reason = refusal(head, repo, roster, cfg.github.bot_allowlist)
    if reason:
        return not_reviewed(reason)

    # Right before launch, read the PR again and judge that copy only: the
    # same head, still eligible, and its branch's code may run (FR3). E1 has
    # no review path that cannot execute PR code, so a failed proof stops.
    fresh = recheck(reader, cfg, repo, number, head_sha=head.head_sha, roster=roster)
    match fresh.kind:
        case "unreadable":
            print(f"Cannot read the PR: {fresh.problem}")
            return 1
        case "moved":
            return not_reviewed("the PR head moved; run it again")
        case "no_proof":
            return not_reviewed(f"no push proof: {fresh.problem}")
        case "closed" | "refused":
            return not_reviewed(fresh.problem or fresh.kind)
    assert fresh.head is not None
    head = fresh.head
    try:
        found: object = fetch_triage(reader, cfg, head)
    except TriageIncomplete as e:
        if e.retryable:  # nothing to remember of it (story 8.2 D10)
            print(f"Cannot read the PR: {e}")
            return 1
        found = e
    assert fresh.proof is not None
    return head, found, fresh.proof


def cmd_run(cfg: Config, once: bool, *, controller=None) -> int:
    """`columba run`: the controller (story 1.6). The first SIGINT/SIGTERM
    stops polling and claiming and lets the running reviews finish and
    publish; a second one exits at once (the next start recovers)."""
    import os
    import signal

    from columba.controller.loop import Controller

    if controller is None:
        try:
            app = GitHubApp.from_config(cfg, new_http_client())
        except SecretFileError as e:
            log.error("not started: %s", e)
            return 1
        try:
            context7_key = read_secret(cfg.secrets_dir / "context7.key").strip()
        except SecretFileError as e:
            log.warning("Context7 left out: %s", e)
            context7_key = ""
        controller = Controller(cfg, app, context7_key=context7_key)

    def on_signal(signum: int, frame: object) -> None:
        if controller.stopping.is_set():
            log.warning("second signal: exiting now; the next start recovers")
            os._exit(1)
        log.info("stopping: no new polls or reviews; running reviews finish first")
        controller.request_stop()

    previous = {
        sig: signal.signal(sig, on_signal) for sig in (signal.SIGINT, signal.SIGTERM)
    }
    try:
        return controller.run(once=once)
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)


def cmd_queue(cfg: Config) -> int:
    from contextlib import closing
    from datetime import UTC, datetime

    from columba.controller.jobs import UNFINISHED_STATES, JobState, load_jobs
    from columba.controller.queue import Queue

    state = State(cfg.db_path)
    with closing(state.db), state.db:
        state.db.execute("BEGIN")
        jobs = load_jobs(state, UNFINISHED_STATES)
        positions = Queue(state).positions()
    now = datetime.now(UTC)
    print("STATE PR HEAD ESTIMATE BUDGET POSITION/REASON")
    for job in jobs:
        pr = f"{cfg.github.org}/{job.repo}#{job.pr}"
        budget = "-" if job.budget_usd is None else f"${job.budget_usd:.2f}"
        detail = positions.get(job.id) or job.reason or job.stop_reason or "-"
        if job.state == JobState.QUEUED and job.settling(now):
            detail = f"not before {job.runnable_at}"
        print(
            f"{job.state} {pr} {job.head_sha[:7]} ${job.estimate_usd:.2f} "
            f"{budget} {detail}"
        )
    return 0


def cmd_stats(cfg: Config, review: str | None, last: int) -> int:
    """Where reviews spend time and money, per phase (story 2.6). Reads only."""
    import sqlite3
    from contextlib import closing
    from datetime import UTC, datetime

    from columba.controller import stats
    from columba.controller.ledger import month_opening

    if not cfg.db_path.is_file():
        print("No phases recorded yet.")
        return 0
    uri = cfg.db_path.resolve().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True)) as conn:
        try:
            if review is not None:
                lines = stats.review_report(conn, review)
            else:
                lines = stats.summary(conn, last)
                month = datetime.now(UTC).date().isoformat()[:7]
                opening = month_opening(conn, month)
                lines.append(f"Opening balance for {month} (UTC): {opening:.6f} USD")
        except sqlite3.OperationalError:
            print("The state database is older than this Columba: run it once first.")
            return 1
    for line in lines:
        print(line)
    return 0


def cmd_image_build(cfg: Config) -> int:
    from columba.controller.image import ImageBuildError, build_image

    try:
        build_image(cfg)
    except ImageBuildError as error:
        log.error("%s", error)
        return 1
    print(f"Built {cfg.review.image}")
    return 0


def cmd_template(cfg: Config, args: argparse.Namespace) -> int:
    """Import, promote or show the E2E template (story 2.1)."""
    import json
    from pathlib import Path

    from columba.controller.names import NamesError, names_problem
    from columba.controller.pg import PgError, current_template, template_status
    from columba.controller.template import (
        TemplateError,
        import_dump,
        index_names,
        promote_fixture,
    )

    state = State(cfg.db_path)
    if args.action == "status":
        status = template_status(state, cfg)
        row = current_template(state, cfg.e2e.template)
        print(f"Template {cfg.e2e.template}:")
        if row is None:
            print("  none approved")
            return 1
        print(f"  dataset   {row['dataset']}")
        print(f"  source    {row['source']} (made {row['created_at']})")
        print(f"  approved  {row['approved_at']}")
        print(f"  age       {status.age_days:.1f} days")
        print(f"  usable    {'yes' if status.usable else status.reason}")
        if status.identity is not None:
            print(f"  names     {names_problem(cfg, status.identity) or 'indexed'}")
        print(
            "  report    "
            + json.dumps(json.loads(row["check_json"]), indent=2).replace(
                "\n", "\n            "
            )
        )
        return 0 if status.usable else 1
    if args.action == "names":
        try:
            counts = index_names(cfg, state)
        except (TemplateError, NamesError, PgError) as e:
            log.error("%s", e)
            return 1
        print(f"Indexed {counts['name']} names and {counts['address']} addresses.")
        return 0
    try:
        if args.action == "import":
            name = args.name or cfg.e2e.template
            pins = {}
            if args.revisions:
                try:
                    pins["revisions"] = json.loads(
                        Path(args.revisions).read_text("utf-8")
                    )
                except (OSError, ValueError):
                    raise TemplateError(
                        "--revisions is not a readable JSON file"
                    ) from None
            outcome = import_dump(cfg, state, Path(args.dump), name=name, **pins)
        else:
            name = args.as_name
            outcome = promote_fixture(cfg, state, args.db, name=name)
    except (TemplateError, PgError) as e:
        log.error("%s", e)
        return 1
    print(json.dumps(outcome.report, indent=2, sort_keys=True))
    if outcome.approved:
        print(f"Approved and promoted as {name}.")
        return 0
    print("Refused; the current template stays in use.")
    return 1


def cmd_stack_sync(cfg: Config) -> int:
    """Bring the Odoo stack the E2E tests run on up to date (stories 2.2,
    8.5), then the team's rules plugins (9.2). Refused while a review or
    `odoo-run` uses them."""
    from columba.controller import plugins, stack

    started = time.monotonic()
    try:
        app = GitHubApp.from_config(cfg, new_http_client())
        stack.sync(cfg, app, on_step=lambda step: print(f"  ... {step}"))
        trees = len(stack.revisions(cfg))
    except (SecretFileError, GitHubError, stack.StackError, OSError) as e:
        log.error("stack sync failed: %s", e)
        return 1
    print(
        f"Stack in {cfg.e2e.stack_dir}: {trees} trees and submodules, "
        f"{time.monotonic() - started:.0f}s"
    )
    if cfg.review.plugins:
        try:
            commit = plugins.sync(cfg)
        except (stack.StackError, OSError) as e:
            log.error("rules plugins sync failed: %s", e)
            return 1
        print(f"Rules plugins: {', '.join(cfg.review.plugins)} at {commit[:7]}")
    return 0


def cmd_odoo_run(cfg: Config, args: argparse.Namespace) -> int:
    from columba.controller import odoo_run, stack

    try:
        with stack.using(cfg):
            return odoo_run.run(cfg, odoo_run.Request.from_args(args))
    except odoo_run.OdooRunError as e:
        log.error("%s", e)
        return 2


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="columba")
    parser.add_argument("--config", default="config/columba.yaml")
    sub = parser.add_subparsers(dest="command", required=True)
    poll = sub.add_parser("poll", help="list the heads Columba would review")
    poll.add_argument("--once", action="store_true", help="poll once and exit")
    sub.add_parser("check-setup", help="check the App, secrets and roster")
    sub.add_parser("proxy", help="serve the metering proxy to the review agents")
    spend = sub.add_parser("spend", help="model spend of the current UTC month")
    spend_sub = spend.add_subparsers(dest="spend_command")
    opening = spend_sub.add_parser("opening", help="set spend carried into a month")
    opening.add_argument("--month", required=True, metavar="YYYY-MM")
    opening.add_argument("--usd", required=True, metavar="AMOUNT")
    opening.add_argument("--note", help="why the opening balance was set")
    sub.add_parser("money", help="the month's room, the alert and each job's decision")
    publish = sub.add_parser(
        "publish-test", help="exercise publication on a watched PR"
    )
    publish.add_argument("--pr", required=True, type=int)
    publish.add_argument("--findings", required=True, metavar="sample|FILE")
    publish.add_argument("--steps", default="", help="comma-separated progress labels")
    review = sub.add_parser(
        "review-local", help="review one PR of the first watched repo locally"
    )
    review.add_argument("--pr", type=int, required=True, help="PR number")
    review.add_argument("--model", help="model alias (default: review.model)")
    review.add_argument(
        "--sha", help="replay: review this commit of the PR (full sha), post nothing"
    )
    review.add_argument(
        "--base-sha",
        help="with --sha: the base to review against (default: the merge-base)",
    )
    run = sub.add_parser("run", help="run the controller: poll, review, publish")
    run.add_argument(
        "--once", action="store_true", help="one iteration, its reviews, then exit"
    )
    sub.add_parser("queue", help="show unfinished review jobs")
    stats = sub.add_parser("stats", help="time and cost of each review phase")
    stats.add_argument("--review", metavar="ID", help="one review's phases")
    stats.add_argument(
        "--last", type=int, default=10, metavar="N", help="reviews summarized"
    )
    sub.add_parser(
        "image-build", help="build the review image and record tool versions"
    )
    template = sub.add_parser("template", help="the E2E template database")
    actions = template.add_subparsers(dest="action", required=True)
    imp = actions.add_parser(
        "import", help="check, wire and promote a dump of the anonymized copy"
    )
    imp.add_argument("dump", help="a pg_dump -Fc file inside <state_dir>/pg-import")
    imp.add_argument("--name", help="template name (default: e2e.template)")
    imp.add_argument("--dataset", choices=["anonymized"], default="anonymized")
    imp.add_argument(
        "--revisions",
        metavar="FILE",
        help="production's pins, a JSON map of repo path to SHA (as the"
        " stack's revisions.json); recorded with the approval",
    )
    prom = actions.add_parser(
        "promote", help="check, wire and promote a fixture database on the server"
    )
    prom.add_argument("db", help="the database built with odoo-run")
    prom.add_argument("--as", dest="as_name", required=True, help="template name")
    prom.add_argument("--dataset", choices=["fixture"], required=True)
    actions.add_parser("status", help="the template in use: dataset, age, counts")
    actions.add_parser(
        "names",
        help="index the names and addresses of the template in use, from a"
        " temporary clone; an import does it by itself",
    )
    stack_cmd = sub.add_parser("stack", help="Columba's checkout of the Odoo stack")
    stack_sub = stack_cmd.add_subparsers(dest="stack_command", required=True)
    stack_sub.add_parser("sync", help="clone or fetch odoo and the addon repos")
    odoo = sub.add_parser(
        "odoo-run",
        help="run Odoo in the review image on a dev or fixture database",
    )
    odoo.add_argument("--db", required=True, help="database on Columba's PostgreSQL")
    odoo.add_argument("--create", action="store_true", help="create the database")
    odoo.add_argument("--init", metavar="M,..", help="modules to install")
    odoo.add_argument("--update", metavar="M,..", help="modules to upgrade")
    odoo.add_argument("--test-tags", metavar="SEL", help="run these tests")
    odoo.add_argument("--serve", action="store_true", help="start the server")
    odoo.add_argument(
        "--screenshot", metavar="PATH", help="with --serve: PNG of /web/login"
    )
    odoo.add_argument(
        "--pr-head", metavar="DIR", help="mounted read-only at /review/pr"
    )
    args = parser.parse_args(argv)
    if args.command == "review-local" and args.base_sha and not args.sha:
        parser.error("--base-sha needs --sha")

    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    for noisy in ("httpx", "httpx2"):  # httpx2: the Anthropic SDK's client
        logging.getLogger(noisy).setLevel(logging.WARNING)
    cfg = config_mod.load(args.config)
    if args.command == "poll":
        return cmd_poll(cfg, args.once)
    if args.command == "proxy":
        return cmd_proxy(cfg)
    if args.command == "spend":
        if args.spend_command == "opening":
            return cmd_spend_opening(cfg, args.month, args.usd, args.note)
        return cmd_spend(cfg)
    if args.command == "money":
        return cmd_money(cfg)
    if args.command == "publish-test":
        return cmd_publish_test(cfg, args)
    if args.command == "review-local":
        return cmd_review_local(
            cfg, args.pr, args.model, sha=args.sha, base_sha=args.base_sha
        )
    if args.command == "run":
        return cmd_run(cfg, args.once)
    if args.command == "queue":
        return cmd_queue(cfg)
    if args.command == "stats":
        return cmd_stats(cfg, args.review, args.last)
    if args.command == "image-build":
        return cmd_image_build(cfg)
    if args.command == "template":
        return cmd_template(cfg, args)
    if args.command == "stack":
        return cmd_stack_sync(cfg)
    if args.command == "odoo-run":
        return cmd_odoo_run(cfg, args)
    return cmd_check_setup(cfg)


if __name__ == "__main__":
    sys.exit(main())
