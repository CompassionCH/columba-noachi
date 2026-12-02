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


# --- story 5.4 D1: installed modules that depend on the changed ones ----------


def test_dependents_are_transitive_installed_sorted_and_survive_a_cycle():
    graph = {
        "shared": ["base"],
        "site": ["shared"],
        "shop": ["site"],
        "loop_a": ["shop", "loop_b"],
        "loop_b": ["loop_a"],
        "not_installed": ["shared"],
        "other": ["base"],
    }
    installed = {"shared", "site", "shop", "loop_a", "loop_b", "other", "base"}
    found, more = impact._dependents({"shared", "other"}, graph, installed)
    assert found == {
        "other": [],
        "shared": ["loop_a", "loop_b", "shop", "site"],
    }
    assert more == {}


def test_dependents_stop_at_forty_and_count_the_rest():
    graph = {f"user_{i:02}": ["core"] for i in range(45)}
    found, more = impact._dependents({"core"}, graph, set(graph))
    assert found["core"] == [f"user_{i:02}" for i in range(40)]
    assert more == {"core": 5}


def tour_repo(tmp_path):
    """A PR repository whose head edits a JS tour, a Python tour test, a test
    without a tour and adds a tour; and a module that depends on another."""
    work = tmp_path / "work"
    git("init", "-q", "-b", "18.0", str(work))
    manifest(work, "site", "shared")
    manifest(work, "shared", "base")
    write(
        work,
        "site/static/tests/tours/flow.js",
        """
        import {registry} from "@web/core/registry";
        registry.category("web_tour.tours").add("flow", {steps: () => []});
        """,
    )
    write(
        work,
        "site/tests/test_flow.py",
        """
        class TestFlow(HttpCase):
            def test_flow(self):
                self.start_tour("/", "flow", login="admin")
        """,
    )
    write(work, "site/tests/test_model.py", "def test_x():\n    pass\n")
    write(work, "site/tests/test_old_name.py", "self.start_tour('/', 'x')\n")
    git("add", ".", cwd=work)
    git("commit", "-qm", "base", cwd=work)
    base_sha = git("rev-parse", "HEAD", cwd=work)
    git("checkout", "-qb", "feature", cwd=work)
    write(work, "site/static/tests/tours/flow.js", "// steps changed\n")
    write(work, "site/tests/test_flow.py", "# changed\n")
    write(work, "site/tests/test_model.py", "# changed\n")
    write(work, "site/static/tests/tours/new.js", '"web_tour.tours"\n')
    git("mv", "site/tests/test_old_name.py", "site/tests/test_new_name.py", cwd=work)
    manifest(work, "shop", "site")
    git("add", ".", cwd=work)
    git("commit", "-qm", "feature", cwd=work)
    head_sha = git("rev-parse", "HEAD", cwd=work)
    return work, Remote(str(work), base_sha, head_sha, "")


def test_context_gives_dependents_and_tour_edits(cfg, tmp_path, monkeypatch):
    import os

    from columba.controller.triage import triage as triage_of

    stack_dir = tmp_path / "stack"
    manifest(stack_dir, "addons-compassion-base/web/portal_site", "site")
    manifest(stack_dir, "odoo/addons/base")
    cfg = replace(cfg, e2e=replace(cfg.e2e, stack_dir=stack_dir))
    work, remote = tour_repo(tmp_path)
    head = pull_head(remote)
    files = [
        {"filename": path, "status": status, "additions": 1, "deletions": 1}
        for path, status in (
            ("site/static/tests/tours/flow.js", "modified"),
            ("site/tests/test_flow.py", "modified"),
            ("site/tests/test_model.py", "modified"),
            ("site/static/tests/tours/new.js", "added"),
            ("shop/__manifest__.py", "added"),
        )
    ]
    files.append(
        {
            "filename": "site/tests/test_new_name.py",
            "previous_filename": "site/tests/test_old_name.py",
            "status": "renamed",
            "additions": 0,
            "deletions": 0,
        }
    )
    queued = triage_of(files, cfg).to_json()
    env = {"PATH": os.environ["PATH"], "GIT_CONFIG_NOSYSTEM": "1"}
    state = State(":memory:")
    with closing(state.db):
        found = impact.context(cfg, state, head, work, env, queued)
        assert found["dependents"] is None  # no approved inventory
        assert found["dependents_more"] == {}
        assert found["tour_edits"] == [
            "site/static/tests/tours/flow.js",
            "site/tests/test_flow.py",
            "site/tests/test_new_name.py",
        ]
        monkeypatch.setattr(
            template,
            "approved_inventory",
            lambda *_: template.TemplateInventory(
                ["base", "portal_site", "shared", "shop", "site"], 1
            ),
        )
        found = impact.context(cfg, state, head, work, env, queued)
    # shop exists only in the head; portal_site only in the stack
    assert found["dependents"] == {"shop": [], "site": ["portal_site", "shop"]}
