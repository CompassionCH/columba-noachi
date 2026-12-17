"""Story 7.4a: `odoo-env`'s databases and servers (every command but
`test`), with a fake Odoo and a fake psql (tests/odoo_env_fakes.py)."""

from __future__ import annotations

import base64
import contextlib
import hashlib
import json
import os
import re
import signal
import subprocess
import sys
import threading
import time
import urllib.request
from pathlib import Path

import pytest

from columba import schemas, session
from columba.runner import fixtures as fixture_script
from columba.runner import odoo_env
from columba.runner.odoo_env import databases, testing
from tests.odoo_env_fakes import Fake

ANON, SCRATCH = session.ANON, session.SCRATCH


@pytest.fixture
def fake(tmp_path, monkeypatch):
    made = Fake(tmp_path)
    monkeypatch.setenv("FAKE_DIR", str(made.dir))
    monkeypatch.delenv(odoo_env.HOLDER_ENV, raising=False)
    monkeypatch.setattr(odoo_env, "BUSY_WAIT_SECONDS", 1)
    monkeypatch.setattr(databases, "STOP_GRACE_SECONDS", 2)
    monkeypatch.setattr(databases, "PBKDF2_ROUNDS", 1000)
    monkeypatch.setattr(databases, "POLL_SECONDS", 0.05)
    monkeypatch.setattr(databases, "LOGIN_POLL_SECONDS", 0.05)
    yield made
    rt = made.runtime(verbose=False)
    for db in session.DATABASES:
        rt.stop_server(db)
    raw = (made.out / session.DB_HISTORY).read_bytes() if made.history() else b""
    records, problems = schemas.read_jsonl(session.DB_HISTORY, raw)
    assert problems == [], problems  # every record valid against its schema


def odoo(fake, *argv, runtime=None):
    """Run a command in this process as main() would: its exit code."""
    rt = runtime or fake.runtime()
    try:
        return databases.run(odoo_env.parse(list(argv)), rt)
    except odoo_env.OdooEnvError as error:
        print(f"odoo-env: {error}", file=sys.stderr)
        return error.code


def installed(fake, db=SCRATCH, profile=session.BASE):
    fake.runtime(verbose=False).set_state(db, installed=True, profile=profile)


def confs(calls):
    return [Path(c["argv"][c["argv"].index("-c") + 1]).name for c in calls]


def flag(call, name):
    argv = call["argv"]
    return argv[argv.index(name) + 1] if name in argv else None


# --- argv, environment, paths ------------------------------------------------


def test_argv_and_conf_per_database_and_profile(fake):
    rt = fake.runtime()
    argv = rt.odoo_argv(ANON, "pr-only", ["-u", "website_compassion"])
    assert argv == [
        sys.executable,
        str(fake.odoo),
        "-c",
        str(fake.env_dir / "odoo-anon-pr-only.conf"),
        "--max-cron-threads=0",
        "-u",
        "website_compassion",
    ]
    shell = rt.odoo_argv(SCRATCH, "base", ["shell", "--no-http"])
    assert shell[2:5] == ["shell", "-c", str(fake.env_dir / "odoo-scratch-base.conf")]


def test_odoo_gets_no_review_secret(fake, monkeypatch):
    for name in ("GH_TOKEN", "ANTHROPIC_AUTH_TOKEN", "PGPASSWORD"):
        monkeypatch.setenv(name, "x")
    env = fake.runtime().odoo_environ()
    assert not {"GH_TOKEN", "ANTHROPIC_AUTH_TOKEN", "PGPASSWORD"} & set(env)


def test_logs_are_numbered_across_runtimes(fake, capsys):
    first = fake.runtime().log_path("upgrade")
    second = fake.runtime().log_path("serve")
    assert (first.name, second.name) == ("1-upgrade.log", "2-serve.log")
    assert str(first) in capsys.readouterr().out


def test_a_missing_env_json_is_not_ready(tmp_path):
    with pytest.raises(odoo_env.NotReady):
        databases.load_runtime(env_dir=tmp_path)


# --- states and refusals -----------------------------------------------------


def test_data_only_anon_is_queried_never_upgraded_or_served(fake):
    fake.env["databases"][ANON].update(state="data_only", reason="replay")
    fake.write()
    assert odoo(fake, "upgrade", ANON, "--code", "base") == odoo_env.EXIT_NOT_READY
    assert odoo(fake, "serve", ANON, "--code", "base") == odoo_env.EXIT_NOT_READY
    assert odoo(fake, "shell", ANON, "--code", "base", str(write(fake, "q.py"))) == 0
    assert odoo(fake, "psql", ANON, "--", "-c", "select 1") == 0
    assert odoo(fake, "run", ANON, "--code", "base", "--", "--version") == 0


def test_run_on_a_data_only_anon_only_queries(fake):
    """Milestone 2 E2: a server launch or another subcommand through `run`
    would serve or change a data_only anon; only queries pass."""
    fake.env["databases"][ANON].update(state="data_only", reason="replay")
    fake.write()
    for args in (
        [],
        ["--stop-after-init"],
        ["--no-http"],
        ["-p", "8070"],
        ["neutralize"],
        ["populate"],
        ["-u", "base"],
        ["shell", "-i", "x"],
    ):
        assert (
            odoo(fake, "run", ANON, "--code", "base", "--", *args)
            == odoo_env.EXIT_NOT_READY
        ), args
    assert fake.calls() == []
    assert odoo(fake, "run", ANON, "--code", "base", "--", "--help") == 0
    assert odoo(fake, "run", ANON, "--code", "base", "--", "shell") == 0


def test_run_purpose():
    assert databases.run_purpose([]) == "serve"
    assert databases.run_purpose(["--version"]) == "query"
    assert databases.run_purpose(["shell", "--no-http"]) == "query"
    assert databases.run_purpose(["-i", "m"]) == "change"
    assert databases.run_purpose(["db", "--help"]) == "serve"


def test_data_only_messages(fake, capsys):
    fake.env["databases"][ANON].update(state="data_only", reason="ahead")
    fake.write()
    odoo(fake, "upgrade", ANON, "--code", "base")
    assert "later version" in capsys.readouterr().err


def test_unavailable_refuses_everything_but_status(fake):
    fake.env["databases"][ANON].update(state="unavailable", reason="template_missing")
    fake.write()
    for argv in (
        ("psql", ANON),
        ("shell", ANON, "--code", "base"),
        ("isolate", ANON),
        ("serve", ANON, "--code", "base"),
    ):
        assert odoo(fake, *argv) == odoo_env.EXIT_NOT_READY, argv
    assert odoo(fake, "status") == 0


def test_empty_scratch_refuses_serve_shell_and_test_until_an_install(fake):
    assert odoo(fake, "serve", SCRATCH, "--code", "base") == odoo_env.EXIT_NOT_READY
    assert odoo(fake, "shell", SCRATCH, "--code", "base", str(write(fake, "q.py"))) == 5
    rt = fake.runtime()
    with pytest.raises(odoo_env.NotReady):
        rt.require(SCRATCH, "serve")  # what `test` without -u/-i asks
    rt.require(SCRATCH, "change")  # an install is allowed


def test_run_refuses_the_database_and_the_addons_path(fake):
    for args in (
        ["--database", "x"],
        ["-d", "x"],
        ["-dx"],
        ["--db_host=x"],
        ["--addons-path=/tmp"],
        ["-c", "/tmp/odoo.conf"],
    ):
        assert odoo(fake, "run", ANON, "--code", "base", "--", *args) == 6, args
    assert fake.calls() == []


def test_run_with_an_update_takes_the_lock_isolates_and_records(fake):
    fake.installed(ANON, ["website_compassion"])
    code = odoo(fake, "run", ANON, "--code", "base", "--", "-u", "website_compassion")
    assert code == 0
    assert any("ir_cron" in c["script"] for c in fake.calls("psql"))
    record = fake.history()[-1]
    assert (record["command"], record["upgraded"]) == ("run", ["website_compassion"])
    assert fake.events() == [("upgrade", ANON, "ok")]


def write(fake, name, text="print('hi')\n", where=None):
    path = (where or fake.root) / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    return path


def test_shell_copies_its_script_and_refuses_a_read_only_companion(fake):
    fake.env["companions"][0].update(eligibility="read_only", reason="outside_roster")
    fake.write()
    script = write(
        fake, "x.py", where=fake.companions / "compassion-accounting" / "head" / "tools"
    )
    assert odoo(fake, "shell", ANON, "--code", "base", str(script)) == 6
    own = write(fake, "mine.py", "print(env.cr.dbname)\n")
    assert odoo(fake, "shell", ANON, "--code", "base", str(own)) == 0
    copies = list((fake.evidence / "scripts").iterdir())
    assert [p.read_text() for p in copies] == ["print(env.cr.dbname)\n"]
    assert fake.calls()[-1]["stdin"] == "print(env.cr.dbname)\n"
    assert fake.history()[-1]["command"] == "shell"


def test_a_run_companion_script_runs(fake):
    script = write(
        fake, "x.py", where=fake.companions / "compassion-accounting" / "merged"
    )
    assert odoo(fake, "shell", ANON, "--code", "base", str(script)) == 0


# --- partition, upgrade, isolation -------------------------------------------


def test_partition_installs_where_a_module_first_exists(fake):
    fake.env["changed_modules"]["website_new"] = {
        "repo": "compassion-website",
        "present_in": ["pr", "pr-only"],
        "installed_on_anon": False,
    }
    fake.env["changed_modules"]["accounting_new"] = {
        "repo": "compassion-accounting",
        "present_in": ["pr", "companions-only"],
        "installed_on_anon": False,
    }
    fake.write()
    fake.installed(SCRATCH, ["website_compassion", "account_compassion"])
    rt = fake.runtime()
    assert rt.partition(SCRATCH, "pr", [], []) == (
        ["accounting_new", "website_new"],
        ["account_compassion", "website_compassion"],
    )
    assert rt.partition(SCRATCH, "pr-only", [], []) == (
        ["website_new"],
        ["account_compassion", "website_compassion"],
    )
    assert rt.partition(SCRATCH, "pr", ["website_compassion"], ["website_new"]) == (
        ["website_new"],
        ["website_compassion"],
    )
    with pytest.raises(odoo_env.UsageError, match="website_new"):
        rt.partition(SCRATCH, "pr", ["website_new"], [])


def test_an_explicit_update_of_an_absent_module_exits_usage(fake, capsys):
    fake.gate()
    fake.installed(ANON, ["website_compassion"])
    assert odoo(fake, "upgrade", ANON, "-u", "nope_module") == odoo_env.EXIT_USAGE
    assert "nope_module" in capsys.readouterr().err
    assert fake.calls() == []


def test_upgrade_of_anon_uses_env_partition_then_isolates(fake):
    fake.gate()
    fake.env["partition"]["pr"]["install"] = ["new_module"]
    fake.write()
    fake.installed(ANON, ["website_compassion", "account_compassion"])
    assert odoo(fake, "upgrade", ANON) == 0
    call = fake.calls()[-1]
    assert confs([call]) == ["odoo-anon-pr.conf"]
    assert flag(call, "-i") == "new_module"  # not installed on anon: -i
    assert flag(call, "-u") == "account_compassion,website_compassion"
    assert "--load-language" not in " ".join(call["argv"])  # anon keeps its own
    assert any("ir_cron" in c["script"] for c in fake.calls("psql"))
    record = fake.history()[-1]
    assert (record["installed"], record["profile"]) == (["new_module"], "pr")
    assert record["requested"] == ["new_module"]
    assert record["shas"] == {
        "compassion-website": "a" * 40,
        "compassion-accounting": "b" * 40,
    }
    assert fake.runtime().state(ANON)["state"] == "ready"


def test_history_records_what_odoo_installed_not_what_was_asked(fake):
    # diagnosis of the #443 replay: a module Odoo skipped was listed as installed
    fake.gate()
    fake.env["partition"]["pr"]["install"] = ["new_module", "skipped_module"]
    fake.write()
    fake.installed(ANON, ["website_compassion", "account_compassion"])
    fake.rule("skipped_module", ignore=["skipped_module"])
    assert odoo(fake, "upgrade", ANON) == 0
    record = fake.history()[-1]
    assert record["requested"] == ["new_module", "skipped_module"]
    assert record["installed"] == ["new_module"]


def test_history_of_a_failed_install_records_nothing_installed(fake):
    fake.gate()
    fake.env["partition"]["pr"]["install"] = ["new_module"]
    fake.write()
    fake.installed(ANON, ["website_compassion", "account_compassion"])
    fake.rule("new_module", code=1)
    assert odoo(fake, "upgrade", ANON) != 0
    record = fake.history()[-1]
    assert (record["result"], record["requested"], record["installed"]) == (
        "failed",
        ["new_module"],
        [],
    )


def test_isolation_sets_the_admin_password_and_the_wiring(fake):
    fake.env["wiring"]["public"] = {
        "payu_gpo_pos_id": "300746",
        "connect_client": "dummy-client",
    }
    fake.write()
    script = fake.runtime().isolate_script(SCRATCH)
    assert "admin-secret" not in script
    hashed = script.split("password = '")[1].split("'")[0]
    _, scheme, rounds, salt, digest = hashed.split("$")

    def ab64(text):
        text = text.replace(".", "+")
        return base64.b64decode(text + "=" * (-len(text) % 4))

    assert scheme == "pbkdf2-sha512"
    expected = hashlib.pbkdf2_hmac("sha512", b"admin-secret", ab64(salt), int(rounds))
    assert ab64(digest) == expected
    port = fake.env["databases"][SCRATCH]["port"]
    assert f"http://localhost:{port}" in script  # web.base.url
    assert f".localhost:{port}'" in script  # website domains
    assert "('payu_gpo_pos_id', '300746')" in script
    assert "'message_center_compassion.connect_client', 'dummy-client'" in script
    assert "'message_center_compassion.connect_secret', 'columba-dummy'" in script
    assert "UPDATE ir_cron SET active = false" in script


def test_payu_sandbox_values_wire_scratch_whatever_anons_wiring(fake):
    """Gate fix Opus 5: anon unavailable leaves `payments.payu` null; the
    fixture's PayU provider on scratch still gets the public sandbox
    values."""
    fake.env["wiring"]["payments"]["payu"] = None
    fake.env["wiring"]["public"] = {"payu_gpo_pos_id": "300746"}
    fake.write()
    rt = fake.runtime()
    assert "('payu_gpo_pos_id', '300746')" in rt.isolate_script(SCRATCH)
    assert "('payu_gpo_pos_id', '300746')" not in rt.isolate_script(ANON)


def test_isolate_command_runs_through_psql_on_stdin(fake):
    installed(fake)
    assert odoo(fake, "isolate", SCRATCH) == 0
    call = fake.calls("psql")[-1]
    assert call["password_in_env"] and "role-secret" not in " ".join(call["argv"])
    assert "-f" in call["argv"] and "ir_cron" in call["script"]
    record = fake.history()[-1]
    assert (record["command"], record["profile"]) == ("isolate", "base")


# --- the static gate inside commands -----------------------------------------


def test_login_isolate_and_fixtures_run_at_base_before_the_gate(fake):
    installed(fake, profile="pr")
    assert odoo(fake, "login", SCRATCH, "ch_only") == 0
    assert odoo(fake, "fixtures", SCRATCH) == 0
    assert odoo(fake, "isolate", SCRATCH) == 0
    shells = [c for c in fake.calls() if c["argv"][0] == "shell"]
    assert confs(shells) == ["odoo-scratch-base.conf"] * 2
    assert [r["profile"] for r in fake.history()][-1] == "base"
    fake.gate()
    assert odoo(fake, "login", SCRATCH, "ch_only") == 0
    assert confs(fake.calls()[-1:]) == ["odoo-scratch-pr.conf"]


# --- login -------------------------------------------------------------------


@pytest.mark.parametrize(
    "context, login, variable",
    [
        ("ch_only", "columba_ch", "CONTEXT_PASSWORD_CH_ONLY"),
        ("pl_only", "columba_pl", "CONTEXT_PASSWORD_PL_ONLY"),
        ("both_ch", "admin", "ODOO_ADMIN_PASSWORD"),
        ("both_pl", "admin", "ODOO_ADMIN_PASSWORD"),
        (
            "ch_donor_on_pl_site",
            "columba_ch_donor",
            "CONTEXT_PASSWORD_CH_DONOR_ON_PL_SITE",
        ),
        (
            "pl_donor_on_ch_site",
            "columba_pl_donor",
            "CONTEXT_PASSWORD_PL_DONOR_ON_CH_SITE",
        ),
    ],
)
def test_login_uses_the_controllers_passwords(fake, capsys, context, login, variable):
    installed(fake)
    assert odoo(fake, "login", SCRATCH, context) == 0
    out = capsys.readouterr().out
    password = fake.secrets[variable]
    assert f"login: {login}" in out and f"password: {password}" in out
    assert "url: http://website-2.localhost:" in out
    call = fake.calls()[-1]
    spec = json.loads(call["env"]["COLUMBA_LOGIN_SPEC"])
    assert spec["login"] == login
    assert password not in " ".join(call["argv"])
    given = call["env"]["COLUMBA_LOGIN_PASSWORD"]
    assert given == ("" if login == "admin" else password)
    if context.endswith("_site"):
        assert spec["kind"] == "portal" and spec["home"] != spec["site"]
    log = Path(fake.evidence / "odoo").glob("*-login.log")
    assert all(password not in p.read_text() for p in log)


def test_logins_on_a_database_run_one_at_a_time(fake):
    """Gate fix Astra A6: `both_ch` and `both_pl` both set the admin's
    company, so a second login waits for the first, then is busy."""
    installed(fake)
    rt = fake.runtime(verbose=False)
    with rt.login_lock(SCRATCH, time.monotonic() + 1):
        assert odoo(fake, "login", SCRATCH, "both_pl") == odoo_env.EXIT_BUSY
    assert fake.calls() == []
    with rt.login_lock(ANON, time.monotonic() + 1):  # another database's
        assert odoo(fake, "login", SCRATCH, "both_pl") == 0


def test_the_login_script_compiles():
    compile(databases.LOGIN_SCRIPT, "login", "exec")


def test_login_without_the_company_is_not_ready(fake, capsys):
    installed(fake)
    fake.plan["login"] = {"error": "company_not_found", "missing": ["PL"]}
    fake.save_plan()
    assert odoo(fake, "login", SCRATCH, "pl_only") == odoo_env.EXIT_NOT_READY
    assert "PL" in capsys.readouterr().err


# --- fresh, fixtures, rehearse, order ----------------------------------------


def test_fresh_resets_installs_l10n_ch_first_then_fixtures_and_isolates(fake):
    installed(fake)
    assert (
        odoo(fake, "fresh", SCRATCH, "-i", "my_compassion", "--code", "base", "--demo")
        == 0
    )
    first, second, shell = fake.calls()
    assert flag(first, "-i") == "l10n_ch"
    assert flag(second, "-i") == ",".join(
        ["my_compassion", "my_compassion_payment_payu_gpo", "theme_compassion_2025"]
    )
    for call in (first, second):
        assert "--load-language=en_US,de_DE,fr_CH,it_IT,pl_PL" in call["argv"]
        assert "--without-demo=" in call["argv"]
    assert shell["argv"][0] == "shell" and "fixture step" in shell["stdin"]
    scripts = [c["script"] for c in fake.calls("psql")]
    assert scripts[0] == f'DROP OWNED BY "{fake.env["role"]}";'
    assert sum("ir_cron" in s for s in scripts) == 2  # after the install, the fixtures
    steps = [(r["command"], r.get("step"), r["result"]) for r in fake.history()]
    assert steps == [
        ("fresh", "reset", "ok"),
        ("fresh", "install", "ok"),
        ("fresh", "fixtures", "ok"),
    ]
    assert fake.events() == [("install", SCRATCH, "ok"), ("fixtures", SCRATCH, "ok")]
    install = fake.history()[1]
    assert install["installed"][0] == "l10n_ch" and install["demo"] is True
    assert fake.history()[2]["fixtures"]["made"] == list(odoo_env.FIXTURES)
    state = fake.runtime().state(SCRATCH)
    assert (state["state"], state["installed"], state["profile"]) == (
        "ready",
        True,
        "base",
    )


def test_fresh_without_demo_and_its_filestore_is_reset(fake):
    store = fake.data / "filestore" / fake.env["databases"][SCRATCH]["name"]
    store.mkdir(parents=True)
    (store / "x").write_text("x")
    assert odoo(fake, "fresh", SCRATCH, "-i", "my_compassion", "--code", "base") == 0
    assert "--without-demo=all" in fake.calls()[0]["argv"]
    assert not store.exists()


def test_fresh_asks_the_bringup_install_to_stop(fake):
    odoo(fake, "fresh", SCRATCH, "-i", "my_compassion", "--code", "base")
    assert fake.runtime().bringup_install_cancelled()


def test_a_first_install_failure_only_records_localization(fake):
    fake.rule("-i l10n_ch", fail_module="l10n_ch")
    code = odoo(fake, "fresh", SCRATCH, "-i", "my_compassion", "--code", "base")
    assert code == odoo_env.EXIT_STACK_FAILED
    assert [flag(call, "-i") for call in fake.calls()] == ["l10n_ch"]
    record = fake.history()[-1]
    assert record["step"] == "install"
    assert record["requested"] == ["l10n_ch"]
    assert record["installed"] == []


def test_a_stack_failure_on_scratch_exits_7_and_marks_it_failed(fake, capsys):
    fake.rule("-i my_compassion", fail_module="partner_compassion")
    code = odoo(fake, "fresh", SCRATCH, "-i", "my_compassion", "--code", "base")
    assert code == odoo_env.EXIT_STACK_FAILED
    assert "partner_compassion" in capsys.readouterr().err
    assert fake.events() == [("install", SCRATCH, "stack_failed")]
    state = fake.runtime().state(SCRATCH)
    assert (state["state"], state["failed_step"]) == ("failed", "install")
    record = fake.history()[-1]
    assert record["result"] == "stack_failed"
    assert fake.runtime(verbose=False).state(SCRATCH)["failed_result"] == "stack_failed"
    assert record["requested"] == ["l10n_ch", *odoo_env.FIXTURE_MODULES]
    assert record["installed"] == ["l10n_ch"]


def test_a_failure_in_a_changed_module_is_a_plain_failure(fake):
    fake.rule("-i my_compassion", fail_module="website_compassion")
    code = odoo(fake, "fresh", SCRATCH, "-i", "my_compassion", "--code", "base")
    assert code == odoo_env.EXIT_FAILED
    assert fake.history()[-1]["result"] == "failed"


def test_an_unchanged_dependent_failing_in_a_pr_upgrade_is_the_prs(fake):
    """Gate fix Opus 4: `-u` at a PR profile upgrades the changed modules'
    dependents too; one failing there was broken by the change, not the
    stack. At `--code base` it stays a stack failure."""
    fake.installed(SCRATCH, ["website_compassion", "my_compassion"])
    installed(fake)
    fake.rule("-u website_compassion", fail_module="my_compassion")
    argv = ["upgrade", SCRATCH, "-u", "website_compassion"]
    assert odoo(fake, *argv, "--code", "pr") == odoo_env.EXIT_FAILED
    assert fake.history()[-1]["result"] == "failed"
    assert fake.runtime().state(SCRATCH)["state"] != "failed"
    assert odoo(fake, *argv, "--code", "base") == odoo_env.EXIT_STACK_FAILED
    assert fake.history()[-1]["result"] == "stack_failed"


def test_an_unchanged_module_failing_after_a_changed_one_is_not_the_stack_s(fake):
    """Gate 8.5, 1: the review would say "not because of this PR" on it. An
    install at the PR that breaks a dependent of the changed module is the
    PR's; one that fails before any changed module was loaded is not."""
    argv = ["fresh", SCRATCH, "-i", "my_compassion", "--code"]
    rule = {"fail_module": "partner_compassion", "loaded": ["website_compassion"]}
    fake.rule("-i my_compassion", **rule)
    assert odoo(fake, *argv, "pr") == odoo_env.EXIT_FAILED
    assert odoo(fake, *argv, "base") == odoo_env.EXIT_STACK_FAILED


def test_an_unchanged_dependency_failing_at_the_pr_is_the_stack_s(fake):
    fake.rule("-i my_compassion", fail_module="partner_compassion")
    argv = ["fresh", SCRATCH, "-i", "my_compassion", "--code", "pr"]
    assert odoo(fake, *argv) == odoo_env.EXIT_STACK_FAILED


def test_fixture_lines_are_parsed_into_made_and_skipped():
    text = "\n".join(
        [
            "noise",
            "FIXTURE languages ok 0.2",
            "FIXTURE pl_company ok 25.1 company 7",
            "FIXTURE websites failed 0.3 KeyError: x",
            "FIXTURE payu_provider skipped 0.0 missing payment.provider",
            "FIXTURE funds ok 1",
            "FIXTURE unknown ok 1",
        ]
    )
    made, skipped, failed = databases.parse_fixtures(text)
    assert made == ["pl_company", "languages", "funds"]
    assert skipped == ["payu_provider"]
    # The last five printed no line.
    assert failed == ["websites", *odoo_env.FIXTURES[5:]]


def test_fixtures_command_installs_the_missing_modules_and_records(fake, capsys):
    installed(fake)
    fake.installed(SCRATCH, ["l10n_ch", "my_compassion"])
    fake.plan["fixtures_output"] = "\n".join(
        [f"FIXTURE {s} ok 0.1" for s in odoo_env.FIXTURES if s != "child"]
        + ["FIXTURE child skipped 0.0 missing compassion.child"]
    )
    fake.save_plan()
    assert odoo(fake, "fixtures", SCRATCH) == 0
    install, shell = fake.calls()
    assert flag(install, "-i") == "my_compassion_payment_payu_gpo,theme_compassion_2025"
    assert "--load-language=en_US,de_DE,fr_CH,it_IT,pl_PL" in install["argv"]
    record = fake.history()[-1]
    assert record["fixtures"] == {
        "made": [s for s in odoo_env.FIXTURES if s != "child"],
        "skipped": ["child"],
    }
    assert "skipped: child" in capsys.readouterr().out


def test_a_failed_fixture_step_exits_failed(fake):
    installed(fake)
    fake.installed(SCRATCH, list(odoo_env.FIXTURE_MODULES))
    fake.plan["fixtures_output"] = "FIXTURE languages ok 0.1\nFIXTURE funds failed 0.1"
    fake.save_plan()
    assert odoo(fake, "fixtures", SCRATCH) == odoo_env.EXIT_FAILED
    assert fake.history()[-1]["result"] == "failed"


def test_rehearse_installs_at_base_then_upgrades_to_the_pr(fake):
    fake.gate()
    assert odoo(fake, "rehearse") == 0
    calls = fake.calls()
    modules = [c for c in calls if c["argv"][0] != "shell"]
    assert confs(modules) == ["odoo-scratch-base.conf"] * 2 + ["odoo-scratch-pr.conf"]
    assert flag(modules[1], "-i").startswith("account_compassion,website_compassion")
    assert flag(modules[2], "-u") == "account_compassion,website_compassion"
    assert [r.get("step") for r in fake.history()] == [
        "reset",
        "install",
        "fixtures",
        "upgrade",
    ]
    assert {r["command"] for r in fake.history()} == {"rehearse"}
    assert [phase for phase, _, _ in fake.events()] == [
        "install",
        "fixtures",
        "rehearsal",
    ]


@pytest.mark.parametrize(
    "first, profile, module",
    [
        ("pr", "pr-only", "website_compassion"),
        ("companions", "companions-only", "account_compassion"),
    ],
)
def test_order_deploys_only_the_first_side(fake, first, profile, module):
    fake.gate()
    assert odoo(fake, "order", SCRATCH, "--first", first) == 0
    last = fake.calls()[-1]
    assert confs([last]) == [f"odoo-scratch-{profile}.conf"]
    assert flag(last, "-u") == module and flag(last, "-i") is None
    records = fake.history()
    assert [r.get("step") for r in records] == [
        "reset",
        "install",
        "fixtures",
        "upgrade",
    ]
    assert records[1]["profile"] == "base"
    assert records[-1]["first"] == first and records[-1]["profile"] == profile
    assert all("first" not in r for r in records[:-1])
    assert [phase for phase, _, _ in fake.events()] == ["install", "fixtures", "order"]


def test_a_failing_order_exits_failed_with_its_record(fake):
    fake.gate()
    fake.rule("-u website_compassion", code=1)
    assert odoo(fake, "order", SCRATCH, "--first", "pr") == odoo_env.EXIT_FAILED
    assert fake.history()[-1]["result"] == "failed"


# --- holds -------------------------------------------------------------------


def run_process(fake, *argv, busy=1.0, gate=True, **kwargs):
    return subprocess.run(
        fake.driver(list(argv), busy=busy, gate=gate),
        capture_output=True,
        text=True,
        timeout=60,
        **kwargs,
    )


def test_a_hold_outlives_its_process_and_blocks_other_holders(fake):
    fake.installed(ANON, ["website_compassion"])
    done = run_process(fake, "hold", ANON, "--holder", "tester-1")
    assert done.returncode == 0, done.stderr
    assert fake.runtime().hold_of(ANON) == "tester-1"
    started = time.monotonic()
    other = run_process(
        fake, "upgrade", ANON, "-u", "website_compassion", "--holder", "other"
    )
    assert other.returncode == odoo_env.EXIT_BUSY
    assert time.monotonic() - started >= 1  # it waited first
    assert "held by tester-1" in other.stderr
    assert fake.calls() == []
    own = run_process(
        fake, "upgrade", ANON, "-u", "website_compassion", "--holder", "tester-1"
    )
    assert own.returncode == 0, own.stderr
    assert run_process(fake, "release", ANON, "--holder", "other").returncode == 6
    assert run_process(fake, "release", ANON, "--holder", "tester-1").returncode == 0
    assert fake.runtime().hold_of(ANON) is None


def test_concurrent_hold_claims_never_both_succeed(fake):
    """Gate fix Astra A4: the ownership check and the write are one step
    under the state lock."""
    rt = fake.runtime(verbose=False)
    results: dict[str, str | None] = {}
    start = threading.Barrier(8)

    def claim(name):
        start.wait()
        results[name] = rt.claim_hold(SCRATCH, name)

    threads = [threading.Thread(target=claim, args=(f"h{i}",)) for i in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    winners = [name for name, other in results.items() if other is None]
    assert len(winners) == 1
    assert rt.hold_of(SCRATCH) == winners[0]
    assert all(other == winners[0] for other in results.values() if other)
    assert rt.release_hold(SCRATCH, "someone-else") == winners[0]
    assert rt.hold_of(SCRATCH) == winners[0]
    assert rt.release_hold(SCRATCH, winners[0]) is None
    assert rt.hold_of(SCRATCH) is None


def test_using_shares_the_lock_and_keeps_changes_out(fake):
    """Gate fix Opus 6: `test` without -u/-i takes the database's lock
    shared; a change waits for it, then is busy."""
    rt = fake.runtime(verbose=False)
    with (
        rt.using(SCRATCH),
        rt.using(SCRATCH),  # shared with each other
        pytest.raises(odoo_env.Busy),
        rt.changing(SCRATCH, "base", None),
    ):
        pass
    with (
        rt.changing(SCRATCH, "base", None),
        pytest.raises(odoo_env.Busy),
        rt.using(SCRATCH),
    ):
        pass


def test_hold_without_a_holder_exits_usage(fake):
    assert odoo(fake, "hold", SCRATCH) == odoo_env.EXIT_USAGE


def test_the_holder_env_names_the_holder(fake, monkeypatch):
    monkeypatch.setenv(odoo_env.HOLDER_ENV, "session-1")
    assert odoo(fake, "hold", SCRATCH) == 0
    assert fake.runtime().hold_of(SCRATCH) == "session-1"


# --- servers -----------------------------------------------------------------


def get(url):
    try:
        with urllib.request.urlopen(url, timeout=5) as response:
            return response.status
    except OSError:
        return None


def test_serve_detaches_its_server_which_outlives_the_command(fake):
    installed(fake)
    done = run_process(fake, "serve", SCRATCH, "--code", "base")
    assert done.returncode == 0, done.stderr
    port = fake.env["databases"][SCRATCH]["port"]
    assert f"url: http://127.0.0.1:{port}" in done.stdout
    assert get(f"http://127.0.0.1:{port}/web/login") == 200
    record = fake.runtime().server(SCRATCH)
    assert (record["port"], record["profile"]) == (port, "base")
    assert odoo(fake, "stop", SCRATCH) == 0
    assert get(f"http://127.0.0.1:{port}/web/login") is None
    assert fake.runtime().server(SCRATCH) is None


def test_each_database_serves_on_its_own_port(fake):
    installed(fake)
    assert odoo(fake, "serve", ANON, "--code", "base") == 0
    assert odoo(fake, "serve", SCRATCH, "--code", "base") == 0
    servers = fake.runtime().servers()
    assert {db: r["port"] for db, r in servers.items()} == {
        db: fake.env["databases"][db]["port"] for db in session.DATABASES
    }
    assert odoo(fake, "serve", SCRATCH, "--code", "base") == 0  # already serves
    assert len([c for c in fake.calls() if "--http-port" in c["argv"]]) == 2


def test_serve_checks_the_database_it_answers_for(fake, capsys):
    installed(fake)
    fake.plan["server_db"] = "cs_ffffffffffffffff"
    fake.save_plan()
    assert odoo(fake, "serve", SCRATCH, "--code", "base") == odoo_env.EXIT_FAILED
    assert "another database" in capsys.readouterr().err
    assert fake.runtime().server(SCRATCH) is None


def test_a_server_answering_errors_is_stopped(fake, capsys):
    installed(fake)
    fake.plan["server"] = "error"
    fake.save_plan()
    assert odoo(fake, "serve", SCRATCH, "--code", "base") == odoo_env.EXIT_FAILED
    assert "server errors" in capsys.readouterr().err


def test_the_server_limit_evicts_an_unheld_server_never_a_held_one(fake):
    fake.env["limits"]["max_servers"] = 1
    fake.write()
    installed(fake)
    assert odoo(fake, "serve", ANON, "--code", "base") == 0
    assert odoo(fake, "serve", SCRATCH, "--code", "base") == 0
    assert set(fake.runtime().servers()) == {SCRATCH}  # anon was stopped
    assert odoo(fake, "hold", SCRATCH, "--holder", "tester") == 0
    started = time.monotonic()
    assert odoo(fake, "serve", ANON, "--code", "base") == odoo_env.EXIT_BUSY
    assert time.monotonic() - started >= 1
    assert set(fake.runtime().servers()) == {SCRATCH}
    # The holder itself may evict its own database's server.
    assert odoo(fake, "serve", ANON, "--code", "base", "--holder", "tester") == 0
    assert set(fake.runtime().servers()) == {ANON}


def test_a_change_stops_the_server_and_restarts_it_with_its_profile(fake):
    fake.installed(ANON, ["website_compassion"])
    assert odoo(fake, "serve", ANON, "--code", "base") == 0
    first = fake.runtime().server(ANON)["pid"]
    assert (
        odoo(fake, "upgrade", ANON, "--code", "base", "-u", "website_compassion") == 0
    )
    again = fake.runtime().server(ANON)
    assert again["pid"] != first and again["profile"] == "base"


def test_a_failed_change_is_isolated_before_its_server_restarts(fake):
    """Gate fix Astra A2: modules loaded before the failure may have
    committed; the isolation runs before the restart."""
    fake.installed(ANON, ["website_compassion"])
    assert odoo(fake, "serve", ANON, "--code", "base") == 0
    fake.rule("-u website_compassion", code=1)
    before = len(fake.calls("psql"))
    argv = ["upgrade", ANON, "--code", "base", "-u", "website_compassion"]
    assert odoo(fake, *argv) == odoo_env.EXIT_FAILED
    assert any("ir_cron" in c["script"] for c in fake.calls("psql")[before:])
    assert fake.runtime().server(ANON) is not None  # isolated, then restarted


def test_a_change_left_unisolated_does_not_restart_its_server(fake):
    fake.installed(ANON, ["website_compassion"])
    assert odoo(fake, "serve", ANON, "--code", "base") == 0
    fake.rule("-u website_compassion", code=1)
    fake.plan["psql_code"] = 1  # the isolation fails too
    fake.save_plan()
    argv = ["run", ANON, "--code", "base", "--", "-u", "website_compassion"]
    assert odoo(fake, *argv) == odoo_env.EXIT_FAILED
    assert fake.runtime().server(ANON) is None


def test_a_cancelled_install_is_isolated(fake):
    rt = fake.runtime(verbose=False)
    rt.cancel()
    outcome = rt.install_scratch("base", ["my_compassion"], demo=False, command="t")
    assert outcome.result == "cancelled"
    assert outcome.installed == []  # Odoo was cancelled before any install started
    assert "ir_cron" in fake.calls("psql")[-1]["script"]


# --- ports -------------------------------------------------------------------


def test_test_runs_take_turns_on_the_spare_port_beside_both_servers(fake):
    installed(fake)
    assert odoo(fake, "serve", ANON, "--code", "base") == 0
    assert odoo(fake, "serve", SCRATCH, "--code", "base") == 0
    spare = fake.env["ports"][2]
    running, most, got = [0], [0], []

    def lease():
        with fake.runtime().lease_port() as port:
            running[0] += 1
            most[0] = max(most[0], running[0])
            got.append(port)
            time.sleep(0.3)
            running[0] -= 1

    threads = [threading.Thread(target=lease) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(15)
    assert (got, most) == ([spare, spare], [1])
    assert set(fake.runtime().servers()) == {ANON, SCRATCH}


def test_a_second_test_run_is_busy_never_on_a_databases_port(fake):
    rt = fake.runtime()  # no server runs: both databases' ports are free
    with rt.lease_port() as port:
        assert port == fake.env["ports"][2]
        with pytest.raises(odoo_env.Busy), fake.runtime().lease_port():
            pass


def test_a_run_waiting_for_a_hold_leaves_the_port_to_the_holder(fake, monkeypatch):
    """Tester A holds scratch; B's `test -u` waits for the hold. A's own test
    must still get the port."""
    for name, folder in (("OUT", "out"), ("STATE_DIR", "ids"), ("EVIDENCE", "log")):
        monkeypatch.setattr(testing, name, fake.root / "two-holders" / folder)
    (fake.root / "two-holders" / "out").mkdir(parents=True)
    monkeypatch.setattr(odoo_env, "BUSY_WAIT_SECONDS", 20)
    # Python sets signal handlers in the main thread only; B has its own.
    no_signal = contextlib.nullcontext(lambda: False)
    monkeypatch.setattr(testing, "_signals", lambda: no_signal)
    # The records' schemas want a log under /review.
    monkeypatch.setattr(testing.schemas, "validate", lambda *_: None)
    assert odoo(fake, "fresh", SCRATCH, "-i", "demo_alpha", "--code", "base") == 0
    assert odoo(fake, "hold", SCRATCH, "--holder", "a") == 0
    waiting, codes = threading.Event(), {}

    def test(who, *argv):
        rt = fake.runtime()
        rt.history = lambda record: None
        if who == "b":
            rt.say = lambda text: waiting.set()
        line = ["test", SCRATCH, "--tags", "/demo_alpha", "--code", "base", *argv]
        codes[who] = testing.run(odoo_env.parse([*line, "--holder", who]), rt)

    other = threading.Thread(target=test, args=("b", "-u", "demo_alpha"))
    other.start()
    try:
        assert waiting.wait(10)
        started = time.monotonic()
        test("a", "-u", "demo_alpha")
        assert time.monotonic() - started < 10
        assert "b" not in codes  # still waiting for the hold
    finally:
        assert odoo(fake, "release", SCRATCH, "--holder", "a") == 0
        other.join(30)
    assert set(codes) == {"a", "b"}


def test_a_lease_is_freed_when_its_process_dies(fake):
    spare = fake.env["ports"][2]
    lock = fake.runtime().port_lock(spare)
    lock.parent.mkdir(parents=True)
    holder = subprocess.Popen(
        [
            sys.executable,
            "-c",
            "import fcntl, os, sys, time\n"
            f"fd = os.open({str(lock)!r}, os.O_RDWR | os.O_CREAT)\n"
            "fcntl.flock(fd, fcntl.LOCK_EX)\n"
            "print('locked', flush=True)\n"
            "time.sleep(60)\n",
        ],
        stdout=subprocess.PIPE,
        text=True,
    )
    assert holder.stdout.readline().strip() == "locked"
    rt = fake.runtime()
    with pytest.raises(odoo_env.Busy), rt.lease_port():
        pass
    holder.kill()
    holder.wait()
    with rt.lease_port() as port:
        assert port == spare


# --- psql and the bring-up ---------------------------------------------------


def running_bringup(fake, db=ANON, step="catch_up"):
    fake.out.mkdir(exist_ok=True)
    record = {
        "schema_version": 1,
        "static_gate": "waiting",
        "ended": False,
        "databases": {
            d: {"state": "empty", "path": "pr_upgrade", "steps": []}
            for d in session.DATABASES
        },
    }
    record["databases"][db]["steps"].append(
        {
            "step": step,
            "profile": "base",
            "result": "running",
            "started_at": databases.now(),
            "finished_at": None,
        }
    )
    schemas.validate_env_setup(record)
    (fake.out / session.ENV_SETUP).write_text(json.dumps(record))


def test_psql_on_anon_is_read_only_and_waits_for_nothing(fake):
    running_bringup(fake)
    started = time.monotonic()
    assert odoo(fake, "psql", ANON, "--", "-c", "select 1") == 0
    assert time.monotonic() - started < 5
    call = fake.calls("psql")[-1]
    assert call["pgoptions"] == odoo_env.PSQL_OPTIONS[ANON]
    assert "-c" in call["argv"] and call["password_in_env"]
    assert "role-secret" not in " ".join(call["argv"])
    assert odoo(fake, "psql", SCRATCH, "--", "-c", "select 1") == 0
    assert fake.calls("psql")[-1]["pgoptions"] is None


def test_a_query_waits_for_a_running_bringup_step(fake):
    running_bringup(fake)
    rt = fake.runtime()

    def finish():
        time.sleep(0.5)
        data = json.loads((fake.out / session.ENV_SETUP).read_text())
        data["databases"][ANON]["steps"][0].update(
            result="ok", finished_at=databases.now()
        )
        (fake.out / session.ENV_SETUP).write_text(json.dumps(data))

    threading.Thread(target=finish).start()
    started = time.monotonic()
    rt.require(ANON, "query")
    assert time.monotonic() - started >= 0.4


def test_serve_waits_for_scratchs_first_install_then_rereads_it(fake):
    """Gate fix Astra A8: an empty scratch whose bring-up install runs is
    waited for, not refused."""
    running_bringup(fake, db=SCRATCH, step="install")
    rt = fake.runtime(verbose=False)

    def finish():
        time.sleep(0.5)
        rt.set_state(SCRATCH, state="ready", installed=True, profile="base")
        data = json.loads((fake.out / session.ENV_SETUP).read_text())
        data["databases"][SCRATCH]["steps"][0].update(
            result="ok", finished_at=databases.now()
        )
        (fake.out / session.ENV_SETUP).write_text(json.dumps(data))

    threading.Thread(target=finish).start()
    rt.require(SCRATCH, "serve")
    assert rt.state(SCRATCH)["installed"]


def test_a_step_waiting_for_the_gate_blocks_nothing(fake):
    running_bringup(fake)
    data = json.loads((fake.out / session.ENV_SETUP).read_text())
    data["databases"][ANON]["steps"][0].update(result="waiting_static", started_at=None)
    (fake.out / session.ENV_SETUP).write_text(json.dumps(data))
    fake.runtime().require(ANON, "change")


def test_status_prints_states_servers_holds_and_probe(fake, capsys):
    running_bringup(fake)
    assert odoo(fake, "status") == 0
    status = json.loads(capsys.readouterr().out)
    assert status["databases"][ANON]["bring_up"]["steps"][0]["step"] == "catch_up"
    assert status["static_gate"] == "waiting"
    assert status["copy_state"]["website_compassion"]["state"] == "behind"
    assert status["profiles"]["pr"]["compassion-website"] == "a" * 40
    assert "cr_" not in json.dumps(status)  # the names stay internal


def test_wait_says_when_the_bringup_waits_for_the_checkpoint(fake, capsys):
    running_bringup(fake)
    data = json.loads((fake.out / session.ENV_SETUP).read_text())
    data["databases"][ANON]["steps"][0].update(result="waiting_static", started_at=None)
    data["databases"][SCRATCH]["state"] = "ready"
    (fake.out / session.ENV_SETUP).write_text(json.dumps(data))
    assert odoo(fake, "wait") == odoo_env.EXIT_NOT_READY
    assert "static checkpoint (findings.json)" in capsys.readouterr().err
    data["ended"] = True
    (fake.out / session.ENV_SETUP).write_text(json.dumps(data))
    assert odoo(fake, "wait", SCRATCH) == 0


def test_wait_keeps_waiting_once_the_gate_is_open(fake, capsys, monkeypatch):
    """Gate fix Opus 2: after the checkpoint, a step still recorded
    `waiting_static` is queued behind anon's PR step, not gated."""
    running_bringup(fake)
    data = json.loads((fake.out / session.ENV_SETUP).read_text())
    data["databases"][ANON]["steps"][0].update(result="waiting_static", started_at=None)
    data["databases"][SCRATCH]["state"] = "ready"
    (fake.out / session.ENV_SETUP).write_text(json.dumps(data))
    fake.gate()

    def end():
        time.sleep(0.5)
        data["databases"][ANON]["steps"][0].update(result="ok")
        data["databases"][ANON]["state"] = "ready"
        (fake.out / session.ENV_SETUP).write_text(json.dumps(data))

    threading.Thread(target=end).start()
    assert odoo(fake, "wait") == 0
    captured = capsys.readouterr()
    assert "static checkpoint" not in captured.err
    assert "anon: ready" in captured.out


@pytest.mark.parametrize("database_args", [(SCRATCH,), ()])
def test_wait_with_a_timeout_returns_while_the_bringup_still_runs(
    fake, capsys, database_args
):
    """An agent waits at most about 4 minutes per call (its prompt cache
    lasts 5): `wait --timeout` exits 4 (timeout) with the bring-up still
    running, and nothing is stopped."""
    running_bringup(fake, db=SCRATCH)
    args = ("wait", *database_args, "--timeout", "1")
    started = time.monotonic()
    assert odoo(fake, *args) == odoo_env.EXIT_TIMEOUT
    assert time.monotonic() - started < 5
    command = " ".join(("odoo-env", *args))
    assert f"still running after 1 s; run `{command}` again" in capsys.readouterr().err
    data = json.loads((fake.out / session.ENV_SETUP).read_text())
    assert data["databases"][SCRATCH]["steps"][0]["result"] == "running"


def test_wait_with_a_timeout_returns_at_once_when_the_bringup_has_ended(fake, capsys):
    running_bringup(fake)
    data = json.loads((fake.out / session.ENV_SETUP).read_text())
    data["databases"][ANON]["steps"][0].update(result="ok")
    data["databases"][ANON]["state"] = "ready"
    (fake.out / session.ENV_SETUP).write_text(json.dumps(data))
    assert odoo(fake, "wait", ANON, "--timeout", "200") == 0
    assert "anon: ready" in capsys.readouterr().out


# --- signals -----------------------------------------------------------------


@pytest.mark.parametrize("command", ["upgrade", "run"])
def test_sigterm_stops_the_odoo_child_and_records_cancelled(fake, command):
    fake.installed(ANON, ["website_compassion"])
    fake.rule("-u website_compassion", sleep=60)
    update = ["-u", "website_compassion"]
    proc = subprocess.Popen(
        fake.driver(
            [command, ANON, "--code", "base", *(["--"] if command == "run" else [])]
            + update
        ),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    deadline = time.monotonic() + 30
    while not fake.calls() and time.monotonic() < deadline:
        time.sleep(0.05)
    child = fake.calls()[0]["pid"]
    assert fake.events() == [("upgrade", ANON, None)]  # story 9.4: what runs now
    proc.send_signal(signal.SIGTERM)
    out, err = proc.communicate(timeout=30)
    assert proc.returncode == odoo_env.EXIT_FAILED, err
    assert "cancelled" in err
    time.sleep(0.2)
    with pytest.raises(ProcessLookupError):
        os.kill(child, 0)
    assert fake.history()[-1]["result"] == "cancelled"
    assert fake.events() == [("upgrade", ANON, "cancelled")]


# --- the fixture script ------------------------------------------------------


class Savepoint:
    def __init__(self):
        self.commits = 0
        self.rollbacks = 0

    def savepoint(self):
        return contextlib.nullcontext()

    def commit(self):
        self.commits += 1

    def rollback(self):
        self.rollbacks += 1


class Env(dict):
    def __init__(self):
        super().__init__()
        self.cr = Savepoint()


def test_the_fixture_script_reports_each_step_and_goes_on():
    lines = []
    script = fixture_script.Fixtures(Env(), out=lines.append)

    def boom():
        raise KeyError("x")

    def skip():
        script.need("compassion.child", "global_id")

    script.step("languages", lambda: "fine")
    script.step("pl_company", boom, savepoint=False)
    script.step("child", skip)
    assert [line.split()[:3] for line in lines] == [
        ["FIXTURE", "languages", "ok"],
        ["FIXTURE", "pl_company", "failed"],
        ["FIXTURE", "child", "skipped"],
    ]
    assert script.env.cr.rollbacks == 1  # the company step had no savepoint
    made, skipped, failed = databases.parse_fixtures("\n".join(lines))
    assert (made, skipped) == (["languages"], ["child"])
    assert set(fixture_script.STEPS) == set(odoo_env.FIXTURES)


def test_importing_the_fixture_script_runs_nothing():
    text = Path(fixture_script.__file__).read_text()
    assert 'if __name__ == "__main__" and "env" in globals():' in text
    assert not re.search(r"^\s*(import|from) columba", text, re.M)


# --- without E2E (story 7.2's minimal env.json) ------------------------------


@pytest.fixture
def minimal(fake):
    """`minimal(e2e)` writes 7.2's env.json without E2E; the full one is
    put back for the teardown's checks."""
    yield lambda e2e: minimal_env(fake, e2e)
    fake.write()


def minimal_env(fake, e2e):
    """env.json as 7.2 writes it without E2E: no database, no secret."""
    sample = fake.env
    env = {
        "schema_version": 1,
        "review_id": sample["review_id"],
        "attempt": 1,
        "replay": False,
        "e2e": e2e,
        "changed_modules": sample["changed_modules"],
        "companions": [],
    }
    (fake.env_dir / session.ENV_JSON).write_text(json.dumps(env))
    (fake.env_dir / session.DB_ENV).unlink()


@pytest.mark.parametrize("e2e", ["merge_conflict", "no_stack", "disabled"])
@pytest.mark.parametrize(
    "argv",
    [
        ["status"],
        ["wait"],
        ["serve", SCRATCH, "--code", "pr"],
        ["psql", ANON, "--", "-c", "select 1"],
        ["upgrade", ANON],
        ["fresh", SCRATCH, "-i", "my_compassion"],
        ["hold", SCRATCH, "--holder", "me"],
        ["test", SCRATCH, "--tags", "/my_compassion"],
    ],
)
def test_without_e2e_every_command_refuses_as_unavailable(
    fake, minimal, monkeypatch, capsys, e2e, argv
):
    """Coordinator item from 7.2: a minimal env.json (`e2e` other than
    `runs`) is refused with the not-ready exit code, never a crash."""
    minimal(e2e)
    monkeypatch.setattr(odoo_env, "static_gate_open", lambda out=None: True)
    load = databases.load_runtime
    monkeypatch.setattr(
        databases,
        "load_runtime",
        lambda **kw: load(**{"env_dir": fake.env_dir, "out": fake.out, **kw}),
    )
    assert odoo_env.main(argv) == odoo_env.EXIT_NOT_READY
    err = capsys.readouterr().err
    assert "no database in this review" in err
    assert databases.NO_E2E[e2e] in err
    assert fake.calls() == [] and fake.calls("psql") == []


def test_without_e2e_the_bringup_does_nothing(fake, minimal):
    from columba.runner import bringup

    minimal("merge_conflict")
    up = bringup.BringUp(fake.env_dir / session.ENV_JSON, fake.out)
    assert up.no_e2e and "merge conflict" in up.no_e2e
    up.start()
    up.join(1)
    up.stop(1)
    assert not (fake.out / session.ENV_SETUP).exists()
    assert fake.calls() == []
