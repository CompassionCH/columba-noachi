"""Columba's own checkout of the team's rules plugins (story 9.2, ADR 0008).

`<state_dir>/toolkit/` holds a clone of `review.plugins_repo`, a public
repository of the org, and a `revisions.json` with its commit. It is kept as
the Odoo stack is (`stack.py`): refreshed at the same age, when no review
runs, the next checkout built beside the current one and put in its place
once it is complete. A review gets its own copy of the plugins at its first
launch (`give`) and keeps it through its resumes.

A plugin brings skills and agents, nothing else: one with hooks, MCP
servers, settings or any other component is refused.
"""

from __future__ import annotations

import json
import re
import shutil
from dataclasses import replace
from pathlib import Path

import yaml

from columba.config import Config
from columba.controller import stack
from columba.controller.companions import remote_url
from columba.controller.launcher import _git_env

COMMIT = "commit"
# A plugin's entries and the keys of its plugin.json. Claude Code gains new
# kinds of components, so what is not listed here is refused.
_ENTRIES = {".claude-plugin", "skills", "agents", "LICENSE"}
_MANIFEST = {
    "$schema",
    "name",
    "displayName",
    "version",
    "description",
    "author",
    "homepage",
    "repository",
    "license",
    "keywords",
    "dependencies",
    "skills",
    "agents",
}
# The front matter fields of an agent or a skill that start something of
# their own: the hooks of a skill; a plugin's agent has both ignored today.
_FRONT_MATTER_REFUSED = ("hooks", "mcpServers")
# What the orchestrator's prompt names of each plugin.
USED = {
    "code-rules": (
        "agents/rules-reviewer.md",
        "skills/rules/SKILL.md",
        "skills/adr/SKILL.md",
    ),
    "odoo-rules": ("skills/rules/SKILL.md",),
}


def _as_stack(cfg: Config) -> Config:
    """The checkout in the stack's place, for `stack.py`'s functions."""
    place = cfg.state_dir / "toolkit"
    return replace(cfg, e2e=replace(cfg.e2e, stack_dir=place))


def is_stale(cfg: Config) -> bool:
    return bool(cfg.review.plugins) and stack.is_stale(_as_stack(cfg))


def sync(cfg: Config) -> str:
    """Clone the toolkit again and put it in the current checkout's place;
    returns its commit. When anything fails, a refused plugin included, the
    current checkout stays. Raises StackInUse while a review runs."""
    at = _as_stack(cfg)
    git = stack._run_git(_git_env(cfg.state_dir.resolve()))
    with stack._renewing(at) as (root, staged, old):
        staged.mkdir()
        clone = staged / cfg.review.plugins_repo
        url = remote_url(cfg.github.org, cfg.review.plugins_repo)
        git(["clone", "--quiet", "--depth", "1", "--no-tags", "--", url, str(clone)])
        _checked(cfg, staged)
        commit = git(["-C", str(clone), "rev-parse", "HEAD"])
        found = {COMMIT: commit, stack.SYNCED_AT: stack._stamp()}
        stack._write_json(staged / stack.REVISIONS, found)
        with stack._unused(at):
            stack._replace(root, staged, old)
    shutil.rmtree(old, ignore_errors=True)
    return commit


def give(cfg: Config, dest: Path) -> None:
    """A review's own copy of the plugins, with the commit they are from.
    The caller holds the stack, so no sync replaces the checkout meanwhile.
    Raises StackError without a checkout or when a plugin is refused."""
    if not cfg.review.plugins:
        return
    at = _as_stack(cfg)
    stack.record(at)  # a complete checkout
    found = _checked(cfg, at.e2e.stack_dir)
    dest.mkdir(mode=0o755)
    for plugin in found:
        shutil.copytree(plugin, dest / plugin.name, symlinks=True)
    shutil.copy(at.e2e.stack_dir / stack.REVISIONS, dest / stack.REVISIONS)


def given(dest: Path) -> tuple[list[str], str | None]:
    """The plugins of a review's copy and their commit."""
    if not dest.is_dir():
        return [], None
    commit = json.loads((dest / stack.REVISIONS).read_text(encoding="utf-8"))[COMMIT]
    return sorted(p.name for p in dest.iterdir() if p.is_dir()), commit


def _checked(cfg: Config, root: Path) -> list[Path]:
    """The configured plugins in the checkout at `root`, each with what the
    prompt names, skills and agents only, and no symbolic link: in the
    review's container one could make the PR's files pass for the team's
    rules."""
    home = root / cfg.review.plugins_repo / "plugins"
    found = [home / name for name in cfg.review.plugins]
    inside = (path for plugin in found for path in plugin.rglob("*"))
    for path in (home, *found, *inside):
        if path.is_symlink():
            raise stack.StackError(
                f"the toolkit's {path.relative_to(home.parent)} is a symbolic link"
            )
    for plugin in found:
        name = plugin.name
        for file in USED.get(name, ()):
            if not (plugin / file).is_file():
                raise stack.StackError(f"the toolkit has no {name}/{file}")
        try:
            manifest = json.loads(
                (plugin / ".claude-plugin" / "plugin.json").read_text(encoding="utf-8")
            )
            entries = {p.name for p in plugin.iterdir() if p.suffix != ".md"}
        except (OSError, ValueError) as e:
            raise stack.StackError(f"the toolkit has no plugin {name}") from e
        refused = sorted((entries - _ENTRIES) | (set(manifest) - _MANIFEST))
        if refused:
            raise stack.StackError(
                f"plugin {name} brings more than skills and agents:"
                f" {', '.join(refused)}"
            )
        for path in sorted(plugin.rglob("*.md")):
            where = path.relative_to(home)
            try:
                fields = _front_matter(path.read_text(encoding="utf-8"))
            except (OSError, ValueError, yaml.YAMLError) as e:
                raise stack.StackError(f"{where}: unreadable front matter") from e
            refused = [field for field in _FRONT_MATTER_REFUSED if field in fields]
            if refused:
                raise stack.StackError(f"{where} declares {', '.join(refused)}")
    return found


def _front_matter(text: str) -> dict:
    """The YAML between the `---` lines that open an agent or a skill."""
    found = re.match(r"---[ \t]*\n(.*?)^---", text, re.DOTALL | re.MULTILINE)
    data = yaml.safe_load(found[1]) if found else None
    return data if isinstance(data, dict) else {}
