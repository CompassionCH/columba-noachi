"""Story 7.3 end to end (`pytest -m e2e -s`, the story's t73 test): the
companions of the two replays that showed why they matter, found and
checked out through Columba's own GitHub App code path, read-only (GitHub
reads only, never a write), into a temporary state directory.

- compassion-website#442 at 99dbff8db1: CompassionCH/compassion-accounting#298
  at its matching commit 00a6894;
- compassion-website#443 at 4903d9cba4: CompassionCH/tools#31 at bd305daa,
  a repo outside the stack (`head` and `base` only).

Skips without the GitHub App key.
"""

from __future__ import annotations

import dataclasses

import httpx
import pytest

from columba import config
from columba.controller import companions, launcher, replay
from columba.controller.eligibility import read_roster
from columba.controller.github import (
    GitHubApp,
    Role,
    SecretFileError,
    new_http_client,
)

pytestmark = pytest.mark.e2e

REPO = "compassion-website"
CASES = [
    # (PR, reviewed commit, companion repo, its number, its matching commit)
    (442, "99dbff8db1", "compassion-accounting", 298, "00a6894"),
    (443, "4903d9cba4", "tools", 31, "bd305daa"),
]


@pytest.fixture(scope="module")
def cfg(tmp_path_factory):
    base = config.load("config/columba.yaml")
    return dataclasses.replace(base, state_dir=tmp_path_factory.mktemp("var"))


@pytest.fixture(scope="module")
def app(cfg):
    http = new_http_client()
    try:
        app = GitHubApp.from_config(cfg, http)
        app.installation_id()
    except SecretFileError:
        pytest.skip("no GitHub App key")
    except httpx.HTTPError as error:
        pytest.skip(f"GitHub not reachable ({type(error).__name__})")
    yield app
    http.close()


@pytest.mark.parametrize(
    ("number", "prefix", "companion", "its_number", "match"), CASES
)
def test_the_replays_companion_is_found_and_checked_out(
    cfg, app, tmp_path, number, prefix, companion, its_number, match
):
    reader = app.client(Role.READER)
    org = cfg.github.org
    roster = read_roster(reader, org, cfg.github.roster_team)
    path = f"/repos/{org}/{REPO}/pulls/{number}"
    commits = list(reader.paginate(f"{path}/commits"))
    (commit,) = [c for c in commits if c["sha"].startswith(prefix)]
    target = replay.target(
        reader,
        cfg,
        cfg.repo(REPO),
        number,
        commit["sha"],
        base_sha=None,
        roster=roster,
    )
    body = reader.get(path).get("body") or ""

    found = companions.find(
        reader,
        cfg,
        target.head,
        body,
        replay_date=replay.committer_date(commit),
        roster=roster,
        token=app.token(Role.READER),
    )

    print(found.to_json())
    (c,) = [c for c in found.companions if c.repo == companion]
    assert c.number == its_number
    assert c.head_sha is not None and c.head_sha.startswith(match)
    assert c.eligibility == "run"
    in_stack = companion.lower() in companions.stack_repos(cfg)
    assert c.in_stack is in_stack
    if not in_stack:
        assert c.reason == "outside_stack" and c.trial_merge_ok is None
    dest = tmp_path / "companions"
    found.checkout(dest, git_env=launcher._git_env(cfg.state_dir.resolve()))
    trees = sorted(p.name for p in (dest / companion).iterdir())
    assert trees == (
        ["base", "head", "merged"] if c.trial_merge_ok else ["base", "head"]
    )
    head = launcher._git(
        ["-C", str(dest / companion / "head"), "rev-parse", "HEAD"],
        env=launcher._git_env(cfg.state_dir.resolve()),
    )
    assert head == c.head_sha
