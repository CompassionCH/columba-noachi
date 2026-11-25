from __future__ import annotations

import subprocess
from dataclasses import replace
from pathlib import Path

import pytest

from columba.controller import odoo_run, stack
from columba.controller.odoo_run import OdooRunError, Request

SECRET = "pw-never-in-argv"


@pytest.fixture
def run_cfg(cfg, tmp_path):
    root = tmp_path / "stack"
    for parent in stack.PARENTS:
        (root / parent).mkdir(parents=True)
        (root / parent / ".gitmodules").write_text(
            '[submodule "s"]\n\tpath = site\n\turl = https://github.com/acme/site\n'
        )
    secrets_dir = tmp_path / "secrets"
    secrets_dir.mkdir()
    (secrets_dir / odoo_run.BUILD_PASSWORD_FILE).write_text(SECRET)
    return replace(cfg, e2e=replace(cfg.e2e, stack_dir=root), secrets_dir=secrets_dir)


@pytest.mark.parametrize(
    "name",
    [
        "cr_0123456789abcdef",
        "columba_template",
        "columba_template_prev",
        "postgres",
        "template1",
        "columba",
        "Bad-Name",
        "x" * 64,
    ],
)
def test_refused_names(run_cfg, name):
    with pytest.raises(OdooRunError):
        odoo_run.check(run_cfg, Request(db=name))


@pytest.mark.parametrize(
    "req",
    [
        Request(db="t22_dev", init="web; rm -rf /"),
        Request(db="t22_dev", test_tags="$(id)"),
        Request(db="t22_dev", serve=True),
        Request(db="t22_dev", screenshot=Path("x.png")),
        Request(db="t22_dev", serve=True, screenshot=Path("x.png"), test_tags="/web"),
        Request(db="t22_dev", pr_head=Path("/does/not/exist")),
    ],
)
def test_refused_requests(run_cfg, req):
    with pytest.raises(OdooRunError):
        odoo_run.check(run_cfg, req)


def test_accepted_request(run_cfg):
    odoo_run.check(
        run_cfg,
        Request(
            db="t22_dev", init="website_crm_request,web", test_tags="/web:WebSuite"
        ),
    )


def test_odoo_conf(run_cfg):
    conf = odoo_run.odoo_conf(run_cfg, Request(db="t22_dev"))
    lines = dict(line.split(" = ", 1) for line in conf.splitlines()[1:])
    assert conf.startswith("[options]\n")
    assert lines["db_user"] == "columba_build"
    assert lines["db_name"] == "t22_dev"
    assert lines["dbfilter"] == "^t22_dev$"
    assert lines["list_db"] == "False"
    assert lines["workers"] == "0"
    assert lines["max_cron_threads"] == "0"
    assert lines["limit_memory_hard"] == lines["limit_memory_soft"] == "0"
    assert lines["without_demo"] == "all"
    assert lines["connect_fake"] == "True"
    assert lines["http_interface"] == "127.0.0.1"
    assert lines["db_host"] == "columba-pg"
    assert "db_password" not in lines
    assert "/stack/addons-compassion-base/site" in lines["addons_path"]


def test_odoo_conf_with_pr_head_uses_the_first_watched_repo(run_cfg, tmp_path):
    conf = odoo_run.odoo_conf(run_cfg, Request(db="t22_dev", pr_head=tmp_path))
    assert "/review/pr" in conf
    assert "/stack/addons-compassion-base/site" not in conf


def _args(cfg, req, tmp_path):
    return odoo_run.docker_args(
        cfg,
        req,
        conf=tmp_path / "odoo.conf",
        password=odoo_run.password_path(cfg),
        data_dir=tmp_path / "data",
        shot_dir=tmp_path / "shot" if req.serve else None,
        name="columba-odoo-t22_dev-abc",
    )


def _flag(args, name):
    return [args[i + 1] for i, a in enumerate(args) if a == name]


def test_docker_args_hardening_and_no_secret(run_cfg, tmp_path):
    req = Request(db="t22_dev", init="web", test_tags="/web", pr_head=tmp_path)
    args = _args(run_cfg, req, tmp_path)
    assert SECRET not in " ".join(args)
    assert _flag(args, "--platform") == ["linux/amd64"]
    assert _flag(args, "--user") == ["1000:1000"]
    assert _flag(args, "--cap-drop") == ["ALL"]
    assert _flag(args, "--security-opt") == ["no-new-privileges"]
    assert _flag(args, "--network") == ["columba-e2e"]
    assert "-e" not in args and "--env" not in args
    mounts = _flag(args, "--mount")
    by_target = {m.split("target=")[1].split(",")[0]: m for m in mounts}
    assert set(by_target) == {
        "/stack",
        odoo_run.CONF_IN,
        odoo_run.PASSWORD_IN,
        odoo_run.DATA_DIR,
        "/review/pr",
    }
    writable = [t for t, m in by_target.items() if not m.endswith(",readonly")]
    assert writable == [odoo_run.DATA_DIR]
    image = args.index(run_cfg.review.image)
    assert args[image + 1 : image + 2] == ["sh"]
    assert args[image + 4 :] == [
        "sh",
        "-d",
        "t22_dev",
        "--init",
        "web",
        "--test-enable",
        "--test-tags",
        "/web",
    ]
    assert "--stop-after-init" in args[image + 3]


def test_docker_args_serve_mounts_a_writable_shot_dir(run_cfg, tmp_path):
    req = Request(db="t22_dev", serve=True, screenshot=tmp_path / "x.png")
    args = _args(run_cfg, req, tmp_path)
    shot = [m for m in _flag(args, "--mount") if "target=/review/shot" in m]
    assert shot and not shot[0].endswith(",readonly")
    script = args[args.index(run_cfg.review.image) + 3]
    assert "agent-browser screenshot /review/shot/login.png" in script
    assert "--stop-after-init" not in script


def test_run_creates_then_runs_without_secret_in_any_argv(run_cfg, tmp_path):
    calls = []

    def fake(cmd, **kwargs):
        calls.append((cmd, kwargs))
        return subprocess.CompletedProcess(cmd, 0, "", "")

    code = odoo_run.run(
        run_cfg,
        Request(db="t22_dev", create=True, init="web"),
        run_cmd=fake,
        out=lambda _: None,
    )
    assert code == 0
    (create, create_kw), (docker, _) = calls
    assert create[:3] == ["docker", "exec", "-i"]
    assert 'CREATE DATABASE "t22_dev" OWNER "columba_build"' in create_kw["input"]
    assert 'REVOKE CONNECT ON DATABASE "t22_dev" FROM PUBLIC' in create_kw["input"]
    assert docker[:2] == ["docker", "run"]
    for cmd, kwargs in calls:
        assert SECRET not in " ".join(cmd)
        assert "env" not in kwargs


def test_run_refuses_before_anything_runs(run_cfg):
    def fake(cmd, **kwargs):
        raise AssertionError("nothing may run")

    with pytest.raises(OdooRunError):
        odoo_run.run(run_cfg, Request(db="cr_abc", create=True), run_cmd=fake)


def test_create_sql_opens_connections_only_after_the_revoke():
    sql = odoo_run.create_sql("t22_dev", "columba_build").splitlines()
    assert sql == [
        'CREATE DATABASE "t22_dev" OWNER "columba_build" ALLOW_CONNECTIONS false;',
        'REVOKE CONNECT ON DATABASE "t22_dev" FROM PUBLIC;',
        'ALTER DATABASE "t22_dev" ALLOW_CONNECTIONS true;',
    ]


def test_serve_script_has_a_readiness_deadline_and_checks_the_password(run_cfg):
    req = Request(db="t22_dev", serve=True, screenshot=Path("x.png"))
    script = odoo_run.script(run_cfg, req)
    assert "--max-time 10" in script
    assert f"+ {odoo_run.READY_SECONDS} ))" in script
    assert "exit 5" in script
    assert "cannot read the database password file" in script


def test_password_check_stops_on_an_unreadable_file(tmp_path):
    preamble = odoo_run._PREAMBLE.replace(odoo_run.PASSWORD_IN, str(tmp_path / "no"))
    preamble = preamble.replace(odoo_run.CONF_IN, "/dev/null").replace(
        "/tmp/odoo.conf", str(tmp_path / "odoo.conf")
    )
    done = subprocess.run(["sh", "-c", preamble], capture_output=True, text=True)
    assert done.returncode == 4
    assert not (tmp_path / "odoo.conf").read_text()


def test_copy_confined_refuses_a_planted_symlink(tmp_path):
    secret = tmp_path / "secret"
    secret.write_text("host file")
    shots = tmp_path / "shot"
    shots.mkdir()
    (shots / "login.png").symlink_to(secret)
    dest = tmp_path / "out.png"
    assert odoo_run.copy_confined(shots, "login.png", dest) == "a symlink"
    assert not dest.exists()
    (shots / "login.png").unlink()
    (shots / "login.png").write_bytes(b"\x89PNG")
    assert odoo_run.copy_confined(shots, "login.png", dest) is None
    assert dest.read_bytes() == b"\x89PNG"
