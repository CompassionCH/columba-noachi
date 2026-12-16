from __future__ import annotations

import json
import subprocess
from dataclasses import replace
from pathlib import Path

import pytest

from columba.controller import stack
from columba.controller.stack import StackError

BASE_MODULES = """\
[submodule "web"]
\tpath = web
\turl = https://github.com/OCA/web
[submodule "compassion-website"]
\tpath = compassion-website
\turl = https://github.com/acme/site.git
[submodule "paid-addons"]
\tpath = paid-addons
\turl = git@github.com:acme/paid-addons.git
"""
SWISS_MODULES = """\
[submodule "hr"]
\tpath = hr
\turl = git@github.com:OCA/hr.git
[submodule "site-copy"]
\tpath = nested/site
\turl = ../site
"""


@pytest.fixture
def stack_cfg(cfg, tmp_path):
    root = tmp_path / "stack"
    for parent, text in zip(stack.PARENTS, (BASE_MODULES, SWISS_MODULES), strict=True):
        (root / parent).mkdir(parents=True)
        (root / parent / ".gitmodules").write_text(text)
    return replace(cfg, e2e=replace(cfg.e2e, stack_dir=root))


def test_addons_path_lists_odoo_then_every_submodule_in_order(stack_cfg):
    assert stack.addons_path(stack_cfg, "").split(",") == [
        "/stack/odoo/addons",
        "/stack/addons-compassion-base/web",
        "/stack/addons-compassion-base/compassion-website",
        "/stack/addons-compassion-base/paid-addons",
        "/stack/addons-compassion-switzerland/hr",
        "/stack/addons-compassion-switzerland/nested/site",
    ]


def test_addons_path_replaces_the_pr_repo_https_and_relative(stack_cfg):
    # org "acme" (conftest): "site" is pinned over HTTPS in one parent and
    # relative to the parent in the other; both become the PR's head.
    entries = stack.addons_path(stack_cfg, "site").split(",")
    assert entries.count("/review/pr") == 2
    assert "/stack/addons-compassion-base/compassion-website" not in entries
    assert "/stack/addons-compassion-base/web" in entries


def test_addons_path_replaces_an_ssh_remote(stack_cfg):
    entries = stack.addons_path(stack_cfg, "paid-addons").split(",")
    assert entries[3] == "/review/pr"
    assert "/stack/addons-compassion-base/paid-addons" not in entries


def test_addons_path_never_matches_another_owner(stack_cfg):
    # OCA/hr and OCA/web are not the org's repos.
    with pytest.raises(StackError, match="not a submodule"):
        stack.addons_path(stack_cfg, "hr")


# --- E7 contract C6: profiles and the companion layout -------------------------


@pytest.mark.parametrize(
    "name, pr_tree, companion_tree",
    [
        ("pr", "/review/pr", "/review/companions/paid-addons/merged"),
        ("pr-only", "/review/pr", "/review/companions/paid-addons/base"),
        ("companions-only", "/review/base", "/review/companions/paid-addons/merged"),
        ("base", "/review/base", "/review/companions/paid-addons/base"),
    ],
)
def test_each_profile_puts_the_pr_and_companion_trees_in_place(
    stack_cfg, name, pr_tree, companion_tree
):
    profile = stack.profile(name, "site", ["paid-addons"])
    entries = stack.addons_path(stack_cfg, profile).split(",")
    assert entries == [
        "/stack/odoo/addons",
        "/stack/addons-compassion-base/web",
        pr_tree,
        companion_tree,
        "/stack/addons-compassion-switzerland/hr",
        pr_tree,
    ]


def test_a_profile_without_companions_leaves_every_other_repo_at_its_pin(
    stack_cfg,
):
    entries = stack.addons_path(stack_cfg, stack.profile("base", "site")).split(",")
    assert entries.count("/review/base") == 2
    assert "/stack/addons-compassion-base/paid-addons" in entries


def test_the_pr_profile_matches_the_legacy_repo_argument(stack_cfg):
    assert stack.addons_path(stack_cfg, stack.profile("pr", "site")) == (
        stack.addons_path(stack_cfg, "site")
    )


def test_a_companion_outside_the_stack_is_refused(stack_cfg):
    # tools is never on the addons path: story 7.3 never passes it.
    profile = stack.profile("pr", "site", ["tools"])
    with pytest.raises(StackError, match="tools is not a submodule"):
        stack.addons_path(stack_cfg, profile)


@pytest.mark.parametrize(
    "call",
    [
        lambda: stack.profile("head", "site"),
        lambda: stack.profile("pr", "site", ["site"]),
        lambda: stack.companion_tree("..", "base"),
        lambda: stack.companion_tree("tools", "pr"),
        lambda: stack.companion_tree("a/b", "head"),
    ],
)
def test_unknown_profiles_and_trees_are_refused(call):
    with pytest.raises(ValueError):
        call()


def test_companion_layout():
    assert [stack.companion_tree("tools", t) for t in ("head", "base", "merged")] == [
        "/review/companions/tools/head",
        "/review/companions/tools/base",
        "/review/companions/tools/merged",
    ]


def test_pr_in_stack_names_every_pinned_copy_of_the_prs_repo(stack_cfg):
    root = stack_cfg.e2e.stack_dir.resolve()
    assert stack.pr_in_stack(stack_cfg, "site") == (
        root / "addons-compassion-base" / "compassion-website",
        root / "addons-compassion-switzerland" / "nested" / "site",
    )
    assert stack.pr_in_stack(stack_cfg, "hr") == ()


def test_addons_path_needs_a_synced_stack(cfg, tmp_path):
    cfg = replace(cfg, e2e=replace(cfg.e2e, stack_dir=tmp_path / "none"))
    with pytest.raises(StackError, match="stack sync"):
        stack.addons_path(cfg, "")


def _git(*args: str, cwd: Path) -> str:
    return subprocess.run(
        ["git", *args], cwd=cwd, check=True, capture_output=True, text=True
    ).stdout.strip()


def _repo(path: Path) -> None:
    path.mkdir(parents=True)
    _git("init", "--quiet", cwd=path)
    _git("config", "user.email", "t@example.com", cwd=path)
    _git("config", "user.name", "t", cwd=path)


def _commit(path: Path) -> str:
    _git("commit", "--quiet", "--allow-empty", "-m", "c", cwd=path)
    return _git("rev-parse", "HEAD", cwd=path)


def test_read_revisions_records_trees_and_pinned_submodules(tmp_path):
    root = tmp_path / "stack"
    _repo(root / "odoo")
    odoo_sha = _commit(root / "odoo")
    _repo(root / stack.NORDIC)
    nordic_sha = _commit(root / stack.NORDIC)
    pins = {}
    for parent in stack.PARENTS:
        _repo(root / parent)
        sub = f"{parent[-4:]}-sub"
        pins[f"{parent}/{sub}"] = sha = "ab" * 20
        _git(
            "update-index",
            "--add",
            "--cacheinfo",
            f"160000,{sha},{sub}",
            cwd=root / parent,
        )
        (root / parent / "README").write_text("x")
        _git("add", "README", cwd=root / parent)
        pins[parent] = _commit(root / parent)

    def git(args):
        return subprocess.run(
            ["git", *args], check=True, capture_output=True, text=True
        ).stdout.strip()

    assert stack.read_revisions(root, git) == {
        "odoo": odoo_sha,
        stack.NORDIC: nordic_sha,
        **pins,
    }


def test_revisions_reads_the_recorded_file(cfg, tmp_path):
    cfg = replace(cfg, e2e=replace(cfg.e2e, stack_dir=tmp_path))
    (tmp_path / "revisions.json").write_text(json.dumps({"odoo": "a" * 40}))
    assert stack.revisions(cfg) == {"odoo": "a" * 40}
    (tmp_path / "revisions.json").write_text("[1]")
    with pytest.raises(StackError):
        stack.revisions(cfg)


def test_auth_env_sends_the_token_to_the_org_only_and_not_in_argv():
    env = stack._auth_env({"GIT_CONFIG_COUNT": "0"}, "acme", "ghs_secret")
    entries = dict(stack._config_entries(env))
    header = entries.pop("http.https://github.com/acme/.extraHeader")
    assert header.startswith("Authorization: Basic ")
    assert "ghs_secret" not in header  # base64, as git sends it
    assert entries == {
        "credential.helper": "",
        "url.https://github.com/.insteadOf": "git@github.com:",
        "gc.autoDetach": "false",
        "maintenance.autoDetach": "false",
        "core.checkStat": "minimal",
        "core.trustctime": "false",
    }


class FakeApp:
    def __init__(self):
        self.minted: list[dict] = []
        self.revoked: list[str] = []

    def mint(self, scope):
        self.minted.append(scope)
        return "ghs_token"

    def revoke(self, token):
        self.revoked.append(token)


@pytest.fixture
def sync_stack(cfg, tmp_path, monkeypatch):
    state = tmp_path / "var"
    state.mkdir()
    cfg = replace(
        cfg, state_dir=state, e2e=replace(cfg.e2e, stack_dir=tmp_path / "stack")
    )
    upstream = tmp_path / "upstream"
    _repo(upstream)
    _git("symbolic-ref", "HEAD", f"refs/heads/{cfg.e2e.stack_branch}", cwd=upstream)
    pin = _commit(upstream)
    head = _commit(upstream)
    real_run_git = stack._run_git

    def use_local_git(*, reject_pin=False):
        git_calls = []

        def run_git(env):
            git = real_run_git(env)

            def local_git(args):
                git_calls.append(args)
                if reject_pin and args[2:3] == ["fetch"] and args[-1] == pin:
                    raise StackError("git fetch failed")
                return git(
                    [
                        upstream.as_uri()
                        if arg.startswith("https://github.com/")
                        else arg
                        for arg in args
                    ]
                )

            return local_git

        monkeypatch.setattr(stack, "_run_git", run_git)
        return cfg, pin, head, git_calls

    return use_local_git


def test_sync_fetches_the_odoo_pin_and_checks_it_out_detached(sync_stack):
    cfg, pin, head, git_calls = sync_stack()
    (cfg.state_dir / "stack-pins.yaml").write_text(f"odoo: {pin}\n")
    root = cfg.e2e.stack_dir

    stack.sync(cfg, FakeApp())

    assert stack.revisions(cfg) == {
        "odoo": pin,
        stack.NORDIC: head,
        **dict.fromkeys(stack.PARENTS, head),
    }
    assert json.loads((root / stack.REVISIONS).read_text())["odoo_source"] == "pinned"
    assert _git("rev-parse", "HEAD", cwd=root / "odoo") == pin
    assert _git("rev-parse", "--abbrev-ref", "HEAD", cwd=root / "odoo") == "HEAD"
    assert [
        "-C",
        str(root.with_name(".stack.next") / "odoo"),
        "fetch",
        "--quiet",
        "--no-tags",
        "--depth",
        "1",
        "origin",
        pin,
    ] in git_calls


@pytest.mark.parametrize("existing_checkout", [False, True])
def test_sync_fetches_the_branch_when_the_odoo_sha_fetch_is_refused(
    sync_stack, existing_checkout
):
    cfg, pin, head, git_calls = sync_stack(reject_pin=True)
    app = FakeApp()
    revisions_path = cfg.e2e.stack_dir / stack.REVISIONS
    if existing_checkout:
        stack.sync(cfg, app)
        assert stack.revisions(cfg)["odoo"] == head
        assert json.loads(revisions_path.read_text())["odoo_source"] == "branch"

    pins = cfg.state_dir / "stack-pins.yaml"
    pins.write_text(f"odoo: {pin.upper()}\n")
    stack.sync(cfg, app)
    assert stack.revisions(cfg)["odoo"] == pin
    assert json.loads(revisions_path.read_text())["odoo_source"] == "pinned"
    odoo_fetches = [
        args[3:]
        for args in git_calls
        if args[:3]
        == ["-C", str(cfg.e2e.stack_dir.with_name(".stack.next") / "odoo"), "fetch"]
    ]
    direct, fallback = odoo_fetches
    assert direct[-1] == pin
    assert fallback[-1] == f"refs/heads/{cfg.e2e.stack_branch}"
    assert ("--unshallow" in fallback) == existing_checkout

    pins.unlink()
    stack.sync(cfg, app)
    assert stack.revisions(cfg)["odoo"] == head
    assert json.loads(revisions_path.read_text())["odoo_source"] == "branch"


@pytest.mark.parametrize(
    ("contents", "error"),
    [
        ("odoo: deadbeef\n", "stack-pins.yaml requires a full 40-character"),
        (f"odoo: {'z' * 40}\n", "stack-pins.yaml requires a full 40-character"),
        ("other: no-odoo-pin\n", "stack-pins.yaml requires a full 40-character"),
        ("odoo: [\n", "cannot read stack-pins.yaml"),
    ],
)
def test_sync_rejects_an_invalid_pins_file_before_changing_the_stack(
    stack_cfg, tmp_path, contents, error
):
    state = tmp_path / "var"
    state.mkdir()
    cfg = replace(stack_cfg, state_dir=state)
    (state / "stack-pins.yaml").write_text(contents)
    revisions = cfg.e2e.stack_dir / "revisions.json"
    revisions.write_text('{"odoo": "old"}')
    app = FakeApp()

    with pytest.raises(StackError, match=error):
        stack.sync(cfg, app)

    assert stack.revisions(cfg) == {"odoo": "old"}
    assert app.minted == []


def test_sync_revokes_its_token_when_git_fails(cfg, tmp_path, monkeypatch):
    cfg = replace(
        cfg,
        e2e=replace(cfg.e2e, stack_dir=tmp_path / "stack"),
        state_dir=tmp_path / "var",
    )
    calls = []

    def run_git(env):
        assert "ghs_token" not in " ".join(env.values())  # base64 only

        def git(args):
            calls.append(args)
            assert not any("ghs_token" in a for a in args)
            raise StackError("git clone failed")

        return git

    monkeypatch.setattr(stack, "_run_git", run_git)
    (tmp_path / "stack").mkdir()
    (tmp_path / "stack" / "revisions.json").write_text('{"odoo": "old"}')
    app = FakeApp()
    with pytest.raises(StackError):
        stack.sync(cfg, app, on_step=lambda _: None)
    assert app.revoked == ["ghs_token"]
    assert stack.revisions(cfg) == {"odoo": "old"}
    scope = app.minted[0]
    assert scope["permissions"] == {"contents": "read", "metadata": "read"}
    assert calls[0][:2] == ["clone", "--quiet"]
    assert "https://github.com/odoo/odoo.git" in calls[0]


# --- story 8.5: the next stack beside the current one --------------------------

SITE = f"{stack.PARENTS[0]}/compassion-website"


@pytest.fixture
def live_stack(cfg, tmp_path, monkeypatch):
    """A synced stack with submodules, whose remotes are local. `calls` gets
    each git command; `fail` (a test of its arguments) makes one fail."""
    from tests import stack_world

    world = stack_world.build(tmp_path / "world")
    cfg = replace(
        cfg,
        state_dir=tmp_path / "var",
        e2e=replace(cfg.e2e, stack_dir=world.root),
    )
    cfg.state_dir.mkdir()
    real, calls = stack._run_git, []
    urls = {
        url: f"file://{world.remotes / name}.git" for name, url, _ in stack._trees(cfg)
    }

    class Live:
        def __init__(self):
            self.cfg, self.world, self.calls = cfg, world, calls
            self.fail = lambda args: False
            self.during = lambda args: None

        def sync(self):
            return stack.sync(cfg, FakeApp(), on_step=lambda _: None)

        def advance(self, text="newer\n"):
            """The site fixed upstream, and the parent pinning the fix."""
            remotes = world.remotes
            site, base = remotes / "work/site", remotes / "work" / stack.PARENTS[0]
            (site / "models.py").write_text(text)
            stack_world.git("commit", "-qam", "newer", cwd=site)
            sha = stack_world.git("rev-parse", "HEAD", cwd=site)
            push = ["push", "-q"]
            head = "HEAD:refs/heads/18.0"
            stack_world.git(*push, f"{remotes}/site.git", head, cwd=site)
            entry = f"160000,{sha},compassion-website"
            stack_world.git("update-index", "--cacheinfo", entry, cwd=base)
            stack_world.git("commit", "-qm", "pin newer", cwd=base)
            stack_world.git(*push, f"{remotes}/{base.name}.git", head, cwd=base)
            return sha

        def model(self):
            return (world.root / SITE / "models.py").read_text()

    live = Live()

    def run_git(env):
        git = real({**env, "GIT_ALLOW_PROTOCOL": "file"})

        def local(args):
            calls.append(args)
            live.during(args)
            if live.fail(args):
                raise StackError("git failed")
            return git([urls.get(a, a) for a in args])

        return local

    monkeypatch.setattr(stack, "_run_git", run_git)
    live.sync()  # its revisions.json as this code writes it
    calls.clear()
    return live


def leftovers(live) -> list[str]:
    return [p.name for p in live.world.root.parent.glob(".stack.*")]


def test_a_sync_brings_the_new_commits_and_leaves_one_stack(live_stack):
    sha = live_stack.advance()
    before = (live_stack.world.root / "odoo/addons/base/x.py").stat().st_ino
    found = live_stack.sync()
    assert found[SITE] == stack.revisions(live_stack.cfg)[SITE] == sha
    assert live_stack.model() == "newer\n"
    assert leftovers(live_stack) == []
    # what did not move is the same file, not a copy
    assert (live_stack.world.root / "odoo/addons/base/x.py").stat().st_ino == before
    # and the next one starts from it
    assert live_stack.advance("newest\n") == live_stack.sync()[SITE]


def test_a_sync_with_nothing_new_only_records_the_time(live_stack, monkeypatch):
    from tests.stack_world import snapshot

    before = snapshot(live_stack.world.root)
    monkeypatch.setattr(stack, "_stamp", lambda: "2099-01-01T00:00:00+00:00")
    found = live_stack.sync()
    assert found[stack.SYNCED_AT] == "2099-01-01T00:00:00+00:00"
    assert stack.record(live_stack.cfg) == found
    assert not [c for c in live_stack.calls if "fetch" in c or "submodule" in c]
    after = snapshot(live_stack.world.root)
    assert {p for p in after if after[p] != before.get(p)} <= {stack.REVISIONS}


def test_a_damaged_stack_is_not_nothing_new(live_stack):
    import shutil

    shutil.rmtree(live_stack.world.root / SITE)
    live_stack.sync()
    assert live_stack.model() == "fixed\n"


STEPS = {
    "the copy": ("_copy_stack", None),
    "odoo": (None, lambda a: "fetch" in a and "odoo" in a[1]),
    "a parent": (None, lambda a: "fetch" in a and a[1].endswith(stack.PARENTS[0])),
    "the submodules": (None, lambda a: "update" in a),
    "the revisions": ("read_revisions", None),
    "the check": (None, lambda a: "rev-parse" in a and ".stack.next" in a[1]),
    "the permissions": ("_readable", None),
    "the replacement": ("_replace", None),
}


@pytest.mark.parametrize("step", STEPS)
def test_a_sync_that_fails_at_any_step_leaves_the_stack_usable(
    live_stack, monkeypatch, step
):
    live_stack.advance()
    recorded = stack.record(live_stack.cfg)
    name, fail = STEPS[step]
    with monkeypatch.context() as patch:
        if name:

            def broken(*args):
                raise OSError("disk full")

            patch.setattr(stack, name, broken)
        else:
            live_stack.fail = fail
        with pytest.raises((StackError, OSError)):
            live_stack.sync()
    assert stack.record(live_stack.cfg) == recorded
    assert live_stack.model() == "fixed\n"
    for path, sha in stack.revisions(live_stack.cfg).items():
        tree = live_stack.world.root / path
        assert _git("rev-parse", "HEAD", cwd=tree) == sha
        assert _git("status", "--porcelain", cwd=tree) == ""
    assert leftovers(live_stack) == []
    live_stack.fail = lambda args: False
    live_stack.sync()
    assert live_stack.model() == "newer\n"


def test_a_failed_rename_puts_the_stack_back(live_stack, monkeypatch):
    live_stack.advance()
    real = Path.rename

    def rename(self, target):
        if self.name == ".stack.next":
            raise OSError("no")
        return real(self, target)

    monkeypatch.setattr(Path, "rename", rename)
    with pytest.raises(OSError, match="no"):
        live_stack.sync()
    assert live_stack.model() == "fixed\n"


def test_a_sync_killed_between_the_renames_is_repaired_by_the_next(live_stack):
    root = live_stack.world.root
    root.rename(root.with_name(".stack.old"))
    live_stack.fail = lambda args: "ls-remote" in args  # GitHub unreachable
    with pytest.raises(StackError):
        live_stack.sync()
    assert live_stack.model() == "fixed\n"


def test_a_reader_after_a_killed_sync_gets_the_stack_back(live_stack):
    """Gate 8.5, 2: killed between the renames, no sync since."""
    root = live_stack.world.root
    root.rename(root.with_name(".stack.old"))
    with stack.using(live_stack.cfg):
        assert live_stack.model() == "fixed\n"
        assert stack.revisions(live_stack.cfg)
        with pytest.raises(stack.StackInUse), stack._unused(live_stack.cfg):
            pass
    assert leftovers(live_stack) == []


def test_a_review_that_starts_during_a_sync_keeps_its_stack(live_stack):
    """The sync is refused at the replacement; the next one passes."""
    live_stack.advance()
    held = stack.using(live_stack.cfg)

    def start(args):
        if "update" in args:
            live_stack.during = lambda args: None
            held.__enter__()

    live_stack.during = start
    with pytest.raises(stack.StackInUse):
        live_stack.sync()
    assert live_stack.model() == "fixed\n"
    live_stack.calls.clear()
    with pytest.raises(stack.StackInUse):  # refused before any work
        live_stack.sync()
    assert live_stack.calls == []
    held.__exit__(None, None, None)
    live_stack.sync()
    assert live_stack.model() == "newer\n"


def test_a_second_sync_is_refused_and_leaves_the_first_one_alone(live_stack):
    live_stack.advance()
    refused = []

    def again(args):
        if "update" in args:
            live_stack.during = lambda args: None
            with pytest.raises(stack.StackInUse, match="another"):
                live_stack.sync()
            refused.append(True)

    live_stack.during = again
    live_stack.sync()
    assert refused and live_stack.model() == "newer\n"


def test_a_job_whose_cleanup_is_not_confirmed_keeps_the_stack(live_stack):
    from columba.controller.state import State

    state = State(live_stack.cfg.db_path)
    with state.db:
        state.db.execute(
            "INSERT INTO jobs (repo, pr, head_sha, base_sha, author, state, reason,"
            " estimate_usd, changed_lines, triage_json, enqueued_at) VALUES"
            " ('site', 1, 'a', 'b', 'p', 'running', 'cleanup unresolved', 1, 1,"
            " '{}', 't')"
        )
    with pytest.raises(stack.StackInUse, match="review is running"):
        live_stack.sync()
    with state.db:
        state.db.execute("UPDATE jobs SET state = 'done'")
    live_stack.sync()
    state.db.close()


def test_the_stack_s_age(live_stack):
    from datetime import UTC, datetime, timedelta

    cfg = live_stack.cfg
    assert stack.age_hours(cfg) < 0.1
    assert not stack.is_stale(cfg)
    later = datetime.now(UTC) + timedelta(hours=5)
    assert round(stack.age_hours(cfg, later)) == 5
    path = cfg.e2e.stack_dir / stack.REVISIONS
    data = json.loads(path.read_text())
    path.write_text(json.dumps(data | {stack.SYNCED_AT: "2026-12-03T10:00:00+00:00"}))
    assert stack.is_stale(cfg)
    del data[stack.SYNCED_AT]  # synced before story 8.5
    path.write_text(json.dumps(data))
    assert stack.age_hours(cfg) is None
    assert stack.is_stale(cfg)


# --- replay fidelity: a replay's dated stack ----------------------------------


def dated_world(tmp_path, cfg, **kwargs):
    from tests import stack_world

    world = stack_world.build(tmp_path / "world", **kwargs)
    synced = replace(cfg, e2e=replace(cfg.e2e, stack_dir=world.root))
    return world, synced


@pytest.fixture
def run_git(tmp_path):
    """Git as the controller runs it (`_run_git`, isolated)."""
    from columba.controller.launcher import _git_env

    (tmp_path / "state").mkdir(exist_ok=True)
    return stack._run_git(_git_env(tmp_path / "state"))


def test_a_dated_stack_holds_each_tree_as_it_was_at_the_date(cfg, tmp_path, run_git):
    from tests.stack_world import T2, snapshot

    world, synced = dated_world(tmp_path, cfg)
    before = snapshot(world.root)
    dest = tmp_path / "review" / "stack"
    found = stack.dated(synced, T2, dest, run_git)

    base = stack.PARENTS[0]
    # The PR's own repo: its commit pinned at T1, not the fix of T3.
    assert found[f"{base}/compassion-website"] == world.old
    assert (dest / base / "compassion-website/models.py").read_text() == "old\n"
    assert found[base] == world.p1
    # The branch's own line: a side commit dated T1 but merged at T3 was
    # not on it yet.
    assert found[stack.NORDIC] == world.nordic_t0 != world.side
    assert (dest / stack.NORDIC / "nordic.txt").read_text() == "nordic\n"
    assert (dest / base / "parent.txt").read_text() == "p1\n"
    # Trees older than the date are linked from the synced stack.
    for path in (f"{base}/web/web_x/__init__.py", "odoo/addons/base/x.py"):
        assert (dest / path).stat().st_ino == (world.root / path).stat().st_ino
    assert found[STACK_AS_OF_KEY] == T2.isoformat()
    # No git directory: nothing later than the date can be read back.
    assert not [p for p in dest.rglob(".git")]
    assert not (dest.parent / ".stack-git").exists()
    assert snapshot(world.root) == before  # the synced stack is only read
    # The dated stack reads as a stack: revisions without its date, and
    # the same addons path.
    dated_cfg = replace(synced, e2e=replace(synced.e2e, stack_dir=dest))
    assert stack.revisions(dated_cfg)[f"{base}/compassion-website"] == world.old
    assert STACK_AS_OF_KEY not in stack.revisions(dated_cfg)
    assert stack.addons_path(dated_cfg, "") == stack.addons_path(synced, "")


STACK_AS_OF_KEY = stack.STACK_AS_OF


def test_a_live_review_keeps_the_synced_stack_at_its_latest(cfg, tmp_path):
    world, synced = dated_world(tmp_path, cfg)
    base = stack.PARENTS[0]
    assert stack.revisions(synced)[f"{base}/compassion-website"] == world.fix
    site = world.root / base / "compassion-website/models.py"
    assert site.read_text() == "fixed\n"


def test_history_older_than_the_first_fetch_is_deepened(cfg, tmp_path, run_git):
    from datetime import timedelta

    from tests.stack_world import T2

    world, synced = dated_world(tmp_path, cfg, t1=T2 - timedelta(days=200))
    dest = tmp_path / "review" / "stack"
    found = stack.dated(synced, T2, dest, run_git)
    assert found[stack.PARENTS[0]] == world.p1
    site = dest / stack.PARENTS[0] / "compassion-website/models.py"
    assert site.read_text() == "old\n"


def test_a_date_after_the_sync_needs_no_fetch(cfg, tmp_path, run_git):
    import shutil

    from tests.stack_world import T3

    world, synced = dated_world(tmp_path, cfg)
    shutil.rmtree(world.remotes)  # nothing to fetch from
    found = stack.dated(synced, T3, tmp_path / "review" / "stack", run_git)
    assert found == {**stack.revisions(synced), **found}
    assert found[f"{stack.PARENTS[0]}/compassion-website"] == world.fix


def test_a_date_before_the_branch_began_is_refused(cfg, tmp_path, run_git):
    from tests.stack_world import T0

    _world, synced = dated_world(tmp_path, cfg)
    with pytest.raises(StackError, match="at or before"):
        stack.dated(synced, T0, tmp_path / "review" / "stack", run_git)
