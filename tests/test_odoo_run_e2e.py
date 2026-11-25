"""odoo-run against columba-pg with the review image (story 2.2).

Needs the `columba-pg` container, a synced stack (`columba stack sync`) and
the review image with Odoo (`columba image-build`; COLUMBA_TEST_IMAGE picks
another tag). Uses only `t22_*` databases and roles, dropped at the end.
"""

from __future__ import annotations

import os
import secrets
import subprocess
from dataclasses import replace
from pathlib import Path

import pytest

from columba import config
from columba.controller import odoo_run
from columba.controller.odoo_run import Request

pytestmark = pytest.mark.e2e

ROLE = "t22_build"
DB = "t22_e2e"
PG = "columba-pg"


def _ok(*cmd: str) -> bool:
    try:
        return subprocess.run(cmd, capture_output=True, timeout=60).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def _psql(sql: str) -> None:
    subprocess.run(
        ["docker", "exec", "-i", PG, "psql", "-U", "columba", "-q", "-d", "postgres",
         "-v", "ON_ERROR_STOP=1"],
        input=sql, text=True, capture_output=True, check=True,
    )  # fmt: skip


@pytest.fixture(scope="module")
def e2e_cfg(tmp_path_factory):
    cfg = config.load("config/columba.yaml")
    image = os.environ.get("COLUMBA_TEST_IMAGE", cfg.review.image)
    if not _ok("docker", "exec", PG, "pg_isready", "-q"):
        pytest.skip("columba-pg is not running")
    if not (Path(cfg.e2e.stack_dir) / "odoo" / "odoo-bin").is_file():
        pytest.skip("no stack: run columba stack sync")
    has_odoo = ("--entrypoint", "test", image, "-x", "/opt/odoo/bin/python")
    if not _ok("docker", "run", "--rm", "--network", "none", *has_odoo):
        pytest.skip(f"{image} has no Odoo layer: run columba image-build")
    secrets_dir = tmp_path_factory.mktemp("secrets")
    password = secrets.token_hex(24)
    path = secrets_dir / odoo_run.BUILD_PASSWORD_FILE
    path.write_text(password)
    path.chmod(0o600)
    _psql(f"DROP DATABASE IF EXISTS {DB} WITH (FORCE); DROP ROLE IF EXISTS {ROLE};")
    # As story 2.1 creates columba_build: LOGIN, CREATEDB, nothing else.
    _psql(f"CREATE ROLE {ROLE} LOGIN CREATEDB PASSWORD '{password}';")
    try:
        yield replace(
            cfg,
            review=replace(cfg.review, image=image),
            secrets_dir=secrets_dir,
            state_dir=tmp_path_factory.mktemp("var"),
        )
    finally:
        _psql(f"DROP DATABASE IF EXISTS {DB} WITH (FORCE); DROP ROLE IF EXISTS {ROLE};")


def test_install_then_screenshot_of_the_login_page(e2e_cfg, tmp_path):
    lines: list[str] = []
    code = odoo_run.run(
        e2e_cfg, Request(db=DB, create=True, init="web"), role=ROLE, out=lines.append
    )
    assert code == 0, lines
    assert any(line.startswith("columba: create took") for line in lines)

    shot = tmp_path / "login.png"
    code = odoo_run.run(
        e2e_cfg, Request(db=DB, serve=True, screenshot=shot), role=ROLE,
        out=lines.append,
    )  # fmt: skip
    assert code == 0, lines
    assert shot.read_bytes()[:8] == b"\x89PNG\r\n\x1a\n"


def test_creating_an_existing_database_is_refused(e2e_cfg):
    _psql(f"CREATE DATABASE {DB}_dup OWNER {ROLE};")
    try:
        with pytest.raises(odoo_run.OdooRunError, match="could not create"):
            odoo_run.run(e2e_cfg, Request(db=f"{DB}_dup", create=True), role=ROLE)
    finally:
        _psql(f"DROP DATABASE IF EXISTS {DB}_dup WITH (FORCE);")
