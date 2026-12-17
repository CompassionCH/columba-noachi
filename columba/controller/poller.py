"""One poll of the watched repos (FR1, FR2): which heads Columba should review.

Eligibility is judged again on every poll, so a draft that becomes ready or
gets its label, or an author added to the roster, is picked up. Only eligible
heads are stored; a head already stored is not new again. Each eligible head
also gets its push proof (FR3), which decides whether its code may run or it
gets code review only.
"""

from __future__ import annotations

from dataclasses import dataclass

from columba.config import Config
from columba.controller.eligibility import (
    PullHead,
    PushProof,
    push_proof,
    read_roster,
    refusal,
)
from columba.controller.github import GitHub
from columba.controller.state import State


class PushHistoryUnreadable(RuntimeError):
    """A push-history read failed for a reason that may pass: the poll is
    incomplete, so it fails and nothing is judged from it."""


@dataclass(frozen=True)
class Verdict:
    head: PullHead
    refusal: str | None  # None: eligible
    new: bool  # eligible and never seen before
    proof: PushProof | None = None  # eligible heads only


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
                if reason:
                    verdicts.append(Verdict(head, reason, new=False))
                    continue
                new = state.record_head(
                    head.repo, head.number, head.head_sha, head.author
                )
                proof = push_proof(reader, head, roster)
                if proof.retryable:
                    raise PushHistoryUnreadable(
                        f"{head.repo}#{head.number}: {proof.reason}"
                    )
                verdicts.append(Verdict(head, None, new, proof))
    except Exception as e:
        state.finish_poll(poll_id, ok=False, error=str(e))
        raise
    state.finish_poll(poll_id, ok=True)
    return verdicts
