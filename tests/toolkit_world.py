"""A small toolkit repository with real git (story 9.2): two rules plugins
and one, `ticket`, that brings hooks."""

from __future__ import annotations

import dataclasses
import json
from pathlib import Path

from columba.controller import plugins
from tests.stack_world import git

FILES = {
    "code-rules/agents/rules-reviewer.md": "---\nname: rules-reviewer\n---\nReview.\n",
    "code-rules/skills/rules/SKILL.md": "rules\n",
    "code-rules/skills/adr/SKILL.md": "adr\n",
    "code-rules/NOTICE.md": "notice\n",
    "odoo-rules/skills/rules/SKILL.md": "odoo rules\n",
    "ticket/skills/ticket/SKILL.md": "ticket\n",
    "ticket/hooks/hooks.json": "{}\n",
}


class Toolkit:
    """The remote, and `cfg` with the two rules plugins configured."""

    def __init__(self, cfg, tmp_path: Path, monkeypatch):
        self.work = tmp_path / "toolkit-remote"
        review = dataclasses.replace(cfg.review, plugins=("code-rules", "odoo-rules"))
        self.cfg = dataclasses.replace(cfg, state_dir=tmp_path / "state", review=review)
        self.cfg.state_dir.mkdir(exist_ok=True)
        git("init", "-q", "-b", "main", str(self.work))
        for name in ("code-rules", "odoo-rules", "ticket"):
            self.write(f"{name}/.claude-plugin/plugin.json", json.dumps({"name": name}))
        for path, text in FILES.items():
            self.write(path, text)
        self.push()
        monkeypatch.setattr(
            plugins, "remote_url", lambda org, repo: f"file://{self.work}"
        )

    def write(self, path: str, text: str) -> None:
        file = self.work / "plugins" / path
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(text)

    def push(self) -> str:
        git("add", ".", cwd=self.work)
        git("commit", "-q", "-m", "change", cwd=self.work)
        return git("rev-parse", "HEAD", cwd=self.work)

    def rules(self) -> str:
        """The rules in Columba's checkout."""
        clone = self.cfg.state_dir / "toolkit" / self.cfg.review.plugins_repo
        return (clone / "plugins/code-rules/skills/rules/SKILL.md").read_text()
