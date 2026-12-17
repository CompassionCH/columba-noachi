"""Fakes for story 7.4a's tests: an `odoo-bin` and a `psql` that are
scripts, an env.json from the sample with free ports, and a runtime on a
temporary tree. No Odoo, no PostgreSQL, no network beyond 127.0.0.1.

The fakes share one directory (`$FAKE_DIR`): `plan.json` says how they
behave, `installed.json` holds each database's installed modules (the fake
Odoo adds what it installs, the fake psql reads it and `DROP OWNED BY`
clears it), and `odoo.jsonl` / `psql.jsonl` record every call.
"""

from __future__ import annotations

import copy
import json
import os
import socket
import sys
from importlib.resources import files
from pathlib import Path
from typing import Any

from columba import phases, session
from columba.runner.odoo_env import databases

FAKE_ODOO = r"""
import http.server, json, os, re, signal, sys, time
fake = os.environ["FAKE_DIR"]
argv = sys.argv[1:]
plan = json.load(open(os.path.join(fake, "plan.json")))
joined = " ".join(argv)
conf = argv[argv.index("-c") + 1]
dbname = re.search(r"^db_name = (\S+)$", open(conf).read(), re.M).group(1)
stdin = "" if sys.stdin is None or sys.stdin.isatty() else sys.stdin.read()
keep = ("COLUMBA_LOGIN_SPEC", "COLUMBA_LOGIN_PASSWORD", "GH_TOKEN", "PGPASSWORD")
call = {"argv": argv, "db": dbname, "pid": os.getpid(), "stdin": stdin[:200],
        "env": {k: os.environ[k] for k in keep if k in os.environ}}
with open(os.path.join(fake, "odoo.jsonl"), "a") as f:
    f.write(json.dumps(call) + "\n")

def modules(flag):
    out = []
    for i, a in enumerate(argv):
        if a == flag and i + 1 < len(argv):
            out += argv[i + 1].split(",")
    return out

rules = plan.get("rules", [])
rule = next((r for r in rules if all(m in joined for m in r["match"])), {})
time.sleep(rule.get("sleep", 0))
log = sys.stdout
if argv[0] == "shell":
    if "FIXTURE" in stdin:
        steps = ("languages", "pl_company", "websites", "payu_provider", "funds",
                 "child", "currencies", "titles", "sale_taxes", "departed_child")
        print(plan.get("fixtures_output", "\n".join(
            f"FIXTURE {s} ok 0.1" for s in steps)))
    elif "COLUMBA_LOGIN_SPEC" in stdin:
        spec = json.loads(os.environ["COLUMBA_LOGIN_SPEC"])
        host = "http://website-2.localhost:%s" % plan.get("port", 0)
        found = plan.get("login", {"login": spec["login"], "host": host})
        print("COLUMBA_LOGIN " + json.dumps(found))
    else:
        print(plan.get("shell_output", "shell ran"))
    sys.exit(rule.get("code", 0))
if "--http-port" in argv and "--stop-after-init" not in argv:
    port = int(argv[argv.index("--http-port") + 1])
    mode = plan.get("server", "ok")
    if mode == "exit":
        sys.exit(3)
    answer_db = plan.get("server_db") or dbname
    class H(http.server.BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass
        def reply(self, code, body):
            data = json.dumps(body).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
        def do_GET(self):
            self.reply(500 if mode == "error" else 200, {})
        def do_POST(self):
            n = int(self.headers.get("Content-Length") or 0)
            self.rfile.read(n)
            if self.path == "/web/session/authenticate":
                self.reply(200, {"result": {"uid": 2}})
            else:
                self.reply(200, {"result": {"db": answer_db}})
    print("serving on", port, flush=True)
    http.server.HTTPServer(("127.0.0.1", port), H).serve_forever()
state = os.path.join(fake, "installed.json")
installed = json.load(open(state)) if os.path.exists(state) else {}
requested = modules("-i") + modules("-u")
for n, m in enumerate(requested, 1):
    print(f"odoo.modules.loading: Loading module {m} ({n}/{len(requested)})")
for module in rule.get("loaded", ()):
    print(f"odoo.modules.loading: Loading module {module} (1/9)")
if rule.get("fail_module"):
    print(f"odoo.modules.loading: Loading module {rule['fail_module']} (9/9)")
    print("Traceback (most recent call last):\nValueError: boom")
    print("odoo.modules.registry: Failed to load registry")
    sys.exit(rule.get("code", 1))
code = rule.get("code", 0)
if code == 0:
    installed.setdefault(dbname, [])
    added = set(modules("-i")) - set(rule.get("ignore", []))  # Odoo skips these
    installed[dbname] = sorted(set(installed[dbname]) | added)
    json.dump(installed, open(state, "w"))
sys.exit(code)
"""

FAKE_PSQL = r"""
import json, os, sys
fake = os.environ["FAKE_DIR"]
argv = sys.argv[1:]
dbname = argv[argv.index("-d") + 1]
script = sys.stdin.read() if "-f" in argv else ""
plan = json.load(open(os.path.join(fake, "plan.json")))
call = {"argv": argv, "db": dbname, "script": script,
        "pgoptions": os.environ.get("PGOPTIONS"),
        "password_in_env": bool(os.environ.get("PGPASSWORD"))}
with open(os.path.join(fake, "psql.jsonl"), "a") as f:
    f.write(json.dumps(call) + "\n")
state = os.path.join(fake, "installed.json")
installed = json.load(open(state)) if os.path.exists(state) else {}
if plan.get("psql_code"):
    print("ERROR: fake failure", file=sys.stderr)
    sys.exit(plan["psql_code"])
if "DROP OWNED BY" in script:
    installed[dbname] = []
    json.dump(installed, open(state, "w"))
elif "ir_module_module" in script:
    print(json.dumps(installed.get(dbname, [])))
elif "information_schema.columns c" in script:
    print(json.dumps(plan.get("probe", [])))
"""


def free_ports(n: int) -> list[int]:
    socks, ports = [], []
    for _ in range(n):
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        socks.append(s)
        ports.append(s.getsockname()[1])
    for s in socks:
        s.close()
    return ports


def sample_env() -> dict[str, Any]:
    return json.loads(files("columba.schemas").joinpath("env-sample.json").read_text())


class Fake:
    """A temporary review tree with the fakes; `runtime()` builds the
    LocalRuntime on it, `call(argv)` runs a command in this process."""

    def __init__(self, root: Path, env: dict[str, Any] | None = None) -> None:
        self.root = root
        self.dir = root / "fake"
        self.dir.mkdir(parents=True)
        self.env_dir = root / "env"
        self.env_dir.mkdir()
        self.out = root / "out"
        self.out.mkdir()
        self.evidence = root / "evidence"
        self.state = root / "state"
        self.data = root / "odoo-data"
        self.companions = root / "companions"
        self.companions.mkdir()
        self.odoo = self.dir / "odoo-bin"
        self.odoo.write_text(FAKE_ODOO)
        self.psql = self.dir / "psql"
        self.psql.write_text(f"#!{sys.executable}\n" + FAKE_PSQL)
        self.psql.chmod(0o755)
        self.env = copy.deepcopy(env) if env is not None else sample_env()
        anon, scratch, spare = free_ports(3)
        self.env["ports"] = [anon, scratch, spare]
        for db, port in ((session.ANON, anon), (session.SCRATCH, scratch)):
            self.env["databases"][db]["port"] = port
            self.env["databases"][db]["urls"] = {"base": f"http://127.0.0.1:{port}"}
        self.plan: dict[str, Any] = {"rules": [], "port": scratch}
        self.secrets = {
            "PGHOST": "columba-pg",
            "PGPORT": "5432",
            "PGUSER": self.env["role"],
            "PGPASSWORD": "role-secret",
            "ODOO_ADMIN_PASSWORD": "admin-secret",
            **{
                f"CONTEXT_PASSWORD_{c.upper()}": f"pw-{c}" for c in self.env["contexts"]
            },
        }
        self.write()

    def write(self) -> None:
        (self.env_dir / session.ENV_JSON).write_text(json.dumps(self.env))
        (self.env_dir / session.DB_ENV).write_text(
            "".join(f"{k}={v}\n" for k, v in self.secrets.items())
        )
        for db in session.DATABASES:
            for profile in session.PROFILES:
                name = session.conf_name(db, profile)
                (self.env_dir / name).write_text(
                    f"[options]\ndb_name = {self.env['databases'][db]['name']}\n"
                    f"profile = {profile}\n"
                )
        self.save_plan()

    def save_plan(self) -> None:
        (self.dir / "plan.json").write_text(json.dumps(self.plan))

    def rule(self, *match: str, **behaviour: Any) -> None:
        self.plan["rules"].append({"match": list(match), **behaviour})
        self.save_plan()

    def installed(self, database: str, modules: list[str]) -> None:
        path = self.dir / "installed.json"
        data = json.loads(path.read_text()) if path.exists() else {}
        data[self.env["databases"][database]["name"]] = modules
        path.write_text(json.dumps(data))

    def environ(self) -> dict[str, str]:
        return {"FAKE_DIR": str(self.dir)}

    def runtime(self, **kwargs: Any) -> databases.LocalRuntime:
        return databases.load_runtime(
            env_dir=self.env_dir,
            out=self.out,
            evidence=self.evidence,
            state_dir=self.state,
            data_dir=self.data,
            companions=self.companions,
            python=sys.executable,
            odoo_bin=str(self.odoo),
            psql=str(self.psql),
            **kwargs,
        )

    def calls(self, kind: str = "odoo") -> list[dict[str, Any]]:
        path = self.dir / f"{kind}.jsonl"
        if not path.exists():
            return []
        return [json.loads(line) for line in path.read_text().splitlines()]

    def history(self) -> list[dict[str, Any]]:
        path = self.out / session.DB_HISTORY
        if not path.exists():
            return []
        return [json.loads(line) for line in path.read_text().splitlines()]

    def events(self) -> list[tuple[str, str | None, str | None]]:
        """The steps of out/phases.jsonl: (phase, case_id, outcome), None as
        the outcome of one that has not ended."""
        path = self.out / phases.EVENTS_FILE
        events, problems = phases.read_events(
            path.read_bytes() if path.exists() else b""
        )
        assert problems == []
        return [(e.phase, e.case_id, e.outcome) for e in events]

    def setup(self) -> dict[str, Any]:
        return json.loads((self.out / session.ENV_SETUP).read_text())

    def gate(self, kind: str = "static") -> None:
        """A checkpoint generation of `kind` and the pointer to it."""
        root = self.out / session.CHECKPOINT_DIR
        seq = len(list(root.glob("gen-*"))) + 1 if root.exists() else 1
        gen = root / session.generation_name(seq)
        gen.mkdir(parents=True)
        (gen / session.CHECKPOINT_META).write_text(json.dumps({"kind": kind}))
        tmp = root / "current.tmp"
        tmp.symlink_to(gen.name)
        os.replace(tmp, root / session.CHECKPOINT_CURRENT)

    def driver(
        self, argv: list[str], *, busy: float = 2.0, gate: bool = True
    ) -> list[str]:
        """argv for a separate process that runs `odoo-env <argv>` on this
        tree through the contract's main()."""
        config = {
            "env_dir": str(self.env_dir),
            "out": str(self.out),
            "evidence": str(self.evidence),
            "state_dir": str(self.state),
            "data_dir": str(self.data),
            "companions": str(self.companions),
            "python": sys.executable,
            "odoo_bin": str(self.odoo),
            "psql": str(self.psql),
        }
        code = DRIVER.format(config=json.dumps(config), busy=busy, gate=gate)
        return [sys.executable, "-c", code, *argv]


DRIVER = """
import json, sys
from pathlib import Path
from columba.runner import odoo_env
from columba.runner.odoo_env import databases
config = json.loads({config!r})
odoo_env.BUSY_WAIT_SECONDS = {busy}
databases.STOP_GRACE_SECONDS = 2
databases.PBKDF2_ROUNDS = 1000
databases.POLL_SECONDS = 0.05
databases.LOGIN_POLL_SECONDS = 0.05
kwargs = {{k: (v if k in ("python", "odoo_bin", "psql") else Path(v))
          for k, v in config.items()}}
odoo_env.static_gate_open = lambda out=None: {gate}
databases_load = databases.load_runtime
databases.load_runtime = lambda: databases_load(**kwargs)
sys.exit(odoo_env.main(sys.argv[1:]))
"""
