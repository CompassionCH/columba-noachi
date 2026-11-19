"""Command line: `columba poll`, `columba check-setup`, `columba review-local`."""

from __future__ import annotations

import argparse
import logging
import sys
import time

import anthropic

from columba import config as config_mod
from columba.config import Config
from columba.controller.eligibility import RosterUnreadable, read_roster
from columba.controller.github import (
    GitHubApp,
    GitHubError,
    Role,
    SecretFileError,
    new_http_client,
    read_secret,
)
from columba.controller.poller import Verdict, poll_once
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
        except (GitHubError, OSError) as e:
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
    from columba.controller.ledger import Ledger

    totals = Ledger(State(cfg.db_path)).month_totals()
    print(f"Model spend in {totals.month} (UTC), USD; incomplete = assumed spent")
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

            state = State(cfg.db_path)
            publisher = Publisher(cfg, app, state, allow_inline=not sample)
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
) -> int:
    """Review one PR of the first watched repo in a local container (story 1.4b).

    Posts nothing on GitHub. Refused, unreadable or unproven: exit 2 and no
    review credential issued. Otherwise 0 ok, 3 invalid findings, 4 error.
    """
    from columba.controller import launcher
    from columba.controller.eligibility import PullHead, push_proof, refusal

    repo = cfg.repos[0]
    app = app or GitHubApp.from_config(cfg, new_http_client())
    reader = app.client(Role.READER)
    path = f"/repos/{cfg.github.org}/{repo.name}/pulls/{number}"

    def not_reviewed(reason: str) -> int:
        print(f"Not reviewed: {reason}")
        return 2

    try:
        head = PullHead.from_api(repo.name, reader.get(path))
        roster = read_roster(reader, cfg.github.org, cfg.github.roster_team)
    except RosterUnreadable as e:
        return not_reviewed(str(e))
    except GitHubError as e:
        print(f"Cannot read the PR: {e}")
        return 1

    def ineligible(pull: PullHead) -> str | None:
        if pull.state != "open":
            return pull.state
        return refusal(pull, repo, roster, cfg.github.bot_allowlist)

    reason = ineligible(head)
    if reason:
        return not_reviewed(reason)

    # Right before launch, read the PR again and judge that copy only: the
    # same head, still eligible, and its branch's code may run (FR3). E1 has
    # no review path that cannot execute PR code, so a failed proof stops.
    try:
        head_sha, head = head.head_sha, PullHead.from_api(repo.name, reader.get(path))
    except GitHubError as e:
        print(f"Cannot read the PR: {e}")
        return 1
    if head.head_sha != head_sha:
        return not_reviewed("the PR head moved; run it again")
    reason = ineligible(head)
    if reason:
        return not_reviewed(reason)
    proof = push_proof(reader, head, roster)
    if not proof.ok:
        return not_reviewed(f"no push proof: {proof.reason}")

    state = State(cfg.db_path)
    if tokens is None:
        try:
            from columba.controller.ledger import TokenStore
        except ImportError:
            print("The metering proxy (story 1.4a) is not installed: nothing run.")
            return 1
        tokens = TokenStore(state)
    if context7_key is None:
        try:
            context7_key = read_secret(cfg.secrets_dir / "context7.key").strip()
        except SecretFileError as e:
            print(f"Context7 left out: {e}")
            context7_key = ""

    def show(step: str) -> None:
        # Only a fixed label: the agent's words may quote the PR or a secret.
        label = launcher.progress_label(step)
        if label:
            print(f"  ... {label}")

    # Every paid entry point is bounded (story 1.5): one atomic claim through
    # the queue, a running job the scheduler sees, before any token is issued.
    from datetime import UTC, datetime
    from decimal import Decimal

    from columba.controller.money import local_review_grant, local_review_refusal
    from columba.controller.queue import ClaimTokens, Queue

    queue = Queue(state)
    grant = local_review_grant(cfg)
    claim = queue.claim_local(
        head,
        budget_usd=grant,
        check=lambda conn: local_review_refusal(
            conn, cfg, datetime.now(UTC), budget=grant
        ),
    )
    if isinstance(claim, str):
        return not_reviewed(claim)
    assert claim.review_id is not None and claim.budget_usd is not None
    claimed = ClaimTokens(state, claim, tokens)
    result: launcher.RunResult | None = None
    code = 4
    try:
        print(f"Reviewing {repo.name}#{number} at {head.head_sha[:7]} (dry run).")
        try:
            result = (launch_fn or launcher.launch)(
                head,
                cfg,
                app=app,
                tokens=claimed,
                reader_token=app.token(Role.READER),
                context7_key=context7_key,
                on_progress=show,
                model=model,
                review_id=claim.review_id,
                budget_usd=Decimal(str(claim.budget_usd)),  # the persisted grant
            )
        except launcher.PRMoved as e:
            code = not_reviewed(str(e))
        except launcher.LaunchError as e:
            print(f"Cannot launch: {e}")
            code = 1
        else:
            print(
                f"Outcome: {result.outcome}"
                + (f" ({result.error})" if result.error else "")
            )
            if result.cleanup:
                print(f"Cleanup unresolved: {', '.join(result.cleanup)}")
            if result.frozen is not None:
                print(f"Frozen files: {result.frozen.dir}")
            print(f"Session: {result.session_dir}")
            code = {"ok": 0, "invalid_findings": 3}.get(result.outcome, 4)
    finally:
        problem = _end_local_claim(queue, claim, claimed, result)
    if problem is not None:
        print(problem)
        return 4
    return code


def _end_local_claim(queue, claim, tokens, result) -> str | None:
    """End review-local's claim through the queue, as its owner (its review
    id): released only once its proxy token is confirmed revoked, by the
    launcher's result or, when the launch raised, here. Returns what stayed
    unresolved, if anything."""
    from columba.controller.jobs import JobState
    from columba.controller.queue import LOCAL_REVIEW, UNRESOLVED_CLEANUP

    if result is not None:
        unresolved = [c for c in result.cleanup if c in UNRESOLVED_CLEANUP]
    else:
        try:
            tokens.revoke(claim.review_id)
            unresolved = []
        except Exception as e:
            log.error("review-local: proxy token not revoked (%s)", type(e).__name__)
            unresolved = ["proxy_token_not_revoked"]
    owner = {"expect": JobState.RUNNING, "review_id": claim.review_id}
    if unresolved:
        queue.set_state(claim.id, JobState.RUNNING, "cleanup unresolved", **owner)
        return (
            f"Cleanup unresolved ({', '.join(unresolved)}): this run's budget"
            " stays reserved until recovery confirms it."
        )
    ok = result is not None and result.outcome == "ok"
    ended = JobState.DONE if ok else JobState.FAILED
    if not queue.set_state(claim.id, ended, LOCAL_REVIEW, **owner):
        return "The claim was taken over meanwhile (recovery); the queue keeps it."
    return None


def cmd_queue(cfg: Config) -> int:
    from contextlib import closing

    from columba.controller.jobs import UNFINISHED_STATES, load_jobs
    from columba.controller.queue import Queue

    state = State(cfg.db_path)
    with closing(state.db), state.db:
        state.db.execute("BEGIN")
        jobs = load_jobs(state, UNFINISHED_STATES)
        positions = Queue(state).positions()
    print("STATE PR HEAD ESTIMATE BUDGET POSITION/REASON")
    for job in jobs:
        pr = f"{cfg.github.org}/{job.repo}#{job.pr}"
        budget = "-" if job.budget_usd is None else f"${job.budget_usd:.2f}"
        detail = positions.get(job.id) or job.reason or job.stop_reason or "-"
        print(
            f"{job.state} {pr} {job.head_sha[:7]} ${job.estimate_usd:.2f} "
            f"{budget} {detail}"
        )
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


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="columba")
    parser.add_argument("--config", default="config/columba.yaml")
    sub = parser.add_subparsers(dest="command", required=True)
    poll = sub.add_parser("poll", help="list the heads Columba would review")
    poll.add_argument("--once", action="store_true", help="poll once and exit")
    sub.add_parser("check-setup", help="check the App, secrets and roster")
    sub.add_parser("proxy", help="serve the metering proxy to the review agents")
    sub.add_parser("spend", help="model spend of the current UTC month")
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
    sub.add_parser("queue", help="show unfinished review jobs")
    sub.add_parser(
        "image-build", help="build the review image and record tool versions"
    )
    args = parser.parse_args(argv)

    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    for noisy in ("httpx", "httpx2"):  # httpx2: the Anthropic SDK's client
        logging.getLogger(noisy).setLevel(logging.WARNING)
    cfg = config_mod.load(args.config)
    if args.command == "poll":
        return cmd_poll(cfg, args.once)
    if args.command == "proxy":
        return cmd_proxy(cfg)
    if args.command == "spend":
        return cmd_spend(cfg)
    if args.command == "money":
        return cmd_money(cfg)
    if args.command == "publish-test":
        return cmd_publish_test(cfg, args)
    if args.command == "review-local":
        return cmd_review_local(cfg, args.pr, args.model)
    if args.command == "queue":
        return cmd_queue(cfg)
    if args.command == "image-build":
        return cmd_image_build(cfg)
    return cmd_check_setup(cfg)


if __name__ == "__main__":
    sys.exit(main())
