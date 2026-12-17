"""Columba's own checkout of the Odoo stack (story 2.2).

The E2E trees in `cfg.e2e.stack_dir`: `odoo/` (odoo/odoo) and the two parent
repos `addons-compassion-base` and `addons-compassion-switzerland`, whose
immediate subfolders are git submodules, each one `addons_path` entry. The
review container sees the stack read-only at `/stack`. The Nordic checkout
is also available for the controller's manifest inventory (story 3.5).

A sync builds the next stack beside the current one and replaces it whole
(story 8.5). Whoever reads the stack for longer than a moment holds it with
`using`: the replacement never happens meanwhile.
"""

from __future__ import annotations

import base64
import contextlib
import fcntl
import json
import os
import re
import shutil
import subprocess
import tempfile
from collections.abc import Callable, Iterable, Iterator, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

import yaml

from columba import session
from columba.config import Config
from columba.controller.launcher import (
    _add_bits,
    _config_entries,
    _config_env,
    _git_env,
    review_scope,
)
from columba.controller.state import State

CONTAINER_STACK = "/stack"
CONTAINER_PR = "/review/pr"  # the read-only checkout of the PR's head (2.3)
ODOO = "odoo"
_ODOO_URL = "https://github.com/odoo/odoo.git"
PARENTS = ("addons-compassion-base", "addons-compassion-switzerland")
NORDIC = "compassion-nordic"
REVISIONS = "revisions.json"
# A replay's dated stack (`dated`) records its date in its revisions.json.
STACK_AS_OF = "stack_as_of"
ODOO_SOURCE = "odoo_source"  # `branch` or `pinned`
# When a sync last found the stack current (ISO, UTC); a dated stack and one
# synced before story 8.5 have none.
SYNCED_AT = "synced_at"

# Some submodules are pinned with SSH URLs; this process reads them over
# HTTPS (never written into a config file).
_SSH_TO_HTTPS = ("url.https://github.com/.insteadOf", "git@github.com:")
_GIT_TIMEOUT = 3600


class StackError(RuntimeError):
    """The stack is missing, incomplete, or git failed (no URL or token in
    the message)."""


class StackInUse(StackError):
    """A review or another command uses the stack: it is not replaced."""


# --- the addons path ----------------------------------------------------------


def _submodules(gitmodules: Path) -> list[tuple[str, str]]:
    """(path, url) of each submodule, in the order of the file."""
    try:
        done = subprocess.run(
            [
                "git",
                "config",
                "--file",
                str(gitmodules),
                "--get-regexp",
                r"^submodule\.",
            ],
            capture_output=True,
            text=True,
            check=True,
            timeout=60,
            env=_git_env_minimal(),
        )
    except (OSError, subprocess.SubprocessError) as e:
        raise StackError(f"cannot read {gitmodules}") from e
    paths: dict[str, str] = {}
    urls: dict[str, str] = {}
    for line in done.stdout.splitlines():
        key, _, value = line.partition(" ")
        name, _, field = key.removeprefix("submodule.").rpartition(".")
        if field == "path":
            paths[name] = value
        elif field == "url":
            urls[name] = value
    return [(path, urls.get(name, "")) for name, path in paths.items()]


def _git_env_minimal() -> dict[str, str]:
    return {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "HOME": os.devnull,
    }


def _repo_of(url: str, org: str) -> str | None:
    """The repo name when `url` is a repo of `org` (HTTPS, SSH or relative
    to the parent, which lives in the org), else None."""
    url = url.strip().removesuffix("/").removesuffix(".git")
    if url.startswith("../"):
        owner, repo = org, url.removeprefix("../")
    else:
        m = re.match(r"^(?:https://github\.com/|git@github\.com:)([^/]+)/([^/]+)$", url)
        if m is None:
            return None
        owner, repo = m.groups()
    return repo if owner.lower() == org.lower() and "/" not in repo else None


CONTAINER_BASE = "/review/base"  # the read-only base checkout of the PR
CONTAINER_COMPANIONS = "/review/companions"  # <repo>/{head,base,merged} (E7)


def companion_tree(repo: str, tree: str) -> str:
    """Where a companion PR's tree is in the container (E7 contract C6):
    `head` (its head), `base` (its own base commit) or `merged` (its head
    merged into that base). A repo outside the stack has no `merged`."""
    if (
        tree not in session.COMPANION_TREES
        or not re.fullmatch(r"[A-Za-z0-9_.-]{1,100}", repo)
        or repo in (".", "..")
    ):
        raise ValueError("unknown companion tree")
    return f"{CONTAINER_COMPANIONS}/{repo}/{tree}"


@dataclass(frozen=True)
class Profile:
    """The trees Odoo sees for one code profile (E7 contract C6): repo name
    to container path, for the PR repo and each companion that may run.
    Every other repo stays at the stack's pin."""

    name: str
    trees: Mapping[str, str]


def profile(name: str, pr_repo: str, companions: Iterable[str] = ()) -> Profile:
    """The profile `name` (`session.PROFILES`) for a PR of `pr_repo` and
    the companions that may run (eligibility `run`, merged, in the stack;
    read-only, unmerged and outside-stack companions are never passed):

    | profile         | PR repo      | companion repos  |
    | pr              | /review/pr   | their `merged`   |
    | pr-only         | /review/pr   | their own `base` |
    | companions-only | /review/base | their `merged`   |
    | base            | /review/base | their own `base` |
    """
    if name not in session.PROFILES:
        raise ValueError("unknown profile")
    pr_side = name in (session.PR, session.PR_ONLY)
    companion_side = name in (session.PR, session.COMPANIONS_ONLY)
    trees = {pr_repo: CONTAINER_PR if pr_side else CONTAINER_BASE}
    for repo in companions:
        if repo == pr_repo or repo in trees:
            raise ValueError("a companion repo must differ from the PR's")
        trees[repo] = companion_tree(repo, "merged" if companion_side else "base")
    return Profile(name, trees)


def addons_path(cfg: Config, profile: Profile | str) -> str:
    """Odoo's addons_path as the container sees it: /stack/... entries, with
    the submodule of each repo the profile names replaced by its tree.

    Given a repo name instead of a Profile (`odoo-run`), that repo's
    submodule becomes /review/pr (the PR merged into its base)."""
    if isinstance(profile, str):
        trees = {profile: CONTAINER_PR} if profile else {}
    else:
        trees = dict(profile.trees)
    entries = [f"{CONTAINER_STACK}/{ODOO}/addons"]
    replaced: set[str] = set()
    root = Path(cfg.e2e.stack_dir)
    for parent in PARENTS:
        gitmodules = root / parent / ".gitmodules"
        if not gitmodules.is_file():
            raise StackError(f"{parent}/.gitmodules missing: run columba stack sync")
        for path, url in _submodules(gitmodules):
            repo = _repo_of(url, cfg.github.org)
            if repo is not None and repo in trees:
                entries.append(trees[repo])
                replaced.add(repo)
            else:
                entries.append(f"{CONTAINER_STACK}/{parent}/{path}")
    missing = sorted(set(trees) - replaced)
    if missing:
        raise StackError(f"{missing[0]} is not a submodule of the stack")
    return ",".join(entries)


def pr_in_stack(cfg: Config, pr_repo: str) -> tuple[Path, ...]:
    """The stack's pinned copies of the PR's repo (submodule directories on
    the host), which `addons_path` replaces: Odoo never sees them."""
    root = Path(cfg.e2e.stack_dir).resolve()
    found = []
    for parent in PARENTS:
        gitmodules = root / parent / ".gitmodules"
        if not gitmodules.is_file():
            continue
        for path, url in _submodules(gitmodules):
            if pr_repo and _repo_of(url, cfg.github.org) == pr_repo:
                found.append(root / parent / path)
    return tuple(found)


def nordic_addons_paths(cfg: Config) -> list[Path]:
    """Nordic uses Odoo core and the shared base without the Swiss addons."""
    root = Path(cfg.e2e.stack_dir)
    shared = root / PARENTS[0]
    gitmodules = shared / ".gitmodules"
    submodules = _submodules(gitmodules) if gitmodules.is_file() else []
    return [
        root / ODOO / "odoo" / "addons",
        root / ODOO / "addons",
        *(shared / path for path, _ in submodules),
        root / NORDIC,
    ]


# --- revisions ----------------------------------------------------------------


def record(cfg: Config) -> dict[str, str]:
    """The stack's whole revisions.json: each checkout's SHA and the sync's
    metadata."""
    path = Path(cfg.e2e.stack_dir) / REVISIONS
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        raise StackError(
            "revisions.json missing or invalid: run columba stack sync"
        ) from e
    if not isinstance(data, dict) or not all(
        isinstance(k, str) and isinstance(v, str) for k, v in data.items()
    ):
        raise StackError("revisions.json is not a map of strings to strings")
    return data


def revisions(cfg: Config) -> dict[str, str]:
    """Recorded checkout paths and their SHAs, excluding sync metadata."""
    data = record(cfg)
    for key in (ODOO_SOURCE, STACK_AS_OF, SYNCED_AT):
        data.pop(key, None)
    return data


def age_hours(cfg: Config, now: datetime | None = None) -> float | None:
    """Hours since a sync last found the stack current; None when unknown."""
    try:
        synced = datetime.fromisoformat(record(cfg)[SYNCED_AT])
        age = (now or datetime.now(UTC)) - synced
    except (StackError, KeyError, ValueError, TypeError):
        return None
    return max(0.0, age.total_seconds() / 3600)


def is_stale(cfg: Config) -> bool:
    age = age_hours(cfg)
    return age is None or age > cfg.e2e.stack_max_age_hours


def read_revisions(root: Path, git: Callable[..., str]) -> dict[str, str]:
    """The checked-out SHA of each tree and the SHA each parent pins for each
    of its submodules (its gitlinks)."""
    found = {
        repo: git(["-C", str(root / repo), "rev-parse", "HEAD"])
        for repo in (ODOO, NORDIC)
    }
    for parent in PARENTS:
        tree = root / parent
        found[parent] = git(["-C", str(tree), "rev-parse", "HEAD"])
        listing = git(["-C", str(tree), "ls-tree", "-r", "-z", "HEAD"])
        for entry in listing.split("\0"):
            meta, _, path = entry.partition("\t")
            fields = meta.split()
            if len(fields) == 3 and fields[0] == "160000":
                found[f"{parent}/{path}"] = fields[2]
    return found


# --- sync -----------------------------------------------------------------------


def _read_odoo_pin(state: Path) -> str | None:
    path = state / "stack-pins.yaml"
    try:
        # A SHA made up of decimal digits is still a string.
        data = yaml.load(path.read_text(encoding="utf-8"), Loader=yaml.BaseLoader)
    except FileNotFoundError:
        return None
    except (OSError, UnicodeError, yaml.YAMLError):
        raise StackError("cannot read stack-pins.yaml") from None
    pin = data.get(ODOO) if isinstance(data, dict) else None
    if not isinstance(pin, str) or not re.fullmatch(r"[0-9a-fA-F]{40}", pin):
        raise StackError("stack-pins.yaml requires a full 40-character Odoo commit SHA")
    return pin.lower()


def _scope(cfg: Config) -> dict:
    """Read-only contents of the CompassionCH repos the agents may read
    (`review.read_repos` lists the stack's)."""
    return {
        "repositories": review_scope(cfg)["repositories"],
        "permissions": {"contents": "read", "metadata": "read"},
    }


def _auth_env(env: dict[str, str], org: str, token: str) -> dict[str, str]:
    """The installation token as an HTTP header in git's environment config,
    sent only to the org's repos (never to OCA or odoo), never in argv, a
    URL or a file. SSH URLs are read over HTTPS for this process only."""
    basic = base64.b64encode(f"x-access-token:{token}".encode()).decode()
    return env | _config_env(
        [
            *_config_entries(env),
            (
                f"http.https://github.com/{org}/.extraHeader",
                f"Authorization: Basic {basic}",
            ),
            ("credential.helper", ""),
            _SSH_TO_HTTPS,
            # no cleanup left running in a tree that is about to move
            ("gc.autoDetach", "false"),
            ("maintenance.autoDetach", "false"),
            # a hard link has a new change time: still the same file
            ("core.checkStat", "minimal"),
            ("core.trustctime", "false"),
        ]
    )


def _run_git(env: dict[str, str]) -> Callable[..., str]:
    def git(args: list[str]) -> str:
        try:
            done = subprocess.run(
                ["git", *args],
                capture_output=True,
                text=True,
                check=True,
                timeout=_GIT_TIMEOUT,
                env=env,
            )
        except (OSError, subprocess.SubprocessError) as e:
            # git's output may name a URL: keep it out of the message.
            raise StackError(
                f"git {args[2] if args[:1] == ['-C'] else args[0]} failed"
            ) from e
        return done.stdout.strip()

    return git


def _sync_tree(git: Callable[..., str], dest: Path, url: str, branch: str) -> None:
    if not (dest / ".git").exists():
        git(
            [
                "clone",
                "--quiet",
                "--depth",
                "1",
                "--branch",
                branch,
                "--single-branch",
                "--no-tags",
                "--",
                url,
                str(dest),
            ]
        )
        return
    git(
        [
            "-C",
            str(dest),
            "fetch",
            "--quiet",
            "--depth",
            "1",
            "--no-tags",
            "origin",
            f"+refs/heads/{branch}:refs/remotes/origin/{branch}",
        ]
    )
    _checkout(git, dest, f"refs/remotes/origin/{branch}")


def _checkout(git: Callable[..., str], dest: Path, revision: str) -> None:
    git(["-C", str(dest), "checkout", "--quiet", "--force", "--detach", revision])


def _sync_pinned_odoo(
    git: Callable[..., str], dest: Path, branch: str, pin: str
) -> None:
    if not (dest / ".git").exists():
        git(["init", "--quiet", str(dest)])
    tree = ["-C", str(dest)]
    git([*tree, "config", "remote.origin.url", _ODOO_URL])
    with contextlib.suppress(StackError):
        git([*tree, "cat-file", "-e", f"{pin}^{{commit}}"])
        _checkout(git, dest, pin)  # the pin did not move: nothing to fetch
        return
    fetch = [*tree, "fetch", "--quiet", "--no-tags"]
    try:
        git([*fetch, "--depth", "1", "origin", pin])
    except StackError:
        # A remote that disallows fetching an unadvertised SHA may still
        # serve it as part of the branch history.
        shallow = git([*tree, "rev-parse", "--is-shallow-repository"]) == "true"
        depth = ["--unshallow"] if shallow else []
        git([*fetch, *depth, "origin", f"refs/heads/{branch}"])
    _checkout(git, dest, pin)


@contextlib.contextmanager
def using(cfg: Config) -> Iterator[None]:
    """Hold the stack as it is: no sync replaces it meanwhile. Waits for a
    replacement under way (two renames), and first undoes one that was
    killed between them."""
    root, _, old = _places(cfg)
    while True:
        with _lock(cfg, "stack.lock", fcntl.LOCK_SH):
            if root.exists() or not old.exists():
                yield
                return
        with _lock(cfg, "stack.lock", fcntl.LOCK_EX):
            _put_back(root, old)


def _places(cfg: Config) -> tuple[Path, Path, Path]:
    """The stack, the next one while a sync builds it, and the one it
    replaces."""
    root = Path(cfg.e2e.stack_dir).resolve()
    return (
        root,
        root.with_name(f".{root.name}.next"),
        root.with_name(f".{root.name}.old"),
    )


def _put_back(root: Path, old: Path) -> None:
    """Undo a replacement killed between its two renames. The caller holds
    the stack's lock alone."""
    if old.exists() and not root.exists():
        old.rename(root)


@contextlib.contextmanager
def _unused(cfg: Config) -> Iterator[None]:
    """Nobody uses the stack and nobody starts to. Raises StackInUse. A job
    still `running` counts, whoever runs it: its container may be up until
    its cleanup is confirmed."""
    try:
        with _lock(cfg, "stack.lock", fcntl.LOCK_EX | fcntl.LOCK_NB):
            if cfg.db_path.exists():
                with contextlib.closing(State(cfg.db_path).db) as db:
                    if db.execute(
                        "SELECT 1 FROM jobs WHERE state = 'running'"
                    ).fetchone():
                        raise StackInUse("a review is running: sync once it has ended")
            yield
    except BlockingIOError:
        raise StackInUse("the stack is in use: sync once it is free") from None


@contextlib.contextmanager
def _lock(cfg: Config, name: str, how: int) -> Iterator[None]:
    cfg.state_dir.mkdir(parents=True, exist_ok=True)
    with (cfg.state_dir / name).open("a") as lock:
        fcntl.flock(lock, how)  # closing releases it
        yield


def sync(cfg: Config, app, *, on_step: Callable[[str], None] = print) -> dict[str, str]:
    """Bring the Odoo stack and the Nordic 18.0 checkout to their branches'
    tips and return the recorded revisions. The next stack is built beside
    the current one, which it replaces only once complete and readable: a
    sync that fails leaves the current stack as it was. With nothing new,
    only the time is recorded. Raises StackInUse while something uses the
    stack."""
    pin = _read_odoo_pin(cfg.state_dir.resolve())
    with _renewing(cfg) as (root, staged, old):
        return _sync(cfg, app, pin, root, staged, old, on_step)


@contextlib.contextmanager
def _renewing(cfg: Config) -> Iterator[tuple[Path, Path, Path]]:
    """One sync at a time, and `_places` ready for it: a replacement that was
    killed is undone, and nothing is left of an earlier sync nor, at the end,
    of this one's next stack."""
    root, staged, old = _places(cfg)
    with contextlib.ExitStack() as held:
        try:
            held.enter_context(
                _lock(cfg, "stack-sync.lock", fcntl.LOCK_EX | fcntl.LOCK_NB)
            )
        except BlockingIOError:
            raise StackInUse("another stack sync is running") from None
        with _unused(cfg):
            _put_back(root, old)
        for left in (staged, old):
            if left.exists():
                shutil.rmtree(left)
        try:
            yield root, staged, old
        finally:
            shutil.rmtree(staged, ignore_errors=True)


def _sync(
    cfg: Config,
    app,
    pin: str | None,
    root: Path,
    staged: Path,
    old: Path,
    on_step: Callable[[str], None],
) -> dict[str, str]:
    base_env = _git_env(cfg.state_dir.resolve())
    token = app.mint(_scope(cfg))
    try:
        git = _run_git(_auth_env(base_env, cfg.github.org, token))
        if _current(cfg, git, root, pin):
            on_step("nothing new")
            found = record(cfg) | {SYNCED_AT: _stamp()}
            _write_json(root / REVISIONS, found)
            return found
        _copy_stack(root, staged)
        _fetch_stack(cfg, git, staged, pin, on_step)
    finally:
        app.revoke(token)
    git = _run_git(base_env)
    found = read_revisions(staged, git)
    if pin is not None and found[ODOO] != pin:
        raise StackError("the Odoo pin in stack-pins.yaml must identify a commit")
    if not _checked_out_at(git, staged, found):
        raise StackError("the synced stack is incomplete")
    found[ODOO_SOURCE] = "branch" if pin is None else "pinned"
    found[SYNCED_AT] = _stamp()
    _write_json(staged / REVISIONS, found)
    _readable(staged)
    with _unused(cfg):
        _replace(root, staged, old)
    shutil.rmtree(old, ignore_errors=True)  # else the next sync does
    return found


def _stamp() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def _replace(root: Path, staged: Path, old: Path) -> None:
    if root.exists():
        root.rename(old)
    try:
        staged.rename(root)
    except OSError:
        if old.exists():
            old.rename(root)
        raise


def _trees(cfg: Config) -> list[tuple[str, str, str]]:
    """(name, url, branch) of each tree that follows a branch, Odoo first."""
    org, branch = cfg.github.org, cfg.e2e.stack_branch
    return [
        (ODOO, _ODOO_URL, branch),
        (NORDIC, f"https://github.com/{org}/{NORDIC}.git", "18.0"),
        *((p, f"https://github.com/{org}/{p}.git", branch) for p in PARENTS),
    ]


def _current(cfg: Config, git: Callable[..., str], root: Path, pin: str | None) -> bool:
    """The stack is complete, and each tree is at its branch's tip or at its
    pin (the submodules follow their parents' commits)."""
    try:
        known, found = record(cfg), revisions(cfg)
        if not _checked_out_at(git, root, found):
            return False
    except StackError:
        return False
    if known.get(ODOO_SOURCE) != ("branch" if pin is None else "pinned"):
        return False
    for name, url, branch in _trees(cfg):
        if name == ODOO and pin is not None:
            tip = pin
        else:
            tip = git(["ls-remote", url, f"refs/heads/{branch}"]).split("\t")[0]
        if found.get(name) != tip:
            return False
    return True


def _checked_out_at(
    git: Callable[..., str], root: Path, found: Mapping[str, str]
) -> bool:
    return all(
        (root / path / ".git").exists()
        and git(["-C", str(root / path), "rev-parse", "HEAD"]) == sha
        for path, sha in found.items()
    )


def _copy_stack(root: Path, staged: Path) -> None:
    """The current stack in `staged`, for git to bring up to date. The
    checkouts' files and git's objects are hard links: git replaces such a
    file and never writes into it, so the current stack stays whole and the
    copy takes little disk. The rest of git's own files are copied."""
    for top, dirs, files in os.walk(root, followlinks=False):
        rel = Path(top).relative_to(root)
        (staged / rel).mkdir(parents=True)
        own = ".git" in rel.parts and "objects" not in rel.parts
        for name in list(dirs):
            if os.path.islink(os.path.join(top, name)):
                dirs.remove(name)
                files.append(name)
        for name in files:
            source, dest = os.path.join(top, name), staged / rel / name
            if own or name == ".git" or os.path.islink(source):
                shutil.copy2(source, dest, follow_symlinks=False)
            else:
                os.link(source, dest)
    staged.mkdir(parents=True, exist_ok=True)  # no stack yet


def _fetch_stack(
    cfg: Config,
    git: Callable[..., str],
    root: Path,
    pin: str | None,
    on_step: Callable[[str], None],
) -> None:
    for name, url, branch in _trees(cfg):
        tree = root / name
        if name == ODOO and pin is not None:
            on_step(f"{name} (pinned)")
            _sync_pinned_odoo(git, tree, branch, pin)
            continue
        also = " and its submodules" if name in PARENTS else ""
        on_step(f"{name} ({branch}){also}")
        _sync_tree(git, tree, url, branch)
        if name in PARENTS:
            git(["-C", str(tree), "submodule", "sync", "--quiet"])
            update = ["submodule", "update", "--quiet", "--init", "--force"]
            git(["-C", str(tree), *update, "--depth", "1", "--jobs", "8"])


def _write_json(path: Path, data: dict[str, str]) -> None:
    with tempfile.NamedTemporaryFile(
        "w", encoding="utf-8", dir=path.parent, delete=False
    ) as f:
        json.dump(data, f, indent=2, sort_keys=True)
        f.write("\n")
    os.chmod(f.name, 0o644)
    os.replace(f.name, path)


def _readable(root: Path) -> None:
    """The container's uid reads the whole stack (never following links)."""
    for top, _dirs, files in os.walk(root, followlinks=False):
        _add_bits(top, 0o755)
        for name in files:
            _add_bits(os.path.join(top, name), 0o644)


# --- a replay's dated stack ---------------------------------------------------

# The depths a tree's history is fetched at, one after the other, until it
# reaches the date; then the whole history. (`--shallow-since` is not used:
# on a history with merges git cannot deepen it afterwards.)
_DEPTHS = (200, 1000, 5000)


def dated(
    cfg: Config, when: datetime, dest: Path, git: Callable[..., str]
) -> dict[str, str]:
    """A replay's stack in `dest`, as of `when` (the reviewed commit's
    committer date): each tree of `cfg.e2e.stack_dir` at its last commit on
    the stack's branch at or before `when` (`git rev-list -1 --before`),
    each submodule at its parent's gitlink at that commit. A pinned Odoo
    stays at its pin (production's, not a branch's). The synced stack is
    only read: each tree's history is fetched into a git directory of
    `dest`'s own, which borrows the stack's objects and is removed once the
    trees are written; the trees hold no `.git`, so nothing later than
    `when` is in them. A tree at the commit the stack holds is linked from
    it, not copied. `git` runs git with the remotes' credentials. Writes and
    returns the dated revisions (`revisions.json`, with `stack_as_of`).
    Raises StackError."""
    root = Path(cfg.e2e.stack_dir).resolve()
    try:
        synced = json.loads((root / REVISIONS).read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        raise StackError(
            "revisions.json missing or invalid: run columba stack sync"
        ) from e
    if not isinstance(synced, dict):
        raise StackError("revisions.json is not a map of strings to strings")
    dest.mkdir(parents=True, mode=0o755)
    scratch = dest.parent / f".{dest.name}-git"
    shutil.rmtree(scratch, ignore_errors=True)
    scratch.mkdir(mode=0o700)
    branch = cfg.e2e.stack_branch
    found: dict[str, str] = {}
    try:
        trees = [(ODOO, None if synced.get("odoo_source") == "pinned" else branch)]
        trees += [(NORDIC, "18.0"), *((parent, branch) for parent in PARENTS)]
        for name, on in trees:
            source = root / name
            gd = _borrow(git, scratch / f"{name}.git", source)
            if on is None:
                sha = git(["--git-dir", str(gd), "rev-parse", "HEAD^{commit}"])
            else:
                sha = _as_of(git, gd, source, on, when)
            found[name] = sha
            if name in PARENTS:
                _write_tree(git, gd, sha, dest / name, None)
                found |= _dated_submodules(
                    git, cfg, gd, sha, source, dest / name, scratch, name
                )
            else:
                _write_tree(git, gd, sha, dest / name, source)
    finally:
        shutil.rmtree(scratch, ignore_errors=True)
    found["odoo_source"] = str(synced.get("odoo_source", "branch"))
    found[STACK_AS_OF] = when.isoformat()
    _write_json(dest / REVISIONS, found)
    _readable(dest)
    return found


def _source_git_dir(git: Callable[..., str], tree: Path) -> Path | None:
    """The git directory of a checkout of the synced stack, None when the
    stack does not hold it."""
    if not (tree / ".git").exists():
        return None
    return Path(git(["-C", str(tree), "rev-parse", "--absolute-git-dir"]))


def _borrow(
    git: Callable[..., str], gd: Path, source: Path, url: str | None = None
) -> Path:
    """A bare git directory that reads `source`'s objects (alternates) and
    shares its shallow boundary, with `source`'s remote (or `url`) as
    origin. Nothing is written into `source`."""
    git(["init", "--quiet", "--bare", str(gd)])
    own = _source_git_dir(git, source)
    if own is not None:
        objects = (own / "objects").resolve()
        (gd / "objects" / "info" / "alternates").write_text(f"{objects}\n")
        if (own / "shallow").is_file():
            shutil.copyfile(own / "shallow", gd / "shallow")
        head = git(["--git-dir", str(own), "rev-parse", "HEAD"])
        git(["--git-dir", str(gd), "update-ref", "--no-deref", "HEAD", head])
        if url is None:
            url = git(["--git-dir", str(own), "config", "--get", "remote.origin.url"])
    if not url:
        raise StackError(f"{source.name}: no remote to date it from")
    git(["--git-dir", str(gd), "config", "remote.origin.url", url])
    return gd


def _commit_time(git: Callable[..., str], gd: Path, rev: str) -> int:
    stamp = git(["--git-dir", str(gd), "log", "-1", "--format=%ct", rev])
    if not stamp.isdigit():
        raise StackError("git log failed")
    return int(stamp)


def _as_of(
    git: Callable[..., str], gd: Path, source: Path, branch: str, when: datetime
) -> str:
    """The last commit of `branch` at or before `when`, on its first-parent
    line: a side branch's commit dated before `when` but merged after it was
    not yet on the branch. When the stack's own commit (the branch's tip
    at the sync) is not later, it is that one and nothing is fetched."""
    stamp = int(when.timestamp())
    if (
        _source_git_dir(git, source) is not None
        and _commit_time(git, gd, "HEAD") <= stamp
    ):
        return git(["--git-dir", str(gd), "rev-parse", "HEAD^{commit}"])
    # The history comes into `gd` alone, which stops borrowing the
    # stack's shallow boundary first: git cannot deepen across it.
    (gd / "objects" / "info" / "alternates").unlink(missing_ok=True)
    (gd / "shallow").unlink(missing_ok=True)
    git(["--git-dir", str(gd), "symbolic-ref", "HEAD", "refs/heads/unborn"])
    ref = f"refs/remotes/origin/{branch}"
    fetch = ["--git-dir", str(gd), "fetch", "--quiet", "--no-tags"]
    before = ["--git-dir", str(gd), "rev-list", "-1", "--first-parent"]
    before += [f"--before=@{stamp}", ref]
    for depth in (*(f"--depth={d}" for d in _DEPTHS), "--unshallow"):
        git([*fetch, depth, "origin", f"+refs/heads/{branch}:{ref}"])
        sha = git(before)
        if sha:
            return sha
        shallow = git(["--git-dir", str(gd), "rev-parse", "--is-shallow-repository"])
        if shallow != "true":
            break
    raise StackError(f"{source.name}: no commit of {branch} at or before {when}")


def _write_tree(
    git: Callable[..., str], gd: Path, sha: str, dest: Path, source: Path | None
) -> None:
    """The files of commit `sha` in `dest`, without `.git`: hard links to
    `source`'s checkout when it holds that very commit (a tree that has not
    moved), else a checkout from `gd`."""
    if source is not None and _checked_out(git, source) == sha:
        try:
            _link_tree(source, dest)
            return
        except OSError:  # another file system: check it out instead
            shutil.rmtree(dest, ignore_errors=True)
    dest.mkdir(parents=True, exist_ok=True)
    work = ["--git-dir", str(gd), "--work-tree", str(dest)]
    git([*work, "checkout", "--quiet", "--force", "--detach", sha])


def _checked_out(git: Callable[..., str], tree: Path) -> str | None:
    if _source_git_dir(git, tree) is None:
        return None
    return git(["-C", str(tree), "rev-parse", "HEAD"])


def _link_tree(source: Path, dest: Path) -> None:
    """`source`'s files hard-linked into `dest` (links copied as links),
    its top-level `.git` left out. The dated stack is never written: it is
    read here and mounted read-only."""
    for top, dirs, files in os.walk(source, followlinks=False):
        rel = Path(top).relative_to(source)
        if rel == Path("."):
            dirs[:] = [d for d in dirs if d != ".git"]
            files = [f for f in files if f != ".git"]
        (dest / rel).mkdir(parents=True, exist_ok=True)
        for name in list(dirs):
            if os.path.islink(os.path.join(top, name)):
                dirs.remove(name)
                files.append(name)
        for name in files:
            src = os.path.join(top, name)
            if os.path.islink(src):
                os.symlink(os.readlink(src), dest / rel / name)
            else:
                os.link(src, dest / rel / name)


def _dated_submodules(
    git: Callable[..., str],
    cfg: Config,
    gd: Path,
    sha: str,
    source: Path,
    dest: Path,
    scratch: Path,
    parent: str,
) -> dict[str, str]:
    """Each submodule of the parent's commit `sha` at its gitlink, in
    `dest`; fetched by SHA when the stack does not hold that commit."""
    urls = (
        dict(_submodules(dest / ".gitmodules"))
        if (dest / ".gitmodules").is_file()
        else {}
    )
    parent_url = git(["--git-dir", str(gd), "config", "--get", "remote.origin.url"])
    found: dict[str, str] = {}
    listing = git(["--git-dir", str(gd), "ls-tree", "-r", "-z", sha])
    gitlinks = []
    for entry in listing.split("\0"):
        meta, _, path = entry.partition("\t")
        fields = meta.split()
        if len(fields) == 3 and fields[0] == "160000":
            gitlinks.append((path, fields[2]))
    for i, (path, pinned) in enumerate(gitlinks):
        url = _absolute_url(urls.get(path, ""), parent_url)
        sub_source = source / path
        sub_gd = _borrow(git, scratch / f"{parent}-{i}.git", sub_source, url)
        have = ["--git-dir", str(sub_gd), "cat-file", "-e", f"{pinned}^{{commit}}"]
        try:
            git(have)
        except StackError:
            fetch = ["--git-dir", str(sub_gd), "fetch", "--quiet", "--no-tags"]
            git([*fetch, "--depth", "1", "origin", pinned])
        target = dest / path
        if target.is_dir():
            target.rmdir()  # the empty directory of the gitlink
        _write_tree(git, sub_gd, pinned, target, sub_source)
        found[f"{parent}/{path}"] = pinned
    return found


def _absolute_url(url: str, parent_url: str) -> str:
    """A submodule's URL, a relative one (`../repo`) resolved against its
    parent's remote."""
    if not url.startswith("../"):
        return url
    base = parent_url.rstrip("/")
    while url.startswith("../"):
        url = url.removeprefix("../")
        base = base.rsplit("/", 1)[0]
    return f"{base}/{url}"
