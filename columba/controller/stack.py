"""Columba's own checkout of the Odoo stack (story 2.2).

The E2E trees in `cfg.e2e.stack_dir`: `odoo/` (odoo/odoo) and the two parent
repos `addons-compassion-base` and `addons-compassion-switzerland`, whose
immediate subfolders are git submodules, each one `addons_path` entry. The
review container sees the stack read-only at `/stack`. The Nordic checkout
is also available for the controller's manifest inventory (story 3.5).
"""

from __future__ import annotations

import base64
import json
import os
import re
import subprocess
import tempfile
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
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

CONTAINER_STACK = "/stack"
CONTAINER_PR = "/review/pr"  # the read-only checkout of the PR's head (2.3)
ODOO = "odoo"
_ODOO_URL = "https://github.com/odoo/odoo.git"
PARENTS = ("addons-compassion-base", "addons-compassion-switzerland")
NORDIC = "compassion-nordic"
REVISIONS = "revisions.json"

# Some submodules are pinned with SSH URLs; this process reads them over
# HTTPS (never written into a config file).
_SSH_TO_HTTPS = ("url.https://github.com/.insteadOf", "git@github.com:")
_GIT_TIMEOUT = 3600


class StackError(RuntimeError):
    """The stack is missing, incomplete, or git failed (no URL or token in
    the message)."""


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

    Given a repo name instead of a Profile (phase B and `odoo-run` until
    story 7.8), that repo's submodule becomes /review/pr (the PR merged
    into its base), as before E7."""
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


def revisions(cfg: Config) -> dict[str, str]:
    """Recorded checkout paths and their SHAs, excluding sync metadata."""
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
    data.pop("odoo_source", None)
    return data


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


def sync(cfg: Config, app, *, on_step: Callable[[str], None] = print) -> dict[str, str]:
    """Sync the Odoo stack and the Nordic 18.0 checkout, then record revisions."""
    state = cfg.state_dir.resolve()
    pin = _read_odoo_pin(state)
    root = Path(cfg.e2e.stack_dir).resolve()
    root.mkdir(parents=True, exist_ok=True)
    branch = cfg.e2e.stack_branch
    org = cfg.github.org
    state.mkdir(parents=True, exist_ok=True)
    base_env = _git_env(state)
    # Until this sync completes, the stack has no recorded revisions.
    (root / REVISIONS).unlink(missing_ok=True)
    token = app.mint(_scope(cfg))
    try:
        git = _run_git(_auth_env(base_env, org, token))
        if pin is None:
            on_step(f"{ODOO} ({branch})")
            _sync_tree(git, root / ODOO, _ODOO_URL, branch)
        else:
            on_step(f"{ODOO} (pinned)")
            _sync_pinned_odoo(git, root / ODOO, branch, pin)
        on_step(f"{NORDIC} (18.0)")
        _sync_tree(git, root / NORDIC, f"https://github.com/{org}/{NORDIC}.git", "18.0")
        for parent in PARENTS:
            on_step(f"{parent} ({branch}) and its submodules")
            tree = root / parent
            _sync_tree(git, tree, f"https://github.com/{org}/{parent}.git", branch)
            git(["-C", str(tree), "submodule", "sync", "--quiet"])
            git(
                [
                    "-C",
                    str(tree),
                    "submodule",
                    "update",
                    "--quiet",
                    "--init",
                    "--force",
                    "--depth",
                    "1",
                    "--jobs",
                    "8",
                ]
            )
    finally:
        app.revoke(token)
    found = read_revisions(root, _run_git(base_env))
    if pin is not None and found[ODOO] != pin:
        raise StackError("the Odoo pin in stack-pins.yaml must identify a commit")
    found["odoo_source"] = "branch" if pin is None else "pinned"
    _write_json(root / REVISIONS, found)
    _readable(root)
    return found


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
