"""Command line: `columba poll` and `columba check-setup`."""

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


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="columba")
    parser.add_argument("--config", default="config/columba.yaml")
    sub = parser.add_subparsers(dest="command", required=True)
    poll = sub.add_parser("poll", help="list the heads Columba would review")
    poll.add_argument("--once", action="store_true", help="poll once and exit")
    sub.add_parser("check-setup", help="check the App, secrets and roster")
    sub.add_parser("proxy", help="serve the metering proxy to the review agents")
    sub.add_parser("spend", help="model spend of the current UTC month")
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
    return cmd_check_setup(cfg)


if __name__ == "__main__":
    sys.exit(main())
