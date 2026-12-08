"""Story 3.2: what resumes, the resume claim, the credential, the checkpoint.

The scheduler runs against the real SQLite state with fake money rules; the
review directories are real files. No Docker, no model call.
"""

from __future__ import annotations

import json
import threading
from contextlib import ExitStack, closing
from dataclasses import dataclass, replace
from decimal import Decimal
from importlib.resources import files

import pytest

from columba import config
from columba.controller import launcher
from columba.controller import resume as resumes
from columba.controller.jobs import JobState, load_job
from columba.controller.ledger import Ledger, TokenStore
from columba.controller.queue import ClaimTokens, Ending, Queue, Scheduler
from columba.controller.resume import Checkpoint
from columba.controller.state import State
from columba.controller.triage import triage
from tests.test_triage import HEAD

REVIEW_ID = "site-12-aaaaaaa-20261126T090000Z-0badcafe"
SESSION = "11111111-2222-3333-4444-555555555555"
FINDINGS = json.loads(
    files("columba.schemas").joinpath("findings-sample.json").read_text()
)
PLAN = json.loads(files("columba.schemas").joinpath("e2e-plan-sample.json").read_text())


@pytest.fixture
def state_dir(tmp_path):
    return tmp_path / "state"


@pytest.fixture
def cfg(cfg, state_dir):
    return replace(cfg, state_dir=state_dir, concurrency=1)


@pytest.fixture
def state(cfg):
    state = State(cfg.db_path)
    with closing(state.db):
        yield state


@dataclass(frozen=True)
class Position:
    room: Decimal = Decimal("190")
    grants: Decimal = Decimal(0)

    def reserve(self, amount):
        return replace(self, grants=self.grants + amount, room=self.room - amount)


class Money:
    """Fake month position and decide(); records what decide() saw."""

    def __init__(self, room="190"):
        self.room = Decimal(room)
        self.decided: list[tuple[int, Decimal]] = []

    def position(self, conn, cfg, now):
        assert conn.in_transaction
        return Position(room=self.room)

    def decide(self, job, position, cfg, *, approved):
        self.decided.append((job.id, position.room))
        return _Admit()


@dataclass(frozen=True)
class _Admit:
    kind: str = "ADMIT"
    reason: str | None = None
    budget_usd: Decimal = Decimal(2)


class Held:
    """A worker that holds its claim until released, then ends DONE."""

    def __init__(self):
        self.release = threading.Event()
        self.claims = []

    def __call__(self, claim, should_stop):
        self.claims.append(claim)
        assert self.release.wait(5)
        return Ending(JobState.DONE, "published")


@pytest.fixture
def schedulers(cfg):
    with ExitStack() as stack:

        def make(start=None, *, money=None, point=resumes.START_OVER, **kw):
            money = money or Money()
            held = start or Held()
            scheduler = Scheduler(
                cfg.db_path,
                kw.pop("cfg", cfg),
                approval=lambda job: True,
                month_position=money.position,
                decide=money.decide,
                start=held,
                checkpoint=point if callable(point) else (lambda job: point),
                **kw,
            )
            stack.callback(scheduler.close)
            if isinstance(held, Held):  # released first: close joins it
                stack.callback(held.release.set)
            return scheduler

        yield make


def paused(
    state,
    cfg,
    *,
    pr=12,
    budget=6.0,
    spent=1.0,
    latched=False,
    reason="interrupted after spending",
    review_id=REVIEW_ID,
    **fields,
):
    """A job paused after spending: its proxy token row (revoked, as
    recovery leaves it), a settled call of `spent`, its claim's fields."""
    job = Queue(state).enqueue(replace(HEAD, number=pr), triage([], cfg))
    tokens = TokenStore(state)
    tokens.issue(review_id, budget_usd=budget, ttl_seconds=60)
    book = Ledger(state)
    call = book.start_call(review_id, "/v1/messages")
    with state.db:
        state.db.execute(
            "UPDATE calls SET state = 'settled', cost_usd = ? WHERE id = ?",
            (spent, call),
        )
    if latched:
        tokens.mark_exhausted(review_id)
    tokens.revoke(review_id)
    values = {
        "state": "paused",
        "reason": reason,
        "review_id": review_id,
        "budget_usd": budget,
        "started_at": "2026-11-26T09:00:00+00:00",
        **fields,
    }
    assignments = ", ".join(f"{name} = ?" for name in values)
    with state.db:
        state.db.execute(
            f"UPDATE jobs SET {assignments} WHERE id = ?", (*values.values(), job.id)
        )
    return load_job(state, job.id)


def priced(cfg, model="claude-opus-5-5", **review):
    """The real price table, so one worst-case call costs what it would."""
    prices = config.load("config/columba.yaml").prices
    return replace(
        cfg, prices=prices, review=replace(cfg.review, model=model, **review)
    )


# --- D1: what resumes and what stays paused --------------------------------


def test_an_interrupted_review_resumes_and_a_latched_one_stays_paused(
    state, cfg, schedulers
):
    interrupted = paused(state, cfg, pr=1)
    latched = paused(
        state, cfg, pr=2, latched=True, reason="runaway guard (runaway)", review_id="r2"
    )
    money = Money()
    scheduler = schedulers(money=money, cfg=replace(cfg, concurrency=2))
    (claim,) = scheduler.tick().claimed
    assert claim.id == interrupted.id
    assert (claim.state, claim.review_id, claim.budget_usd) == (
        JobState.RUNNING,
        REVIEW_ID,
        6.0,
    )
    assert (claim.resumes, claim.resume_from) == (1, resumes.START)
    assert money.decided == []  # no second grant: decide() is not called
    still = load_job(state, latched.id)
    assert (still.state, still.reason) == (JobState.PAUSED, "runaway guard (runaway)")
    assert TokenStore(state).exhausted("r2")  # the latch is never cleared


# --- D2: the claim ------------------------------------------------------------


def test_a_resume_waits_for_a_free_slot(state, cfg, schedulers):
    queued = Queue(state).enqueue(replace(HEAD, number=1), triage([], cfg))
    job = paused(state, cfg, pr=2)
    scheduler = schedulers()
    (first,) = scheduler.tick().claimed
    assert first.id == queued.id  # earlier in the queue, takes the one slot
    assert scheduler.tick().claimed == []
    assert load_job(state, job.id).state == JobState.PAUSED


@pytest.mark.parametrize(
    ("room", "claimed"), [("5.009", False), ("5.01", True), ("5.02", True)]
)
def test_a_resume_needs_room_for_its_remainder_and_reserves_it(
    state, cfg, schedulers, room, claimed
):
    job = paused(state, cfg, pr=1, budget=6.0, spent=1.0)  # remainder 5
    queued = Queue(state).enqueue(replace(HEAD, number=2), triage([], cfg))
    money = Money(room)
    scheduler = schedulers(money=money, cfg=replace(cfg, concurrency=2))
    ids = [claim.id for claim in scheduler.tick().claimed]
    if claimed:
        assert ids == [job.id, queued.id]
        # the next admission in the same tick sees the room the resume took
        assert money.decided == [(queued.id, Decimal(room) - 5)]
    else:
        assert ids == [queued.id]
        assert load_job(state, job.id).state == JobState.PAUSED


def test_a_remainder_below_one_worst_case_call_stays_paused(state, cfg, schedulers):
    cfg = priced(cfg)
    assert resumes.one_call_usd(cfg) == Decimal("4.16")  # Opus 5.5
    job = paused(state, cfg, budget=6.0, spent=2.0)  # 4 left
    scheduler = schedulers(cfg=cfg)
    assert scheduler.tick().claimed == []
    held = load_job(state, job.id)
    assert (held.state, held.reason) == (JobState.PAUSED, resumes.BUDGET_USED)
    assert scheduler.tick().claimed == []
    assert load_job(state, job.id) == held  # no churn on later ticks


def test_a_review_resumes_at_most_max_resumes_times(state, cfg, schedulers):
    cfg = replace(cfg, review=replace(cfg.review, max_resumes=2))
    job = paused(state, cfg, resumes=2)
    assert schedulers(cfg=cfg).tick().claimed == []
    failed = load_job(state, job.id)
    assert (failed.state, failed.reason) == (JobState.FAILED, resumes.RESUME_LIMIT)


def test_a_paused_review_is_superseded_by_a_newer_head(state, cfg, schedulers):
    job = paused(state, cfg)
    Queue(state).enqueue(replace(HEAD, head_sha="c" * 40), triage([], cfg))
    gone = load_job(state, job.id)
    assert (gone.state, gone.superseded_by) == (JobState.SUPERSEDED, "c" * 40)
    claimed = schedulers().tick().claimed
    assert [claim.head_sha for claim in claimed] == ["c" * 40]


# --- D5.1: a frozen phase A, before the money and attempt checks ----------


def test_a_frozen_phase_a_publishes_with_no_budget_left_nor_resumes(
    state, cfg, schedulers
):
    cfg = replace(priced(cfg), review=replace(priced(cfg).review, max_resumes=1))
    job = paused(state, cfg, budget=6.0, spent=6.5, resumes=3)  # over its ceiling
    money = Money("0")
    scheduler = schedulers(
        cfg=cfg, money=money, point=Checkpoint(resumes.FROZEN, phase_b=True)
    )
    (claim,) = scheduler.tick().claimed
    assert (claim.id, claim.resume_from, claim.resumes) == (job.id, "publish", 4)


@pytest.mark.parametrize(
    ("e2e", "phase_b", "spent", "resumes_done", "mode"),
    [
        (True, True, 1.0, 0, "phase_b"),
        (True, True, 1.0, 2, "publish"),  # no attempt left: publish
        (True, True, 5.0, 0, "publish"),  # the remainder cannot pay a call
        (True, False, 1.0, 0, "publish"),  # the run had finished
        (False, True, 1.0, 0, "publish"),  # E2E is off now
    ],
)
def test_phase_b_runs_again_only_within_the_remainder(
    state, cfg, schedulers, e2e, phase_b, spent, resumes_done, mode
):
    cfg = priced(cfg)
    cfg = replace(cfg, e2e=replace(cfg.e2e, enabled=e2e))
    paused(state, cfg, budget=6.0, spent=spent, resumes=resumes_done)
    scheduler = schedulers(cfg=cfg, point=Checkpoint(resumes.FROZEN, phase_b=phase_b))
    (claim,) = scheduler.tick().claimed
    assert claim.resume_from == mode


# --- D3: one ledger account, a fresh credential -----------------------------


def test_a_resumed_claim_rotates_its_credential_and_keeps_its_latch_and_spend(
    state, cfg, schedulers
):
    job = paused(state, cfg)
    old_hash = state.db.execute("SELECT token_hash FROM proxy_tokens").fetchone()[0]
    with state.db:
        state.db.execute(
            "UPDATE jobs SET state = 'running', resume_from = 'session',"
            " resumes = 1 WHERE id = ?",
            (job.id,),
        )
    claim = load_job(state, job.id)
    token = ClaimTokens(state, claim, TokenStore(state)).issue(
        REVIEW_ID, budget_usd=99.0, ttl_seconds=600
    )
    info = TokenStore(state).lookup(token)
    assert info is not None and info.budget_usd == 6.0
    row = state.db.execute(
        "SELECT token_hash, budget_usd, exhausted_at FROM proxy_tokens"
    ).fetchone()
    assert row["token_hash"] != old_hash and row["budget_usd"] == 6.0
    assert state.db.execute("SELECT count(*) FROM calls").fetchone()[0] == 1
    assert resumes.remainder_usd(state.db, claim) == Decimal(5)


def test_the_checkpoint_is_recorded_only_while_the_claim_is_current(state, cfg):
    job = paused(state, cfg)
    with state.db:
        state.db.execute("UPDATE jobs SET state = 'running' WHERE id = ?", (job.id,))
    claim = load_job(state, job.id)
    queue = Queue(state)
    assert queue.record_checkpoint(claim, review_dir="/x/reviews/r")
    assert queue.record_checkpoint(claim, session_id=SESSION)
    assert not queue.record_checkpoint(claim, session_id="../not a session")
    recorded = load_job(state, job.id)
    assert (recorded.review_dir, recorded.session_id) == ("/x/reviews/r", SESSION)
    with state.db:
        state.db.execute("UPDATE jobs SET state = 'paused' WHERE id = ?", (job.id,))
    assert not queue.record_checkpoint(claim, session_id="other")


# --- restart safety -----------------------------------------------------------


class NoContainers:
    def find(self, review_id):
        return []

    def state(self, cid):
        return launcher.GONE


def test_two_restarts_in_a_row_never_start_two_attempts(
    state, cfg, schedulers, monkeypatch
):
    """Each controller start recovers the abandoned claim (PAUSED), and its
    tick claims it at most once; a restart without a tick claims nothing."""
    monkeypatch.setattr(launcher, "Docker", NoContainers)
    job = paused(state, cfg)

    def killed(claim, should_stop):
        # the controller dies: the claim stays running for recovery
        return launcher.RunResult(
            claim.review_id,
            "error",
            None,
            None,
            None,
            cfg.state_dir,
            ("container_state_unknown",),
        )

    seen = []
    for restart in range(3):
        scheduler = schedulers(killed)
        scheduler.recover()
        assert load_job(state, job.id).state == JobState.PAUSED
        assert load_job(state, job.id).resumes == restart
        scheduler.close()
        again = schedulers(killed)
        again.recover()  # a second restart before any tick
        assert load_job(state, job.id).resumes == restart
        claimed = again.tick().claimed
        seen.append([(c.id, c.resumes) for c in claimed])
        again.wait()
        running = state.db.execute(
            "SELECT count(*) FROM jobs WHERE state = 'running'"
        ).fetchone()[0]
        assert running <= 1
        again.close()
    assert seen == [[(job.id, 1)], [(job.id, 2)], []]
    assert load_job(state, job.id).state == JobState.FAILED  # max_resumes 2


# --- D4: the checkpoint ---------------------------------------------------------


def review_dir(cfg, job, *, e2e=False, base_sha=None, **frozen):
    """A review directory as a launch leaves it, with `frozen` files."""
    root = cfg.state_dir.resolve() / "reviews" / f"{job.review_id}-x"
    (root / "frozen").mkdir(parents=True)
    (root / "session" / "claude" / "projects" / "-review").mkdir(parents=True)
    recorded = {
        "review_id": job.review_id,
        "base_sha": base_sha or job.base_sha,
        "head_sha": job.head_sha,
        "phase": "A",
    }
    if e2e:
        recorded |= {"e2e": True, "dataset": "fixture"}
    (root / "job.json").write_text(json.dumps(recorded))
    for name, data in frozen.items():
        name = name.replace("_", "-").replace("-json", ".json")
        (root / "frozen" / name).write_text(json.dumps(data))
    return root


def with_dir(state, job, root, **fields):
    values = {"review_dir": str(root), **fields}
    assignments = ", ".join(f"{name} = ?" for name in values)
    with state.db:
        state.db.execute(
            f"UPDATE jobs SET {assignments} WHERE id = ?", (*values.values(), job.id)
        )
    return load_job(state, job.id)


def test_no_recorded_directory_starts_over(state, cfg, tmp_path):
    job = paused(state, cfg)
    assert resumes.checkpoint(job, cfg) == resumes.START_OVER
    outside = tmp_path / "elsewhere"
    outside.mkdir()
    (outside / "job.json").write_text("{}")
    job = with_dir(state, job, outside)
    assert resumes.checkpoint(job, cfg) == resumes.START_OVER


def test_frozen_findings_are_phase_a_done(state, cfg):
    job = paused(state, cfg)
    findings = {**FINDINGS, "head_sha": job.head_sha}
    plan = {**PLAN, "head_sha": job.head_sha}
    root = review_dir(cfg, job, e2e=True, findings_json=findings, e2e_plan_json=plan)
    job = with_dir(state, job, root, session_id=SESSION)
    assert resumes.checkpoint(job, cfg) == Checkpoint(resumes.FROZEN, phase_b=True)
    (root / "frozen" / "e2e.json").write_text("{}")  # the run had ended
    assert resumes.checkpoint(job, cfg) == Checkpoint(resumes.FROZEN, phase_b=False)


def test_an_invalid_freeze_with_a_session_on_disk_resumes_the_session(state, cfg):
    job = paused(state, cfg)
    root = review_dir(cfg, job, findings_json={"not": "findings"})
    job = with_dir(state, job, root, session_id=SESSION)
    assert resumes.checkpoint(job, cfg) == resumes.START_OVER  # no transcript
    transcript = root / "session" / "claude" / "projects" / "-review"
    (transcript / f"{SESSION}.jsonl").write_text("{}\n")
    assert resumes.checkpoint(job, cfg) == Checkpoint(resumes.SESSION)


def test_a_checkpoint_of_another_base_starts_over(state, cfg):
    """`_enqueue_existing` moved the job to a new base: the session, plan
    and merged checkout describe the old one."""
    job = paused(state, cfg)
    findings = {**FINDINGS, "head_sha": job.head_sha}
    root = review_dir(cfg, job, base_sha="e" * 40, findings_json=findings)
    (root / "session/claude/projects/-review" / f"{SESSION}.jsonl").write_text("")
    job = with_dir(state, job, root, session_id=SESSION)
    assert resumes.checkpoint(job, cfg) == resumes.START_OVER


def test_a_base_change_while_paused_keeps_the_review_and_starts_over(
    state, cfg, schedulers
):
    job = paused(state, cfg)
    findings = {**FINDINGS, "head_sha": job.head_sha}
    root = review_dir(cfg, job, findings_json=findings)
    job = with_dir(state, job, root)
    moved = Queue(state).enqueue(replace(HEAD, base_sha="e" * 40), triage([], cfg))
    assert (moved.state, moved.review_id, moved.base_sha) == (
        JobState.PAUSED,
        REVIEW_ID,
        "e" * 40,
    )
    assert resumes.checkpoint(moved, cfg) == resumes.START_OVER
    scheduler = schedulers(point=lambda job: resumes.checkpoint(job, cfg))
    (claim,) = scheduler.tick().claimed
    assert (claim.review_id, claim.resume_from) == (REVIEW_ID, resumes.START)


@pytest.mark.parametrize(
    "end",
    [
        lambda claim: Ending(JobState.QUEUED, "GitHub unreadable before launch"),
        "moved",
    ],
)
def test_a_resume_that_ends_before_launch_keeps_its_money(state, cfg, schedulers, end):
    """Never a second budget: an unlaunched resume pauses again with its
    review id and ceiling, where a first attempt would requeue."""
    job = paused(state, cfg)

    def start(claim, should_stop):
        if end == "moved":  # as prepare raises it: nothing was issued
            error = launcher.PRMoved("the PR head moved")
            error.before_issuance = True
            raise error
        return end(claim)

    scheduler = schedulers(start)
    assert scheduler.tick().claimed
    scheduler.wait()
    after = load_job(state, job.id)
    assert (after.state, after.review_id, after.budget_usd) == (
        JobState.PAUSED,
        REVIEW_ID,
        6.0,
    )
    assert after.reason.startswith("interrupted after spending")
    assert after.resumes == 0  # no container started: the attempt is given back


def test_repeated_outages_before_launch_never_use_up_the_resumes(
    state, cfg, schedulers
):
    """Gate r1 #6: three GitHub outages in a row with max_resumes 2."""
    job = paused(state, cfg)
    scheduler = schedulers(
        lambda claim, stop: Ending(JobState.QUEUED, "GitHub unreadable before launch")
    )
    for _ in range(3):
        assert scheduler.tick().claimed
        scheduler.wait()
    after = load_job(state, job.id)
    assert (after.state, after.resumes) == (JobState.PAUSED, 0)


def test_recovery_revokes_the_token_left_in_the_file_then_empties_it(
    state, cfg, schedulers, monkeypatch
):
    """Gate r1 #1: the controller died in phase A; the token in the file
    (the renewal revoked the ones before it) is revoked at GitHub."""
    monkeypatch.setattr(launcher, "Docker", NoContainers)
    job = paused(state, cfg)
    root = cfg.state_dir.resolve() / "reviews" / f"{REVIEW_ID}-x"
    (root / "github").mkdir(parents=True)
    (root / "github" / "token").write_text("ghs_left")
    with state.db:
        state.db.execute(
            "UPDATE jobs SET state = 'running', review_dir = ? WHERE id = ?",
            (str(root), job.id),
        )
    revoked = []

    def revoke(token):
        assert (root / "github" / "token").read_text() == token  # before emptying
        revoked.append(token)
        return True

    schedulers(revoke_github=revoke).recover()
    assert revoked == ["ghs_left"]
    assert (root / "github" / "token").read_text() == ""
    assert load_job(state, job.id).state == JobState.PAUSED


# --- story 7.5 D7: a live session's attempts --------------------------------


def live_dir(cfg, job, *, attempt=1, transcript=True, checkpoint=True, collected=False):
    """A live review directory as an interrupted attempt leaves it."""
    from columba import checkpoint as cp

    root = cfg.state_dir.resolve() / "reviews" / f"{job.review_id}-live"
    out = root / "attempts" / str(attempt) / "out"
    out.mkdir(parents=True)
    projects = root / "session" / "claude" / "projects" / "-review"
    projects.mkdir(parents=True)
    if transcript:
        (projects / f"{SESSION}.jsonl").write_text("{}\n")
    recorded = {
        "review_id": job.review_id,
        "base_sha": job.base_sha,
        "head_sha": job.head_sha,
        "attempt": attempt,
    }
    (root / "job.json").write_text(json.dumps(recorded))
    if checkpoint:
        notes = json.loads(
            files("columba.schemas").joinpath("notes-sample.json").read_text()
        )
        notes["head_sha"] = job.head_sha
        cp.write_generation(out, {"notes.json": notes}, attempt=attempt, required=[])
    if collected:
        (root / "collected").mkdir()
        (root / "collected" / "notes.json").write_text("{}")
    return root


def test_a_live_directory_is_a_live_checkpoint(state, cfg):
    job = paused(state, cfg)
    job = with_dir(state, job, live_dir(cfg, job), session_id=SESSION)
    assert resumes.checkpoint(job, cfg) == Checkpoint(
        resumes.LIVE, session=True, checkpoint=True
    )


def live_point(**kw):
    return Checkpoint(resumes.LIVE, **{"session": True, "checkpoint": True, **kw})


def test_a_live_session_resumes_when_one_call_and_the_reserve_are_left(
    state, cfg, schedulers
):
    cfg = priced(cfg)
    # one Opus call (4.16) and the final reserve (3 calls at the final bound)
    needed = resumes.one_call_usd(cfg) + Decimal("1.44")
    job = paused(state, cfg, budget=1.0 + float(needed), spent=1.0)
    assert resumes.live_resume_usd(state.db, cfg, job) == needed
    (claim,) = schedulers(cfg=cfg, point=live_point()).tick().claimed
    assert claim.resume_from == resumes.SESSION


@pytest.mark.parametrize(
    ("point", "spent", "resumes_done", "mode"),
    [
        (live_point(), 2.0, 0, resumes.PUBLISH),  # one call but not the reserve
        (live_point(), 1.0, 2, resumes.PUBLISH),  # no attempt left
        (live_point(session=False), 1.0, 0, resumes.PUBLISH),  # no transcript
        (live_point(collected=True), 1.0, 0, resumes.PUBLISH),  # the run ended
        (live_point(session=False, checkpoint=False), 1.0, 0, resumes.START),
    ],
)
def test_a_live_session_that_cannot_resume_publishes_its_checkpoint(
    state, cfg, schedulers, point, spent, resumes_done, mode
):
    cfg = priced(cfg)
    cfg = replace(cfg, review=replace(cfg.review, max_resumes=2))
    # 4.16 + 1.44 = 5.60 needed: 5.60 is left with spent 1.0 of 6.60
    paused(state, cfg, budget=6.60, spent=spent, resumes=resumes_done)
    (claim,) = schedulers(cfg=cfg, point=point).tick().claimed
    assert claim.resume_from == mode


def test_publish_only_recovery_of_a_live_review_says_interrupted(state, cfg):
    job = paused(state, cfg)
    root = live_dir(cfg, job)
    dirs = launcher.live_dirs(launcher.ReviewDirs(job.review_id, root, HEAD, cfg))
    assert dirs.live and dirs.attempt == 1
    frozen = launcher.collect_interrupted(dirs)
    stop = json.loads((frozen.dir / "stop.json").read_text())
    assert stop["stop"] == "interrupted" and stop["wrap_up"] is None
    assert json.loads((root / "collected" / "notes.json").read_text())["head_sha"] == (
        job.head_sha
    )


@pytest.mark.parametrize("mode", ["session", "publish"])
def test_a_resumed_session_starts_before_its_final_turn(state, cfg, mode):
    """Gate 7.5: the earlier attempt's final_due and final_open are cleared
    with the rotation, spend and latch kept; an ordinary call is then
    admitted against the budget minus the reserve."""
    from columba.controller import proxy

    cfg = priced(cfg)
    job = paused(state, cfg)
    tokens = TokenStore(state)
    tokens.mark_final_due(REVIEW_ID)
    tokens.open_final(REVIEW_ID)
    with state.db:
        state.db.execute(
            "UPDATE jobs SET state = 'running', resume_from = ?, resumes = 1"
            " WHERE id = ?",
            (mode, job.id),
        )
    claim = load_job(state, job.id)
    token = ClaimTokens(state, claim, tokens).issue(
        REVIEW_ID, budget_usd=6.0, ttl_seconds=600
    )
    if mode == "publish":  # no session runs: nothing to reset
        assert tokens.final_due(REVIEW_ID) and tokens.final_open(REVIEW_ID)
        return
    assert not tokens.final_due(REVIEW_ID) and not tokens.final_open(REVIEW_ID)
    assert resumes.remainder_usd(state.db, claim) == Decimal(5)
    hooks = proxy.BudgetHooks(Ledger(state), cfg.prices, tokens, cfg.review)
    body = {"model": "claude-opus-5-5", "max_tokens": 32_000, "messages": []}
    call = Ledger(state).start_call(REVIEW_ID, proxy.MESSAGES, model=body["model"])
    assert hooks.admit(call, tokens.lookup(token), proxy.MESSAGES, body, 1000) is None
    tokens.mark_exhausted(REVIEW_ID)
    tokens.rotate(REVIEW_ID, ttl_seconds=60, reset_final=True)
    assert tokens.exhausted(REVIEW_ID)  # the latch is never cleared
