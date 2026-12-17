"""Story 9.2 end to end (`pytest -m e2e -s`): the team's real rules plugins
in the review image. Claude Code starts with the review's own options in a
container without network and lists what it loaded: no model call, and none
possible.

Clones the public toolkit (network needed) and runs the review image
(COLUMBA_TEST_IMAGE, default `columba-review:dev`).
"""

from __future__ import annotations

import dataclasses
import json
import os
import subprocess
from pathlib import Path

import pytest

from columba import config
from columba.controller import launcher, plugins
from columba.controller.stack import StackError

pytestmark = pytest.mark.e2e

IMAGE = os.environ.get("COLUMBA_TEST_IMAGE", "columba-review:dev")
LIST_LOADED = """
import asyncio, json, sys
from pathlib import Path
from claude_agent_sdk import ClaudeSDKClient
from columba import runner

async def main():
    review = Path("/tmp/review")
    for name in ("out", "session"):
        (review / name).mkdir(parents=True)
    job = runner.Job(
        review_id="r", owner="o", repo="r", pr=1, title="t", base_ref="b",
        base_sha="0" * 40, head_sha="1" * 40, model="claude-opus-5-5",
        background_model="claude-haiku-5-5", retention_days=1,
        plugin_dirs=tuple(sys.argv[1:]),
    )
    options = runner.build_options(job, runner.Paths(review=review), context7=False)
    async with ClaudeSDKClient(options) as client:
        info = await client.get_server_info()
    names = {k: [x["name"] for x in info[k]] for k in ("commands", "agents")}
    print(json.dumps(names))

asyncio.run(main())
"""


def test_the_image_loads_the_rules_plugins(tmp_path):
    found = subprocess.run(["docker", "image", "inspect", IMAGE], capture_output=True)
    if found.returncode:
        pytest.skip(f"no image {IMAGE}")
    cfg = dataclasses.replace(
        config.load("config/columba.yaml"), state_dir=tmp_path / "state"
    )
    cfg.state_dir.mkdir()
    try:
        plugins.sync(cfg)
    except StackError as e:
        if "git clone" in str(e):
            pytest.skip("the toolkit cannot be cloned")
        raise
    given = tmp_path / "plugins"
    plugins.give(cfg, given)
    names, _ = plugins.given(given)
    # the folders the orchestrator gives to rules-reviewer
    for skill in ("code-rules/skills/rules", "code-rules/skills/adr"):
        assert (given / skill / "SKILL.md").is_file()
    assert (given / "odoo-rules/skills/rules/SKILL.md").is_file()
    mounts = [(given, launcher.PLUGINS_DIR), (launcher.AGENTS_DIR, "/columba/agents")]
    done = subprocess.run(
        [
            *("docker", "run", "--rm", "--platform", "linux/amd64"),
            *("--network", "none"),
            *("-e", "ANTHROPIC_BASE_URL=http://127.0.0.1:9"),
            *("-e", "ANTHROPIC_AUTH_TOKEN=none"),
            *(a for s, t in mounts for a in ("-v", f"{Path(s).resolve()}:{t}:ro")),
            *(IMAGE, "python", "-c", LIST_LOADED),
            *(f"{launcher.PLUGINS_DIR}/{name}" for name in names),
        ],
        capture_output=True,
        text=True,
        timeout=300,
    )
    assert done.returncode == 0, done.stderr[-2000:]
    loaded = json.loads(done.stdout.splitlines()[-1])
    assert "code-rules:rules-reviewer" in loaded["agents"]
    assert {"code-rules:rules", "odoo-rules:rules"} <= set(loaded["commands"])
