"""Who and what Columba works on (FR2).

A PR is eligible when it is open, not a draft, targets an approved base
branch, and its author is in the roster team (or is an allowlisted bot). The
push proof before running PR code (FR3) comes on top of this.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Literal

import httpx

from columba.config import RepoConfig
from columba.controller.github import GitHub, GitHubError

if TYPE_CHECKING:
    from columba.config import Config


class RosterUnreadable(RuntimeError):
    """The roster team can't be read: Columba must do nothing (FR2)."""


@dataclass(frozen=True)
class PullHead:
    repo: str
    number: int
    head_sha: str
    head_repo: str | None  # owner/name where the branch lives; None if deleted
    head_ref: str
    author: str
    author_is_bot: bool
    base: str
    # The base GitHub records for the PR, which stays behind when the branch
    # advances. The head a review runs on and publishes has the review's own
    # base here (story 8.1: the branch's tip at its first claim).
    base_sha: str
    draft: bool
    title: str
    state: str = "open"

    @classmethod
    def from_api(cls, repo: str, pr: dict[str, Any]) -> PullHead:
        head = pr["head"]
        return cls(
            repo=repo,
            number=int(pr["number"]),
            head_sha=head["sha"],
            head_repo=(head.get("repo") or {}).get("full_name"),
            head_ref=head["ref"],
            author=pr["user"]["login"],
            author_is_bot=pr["user"].get("type") == "Bot",
            base=pr["base"]["ref"],
            base_sha=pr["base"]["sha"],
            draft=bool(pr.get("draft")),
            title=pr.get("title", ""),
            state=pr.get("state", "open"),
        )


@dataclass(frozen=True)
class PushProof:
    """Whether the head's code may run (FR3), and why in plain words."""

    ok: bool
    reason: str
    # The history could not be read for a reason that may pass (a server
    # error, a rate limit, a lost connection): no completed check, so the
    # caller retries instead of judging the head unproven.
    retryable: bool = False


def read_roster(gh: GitHub, org: str, team: str) -> frozenset[str]:
    """Logins of the roster team, lowercased (GitHub logins ignore case)."""
    try:
        members = gh.paginate(f"/orgs/{org}/teams/{team}/members")
        roster = frozenset(m["login"].lower() for m in members)
    except GitHubError as e:
        raise RosterUnreadable(f"cannot read team {org}/{team}: {e}") from e
    if not roster:
        raise RosterUnreadable(f"team {org}/{team} reads as empty")
    return roster


def refusal(
    head: PullHead,
    repo: RepoConfig,
    roster: frozenset[str],
    bot_allowlist: tuple[str, ...],
) -> str | None:
    """Why Columba won't work on this PR, or None if it is eligible."""
    if head.draft:
        return "draft"
    if head.base not in repo.base_branches:
        return f"base {head.base} is not an approved branch"
    return author_refusal(head, roster, bot_allowlist)


def author_refusal(
    head: PullHead, roster: frozenset[str], bot_allowlist: tuple[str, ...]
) -> str | None:
    """Why the PR's author may not have it reviewed, or None: a roster
    member, or an allowlisted bot. Also the one check a replay makes of the
    PR itself (story 6.1 D2)."""
    author = head.author.lower()
    if head.author_is_bot:
        if author not in {b.lower() for b in bot_allowlist}:
            return f"bot {head.author} is not allowlisted"
        return None
    if author not in roster:
        return f"author {head.author} is not in the roster"
    return None


def _transient(error: GitHubError) -> bool:
    """A server error, a timeout or a rate limit may pass; a refusal (a fork
    outside the installation, a missing repo) is a completed answer."""
    if error.status in (408, 429) or error.status >= 500:
        return True
    return error.status == 403 and "rate limit" in str(error).lower()


# Activity types that move a branch to a new commit.
PUSH_TYPES = frozenset({"push", "force_push", "branch_creation"})


def push_proof(gh: GitHub, head: PullHead, roster: frozenset[str]) -> PushProof:
    """FR3: the latest push of this branch is this head, by a roster member.

    Read from the head repo's activity, force-pushes included. Anything that
    can't be read or doesn't match fails closed: the review then runs code
    review only. A fork outside the App's installation reads as unreadable,
    and a push by a bot, allowlisted or not, is not a roster member's push.
    Checked again before the runner starts and before publishing.
    """
    if head.head_repo is None:
        return PushProof(False, "the head repository no longer exists")
    try:
        activities = gh.get(
            f"/repos/{head.head_repo}/activity",
            {"ref": f"refs/heads/{head.head_ref}", "per_page": 30},
        )
    except GitHubError as e:
        return PushProof(False, f"push history unreadable ({e.status})", _transient(e))
    except httpx.HTTPError:
        return PushProof(False, "push history unreadable (connection)", True)
    latest = next((a for a in activities if a["activity_type"] in PUSH_TYPES), None)
    if latest is None:
        return PushProof(False, "no push found for this branch")
    if latest["after"] != head.head_sha:
        return PushProof(False, "the latest push is not this head")
    pusher = (latest.get("actor") or {}).get("login")
    if not pusher:
        return PushProof(False, "the pusher is unknown")
    if pusher.lower() not in roster:
        return PushProof(False, f"pushed by {pusher}, who is not in the roster")
    return PushProof(True, f"pushed by {pusher}")


_COMMIT = re.compile(r"[0-9a-f]{40}")


def branch_tip(reader: GitHub, cfg: Config, repo: str, branch: str) -> str:
    """The commit a branch points at now (story 8.1 D1: the base a review
    runs on). Raises GitHubError or httpx.HTTPError when it cannot be read."""
    path = f"/repos/{cfg.github.org}/{repo}/git/ref/heads/{branch}"
    try:
        sha = reader.get(path)["object"]["sha"]
    except (KeyError, TypeError):
        sha = None
    if not isinstance(sha, str) or not _COMMIT.fullmatch(sha):
        raise GitHubError(502, "GET", path, "not a commit")
    return sha


@dataclass(frozen=True)
class Recheck:
    """The PR read again right before PR code runs or a result is published
    (FR3), judged on that copy only. `head` is the fresh copy when it read."""

    kind: Literal["ok", "unreadable", "moved", "closed", "refused", "no_proof"]
    problem: str | None = None
    head: PullHead | None = None

    @property
    def ok(self) -> bool:
        return self.kind == "ok"


def recheck(
    reader: GitHub,
    cfg: Config,
    repo: RepoConfig,
    number: int,
    *,
    head_sha: str,
    base_ref: str | None = None,
    roster: frozenset[str] | None = None,
) -> Recheck:
    """Read the PR again: the same head (and target branch, when given),
    still open and eligible, and its latest push proven (FR3). A base branch
    that advanced changes nothing (story 8.1 D3). The roster is read again
    unless given. Shared by `review-local` and the controller."""
    path = f"/repos/{cfg.github.org}/{repo.name}/pulls/{number}"
    try:
        head = PullHead.from_api(repo.name, reader.get(path))
    except (GitHubError, httpx.HTTPError) as e:
        return Recheck("unreadable", str(e) or type(e).__name__)
    if head.state != "open":
        return Recheck("closed", head.state, head)
    if head.head_sha != head_sha:
        return Recheck("moved", "the PR head moved", head)
    if base_ref is not None and head.base != base_ref:
        return Recheck("moved", "the PR targets another branch", head)
    if roster is None:
        try:
            roster = read_roster(reader, cfg.github.org, cfg.github.roster_team)
        except (RosterUnreadable, httpx.HTTPError) as e:
            return Recheck("unreadable", str(e) or type(e).__name__, head)
    reason = refusal(head, repo, roster, cfg.github.bot_allowlist)
    if reason:
        return Recheck("refused", reason, head)
    proof = push_proof(reader, head, roster)
    if proof.retryable:
        return Recheck("unreadable", proof.reason, head)
    if not proof.ok:
        return Recheck("no_proof", proof.reason, head)
    return Recheck("ok", None, head)
