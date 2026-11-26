from __future__ import annotations

import json
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from textwrap import dedent

import pytest

from columba.controller import impact, launcher, multi_company, stack, template
from columba.controller.state import State
from tests.test_launcher import Remote, git, pull_head


def write(root: Path, path: str, contents: str) -> None:
    file = root / path
    file.parent.mkdir(parents=True, exist_ok=True)
    file.write_text(dedent(contents), encoding="utf-8")


def manifest(root: Path, path: str, *depends: str) -> None:
    write(root, f"{path}/__manifest__.py", repr({"depends": list(depends)}))


def nordic_tree(root: Path) -> None:
    write(root, stack.REVISIONS, json.dumps({stack.NORDIC: "a" * 40}))
    write(
        root,
        "addons-compassion-base/.gitmodules",
        """
        [submodule "shared"]
          path = nested/shared
          url = ../shared
        """,
    )
    manifest(root, "compassion-nordic/local", "shared")
    manifest(root, "addons-compassion-base/nested/shared/shared", "web", "missing")
    manifest(root, "odoo/addons/web", "base", "shared")
    manifest(root, "odoo/odoo/addons/base")
    manifest(root, "addons-compassion-switzerland/swiss/swiss_only")


def test_nordic_manifest_reachability(cfg, tmp_path):
    cfg = replace(cfg, e2e=replace(cfg.e2e, stack_dir=tmp_path))
    assert impact.nordic_modules(cfg) is None
    nordic_tree(tmp_path)
    assert impact.nordic_modules(cfg) == {"local", "shared", "web", "base", "missing"}


@pytest.mark.parametrize("revisions", [None, '{"odoo": "abc"}', "{"])
def test_nordic_manifest_requires_recorded_checkout(cfg, tmp_path, revisions):
    cfg = replace(cfg, e2e=replace(cfg.e2e, stack_dir=tmp_path))
    nordic_tree(tmp_path)
    if revisions is None:
        (tmp_path / stack.REVISIONS).unlink()
    else:
        write(tmp_path, stack.REVISIONS, revisions)

    assert impact.nordic_modules(cfg) is None


def test_company_domain_hint_in_inherited_view():
    source = b"""\
<data>
  <field name="provider_id" position="attributes">
    <attribute name="domain">
      [('company_id', '=', company_id)]
    </attribute>
  </field>
  <field name="journal_id" position="attributes">
    <attribute name="domain">[('active', '=', True)]</attribute>
  </field>
</data>
"""

    assert list(multi_company.xml_hints("views/provider.xml", source, {4, 8})) == [
        (4, "company_domain")
    ]


def test_job_triage_uses_the_full_pr_diff_and_changed_modules(
    cfg, tmp_path, monkeypatch
):
    stack_dir = tmp_path / "stack"
    nordic_tree(stack_dir)
    cfg = replace(
        cfg, state_dir=tmp_path / "state", e2e=replace(cfg.e2e, stack_dir=stack_dir)
    )
    work, remote = tmp_path / "work", tmp_path / "remote.git"
    git("init", "-q", "-b", "18.0", str(work))
    for module in ("shared", "private", "unchanged", "removed"):
        manifest(work, module)
    write(
        work,
        "shared/models/peer.py",
        """
        class Existing(models.Model):
            _name = "shared.existing"
            company_id = fields.Many2one("res.company")
            rate = fields.Float(company_dependent=True)
        """,
    )
    write(
        work,
        "shared/models/reads.py",
        """\
        def compute(self):
            ordinary = self.company_id
            rate = self.rate
            untouched = self.with_company(self.env.company)
            return self.search([("company_id", "=", self.env.company.id)])
        """,
    )
    write(
        work,
        "shared/rules.xml",
        """\
        <odoo>
          <record id="rule" model="ir.rule">
            <field name="domain_force">[]</field>
          </record>
        </odoo>
        """,
    )
    write(
        work, "shared/models/moved.py", "rate = fields.Float(company_dependent=True)\n"
    )
    git("add", ".", cwd=work)
    git("commit", "-qm", "ancestor", cwd=work)
    ancestor = git("rev-parse", "HEAD", cwd=work)
    write(work, "unchanged/models/base_only.py", "env = self.with_company(company)\n")
    git("add", ".", cwd=work)
    git("commit", "-qm", "base moved", cwd=work)
    base_sha = git("rev-parse", "HEAD", cwd=work)
    git("checkout", "-qb", "feature", ancestor, cwd=work)
    write(
        work,
        "shared/models/reads.py",
        """\
        def compute(self):
            ordinary = self.company_id.id
            rate = self.sudo().rate
            untouched = self.with_company(self.env.company)
            configured = self.with_company(other)
            return self.search([
                ("company_id", "in", self.env.companies.ids),
            ])
        """,
    )
    write(
        work,
        "shared/models/new model.py",
        """\
        class New(models.Model):
            _name = "shared.new"
            ratio = fields.Float(
                company_dependent=True,
            )
        """,
    )
    write(work, "shared/security/groups.xml", "<odoo/>\n")
    git("rm", "removed/__manifest__.py", "shared/rules.xml", cwd=work)
    git("mv", "shared/models/moved.py", "shared/models/renamed.py", cwd=work)
    write(work, "private/readme.md", "A change without a hint.\n")
    git("add", ".", cwd=work)
    git("commit", "-qm", "feature", cwd=work)
    head_sha = git("rev-parse", "HEAD", cwd=work)
    git("init", "-q", "--bare", str(remote))
    git(
        "push",
        "-q",
        str(remote),
        "18.0:refs/heads/18.0",
        "feature:refs/pull/7/head",
        cwd=work,
    )
    head = pull_head(Remote(str(remote), base_sha, head_sha, ""))
    queued = {"areas": [], "fan_out": True}
    state = State(":memory:")

    def approved(current, _cfg):
        assert current is state
        return template.TemplateInventory(
            ["private", "removed", "shared", "unchanged"], 2
        )

    with closing(state.db):
        with monkeypatch.context() as patch:
            patch.setattr(template, "approved_inventory", approved)
            job = launcher.prepare(
                head,
                cfg,
                "reader-token",
                remote_url=str(remote),
                triage=queued,
                state=state,
            )
        triage = json.loads(job.job.read_text())["triage"]
        write(
            job.head, "shared/models/reads.py", "self.with_company(changed_locally)\n"
        )
        (stack_dir / stack.REVISIONS).unlink()
        resumed = launcher.reuse(
            head,
            cfg,
            "reader-token",
            launcher.Resume(launcher.SESSION, job.root, "test-session"),
            review_id=job.review_id,
            remote_url=str(remote),
            triage=queued,
            state=state,
        )
        resumed_triage = json.loads(resumed.job.read_text())["triage"]
        assert resumed_triage["instances"] == {
            "ch_pl": {"modules": [], "source": "unknown"},
            "nordic": {"modules": [], "source": "unknown"},
        }
        assert resumed_triage["companies"] is None
        assert resumed_triage["mc_hints"] == triage["mc_hints"]
    assert triage["fan_out"] is True
    assert triage["instances"] == {
        "ch_pl": {"modules": ["private", "removed", "shared"], "source": "template"},
        "nordic": {"modules": ["shared"], "source": "manifests"},
    }
    assert triage["companies"] == 2
    hints = {(h["path"], h["line"], h["kind"]) for h in triage["mc_hints"]}
    assert hints >= {
        ("shared/models/new model.py", 2, "model_without_company"),
        ("shared/models/new model.py", 4, "company_dependent"),
        ("shared/models/reads.py", 3, "sudo_company_dependent"),
        ("shared/models/reads.py", 5, "with_company"),
        ("shared/models/reads.py", 7, "company_domain"),
        ("shared/rules.xml", 2, "record_rule"),
        ("shared/security/groups.xml", 1, "security_xml"),
    }
    assert not any(
        path.startswith("unchanged/")
        or path.endswith(("moved.py", "renamed.py"))
        or (path.endswith("reads.py") and line in (2, 4))
        for path, line, _ in hints
    )


def test_inventory_belongs_to_the_current_approved_database(cfg):
    from datetime import UTC, datetime
    from unittest.mock import Mock

    pg = Mock()
    pg.psql.return_value = [["base"], ["shared"], ["2"]]
    pg.database_oid.return_value = 41
    snapshot = template._inventory(pg, "b35_fixture")
    sql = pg.psql.call_args.args[0]
    assert "state = 'installed'" in sql
    assert "SELECT count(*) FROM public.res_company" in sql
    assert pg.psql.call_args.kwargs["db"] == "b35_fixture"

    state = State(":memory:")

    def record(oid, *, approved=True, inventory=None):
        template._record(
            state,
            name=cfg.e2e.template,
            dataset="fixture",
            source="fixture",
            sha256=None,
            approved=approved,
            report={"oid": oid},
            created_at="2026-11-26T00:00:00+00:00",
            now=datetime(2026, 11, 26, tzinfo=UTC),
            inventory=inventory,
        )

    with closing(state.db):
        record(41)
        assert template.approved_inventory(state, cfg, pg=pg) is None
        pg.database_oid.assert_not_called()
        record(41, inventory=snapshot)
        record(42, approved=False, inventory=snapshot)
        assert template.approved_inventory(state, cfg, pg=pg) == snapshot
        assert (
            state.db.execute(
                "SELECT inventory_json FROM templates WHERE state = 'refused'"
            ).fetchone()[0]
            is None
        )

        pg.database_oid.return_value = 43
        assert template.approved_inventory(state, cfg, pg=pg) is None
        new_inventory = template.TemplateInventory(["base"], 1)
        record(43, inventory=new_inventory)
        assert template.approved_inventory(state, cfg, pg=pg) == new_inventory
