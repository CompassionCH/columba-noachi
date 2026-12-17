"""Story 7.4a against columba-pg with the review image: `odoo-env fresh
scratch -i my_compassion --demo`, the fixtures, `serve` and its database
check, `hold` and busy, `DROP OWNED BY` keeping the extensions.

Needs the `columba-pg` container, a synced stack (`columba stack sync`) and
the review image built from this branch (COLUMBA_TEST_IMAGE, default
`columba-review:t74a`: `docker build --platform linux/amd64 -t
columba-review:t74a -f images/review/Dockerfile .`). env.json's schema wants
review-shaped names: the role and the database are `cr_74a...`/`cs_74a...`
(story 7.4a's), created and dropped here. No anonymized data is touched:
`anon` is declared unavailable.
"""

from __future__ import annotations

import contextlib
import copy
import json
import os
import secrets
import subprocess
import threading
from importlib.resources import files
from pathlib import Path

import pytest

from columba import config, phases, session
from columba.controller import launcher, stack, stats
from columba.controller.state import State

pytestmark = pytest.mark.e2e

PG = "columba-pg"
SUFFIX = "74a00000000000e2"
ROLE = f"cr_{SUFFIX}"
SCRATCH_DB = f"cs_{SUFFIX}"
ANON_DB = f"cr_{SUFFIX}"
CONTAINER = "t74a-odoo-env"
PORTS = [8070, 8071, 8069]


def _ok(*cmd: str) -> bool:
    try:
        return subprocess.run(cmd, capture_output=True, timeout=120).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def _psql(sql: str, db: str = "postgres") -> str:
    done = subprocess.run(
        ["docker", "exec", "-i", PG, "psql", "-U", "columba", "-q", "-At",
         "-v", "ON_ERROR_STOP=1", "-d", db],
        input=sql, text=True, capture_output=True, check=True,
    )  # fmt: skip
    return done.stdout


def _drop() -> None:
    _psql(
        f"DROP DATABASE IF EXISTS {SCRATCH_DB} WITH (FORCE);"
        f" DROP ROLE IF EXISTS {ROLE};"
    )


def env_json(cfg) -> dict:
    env = json.loads(files("columba.schemas").joinpath("env-sample.json").read_text())
    env = copy.deepcopy(env)
    env.update(
        role=ROLE,
        postgres={"host": cfg.e2e.postgres_host, "port": cfg.e2e.postgres_port},
        changed_modules={},
        copy_state={},
        partition={p: {"install": [], "upgrade": []} for p in session.PROFILES},
        catch_up=[],
        profiles={p: {} for p in session.PROFILES},
        companions=[],
        probe_columns=[],
        ports=PORTS,
    )
    env["wiring"] = {
        "staging": "connect_fake",
        "payments": {"payu": None, "postfinance": None},
    }
    env["databases"][session.ANON].update(
        name=ANON_DB, port=PORTS[0], state="unavailable", reason="template_missing"
    )
    env["databases"][session.SCRATCH].update(name=SCRATCH_DB, port=PORTS[1])
    for db, port in zip(session.DATABASES, PORTS, strict=False):
        env["databases"][db]["urls"] = {"base": f"http://127.0.0.1:{port}"}
    return env


def odoo_conf(cfg, password: str, db: str, port: int) -> str:
    options = {
        "addons_path": stack.addons_path(cfg, ""),
        "data_dir": session.ODOO_DATA_DIR,
        "db_host": cfg.e2e.postgres_host,
        "db_port": str(cfg.e2e.postgres_port),
        "db_user": ROLE,
        "db_password": password,
        "db_name": db,
        "dbfilter": f"^{db}$",
        "list_db": "False",
        "workers": "0",
        "max_cron_threads": "0",
        "limit_memory_hard": "0",
        "limit_memory_soft": "0",
        "limit_time_cpu": "0",
        "limit_time_real": "0",
        "without_demo": "all",
        "connect_fake": "True",
        "http_interface": "127.0.0.1",
        "http_port": str(port),
        "log_level": "info",
    }
    return "[options]\n" + "".join(f"{k} = {v}\n" for k, v in options.items())


@pytest.fixture(scope="module")
def box(tmp_path_factory):
    cfg = config.load("config/columba.yaml")
    image = os.environ.get("COLUMBA_TEST_IMAGE", "columba-review:t74a")
    if not _ok("docker", "exec", PG, "pg_isready", "-q"):
        pytest.skip("columba-pg is not running")
    if not (Path(cfg.e2e.stack_dir) / "odoo" / "odoo-bin").is_file():
        pytest.skip("no stack: run columba stack sync")
    has = ("--entrypoint", "test", image, "-x", "/usr/local/bin/odoo-env")
    if not _ok("docker", "run", "--rm", "--network", "none", *has):
        pytest.skip(f"{image} has no odoo-env: build the image from this branch")
    root = tmp_path_factory.mktemp("t74a")
    password = secrets.token_hex(24)
    _drop()
    _psql(
        f"CREATE ROLE {ROLE} LOGIN NOCREATEDB PASSWORD '{password}';"
        f" CREATE DATABASE {SCRATCH_DB} OWNER {ROLE} ENCODING 'UTF8'"
        " TEMPLATE template0;"
        f" REVOKE CONNECT ON DATABASE {SCRATCH_DB} FROM PUBLIC;"
    )
    _psql("CREATE EXTENSION pg_trgm; CREATE EXTENSION unaccent;", SCRATCH_DB)
    dirs = {name: root / name for name in ("env", "out", "evidence", "odoo-data")}
    for path in dirs.values():
        path.mkdir()
        path.chmod(0o777)
    env = env_json(cfg)
    (dirs["env"] / session.ENV_JSON).write_text(json.dumps(env))
    secrets_env = {
        "PGHOST": cfg.e2e.postgres_host,
        "PGPORT": str(cfg.e2e.postgres_port),
        "PGUSER": ROLE,
        "PGPASSWORD": password,
        "ODOO_ADMIN_PASSWORD": secrets.token_urlsafe(18),
        **{
            f"CONTEXT_PASSWORD_{c.upper()}": secrets.token_urlsafe(18)
            for c in env["contexts"]
        },
    }
    (dirs["env"] / session.DB_ENV).write_text(
        "".join(f"{k}={v}\n" for k, v in secrets_env.items())
    )
    for db, port in zip(session.DATABASES, PORTS, strict=False):
        name = env["databases"][db]["name"]
        for profile in session.PROFILES:
            path = dirs["env"] / session.conf_name(db, profile)
            path.write_text(odoo_conf(cfg, password, name, port))
    for path in dirs["env"].iterdir():
        path.chmod(0o644)
    mounts = [
        (Path(cfg.e2e.stack_dir).resolve(), "/stack", True),
        (dirs["env"], session.ENV_DIR, True),
        (dirs["out"], session.OUT_DIR, False),
        (dirs["evidence"], session.EVIDENCE_DIR, False),
        (dirs["odoo-data"], session.ODOO_DATA_DIR, False),
    ]
    args = ["docker", "run", "-d", "--rm", "--platform", "linux/amd64",
            "--name", CONTAINER, "--user", "1000:1000", "--memory", cfg.e2e.memory,
            "--network", cfg.e2e.network, "--pull", "never"]  # fmt: skip
    for source, target, readonly in mounts:
        spec = f"type=bind,source={source},target={target}"
        args += ["--mount", spec + (",readonly" if readonly else "")]
    subprocess.run(["docker", "rm", "-f", CONTAINER], capture_output=True)
    subprocess.run([*args, image, "sleep", "infinity"], check=True, capture_output=True)
    try:
        yield dirs
    finally:
        subprocess.run(["docker", "rm", "-f", CONTAINER], capture_output=True)
        _drop()


def odoo_env(*argv: str, busy: int | None = None, timeout: int = 2400):
    """`odoo-env <argv>` in the container (BUSY_WAIT_SECONDS shortened when
    asked, through the same main())."""
    if busy is None:
        cmd = ["odoo-env", *argv]
    else:
        code = (
            "import sys; from columba.runner import odoo_env;"
            f" odoo_env.BUSY_WAIT_SECONDS = {busy};"
            " sys.exit(odoo_env.main(sys.argv[1:]))"
        )
        cmd = ["python", "-c", code, *argv]
    return subprocess.run(
        ["docker", "exec", CONTAINER, *cmd],
        capture_output=True,
        text=True,
        timeout=timeout,
    )


def scalar(sql: str) -> str:
    return _psql(sql, SCRATCH_DB).strip()


@contextlib.contextmanager
def watched(out: Path):
    """The steps the controller sees running while the block runs."""
    seen, ended = set(), threading.Event()

    def watch():
        while not ended.wait(1):
            events, _ = launcher.container_events(out)
            seen.update(e.phase for e in events if e.finished_at is None)

    thread = threading.Thread(target=watch)
    thread.start()
    try:
        yield seen
    finally:
        ended.set()
        thread.join()


def test_fresh_install_with_demo_and_the_fixtures(box):
    with watched(box["out"]) as running:
        done = odoo_env(
            "fresh", "scratch", "-i", "my_compassion", "--code", "base", "--demo"
        )
    assert done.returncode == 0, done.stdout[-3000:] + done.stderr[-3000:]
    # Story 9.4: each step known while it runs, and in `columba stats` after
    assert running == {"install", "fixtures"}
    events, problems = launcher.container_events(box["out"])
    assert [(e.phase, e.case_id, e.outcome) for e in events] == [
        ("install", "scratch", "ok"),
        ("fixtures", "scratch", "ok"),
    ]
    assert problems == []
    db = State(":memory:").db
    phases.record(db, "r-1", *events)
    report = "\n".join(stats.review_report(db, "r-1"))
    assert "install scratch" in report and "fixtures scratch" in report
    langs = scalar(
        "SELECT string_agg(code, ',' ORDER BY code) FROM res_lang WHERE active"
    )
    assert langs == "de_DE,en_US,fr_CH,it_IT,pl_PL"
    assert (
        scalar("SELECT count(DISTINCT company_id) FROM website WHERE is_my_compassion")
        == "2"
    )
    assert (
        scalar("SELECT count(*) FROM compassion_child WHERE global_id = 'FIXTURE00001'")
        == "1"
    )
    assert scalar("SELECT count(*) FROM ir_cron WHERE active") == "0"
    history = [
        json.loads(line)
        for line in (box["out"] / session.DB_HISTORY).read_text().splitlines()
    ]
    fixtures = [r for r in history if r.get("step") == "fixtures"][-1]
    assert fixtures["result"] == "ok", fixtures
    assert set(fixtures["fixtures"]["made"]) == {
        "languages",
        "pl_company",
        "websites",
        "payu_provider",
        "funds",
        "child",
        "currencies",
        "titles",
        "sale_taxes",
        "departed_child",
    }
    # Story 8.4: what the modules' own tests look up.
    inactive = scalar(
        "SELECT count(*) FROM res_currency WHERE NOT active AND (name = 'EUR'"
        " OR id IN (SELECT currency_id FROM res_company"
        " UNION SELECT currency_id FROM product_pricelist))"
    )
    assert inactive == "0"
    titles = "SELECT count(*) FROM res_partner_title WHERE is_shown_on_public_forms"
    assert scalar(titles) == "2"
    assert scalar("SELECT count(account_sale_tax_id) FROM res_company") == "0"
    assert scalar("SELECT count(*) FROM compassion_child WHERE state = 'F'") == "1"


def content() -> dict[str, str]:
    """Each table's row count and content, without the write stamps and the
    password hashes (the isolation sets the admin's again, freshly salted)."""
    tables = scalar("SELECT tablename FROM pg_tables WHERE schemaname = 'public'")
    union = " UNION ALL ".join(
        f"SELECT '{t}', count(*) || ' ' || md5(coalesce(string_agg(h, ',' ORDER BY h),"
        " '')) FROM (SELECT md5((to_jsonb(t) - 'write_date' - 'write_uid'"
        " - 'password')::text) AS h"
        f' FROM "{t}" t) x'
        for t in tables.split()
    )
    return dict(row.split("|", 1) for row in scalar(union).splitlines())


def test_the_fixtures_are_idempotent(box):
    before = content()
    done = odoo_env("fixtures", "scratch")
    assert done.returncode == 0, done.stdout[-3000:] + done.stderr[-3000:]
    after = content()
    assert {t for t in after if after[t] != before.get(t)} == set()
    assert (
        scalar("SELECT count(DISTINCT company_id) FROM website WHERE is_my_compassion")
        == "2"
    )
    assert (
        scalar("SELECT count(*) FROM compassion_child WHERE global_id = 'FIXTURE00001'")
        == "1"
    )


def test_serve_checks_the_database_and_hold_makes_others_busy(box):
    done = odoo_env("serve", "scratch", "--code", "base")
    assert done.returncode == 0, done.stdout[-3000:] + done.stderr[-3000:]
    assert f"url: http://127.0.0.1:{PORTS[1]}" in done.stdout
    login = subprocess.run(
        ["docker", "exec", CONTAINER, "curl", "-fsS", "-o", "/dev/null",
         f"http://127.0.0.1:{PORTS[1]}/web/login"],
        capture_output=True,
    )  # fmt: skip
    assert login.returncode == 0
    assert odoo_env("login", "scratch", "pl_donor_on_ch_site").returncode == 0
    assert odoo_env("hold", "scratch", "--holder", "tester-1").returncode == 0
    busy = odoo_env(
        "upgrade", "scratch", "--code", "base", "-u", "my_compassion",
        "--holder", "other", busy=3,
    )  # fmt: skip
    assert busy.returncode == 3, busy.stderr
    assert "held by tester-1" in busy.stderr
    assert odoo_env("release", "scratch", "--holder", "tester-1").returncode == 0
    assert odoo_env("stop", "scratch").returncode == 0


def test_drop_owned_by_keeps_the_extensions(box):
    code = (
        "from columba.runner.odoo_env import databases;"
        " databases.load_runtime().reset_scratch()"
    )
    done = subprocess.run(
        ["docker", "exec", CONTAINER, "python", "-c", code],
        capture_output=True,
        text=True,
        timeout=600,
    )
    assert done.returncode == 0, done.stderr[-3000:]
    assert scalar("SELECT to_regclass('public.ir_module_module') IS NULL") == "t"
    extensions = scalar(
        "SELECT string_agg(extname, ',' ORDER BY extname) FROM pg_extension"
    )
    assert "pg_trgm" in extensions and "unaccent" in extensions
    rolcreatedb = _psql(f"SELECT rolcreatedb FROM pg_roles WHERE rolname = '{ROLE}'")
    assert rolcreatedb.strip() == "f"
