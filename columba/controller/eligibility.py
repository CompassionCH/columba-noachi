"""Who and what Columba works on (FR2).

A PR is eligible when it is open, not a draft, targets an approved base
branch, and its author is in the roster team (or is an allowlisted bot). The
push proof before running PR code (FR3) comes on top of this.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from columba.config import RepoConfig
from columba.controller.github import GitHub, GitHubError


class RosterUnreadable(RuntimeError):
    """The roster team can't be read: Columba must do nothing (FR2)."""


@dataclass(frozen=True)
class PullHead:
    repo: str
    number: int
    head_sha: str
    author: str
    author_is_bot: bool
    base: str
    draft: bool
    title: str

    @classmethod
    def from_api(cls, repo: str, pr: dict[str, Any]) -> PullHead:
        return cls(
            repo=repo,
            number=int(pr["number"]),
            head_sha=pr["head"]["sha"],
            author=pr["user"]["login"],
            author_is_bot=pr["user"].get("type") == "Bot",
            base=pr["base"]["ref"],
            draft=bool(pr.get("draft")),
            title=pr.get("title", ""),
        )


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
    author = head.author.lower()
    if head.author_is_bot:
        if author not in {b.lower() for b in bot_allowlist}:
            return f"bot {head.author} is not allowlisted"
        return None
    if author not in roster:
        return f"author {head.author} is not in the roster"
    return None
