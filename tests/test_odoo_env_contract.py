"""E7 contract C4: `odoo-env`'s commands, arguments, exit codes and module
split (columba.runner.odoo_env)."""

import json
import os

import pytest

from columba import session
from columba.runner import odoo_env


def parse(*argv):
    return odoo_env.parse(argv)


def test_every_command_has_one_owner_and_a_parser():
    assert set(odoo_env.OWNER.values()) == {"databases", "testing"}
    assert [c for c, o in odoo_env.OWNER.items() if o == "testing"] == ["test"]
    sub = odoo_env.build_parser()._subparsers._group_actions[0]
    assert set(sub.choices) == set(odoo_env.COMMANDS)


def test_profile_defaults_to_pr_and_databases_are_fixed():
    args = parse("upgrade", "anon", "-u", "my_compassion,website_compassion")
    assert (args.database, args.code, args.update, args.install) == (
        "anon",
        "pr",
        ["my_compassion", "website_compassion"],
        [],
    )
    assert parse("serve", "scratch", "--code", "companions-only").code == (
        "companions-only"
    )


@pytest.mark.parametrize(
    "argv",
    [
        ("upgrade", "demo"),
        ("upgrade", "anon", "--code", "head"),
        ("upgrade", "anon", "-u", "Bad-Name"),
        ("fresh", "anon", "-i", "my_compassion"),
        ("fresh", "scratch"),
        ("order", "scratch", "--first", "both"),
        ("test", "anon"),
        ("login", "anon", "nordic"),
        ("nope",),
    ],
)
def test_bad_arguments_exit_with_usage(argv, capsys):
    with pytest.raises(SystemExit) as stop:
        parse(*argv)
    assert stop.value.code == odoo_env.EXIT_USAGE


def test_fresh_order_test_and_login_arguments():
    args = parse("fresh", "scratch", "-i", "my_compassion", "--code", "base", "--demo")
    assert (args.install, args.code, args.demo) == (["my_compassion"], "base", True)
    assert parse("fresh", "scratch", "-i", "x").demo is False
    assert parse("order", "scratch", "--first", "companions").first == "companions"
    args = parse("test", "scratch", "--tags", "/my_compassion", "-i", "my_compassion")
    assert (args.tags, args.install) == ("/my_compassion", ["my_compassion"])
    assert parse("login", "anon", "ch_donor_on_pl_site").context == (
        "ch_donor_on_pl_site"
    )
    assert parse("run", "anon", "--", "-u", "x").odoo_args == ["-u", "x"]
    assert parse("wait").database is None


def test_exit_codes_are_distinct():
    codes = list(odoo_env.EXIT_CODES.values())
    assert len(set(codes)) == len(codes)
    assert odoo_env.EXIT_CODES["busy"] == odoo_env.Busy.code == 3
    assert odoo_env.EXIT_USAGE == 2  # argparse's own


@pytest.mark.parametrize("command, story", [("test", "7.4b")])
def test_unbuilt_commands_say_which_story_builds_them(
    command, story, capsys, monkeypatch
):
    from columba.runner.odoo_env import databases

    # 7.4a's runtime is built: a stand-in, so only the command is missing.
    monkeypatch.setattr(databases, "load_runtime", lambda: object())
    argv = [command, "anon", "--tags", "/x", "--code", "base"]
    assert odoo_env.main(argv) == odoo_env.EXIT_NOT_BUILT
    assert story in capsys.readouterr().err


def test_without_env_json_a_command_is_not_ready(capsys):
    assert odoo_env.main(["status"]) == odoo_env.EXIT_NOT_READY
    assert "env.json" in capsys.readouterr().err


def test_errors_map_to_their_exit_codes(monkeypatch, capsys):
    from columba.runner.odoo_env import databases

    monkeypatch.setattr(databases, "load_runtime", lambda: object())

    def busy(args, runtime):
        raise odoo_env.Busy("anon is held by another process")

    monkeypatch.setattr(databases, "run", busy)
    monkeypatch.setattr(odoo_env, "static_gate_open", lambda out=None: True)
    assert odoo_env.main(["upgrade", "anon"]) == odoo_env.EXIT_BUSY
    assert "held" in capsys.readouterr().err


def checkpoint(out, seq, kind):
    root = out / session.CHECKPOINT_DIR
    gen = root / session.generation_name(seq)
    gen.mkdir(parents=True)
    (gen / session.CHECKPOINT_META).write_text(json.dumps({"kind": kind}))
    tmp = root / "current.tmp"
    tmp.symlink_to(gen.name)
    os.replace(tmp, root / session.CHECKPOINT_CURRENT)


def test_static_gate_opens_on_a_static_or_full_checkpoint(tmp_path):
    assert not odoo_env.static_gate_open(tmp_path)
    checkpoint(tmp_path, 1, "notes")
    assert not odoo_env.static_gate_open(tmp_path)
    checkpoint(tmp_path, 2, "static")
    assert odoo_env.static_gate_open(tmp_path)
    checkpoint(tmp_path, 3, "full")
    assert odoo_env.static_gate_open(tmp_path)


def test_the_pointer_is_read_only_as_a_link_to_a_generation(tmp_path):
    root = tmp_path / session.CHECKPOINT_DIR
    root.mkdir()
    (root / session.CHECKPOINT_CURRENT).symlink_to("/etc")
    assert session.current_checkpoint(tmp_path) is None
    (root / session.CHECKPOINT_CURRENT).unlink()
    (root / session.CHECKPOINT_CURRENT).symlink_to("gen-000009")  # missing
    assert session.current_checkpoint(tmp_path) is None
    (root / session.CHECKPOINT_CURRENT).unlink()
    (root / session.CHECKPOINT_CURRENT).mkdir()  # not a link
    assert session.current_checkpoint(tmp_path) is None


def test_run_takes_its_options_before_the_double_dash():
    args = odoo_env.parse(["run", "anon", "--code", "base", "--", "-u", "m"])
    assert (args.code, args.odoo_args) == ("base", ["-u", "m"])
    args = odoo_env.parse(["psql", "anon", "--", "-c", "select 1"])
    assert args.psql_args == ["-c", "select 1"]
    with pytest.raises(SystemExit):
        odoo_env.parse(["upgrade", "anon", "--", "-u", "m"])


@pytest.mark.parametrize(
    "argv, closed",
    [
        (["upgrade", "anon", "-u", "m"], True),
        (["upgrade", "anon", "--code", "base"], False),
        (["test", "scratch", "--tags", "/m", "--code", "pr-only"], True),
        (["fresh", "scratch", "-i", "m", "--code", "base"], False),
        (["order", "scratch", "--first", "pr"], True),
        (["rehearse"], True),
        (["psql", "anon"], False),
        (["status"], False),
        (["serve", "anon"], True),
    ],
)
def test_the_static_gate_holds_back_pr_code(argv, closed, monkeypatch):
    from columba.runner.odoo_env import databases

    monkeypatch.setattr(odoo_env, "static_gate_open", lambda out=None: False)
    monkeypatch.setattr(databases, "load_runtime", lambda: object())
    monkeypatch.setattr(databases, "run", lambda args, runtime: 0)
    assert odoo_env.gated(odoo_env.parse(argv)) is closed
    expected = odoo_env.EXIT_GATED if closed else odoo_env.EXIT_OK
    if argv[0] != "test":
        assert odoo_env.main(argv) == expected


def test_holders_are_ids_not_processes(monkeypatch):
    args = odoo_env.parse(["hold", "scratch", "--holder", "tester-1"])
    assert odoo_env.holder_of(args) == "tester-1"
    monkeypatch.setenv(odoo_env.HOLDER_ENV, "session-abc")
    assert odoo_env.holder_of(odoo_env.parse(["release", "scratch"])) == "session-abc"
    assert odoo_env.parse(["fresh", "scratch", "-i", "m", "--holder", "t"]).holder
    with pytest.raises(SystemExit):
        odoo_env.parse(["hold", "anon", "--holder", "a b"])


def test_a_bug_exits_internal_not_failed(monkeypatch, capsys):
    from columba.runner.odoo_env import databases

    monkeypatch.setattr(databases, "load_runtime", lambda: object())

    def crash(args, runtime):
        raise KeyError("secret-value")

    monkeypatch.setattr(databases, "run", crash)
    assert odoo_env.main(["status"]) == odoo_env.EXIT_INTERNAL
    err = capsys.readouterr().err
    assert "KeyError" in err and "secret-value" not in err


def test_session_timeouts_cover_the_longest_command():
    install = 15 + 3 + odoo_env.BUSY_WAIT_SECONDS // 60
    assert int(session.BASH_TIMEOUT_ENV["BASH_DEFAULT_TIMEOUT_MS"]) >= install * 60_000
    assert "max_tokens" not in session.COUNT_TOKENS_FIELDS
