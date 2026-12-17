"""Story 7.2: the review environment, with fakes (no Docker, no database).

`pg.Postgres` runs on a fake `docker exec` (the SQL it sends); the
`Environment` on a fake Postgres, a real git checkout of a tiny PR and a
`CompanionSet` built by hand."""

from __future__ import annotations

import base64
import dataclasses
import hashlib
import json
import os
import re
import stat
import subprocess
from pathlib import Path

import pytest

from columba import contexts, schemas, session
from columba.controller import environment, inventory, launcher, odoo_run, stack
from columba.controller.companions import Companion, CompanionSet
from columba.controller.eligibility import PullHead
from columba.controller.pg import (
    ColumnShape,
    PgError,
    Postgres,
    ReviewDbs,
    clone_name,
)
from tests.test_pg import FakeDocker, rows

RID = "site-7-abcdef0-20261207T100000Z-0badcafe"
HEX = clone_name(RID)[3:]
ROLE, SCRATCH = f"cr_{HEX}", f"cs_{HEX}"


def git(*args, cwd=None):
    return subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


# -- pg: one role, two databases ---------------------------------------------


def test_one_role_nocreatedb_scratch_with_extensions_and_an_oid_checked_clone(cfg):
    fake = FakeDocker(
        lambda argv, stdin: (0, rows((42,)), "") if "SELECT oid" in stdin else None
    )
    pg = Postgres(cfg, run=fake)

    dbs = pg.create_review_dbs(RID, 1, template_oid=42)

    assert (dbs.role, dbs.anon, dbs.scratch) == (ROLE, ROLE, SCRATCH)
    assert dbs.password not in repr(dbs)
    text = "\n".join(fake.scripts)
    assert f'CREATE ROLE "{ROLE}" LOGIN NOCREATEDB NOCREATEROLE NOSUPERUSER' in text
    assert "SUPERUSER " not in text.replace("NOSUPERUSER", "")
    assert (
        f"CREATE DATABASE \"{SCRATCH}\" TEMPLATE template0 ENCODING 'UTF8'"
        f' OWNER "{ROLE}"' in text
    )
    assert (
        f'CREATE DATABASE "{ROLE}" TEMPLATE "columba_template" OWNER "{ROLE}"' in text
    )
    for db in (ROLE, SCRATCH):
        assert f'REVOKE CONNECT ON DATABASE "{db}" FROM PUBLIC' in text
    assert "SET statement_timeout = '10min'" in text
    extensions = [
        (argv, stdin) for argv, stdin in fake.calls if "CREATE EXTENSION" in stdin
    ]
    assert len(extensions) == 1
    argv, stdin = extensions[0]
    assert argv[argv.index("-d") + 1] == SCRATCH
    assert argv[argv.index("-U") + 1] == "columba"  # the superuser's
    assert 'EXTENSION IF NOT EXISTS "pg_trgm"' in stdin
    assert 'EXTENSION IF NOT EXISTS "unaccent"' in stdin
    # an earlier attempt's databases are dropped before (same names)
    first_drop = next(i for i, s in enumerate(fake.scripts) if "DROP ROLE" in s)
    create = next(i for i, s in enumerate(fake.scripts) if "NOCREATEDB" in s)
    assert first_drop < create
    assert dbs.password not in fake.argv_text()


def test_without_a_usable_template_only_scratch_is_made(cfg):
    fake = FakeDocker()
    dbs = Postgres(cfg, run=fake).create_review_dbs(RID, 2)
    assert dbs.anon is None and dbs.scratch == SCRATCH
    assert "columba_template" not in "\n".join(fake.scripts)


def test_a_swapped_template_drops_everything_made(cfg):
    fake = FakeDocker(
        lambda argv, stdin: (0, rows((7,)), "") if "SELECT oid" in stdin else None
    )
    with pytest.raises(PgError, match="template changed"):
        Postgres(cfg, run=fake).create_review_dbs(RID, 1, template_oid=42)
    last = fake.scripts[-1]
    assert f'DROP DATABASE IF EXISTS "{ROLE}"' in last
    assert f'DROP DATABASE IF EXISTS "{SCRATCH}"' in last
    assert f'DROP ROLE IF EXISTS "{ROLE}"' in last


def test_a_failure_after_the_role_and_the_clone_drops_both(cfg):
    def answer(argv, stdin):
        if "SELECT oid" in stdin:
            return 3, "", "ERROR:  57014"
        return None

    fake = FakeDocker(answer)
    with pytest.raises(PgError) as error:
        Postgres(cfg, run=fake).create_review_dbs(RID, 1, template_oid=42)
    assert "PASSWORD" not in str(error.value)
    assert f'DROP ROLE IF EXISTS "{ROLE}"' in fake.scripts[-1]


def test_drop_review_dbs_drops_both_databases_then_the_role(cfg):
    fake = FakeDocker()
    Postgres(cfg, run=fake).drop_review_dbs(RID)
    script = fake.scripts[-1]
    assert script.index(f'"{SCRATCH}" WITH (FORCE)') < script.index("DROP ROLE")
    assert script.index(f'"{ROLE}" WITH (FORCE)') < script.index("DROP ROLE")


def test_the_orphan_sweep_covers_both_prefixes(cfg):
    running = clone_name("running")[3:]
    listed = rows(
        (f"cr_{running}",), (f"cs_{running}",), (ROLE,), (SCRATCH,), ("cs_nope",)
    )
    fake = FakeDocker(lambda argv, stdin: (0, listed, "") if "UNION" in stdin else None)
    pg = Postgres(cfg, run=fake)
    assert pg.orphan_review_dbs({"running"}) == [ROLE, SCRATCH]
    assert "cs\\_%" in fake.scripts[0]
    assert environment.drop_orphans(pg, {"running"}) == [ROLE, SCRATCH]
    assert f'DROP DATABASE IF EXISTS "{SCRATCH}"' in fake.scripts[-1]
    assert "DROP ROLE" not in fake.scripts[-1]  # a scratch name: its database


def test_column_shapes_read_information_schema(cfg):
    out = rows(
        ("res_partner", "x", "integer", "\\N", "YES"),
        ("res_partner", "y", "boolean", "false", "NO"),
    )
    fake = FakeDocker(lambda argv, stdin: (0, out, ""))
    shapes = Postgres(cfg, run=fake).column_shapes(
        ROLE, [("res_partner", "x"), ("res_partner", "y"), ("res_partner", "z")]
    )
    assert shapes == {
        ("res_partner", "x"): ColumnShape("integer", None, False),
        ("res_partner", "y"): ColumnShape("boolean", "false", True),
    }
    assert "information_schema.columns" in fake.scripts[0]
    with pytest.raises(PgError):
        Postgres(cfg, run=fake).column_shapes(ROLE, [("x; DROP", "y")])


def test_odoo_run_refuses_review_databases(cfg):
    for name in (ROLE, SCRATCH):
        req = odoo_run.Request(db=name)
        with pytest.raises(odoo_run.OdooRunError, match="review databases"):
            odoo_run.check(cfg, req)


# -- inventory: copy state, probe columns, rehearsal --------------------------


def write_tree(root: Path, files: dict[str, str]) -> None:
    for path, text in files.items():
        (root / path).parent.mkdir(parents=True, exist_ok=True)
        (root / path).write_text(text)


MANIFEST = "{{'name': 'm', 'version': '{v}', 'depends': ['base']{extra}}}\n"


def manifest(version, extra=""):
    return MANIFEST.format(v=version, extra=extra)


BASE_MODEL = """
from odoo import fields, models

class Partner(models.Model):
    _inherit = "res.partner"
    x = fields.Integer()
    z = fields.Char()
    kept = fields.Char()
    shown = fields.Char(compute="_c")
"""
HEAD_MODEL = """
from odoo import fields, models

class Partner(models.Model):
    _inherit = "res.partner"
    x = fields.Float()
    z = fields.Char(company_dependent=True)
    kept = fields.Char()
    shown = fields.Char(compute="_c")
    y = fields.Char(translate=True)
    tags = fields.Many2many("res.partner.category")
    total = fields.Monetary(compute="_t", store=True)

class Thing(models.Model):
    _name = "site.thing"
    _table = "site_thing_t"
    name = fields.Char()
"""
MIGRATION = """
from openupgradelib import openupgrade

@openupgrade.migrate()
def migrate(env, version):
    openupgrade.rename_columns(env.cr, {"res_partner": [("old_x", None)]})
    env.cr.execute("ALTER TABLE res_partner ALTER COLUMN amount TYPE numeric")
    openupgrade.add_fields(env, [("flag", "sale.order", False, "boolean", False,
                                  "site_mod")])
"""


@pytest.fixture
def trees(tmp_path):
    base, head = tmp_path / "base", tmp_path / "head"
    write_tree(
        base,
        {
            "site_mod/__manifest__.py": manifest("18.0.1.0.0"),
            "site_mod/models/partner.py": BASE_MODEL,
        },
    )
    write_tree(
        head,
        {
            "site_mod/__manifest__.py": manifest(
                "18.0.1.0.1", ", 'post_init_hook': 'hook'"
            ),
            "site_mod/models/partner.py": HEAD_MODEL,
            "site_mod/migrations/18.0.1.0.1/post-migrate.py": MIGRATION,
        },
    )
    changed = [
        "site_mod/__manifest__.py",
        "site_mod/models/partner.py",
        "site_mod/migrations/18.0.1.0.1/post-migrate.py",
    ]
    return base, head, changed


def test_probe_columns_from_a_diff(trees):
    base, head, changed = trees
    found = {
        (c.table, c.column): c for c in inventory.probe_columns(changed, base, head)
    }
    assert {k: c.why for k, c in found.items()} == {
        ("res_partner", "x"): "retyped",
        ("res_partner", "z"): "company_dependent",
        ("res_partner", "y"): "added",
        ("res_partner", "total"): "added",
        ("site_thing_t", "name"): "added",
        ("res_partner", "old_x"): "migration",
        ("res_partner", "amount"): "migration",
        ("sale_order", "flag"): "migration",
    }
    x = found[("res_partner", "x")]
    assert (x.module, x.model, x.base_type, x.pr_type) == (
        "site_mod",
        "res.partner",
        "integer",
        "double precision",
    )
    assert found[("res_partner", "y")].pr_type == "jsonb"  # translated
    assert found[("res_partner", "z")].pr_type == "jsonb"
    assert found[("sale_order", "flag")].model == "sale.order"
    assert found[("site_thing_t", "name")].model == "site.thing"
    assert set(x.to_json()) == {"module", "model", "field", "table", "column", "why"}


@pytest.mark.parametrize(
    ("files", "reasons"),
    [
        ({"site_mod/migrations/1/post-migrate.py": "pass\n"}, ["migrations"]),
        (
            {
                "site_mod/models/partner.py": BASE_MODEL.replace(
                    "x = fields.Integer()", "x = fields.Char()"
                )
            },
            ["field_type"],
        ),
        (
            {
                "site_mod/models/partner.py": BASE_MODEL.replace(
                    "z = fields.Char()", "z = fields.Char(company_dependent=True)"
                )
            },
            ["company_dependent"],
        ),
        (
            {
                "site_mod/__manifest__.py": manifest(
                    "18.0.1.0.0", ", 'pre_init_hook': 'h'"
                )
            },
            ["init_hook"],
        ),
        ({"site_mod/models/partner.py": BASE_MODEL + "\n# comment\n"}, []),
    ],
)
def test_rehearsal_detection(tmp_path, files, reasons):
    base, head = tmp_path / "base", tmp_path / "head"
    start = {
        "site_mod/__manifest__.py": manifest("18.0.1.0.0"),
        "site_mod/models/partner.py": BASE_MODEL,
    }
    write_tree(base, start)
    write_tree(head, start | files)
    changed = list(files)
    columns = inventory.probe_columns(changed, base, head)
    assert inventory.rehearsal_needed(changed, base, head, columns) == reasons


def col(why, base_type=None, pr_type=None):
    return inventory.ProbeColumn(
        "m", "res.partner", "c", "res_partner", "c", why, base_type, pr_type
    )


def shape(type_):
    return {("res_partner", "c"): ColumnShape(type_, None, False)} if type_ else {}


@pytest.mark.parametrize(
    ("column", "found", "verdict"),
    [
        (col("added", None, "integer"), "integer", "pr"),
        (col("added", None, "integer"), None, "base"),
        (col("retyped", "integer", "jsonb"), "jsonb", "pr"),
        (col("retyped", "integer", "jsonb"), "integer", "base"),
        (col("retyped", "integer", "jsonb"), "text", "mixed"),
        (col("company_dependent", "character varying", "jsonb"), "jsonb", "pr"),
        (col("migration"), "integer", None),
    ],
)
def test_probe_verdict(column, found, verdict):
    assert inventory.probe_verdict([column], shape(found)) == verdict


@pytest.mark.parametrize(
    ("kwargs", "state", "basis"),
    [
        # behind: installed below the head, the base's shape
        (dict(installed="18.0.1.0.0", probe="base"), "behind", ["versions", "probe"]),
        # never behind from a version bump alone (gate A3, D4)
        (dict(installed="18.0.1.0.0"), "unknown", ["versions"]),
        # ahead by versions: bumped, installed at least the head's
        (dict(installed="18.0.1.0.1"), "ahead", ["versions"]),
        # ahead by the probe, the versions not contradicting it
        (
            dict(installed="18.0.1.0.1", probe="pr"),
            "ahead",
            ["probe", "versions"],
        ),
        (
            dict(
                installed="18.0.1.0.0",
                base_version="18.0.1.0.0",
                head_version="18.0.1.0.0",
                probe="pr",
            ),
            "ahead",
            ["probe"],
        ),
        # a probe that contradicts the versions, in either direction (A3)
        (dict(installed="18.0.1.0.1", probe="base"), "unknown", ["versions", "probe"]),
        (dict(installed="18.0.1.0.0", probe="pr"), "unknown", ["versions", "probe"]),
        # mixed shapes
        (dict(installed="18.0.1.0.1", probe="mixed"), "unknown", ["versions", "probe"]),
        (dict(installed="18.0.1.0.0", probe="mixed"), "unknown", ["versions", "probe"]),
        # no version change and no stored column change
        (
            dict(
                installed="18.0.1.0.0",
                base_version="18.0.1.0.0",
                head_version="18.0.1.0.0",
            ),
            "unknown",
            ["versions"],
        ),
        (dict(installed=None, is_installed=False), "not_installed", []),
        # the pin, only when recorded
        (
            dict(
                installed="18.0.1.0.0",
                base_version="18.0.1.0.0",
                head_version="18.0.1.0.0",
                pin="ahead",
            ),
            "ahead",
            ["pin"],
        ),
        # a pin at or before the base is not D4's base-shape evidence
        (
            dict(
                installed="18.0.1.0.0",
                base_version="18.0.1.0.0",
                head_version="18.0.1.0.0",
                pin="behind",
            ),
            "unknown",
            ["versions", "pin"],
        ),
        (
            dict(installed="18.0.1.0.0", probe="base", pin="behind"),
            "behind",
            ["versions", "probe", "pin"],
        ),
        (dict(installed="18.0.1.0.1", pin="behind"), "unknown", ["versions", "pin"]),
        # a pin ahead against a probe in the base's shape (gate recheck 5)
        (
            dict(
                installed="18.0.1.0.0",
                base_version="18.0.1.0.0",
                head_version="18.0.1.0.0",
                probe="base",
                pin="ahead",
            ),
            "unknown",
            ["versions", "probe", "pin"],
        ),
    ],
)
def test_copy_state(kwargs, state, basis):
    args = (
        dict(
            installed=None,
            is_installed=True,
            base_version="18.0.1.0.0",
            head_version="18.0.1.0.1",
            probe=None,
            pin=None,
        )
        | kwargs
    )
    found = inventory.copy_state(**args)
    assert (found["state"], found["basis"]) == (state, basis)


# -- the environment ----------------------------------------------------------


class FakePg:
    """`pg.Postgres` as the environment uses it; records every call."""

    def __init__(self, installed=None, shapes=None, fail=None):
        self.review_dir = Path("/nonexistent")
        self.recorded_at_create: list[str] = []
        self.installed = installed if installed is not None else {}
        self.shapes = shapes or {}
        self.fail = fail
        self.calls: list[tuple] = []

    def _call(self, name, *args):
        self.calls.append((name, *args))
        if self.fail == name:
            raise PgError(f"{name} failed")

    def create_review_dbs(
        self, review_id, attempt, *, template_oid=None, password=None
    ):
        # gate A1: the role's password is recorded before it is used
        self.recorded_at_create = environment.generated_secrets(self.review_dir)
        self._call("create_review_dbs", review_id, attempt, template_oid)
        role = clone_name(review_id)
        return ReviewDbs(
            role=role,
            password=password or f"role-pw-{attempt}",
            anon=role if template_oid is not None else None,
            scratch=clone_name(review_id, "cs_"),
            host="columba-pg",
            port=5432,
        )

    def drop_review_dbs(self, review_id):
        self._call("drop_review_dbs", review_id)

    def installed_modules(self, db):
        self._call("installed_modules", db)
        return dict(self.installed)

    def set_parameters(self, db, values):
        self._call("set_parameters", db, dict(values))

    def set_payu_sandbox(self, db, values):
        self._call("set_payu_sandbox", db)
        return "wired"

    def quiesce(self, db):
        self._call("quiesce", db)
        return {}

    def set_admin_password(self, db, hashed):
        self._call("set_admin_password", db, hashed)

    def column_shapes(self, db, columns):
        self._call("column_shapes", db, sorted(columns))
        return self.shapes

    def psql(self, script, *, db="postgres", what="SQL"):
        self._call("psql", db, what)
        return []

    def dbs_touched(self):
        return {c[1] for c in self.calls if len(c) > 1 and isinstance(c[1], str)}


GITMODULES = """[submodule "site"]
\tpath = site
\turl = ../site
[submodule "accounting"]
\tpath = accounting
\turl = ../accounting
[submodule "other"]
\tpath = other
\turl = ../other
"""


def make_repo(root: Path, base: dict[str, str], head: dict[str, str]):
    """A repo whose HEAD adds `head` over `base`; returns (base, head) SHAs."""
    root.mkdir(parents=True)
    git("init", "-q", "-b", "18.0", str(root))
    write_tree(root, base)
    git("add", ".", cwd=root)
    git("commit", "-q", "-m", "base", cwd=root)
    base_sha = git("rev-parse", "HEAD", cwd=root)
    write_tree(root, head)
    git("add", ".", cwd=root)
    git("commit", "-q", "-m", "head", cwd=root)
    return base_sha, git("rev-parse", "HEAD", cwd=root)


def checkout(src: Path, dest: Path, sha: str) -> None:
    git("clone", "-q", str(src), str(dest))
    git("checkout", "-q", "--detach", sha, cwd=dest)


@pytest.fixture
def world(cfg, tmp_path):
    """A PR of `site` changing `site_mod` and adding `new_mod`, a runnable
    companion of `accounting` changing `acc_mod`, a stack with `partner_x`
    above production's version."""
    root = tmp_path / "stack"
    for parent in stack.PARENTS:
        (root / parent).mkdir(parents=True)
        (root / parent / ".gitmodules").write_text(GITMODULES)
    write_tree(
        root / "addons-compassion-base" / "other",
        {
            "partner_x/__manifest__.py": manifest("18.0.1.1"),
        },
    )
    (root / "revisions.json").write_text("{}")
    cfg = dataclasses.replace(
        cfg,
        state_dir=tmp_path / "var",
        e2e=dataclasses.replace(cfg.e2e, enabled=True, stack_dir=root),
    )
    review = tmp_path / "var" / "reviews" / RID
    review.mkdir(parents=True)
    work = tmp_path / "work-site"
    base_sha, head_sha = make_repo(
        work,
        {
            "site_mod/__manifest__.py": manifest("18.0.1.0.0"),
            "site_mod/models/partner.py": BASE_MODEL,
        },
        {
            "site_mod/__manifest__.py": manifest("18.0.1.0.1"),
            "site_mod/models/partner.py": BASE_MODEL.replace(
                "x = fields.Integer()", "x = fields.Integer()\n    y = fields.Char()"
            ),
            "new_mod/__manifest__.py": manifest("18.0.1.0.0"),
        },
    )
    checkout(work, review / "base", base_sha)
    checkout(work, review / "pr", head_sha)
    checkout(work, review / "head", head_sha)
    acc = tmp_path / "work-acc"
    acc_base, acc_head = make_repo(
        acc,
        {"acc_mod/__manifest__.py": manifest("18.0.2.0.0")},
        {"acc_mod/__manifest__.py": manifest("18.0.2.0.1")},
    )
    checkout(acc, review / "companions" / "accounting" / "base", acc_base)
    checkout(acc, review / "companions" / "accounting" / "merged", acc_head)
    companions = CompanionSet(
        (
            Companion(
                "accounting",
                298,
                acc_head,
                acc_base,
                True,
                "run",
                None,
                True,
                "body_link",
                merged_sha=acc_head,
            ),
            Companion(
                "tools",
                31,
                None,
                None,
                False,
                "not_readable",
                "app_not_installed",
                False,
                "body_link",
            ),
        )
    )
    head = PullHead(
        repo="site",
        number=7,
        head_sha=head_sha,
        head_repo="acme/site",
        head_ref="feature",
        author="alice",
        author_is_bot=False,
        base="18.0",
        base_sha=base_sha,
        draft=False,
        labels=frozenset(),
        title="t",
    )
    start = environment.E2EStart(
        environment.RUNS,
        template_usable=True,
        template_reason=None,
        dataset="anonymized",
        template_age_days=26.04,
        template_oid=42,
        template_identity="42-copy",
    )
    dirs = launcher.ReviewDirs(
        RID, review, head, cfg, start, live=True, companion_set=companions
    )
    for path in (dirs.env, dirs.evidence, dirs.odoo_data, dirs.out):
        path.mkdir(parents=True, exist_ok=True)
    return dataclasses.make_dataclass("World", ["cfg", "dirs", "companions"])(
        cfg, dirs, companions
    )


INSTALLED = {"site_mod": "18.0.1.0.0", "acc_mod": "18.0.2.0.0", "partner_x": "18.0.1.0"}


def env_for(world, pg=None, **kwargs):
    pg = pg or FakePg(installed=INSTALLED)
    pg.review_dir = world.dirs.root
    dirs = world.dirs
    if "dirs" in kwargs:
        dirs = kwargs.pop("dirs")
    return environment.Environment(
        world.cfg, dirs, pg, companions=world.companions, **kwargs
    ), pg


def test_prepare_writes_a_valid_env_json_without_secrets(world):
    env, pg = env_for(world)
    data = env.prepare()

    schemas.validate_env(data)
    on_disk = json.loads((world.dirs.env / "env.json").read_text())
    assert on_disk == data
    secrets = environment.generated_secrets(world.dirs.root)
    assert len(secrets) == 2 + len(contexts.LIVE_CONTEXTS)  # admin, contexts, role
    text = json.dumps(data)
    for secret in secrets:
        assert secret not in text
    anon, scratch = data["databases"]["anon"], data["databases"]["scratch"]
    assert (anon["name"], anon["port"], anon["state"], anon["reason"]) == (
        ROLE,
        8070,
        "empty",
        None,
    )
    assert anon["template_age_days"] == 26.0
    assert (scratch["name"], scratch["port"], scratch["state"]) == (
        SCRATCH,
        8071,
        "empty",
    )
    assert data["ports"] == [8070, 8071, 8069]
    assert data["contexts"] == list(contexts.LIVE_CONTEXTS)
    assert data["catch_up"] == ["partner_x"]
    assert data["not_installed"] == ["new_mod"]
    assert data["changed_modules"] == {
        "acc_mod": {
            "repo": "accounting",
            "present_in": list(session.PROFILES),
            "installed_on_anon": True,
        },
        "new_mod": {
            "repo": "site",
            "present_in": ["pr", "pr-only"],
            "installed_on_anon": False,
        },
        "site_mod": {
            "repo": "site",
            "present_in": list(session.PROFILES),
            "installed_on_anon": True,
        },
    }
    # a not_installed changed module goes in install; anon is still brought up
    # gate A5: per profile, every changed module its trees hold, by
    # installation state on anon
    assert data["partition"] == {
        "pr": {"install": ["new_mod"], "upgrade": ["acc_mod", "site_mod"]},
        "pr-only": {"install": ["new_mod"], "upgrade": ["acc_mod", "site_mod"]},
        "companions-only": {"install": [], "upgrade": ["acc_mod", "site_mod"]},
        "base": {"install": [], "upgrade": ["acc_mod", "site_mod"]},
    }
    # behind with D4's base-shape evidence: y absent on anon
    assert data["copy_state"]["site_mod"]["state"] == "behind"
    assert data["copy_state"]["site_mod"]["basis"] == ["versions", "probe"]
    assert data["copy_state"]["new_mod"]["state"] == "not_installed"
    assert data["probe_columns"] == [
        {
            "module": "site_mod",
            "model": "res.partner",
            "field": "y",
            "table": "res_partner",
            "column": "y",
            "why": "added",
        }
    ]
    assert data["rehearsal_needed"] is False
    assert data["companions"] == world.companions.to_json()
    assert data["profiles"]["companions-only"]["site"]["path"] == "/review/base"
    assert data["profiles"]["pr"]["accounting"] == {
        "path": "/review/companions/accounting/merged",
        "sha": world.companions.companions[0].merged_sha,
    }
    assert set(data["profiles"]["pr"]) == {"site", "accounting"}  # not tools
    assert data["wiring"]["staging"] == "connect_fake"
    public = data["wiring"]["public"]
    assert public["connect_api_key"] == "columba-dummy"
    assert public["payu_gpo_pos_id"] == "300746"


def test_anon_is_wired_for_its_port_and_nothing_is_done_on_scratch(world):
    env, pg = env_for(world, staging=None)
    env.prepare()
    assert SCRATCH not in pg.dbs_touched()  # only created, by create_review_dbs
    names = [c[0] for c in pg.calls]
    assert names[0] == "create_review_dbs"
    assert pg.calls[0] == ("create_review_dbs", RID, 1, 42)
    for step in ("quiesce", "set_admin_password", "installed_modules"):
        assert (step, ROLE) == pg.calls[names.index(step)][:2]
    wired = [c for c in pg.calls if c[0] == "psql"]
    assert wired and all(c[1] == ROLE for c in wired)


def test_the_admin_password_set_on_anon_is_db_env_s(world):
    env, pg = env_for(world)
    env.prepare()
    (_, db, hashed) = next(c for c in pg.calls if c[0] == "set_admin_password")
    assert db == ROLE
    values = dict(
        line.split("=", 1)
        for line in (world.dirs.env / "db.env").read_text().splitlines()
    )
    _, scheme, rounds, salt, digest = hashed.split("$")
    assert scheme == "pbkdf2-sha512"

    def ab64(text):
        text = text.replace(".", "+")
        return base64.b64decode(text + "=" * (-len(text) % 4))

    expected = hashlib.pbkdf2_hmac(
        "sha512", values["ODOO_ADMIN_PASSWORD"].encode(), ab64(salt), int(rounds)
    )
    assert expected == ab64(digest)


def test_db_env_keys_and_mode(world):
    env, _ = env_for(world, file_mode=0o600)
    env.prepare()
    path = world.dirs.env / "db.env"
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    values = dict(line.split("=", 1) for line in path.read_text().splitlines())
    assert set(values) == {
        "PGHOST",
        "PGPORT",
        "PGUSER",
        "PGPASSWORD",
        "ODOO_ADMIN_PASSWORD",
        "CONTEXT_PASSWORD_CH_ONLY",
        "CONTEXT_PASSWORD_PL_ONLY",
        "CONTEXT_PASSWORD_BOTH_CH",
        "CONTEXT_PASSWORD_BOTH_PL",
        "CONTEXT_PASSWORD_CH_DONOR_ON_PL_SITE",
        "CONTEXT_PASSWORD_PL_DONOR_ON_CH_SITE",
    }
    assert values["PGUSER"] == ROLE
    assert values["PGPASSWORD"] in environment.generated_secrets(world.dirs.root)
    assert set(values.values()) - {"columba-pg", "5432", ROLE} == set(
        environment.generated_secrets(world.dirs.root)
    )


def test_eight_confs_with_their_ports_and_addons_paths(world):
    env, _ = env_for(world)
    env.prepare()
    confs = sorted(p.name for p in world.dirs.env.glob("odoo-*.conf"))
    assert len(confs) == 8
    for database, port, name in (("anon", 8070, ROLE), ("scratch", 8071, SCRATCH)):
        for profile in session.PROFILES:
            text = (world.dirs.env / session.conf_name(database, profile)).read_text()
            options = dict(line.split(" = ", 1) for line in text.splitlines()[1:])
            assert options["http_port"] == str(port)
            assert options["db_name"] == name
            assert options["db_user"] == ROLE
            assert options["list_db"] == "False"
            assert options["http_interface"] == "127.0.0.1"
            assert "columba" not in (options["db_user"], options["db_password"])
            expected = stack.addons_path(
                world.cfg, stack.profile(profile, "site", ["accounting"])
            )
            assert options["addons_path"] == expected
    pr = (world.dirs.env / "odoo-anon-pr.conf").read_text()
    assert "/review/pr" in pr and "/review/companions/accounting/merged" in pr


def test_a_start_without_a_usable_template_has_scratch_only(world):
    start = environment.E2EStart(environment.RUNS, template_reason="template_too_old")
    dirs = dataclasses.replace(world.dirs, e2e=start)
    env, pg = env_for(world, dirs=dirs)
    data = env.prepare()
    assert pg.calls[0] == ("create_review_dbs", RID, 1, None)
    assert ROLE not in pg.dbs_touched()
    anon = data["databases"]["anon"]
    assert (anon["state"], anon["reason"]) == ("unavailable", "template_too_old")
    assert data["catch_up"] == [] and data["not_installed"] == []
    assert all(not m["installed_on_anon"] for m in data["changed_modules"].values())
    assert data["partition"]["pr"]["upgrade"] == []


def test_every_replay_is_data_only(world):
    dirs = dataclasses.replace(world.dirs, replay=True)
    data = env_for(world, dirs=dirs)[0].prepare()
    assert (data["replay"], data["databases"]["anon"]["state"]) == (True, "data_only")
    assert data["databases"]["anon"]["reason"] == "replay"


Y_THERE = {("res_partner", "y"): ColumnShape("character varying", None, False)}


def test_ahead_makes_anon_data_only(world):
    installed = INSTALLED | {"site_mod": "18.0.1.0.1"}
    data = env_for(world, FakePg(installed=installed, shapes=Y_THERE))[0].prepare()
    assert data["copy_state"]["site_mod"]["state"] == "ahead"
    assert data["copy_state"]["site_mod"]["basis"] == ["probe", "versions"]
    anon = data["databases"]["anon"]
    assert (anon["state"], anon["reason"]) == ("data_only", "ahead")


def test_a_probe_contradicting_the_versions_is_unknown(world):
    """Gate A3: the PR's column is there but the installed version is below
    the head's: mixed evidence, anon is not made data_only."""
    pg = FakePg(installed=INSTALLED, shapes=Y_THERE)
    data = env_for(world, pg)[0].prepare()
    assert data["copy_state"]["site_mod"]["state"] == "unknown"
    assert data["copy_state"]["site_mod"]["basis"] == ["versions", "probe"]
    assert data["databases"]["anon"]["state"] == "empty"
    assert ("column_shapes", ROLE, [("res_partner", "y")]) in pg.calls


def test_a_version_bump_alone_is_not_behind(world):
    """Gate A3: acc_mod's version is bumped and no stored column changes:
    without base-shape evidence it is unknown."""
    data = env_for(world)[0].prepare()
    assert data["copy_state"]["acc_mod"]["state"] == "unknown"
    assert data["copy_state"]["acc_mod"]["basis"] == ["versions"]


def test_the_production_pin_is_used_only_when_recorded(world):
    # pr/ is the PR merged into its base: a local commit production never
    # has; the pin is compared with the PR's own head (gate A4)
    git("commit", "-q", "--allow-empty", "-m", "local merge", cwd=world.dirs.pr)
    pr_sha = world.dirs.pull.head_sha
    assert git("rev-parse", "HEAD", cwd=world.dirs.pr) != pr_sha
    installed = INSTALLED | {"site_mod": "18.0.1.0.1"}  # versions: ahead
    data = env_for(world, FakePg(installed=installed, shapes=Y_THERE))[0].prepare()
    assert "pin" not in data["copy_state"]["site_mod"]["basis"]
    assert data["databases"]["anon"]["template_revisions"] is None
    start = dataclasses.replace(
        world.dirs.e2e, template_revisions={"addons-compassion-base/site": pr_sha}
    )
    dirs = dataclasses.replace(world.dirs, e2e=start)
    for name in ("env.json",):
        (world.dirs.env / name).unlink()
    pg = FakePg(installed=installed, shapes=Y_THERE)
    data = env_for(world, pg, dirs=dirs)[0].prepare()
    assert data["copy_state"]["site_mod"]["basis"] == ["probe", "versions", "pin"]
    assert data["databases"]["anon"]["template_revisions"] == {
        "addons-compassion-base/site": pr_sha
    }


def test_a_failure_drops_what_was_made_and_raises_a_launch_error(world):
    env, pg = env_for(world, FakePg(installed=INSTALLED, fail="quiesce"))
    with pytest.raises(launcher.LaunchError, match="environment failed"):
        env.prepare()
    assert pg.calls[-1] == ("drop_review_dbs", RID)
    assert not (world.dirs.env / "env.json").exists()


def test_generated_secrets_grow_across_attempts_and_stale_signals_go(world):
    env, _ = env_for(world)
    env.prepare()
    first = environment.generated_secrets(world.dirs.root)
    for name in (session.WRAP_UP, session.FINAL_OPEN):
        (world.dirs.env / name).write_text("")
    second_dirs = dataclasses.replace(world.dirs, attempt=2)
    env_for(world, dirs=second_dirs)[0].prepare()
    path = world.dirs.root / environment.GENERATED_SECRETS
    data = json.loads(path.read_text())
    assert set(data["attempts"]) == {"1", "2"}
    assert data["copies"] == {"1": "42-copy", "2": "42-copy"}  # story 8.3 D7
    assert data["attempts"]["1"] == first
    assert len(environment.generated_secrets(world.dirs.root)) == 2 * len(first)
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert not (world.dirs.env / session.WRAP_UP).exists()
    assert not (world.dirs.env / session.FINAL_OPEN).exists()
    assert json.loads((world.dirs.env / "env.json").read_text())["attempt"] == 2


def test_cleanup_drops_the_databases_and_removes_the_filestore_and_clones(world):
    env, pg = env_for(world)
    env.prepare()
    (world.dirs.odoo_data / "filestore").mkdir()
    (world.dirs.evidence / "log").write_text("x")
    (world.dirs.stack / "odoo").mkdir(parents=True)  # a replay's dated stack
    assert env.cleanup() == []
    assert ("drop_review_dbs", RID) in pg.calls
    for gone in ("odoo-data", "base", "head", "pr", "companions", "stack"):
        assert not (world.dirs.root / gone).exists()
    assert (world.dirs.evidence / "log").exists()
    assert world.dirs.out.exists()
    failing = FakePg(fail="drop_review_dbs")
    env2, _ = env_for(world, failing)
    assert env2.cleanup() == ["databases_not_dropped"]


@pytest.mark.parametrize("reason", ["merge_conflict", "no_stack", "disabled"])
def test_without_e2e_no_database_but_a_guard_record_and_a_minimal_env_json(
    world, reason
):
    """Gate A2: the attempt's generated-secrets.json (empty) and a minimal
    env.json (the reason, the changed modules as known); no database."""
    start = environment.E2EStart(reason)
    dirs = dataclasses.replace(world.dirs, e2e=start)
    env, pg = env_for(world, dirs=dirs)
    data = env.prepare()
    assert pg.calls == []
    schemas.validate_env(data)
    assert json.loads((world.dirs.env / "env.json").read_text()) == data
    assert data["e2e"] == reason and "databases" not in data
    assert sorted(data["changed_modules"]) == ["new_mod", "site_mod"]
    assert data["companions"] == world.companions.to_json()
    # the minimal form only without E2E: `runs` (or no `e2e`) needs it all
    for e2e in ("runs", None):
        broken = {k: v for k, v in data.items() if k != "e2e"}
        if e2e:
            broken["e2e"] = e2e
        with pytest.raises(schemas.SchemaError):
            schemas.validate_env(broken)
    path = world.dirs.root / environment.GENERATED_SECRETS
    assert json.loads(path.read_text()) == {
        "attempts": {"1": []},
        "copies": {"1": None},
    }
    from columba.controller import report

    assert report.generated_secrets(world.dirs.root) == ()
    assert report.read_env(world.dirs.root / "collected") == data
    status = env.status(None)
    assert status["e2e"] == reason
    assert status["merge"] == ("conflict" if reason == "merge_conflict" else "ok")
    assert env.cleanup() == []
    assert ("drop_review_dbs", RID) not in pg.calls


def test_the_role_password_is_recorded_before_create_role(world):
    """Gate A1."""
    env, pg = env_for(world)
    env.prepare()
    recorded = environment.generated_secrets(world.dirs.root)
    assert env.dbs.password in pg.recorded_at_create
    assert set(pg.recorded_at_create) == set(recorded)


def test_status_is_valid_and_takes_the_bring_up_s_last_state(world):
    env, _ = env_for(world)
    env.prepare()
    launch = env.status(None)
    assert launch["databases"] == {
        "anon": {"state": "empty", "reason": None},
        "scratch": {"state": "empty", "reason": None},
    }
    sample = json.loads(
        (Path(schemas.__file__).parent / "env-setup-sample.json").read_text()
    )
    status = env.status(sample)
    schemas.validate_env_status(status)
    assert status["databases"]["anon"] == {"state": "ready", "reason": None}
    assert status["copy_state"]["site_mod"] == {
        "state": "behind",
        "basis": ["versions", "probe"],
    }
    assert [c["repo"] for c in status["companions"]] == ["accounting", "tools"]
    assert env.status({"not": "valid"})["databases"] == launch["databases"]


def test_decide_runs_unless_the_stack_is_missing(world, cfg):
    class Status:
        usable, reason, dataset, age_days, oid = (
            False,
            "template_missing",
            None,
            None,
            None,
        )

    # gate A6: e2e.enabled false is `disabled`, a missing stack `no_stack`
    assert environment.decide(cfg, None, lambda s, c: Status()).e2e == "disabled"
    enabled = dataclasses.replace(
        cfg,
        e2e=dataclasses.replace(
            cfg.e2e, enabled=True, stack_dir=world.cfg.state_dir / "no-stack"
        ),
    )
    assert environment.decide(enabled, None, lambda s, c: Status()).e2e == "no_stack"
    synced_off = dataclasses.replace(
        world.cfg, e2e=dataclasses.replace(world.cfg.e2e, enabled=False)
    )
    assert environment.decide(synced_off, None, lambda s, c: Status()).e2e == (
        "disabled"
    )
    start = environment.decide(world.cfg, None, lambda s, c: Status())
    assert start.runs and not start.template_usable
    assert start.template_reason == "template_missing"
    usable = type(
        "S",
        (),
        {
            "usable": True,
            "reason": None,
            "dataset": "anonymized",
            "age_days": 3.0,
            "oid": 42,
            "identity": "42-copy",
        },
    )
    start = environment.decide(
        world.cfg, None, lambda s, c: usable(), revisions=lambda: {"a/b": "1" * 40}
    )
    assert (start.template_oid, start.template_revisions) == (42, {"a/b": "1" * 40})
    assert start.template_identity == "42-copy"


def test_launcher_mounts_the_e7_trees(world):
    world.dirs.companions.mkdir(exist_ok=True)
    args = launcher.container_args(world.dirs)
    found = {}
    for i, a in enumerate(args):
        if a == "--mount":
            spec = dict(
                p.split("=", 1) if "=" in p else (p, True)
                for p in args[i + 1].split(",")
            )
            found[spec["target"]] = (spec["source"], spec.get("readonly", False))
    assert args[args.index("--memory") + 1] == "9g"
    assert found["/review/out"] == (
        str(world.dirs.root / "attempts" / "1" / "out"),
        False,
    )
    for target, readonly in (
        ("/stack", True),
        ("/review/pr", True),
        ("/review/companions", True),
        ("/review/env", True),
        ("/review/evidence", False),
        ("/review/odoo-data", False),
    ):
        assert found[target][1] == readonly, target
    assert "/review/handover" not in found


def test_no_credential_of_the_host_reaches_env(world, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_AUTH_TOKEN", "host-secret")
    env, _ = env_for(world)
    env.prepare()
    for path in world.dirs.env.iterdir():
        text = path.read_text()
        assert "host-secret" not in text
        assert not re.search(r"\bcolumba_build\b|\bdb_user = columba\b", text)
    assert os.environ["ANTHROPIC_AUTH_TOKEN"] == "host-secret"


# -- D4c: production's pin, recorded at import --------------------------------


def test_the_import_records_production_s_pins_and_reviews_read_them(cfg, tmp_path):
    from datetime import UTC, datetime

    from columba.controller import template
    from columba.controller.state import State

    state = State(tmp_path / "state.sqlite3")
    pins = {"addons-compassion-base/site": "a" * 40}
    assert template.check_revisions(pins) == pins
    for bad in ({"../x": "a" * 40}, {"site": "main"}, ["site"]):
        with pytest.raises(template.TemplateError):
            template.check_revisions(bad)
    assert template.recorded_revisions(state, cfg) is None  # nothing approved
    now = datetime(2026, 12, 7, tzinfo=UTC)
    for revisions, expected in ((None, None), (pins, pins)):
        template._record(
            state,
            name=cfg.e2e.template,
            dataset="anonymized",
            source="x.dump",
            sha256=None,
            approved=True,
            report={"oid": 42},
            created_at=now.isoformat(),
            now=now,
            inventory=template.TemplateInventory(["base"], 2, revisions),
        )
        assert template.recorded_revisions(state, cfg) == expected
        approved = template.TemplateInventory(
            **json.loads(
                template.current_template(state, cfg.e2e.template)["inventory_json"]
            )
        )
        assert approved.revisions == expected


def test_cli_import_passes_the_revisions_file(cfg, tmp_path, monkeypatch):
    from columba import cli, config
    from columba.controller import template

    seen = {}

    def fake(cfg, state, source, *, name, **kwargs):
        seen.update(kwargs)
        return template.Outcome(True, {}, {})

    path = tmp_path / "revisions.json"
    path.write_text(json.dumps({"addons-compassion-base/site": "b" * 40}))
    cfg = dataclasses.replace(cfg, state_dir=tmp_path / "var")
    monkeypatch.setattr(config, "load", lambda p: cfg)
    monkeypatch.setattr(template, "import_dump", fake)
    assert cli.main(["template", "import", "x.dump", "--revisions", str(path)]) == 0
    assert seen == {"revisions": {"addons-compassion-base/site": "b" * 40}}


def test_status_takes_odoo_env_s_runtime_state_over_env_setup(world):
    """Milestone 2 E1: the agent took scratch over and brought it up;
    env-setup.json still says `empty`, odoo-env's state file says `ready`."""
    env, _ = env_for(world)
    env.prepare()
    sample = json.loads(
        (Path(schemas.__file__).parent / "env-setup-sample.json").read_text()
    )
    sample["databases"]["scratch"].update(state="empty", path="none")
    sample["databases"]["scratch"].pop("failed_step", None)
    sample["databases"]["scratch"].pop("probe", None)
    assert env.status(sample)["databases"]["scratch"]["state"] == "empty"

    states = world.dirs.odoo_data / ".odoo-env" / "databases"
    states.mkdir(parents=True)
    (states / "scratch.json").write_text(
        json.dumps({"state": "ready", "installed": True, "profile": "pr"})
    )
    status = env.status(sample)
    schemas.validate_env_status(status)
    assert status["databases"]["scratch"] == {"state": "ready", "reason": None}

    # with no env-setup.json at all (the bring-up never wrote it)
    assert env.status(None)["databases"]["scratch"]["state"] == "ready"

    # an agent's failed upgrade at the PR
    (states / "scratch.json").write_text(
        json.dumps({"state": "failed", "failed_step": "upgrade", "profile": "pr"})
    )
    assert env.status(sample)["databases"]["scratch"] == {
        "state": "failed",
        "reason": "pr_step_failed",
        "step": "upgrade",
        "module": None,
    }

    # untrusted: off-enum values and links are ignored
    (states / "scratch.json").write_text(json.dumps({"state": "owned"}))
    assert env.status(sample)["databases"]["scratch"]["state"] == "empty"
    (states / "scratch.json").unlink()
    target = world.dirs.root / "elsewhere.json"
    target.write_text(json.dumps({"state": "ready"}))
    (states / "scratch.json").symlink_to(target)
    assert env.status(sample)["databases"]["scratch"]["state"] == "empty"


def test_status_says_how_old_the_stack_was_at_launch(world):
    """Story 8.5 D3; a replay's stack is dated, not synced."""
    start = dataclasses.replace(world.dirs.e2e, stack_age_hours=5.04)
    dirs = dataclasses.replace(world.dirs, e2e=start)
    env, _ = env_for(world, dirs=dirs)
    assert env.status(None)["stack_age_hours"] == 5.0
    env, _ = env_for(world, dirs=dataclasses.replace(dirs, replay=True))
    assert env.status(None)["stack_age_hours"] is None


def test_status_names_the_failed_step_and_a_module_the_stack_has(world):
    """Story 8.5 D5: what the incident says. The container wrote the module:
    a name no tree of Columba's has is dropped."""
    env, _ = env_for(world)
    env.prepare()
    step = {
        "step": "catch_up",
        "profile": "base",
        "result": "failed",
        "started_at": "2026-12-09T14:01:47+00:00",
        "finished_at": "2026-12-09T14:05:04+00:00",
        "module": "partner_x",
    }
    setup = {
        "schema_version": 1,
        "static_gate": "open",
        "ended": True,
        "databases": {
            "anon": {
                "state": "failed",
                "path": "pr_upgrade",
                "steps": [step],
                "failed_step": "catch_up",
            },
            "scratch": {"state": "ready", "path": "pr_upgrade", "steps": []},
        },
    }
    status = env.status(setup)
    assert status["databases"]["anon"] == {
        "state": "failed",
        "reason": "base_step_failed",
        "step": "catch_up",
        "module": "partner_x",
    }
    step["module"] = "jane_doe"
    assert env.status(setup)["databases"]["anon"]["module"] is None


def test_an_unchanged_dependency_that_fails_is_the_stack_s_at_any_profile(world):
    """Gate 8.5, 1: the bring-up's PR install on scratch, and an agent's
    `fresh`, whose record is odoo-env's state file only."""
    env, _ = env_for(world)
    env.prepare()
    step = {
        "step": "install",
        "profile": "pr",
        "result": "stack_failed",
        "started_at": "2026-12-09T14:01:47+00:00",
        "finished_at": "2026-12-09T14:05:04+00:00",
        "module": "partner_x",
    }
    scratch = {
        "state": "failed",
        "path": "pr_install",
        "steps": [step],
        "failed_step": "install",
    }
    setup = {
        "schema_version": 1,
        "static_gate": "open",
        "ended": True,
        "databases": {
            "anon": {"state": "ready", "path": "pr_upgrade", "steps": []},
            "scratch": scratch,
        },
    }
    status = env.status(setup)
    assert status["databases"]["scratch"]["reason"] == "stack_failed"
    from columba.controller import incidents

    (found,) = incidents.of_environment(status, RID)
    assert found.key == "scratch-install"
    assert "no pull request changes" in found.text
    assert "before any code" not in found.text

    step["result"] = "failed"  # the PR's own module
    assert env.status(setup)["databases"]["scratch"]["reason"] == "pr_step_failed"
    states = world.dirs.odoo_data / ".odoo-env" / "databases"
    states.mkdir(parents=True)
    record = {"state": "failed", "failed_step": "install", "profile": None}
    (states / "scratch.json").write_text(
        json.dumps({**record, "failed_result": "stack_failed"})
    )
    assert env.status(setup)["databases"]["scratch"]["reason"] == "stack_failed"


def test_probe_columns_are_capped_in_all_the_pr_s_first(world, monkeypatch, caplog):
    """Milestone 2 E4: 150 columns on each side would be 300, over the
    schema's 200: env.json keeps the PR's 150, then 50 of the companion's,
    and logs what it dropped."""
    real = inventory.probe_columns

    def many(changed, base, head):
        changed = list(changed)
        if not changed:
            return real(changed, base, head)
        module = "site_mod" if "site_mod" in " ".join(changed) else "acc_mod"
        return [
            inventory.ProbeColumn(
                module, "res.partner", f"f{i}", "res_partner", f"{module}_{i}", "added"
            )
            for i in range(150)
        ]

    monkeypatch.setattr(inventory, "probe_columns", many)
    env, _ = env_for(world)
    with caplog.at_level("WARNING"):
        data = env.prepare()
    schemas.validate_env(data)
    modules = [c["module"] for c in data["probe_columns"]]
    assert len(modules) == inventory.MAX_PROBE_COLUMNS
    assert modules[:150] == ["site_mod"] * 150
    assert modules[150:] == ["acc_mod"] * 50
    assert "100 probe columns over the 200 kept" in caplog.text
