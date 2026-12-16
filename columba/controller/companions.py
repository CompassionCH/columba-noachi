"""Companion PRs (story 7.3): the PRs in other repositories a PR ships with.

The controller finds them (links in the PR body, then the same head branch
in each repo of `review.read_repos`), decides whether each may run (D3),
fetches each at the matching commit through the launcher's hardened git
path, merges it into its own base and pins the SHAs in `job.json`. Story
7.2 gets a `CompanionSet`: the trees under the review directory's
`companions/<repo>/{head,base,merged}` and the repos the code profiles put
on the addons path.

Nothing of this module reaches GitHub but the controller's companion line
(7.6 renders it from `env-status.json`).
"""

from __future__ import annotations

import dataclasses
import re
import shutil
import tempfile
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from columba import session
from columba.config import Config
from columba.controller import launcher, replay, stack
from columba.controller.eligibility import PullHead, author_refusal, push_proof
from columba.controller.github import GitHub, GitHubError

BODY_LINK, SAME_BRANCH = "body_link", "same_branch"
FOUND_BY = (BODY_LINK, SAME_BRANCH)
RUN, READ_ONLY, NOT_READABLE = session.COMPANION_ELIGIBILITY

# A companion's state on GitHub (env.json `github_state`).
GITHUB_STATES = ("open", "merged", "closed")

REPO_NAME = re.compile(r"[A-Za-z0-9_.-]{1,100}")
_SHA = re.compile(r"[0-9a-f]{40}")
_MAX_NUMBER = 10**9
_DEPENDS_ON = re.compile(r"\bdepends\s+on\s+#(\d{1,9})\b", re.IGNORECASE)


@dataclass(frozen=True)
class Companion:
    repo: str
    number: int
    head_sha: str | None
    base_sha: str | None
    # The trial merge of the head into its own base had no conflict (a
    # `merged` tree exists); None when none was tried (outside the stack,
    # not readable). Says nothing of the PR's state on GitHub.
    trial_merge_ok: bool | None
    eligibility: str  # session.COMPANION_ELIGIBILITY
    reason: str | None  # session.COMPANION_REASONS or None
    in_stack: bool
    found_by: str  # "body_link" | "same_branch"
    # The PR on GitHub at the review's time (a replay: at the reviewed
    # commit's date): open, merged or closed; None when not readable.
    github_state: str | None = None
    # The head merged into its own base (fixed identity and date, so the
    # same SHA every time); pinned in job.json, not in env.json.
    merged_sha: str | None = None

    @property
    def runs(self) -> bool:
        return self.eligibility == RUN and self.trial_merge_ok is True and self.in_stack


@dataclass(frozen=True)
class CompanionSet:
    companions: tuple[Companion, ...]
    # Same-repo "Depends on #n" in the PR body: recorded, never checked out.
    depends_on: tuple[int, ...] = ()
    # The controller's mirrors (`<state_dir>/mirrors`), where `checkout`
    # clones from; None for a set with nothing to check out.
    mirrors: Path | None = field(default=None, compare=False, repr=False)

    def runnable(self) -> list[str]:
        """The repos the code profiles put on the addons path: eligibility
        `run`, a merged tree, in the stack (C6)."""
        return [c.repo for c in self.companions if c.runs]

    def checkout(self, dest: Path, *, git_env: Mapping[str, str]) -> None:
        """Lay out `dest/<repo>/{head,base,merged}` (`merged` only when the
        head merged into its base) from the mirrors, at the pinned SHAs,
        through the launcher's hardened clone and merge. A merge that does
        not give the pinned SHA again raises LaunchError."""
        dest.mkdir(mode=0o700, exist_ok=True)
        for c in self.companions:
            if c.head_sha is None or c.base_sha is None:
                continue  # not readable: nothing was fetched
            if self.mirrors is None:
                raise launcher.LaunchError("no mirror to check companions out from")
            mirror = _mirror(self.mirrors, c.repo)
            with launcher._mirror_lock(mirror):
                launcher._clone(
                    mirror, _host(dest, c.repo, "head"), c.head_sha, git_env
                )
                launcher._clone(
                    mirror, _host(dest, c.repo, "base"), c.base_sha, git_env
                )
                if c.trial_merge_ok is True:
                    merged = _host(dest, c.repo, "merged")
                    launcher._clone(mirror, merged, c.base_sha, git_env)
                    conflicts = launcher._merge(merged, c.head_sha, git_env)
                    sha = None if conflicts else _rev(merged, git_env)
                    if sha != c.merged_sha:
                        raise launcher.LaunchError(
                            f"companion {c.repo}: the merge is not the pinned one"
                        )

    def trees(
        self, pr_repo: str, pr_sha: str, base_sha: str
    ) -> dict[str, dict[str, str]]:
        """Per profile (`session.PROFILES`), the commit SHA Odoo sees for
        the PR repo and each runnable companion: `pr_sha` (the PR merged
        into its base) or `base_sha` for the PR repo, the merged tree or the
        companion's own base for a companion (C6)."""
        out: dict[str, dict[str, str]] = {}
        for name in session.PROFILES:
            pr_side = name in (session.PR, session.PR_ONLY)
            companion_side = name in (session.PR, session.COMPANIONS_ONLY)
            trees = {pr_repo: pr_sha if pr_side else base_sha}
            for c in self.companions:
                if c.runs:
                    sha = c.merged_sha if companion_side else c.base_sha
                    assert sha is not None
                    trees[c.repo] = sha
            out[name] = trees
        return out

    def to_json(self, *, pinned: bool = False) -> list[dict]:
        """env.json's `companions` (C3); with `pinned`, job.json's, which
        also keeps the merged SHA for a resume."""
        out = []
        for c in self.companions:
            entry: dict[str, Any] = {
                "repo": c.repo,
                "number": c.number,
                "head_sha": c.head_sha,
                "base_sha": c.base_sha,
                "github_state": c.github_state,
                "trial_merge_ok": c.trial_merge_ok,
                "eligibility": c.eligibility,
                "reason": c.reason,
                "in_stack": c.in_stack,
                "found_by": c.found_by,
            }
            if pinned:
                entry["merged_sha"] = c.merged_sha
            out.append(entry)
        return out


@dataclass(frozen=True)
class Search:
    """What `launcher.prepare()` needs to find a PR's companions: the
    reader's client, the PR body and the roster read for this review."""

    gh: GitHub
    body: str
    roster: frozenset[str]


@dataclass(frozen=True)
class _Candidate:
    repo: str
    number: int
    found_by: str
    pull: dict[str, Any] | None = None  # the PR as listed, when already read


# --- finding them (D1) ---------------------------------------------------------


def body_links(body: str, org: str) -> list[tuple[str, int]]:
    """`<org>/<repo>#<n>` and `https://github.com/<org>/<repo>/pull/<n>`
    in the order they appear, org case-insensitive; other orgs ignored."""
    o = re.escape(org)
    pattern = re.compile(
        rf"https?://github\.com/{o}/(?P<r1>[A-Za-z0-9_.-]+)/pull/(?P<n1>\d{{1,9}})\b"
        rf"|(?<![\w./-]){o}/(?P<r2>[A-Za-z0-9_.-]+)#(?P<n2>\d{{1,9}})\b",
        re.IGNORECASE,
    )
    found = []
    for m in pattern.finditer(body or ""):
        repo = m.group("r1") or m.group("r2")
        number = int(m.group("n1") or m.group("n2"))
        found.append((repo, number))
    return found


def depends_on(body: str) -> tuple[int, ...]:
    """ "Depends on #n" in the same repo, in order, without duplicates."""
    numbers: list[int] = []
    for m in _DEPENDS_ON.finditer(body or ""):
        n = int(m.group(1))
        if n > 0 and n not in numbers:
            numbers.append(n)
    return tuple(numbers)


def _valid_repo(repo: str) -> bool:
    return bool(REPO_NAME.fullmatch(repo)) and repo not in (".", "..")


def _readable(cfg: Config) -> dict[str, str]:
    """Lowercased name to configured name of each repo the reader may read
    (D5: the watched repos plus `review.read_repos`)."""
    names = [*(r.name for r in cfg.repos), *cfg.review.read_repos]
    return {name.lower(): name for name in names}


def stack_repos(cfg: Config) -> frozenset[str]:
    """The org's repos that are submodules of the stack, lowercased."""
    root = Path(cfg.e2e.stack_dir)
    found: set[str] = set()
    for parent in stack.PARENTS:
        gitmodules = root / parent / ".gitmodules"
        if not gitmodules.is_file():
            continue
        for _path, url in stack._submodules(gitmodules):
            repo = stack._repo_of(url, cfg.github.org)
            if repo is not None:
                found.add(repo.lower())
    return frozenset(found)


def _candidates(
    gh: GitHub,
    cfg: Config,
    head: PullHead,
    body: str,
    replay_date: datetime | None,
) -> list[_Candidate]:
    """D1, in order and without duplicates (one companion per repo, never
    the PR's own repo), at most `review.max_companions`."""
    cap = cfg.review.max_companions
    readable = _readable(cfg)
    org = cfg.github.org
    found: list[_Candidate] = []
    # A repo is taken only once a link or the search gave a usable PR there.
    seen: set[str] = {head.repo.lower()}

    def free(repo: str) -> bool:
        return len(found) < cap and repo.lower() not in seen and _valid_repo(repo)

    def add(candidate: _Candidate) -> None:
        seen.add(candidate.repo.lower())
        found.append(candidate)

    for repo, number in body_links(body, org):
        repo = readable.get(repo.lower(), repo)
        if not 0 < number < _MAX_NUMBER or not free(repo):
            continue
        if repo.lower() not in readable:  # not readable: nothing is asked
            add(_Candidate(repo, number, BODY_LINK))
            continue
        try:
            pull = gh.get(f"/repos/{org}/{repo}/pulls/{number}")
        except GitHubError as error:
            if error.status in (404, 410):
                continue  # an issue, or a PR that is gone: the repo stays free
            raise
        if _usable(gh, org, repo, pull, replay_date):
            add(_Candidate(repo, number, BODY_LINK, pull))

    branch = head.head_ref
    # A fork's branch name says nothing about the org's branches.
    own_branch = (head.head_repo or "").lower() == f"{org}/{head.repo}".lower()
    if not branch or not own_branch:
        return found
    for repo in cfg.review.read_repos:
        if len(found) >= cap:
            break
        if not free(repo):
            continue
        query = {"head": f"{org}:{branch}", "state": "all"}
        try:
            pulls = list(gh.paginate(f"/repos/{org}/{repo}/pulls", query))
        except GitHubError as error:
            if error.status in (404, 410):
                continue  # a repo that is gone or renamed
            raise
        for pull in pulls:
            if (pull.get("head") or {}).get("ref") != branch:
                continue
            if _usable(gh, org, repo, pull, replay_date):
                add(_Candidate(repo, int(pull["number"]), SAME_BRANCH, pull))
                break
    return found


def _usable(
    gh: GitHub, org: str, repo: str, pull: Any, replay_date: datetime | None
) -> bool:
    """A PR that can be a companion (gate 7.3): live, an open one; in a
    replay, one not yet merged at the reviewed commit's date that had a
    commit by then."""
    if not isinstance(pull, dict) or not isinstance(pull.get("number"), int):
        return False
    if replay_date is None:
        return pull.get("state") == "open"
    merged_at = _date(pull.get("merged_at"))
    if merged_at is not None and merged_at <= replay_date:
        return False
    return _matching(gh, org, repo, pull["number"], replay_date) is not None


def github_state(pull: Mapping[str, Any], replay_date: datetime | None) -> str:
    """The PR's state on GitHub now, or in a replay at `replay_date`:
    `merged`, `closed` (without a merge) or `open`."""
    merged_at, closed_at = _date(pull.get("merged_at")), _date(pull.get("closed_at"))
    if replay_date is None:
        if merged_at is not None:
            return "merged"
        return "open" if pull.get("state") == "open" else "closed"
    if merged_at is not None and merged_at <= replay_date:
        return "merged"
    if closed_at is not None and closed_at <= replay_date:
        return "closed"
    return "open"


def _date(text: Any) -> datetime | None:
    try:
        when = datetime.fromisoformat(str(text).replace("Z", "+00:00"))
    except ValueError:
        return None
    return when if when.tzinfo is not None else None


def _commits(gh: GitHub, org: str, repo: str, number: int) -> list[Any]:
    return list(gh.paginate(f"/repos/{org}/{repo}/pulls/{number}/commits"))


def _matching(
    gh: GitHub, org: str, repo: str, number: int, bound: datetime
) -> str | None:
    return replay.matching_commit(_commits(gh, org, repo, number), bound)


# --- deciding and fetching (D2-D4) ---------------------------------------------


def find(
    gh: GitHub,
    cfg: Config,
    head: PullHead,
    body: str,
    *,
    replay_date: datetime | None = None,
    roster: frozenset[str],
    pinned: list[dict] | None = None,
    token: str = "",
    review_id: str = "",
) -> CompanionSet:
    """The companions of the PR `head`, decided (D3), fetched into the
    controller's mirrors and verified (D4); `replay_date` (a replay) is the
    reviewed commit's committer date. With `pinned` (job.json's
    `companions`, a resume) nothing is searched: the pinned repos and SHAs
    are fetched again and verified. `token` is the reader's installation
    token, for git only; `review_id` the review that pins them in the
    mirrors (story 8.1 D7)."""
    root = cfg.state_dir.resolve()
    mirrors = root / "mirrors"
    mirrors.mkdir(parents=True, exist_ok=True)
    env = launcher._git_env(root)
    in_stack = stack_repos(cfg)
    readable = _readable(cfg)
    if pinned is not None:
        companions = tuple(
            _repin(
                gh,
                cfg,
                entry,
                replay_date,
                roster,
                readable,
                env,
                token,
                mirrors,
                review_id,
            )
            for entry in pinned
        )
        return CompanionSet(companions, (), mirrors)
    resolved = []
    for candidate in _candidates(gh, cfg, head, body, replay_date):
        companion = _resolve(
            gh,
            cfg,
            candidate,
            replay_date,
            roster,
            readable,
            in_stack,
            env,
            token,
            mirrors,
            review_id,
        )
        if companion is not None:
            resolved.append(companion)
    return CompanionSet(tuple(resolved), depends_on(body), mirrors)


def _resolve(
    gh: GitHub,
    cfg: Config,
    candidate: _Candidate,
    replay_date: datetime | None,
    roster: frozenset[str],
    readable: Mapping[str, str],
    in_stack: frozenset[str],
    env: Mapping[str, str],
    token: str,
    mirrors: Path,
    review_id: str,
) -> Companion | None:
    """One candidate decided and fetched; None when it is not a PR or, in a
    replay, had no commit yet at the reviewed commit's date."""
    org, repo = cfg.github.org, candidate.repo
    stacked = repo.lower() in in_stack
    if repo.lower() not in readable:
        return Companion(
            repo,
            candidate.number,
            None,
            None,
            None,
            NOT_READABLE,
            "app_not_installed",
            stacked,
            candidate.found_by,
        )
    data = candidate.pull
    if data is None:
        try:
            data = gh.get(f"/repos/{org}/{repo}/pulls/{candidate.number}")
        except GitHubError as error:
            if error.status in (404, 410):
                return None  # an issue, or a PR that is gone
            raise
    pull = PullHead.from_api(repo, data)
    allow = cfg.github.bot_allowlist
    reason: str | None
    if replay_date is None:
        sha = pull.head_sha
        if author_refusal(pull, roster, allow):
            reason = "outside_roster"
        elif not push_proof(gh, pull, roster).ok:
            reason = "no_push_proof"
        else:
            reason = None
    else:
        commits = _commits(gh, org, repo, pull.number)
        sha = replay.matching_commit(commits, replay_date)
        if sha is None:
            return None
        reason = replay.companion_refusal(pull, sha, commits, roster, allow)
    mirror = _mirror(mirrors, repo)
    with launcher._mirror_lock(mirror):
        base = _fetch_and_verify(
            mirror,
            org,
            pull,
            sha,
            None,
            env,
            token,
            replay=replay_date is not None,
            review_id=review_id,
        )
        merged_sha = _trial_merge(mirror, base, sha, env, mirrors) if stacked else None
    if reason is None and stacked and pull.base != cfg.e2e.stack_branch:
        reason = "other_branch"  # the stack holds another branch of it
    eligibility = READ_ONLY if reason else RUN
    if stacked and merged_sha is None and reason is None:
        eligibility, reason = READ_ONLY, "merge_conflict"
    if eligibility == RUN and not stacked:
        reason = "outside_stack"
    return Companion(
        repo,
        pull.number,
        sha,
        base,
        (merged_sha is not None) if stacked else None,
        eligibility,
        reason,
        stacked,
        candidate.found_by,
        github_state=github_state(data, replay_date),
        merged_sha=merged_sha,
    )


def _repin(
    gh: GitHub,
    cfg: Config,
    entry: Mapping[str, Any],
    replay_date: datetime | None,
    roster: frozenset[str],
    readable: Mapping[str, str],
    env: Mapping[str, str],
    token: str,
    mirrors: Path,
    review_id: str,
) -> Companion:
    """A pinned companion (a resume), its SHAs unchanged, fetched again and
    verified; a replay's D2 is checked again."""
    try:
        c = Companion(
            repo=entry["repo"],
            number=entry["number"],
            head_sha=entry["head_sha"],
            base_sha=entry["base_sha"],
            trial_merge_ok=entry["trial_merge_ok"],
            eligibility=entry["eligibility"],
            reason=entry["reason"],
            in_stack=entry["in_stack"],
            found_by=entry["found_by"],
            github_state=entry["github_state"],
            merged_sha=entry.get("merged_sha"),
        )
    except (KeyError, TypeError) as error:
        raise launcher.LaunchError("a pinned companion is incomplete") from error
    _check_pin(c)
    if c.eligibility == NOT_READABLE or c.head_sha is None or c.base_sha is None:
        return c
    if c.repo.lower() not in readable:
        raise launcher.LaunchError(f"companion {c.repo} is no longer readable")
    org = cfg.github.org
    data = gh.get(f"/repos/{org}/{c.repo}/pulls/{c.number}")
    pull = PullHead.from_api(c.repo, data)
    c = dataclasses.replace(c, github_state=github_state(data, replay_date))
    if replay_date is not None and c.eligibility == RUN:
        commits = _commits(gh, org, c.repo, c.number)
        refusal = replay.companion_refusal(
            pull, c.head_sha, commits, roster, cfg.github.bot_allowlist
        )
        if refusal is not None:  # never runs; read only, nothing fetched
            return dataclasses.replace(
                c,
                head_sha=None,
                base_sha=None,
                trial_merge_ok=None,
                merged_sha=None,
                eligibility=READ_ONLY,
                reason=refusal,
            )
    mirror = _mirror(mirrors, c.repo)
    with launcher._mirror_lock(mirror):
        _fetch_and_verify(
            mirror,
            org,
            pull,
            c.head_sha,
            c.base_sha,
            env,
            token,
            replay=True,
            review_id=review_id,
        )
    return c


def _check_pin(c: Companion) -> None:
    def sha(value: Any, optional: bool = True) -> bool:
        return (value is None and optional) or (
            isinstance(value, str) and bool(_SHA.fullmatch(value))
        )

    if not (
        isinstance(c.repo, str)
        and _valid_repo(c.repo)
        and isinstance(c.number, int)
        and 0 < c.number < _MAX_NUMBER
        and sha(c.head_sha)
        and sha(c.base_sha)
        and sha(c.merged_sha)
        and c.trial_merge_ok in (True, False, None)
        and (c.trial_merge_ok is True) == (c.merged_sha is not None)
        and (c.trial_merge_ok is None) == (not c.in_stack or c.head_sha is None)
        and c.github_state in (*GITHUB_STATES, None)
        and c.eligibility in session.COMPANION_ELIGIBILITY
        and (c.reason is None or c.reason in session.COMPANION_REASONS)
        and isinstance(c.in_stack, bool)
        and c.found_by in FOUND_BY
    ):
        raise launcher.LaunchError("a pinned companion is not valid")


def _mirror(mirrors: Path, repo: str) -> Path:
    if not _valid_repo(repo):  # before any git call
        raise launcher.LaunchError("invalid companion repo name")
    return mirrors / f"{repo}.git"


def _host(dest: Path, repo: str, tree: str) -> Path:
    """The host path of a companion tree: the container's path from
    `stack.companion_tree()` (C6), under `dest` in place of the mount."""
    inside = Path(stack.companion_tree(repo, tree))
    path = dest / inside.relative_to(stack.CONTAINER_COMPANIONS)
    path.parent.mkdir(mode=0o700, exist_ok=True)
    return path


def remote_url(org: str, repo: str) -> str:
    return f"https://github.com/{org}/{repo}.git"


def _fetch_and_verify(
    mirror: Path,
    org: str,
    pull: PullHead,
    sha: str,
    base_sha: str | None,
    env: Mapping[str, str],
    token: str,
    *,
    replay: bool,
    review_id: str,
) -> str:
    """Fetch the companion's base branch and pull ref into its mirror and
    verify `sha` (its head, live; one of its commits, replay) and its own
    base, which is `base_sha` when pinned, else its branch's tip (live,
    story 8.1 D6) or the merge-base of `sha` with the base GitHub recorded
    (replay). Both are pinned for the review; a resume whose two pins are
    kept in the mirror takes them as they are. Returns the base."""
    launcher._fetch(mirror, remote_url(org, pull.repo), pull, env, token)
    if base_sha is None:
        if replay:
            base_sha = launcher._git(
                ["-C", str(mirror), "merge-base", sha, pull.base_sha], env=env
            )
        else:
            tip = f"refs/heads/{pull.base}"
            base_sha = launcher._git(
                ["-C", str(mirror), "rev-parse", "--verify", tip], env=env
            )
    if not _SHA.fullmatch(base_sha):
        raise launcher.LaunchError("no base for a companion")
    pins = (("head", sha), ("base", base_sha))
    if all(launcher._pinned(mirror, review_id, name, at, env) for name, at in pins):
        return base_sha
    launcher._verify(
        mirror,
        dataclasses.replace(pull, head_sha=sha, base_sha=base_sha),
        env,
        replay=replay,
    )
    if review_id:
        for name, at in pins:
            launcher._pin(mirror, review_id, name, at, env)
    return base_sha


def _trial_merge(
    mirror: Path, base: str, head: str, env: Mapping[str, str], mirrors: Path
) -> str | None:
    """The merged SHA of `head` into `base` (deterministic: fixed identity
    and date), or None on a conflict; the trial tree is removed."""
    work = Path(tempfile.mkdtemp(prefix="companion-", dir=mirrors))
    try:
        tree = work / "merged"
        launcher._clone(mirror, tree, base, env)
        if launcher._merge(tree, head, env):
            return None
        return _rev(tree, env)
    finally:
        shutil.rmtree(work, ignore_errors=True)


def _rev(tree: Path, env: Mapping[str, str]) -> str:
    return launcher._git(["-C", str(tree), "rev-parse", "HEAD"], env=env)
