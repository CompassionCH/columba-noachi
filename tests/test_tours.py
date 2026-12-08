"""Odoo's test log (story 2.4, 7.4b): Odoo 18 log excerpts read by
`tours.LogState`."""

from pathlib import Path

import pytest

from columba.runner import tours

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


def test_the_text_of_a_traceback_starts_no_test():
    log = tours.LogState()
    log.feed("\n".join([POST, *FAIL]) + "\n")
    assert list(log.methods) == [("my_compassion", "TestDonationFlow", "test_donate")]


def test_lines_cut_in_the_middle_are_read_whole():
    log = tours.LogState()
    text = "\n".join([POST, *PASS]) + "\n"
    for i in range(0, len(text), 7):
        log.feed(text[i : i + 7])
    assert ("my_compassion", "TestContactUs", "test_contact_us") in log.methods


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
