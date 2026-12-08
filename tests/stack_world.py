"""A small synced stack with real git, for a replay's dated stack.

Remotes with full history (`file://`), and a stack cloned from them the way
`columba stack sync` clones it (depth 1, submodules depth 1). The PR's repo
`site` is a submodule of the first parent: its `old` commit is pinned at
T1, its `fix` at T3. A replay dated T2 must see `old` only.
"""

from __future__ import annotations

import json
import os
import subprocess
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from columba.controller import stack

T0 = datetime(2026, 9, 1, 12, 0, tzinfo=UTC)
T1 = datetime(2026, 11, 1, 12, 0, tzinfo=UTC)
T2 = datetime(2026, 11, 10, 12, 0, tzinfo=UTC)  # the reviewed commit's date
T3 = datetime(2026, 11, 20, 12, 0, tzinfo=UTC)
BRANCH = "18.0"


def git(*args: str, cwd: Path | None = None, when: datetime | None = None) -> str:
    env = {
        "PATH": os.environ["PATH"],
        "HOME": os.devnull,
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
    }
    if when is not None:
        stamp = f"@{int(when.timestamp())} +0000"
        env |= {"GIT_AUTHOR_DATE": stamp, "GIT_COMMITTER_DATE": stamp}
    done = subprocess.run(
        [
            "git",
            "-c",
            "user.name=t",
            "-c",
            "user.email=t@example.com",
            "-c",
            "protocol.file.allow=always",
            "-c",
            "init.defaultBranch=18.0",
            *args,
        ],
        cwd=cwd,
        env=env,
        check=True,
        capture_output=True,
        text=True,
    )
    return done.stdout.strip()


@dataclass
class World:
    root: Path  # the synced stack (e2e.stack_dir)
    remotes: Path
    old: str  # site's commit pinned at T1
    fix: str  # site's commit pinned at T3, the stack's today
    p1: str  # the first parent at T1
    p2: str  # the first parent at T3
    nordic_t0: str  # Nordic's 18.0 at T2 (a side branch merged at T3)
    side: str  # that side branch's commit, dated T1


def _commit(work: Path, when: datetime, files: dict[str, str], msg: str) -> str:
    for name, text in files.items():
        (work / name).parent.mkdir(parents=True, exist_ok=True)
        (work / name).write_text(text)
    # only these files: `add -A` would drop the gitlinks (no checkout)
    extra = [".gitmodules"] if (work / ".gitmodules").is_file() else []
    git("add", "--", *files, *extra, cwd=work)
    git("commit", "-q", "--allow-empty", "-m", msg, cwd=work, when=when)
    return git("rev-parse", "HEAD", cwd=work)


def _publish(work: Path, bare: Path) -> str:
    git("init", "-q", "--bare", str(bare))
    git("config", "uploadpack.allowAnySHA1InWant", "true", cwd=bare)
    git("push", "-q", str(bare), f"HEAD:refs/heads/{BRANCH}", cwd=work)
    return f"file://{bare}"


def _repo(remotes: Path, name: str, commits: list[tuple[datetime, dict]]) -> str:
    work = remotes / "work" / name
    git("init", "-q", str(work))
    for when, files in commits:
        _commit(work, when, files, f"{name} at {when:%Y-%m-%d}")
    return _publish(work, remotes / f"{name}.git")


def build(tmp: Path, *, t1: datetime = T1) -> World:
    remotes = tmp / "remotes"
    remotes.mkdir(parents=True)
    site_url = _repo(
        remotes, "site", [(t1, {"models.py": "old\n"}), (T3, {"models.py": "fixed\n"})]
    )
    site = remotes / "work" / "site"
    old = git("rev-parse", "HEAD~1", cwd=site)
    fix = git("rev-parse", "HEAD", cwd=site)
    web_url = _repo(remotes, "web", [(T0, {"web_x/__init__.py": "web\n"})])
    web = git("rev-parse", "HEAD", cwd=remotes / "work" / "web")
    odoo_url = _repo(remotes, stack.ODOO, [(T0, {"addons/base/x.py": "odoo\n"})])
    nordic_url = _repo(remotes, stack.NORDIC, [(T0, {"nordic.txt": "nordic\n"})])
    nordic = remotes / "work" / stack.NORDIC
    nordic_t0 = git("rev-parse", "HEAD", cwd=nordic)
    # A side branch dated T1, merged into 18.0 only at T3: at T2 the branch
    # still held nordic_t0.
    git("checkout", "-q", "-b", "side", cwd=nordic)
    side = _commit(nordic, T1, {"nordic.txt": "side\n"}, "side at T1")
    git("checkout", "-q", BRANCH, cwd=nordic)
    git("merge", "-q", "--no-ff", "-m", "merge side", "side", cwd=nordic, when=T3)
    git("push", "-q", "-f", nordic_url, f"HEAD:refs/heads/{BRANCH}", cwd=nordic)

    base = remotes / "work" / stack.PARENTS[0]
    git("init", "-q", str(base))
    (base / ".gitmodules").write_text(
        f'[submodule "web"]\n\tpath = web\n\turl = {web_url}\n'
        f'[submodule "compassion-website"]\n\tpath = compassion-website\n'
        f"\turl = {site_url}\n"
    )
    git("update-index", "--add", "--cacheinfo", f"160000,{web},web", cwd=base)
    pin = ["update-index", "--add", "--cacheinfo"]
    git(*pin, f"160000,{old},compassion-website", cwd=base)
    p1 = _commit(base, t1, {"parent.txt": "p1\n"}, "pin old")
    git(*pin, f"160000,{fix},compassion-website", cwd=base)
    p2 = _commit(base, T3, {"parent.txt": "p2\n"}, "pin fix")
    base_url = _publish(base, remotes / f"{stack.PARENTS[0]}.git")
    swiss = remotes / "work" / stack.PARENTS[1]
    git("init", "-q", str(swiss))
    (swiss / ".gitmodules").write_text(
        f'[submodule "web"]\n\tpath = web\n\turl = {web_url}\n'
    )
    git("update-index", "--add", "--cacheinfo", f"160000,{web},web", cwd=swiss)
    _commit(swiss, T0, {"swiss.txt": "swiss\n"}, "swiss")
    swiss_url = _publish(swiss, remotes / f"{stack.PARENTS[1]}.git")

    root = tmp / "stack"
    root.mkdir()
    for name, url in (
        (stack.ODOO, odoo_url),
        (stack.NORDIC, nordic_url),
        (stack.PARENTS[0], base_url),
        (stack.PARENTS[1], swiss_url),
    ):
        clone = ["clone", "-q", "--depth", "1", "--branch", BRANCH, "--no-tags"]
        git(*clone, url, str(root / name))
    for parent in stack.PARENTS:
        update = ["submodule", "update", "-q", "--init", "--depth", "1"]
        git(*update, cwd=root / parent)
    found = stack.read_revisions(root, lambda args: git(*args))
    found["odoo_source"] = "pinned"
    (root / stack.REVISIONS).write_text(json.dumps(found))
    return World(root, remotes, old, fix, p1, p2, nordic_t0, side)


def snapshot(root: Path) -> dict[str, tuple[int, int]]:
    """Every path under the synced stack with its size and mtime: proof
    that dating it wrote nothing there."""
    found = {}
    for top, dirs, files in os.walk(root):
        for name in dirs + files:
            path = Path(top, name)
            info = path.lstat()
            found[str(path.relative_to(root))] = (info.st_size, info.st_mtime_ns)
    return found
