"""Story 5.5: company contexts, from the hand-over's decision to phase B.

The decision is pure (`columba.contexts`). Phase B runs the fake `odoo-bin`
of test_runner_e2e, with a fake `odoo-bin shell` in front of it that plays
the contexts script, and the fake `psql` on PATH.
"""

import copy
import json

import pytest

from columba import contexts
from columba.controller import e2e as checks
from columba.runner import browser, e2e
from tests.test_runner_e2e import (  # noqa: F401 - fixtures
    FAKE_ODOO,
    HEAD,
    PLAN,
    cases_json,
    odoo,
    outcomes,
    paths,
    plan,
)

HINT = [{"path": "m/models/x.py", "line": 3, "kind": "company_domain"}]
AFFECTED = [{"instance": "ch_pl", "expected": "affected", "why": "x"}]

# --- D2, D7: which asked contexts run --------------------------------------------


def plan_with(browser_contexts=("ch_only", "pl_only"), tour_contexts=()):
    data = copy.deepcopy(PLAN)
    data["browser"][0]["contexts"] = list(browser_contexts)
    data["tours"][0]["contexts"] = list(tour_contexts)
    return data


@pytest.mark.parametrize(
    ("triage", "impact", "reason"),
    [
        ({"companies": 2, "mc_hints": HINT}, None, None),
        ({"companies": 3, "mc_hints": []}, AFFECTED, None),
        ({"companies": 1, "mc_hints": HINT}, AFFECTED, "not_multi_company"),
        ({"companies": None, "mc_hints": HINT}, None, "not_multi_company"),
        ({"companies": True, "mc_hints": HINT}, None, "not_multi_company"),
        (None, AFFECTED, "not_multi_company"),
        ({"companies": 2, "mc_hints": []}, None, "no_company_hint"),
        ({"companies": 2}, [{**AFFECTED[0], "expected": "unknown"}], "no_company_hint"),
    ],
)
def test_contexts_run_with_two_companies_and_a_hint_or_an_affected_row(
    triage, impact, reason
):
    decided = contexts.decide(plan_with(tour_contexts=["both_pl"]), triage, impact)
    if reason is None:
        assert decided == {
            "T1": {"runs": ["both_pl"], "dropped": {}},
            "B1": {"runs": ["ch_only", "pl_only"], "dropped": {}},
        }
    else:
        assert decided == {
            "T1": {"runs": [], "dropped": {"both_pl": reason}},
            "B1": {"runs": [], "dropped": {"ch_only": reason, "pl_only": reason}},
        }


def test_items_without_contexts_are_left_out_of_the_map():
    assert contexts.decide(plan_with(()), {"companies": 2, "mc_hints": HINT}, []) == {}


def test_browser_runs_count_checks_times_contexts():
    data = plan_with(("ch_only", "pl_only", "both_ch"))
    data["browser"].append({**data["browser"][0], "id": "B2", "contexts": []})
    assert contexts.browser_runs(data) == 4


# --- D7: both sides expand the same ids --------------------------------------------

KEPT = {
    "T1": {"runs": ["both_ch", "both_pl"], "dropped": {}},
    "B1": {"runs": ["ch_only", "pl_only"], "dropped": {}},
}
DROPPED = {
    "T1": {"runs": [], "dropped": {"both_ch": "no_company_hint"}},
    "B1": {"runs": [], "dropped": {"pl_only": "no_company_hint"}},
}


def inventory(contexts_map=None):
    data = {
        "schema_version": 2,
        "head_sha": HEAD,
        "upgrade": ["website_crm_request"],
        "install": [],
        "tours": {"T1": {"test_a": "expected", "test_b": "skipped_in_base"}},
    }
    if contexts_map is not None:
        data["contexts"] = contexts_map
    return data


@pytest.mark.parametrize(
    ("contexts_map", "ids"),
    [
        (
            KEPT,
            [
                "T1.test_a@both_ch",
                "T1.test_a@both_pl",
                "T1.test_b@both_ch",
                "T1.test_b@both_pl",
                "B1@ch_only",
                "B1@pl_only",
            ],
        ),
        (DROPPED, ["T1.test_a", "T1.test_b", "B1"]),
        (None, ["T1.test_a", "T1.test_b", "B1"]),
    ],
)
def test_the_runner_and_the_check_expect_the_same_ids(contexts_map, ids):
    the_plan = plan_with(tour_contexts=["both_ch", "both_pl"])
    expected = inventory(contexts_map)
    runner_ids = [case_id for case_id, *_ in e2e.expected_cases(expected)]
    runner_ids += [case_id for case_id, *_ in e2e.browser_runs(the_plan, expected)]
    assert runner_ids == ids
    assert list(checks._slots(the_plan, expected)) == ids


# --- D3, D4, D5: phase B ------------------------------------------------------------

FAKE_SHELL = r"""
import json, os, sys
if sys.argv[1:2] == ["shell"]:
    script = sys.stdin.read()
    if "COLUMBA_CONTEXTS" in script:
        with open(os.environ["FAKE_CONTEXTS"], "w") as f:
            json.dump(
                {
                    "args": sys.argv[1:],
                    "script": script,
                    "passwords": [
                        os.environ.get("COLUMBA_CH_PASSWORD"),
                        os.environ.get("COLUMBA_PL_PASSWORD"),
                    ],
                    "secret": "GH_TOKEN" in os.environ,
                },
                f,
            )
        companies = json.loads(os.environ.get("FAKE_COMPANIES", '{"CH": 1, "PL": 3}'))
        if os.environ.get("FAKE_CONTEXTS_EXIT"):
            sys.exit(1)
        print("2026-12-02 10:00:00,000 7 INFO db odoo.modules.loading: loaded")
        print("COLUMBA_CONTEXTS " + json.dumps(
            {"companies": companies, "admin": 2, "admin_company": 1}
        ))
    sys.exit(0)
"""


@pytest.fixture
def phase_b(odoo, tmp_path, monkeypatch):  # noqa: F811
    script = tmp_path / "odoo-bin-shell"
    script.write_text(FAKE_SHELL + FAKE_ODOO)
    record = tmp_path / "contexts.json"
    monkeypatch.setenv("FAKE_CONTEXTS", str(record))

    def make(contexts_map=KEPT, **kw):
        the_plan = plan(**{k: v for k, v in plan_with(**kw).items() if k != "head_sha"})
        ctx = odoo(expected=inventory(contexts_map), plan_=the_plan)
        ctx.odoo_bin = str(script)
        ctx.shell = lambda: json.loads(record.read_text()) if record.exists() else None
        return ctx

    return make


def test_each_context_runs_and_the_admin_company_is_set_then_restored(
    paths,  # noqa: F811
    odoo,  # noqa: F811
    phase_b,
):
    ctx = phase_b(tour_contexts=["both_ch", "both_pl"])
    data = e2e.run(ctx)
    assert data == cases_json(paths)
    assert data["schema_version"] == 2
    assert data["setup"]["contexts"] == {
        "ch_only": "ok",
        "pl_only": "ok",
        "both_ch": "ok",
        "both_pl": "ok",
    }
    assert outcomes(data) == {
        "T1.test_a@both_ch": "pass",
        "T1.test_a@both_pl": "pass",
        "T1.test_b@both_ch": "skipped",
        "T1.test_b@both_pl": "skipped",
        "B1@ch_only": "blocked",  # no agent session to run it
        "B1@pl_only": "blocked",
    }
    assert {c["id"]: c["context"] for c in data["cases"]}["B1@pl_only"] == "pl_only"
    # One tour run per context, each after the admin's company was set.
    tour_runs = [c for c in odoo.calls() if "--test-enable" in c["args"]]
    assert len(tour_runs) == 2
    updates = [line for line in odoo.psql().splitlines() if "res_users" in line]
    assert [u.split("-c ", 1)[1] for u in updates] == [
        "UPDATE res_users SET company_id = 1 WHERE id = 2;",
        "UPDATE res_users SET company_id = 3 WHERE id = 2;",
        "UPDATE res_users SET company_id = 1 WHERE id = 2;",  # restored
    ]
    assert (paths.review / "evidence" / "tours@both_pl.log").is_file()
    # The passwords went in the environment only, never in argv or the script.
    shell = ctx.shell()
    passwords = shell["passwords"]
    assert all(passwords) and passwords[0] != passwords[1]
    assert not any(p in json.dumps(shell["args"]) for p in passwords)
    assert not any(p in shell["script"] for p in passwords)
    assert not shell["secret"]
    assert ctx.contexts.passwords == {
        "columba_ch": passwords[0],
        "columba_pl": passwords[1],
    }
    assert ("contexts", "ok") in _events(paths)


def _events(paths):  # noqa: F811
    from columba import phases

    found, problems = phases.read_events((paths.out / "phases.jsonl").read_bytes())
    assert problems == []
    return [(e.phase, e.outcome) for e in found]


class Records(list):
    """A tiny Odoo recordset: what the contexts script uses."""

    @property
    def id(self):
        assert len(self) == 1
        return self[0].id

    @property
    def ids(self):
        return [r.id for r in self]

    def filtered(self, keep):
        return Records(r for r in self if keep(r))


class FakeModel:
    """`search` ignores its domain, as Odoo 18 does for a domain on the
    computed, non-searchable `res.company.country_id`."""

    def __init__(self, records):
        self.records = records
        self.created = []

    def sudo(self):
        return self

    def with_context(self, **kw):
        return self

    def search(self, domain):
        return Records(self.records)

    def create(self, values):
        self.created.append(values)


def run_script(companies):
    from types import SimpleNamespace as NS

    company_model = FakeModel(
        [NS(id=i, country_id=NS(code=code)) for i, code in companies]
    )
    users = FakeModel([])
    writes = []
    admin = NS(
        id=2,
        company_id=NS(id=1),
        groups_id=Records([NS(id=7), NS(id=9)]),
        write=writes.append,
    )
    models = {"res.company": company_model, "res.users": users}

    class Env:
        ref = staticmethod(lambda xmlid: admin)
        cr = NS(commit=lambda: None)

        def __getitem__(self, name):
            return models[name]

    printed = []
    passwords = {"COLUMBA_CH_PASSWORD": "a", "COLUMBA_PL_PASSWORD": "b"}
    import os
    from unittest import mock

    with mock.patch.dict(os.environ, passwords):
        exec(e2e.CONTEXTS_SCRIPT, {"env": Env(), "print": printed.append})
    (line,) = printed
    assert line.startswith(e2e.CONTEXTS_MARK)
    return json.loads(line[len(e2e.CONTEXTS_MARK) :]), users.created, writes


def test_the_script_filters_companies_by_country_in_python():
    """Odoo 18 cannot search `res.company.country_id`: the script must not
    rely on a domain on it (the fake search returns every company)."""
    found, created, writes = run_script([(1, None), (3, "CH"), (5, "PL")])
    assert found == {"companies": {"CH": 3, "PL": 5}, "admin": 2, "admin_company": 1}
    assert [(u["login"], u["company_id"], u["company_ids"]) for u in created] == [
        ("columba_ch", 3, [(6, 0, [3])]),
        ("columba_pl", 5, [(6, 0, [5])]),
    ]
    assert all(u["groups_id"] == [(6, 0, [7, 9])] for u in created)
    assert [u["password"] for u in created] == ["a", "b"]
    assert writes == [{"company_ids": [(4, 3), (4, 5)]}]


def test_the_script_wants_exactly_one_company_per_country():
    found, created, writes = run_script([(1, "CH"), (3, "CH"), (5, None)])
    assert found["companies"] == {"CH": None, "PL": None}
    assert created == [] and writes == []


def test_a_missing_pl_company_blocks_its_runs(paths, odoo, phase_b, monkeypatch):  # noqa: F811
    monkeypatch.setenv("FAKE_COMPANIES", '{"CH": 1, "PL": null}')
    ctx = phase_b(tour_contexts=["both_ch", "both_pl"])
    data = e2e.run(ctx)
    assert data["setup"]["contexts"] == {
        "ch_only": "ok",
        "pl_only": "company_not_found",
        "both_ch": "company_not_found",
        "both_pl": "company_not_found",
    }
    assert outcomes(data)["T1.test_a@both_ch"] == "blocked"
    assert not [c for c in odoo.calls() if "--test-enable" in c["args"]]
    assert "res_users" not in odoo.psql()
    assert ("contexts", "failed") in _events(paths)
    # The check reads them back as blocked, with the reason the render shows.
    expected = inventory(KEPT)
    slots = checks._slots(ctx.plan, expected)
    assert (
        checks.check_cases(data, head_sha=HEAD, dataset="anonymized", slots=slots) == []
    )
    rows = checks._rows(slots, data["cases"], statuses=data["setup"]["contexts"])
    pl = next(r for r in rows if r.context == "pl_only")
    assert (pl.outcome, pl.context_status) == ("blocked", "company_not_found")


def test_a_failed_contexts_step_blocks_every_context(paths, odoo, phase_b, monkeypatch):  # noqa: F811
    monkeypatch.setenv("FAKE_CONTEXTS_EXIT", "1")
    data = e2e.run(phase_b({"B1": KEPT["B1"]}))
    assert data["setup"]["contexts"] == {"ch_only": "failed", "pl_only": "failed"}
    # The tours without a context still run.
    assert outcomes(data)["T1.test_a"] == "pass"


def test_no_context_kept_means_no_contexts_step(paths, odoo, phase_b):  # noqa: F811
    ctx = phase_b(DROPPED)
    data = e2e.run(ctx)
    assert "contexts" not in data["setup"]
    assert set(outcomes(data)) == {"T1.test_a", "T1.test_b", "B1"}
    assert ctx.shell() is None
    assert all(c["context"] is None for c in data["cases"])


def test_the_browser_message_lists_each_run_with_its_login(odoo, phase_b):  # noqa: F811
    ctx = phase_b(
        {"B1": {"runs": ["ch_only", "pl_only", "both_pl"], "dropped": {}}},
        browser_contexts=["ch_only", "pl_only", "both_pl"],
    )
    ctx.contexts = e2e.Contexts(
        statuses={"ch_only": "ok", "pl_only": "company_not_found", "both_pl": "ok"},
        companies={"CH": 1, "PL": 3},
        passwords={"columba_ch": "ch-pw-1", "columba_pl": "pl-pw-2"},
        admin=2,
        admin_company=1,
    )
    cases = browser.Cases(ctx)
    cases.block_not_ready()
    assert cases.unrecorded() == ["B1@ch_only", "B1@both_pl"]
    assert cases.results() == [
        {
            "id": "B1@pl_only",
            "plan_id": "B1",
            "layer": "browser",
            "context": "pl_only",
            "outcome": "blocked",
            "failed_step": None,
            "issue": None,
            "duration_s": None,
        }
    ]
    text = browser.message(ctx, "admin-pw", cases)
    block = json.loads(text.split("<cases>\n", 1)[1].split("\n</cases>", 1)[0])
    assert [item["id"] for item in block] == ["B1@ch_only", "B1@both_pl"]
    assert "login `columba_ch` and password `ch-pw-1`" in block[0]["run_as"]
    assert "pl-pw-2" not in text  # its run is blocked, not listed
    assert "company id 3" in block[1]["run_as"] and "`cids`" in block[1]["run_as"]
    # The session cookie is per host: log in on the case's own host first.
    for item in block:
        assert item["run_as"].startswith("on the host the case runs on")
        assert "log in at `/web/login` there" in item["run_as"]
    assert "on that host" in block[1]["run_as"]
    assert "Odoo's session cookie belongs to one host" in text
    assert "admin-pw" in text  # the admin login, as before
    # The tools take the suffixed id, in order.
    assert cases.start({"id": "B1@both_pl"})["is_error"]
    assert not cases.start({"id": "B1@ch_only"}).get("is_error")
    recorded = cases.record({"id": "B1@ch_only", "outcome": "pass"})
    assert (
        recorded["content"][0]["text"] == "Case B1@ch_only recorded. Next: B1@both_pl."
    )


def test_a_run_without_context_is_listed_as_before(odoo, phase_b):  # noqa: F811
    ctx = phase_b(None, browser_contexts=())
    text = browser.message(ctx, "admin-pw")
    block = json.loads(text.split("<cases>\n", 1)[1].split("\n</cases>", 1)[0])
    assert [item["id"] for item in block] == ["B1"]
    assert "run_as" not in block[0]


def test_a_tour_class_not_found_stays_missing_in_an_unset_context(
    odoo,  # noqa: F811
    phase_b,
):
    from columba.runner import tours

    ctx = phase_b(tour_contexts=["both_pl"])
    ctx.expected = {**inventory({"T1": {"runs": ["both_pl"], "dropped": {}}})}
    ctx.expected["tours"] = {"T1": {}}
    ctx.contexts = e2e.Contexts(statuses={"both_pl": "company_not_found"})
    found = tours.run(ctx)
    assert [(c["id"], c["outcome"]) for c in found] == [("T1@both_pl", "missing")]
    slots = checks._slots(ctx.plan, ctx.expected)
    data = {
        "schema_version": 2,
        "head_sha": HEAD,
        "dataset": "anonymized",
        "setup": {
            "upgrade": "ok",
            "server": "ok",
            "contexts": {"both_pl": "company_not_found"},
        },
        "cases": found,
    }
    assert (
        checks.check_cases(data, head_sha=HEAD, dataset="anonymized", slots=slots) == []
    )


def test_the_admin_company_is_restored_when_a_context_run_fails(
    odoo,  # noqa: F811
    phase_b,
    monkeypatch,
):
    from columba.runner import tours

    ctx = phase_b(tour_contexts=["both_ch", "both_pl"])
    ctx.contexts = e2e.Contexts(
        statuses={"both_ch": "ok", "both_pl": "ok"},
        companies={"CH": 1, "PL": 3},
        admin=2,
        admin_company=4,
    )
    real = tours.run_once

    def run_once(ctx_, cases, *args):
        if cases[0].context == "both_pl":
            raise RuntimeError("cut")
        return real(ctx_, cases, *args)

    monkeypatch.setattr(tours, "run_once", run_once)
    with pytest.raises(RuntimeError):
        tours.run(ctx)
    updates = [line for line in odoo.psql().splitlines() if "res_users" in line]
    assert [u.split("-c ", 1)[1] for u in updates] == [
        "UPDATE res_users SET company_id = 1 WHERE id = 2;",
        "UPDATE res_users SET company_id = 3 WHERE id = 2;",
        "UPDATE res_users SET company_id = 4 WHERE id = 2;",  # restored
    ]
