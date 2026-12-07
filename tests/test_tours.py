"""Tours in phase B (story 2.4): Odoo 18 log excerpts mapped onto the
trusted inventory, and the run itself against a fake `odoo-bin` that
replays a log."""

import json
import sys
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from columba import phases
from columba.runner import e2e, tours

HEAD = "a" * 40
DB = "cr_0123456789abcdef"


def line(clock: str, logger: str, message: str, level: str = "INFO") -> str:
    return f"2026-11-25 {clock} 41 {level} {DB} {logger}: {message}"


CONTACT = "odoo.addons.my_compassion.tests.test_contact_us"
DONATION = "odoo.addons.my_compassion.tests.test_donation_flow"
SERVER = "odoo.service.server"

# Recorded shape of an Odoo 18 run (odoo/tests/result.py, suite.py,
# service/server.py), with the noise a tour run logs in between.
POST = line("10:00:00,000", SERVER, "Starting post tests")
PASS = [
    line("10:00:01,000", CONTACT, "Starting TestContactUs.test_contact_us ..."),
    line("10:00:05,000", "odoo.tests.common", "browser.js: tour succeeded"),
    line("10:00:05,500", "werkzeug", '127.0.0.1 - - "GET /web HTTP/1.1" 200 -'),
]
FAIL = [
    line("10:00:42,250", DONATION, "Starting TestDonationFlow.test_donate ..."),
    line("10:00:50,000", DONATION, "=" * 70),
    line("10:00:50,001", DONATION, "FAIL: TestDonationFlow.test_donate", "ERROR"),
    "Traceback (most recent call last):",
    '  File "/stack/x/my_compassion/tests/test_donation_flow.py", line 9',
    "AssertionError: Starting TestDonationFlow.test_other ...",
]
ERROR = [
    line("10:01:00,000", DONATION, "Starting TestDonationFlow.test_error ..."),
    line("10:01:03,000", DONATION, "ERROR: TestDonationFlow.test_error", "ERROR"),
    "Traceback (most recent call last):",
    "KeyError: 'x'",
]
SUBTEST = [
    line("10:01:04,000", DONATION, "Starting TestDonationFlow.test_sub ..."),
    line(
        "10:01:06,000",
        DONATION,
        "FAIL: Subtest TestDonationFlow.test_sub (amount=5)",
        "ERROR",
    ),
]
SKIP = [
    line("10:01:07,000", DONATION, "Starting TestDonationFlow.test_skip ..."),
    line(
        "10:01:07,001",
        DONATION,
        "skipped TestDonationFlow.test_skip : websocket-client module is not installed",
    ),
]
END = [
    line("10:01:10,000", SERVER, "6 post-tests in 70.00s, 9000 queries"),
    line("10:01:10,001", "odoo.tests.stats", "my_compassion: 6 tests 69.90s"),
]
SETUP_ERROR = line(
    "10:01:08,000",
    "odoo.tests.suite",
    "ERROR: setUpClass (odoo.addons.my_compassion.tests.test_new.TestNew)",
    "ERROR",
)


@dataclass
class Ctx:
    """What tours.settle and tours.Run need of PhaseB."""

    plan: dict
    expected: dict

    def __post_init__(self):
        self.recorded, self.events = [], []

    def record(self, case):
        self.recorded.append(case)

    def event(self, name, started, finished, outcome, case_id=None):
        self.events.append((name, case_id, outcome, started, finished))


def plan(*tours_):
    return {
        "schema_version": 1,
        "head_sha": HEAD,
        "tours": [{"id": i, "test": t, "why": "x"} for i, t in tours_],
        "browser": [],
        "not_tested": [],
    }


def inventory(tours_):
    return {
        "schema_version": 1,
        "head_sha": HEAD,
        "upgrade": [],
        "install": [],
        "tours": tours_,
    }


PLAN = plan(
    ("T1", "/my_compassion:TestContactUs"),
    ("T2", "/my_compassion:TestDonationFlow"),
    ("T3", "/my_compassion:TestNew"),
    ("T4", "/my_compassion:TestGone"),
)
EXPECTED = inventory(
    {
        "T1": {"test_contact_us": "expected"},
        "T2": {
            "test_donate": "expected",
            "test_error": "expected",
            "test_sub": "expected",
            "test_skip": "expected",
            "test_never": "expected",
            "test_old": "skipped_in_base",
        },
        "T3": {"test_a": "expected"},
        "T4": {},
    }
)


def settled(lines, *, ended=True, cut=False, expected=EXPECTED, plan_=PLAN):
    log = tours.LogState()
    log.feed("\n".join(lines) + "\n")
    ctx = Ctx(plan_, expected)
    result = {}
    for case in tours.planned(ctx):
        found = tours.settle(case, log, ended=ended, cut=cut)
        result[case.case_id] = found and (found["outcome"], found["duration_s"])
    return result


FULL = [POST, *PASS, *FAIL, *ERROR, *SUBTEST, *SKIP, SETUP_ERROR, *END]


def test_a_full_run_maps_every_expected_method():
    assert settled(FULL) == {
        "T1.test_contact_us": ("pass", 41.2),  # to the next test's start
        "T2.test_donate": ("fail", 17.8),
        "T2.test_error": ("fail", 4.0),  # an error is a fail
        "T2.test_sub": ("fail", 3.0),  # a failed subtest fails its method
        "T2.test_skip": ("skipped", 3.0),
        "T2.test_never": ("missing", None),  # Odoo never started it
        "T2.test_old": ("skipped", None),  # skipped_in_base: never run
        "T3.test_a": ("fail", None),  # its class's setUpClass failed
        "T4": ("missing", None),  # the class was not found
    }


def test_the_text_of_a_traceback_starts_no_test():
    log = tours.LogState()
    log.feed("\n".join([POST, *FAIL]) + "\n")
    assert list(log.methods) == [("my_compassion", "TestDonationFlow", "test_donate")]


def test_the_last_method_ends_with_the_post_tests_line():
    result = settled([POST, *PASS, *END])
    assert result["T1.test_contact_us"] == ("pass", 69.0)


def test_a_class_skipped_in_setup_class_is_skipped():
    skipped = line(
        "10:00:01,000",
        "odoo.tests.suite",
        "skipped setUpClass (odoo.addons.my_compassion.tests.test_x.TestContactUs)"
        " : no browser",
    )
    assert settled([POST, skipped, *END])["T1.test_contact_us"] == ("skipped", None)


def test_while_running_only_finished_methods_are_settled():
    result = settled([POST, *PASS, *FAIL[:1]], ended=False)
    assert result["T1.test_contact_us"] == ("pass", 41.2)
    assert result["T2.test_donate"] is None  # still running
    assert result["T2.test_never"] is None
    assert result["T2.test_old"] == ("skipped", None)
    assert result["T4"] == ("missing", None)


def test_a_timeout_cut_blocks_what_did_not_finish():
    result = settled([POST, *PASS, *FAIL[:2]], cut=True)
    assert result["T1.test_contact_us"] == ("pass", 41.2)
    assert result["T2.test_donate"] == ("blocked", None)  # cut while running
    assert result["T2.test_never"] == ("blocked", None)  # never reached
    assert result["T2.test_old"] == ("skipped", None)
    assert result["T4"] == ("missing", None)


def test_odoo_dying_in_a_test_blocks_it_and_the_rest():
    result = settled([POST, *PASS, *FAIL[:2]])
    assert result["T1.test_contact_us"] == ("pass", 41.2)  # finished: kept
    assert result["T2.test_donate"] == ("blocked", None)  # no failure seen
    assert result["T2.test_never"] == ("blocked", None)  # not missing


def test_a_failure_seen_before_odoo_died_is_kept():
    result = settled([POST, *PASS, *FAIL])
    assert result["T2.test_donate"] == ("fail", 7.8)
    assert result["T2.test_never"] == ("blocked", None)


def test_post_tests_without_their_end_line_block_what_is_unresolved():
    # For example an import error at discovery: Odoo stops after the start.
    error = line("10:00:00,500", "odoo.tests.loader", "Can not import", "ERROR")
    result = settled([POST, error])
    assert result["T1.test_contact_us"] == ("blocked", None)
    assert result["T2.test_old"] == ("skipped", None)
    assert result["T4"] == ("missing", None)


def test_a_tear_down_class_error_fails_the_class_last_method():
    teardown = line(
        "10:00:42,000",
        "odoo.tests.suite",
        "ERROR: tearDownClass (odoo.addons.my_compassion.tests.test_x.TestContactUs)",
        "ERROR",
    )
    result = settled([POST, *PASS, teardown, *FAIL, *END])
    assert result["T1.test_contact_us"] == ("fail", 41.2)
    assert result["T2.test_donate"] == ("fail", 27.8)


def test_odoo_dying_before_the_post_tests_blocks_everything():
    crash = line("10:00:00,000", "odoo.modules.loading", "boom", "CRITICAL")
    result = settled([crash])
    assert result["T1.test_contact_us"] == ("blocked", None)
    assert result["T2.test_old"] == ("skipped", None)


def test_odoo_exiting_0_without_a_planned_method_reports_it_missing():
    result = settled([POST, *END])
    assert result["T1.test_contact_us"] == ("missing", None)


def test_a_method_selector_runs_only_that_method():
    plan_ = plan(("T1", "/website:TestUi.test_04_website_navbar_menu"))
    expected = inventory({"T1": {"test_04_website_navbar_menu": "expected"}})
    cases = tours.planned(Ctx(plan_, expected))
    assert tours.selectors(cases) == ["/website:TestUi.test_04_website_navbar_menu"]


def test_selectors_are_one_per_expected_method_once():
    plan_ = plan(
        ("T1", "/my_compassion:TestDonationFlow"),
        ("T2", "/my_compassion:TestDonationFlow.test_donate"),
        ("T3", "/my_compassion:TestGone"),
    )
    expected = inventory(
        {
            "T1": {"test_donate": "expected", "test_old": "skipped_in_base"},
            "T2": {"test_donate": "expected"},
            "T3": {},
        }
    )
    cases = tours.planned(Ctx(plan_, expected))
    assert tours.selectors(cases) == ["/my_compassion:TestDonationFlow.test_donate"]


def test_lines_cut_in_the_middle_are_read_whole():
    log = tours.LogState()
    text = "\n".join([POST, *PASS]) + "\n"
    for i in range(0, len(text), 7):
        log.feed(text[i : i + 7])
    assert ("my_compassion", "TestContactUs", "test_contact_us") in log.methods


# --- the run, against a fake odoo-bin ----------------------------------------

FAKE_ODOO = r"""
import json, os, sys, time
with open(os.environ["FAKE_CALLS"], "a") as f:
    env = {k: os.environ.get(k) for k in ("QUEUE_JOB__NO_DELAY", "GH_TOKEN")}
    f.write(json.dumps({"args": sys.argv[1:], "env": env}) + "\n")
for raw in open(os.environ["FAKE_LOG"]).read().splitlines():
    if raw.startswith("SLEEP "):
        time.sleep(float(raw.split()[1]))
        continue
    print(raw, flush=True)
sys.exit(int(os.environ.get("FAKE_EXIT", "0")))
"""


@pytest.fixture
def phase_b(tmp_path, monkeypatch):
    review = tmp_path / "review"
    for sub in ("out", "evidence", "handover"):
        (review / sub).mkdir(parents=True)
    script = tmp_path / "odoo-bin"
    script.write_text(FAKE_ODOO)
    calls = tmp_path / "calls.jsonl"
    log = tmp_path / "replay.log"
    monkeypatch.setenv("FAKE_CALLS", str(calls))
    monkeypatch.setenv("FAKE_LOG", str(log))
    monkeypatch.setenv("GH_TOKEN", "gh-secret")
    monkeypatch.setattr(e2e, "STOP_GRACE_SECONDS", 2)

    class Paths:
        out = review / "out"

    Paths.review = review

    def make(lines, plan_=PLAN, expected=EXPECTED, deadline=None):
        log.write_text("\n".join(lines) + "\n")
        return e2e.PhaseB(
            job=None,
            paths=Paths(),
            plan=plan_,
            expected=expected,
            odoo_conf=review / "handover" / "odoo.conf",
            db_name=DB,
            http_port=8069,
            deadline=deadline or datetime.now(UTC) + timedelta(hours=1),
            python=sys.executable,
            odoo_bin=str(script),
        )

    make.calls = lambda: [json.loads(x) for x in calls.read_text().splitlines()]
    make.review = review
    return make


def events(review: Path):
    raw = (review / "out" / "phases.jsonl").read_bytes()
    found, problems = phases.read_events(raw)
    assert problems == []
    return found


def test_run_starts_one_odoo_with_the_planned_methods(phase_b):
    ctx = phase_b(FULL)
    recorded = []
    ctx.record = recorded.append
    cases = tours.run(ctx, poll=0.05)
    assert {c["id"]: c["outcome"] for c in cases} == {
        "T1.test_contact_us": "pass",
        "T2.test_donate": "fail",
        "T2.test_error": "fail",
        "T2.test_sub": "fail",
        "T2.test_skip": "skipped",
        "T2.test_never": "missing",
        "T2.test_old": "skipped",
        "T3.test_a": "fail",
        "T4": "missing",
    }
    assert sorted(recorded, key=str) == sorted(cases, key=str)
    assert all(c["failed_step"] is None and c["issue"] is None for c in cases)
    (call,) = phase_b.calls()
    review = phase_b.review
    assert call["args"] == [
        "-c",
        str(review / "handover" / "odoo.conf"),
        "-d",
        DB,
        "--test-enable",
        "--test-tags",
        "/my_compassion:TestContactUs.test_contact_us,"
        "/my_compassion:TestDonationFlow.test_donate,"
        "/my_compassion:TestDonationFlow.test_error,"
        "/my_compassion:TestDonationFlow.test_sub,"
        "/my_compassion:TestDonationFlow.test_skip,"
        "/my_compassion:TestDonationFlow.test_never,"
        "/my_compassion:TestNew.test_a",
        "--stop-after-init",
        "--http-port",
        "8069",
        "--screenshots",
        str(review / "evidence" / "tours"),
    ]
    assert call["env"] == {"QUEUE_JOB__NO_DELAY": "1", "GH_TOKEN": None}
    assert (review / "evidence" / "tours.log").read_text().startswith(POST)
    found = events(review)
    assert [(e.phase, e.case_id, e.outcome) for e in found] == [
        ("tour", "T1.test_contact_us", "pass"),
        ("tour", "T2.test_donate", "fail"),
        ("tour", "T2.test_error", "fail"),
        ("tour", "T2.test_sub", "fail"),
        ("tour", "T2.test_skip", "skipped"),
        ("tours", None, "ok"),
    ]
    first = found[0]
    seconds = (
        datetime.fromisoformat(first.finished_at)
        - datetime.fromisoformat(first.started_at)
    ).total_seconds()
    assert seconds == pytest.approx(41.25)


def test_each_method_is_recorded_as_the_next_one_starts(phase_b):
    ctx = phase_b([POST, *PASS, "SLEEP 30", *END])
    seen = []

    def record(case):
        seen.append(case["id"])

    ctx.record = record
    cases = tours.run(ctx, poll=0.05, timeout=1.5)
    # T1 is not settled before the timeout: only its end would tell.
    assert {c["id"]: c["outcome"] for c in cases}["T1.test_contact_us"] == "blocked"
    ctx = phase_b([POST, *PASS, *FAIL[:1], "SLEEP 30"])
    seen.clear()
    ctx.record = record
    cases = tours.run(ctx, poll=0.05, timeout=1.5)
    outcome = {c["id"]: c["outcome"] for c in cases}
    assert outcome["T1.test_contact_us"] == "pass"  # settled before the cut
    assert outcome["T2.test_donate"] == "blocked"
    assert outcome["T2.test_never"] == "blocked"
    assert outcome["T4"] == "missing"
    assert seen.index("T1.test_contact_us") < seen.index("T2.test_donate")
    assert [e.outcome for e in events(phase_b.review) if e.phase == "tours"] == [
        "timeout",
        "timeout",
    ]


def test_no_method_to_run_starts_no_odoo(phase_b):
    expected = inventory({"T1": {"test_x": "skipped_in_base"}, "T4": {}})
    ctx = phase_b([], expected=expected)
    cases = tours.run(ctx)
    assert {c["id"]: c["outcome"] for c in cases} == {
        "T1.test_x": "skipped",
        "T4": "missing",
    }
    assert not (phase_b.review / "evidence" / "tours.log").exists()
    assert [(e.phase, e.outcome) for e in events(phase_b.review)] == [
        ("tours", "skipped")
    ]


def test_no_time_left_blocks_without_running(phase_b):
    deadline = datetime.now(UTC) + timedelta(seconds=e2e.CASES_MARGIN_SECONDS - 5)
    ctx = phase_b(FULL, deadline=deadline)
    cases = tours.run(ctx)
    assert {c["id"]: c["outcome"] for c in cases}["T1.test_contact_us"] == "blocked"
    assert not (phase_b.review / "evidence" / "tours.log").exists()


def test_an_odoo_that_never_reaches_the_post_tests_fails_the_step(phase_b, monkeypatch):
    monkeypatch.setenv("FAKE_EXIT", "1")
    crash = line("10:00:00,000", "odoo.modules.loading", "boom", "CRITICAL")
    cases = tours.run(phase_b([crash]), poll=0.05)
    assert {c["outcome"] for c in cases if c["id"] not in ("T4", "T2.test_old")} == {
        "blocked"
    }
    assert [e.outcome for e in events(phase_b.review)] == ["failed"]


def test_a_run_ending_without_the_post_tests_line_fails_the_step(phase_b):
    cases = tours.run(phase_b([POST, *PASS, *FAIL[:1]]), poll=0.05)
    outcome = {c["id"]: c["outcome"] for c in cases}
    assert outcome["T1.test_contact_us"] == "pass"
    assert outcome["T2.test_donate"] == "blocked"
    assert outcome["T2.test_never"] == "blocked"
    found = [(e.phase, e.outcome) for e in events(phase_b.review)]
    assert found[-1] == ("tours", "failed")


def test_phase_b_writes_the_tour_results_to_cases_json(phase_b, monkeypatch):
    ctx = phase_b([POST, *PASS, *END], expected={**EXPECTED, "upgrade": []})
    ctx.job = type("Job", (), {"head_sha": HEAD, "dataset": "fixture"})()
    monkeypatch.setattr(e2e, "start_server", lambda ctx, results: None)
    data = e2e.run(ctx, browser_run=lambda c: [])
    outcome = {c["id"]: (c["outcome"], c["duration_s"]) for c in data["cases"]}
    assert outcome["T1.test_contact_us"] == ("pass", 69.0)
    assert outcome["T2.test_donate"] == ("missing", None)
    assert outcome["T2.test_old"] == ("skipped", None)
    assert outcome["T4"] == ("missing", None)
    assert data == json.loads((phase_b.review / "out" / "cases.json").read_text())


def test_a_recorded_odoo_18_run_of_a_core_tour():
    """Lines of evidence/tours.log from the story's e2e run (2026-11-25)."""
    db = "t24_cr_8ec4539d4ccdf662"
    recorded = [
        f"2026-11-25 11:24:05,220 34 INFO {db} odoo.service.server:"
        " Starting post tests ",
        f"2026-11-25 11:24:41,196 34 INFO {db} odoo.addons.website.tests.test_ui:"
        " Starting TestUi.test_04_website_navbar_menu ... ",
        f"2026-11-25 11:25:22,688 34 INFO {db} odoo.service.server:"
        " 1 post-tests in 77.47s, 817 queries ",
    ]
    plan_ = plan(("T1", "/website:TestUi.test_04_website_navbar_menu"))
    expected = inventory({"T1": {"test_04_website_navbar_menu": "expected"}})
    assert settled(recorded, expected=expected, plan_=plan_) == {
        "T1.test_04_website_navbar_menu": ("pass", 41.5)
    }


# --- story 7.4b: errors, class setup, phases, end of run ------------------------

FIXTURE = Path(__file__).parent / "fixtures" / "odoo18-test-run.log"


def fixture_log(text: str | None = None) -> tours.LogState:
    log = tours.LogState()
    log.feed(FIXTURE.read_text() if text is None else text)
    log.close()
    return log


def test_an_odoo_18_run_tells_at_install_from_post_install():
    log = fixture_log()
    phase = {key[2]: m.phase for key, m in log.methods.items()}
    assert phase == {
        "test_defaults": "at_install",
        "test_amount": "at_install",
        "test_partner": "at_install",
        "test_checkout": "post_install",
        "test_lookup": "post_install",
        "test_split": "post_install",
        "test_browser": "post_install",
        "test_ok": "post_install",
    }
    # The last at-install method ends where the post tests start.
    partner = log.methods[("demo_alpha", "TestInstall", "test_partner")]
    assert (partner.end - partner.start).total_seconds() == pytest.approx(2.3)
    assert log.post_started and log.post_ended


def test_an_error_is_told_apart_from_a_failure():
    log = fixture_log()
    amount = log.methods[("demo_alpha", "TestInstall", "test_amount")]
    lookup = log.methods[("demo_alpha", "TestFlow", "test_lookup")]
    split = log.methods[("demo_alpha", "TestFlow", "test_split")]
    assert (amount.outcome, amount.problem.flavour) == ("fail", "FAIL")
    assert (amount.problem.exception, amount.problem.message) == (
        "AssertionError",
        "40 != 50",
    )
    # Phase B still sees a fail; the chained exception is the one kept.
    assert (lookup.outcome, lookup.problem.flavour) == ("fail", "ERROR")
    assert lookup.problem.exception == "odoo.exceptions.UserError"
    assert lookup.problem.message.startswith("Fund demo_alpha.fund_1234 is missing")
    assert split.problem.flavour == "FAIL"  # a subtest
    browser = log.methods[("demo_alpha", "TestFlow", "test_browser")]
    assert (browser.outcome, browser.problem) == ("skipped", None)


def test_a_class_setup_error_is_recorded_with_its_exception():
    log = fixture_log()
    error = log.class_errors[("demo_beta", "TestBroken")]
    assert (error.phase, error.problem.flavour) == ("post_install", "ERROR")
    assert error.problem.exception == "ValueError"
    assert log.class_outcome[("demo_beta", "TestBroken")] == "fail"  # phase B


def test_a_class_skipped_in_setup_is_no_class_error():
    skipped = line(
        "10:00:01,000",
        "odoo.tests.suite",
        "skipped setUpClass (odoo.addons.my_compassion.tests.test_x.TestContactUs)"
        " : no browser",
    )
    log = fixture_log("\n".join([POST, skipped, *END]) + "\n")
    assert log.class_errors == {}


def test_a_tear_down_class_error_makes_the_last_method_an_error():
    teardown = line(
        "10:00:42,000",
        "odoo.tests.suite",
        "ERROR: tearDownClass (odoo.addons.my_compassion.tests.test_x.TestContactUs)",
        "ERROR",
    )
    log = fixture_log("\n".join([POST, *PASS, teardown, "KeyError: 'x'", *END]) + "\n")
    method = log.methods[("my_compassion", "TestContactUs", "test_contact_us")]
    assert (method.outcome, method.problem.flavour) == ("fail", "ERROR")


def test_a_run_cut_before_its_end_line_has_not_ended():
    text = FIXTURE.read_text()
    log = fixture_log(text[: text.index("Starting TestFlow.test_split")])
    assert log.post_started and not log.post_ended


def test_the_traceback_text_is_cut_anywhere_and_read_whole():
    text = FIXTURE.read_text()
    log = tours.LogState()
    for i in range(0, len(text), 5):
        log.feed(text[i : i + 5])
    log.close()
    whole = fixture_log()
    assert {k: (m.outcome, m.problem) for k, m in log.methods.items()} == {
        k: (m.outcome, m.problem) for k, m in whole.methods.items()
    }
