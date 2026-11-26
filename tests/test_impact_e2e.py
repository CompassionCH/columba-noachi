"""Story 3.5 against a synthetic fixture on columba-pg."""

from __future__ import annotations

import secrets
from contextlib import closing
from dataclasses import replace

import pytest

from columba.controller import template
from columba.controller.pg import Postgres, ident, literal
from columba.controller.state import State

pytestmark = pytest.mark.e2e

_FIXTURE = """
CREATE TABLE ir_module_module (name varchar, state varchar, latest_version varchar);
INSERT INTO ir_module_module VALUES
  ('base', 'installed', '18.0.1.0'),
  ('shared', 'installed', '18.0.1.0'),
  ('unused', 'uninstalled', NULL),
  ('pending', 'to install', NULL),
  ('old', 'to remove', '18.0.1.0'),
  ('upgrading', 'to upgrade', '18.0.1.0');
CREATE TABLE res_company (name varchar);
INSERT INTO res_company VALUES ('Fixture first'), ('Fixture second');
CREATE TABLE ir_config_parameter (key varchar, value text);
CREATE TABLE ir_cron (active boolean);
CREATE TABLE ir_mail_server (active boolean);
CREATE TABLE ir_attachment (public boolean, url varchar, res_model varchar,
  res_id int, create_uid int);
CREATE TABLE res_users (id int, login varchar, active boolean);
INSERT INTO res_users VALUES (1, 'fixture', true);
CREATE TABLE ir_model_data (module varchar, name varchar, res_id int);
INSERT INTO ir_model_data VALUES ('base', 'user_admin', 1);
"""


def test_fixture_promotion_records_inventory_before_closing_connections(cfg):
    run = f"b35_{secrets.token_hex(4)}"
    src, dest, role = (f"{run}_{suffix}" for suffix in ("src", "tpl", "build"))
    cfg = replace(cfg, e2e=replace(cfg.e2e, template=dest))

    class FixturePostgres(Postgres):
        build_role = role

        def ensure_server(self) -> None:
            # This test's role and databases are the only objects it changes.
            return None

    pg = FixturePostgres(cfg)
    if not pg.reachable():
        pytest.skip("columba-pg is not running")
    state = State(":memory:")
    with closing(state.db):
        try:
            pg.psql(
                f"CREATE ROLE {ident(role)} NOLOGIN;\n"
                f"CREATE DATABASE {ident(src)} OWNER {ident(role)};",
                what="create the impact fixture",
            )
            pg.psql(
                f"SET ROLE {ident(role)};\n{_FIXTURE}", db=src, what="fill the fixture"
            )
            outcome = template.promote_fixture(cfg, state, src, name=dest, pg=pg)
            assert outcome.approved, outcome.report
            assert template.approved_inventory(state, cfg, pg=pg) == (
                template.TemplateInventory(["base", "shared"], 2)
            )
            assert pg.psql(
                f"SELECT datallowconn FROM pg_database WHERE datname = {literal(dest)};"
            ) == [["f"]]
            (row,) = state.db.execute("SELECT inventory_json FROM templates")
            assert "Fixture" not in row["inventory_json"]
        finally:
            for name in (src, dest, f"{dest}_prev"):
                pg.drop_database(name)
            pg.psql(f"DROP ROLE IF EXISTS {ident(role)};", what="drop the fixture role")
