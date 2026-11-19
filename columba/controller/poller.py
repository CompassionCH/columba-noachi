"""One poll of the watched repos (FR1, FR2): which heads Columba should review.

Eligibility is judged again on every poll, so a draft that becomes ready, or
an author added to the roster, is picked up. Only eligible heads are stored;
a head already stored is not new again.
"""

from __future__ import annotations

from dataclasses import dataclass

from columba.config import Config
from columba.controller.eligibility import PullHead, read_roster, refusal
from columba.controller.github import GitHub
from columba.controller.state import State


@dataclass(frozen=True)
class Verdict:
    head: PullHead
    refusal: str | None  # None: eligible
    new: bool  # eligible and never seen before


def poll_once(cfg: Config, reader: GitHub, state: State) -> list[Verdict]:
    poll_id = state.start_poll()
    try:
        roster = read_roster(reader, cfg.github.org, cfg.github.roster_team)
        verdicts = []
        for repo in cfg.repos:
            pulls = reader.paginate(
                f"/repos/{cfg.github.org}/{repo.name}/pulls", {"state": "open"}
            )
            for pr in pulls:
                head = PullHead.from_api(repo.name, pr)
                reason = refusal(head, repo, roster, cfg.github.bot_allowlist)
                new = reason is None and state.record_head(
                    head.repo, head.number, head.head_sha, head.author
                )
                verdicts.append(Verdict(head, reason, new))
    except Exception as e:
        state.finish_poll(poll_id, ok=False, error=str(e))
        raise
    state.finish_poll(poll_id, ok=True)
    return verdicts
