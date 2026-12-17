"""E7 contracts: the live session's shared names (columba.session), the
new phases and the cross-site contexts (docs/stories/README.md, "E7")."""

import pytest

from columba import contexts, phases, session
from columba.controller.render import E2E_REASONS


def test_stop_reasons_and_their_controller_texts():
    assert session.STOP_REASONS == (
        "time_limit",
        "budget",
        "funds",
        "runaway",
        "interrupted",
        "session_failed",
        "stopped",
    )
    assert (
        session.stop_text("time_limit", 120)
        == "The review reached its 120-minute limit."
    )
    assert session.stop_text("time_limit", 60).startswith("The review reached its 60")
    # `stopped` is the controller's own stop; no operator stop exists
    assert "operator" not in session.stop_text("stopped", 60)
    for reason in session.STOP_REASONS:
        text = session.stop_text(reason, 120)
        assert text.endswith(".") and "{" not in text


def test_new_e2e_reasons_do_not_clash_with_todays():
    assert set(session.E2E_REASONS) == {
        "env_failed",
        "stack_failed",
        "required_check_missing",
        "required_check_unresolved",
        "required_check_environment",
    }
    # story 7.6 adds them to render's, with the session's texts
    for key, text in session.E2E_REASON_TEXTS.items():
        assert str(E2E_REASONS[key]) == text


def test_conf_names_per_database_and_profile():
    assert session.conf_name("anon", "pr") == "odoo-anon-pr.conf"
    assert session.conf_name("scratch", "companions-only") == (
        "odoo-scratch-companions-only.conf"
    )
    with pytest.raises(ValueError):
        session.conf_name("demo", "pr")


def test_database_names_and_prefixes():
    assert session.DATABASES == ("anon", "scratch")
    assert session.DB_PREFIXES == {"anon": "cr_", "scratch": "cs_"}


@pytest.mark.parametrize(
    "ref, ok",
    [
        ("T1", True),
        ("a1:T12", True),
        ("T3/TestPay", True),
        ("a2:T3/TestPay.test_blik", True),
        ("T3/TestPay.test_blik.extra", False),
        ("E1", False),
        ("a:T1", False),
    ],
)
def test_test_refs(ref, ok):
    assert bool(session.TEST_REF.fullmatch(ref)) is ok


def test_live_phases_and_case_ids_are_the_only_ones():
    for phase in session_phases():
        phases.check(phases.Event(phase, phases.now()))
    assert session_phases() == phases.PHASES  # story 7.8
    for case_id in ("T12", "anon", "scratch"):
        phases.check(phases.Event("test", phases.now(), case_id=case_id))
    for case_id in ("demo", "T1.test_x@both_ch", "B1", "E3"):
        with pytest.raises(phases.PhaseError):
            phases.check(phases.Event("test", phases.now(), case_id=case_id))


def session_phases():
    return phases.LIVE_CONTROLLER_PHASES + phases.LIVE_CONTAINER_PHASES


def test_live_phase_lists_match_the_plan():
    assert phases.LIVE_CONTAINER_PHASES == (
        "reading",
        "catch_up",
        "upgrade",
        "install",
        "fixtures",
        "rehearsal",
        "order",
        "test",
        "final_turn",
        "wait_tasks",
    )
    assert "environment" in phases.LIVE_CONTROLLER_PHASES
    assert not {"handover", "clone"} & set(phases.LIVE_CONTROLLER_PHASES)


def test_cross_site_contexts_have_labels_and_leave_the_old_ones_alone():
    assert contexts.CONTEXTS == ("ch_only", "pl_only", "both_ch", "both_pl")
    assert contexts.LIVE_CONTEXTS[-2:] == (
        "ch_donor_on_pl_site",
        "pl_donor_on_ch_site",
    )
    assert set(contexts.LABELS) == set(contexts.LIVE_CONTEXTS)


def test_progress_labels_are_fixed_controller_text():
    assert len(set(session.PROGRESS_LABELS)) == len(session.PROGRESS_LABELS) == 12
    assert "preparing the databases" in session.PROGRESS_LABELS
    assert all(label == label.lower() for label in session.PROGRESS_LABELS)


def test_count_tokens_fields_are_input_fields_of_the_installed_sdk():
    from anthropic.types import MessageCountTokensParams

    accepted = set(MessageCountTokensParams.__annotations__)
    assert set(session.COUNT_TOKENS_FIELDS) <= accepted
    assert {"max_tokens", "stream"}.isdisjoint(session.COUNT_TOKENS_FIELDS)


def test_the_final_open_ack_and_generations_are_named():
    assert session.FINAL_OPEN == "final-open"
    assert session.FINAL_OPEN_WAIT_SECONDS > 0
    assert session.GENERATION.fullmatch(session.generation_name(12))
    assert session.generation_name(12) == "gen-000012"


def test_the_e2e_tester_is_registered():
    from columba.controller import launcher

    assert "e2e-tester.md" in launcher.AGENT_FILES
    assert (launcher.AGENTS_DIR / "e2e-tester.md").is_file()


def test_a_dead_tours_failure_keeps_its_exact_name():
    """Gate 8.6, finding 2: `checkout_v1` is not `checkout_v2`."""
    falsy = (
        "False is not true : The ready \"odoo.isTourReady('checkout_v1')\""
        " code was always falsy"
    )
    timeout = (
        "Runtime.evaluate({'expression': \"try { odoo.isTourReady('checkout_v1')"
        " } catch {}\", 'awaitPromise': True, 'timeout': 900})"
    )
    for exception, message in (("AssertionError", falsy), ("TimeoutError", timeout)):
        failure = session.failure_id(exception, message)
        assert session.dead_tour(failure) == "checkout_v1"
    assert failure.endswith("'timeout': <n>})")  # the rest is normalized
    other = session.failure_id("AssertionError", f"page 2: {falsy}")
    assert "checkout_v<n>" in other and session.dead_tour(other) is None


def test_failure_ids_normalize_numbers_ids_and_addresses():
    a = session.failure_id(
        "AssertionError", "1250.5 != 1300 for res.partner(42,) at 0x7f3a\nmore"
    )
    b = session.failure_id(
        "AssertionError", "17 != 99 for res.partner(7,) at 0x1b2c\nother"
    )
    assert a == b == "AssertionError: <n> != <n> for res.partner(<n>,) at <addr>"
    assert session.failure_id("AssertionError", "False is not true") != a
    assert session.failure_id("ValueError", "17 != 99") != session.failure_id(
        "AssertionError", "17 != 99"
    )
    uuid = "123e4567-e89b-12d3-a456-426614174000"
    assert session.failure_id("KeyError", uuid) == "KeyError: <uuid>"
    assert len(session.failure_id("E", "x" * 1000)) == session.FAILURE_MAX
