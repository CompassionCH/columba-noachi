"""Replay a past pull request at a chosen commit (story 6.1).

`columba review-local --pr N --sha <full sha>` reviews one commit of PR N,
open, closed or merged, so that its review can be compared with the one the
maintainer wrote by hand. What it accepts (D2): the commit is one of the
PR's own commits and the PR's author is on the roster; no push proof and no
`live_prs` check. Its base (D3) is the merge-base of the commit and the
PR's base branch, unless given. It is always a full review, and nothing
reaches GitHub (D5): the rendered review is written under
`<state_dir>/replay/<repo>/<pr>/<sha>/`.
"""

from __future__ import annotations

import dataclasses
import json
import re
import shutil
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

import httpx

from columba.config import Config, RepoConfig
from columba.controller.delta import COMPARE_FILE_LIMIT
from columba.controller.diff import Diff
from columba.controller.eligibility import PullHead, author_refusal
from columba.controller.github import GitHub, GitHubError
from columba.controller.triage import Triage, TriageIncomplete, triage

FULL_SHA = re.compile(r"[0-9a-f]{40}")
# collected/a<n>/: an attempt's records (launcher.write_collected).
ATTEMPT_DIR = re.compile(r"a[0-9]{1,2}")


class Refused(Exception):
    """Why this replay is not run; nothing was queued or issued."""


@dataclass(frozen=True)
class Target:
    """The commit to review, as a head with its base, its triage, and its
    changes for the publication guard."""

    head: PullHead
    triage: Triage | TriageIncomplete
    diff: Diff


def target(
    reader: GitHub,
    cfg: Config,
    repo: RepoConfig,
    number: int,
    sha: str,
    *,
    base_sha: str | None,
    roster: frozenset[str],
) -> Target:
    """D2 and D3: the commit `sha` of PR `number`, on top of `base_sha` or
    of the merge-base. Raises Refused; a PR that cannot be read raises
    GitHubError."""
    if not FULL_SHA.fullmatch(sha):
        raise Refused(f"{sha!r} is not a full commit sha (40 lowercase hex)")
    if base_sha is not None and not FULL_SHA.fullmatch(base_sha):
        raise Refused(f"{base_sha!r} is not a full commit sha (40 lowercase hex)")
    path = f"/repos/{cfg.github.org}/{repo.name}/pulls/{number}"
    pull = PullHead.from_api(repo.name, reader.get(path))
    reason = author_refusal(pull, roster, cfg.github.bot_allowlist)
    if reason:
        raise Refused(reason)
    try:
        commits = {commit["sha"] for commit in reader.paginate(f"{path}/commits")}
    except (GitHubError, httpx.HTTPError, KeyError, TypeError) as error:
        raise Refused(f"cannot read the PR's commits ({_describe(error)})") from None
    if sha not in commits:
        raise Refused(f"{sha[:7]} is not one of the PR's commits")

    if base_sha is not None:
        compared = _compare(reader, cfg, repo, base_sha, sha)
    else:
        # D3: the base branch as it is now. Once the PR was merged with a
        # merge commit, that branch holds the commit itself: the base
        # GitHub recorded for the PR is tried instead (if it holds the
        # commit too, the replay stops below)
        compared = _compare(reader, cfg, repo, pull.base, sha)
        if _merge_base(compared) == sha:
            compared = _compare(reader, cfg, repo, pull.base_sha, sha)
    merge_base = _merge_base(compared)
    if merge_base == sha:
        raise Refused(f"the base already holds {sha[:7]}: give --base-sha")
    head = dataclasses.replace(
        pull, head_sha=sha, base_sha=base_sha or merge_base or ""
    )
    if not FULL_SHA.fullmatch(head.base_sha):
        raise Refused("GitHub gave no merge-base for the commit")
    return Target(head, _triage(compared, cfg), _diff(compared))


def _compare(
    reader: GitHub, cfg: Config, repo: RepoConfig, base: str, sha: str
) -> dict[str, Any]:
    path = f"/repos/{cfg.github.org}/{repo.name}/compare/{base}...{sha}"
    try:
        data = reader.get(path)
    except (GitHubError, httpx.HTTPError) as error:
        problem = _describe(error)
        raise Refused(f"cannot compare {base} with the commit ({problem})") from None
    if not isinstance(data, dict):
        raise Refused(f"cannot compare {base} with the commit (invalid answer)")
    return data


def _merge_base(compared: dict[str, Any]) -> str | None:
    sha = (compared.get("merge_base_commit") or {}).get("sha")
    return sha if isinstance(sha, str) else None


def _triage(compared: dict[str, Any], cfg: Config) -> Triage | TriageIncomplete:
    """The changed files from the base to the commit, triaged as a PR's
    (D3: a full review, never a delta)."""
    files = compared.get("files")
    if not isinstance(files, list):
        return TriageIncomplete("the comparison listed no files")
    if len(files) >= COMPARE_FILE_LIMIT:
        return TriageIncomplete(
            f"the comparison lists {COMPARE_FILE_LIMIT} files, GitHub's limit"
        )
    try:
        return triage(files, cfg)
    except (KeyError, TypeError, ValueError):
        return TriageIncomplete("the comparison's file data was invalid")


def _diff(compared: dict[str, Any]) -> Diff:
    files = compared.get("files")
    try:
        return Diff.from_files(files if isinstance(files, list) else ())
    except (AttributeError, KeyError, TypeError, ValueError):
        return Diff.from_files(())


def _describe(error: BaseException) -> str:
    if isinstance(error, GitHubError):
        return str(error.status)
    return type(error).__name__


def committer_date(commit: Any) -> datetime | None:
    """The committer date of one entry of GET .../pulls/<n>/commits, aware;
    None when it is missing or not a date."""
    try:
        text = commit["commit"]["committer"]["date"]
        when = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except (KeyError, TypeError, AttributeError, ValueError):
        return None
    return when if when.tzinfo is not None else None


def matching_commit(commits: Iterable[Any], bound: datetime) -> str | None:
    """Story 7.3 D2: a companion PR's matching commit for a replay, its last
    commit (by committer date, then by its order in the PR) dated at or
    before `bound`, the reviewed commit's committer date. None when the PR
    had no commit yet."""
    best: tuple[datetime, str] | None = None
    for commit in commits:
        when = committer_date(commit)
        sha = commit.get("sha") if isinstance(commit, dict) else None
        if when is None or not isinstance(sha, str) or not FULL_SHA.fullmatch(sha):
            continue
        if when <= bound and (best is None or when >= best[0]):
            best = (when, sha)
    return best[1] if best else None


def companion_refusal(
    pull: PullHead,
    sha: str,
    commits: Iterable[Any],
    roster: frozenset[str],
    bot_allowlist: tuple[str, ...],
) -> str | None:
    """Story 7.3 D3: replay's D2 bound to one companion PR and one commit:
    its author on the roster (`outside_roster`) and `sha` one of that PR's
    own commits (`not_own_commit`); None when it may run. No push proof."""
    if author_refusal(pull, roster, bot_allowlist):
        return "outside_roster"
    own = {c.get("sha") for c in commits if isinstance(c, dict)}
    return None if sha in own else "not_own_commit"


def directory(cfg: Config, head: PullHead) -> Path:
    """D5: where a replay's result goes."""
    return cfg.state_dir / "replay" / head.repo / str(head.number) / head.head_sha


def write(
    out: Path,
    frozen: Path,
    *,
    body: str | None,
    findings: dict[str, Any],
    decision: dict[str, Any],
    stack_as_of: str | None = None,
    odoo_pinned: bool = False,
) -> None:
    """D5: the frozen files (E2E results among them) and each attempt's
    collected records (`a<n>/`: tests.jsonl, db-history.jsonl,
    env-setup.json), then the findings as they publish, the verdict and
    the review body, which holds every comment the publisher would have
    put on a line. No body: the guard held the review, and the verdict
    says so. `stack_as_of`: the date of the dated stack the replay saw
    (`launcher.date_stack`), said in the body and the verdict."""
    if out.exists():
        shutil.rmtree(out)  # the last replay of this commit wins
    out.mkdir(parents=True, mode=0o700)
    for path in sorted(frozen.iterdir()) if frozen.is_dir() else ():
        if path.is_symlink():
            continue
        if path.is_file():
            shutil.copyfile(path, out / path.name)
        elif path.is_dir() and ATTEMPT_DIR.fullmatch(path.name):
            (out / path.name).mkdir(mode=0o700)
            for record in sorted(path.iterdir()):
                if record.is_file() and not record.is_symlink():
                    shutil.copyfile(record, out / path.name / record.name)
    (out / "findings.json").write_text(
        json.dumps(findings, indent=2) + "\n", encoding="utf-8"
    )
    if stack_as_of is not None:
        decision = {**decision, "stack_as_of": stack_as_of}
        if body is not None:
            body = with_stack_line(body, stack_as_of, odoo_pinned=odoo_pinned)
    if body is None:
        decision = {**decision, "held": True}
    (out / "verdict.json").write_text(json.dumps(decision) + "\n", encoding="utf-8")
    if body is not None:
        (out / "review.md").write_text(body + "\n", encoding="utf-8")


def with_stack_line(body: str, stack_as_of: str, *, odoo_pinned: bool = False) -> str:
    """The controller's line on the stack a replay saw, before the body's
    `Done by` line (at its end without one). A pinned Odoo is not dated."""
    pin = ", Odoo at its pin (today's, not dated)" if odoo_pinned else ""
    line = (
        f"Stack as of {stack_as_of}: each tree of the stack at its last commit"
        f" at or before the reviewed commit{pin}."
    )
    lines = body.split("\n")
    for i in range(len(lines) - 1, -1, -1):
        if lines[i].startswith("Done by:"):
            return "\n".join([*lines[:i], line, "", *lines[i:]])
    return f"{body}\n\n{line}"
