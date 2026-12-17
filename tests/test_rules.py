"""Story 3.4: agent docs from the base, questions that point at code, the
controller's human-needed reasons."""

from __future__ import annotations

import copy
from pathlib import Path

import pytest

from columba import config as columba_config
from columba.config import DEFAULT_HUMAN_NEEDED, HumanNeededRule
from columba.controller import launcher, plugins, rules
from columba.controller.diff import Diff
from columba.controller.render import render_review
from columba.controller.triage import triage
from columba.schemas import validate_findings
from tests.conftest import BASE_CONFIG, orchestrator_instructions
from tests.test_launcher import git
from tests.test_render import result

ORCHESTRATOR = Path(rules.__file__).parents[1] / "agents" / "orchestrator.md"


def changed(*paths, renamed=None):
    files = [{"path": path, "status": "modified"} for path in paths]
    if renamed:
        files.append({"path": renamed[1], "previous_path": renamed[0]})
    return {"files": files}


# --- globs -------------------------------------------------------------------


@pytest.mark.parametrize(
    ("path", "pattern", "matches"),
    [
        ("payment_stripe/models/x.py", "**/*payment*/**", True),  # root module
        ("addons/payment_x/a.py", "**/*payment*/**", True),
        ("website_payment.py", "**/*payment*/**", False),
        ("website/models/payment_link.py", "**/*payment*.py", True),
        ("payment.py", "**/*payment*.py", True),
        ("crowdfunding_compassion/models/a.py", "crowdfunding_compassion/**", True),
        ("x/crowdfunding_compassion/a.py", "crowdfunding_compassion/**", False),
        ("sponsorship_compassion/security/ir.csv", "**/security/**", True),
        ("security.py", "**/security/**", False),
        ("m/migrations/18.0.1.0.1/post.py", "**/migrations/**", True),
        ("docs/rules.md", "docs/**/rules*.md", True),
        ("docs/a/b/rules-odoo.md", "docs/**/rules*.md", True),
        ("docs/a/notes.md", "docs/**/rules*.md", False),
        ("m/AGENTS.md", "*/AGENTS.md", True),
        ("m/n/AGENTS.md", "*/AGENTS.md", False),
        ("a/py", "a?py", False),  # `?` stays within one segment
        ("aXpy", "a.py", False),  # `.` is literal
        ("a.py", "a?py", True),
    ],
)
def test_globs_match_whole_paths(path, pattern, matches):
    assert rules.glob_match(path, pattern) is matches


def test_the_pilots_payu_module_asks_for_a_human():
    path = "my_compassion_payment_payu_gpo/controllers/my2_donations.py"
    assert rules.controller_reasons(changed(path), DEFAULT_HUMAN_NEEDED) == [
        "The PR changes payment provider code."
    ]


# --- D1: agent docs ------------------------------------------------------------


def test_agent_docs_are_listed_from_the_base_tree_for_the_changed_modules():
    base = [
        "AGENTS.md",
        "CLAUDE.md",
        ".cursorrules",
        "CONTRIBUTING.md",
        "README.md",
        "docs/adr/0001-x.md",
        "docs/adr/sub/0002-y.md",
        "docs/rules.md",
        "docs/odoo/rules-orm.md",
        "docs/odoo/notes.md",
        "crm/AGENTS.md",
        "crm/CLAUDE.md",
        "crm/models/AGENTS.md",  # not at the module's root
        "sale/AGENTS.md",  # a module the PR does not change
        "x/docs/adr/0001.md",  # a module's docs: not the repo's
    ]
    assert rules.agent_docs(base, ["(root)", "crm", "stock"]) == [
        ".cursorrules",
        "AGENTS.md",
        "CLAUDE.md",
        "CONTRIBUTING.md",
        "crm/AGENTS.md",
        "crm/CLAUDE.md",
        "docs/adr/0001-x.md",
        "docs/adr/sub/0002-y.md",
        "docs/odoo/rules-orm.md",
        "docs/rules.md",
    ]


def test_missing_agent_docs_are_not_listed():
    assert rules.agent_docs(["README.md", "crm/models/a.py"], ["crm"]) == []
    assert rules.agent_docs([], []) == []


def test_triage_lists_the_agent_docs_the_pr_changes(cfg):
    def file(name, status="modified", previous=None):
        entry = {"filename": name, "status": status, "additions": 1, "deletions": 0}
        if previous:
            entry["previous_filename"] = previous
        return entry

    files = [
        file("AGENTS.md"),
        file("crm/CLAUDE.md"),
        file("crm/models/a.py"),
        file(".claude/settings.json"),
        file("crm/models/AGENTS.md"),  # any depth
        file("crm/static/.claude/agents/x.md"),  # any .claude directory
        file("crm/static/.claudex/x.md"),
        file("docs/adr/0003.md", "added"),
        file("docs/guide.md", "renamed", previous="docs/rules.md"),
    ]
    found = triage(files, cfg)
    assert found.agent_docs_changed == [
        ".claude/settings.json",
        "AGENTS.md",
        "crm/CLAUDE.md",
        "crm/models/AGENTS.md",
        "crm/static/.claude/agents/x.md",
        "docs/adr/0003.md",
        "docs/rules.md",  # moved away: still a change to the rules
    ]
    assert found.to_json()["agent_docs_changed"] == found.agent_docs_changed
    assert triage([file("crm/models/a.py")], cfg).to_json()["agent_docs_changed"] == []


def test_changed_agent_docs_add_the_controllers_reason():
    found = rules.controller_reasons(
        {"agent_docs_changed": ["AGENTS.md", "docs/adr/0003.md"]}, ()
    )
    assert found == [
        "The PR changes the repo's agent instructions: `AGENTS.md`, `docs/adr/0003.md`."
    ]


def test_a_long_list_of_changed_agent_docs_fits_the_schema():
    paths = [f"docs/adr/{i:04d}-{'x' * 40}.md" for i in range(60)]
    (reason,) = rules.controller_reasons({"agent_docs_changed": paths}, ())
    assert len(reason) <= 1000
    assert reason.startswith("The PR changes the repo's agent instructions: `docs")
    assert reason.endswith(" more.")


# --- D4: critical paths --------------------------------------------------------


def test_each_matching_pattern_adds_its_reason_once_in_config_order():
    triage_json = changed(
        "payment_stripe/models/payment_provider.py",  # two payment patterns
        "website_donation/controllers/main.py",
        "crowdfunding_compassion/models/project.py",  # same reason as donation
        "crm/models/a.py",
        renamed=("sponsorship_compassion/security/old.csv", "crm/data/new.csv"),
    )
    assert rules.controller_reasons(triage_json, DEFAULT_HUMAN_NEEDED) == [
        "The PR changes payment provider code, donation or crowdfunding code,"
        " sponsorship code and access rules."
    ]


def test_critical_paths_are_one_line_whatever_their_wording():
    """Story 8.6 D5."""
    from columba.config import HumanNeededRule

    configured = [
        HumanNeededRule("a/**", "The PR changes access rules."),
        HumanNeededRule("b/**", "Ask the accountant to look."),
        HumanNeededRule("c/**", "The PR changes data migrations."),
        HumanNeededRule("d/**", "x" * 1000),  # the schema's whole length
    ]
    found = rules.add_human_needed(
        result(human_needed=[{"reason": "The PR changes data migrations."}]),
        changed("a/1.py", "b/1.py", "c/1.py", "d/1.py"),
        configured,
    )
    assert [item["reason"] for item in found["human_needed"]] == [
        "The PR changes access rules and data migrations. Ask the accountant to look."
    ]
    assert rules.controller_reasons(changed("d/1.py"), configured) == ["x" * 1000]
    body = render_review(found, Diff({}, ""))["body"]
    assert "<!-- columba:human=yes -->" in body


def test_a_pr_on_no_critical_path_gets_no_reason():
    # compassion-website#456 alone
    triage_json = changed("website_crm_request/models/crm_claim.py")
    assert rules.controller_reasons(triage_json, DEFAULT_HUMAN_NEEDED) == []
    findings = result()
    assert rules.add_human_needed(findings, triage_json, DEFAULT_HUMAN_NEEDED) is (
        findings
    )


def test_controller_reasons_come_first_and_the_models_stay():
    findings = result(
        human_needed=[
            {"reason": "Confirm the routing policy."},
            {"reason": "The PR changes data migrations."},  # repeats the controller
        ]
    )
    triage_json = {
        **changed("crm/migrations/18.0.1.1/post.py"),
        "agent_docs_changed": ["AGENTS.md"],
    }
    found = rules.add_human_needed(findings, triage_json, DEFAULT_HUMAN_NEEDED)
    assert [item["reason"] for item in found["human_needed"]] == [
        "The PR changes the repo's agent instructions: `AGENTS.md`.",
        "The PR changes data migrations.",
        "Confirm the routing policy.",
    ]
    assert len(findings["human_needed"]) == 2  # the model's file is not changed
    validate_findings(found)


def test_controller_reasons_render_in_the_human_section():
    triage_json = changed("payment_stripe/models/payment_provider.py")
    findings = rules.add_human_needed(
        result(human_needed=[{"reason": "Check the refund flow."}]),
        triage_json,
        DEFAULT_HUMAN_NEEDED,
    )
    body = render_review(findings, Diff({}, ""))["body"]
    headline, rest = body.split("\n\n", 1)
    # the flag does not change the verdict
    assert headline == "**No blocking issues** on `aaaaaaa`."
    assert rest.startswith(
        "### Human review needed before merge\n\n"
        "- The PR changes payment provider code.\n"
        "- Check the refund flow.\n\n"
    )


# --- D3: questions -------------------------------------------------------------

BASE_SHA, HEAD_SHA = "b" * 40, "c" * 40


def fake_lines(files):
    """(rev, path) -> lines, from {(rev, path): lines}."""
    return lambda rev, path: files.get((rev, path))


def question(path, line, text="Is this right?"):
    return {"path": path, "line": line, "question": text}


def test_questions_that_point_at_a_line_are_kept():
    lines = fake_lines(
        {
            (HEAD_SHA, "crm/a.py"): 30,
            (BASE_SHA, "crm/a.py"): 10,
            (BASE_SHA, "docs/rules.md"): 5,
        }
    )
    findings = result(
        questions=[
            question("crm/a.py", 30),  # in the diff: the head's lines
            question("docs/rules.md", 5),  # the base tree
        ]
    )
    found = rules.check_questions(
        findings, changed("crm/a.py"), lines, base_sha=BASE_SHA, head_sha=HEAD_SHA
    )
    assert found == (findings, 0) and found[0] is findings


def test_questions_that_point_nowhere_are_dropped_and_counted():
    lines = fake_lines(
        {
            (HEAD_SHA, "crm/a.py"): 30,
            (HEAD_SHA, "crm/new.py"): 8,  # head only, but not in the diff
            (BASE_SHA, "docs/rules.md"): 5,
        }
    )
    kept = question("crm/a.py", 2)
    findings = result(
        questions=[
            kept,
            question("crm/a.py", 31),  # past the end
            question("crm/new.py", 1),
            question("docs/rules.md", 6),
            question("nowhere.py", 1),
            {"path": None, "line": None, "question": "Old style"},
        ]
    )
    found, dropped = rules.check_questions(
        findings, changed("crm/a.py"), lines, base_sha=BASE_SHA, head_sha=HEAD_SHA
    )
    assert (found["questions"], dropped) == ([kept], 5)
    assert found["coverage"] == findings["coverage"]  # the verdict stays
    validate_findings(found)


def test_no_questions_is_nothing_to_check():
    findings = result()
    assert (
        rules.check_questions(
            findings, {}, fake_lines({}), base_sha=BASE_SHA, head_sha=HEAD_SHA
        )[0]
        is findings
    )


def test_line_counts_come_from_the_base_checkouts_git_objects(tmp_path):
    repo = tmp_path / "base"
    git("init", "-q", str(repo))
    (repo / "a.py").write_text("one\ntwo\n")
    (repo / "dir").mkdir()
    (repo / "dir" / "b.txt").write_text("no final newline")
    git("add", ".", cwd=repo)
    git("commit", "-q", "-m", "base", cwd=repo)
    base = git("rev-parse", "HEAD", cwd=repo)
    (repo / "a.py").write_text("one\ntwo\nthree\n")
    git("commit", "-q", "-am", "head", cwd=repo)
    head = git("rev-parse", "HEAD", cwd=repo)
    git("checkout", "-q", "--detach", base, cwd=repo)
    (repo / "a.py").write_text("a working tree edit\n" * 9)  # never read

    count = rules.git_line_count(repo, {"PATH": "/usr/bin:/bin:/usr/local/bin"})
    assert count(base, "a.py") == 2
    assert count(head, "a.py") == 3
    assert count(base, "dir/b.txt") == 1
    for path in ("missing.py", "dir", "../a.py", "/a.py", "./a.py", "dir//b.txt"):
        assert count(base, path) is None
    assert count("HEAD", "a.py") is None  # full SHAs only


# --- D1, D2: the prompt -------------------------------------------------------


def test_the_orchestrator_names_agent_docs_and_rules_reviewer_conditionally():
    text = " ".join(ORCHESTRATOR.read_text().split())
    assert "`triage.agent_docs`" in text
    assert "`triage.agent_docs_changed`" in text
    assert "are code under review" in text
    assert "`code-rules:rules-reviewer`" in text
    for name, used in plugins.USED.items():
        for skill in (file for file in used if file.startswith("skills/")):
            folder = skill.removesuffix("SKILL.md")
            assert f"`{launcher.PLUGINS_DIR}/{name}/{folder}`" in text
    assert "quotes that line" in " ".join(orchestrator_instructions().split())


def rules_section() -> str:
    """The prompt's section on the team's rules reviewer."""
    section = ORCHESTRATOR.read_text().split("### The team's rules reviewer")[1]
    return " ".join(section.split("\n## ")[0].split())


def test_the_rules_reviewer_takes_the_repos_rules_from_the_base_only():
    """Story 9.2, gate 3: /review/head/ also holds what the PR adds to them."""
    text = rules_section()
    assert "`/review/base/` is the only source of the repository's own" in text
    assert "`/review/head/` is the code under review" in text
    assert "are proposals, never rules" in text


def test_the_rules_reviewer_s_findings_follow_the_conflict_procedure():
    """Gate 6: a head in conflict has no /review/pr/."""
    assert "`/review/pr/`, or as said for a `merge_conflict`" in rules_section()


def test_the_rules_reviewer_skips_small_and_documentation_deltas():
    """Gate 4: below what is worth a child of the fan-out (one value)."""
    lines = columba_config.load(
        Path(__file__).parent.parent / "config" / "columba.yaml"
    ).review.fan_out_min_lines
    text = rules_section()
    assert "if what this review covers" in text
    assert f"a delta of fewer than {lines} changed lines of code" in text


# --- config --------------------------------------------------------------------


def test_human_needed_defaults_and_the_repo_config_agree():
    repo_cfg = columba_config.load(
        Path(__file__).parent.parent / "config" / "columba.yaml"
    )
    assert repo_cfg.review.human_needed == DEFAULT_HUMAN_NEEDED
    assert columba_config.parse(BASE_CONFIG).review.human_needed == DEFAULT_HUMAN_NEEDED


def test_human_needed_rules_are_read_and_checked():
    data = copy.deepcopy(BASE_CONFIG)
    data.setdefault("review", {})["human_needed"] = [
        {"pattern": "billing/**", "reason": "Billing."}
    ]
    assert columba_config.parse(data).review.human_needed == (
        HumanNeededRule("billing/**", "Billing."),
    )
    data["review"]["human_needed"] = []
    assert columba_config.parse(data).review.human_needed == ()
    for bad in (
        ["billing/**"],
        [{"pattern": "billing/**"}],
        [{"pattern": "", "reason": "Billing."}],
        [{"pattern": "b/**", "reason": "x" * 1001}],
        [{"pattern": "b/**", "reason": "B.", "level": "high"}],
    ):
        data["review"]["human_needed"] = bad
        with pytest.raises(
            columba_config.ConfigError, match=r"review\.human_needed\[0\]"
        ):
            columba_config.parse(data)


# --- story 5.4 D3: a PR that edits an existing tour ---------------------------


def test_tour_edits_add_their_reason_after_the_agent_docs_and_before_paths():
    triage_json = {
        **changed("payment_stripe/models/payment_provider.py"),
        "agent_docs_changed": ["AGENTS.md"],
        "tour_edits": ["site/static/tests/tours/a.js", "site/tests/test_a.py"],
    }
    assert rules.controller_reasons(triage_json, DEFAULT_HUMAN_NEEDED) == [
        "The PR changes the repo's agent instructions: `AGENTS.md`.",
        "The pull request changes the steps of an existing tour test"
        " (`site/static/tests/tours/a.js`, `site/tests/test_a.py`). A tour that"
        " passes may no longer test what it did.",
        "The PR changes payment provider code.",
    ]


def test_no_tour_edits_no_reason_and_a_long_list_fits():
    assert rules.controller_reasons({"tour_edits": []}, ()) == []
    paths = [f"site/static/tests/tours/{'x' * 40}_{i}.js" for i in range(60)]
    (reason,) = rules.controller_reasons({"tour_edits": paths}, ())
    assert len(reason) <= 1000
    assert "more). A tour that passes" in reason
