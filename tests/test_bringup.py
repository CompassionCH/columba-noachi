"""Story 7.4a D8: the bring-up thread, with a fake Odoo and a fake psql
(tests/odoo_env_fakes.py)."""

from __future__ import annotations

import json
import time
from pathlib import Path

import pytest

from columba import schemas, session
from columba.runner import bringup, odoo_env
from columba.runner.odoo_env import databases
from tests.odoo_env_fakes import Fake

ANON, SCRATCH = session.ANON, session.SCRATCH


@pytest.fixture
def fake(tmp_path, monkeypatch):
    made = Fake(tmp_path)
    monkeypatch.setenv("FAKE_DIR", str(made.dir))
    monkeypatch.setattr(odoo_env, "BUSY_WAIT_SECONDS", 1)
    monkeypatch.setattr(databases, "STOP_GRACE_SECONDS", 2)
    monkeypatch.setattr(databases, "PBKDF2_ROUNDS", 1000)
    monkeypatch.setattr(databases, "POLL_SECONDS", 0.05)
    writes = []
    original = bringup.BringUp.write

    def write(self):
        original(self)
        data = json.loads((self.out / session.ENV_SETUP).read_text())
        schemas.validate_env_setup(data)
        writes.append(data)

    monkeypatch.setattr(bringup.BringUp, "write", write)
    made.writes = writes
    yield made
    raw = (made.out / session.DB_HISTORY).read_bytes() if made.history() else b""
    _, problems = schemas.read_jsonl(session.DB_HISTORY, raw)
    assert problems == []
    rt = made.runtime(verbose=False)
    assert rt.servers() == {}  # the bring-up leaves no server running


def bring_up(fake, *, gate=True, wait=True):
    if gate:
        fake.gate()
    up = bringup.BringUp(
        fake.env_dir / session.ENV_JSON,
        fake.out,
        runtime=fake.runtime(verbose=False),
        gate_poll=0.05,
    )
    up.start()
    if wait:
        up.join(60)
        assert fake.setup()["ended"]
    return up


def conf(call):
    return Path(call["argv"][call["argv"].index("-c") + 1]).name


def flag(call, name):
    argv = call["argv"]
    return argv[argv.index(name) + 1] if name in argv else None


def summary(calls):
    """(conf, -i, -u, shell) of each Odoo call."""
    return [
        (
            conf(c).removeprefix("odoo-").removesuffix(".conf"),
            flag(c, "-i"),
            flag(c, "-u"),
            c["argv"][0] == "shell",
        )
        for c in calls
    ]


def steps(fake, db):
    return [
        (s["step"], s["profile"], s["result"])
        for s in fake.setup()["databases"][db]["steps"]
    ]


def test_live_order_on_anon_then_the_lowest_priority_install(fake):
    fake.env["databases"][ANON]["state"] = "empty"
    fake.write()
    fake.installed(
        ANON, ["website_compassion", "account_compassion", "partner_compassion"]
    )
    bring_up(fake)
    assert summary(fake.calls()) == [
        (
            "anon-base",
            None,
            "partner_compassion,account_compassion,website_compassion",
            False,
        ),
        ("anon-pr", None, "account_compassion,website_compassion", False),
        ("scratch-pr", "l10n_ch", None, False),
        (
            "scratch-pr",
            "account_compassion,website_compassion,my_compassion,"
            "my_compassion_payment_payu_gpo,theme_compassion_2025",
            None,
            False,
        ),
        ("scratch-pr", None, None, True),
    ]
    scratch_installs = [c for c in fake.calls() if conf(c).startswith("odoo-scratch")]
    assert all("--without-demo=" in c["argv"] for c in scratch_installs[:2])
    assert steps(fake, ANON) == [
        ("catch_up", "base", "ok"),
        ("probe", "base", "ok"),
        ("upgrade", "pr", "ok"),
        ("isolate", "pr", "ok"),
    ]
    assert steps(fake, SCRATCH) == [("install", "pr", "ok"), ("fixtures", "pr", "ok")]
    setup = fake.setup()
    assert setup["static_gate"] == "open"
    assert (setup["databases"][ANON]["state"], setup["databases"][ANON]["path"]) == (
        "ready",
        "pr_upgrade",
    )
    assert setup["databases"][SCRATCH]["path"] == "pr_install"
    assert fake.runtime().state(ANON)["state"] == "ready"
    records = fake.history()
    assert {r["command"] for r in records} == {"bring_up"}
    assert fake.events() == [
        ("catch_up", ANON, "ok"),
        ("upgrade", ANON, "ok"),
        ("install", SCRATCH, "ok"),
        ("fixtures", SCRATCH, "ok"),
    ]
    assert [r["step"] for r in records] == [
        "catch_up",
        "upgrade",
        "install",
        "fixtures",
    ]


def test_not_installed_changed_module_is_installed_on_anon_with_i(fake):
    fake.env["partition"]["pr"]["install"] = ["website_new"]
    fake.env["changed_modules"]["website_new"] = {
        "repo": "compassion-website",
        "present_in": ["pr", "pr-only"],
        "installed_on_anon": False,
    }
    fake.env["copy_state"]["website_new"] = {
        "state": "not_installed",
        "basis": ["versions"],
    }
    fake.write()
    bring_up(fake)
    pr_step = [c for c in fake.calls() if conf(c) == "odoo-anon-pr.conf"][0]
    assert flag(pr_step, "-i") == "website_new"
    assert fake.setup()["databases"][ANON]["state"] == "ready"


def test_the_static_gate_holds_every_pr_step_back(fake):
    up = bring_up(fake, gate=False, wait=False)
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        anon = fake.setup()["databases"][ANON]["steps"]
        if any(s["result"] == "waiting_static" for s in anon):
            break
        time.sleep(0.05)
    time.sleep(0.3)
    assert all("-pr" not in conf(c) for c in fake.calls())
    assert fake.setup()["static_gate"] == "waiting"
    assert ("upgrade", "pr", "waiting_static") in steps(fake, ANON)
    assert ("install", "pr", "waiting_static") in steps(fake, SCRATCH)
    # A step waiting for the gate blocks no command.
    fake.runtime().require(ANON, "change")
    fake.gate()
    up.join(60)
    assert fake.setup()["ended"] and fake.setup()["static_gate"] == "open"
    assert any(conf(c) == "odoo-anon-pr.conf" for c in fake.calls())


def test_a_notes_checkpoint_does_not_open_the_gate(fake):
    fake.gate("notes")
    up = bring_up(fake, gate=False, wait=False)
    time.sleep(1)
    assert all("-pr" not in conf(c) for c in fake.calls())
    up.stop(10)


def test_replay_order_on_scratch(fake):
    fake.env["replay"] = True
    fake.env["databases"][ANON].update(state="data_only", reason="replay")
    fake.write()
    bring_up(fake)
    assert summary(fake.calls()) == [
        ("scratch-base", "l10n_ch", None, False),
        (
            "scratch-base",
            "account_compassion,website_compassion,my_compassion,"
            "my_compassion_payment_payu_gpo,theme_compassion_2025",
            None,
            False,
        ),
        ("scratch-base", None, None, True),
        ("scratch-pr", None, "account_compassion,website_compassion", False),
    ]
    installs = [c for c in fake.calls() if flag(c, "-i")]
    assert all(
        "--load-language=en_US,de_DE,fr_CH,it_IT,pl_PL" in c["argv"] for c in installs
    )
    assert all("--without-demo=all" in c["argv"] for c in installs)
    setup = fake.setup()
    assert (setup["databases"][ANON]["state"], setup["databases"][ANON]["path"]) == (
        "data_only",
        "none",
    )
    assert steps(fake, ANON) == []
    assert steps(fake, SCRATCH) == [
        ("install", "base", "ok"),
        ("fixtures", "base", "ok"),
        ("probe", "base", "ok"),
        ("upgrade", "pr", "ok"),
        ("isolate", "pr", "ok"),
    ]
    assert setup["databases"][SCRATCH]["state"] == "ready"
    assert setup["databases"][SCRATCH]["path"] == "pr_upgrade"


@pytest.mark.parametrize("copy", ["unknown", "behind", "ahead"])
def test_anon_in_a_replay_is_data_only_whatever_its_copy_state(fake, copy):
    fake.env["replay"] = True
    fake.env["databases"][ANON].update(state="data_only", reason="replay")
    for module in fake.env["copy_state"].values():
        module["state"] = copy
    fake.write()
    bring_up(fake)
    assert all(not conf(c).startswith("odoo-anon") for c in fake.calls())
    assert fake.setup()["databases"][ANON]["state"] == "data_only"


def test_an_ahead_anon_stays_data_only_and_scratch_carries_the_pr(fake):
    fake.env["databases"][ANON].update(state="data_only", reason="ahead")
    fake.env["copy_state"]["website_compassion"]["state"] = "ahead"
    fake.write()
    bring_up(fake)
    assert all(not conf(c).startswith("odoo-anon") for c in fake.calls())
    assert fake.setup()["databases"][SCRATCH]["path"] == "pr_upgrade"
    assert fake.setup()["databases"][SCRATCH]["state"] == "ready"


def test_an_unavailable_anon_puts_the_pr_path_on_scratch(fake):
    fake.env["databases"][ANON].update(state="unavailable", reason="template_missing")
    fake.write()
    bring_up(fake)
    assert fake.setup()["databases"][ANON]["state"] == "unavailable"
    assert fake.setup()["databases"][SCRATCH]["path"] == "pr_upgrade"
    assert summary(fake.calls())[-1][0] == "scratch-pr"


def test_a_failed_base_step_is_the_copys_and_scratch_takes_the_pr(fake):
    fake.rule("odoo-anon-base.conf", code=1, fail_module="partner_compassion")
    bring_up(fake)
    anon = fake.setup()["databases"][ANON]
    assert (anon["state"], anon["failed_step"]) == ("failed", "catch_up")
    assert anon["steps"][0]["result"] == "failed"
    assert anon["steps"][0]["module"] == "partner_compassion"  # story 8.5
    assert anon["steps"][0]["log"].startswith("/review/evidence/odoo/")
    assert all(conf(c) != "odoo-anon-pr.conf" for c in fake.calls())
    scratch = fake.setup()["databases"][SCRATCH]
    assert (scratch["path"], scratch["state"]) == ("pr_upgrade", "ready")


def test_a_failed_pr_step_leaves_scratch_failed_with_its_log(fake):
    fake.env["replay"] = True
    fake.env["databases"][ANON].update(state="data_only", reason="replay")
    fake.write()
    fake.rule("odoo-scratch-pr.conf", "-u", code=1)
    bring_up(fake)
    scratch = fake.setup()["databases"][SCRATCH]
    assert (scratch["state"], scratch["failed_step"]) == ("failed", "upgrade")
    upgrade = scratch["steps"][-1]
    assert (upgrade["step"], upgrade["result"]) == ("upgrade", "failed")
    log = Path(str(upgrade["log"]).replace("/review/evidence", str(fake.evidence)))
    assert log.exists()


def test_a_stack_failure_on_scratch(fake):
    fake.env["replay"] = True
    fake.env["databases"][ANON].update(state="data_only", reason="replay")
    fake.write()
    fake.rule("-i account_compassion", fail_module="partner_compassion")
    bring_up(fake)
    scratch = fake.setup()["databases"][SCRATCH]
    assert (scratch["state"], scratch["failed_step"]) == ("failed", "install")
    assert scratch["steps"][-1]["result"] == "stack_failed"
    assert fake.history()[-1]["result"] == "stack_failed"
    assert all(conf(c) != "odoo-scratch-pr.conf" for c in fake.calls())


def test_the_rehearsal_path(fake):
    fake.env["rehearsal_needed"] = True
    fake.env["rehearsal_reasons"] = ["migrations"]
    fake.write()
    bring_up(fake)
    setup = fake.setup()
    assert setup["databases"][SCRATCH]["path"] == "rehearsal"
    assert fake.events()[-1] == ("rehearsal", SCRATCH, "ok")
    assert setup["databases"][ANON]["state"] == "ready"
    assert summary(fake.calls())[-1] == (
        "scratch-pr",
        None,
        "account_compassion,website_compassion",
        False,
    )


def test_the_schema_probe_is_recorded(fake):
    fake.plan["probe"] = [
        {
            "table": "res_partner",
            "column": "donation_minimum",
            "type": "boolean",
            "default": None,
            "not_null": False,
        }
    ]
    fake.save_plan()
    bring_up(fake)
    assert fake.setup()["databases"][ANON]["probe"] == [
        {
            "table": "res_partner",
            "column": "donation_minimum",
            "profile": "base",
            "type": "boolean",
            "default": None,
            "not_null": False,
        }
    ]


def test_a_missing_probe_column_has_no_type(fake):
    bring_up(fake)
    assert fake.setup()["databases"][ANON]["probe"][0]["type"] is None


def test_stop_kills_the_running_step_and_records_cancelled(fake):
    fake.rule("odoo-anon-base.conf", sleep=60)
    up = bring_up(fake, wait=False)
    deadline = time.monotonic() + 30
    while not fake.calls() and time.monotonic() < deadline:
        time.sleep(0.05)
    started = time.monotonic()
    up.stop(20)
    assert time.monotonic() - started < 15
    setup = fake.setup()
    assert setup["ended"]
    assert steps(fake, ANON)[0] == ("catch_up", "base", "cancelled")
    assert fake.history()[-1]["result"] == "cancelled"


def test_an_agents_fresh_cancels_the_lowest_priority_install(fake):
    fake.rule("odoo-scratch-pr.conf", "-i l10n_ch", sleep=60)
    up = bring_up(fake, wait=False)
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        if any(conf(c) == "odoo-scratch-pr.conf" for c in fake.calls()):
            break
        time.sleep(0.05)
    fake.runtime(verbose=False).cancel_bringup_install()
    up.join(30)
    assert fake.setup()["ended"]
    assert steps(fake, SCRATCH)[0] == ("install", "pr", "cancelled")
    assert fake.setup()["databases"][ANON]["state"] == "ready"


def test_every_write_of_env_setup_is_valid(fake):
    bring_up(fake)
    assert len(fake.writes) > 5
    assert fake.writes[0]["databases"][ANON]["steps"] == []


def drop_owned(fake):
    return [c for c in fake.calls("psql") if "DROP OWNED BY" in c["script"]]


def wait_for(check, seconds=30):
    deadline = time.monotonic() + seconds
    while not check() and time.monotonic() < deadline:
        time.sleep(0.05)
    assert check()


def test_an_agents_fresh_before_the_gate_keeps_its_scratch(fake):
    """Gate fix Opus 3: the agent's `fresh` during anon's catch-up; the
    rehearsal's base install never resets it."""
    fake.env["rehearsal_needed"] = True
    fake.env["rehearsal_reasons"] = ["migrations"]
    fake.write()
    fake.rule("odoo-anon-base.conf", sleep=1)
    up = bring_up(fake, wait=False)
    wait_for(lambda: fake.calls())
    rt = fake.runtime(verbose=False)
    rt.cancel_bringup_install()  # what `fresh`, `rehearse` and `order` do
    rt.set_state(SCRATCH, state="ready", installed=True, profile="base")
    up.join(60)
    assert fake.setup()["ended"]
    assert drop_owned(fake) == []
    assert all(not conf(c).startswith("odoo-scratch") for c in fake.calls())
    scratch = fake.setup()["databases"][SCRATCH]
    assert (scratch["path"], scratch["state"]) == ("none", "ready")
    assert scratch["steps"] == []
    assert fake.setup()["databases"][ANON]["state"] == "ready"


def test_an_agents_fresh_after_the_gate_is_never_upgraded(fake):
    """Gate fix Opus 3: the agent's `fresh scratch --code pr` during anon's
    PR upgrade; no rehearsal is run on it or recorded."""
    fake.env["rehearsal_needed"] = True
    fake.env["rehearsal_reasons"] = ["migrations"]
    fake.write()
    fake.rule("odoo-anon-pr.conf", sleep=1)
    up = bring_up(fake, wait=False)
    wait_for(lambda: any(conf(c) == "odoo-anon-pr.conf" for c in fake.calls()))
    fake.runtime(verbose=False).cancel_bringup_install()
    up.join(60)
    assert all(conf(c) != "odoo-scratch-pr.conf" for c in fake.calls())
    scratch = fake.setup()["databases"][SCRATCH]
    assert scratch["path"] == "none" and "probe" not in scratch
    assert steps(fake, SCRATCH)[-1] == ("upgrade", "pr", "cancelled")
    assert not any(s[2] == "waiting_static" for s in steps(fake, SCRATCH))


def test_the_bringup_waits_for_an_agents_hold(fake):
    """Gate fix Astra A5: the bring-up changes a database through the hold-
    aware lifecycle, so it never upgrades one the agent holds."""
    rt = fake.runtime(verbose=False)
    assert rt.claim_hold(ANON, "agent") is None
    up = bring_up(fake, wait=False)
    time.sleep(1)
    assert all(not conf(c).startswith("odoo-anon") for c in fake.calls())
    assert steps(fake, ANON) == []  # not `running`: the agent is not blocked
    assert rt.release_hold(ANON, "agent") is None
    up.join(60)
    assert fake.setup()["databases"][ANON]["state"] == "ready"
