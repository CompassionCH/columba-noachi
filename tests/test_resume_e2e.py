"""The agents' GitHub token file in the review image (story 3.2 D6).

Needs Docker and a review image built from this branch (COLUMBA_TEST_IMAGE,
default `columba-review:dev`). No network: nothing reaches GitHub.
"""

from __future__ import annotations

import os
import subprocess

import pytest

pytestmark = pytest.mark.e2e

IMAGE = os.environ.get("COLUMBA_TEST_IMAGE", "columba-review:dev")
TOKEN = "ghs_b32resumetesttoken0123456789"


def _docker(*args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["docker", *args], capture_output=True, text=True, timeout=120, check=check
    )


@pytest.fixture(scope="module")
def image():
    try:
        found = _docker("image", "inspect", IMAGE, check=False)
    except (OSError, subprocess.TimeoutExpired):
        pytest.skip("docker is not available")
    if found.returncode:
        pytest.skip(f"no image {IMAGE}: build one from this branch")
    wrapper = _docker(
        "run", "--rm", "--network", "none", "--entrypoint", "test", IMAGE,
        "-x", "/usr/local/bin/gh", check=False,
    )  # fmt: skip
    if wrapper.returncode:
        pytest.skip(f"{IMAGE} predates story 3.2: rebuild it from this branch")
    return IMAGE


def in_container(image, github_dir, script: str) -> subprocess.CompletedProcess[str]:
    return _docker(
        "run",
        "--rm",
        "--platform",
        "linux/amd64",
        "--network",
        "none",
        "--user",
        "1000:1000",
        "--mount",
        f"type=bind,source={github_dir},target=/review/github,readonly",
        "--entrypoint",
        "sh",
        image,
        "-c",
        script,
        check=False,
    )


@pytest.fixture
def github_dir(tmp_path):
    directory = tmp_path / "github"
    directory.mkdir(mode=0o755)
    directory.chmod(0o755)
    return directory


def write(directory, text):
    path = directory / "token"
    path.write_text(text)
    path.chmod(0o644)


def test_git_and_gh_read_the_mounted_token_file(image, github_dir):
    write(github_dir, TOKEN)
    done = in_container(
        image,
        github_dir,
        "printf 'protocol=https\\nhost=github.com\\n\\n' | git credential fill;"
        " echo gh=$(gh auth token);"
        " echo env=$(env | grep -c GH_TOKEN)",
    )
    assert done.returncode == 0, done.stderr
    lines = done.stdout.splitlines()
    assert "username=x-access-token" in lines
    assert f"password={TOKEN}" in lines
    assert f"gh={TOKEN}" in lines
    assert "env=0" in lines  # never an environment variable of the agents


def test_an_emptied_file_gives_no_credential(image, github_dir):
    """After the hand-over the file is empty: phase B has no GitHub token."""
    write(github_dir, "")
    done = in_container(
        image,
        github_dir,
        "printf 'protocol=https\\nhost=github.com\\n\\n'"
        " | GIT_TERMINAL_PROMPT=0 git credential fill; echo gh=$(gh auth token)",
    )
    assert TOKEN not in done.stdout
    assert "password=ghs_" not in done.stdout
