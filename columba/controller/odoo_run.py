"""`columba odoo-run`: Odoo in the review image on a database without real
data (story 2.2). For the operator: dev and fixture databases on Columba's
PostgreSQL, never a review clone or the template.

The container runs with the launcher's hardening, the stack read-only at
/stack, on the E2E network, and connects as `columba_build`. That role's
password is a file in the secrets directory, mounted read-only: the
container's shell appends it to its own copy of the generated Odoo config.
The controller never reads it, and it is never in argv or the environment.
"""

from __future__ import annotations

import argparse
import os
import re
import secrets
import shutil
import subprocess
import tempfile
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from columba.config import Config
from columba.controller import stack
from columba.controller.launcher import CONTAINER_UID, _open_confined

BUILD_ROLE = "columba_build"  # LOGIN CREATEDB, nothing else (story 2.1)
BUILD_PASSWORD_FILE = "columba-build.password"

_NAME = re.compile(r"[a-z][a-z0-9_]{0,62}")
_MODULES = re.compile(r"[a-z0-9_]+(,[a-z0-9_]+)*")
_TEST_TAGS = re.compile(r"[A-Za-z0-9_/:.,*+\-\[\]]+")
_SYSTEM_DBS = {"postgres", "template0", "template1"}

CONF_IN = "/run/columba/odoo.conf.in"
PASSWORD_IN = "/run/columba/db-password"
SHOT_DIR = "/review/shot"
SHOT_NAME = "login.png"
# Odoo's data_dir (the filestore and sessions), kept per database on the
# host: a database without its filestore lacks its attachments and assets.
DATA_DIR = "/review/odoo-data"
READY_SECONDS = 300  # how long --serve waits for /web/login

# Run by `sh -c` in the container; Odoo's arguments follow as "$@".
_PREAMBLE = f"""set -eu
umask 077
cp {CONF_IN} /tmp/odoo.conf
if ! pw=$(cat {PASSWORD_IN} 2>/dev/null) || [ -z "$pw" ]; then
  echo "columba: cannot read the database password file" >&2
  exit 4
fi
printf 'db_password = %s\\n' "$pw" >> /tmp/odoo.conf
unset pw
umask 022
now() {{ date +%s%N; }}
took() {{
  echo "columba: $1 took $(awk "BEGIN {{ printf \\"%.1f\\", ($(now) - $2) / 1e9 }}")s"
}}
odoo() {{ /opt/odoo/bin/python /stack/odoo/odoo-bin -c /tmp/odoo.conf "$@"; }}
"""

_ONCE = """t=$(now)
rc=0
odoo "$@" --stop-after-init || rc=$?
took odoo $t
exit $rc
"""

_SERVE = """t=$(now)
odoo "$@" &
pid=$!
deadline=$(( $(date +%s) + {ready_seconds} ))
until curl -fsS --max-time 10 -o /dev/null "http://127.0.0.1:{port}/web/login"; do
  if ! kill -0 $pid 2>/dev/null; then echo "columba: Odoo stopped"; exit 3; fi
  if [ "$(date +%s)" -ge "$deadline" ]; then
    echo "columba: /web/login not ready after {ready_seconds}s"
    kill $pid
    exit 5
  fi
  sleep 1
done
took server_start $t
t=$(now)
agent-browser open "http://127.0.0.1:{port}/web/login"
agent-browser wait 'input[name=login]'
agent-browser screenshot {shot}
agent-browser close
took screenshot $t
kill $pid
wait $pid || true
"""


class OdooRunError(RuntimeError):
    """The request is refused or could not run."""


@dataclass(frozen=True)
class Request:
    db: str
    create: bool = False
    init: str | None = None
    update: str | None = None
    test_tags: str | None = None
    serve: bool = False
    screenshot: Path | None = None
    pr_head: Path | None = None

    @classmethod
    def from_args(cls, args: argparse.Namespace) -> Request:
        return cls(
            db=args.db,
            create=args.create,
            init=args.init,
            update=args.update,
            test_tags=args.test_tags,
            serve=args.serve,
            screenshot=Path(args.screenshot) if args.screenshot else None,
            pr_head=Path(args.pr_head) if args.pr_head else None,
        )


def check(cfg: Config, req: Request) -> None:
    """Refuse what odoo-run is not for, before anything runs."""
    name = req.db
    template = cfg.e2e.template
    if _NAME.fullmatch(name) is None:
        raise OdooRunError("database names are lowercase letters, digits and _")
    if name.startswith(("cr_", "cs_")):
        raise OdooRunError("refused: cr_* and cs_* databases are review databases")
    if name in {template, f"{template}_prev"} or name in _SYSTEM_DBS:
        raise OdooRunError(f"refused: {name} is not a dev or fixture database")
    if name == "columba":
        raise OdooRunError("refused: columba is Columba's own database")
    for label, value in (("--init", req.init), ("--update", req.update)):
        if value is not None and _MODULES.fullmatch(value) is None:
            raise OdooRunError(f"{label} takes module names separated by commas")
    if req.test_tags is not None and _TEST_TAGS.fullmatch(req.test_tags) is None:
        raise OdooRunError("--test-tags has characters Odoo does not use")
    if req.serve != (req.screenshot is not None):
        raise OdooRunError("--serve and --screenshot go together")
    if req.serve and req.test_tags:
        raise OdooRunError("--test-tags runs without --serve")
    if req.pr_head is not None and not req.pr_head.is_dir():
        raise OdooRunError("--pr-head is not a directory")


def password_path(cfg: Config) -> Path:
    return cfg.secrets_dir / BUILD_PASSWORD_FILE


def odoo_conf(cfg: Config, req: Request, *, role: str = BUILD_ROLE) -> str:
    """The Odoo config the container starts from (no password in it)."""
    pr_repo = cfg.repos[0].name if req.pr_head is not None else ""
    e2e = cfg.e2e
    options = {
        "addons_path": stack.addons_path(cfg, pr_repo),
        "data_dir": DATA_DIR,
        "db_host": e2e.postgres_host,
        "db_port": str(e2e.postgres_port),
        "db_user": role,
        "db_name": req.db,
        "dbfilter": f"^{req.db}$",
        "list_db": "False",
        "workers": "0",
        "max_cron_threads": "0",
        # The container's --memory bounds Odoo. Odoo's own limits measure
        # virtual memory: its hard one (RLIMIT_AS) crashes Python under
        # amd64 emulation, its soft one restarts the server there.
        "limit_memory_hard": "0",
        "limit_memory_soft": "0",
        "without_demo": "all",
        "connect_fake": "True",
        "http_interface": "127.0.0.1",
        # The spare: 8069, which some tours expect.
        "http_port": str(e2e.http_ports[-1]),
    }
    return "[options]\n" + "".join(f"{k} = {v}\n" for k, v in options.items())


def odoo_args(req: Request) -> list[str]:
    args = ["-d", req.db]
    if req.init:
        args += ["--init", req.init]
    if req.update:
        args += ["--update", req.update]
    if req.test_tags:
        args += ["--test-enable", "--test-tags", req.test_tags]
    return args


def script(cfg: Config, req: Request) -> str:
    if req.serve:
        body = _SERVE.format(
            port=cfg.e2e.http_ports[-1],
            shot=f"{SHOT_DIR}/{SHOT_NAME}",
            ready_seconds=READY_SECONDS,
        )
    else:
        body = _ONCE
    return _PREAMBLE + body


def docker_args(
    cfg: Config,
    req: Request,
    *,
    conf: Path,
    password: Path,
    data_dir: Path,
    shot_dir: Path | None,
    name: str,
) -> list[str]:
    """`docker run` arguments: the launcher's hardening, no secret."""
    mounts = [
        (Path(cfg.e2e.stack_dir).resolve(), "/stack", True),
        (conf, CONF_IN, True),
        (password, PASSWORD_IN, True),
        (data_dir, DATA_DIR, False),
    ]
    if req.pr_head is not None:
        mounts.append((req.pr_head.resolve(), stack.CONTAINER_PR, True))
    if shot_dir is not None:
        mounts.append((shot_dir, SHOT_DIR, False))
    args = [
        "run",
        "--rm",
        "--platform",
        "linux/amd64",
        "--name",
        name,
        "--user",
        f"{CONTAINER_UID}:{CONTAINER_UID}",
        "--memory",
        cfg.e2e.memory,
        "--cpus",
        f"{float(cfg.review.cpus):g}",
        "--pids-limit",
        "4096",
        "--security-opt",
        "no-new-privileges",
        "--cap-drop",
        "ALL",
        "--network",
        cfg.e2e.network,
        "--pull",
        "never",
    ]
    for source, target, readonly in mounts:
        if "," in str(source):
            raise OdooRunError("a mount path contains a comma")
        spec = f"type=bind,source={source},target={target}"
        args += ["--mount", spec + (",readonly" if readonly else "")]
    args += [cfg.review.image, "sh", "-c", script(cfg, req), "sh", *odoo_args(req)]
    return args


def copy_confined(directory: Path, name: str, dest: Path) -> str | None:
    """Copy directory/name to dest only when it is a regular file, never
    following a link the container may have planted. None, or the problem."""
    dir_fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fd, problem = _open_confined(dir_fd, name)
    finally:
        os.close(dir_fd)
    if fd is None:
        return problem
    with os.fdopen(fd, "rb") as src, open(dest, "wb") as dst:
        shutil.copyfileobj(src, dst)
    return None


def data_dir(cfg: Config, db: str) -> Path:
    return cfg.state_dir.resolve() / "odoo-run" / db


def create_sql(db: str, role: str) -> str:
    return (
        f'CREATE DATABASE "{db}" OWNER "{role}" ALLOW_CONNECTIONS false;\n'
        f'REVOKE CONNECT ON DATABASE "{db}" FROM PUBLIC;\n'
        f'ALTER DATABASE "{db}" ALLOW_CONNECTIONS true;\n'
    )


def run(
    cfg: Config,
    req: Request,
    *,
    role: str = BUILD_ROLE,
    password: Path | None = None,
    run_cmd: Callable[..., subprocess.CompletedProcess] = subprocess.run,
    out: Callable[[str], None] = lambda line: print(line, flush=True),
) -> int:
    """Create the database if asked, run Odoo once (or serve and take the
    screenshot), print how long each step took. Returns Odoo's exit code."""
    check(cfg, req)
    if _NAME.fullmatch(role) is None:
        raise OdooRunError("invalid role name")
    password = password or password_path(cfg)
    if not password.is_file():
        raise OdooRunError(f"missing password file {password}")
    started = time.monotonic()
    if req.create:
        t = time.monotonic()
        done = run_cmd(
            [
                "docker",
                "exec",
                "-i",
                cfg.e2e.postgres_container,
                "psql",
                "-U",
                "columba",
                "-v",
                "ON_ERROR_STOP=1",
                "-q",
                "-d",
                "postgres",
            ],
            input=create_sql(req.db, role),
            text=True,
            capture_output=True,
        )
        if done.returncode:
            raise OdooRunError(f"could not create {req.db} (does it exist already?)")
        shutil.rmtree(data_dir(cfg, req.db), ignore_errors=True)  # an older db's
        out(f"columba: create took {time.monotonic() - t:.1f}s")
    data = data_dir(cfg, req.db)
    data.mkdir(parents=True, exist_ok=True)
    data.chmod(0o777)  # the container's uid writes here

    work = Path(tempfile.mkdtemp(prefix="columba-odoo-run-"))
    try:
        conf = work / "odoo.conf"
        conf.write_text(odoo_conf(cfg, req, role=role), encoding="utf-8")
        conf.chmod(0o644)
        shot_dir = None
        if req.serve:
            shot_dir = work / "shot"
            shot_dir.mkdir()
            shot_dir.chmod(0o777)  # the container's uid writes here
        name = f"columba-odoo-{req.db}-{secrets.token_hex(3)}"
        args = docker_args(
            cfg,
            req,
            conf=conf,
            password=password,
            data_dir=data,
            shot_dir=shot_dir,
            name=name,
        )
        t = time.monotonic()
        code = run_cmd(["docker", *args]).returncode
        out(f"columba: container took {time.monotonic() - t:.1f}s")
        if req.serve and req.screenshot is not None and code == 0:
            assert shot_dir is not None
            problem = copy_confined(shot_dir, SHOT_NAME, req.screenshot)
            if problem:
                out(f"columba: no screenshot: {problem}")
                code = 1
            else:
                out(f"columba: screenshot in {req.screenshot}")
    finally:
        shutil.rmtree(work, ignore_errors=True)
    out(f"columba: total {time.monotonic() - started:.1f}s")
    return code
