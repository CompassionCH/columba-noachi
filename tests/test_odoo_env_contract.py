"""E7 contract C4: `odoo-env`'s commands, arguments, exit codes and module
split (columba.runner.odoo_env)."""

import json

import pytest

from columba import session
from columba.runner import odoo_env


def parse(*argv):
    return odoo_env.build_parser().parse_args(argv)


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


@pytest.mark.parametrize("command, story", [("status", "7.4a"), ("test", "7.4b")])
def test_unbuilt_commands_say_which_story_builds_them(command, story, capsys):
    argv = [command] if command == "status" else [command, "anon", "--tags", "/x"]
    assert odoo_env.main(argv) == odoo_env.EXIT_NOT_BUILT
    assert story in capsys.readouterr().err


def test_errors_map_to_their_exit_codes(monkeypatch, capsys):
    from columba.runner.odoo_env import databases

    monkeypatch.setattr(databases, "load_runtime", lambda: object())

    def busy(args, runtime):
        raise odoo_env.Busy("anon is held by another process")

    monkeypatch.setattr(databases, "run", busy)
    assert odoo_env.main(["upgrade", "anon"]) == odoo_env.EXIT_BUSY
    assert "held" in capsys.readouterr().err


def test_static_gate_opens_on_a_static_or_full_checkpoint(tmp_path):
    assert not odoo_env.static_gate_open(tmp_path)
    meta = tmp_path / session.CHECKPOINT_DIR / session.CHECKPOINT_META
    meta.parent.mkdir()
    meta.write_text(json.dumps({"kind": "notes"}))
    assert not odoo_env.static_gate_open(tmp_path)
    meta.write_text("{")
    assert not odoo_env.static_gate_open(tmp_path)
    for kind in ("static", "full"):
        meta.write_text(json.dumps({"kind": kind}))
        assert odoo_env.static_gate_open(tmp_path)
