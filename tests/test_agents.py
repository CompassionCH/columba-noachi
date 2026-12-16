"""The review agents' instructions (story 7.7, ADR 0011).

The texts are the maintainer's to judge; these tests pin what the rest of
Columba relies on them to say: the command names, the files and their
schema versions, the triage keys, the labels, the contexts and the data
rule.
"""

import re

import pytest

from columba import contexts, runner, session
from columba.controller import launcher
from columba.runner import odoo_env
from tests.conftest import orchestrator_instructions

AGENTS = launcher.AGENTS_DIR
DATA_RULE = "Never copy a value read from a database"


def text(name: str) -> str:
    return " ".join(runner.load_agent(AGENTS / f"{name}.md")[1].split())


@pytest.fixture(scope="module")
def orchestrator():
    """The main prompt and its reference files, whitespace collapsed."""
    return " ".join(orchestrator_instructions().split())


def test_every_reference_file_ships_and_is_pointed_to():
    """The orchestrator reads its reference files on demand: each one the
    launcher checks exists, and the main prompt names it by its path in the
    container, where the agents directory is mounted."""
    main = (AGENTS / "orchestrator.md").read_text()
    for name in launcher.REFERENCE_FILES:
        assert (AGENTS / name).is_file(), name
        assert f"`/columba/agents/{name}`" in main, name
    shipped = {p.relative_to(AGENTS).as_posix() for p in AGENTS.glob("reference/*")}
    assert shipped == set(launcher.REFERENCE_FILES)


def test_the_orchestrator_names_every_odoo_env_command(orchestrator):
    for command in odoo_env.COMMANDS:
        assert f"`odoo-env {command}" in orchestrator, command


def test_the_orchestrator_names_the_exit_codes_it_must_handle(orchestrator):
    assert "3 busy" in orchestrator and "5 not ready" in orchestrator
    assert "8 gated" in orchestrator


def test_the_orchestrator_names_the_three_files_and_their_versions(orchestrator):
    for name, version in (("notes", 1), ("findings", 6), ("e2e", 1)):
        assert f"`{name}.json` (`{name}.schema.json`, `schema_version` {version})" in (
            orchestrator
        )
        assert f"/review/out/{name}.json" in orchestrator or f"`{name}.json`" in (
            orchestrator
        )
    assert "/opt/columba/lib/python3.12/site-packages/columba/schemas/" in orchestrator


def test_the_orchestrator_names_the_triage_keys(orchestrator):
    for key in ("dependents", "tests_changed", "tour_edits", "instances", "mc_hints"):
        assert f"`triage.{key}`" in orchestrator, key


def test_the_orchestrator_names_every_context(orchestrator):
    assert len(contexts.LIVE_CONTEXTS) == 6
    for context in contexts.LIVE_CONTEXTS:
        assert f"`{context}`" in orchestrator, context


def test_the_orchestrator_names_every_case_kind_and_check_kind(orchestrator):
    for kind in (*session.CASE_KINDS, *session.REQUIRED_CHECK_KINDS):
        assert f"`{kind}`" in orchestrator, kind


def test_the_orchestrator_keeps_spike_7_0s_lesson(orchestrator):
    assert "Never call a migration correct from it alone" in orchestrator
    assert "which state you proved" in orchestrator
    assert "no `DEFAULT`" in orchestrator


@pytest.mark.parametrize(
    "name", ["orchestrator", "code-reviewer", "second-opinion", "e2e-tester"]
)
def test_every_agent_keeps_the_data_rule(name):
    assert DATA_RULE.lower() in text(name).lower()


@pytest.mark.parametrize(
    "name", ["orchestrator", "code-reviewer", "second-opinion", "e2e-tester"]
)
def test_every_agent_gives_counts_from_a_database_as_magnitudes(name):
    # Maintainer's decision 2026-12-08: exact counts or amounts measured on
    # the anonymized copy never reach the review; code and fixtures stay exact.
    body = text(name)
    assert "order of magnitude" in body
    assert '"hundreds"' in body and "never exact" in body


def test_the_orchestrator_sizes_findings_as_a_magnitude(orchestrator):
    assert "give the count in the finding" not in orchestrator
    assert "the count's order of magnitude in the finding" in orchestrator


def test_only_attributed_failures_support_findings(orchestrator):
    assert (
        "Make a test or case failure a finding or use it to verify one only when "
        "you trace the failure to a line of the diff or a deploy order of the pull "
        "request."
    ) in orchestrator
    assert (
        "For an unattributed failure, record the failed step, any intermittency "
        "and the base result if available, and say attribution is unresolved."
    ) in orchestrator
    assert "Run one base comparison per failure" in orchestrator
    assert (
        "A required check with an unattributed failure stays unresolved."
    ) in orchestrator


@pytest.mark.parametrize("name", ["orchestrator", "code-reviewer", "second-opinion"])
def test_reading_agents_read_rules_from_the_base(name):
    assert "never from `/review/head/`" in text(name)


@pytest.mark.parametrize("name", ["orchestrator", "code-reviewer", "second-opinion"])
def test_reading_agents_judge_the_integrated_code(name):
    """Story 8.1 D5, D8 (gate finding 3)."""
    body = text(name)
    assert re.search(r"(finding must hold|only when it holds) in `/review/pr/`", body)
    assert re.search(
        r"drop it when the branch already fixed it"
        r"|when the branch already fixed it, it is refuted",
        body,
    )
    assert re.search(r"there is no `/review/pr/`|`/review/pr/` does not exist", body)
    assert re.search(
        r"[Rr]ead (the head and the base|`/review/head/` and `/review/base/`)"
        r" separately",
        body,
    )
    assert "uncertain" in body


def test_the_tester_holds_serves_and_releases_with_its_own_holder():
    meta, _ = runner.load_agent(AGENTS / "e2e-tester.md")
    assert meta["name"] == "e2e-tester" and meta["model"] == "opus"
    tester = text("e2e-tester")
    for command in ("hold", "serve", "release"):
        assert re.search(rf"`odoo-env {command} [^`]*--holder <your id>`", tester), (
            command
        )
    for context in contexts.LIVE_CONTEXTS:
        assert f"`{context}`" in tester
    for issue in session.CASE_ISSUES:
        assert f"`{issue}`" in tester


def test_the_tester_keeps_the_browser_rules():
    tester = text("e2e-tester")
    assert "session cookie belongs to one host" in tester
    assert "Queued jobs do not run" in tester
    assert "`domain` of its `website` row" in tester


def test_children_may_try_things_but_never_own_the_databases():
    for name in ("code-reviewer", "second-opinion"):
        child = text(name)
        assert "`odoo-env shell scratch <script>`" in child
        assert "the orchestrator owns the databases" in child


def test_gate_7_7_fixes(orchestrator):
    assert "`copy_state` is `ahead` (always so in a replay)" in orchestrator
    assert "the copy's later state" in orchestrator
    assert "half-deployed" in orchestrator and "`--code pr-only`" in orchestrator
    assert "each companion with eligibility `run` (`env.json` `changed_modules`)" in (
        orchestrator
    )


def test_holds_never_stall_the_bring_up(orchestrator):
    assert "Never hold a database whose bring-up step is still running" in (
        orchestrator
    )
    assert "Never hold a database whose bring-up step is still running" in (
        text("e2e-tester")
    )
    assert "no database in this review" in orchestrator


def test_acceptance_lessons(orchestrator):
    """E7 acceptance: the companion's GitHub state, the two must-fix
    hazards, coherent texts and the payment methods' coverage."""
    assert "Call a companion merged only when its `github_state` is `merged`" in (
        orchestrator
    )
    assert "Two hazards are `must_fix` whatever the companion's `github_state`" in (
        orchestrator
    )
    assert "Production's state unknown keeps the finding at `must_fix`" in (
        orchestrator
    )
    assert "Before you lower such a finding, establish production's state" in (
        orchestrator
    )
    assert "another flow that handles money or donor data" in orchestrator
    assert "would fail on a column state production may hold" in orchestrator
    assert "check the copy's schema when its `copy_state` is `behind`" in orchestrator
    assert "is the expected result: record it as `pass`" in orchestrator
    assert "Only a wrong order that upgrades and then breaks a flow is a `fail`" in (
        orchestrator
    )
    assert "`null` means no trial merge was tried (see `reason`), never a" in (
        orchestrator
    )
    assert (
        'keep verdicts, severity judgments such as "no blocking issue" '
        'or "no must-fix issue", and whether the PR can merge out of the summary.'
    ) in orchestrator
    assert "say which order fails and how" in orchestrator
    assert "Run a case for each method the pull request touches" in orchestrator
    assert "never raises or lowers a finding's level" in orchestrator
    for name in ("code-reviewer", "second-opinion"):
        assert "`github_state` says `merged`" in text(name)
        assert "flow that handles money or donor data" in text(name)
        assert "column state production may hold" in text(name)
    assert "never switch to another method silently" in text("e2e-tester")


def test_no_agent_waits_past_the_prompt_cache():
    """Cost analysis, lever 1: a Bash call blocking 9 to 11 minutes on an
    Odoo test run let the 5-minute prompt cache expire, and the next call
    wrote the whole conversation again. Long commands run in the
    background, checked every 3 to 4 minutes."""
    orchestrator = text("orchestrator")
    assert "never wait more than about 4 minutes in one call" in orchestrator
    assert "2400000" not in orchestrator  # the old "maximum timeout" advice
    assert "`run_in_background`" in orchestrator
    assert "every 3 to 4 minutes" in orchestrator
    assert "`odoo-env wait <db> --timeout 210`" in orchestrator
    assert "Start subagents in the background" in orchestrator
    tester = text("e2e-tester")
    assert "Never wait more than about 4 minutes in one call" in tester
    assert "`run_in_background`" in tester
    assert "every 3 to 4 minutes" in tester


def test_texts_a_person_reads_are_short_actions_in_plain_typography(orchestrator):
    """Decisions Log 2026-12-10: the review layout's human section and
    findings read in one pass."""
    assert "write each as one action: start with a verb" in orchestrator
    assert "a finished review shows no `left`" in orchestrator
    assert "after a finished run in `not_tested`" in orchestrator
    assert "set its `required_check` to that check's id" in orchestrator
    assert "keep internal ids (`R1`, `E8`)" in orchestrator
    assert "one sentence of under about 20 words, without the path" in orchestrator
    assert "each companion as `owner/repo#number`" in orchestrator
    assert "without middle dots, dashes as separators" in orchestrator
    assert "no middle dots, dashes as separators" in text("e2e-tester")
