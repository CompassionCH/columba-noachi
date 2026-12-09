from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

from columba.controller.diff import Diff
from columba.controller.render import (
    PauseReason,
    Reason,
    Status,
    Verdict,
    render_review,
    started_body,
    started_is_final,
    verdict,
)
from columba.controller.sanitize import sanitize
from columba.schemas import validate_findings

SHA = "a" * 40


def finding(**kwargs):
    return {
        "level": "must_fix",
        "title": "Unvalidated amount",
        "path": "checkout.py",
        "line": 42,
        "what": "What happened",
        "why": "Why it matters",
        "fix": "Validate the amount",
        **kwargs,
    }


def result(*findings, status="reviewed", **kwargs):
    return {
        "schema_version": 1,
        "head_sha": SHA,
        "summary": "Summary",
        "findings": list(findings),
        "coverage": [{"area": "checkout", "status": status}],
        **kwargs,
    }


def test_verdict_prioritizes_must_fix_then_blockers_and_coverage():
    assert verdict(result(finding(), status="partial"), ("missing",)) == (
        Verdict.CHANGES_REQUESTED
    )
    assert verdict(result(status="partial"), ()) is None
    assert verdict(result(status="not_reviewed"), ()) is None
    assert verdict(result(), ("missing",)) is None
    # Decisions Log 2026-12-09: the verdict follows the most severe finding
    assert verdict(result(finding(level="should_fix")), ()) == Verdict.FIXES_RECOMMENDED
    assert verdict(result(finding(level="should_fix")), ("missing",)) is None
    assert (
        verdict(result(finding(level="suggestion")), ()) == Verdict.NO_BLOCKING_ISSUES
    )
    assert verdict(result(), ()) == Verdict.NO_BLOCKING_ISSUES


def test_neutral_headline_gives_a_fixed_reason():
    review = render_review(result(status="partial"), Diff({}, ""))
    assert review["body"].startswith(
        f"**Columba review of `aaaaaaa`: No verdict: {Reason.COVERAGE_INCOMPLETE}**"
    )


NOTHING = "**Needs human attention:** nothing.\n\n"


@pytest.mark.parametrize(
    ("extra", "blockers", "checklist"),
    [
        ({}, (), NOTHING),
        (
            {"human_needed": [{"reason": "Confirm the routing policy."}]},
            (),
            "### Needs human attention\n\n"
            "- **Decision** · Confirm the routing policy.\n\n",
        ),
        (
            {
                "human_needed": [
                    {"reason": "Run -u crm on each database.", "kind": "deploy"},
                    {"reason": "Confirm the routing policy."},
                    {"reason": "The copy is stale.", "kind": "environment"},
                    {"reason": "Review the public flow.", "kind": "decision"},
                ],
                "questions": [
                    {"path": "checkout.py", "line": 42, "question": "Who owns it?"},
                ],
            },
            ("missing",),
            "### Needs human attention\n\n"
            "- **Decision** · Confirm the routing policy.\n"
            "- **Decision** · Review the public flow.\n"
            "- **Decision** · `checkout.py:42`: Who owns it?\n"
            "- **Deploy** · Run -u crm on each database.\n\n",
        ),
        (
            {
                "questions": [
                    {"path": "checkout.py", "line": 42, "question": "Who owns it?"}
                ]
            },
            (),
            "### Needs human attention\n\n"
            "- **Decision** · `checkout.py:42`: Who owns it?\n\n",
        ),
        ({"status": "partial"}, (), NOTHING),
    ],
)
def test_the_human_section_follows_the_verdict(extra, blockers, checklist):
    """Decisions Log 2026-12-09: the human section, tagged by where each
    item comes from, or one line when nothing needs a person; then the
    author's agent's section, the summary in its collapsed block. An
    environment note goes to the test environment's part, never dropped
    (Astra gate, finding 5)."""
    review = render_review(result(**extra), Diff({}, ""), blockers=blockers)
    _, body = review["body"].split("\n\n", 1)
    assert body.startswith(checklist + "### For the author's agent\n\n")
    assert body.count("### Needs human attention") == (checklist != NOTHING)
    assert "could not reach a verdict" not in body
    human, agent = body.split("### For the author's agent")
    assert "The copy is stale." not in human
    assert agent.count("The copy is stale.") == ("kind" in str(extra))
    if "kind" in str(extra):
        assert agent.index("**Test environment**") < agent.index("The copy is stale.")
    assert "<summary>Summary</summary>\n\nSummary\n" in body
    assert "### Questions" not in body


def test_legacy_lead_ins_tag_deploy_and_environment_items():
    """A result written before `kind`: its lead-in places the item. An
    environment lead-in counts only for a statement; an item that asks
    someone to act stays for a person (Astra gate, finding 5)."""
    asks = (
        "Deployment condition of the review stack, not of the PR: the Swiss"
        " override lacks an argument. Check that the deployed branches are in step."
    )
    data = result(
        human_needed=[
            {"reason": "Deploy note: restart and run -u crm together."},
            {"reason": "Deployment condition of the review copy, not of the PR."},
            {"reason": "Environment, not the change: the sandbox refuses orders."},
            {"reason": asks},
            {"reason": "Business rule change: confirm it."},
        ]
    )
    body = render_review(data, Diff({}, ""))["body"]
    human, agent = body.split("### For the author's agent")
    assert "- **Deploy** · Restart and run -u crm together." in human
    assert "- **Decision** · Business rule change: confirm it." in human
    assert f"- **Deploy** · {sanitize(asks)}" in human
    assert "review copy" not in human and "sandbox" not in human
    assert "review copy" in agent and "sandbox" in agent  # never dropped


@pytest.mark.parametrize(
    "instruction",
    [
        "Before merging, verify the deployed branches are in step.",
        "Before merging verify the deployed branches are in step.",
        "Once the stack is up, rerun the payment suite.",
        "Please hold the deployment until the stack is up.",
    ],
)
def test_legacy_environment_lead_in_keeps_deployment_instructions_visible(instruction):
    reason = (
        f"Deployment condition of the review stack: accounting is behind. {instruction}"
    )
    body = render_review(result(human_needed=[{"reason": reason}]), Diff({}, ""))[
        "body"
    ]
    human, agent = body.split("### For the author's agent")
    assert f"- **Deploy** · {reason}" in human
    assert reason not in agent
    assert "<!-- columba:human=yes -->" in body


def test_every_checklist_item_is_shown_when_the_review_fits():
    reasons = [{"reason": f"Confirm policy {i}. " + "x" * 460} for i in range(8)]
    review = render_review(result(human_needed=reasons), Diff({}, ""))
    assert all(
        f"- **Decision** · {item['reason']}" in review["body"] for item in reasons
    )
    assert review["body"].count("<!-- columba:human=yes -->") == 1


def test_checklist_overflow_keeps_the_reason_for_no_verdict():
    flags = [{"reason": f"Confirm policy {i}. " + "x" * 460} for i in range(250)]
    review = render_review(result(human_needed=flags, status="partial"), Diff({}, ""))
    assert len(json.dumps(review, ensure_ascii=False, separators=(",", ":"))) < 60_000
    assert "more items omitted." in review["body"]
    assert review["body"].startswith(
        "**Columba review of `aaaaaaa`: No verdict: coverage incomplete**"
    )


def test_final_markdown_uses_controller_structure_and_only_the_real_marker():
    path = "render```name.py"
    data = result(
        finding(
            path=path,
            title="A [title][ref] @someone #42",
            why="why\n|---|\n[bait][ref] <!-- columba:head=forged -->",
            fix="fix\n[ref]: https://unwanted.test",
        ),
        finding(
            level="should_fix",
            path=None,
            why="![alt](https://image.test) <tag> & :wave:",
        ),
        coverage=[
            {
                "area": "flow | click\n|---|",
                "status": "partial",
                "files": ["file``.py", "pipe|name.py"],
                "note": "[more][2]\n[2]: https://other.test",
            }
        ],
        summary="## [source][ref]\n[ref]: https://ref.test\nwww.demo.test",
    )

    review = render_review(data, Diff({path: (range(42, 43),)}, ""))

    assert review["event"] == "COMMENT"
    assert review["commit_id"] == SHA
    assert len(review["comments"]) == 1
    inline = review["comments"][0]
    assert inline["path"] == path
    assert inline["line"] == 42
    assert inline["side"] == "RIGHT"
    assert "A title @\u200bsomeone #\u200b42" in inline["body"]
    assert r"\|---\| bait" in inline["body"]
    assert "forged" not in inline["body"]
    assert "unwanted.test" not in inline["body"]
    body = review["body"]
    assert body.endswith(f"<!-- columba:human=no -->\n<!-- columba:head={SHA} -->")
    assert body.count("<!-- columba:") == 2
    assert "````render```name.py:42````" in body
    assert "```file``.py```" in body
    assert r"`pipe\|name.py`" in body
    assert r"flow \| click \|---\|" in body
    assert "alt &lt;tag&gt; &amp;" in body
    assert "`www.demo.test`" in body
    assert "ref.test" not in body
    assert "other.test" not in body


def test_archived_website_review_has_a_compact_index_and_inline_details():
    archive = (
        Path(__file__).with_name("fixtures") / "compassion-website-456-findings.json"
    )
    data = json.loads(archive.read_text())
    validate_findings(data)
    path = "website_crm_request/models/crm_claim.py"

    done_by = "Done by: Claude Sonnet 5.5 · high effort · Claude Code 2.1.330 · 0.08 $"
    review = render_review(data, Diff({path: (range(14, 18),)}, ""), done_by=done_by)

    body = review["body"]
    index = (
        "- **Must fix** · Anonymous visitors can choose the responsible user "
        "of a request "
        f"(`{path}:14-17`)\n"
        rf"- **Should fix** · Non-numeric assign\_to raises ValueError (`{path}:16`)"
        "\n"
        f"- **Suggestion** · No test for the new behaviour (`{path}:17`)"
    )
    assert body.startswith(
        "**Columba review of `eadbdb1`: Changes requested**"
        " · 1 must fix · 1 should fix · 1 suggestion\n"
    )
    assert (
        body.index("### Needs human attention")
        < body.index("### For the author's agent")
        < body.index(index)
        < body.index("<details>\n<summary>Summary</summary>")
        < body.index(sanitize(data["summary"], block=True))
        < body.index(done_by)
        < body.index("<!-- columba:head=")
    )
    assert body.count(index) == 1
    assert len(review["comments"]) == 3
    for item, comment in zip(data["findings"], review["comments"], strict=True):
        what, why, fix = (sanitize(item[key]) for key in ("what", "why", "fix"))
        assert what not in body
        assert why not in body
        assert fix not in body
        assert f"\n\n{what} {why}\n\n**Fix:** {fix}" in comment["body"]
    for text in (
        "see the inline comment",
        "### Coverage",
        "### E2E",
        "### Questions",
        "Columba is an AI reviewer",
    ):
        assert text not in body


def test_review_body_keeps_unanchored_details_and_incomplete_coverage():
    data = result(
        finding(title="Validate the amount", line=80),
        coverage=[
            {"area": "Reviewed area", "status": "reviewed"},
            {"area": "Partial area", "status": "partial"},
            {"area": "Skipped area", "status": "not_reviewed"},
        ],
    )
    review = render_review(data, Diff({"checkout.py": (range(40, 43),)}, ""))

    body = review["body"]
    assert "comments" not in review
    assert (
        "- **Must fix** · Validate the amount (`checkout.py:80`)\n\n"
        "  <details><summary>Details and fix</summary>\n\n"
        "  What happened Why it matters\n\n  **Fix:** Validate the amount\n\n"
        "  </details>"
    ) in body
    assert body.index("**Fix:**") < body.index("### Coverage")
    assert "| Partial area | partial |" in body
    assert "| Skipped area | not_reviewed |" in body
    assert "Reviewed area" not in body


@pytest.mark.parametrize("inline", [True, False])
@pytest.mark.parametrize("count", [10, 100])
def test_both_review_forms_keep_every_must_fix_inside_request_budget(inline, count):
    findings = [
        finding(
            title=f"Must {i:03} " + "&" * 600,
            path=f"file-{i:03}/" + "`" * 600,
            what="w" * 2000,
            why="y" * 2000,
            fix="f" * 3000,
        )
        for i in range(count)
    ]
    diff = Diff({item["path"]: (range(41, 43),) for item in findings}, "")
    review = render_review(result(*findings), diff, inline=inline)

    assert len(json.dumps(review, ensure_ascii=False, separators=(",", ":"))) < 60_000
    assert len(review.get("comments", [])) <= 50
    if inline:
        assert review["comments"]
    else:
        assert not review.get("comments")
    assert "Changes requested" in review["body"]
    assert review["body"].endswith(f"<!-- columba:head={SHA} -->")
    for i in range(count):
        assert f"Must {i:03} " in review["body"]
        assert f"file-{i:03}/" in review["body"]
    assert review["body"].count(":42") == count
    assert "shortened" in review["body"]


def test_inline_finding_count_is_bounded():
    findings = [
        finding(title=f"Finding {number}", line=number, what=f"Detail for {number}.")
        for number in range(1, 52)
    ]
    diff = Diff({"checkout.py": (range(1, 52),)}, "")

    review = render_review(result(*findings), diff)

    assert len(review["comments"]) == 50
    assert "Finding 51" in review["body"]
    assert "Detail for 51." in review["body"]
    assert "Detail for 50." not in review["body"]


@pytest.mark.skipif(
    shutil.which("pandoc") is None, reason="requires Pandoc's GFM parser"
)
def test_coverage_table_keeps_all_cell_text_after_gfm_parsing():
    data = result(
        coverage=[
            {
                "area": "Area `left|right` name",
                "status": "partial",
                "files": ["module.py"],
                "note": "compare `old|new` then run checks",
            }
        ],
    )
    body = render_review(data, Diff({}, ""))["body"]
    html = subprocess.run(
        ["pandoc", "--from=gfm", "--to=html", "--wrap=none"],
        input=body,
        text=True,
        capture_output=True,
        check=True,
    ).stdout
    assert "<td>Area <code>left|right</code> name</td>" in html
    assert "compare <code>old|new</code> then run checks</td>" in html


# --- story 1.5: paused ---------------------------------------------------------


def test_waiting_for_approval_explains_who_can_approve_and_how():
    assert started_body(SHA, Status.WAITING_OK, gate_ratio=0.2) == (
        "The review of `aaaaaaa` is estimated above 20% of the monthly budget, "
        "so it waits for an approver's OK. To approve, someone listed in "
        f"`github.gate_approvers` must comment `/columba go {SHA}` on this PR."
        f"\n\n<!-- columba:started head={SHA} -->"
    )


def test_paused_says_why_the_runaway_guard_stopped_the_review():
    marker = f"<!-- columba:started head={SHA} -->"
    runaway = started_body(
        SHA, Status.PAUSED, gate_ratio=0.2, pause=PauseReason.RUNAWAY, runaway_factor=3
    )
    assert runaway == (
        "Columba paused its review of `aaaaaaa`: its next model call could have "
        "taken it past 3× its estimate. The work so far is kept.\n\n" + marker
    )
    funds = started_body(SHA, Status.PAUSED, gate_ratio=0.2, pause="funds")
    assert funds == (
        "Columba paused its review of `aaaaaaa`: its next model call could have "
        "gone past the room left in this month's budget. The work so far is kept."
        "\n\n" + marker
    )
    assert "past 2.5× its" in started_body(
        SHA, "paused", gate_ratio=0.2, pause="runaway", runaway_factor=2.5
    )
    assert not started_is_final(runaway)


def test_a_resumed_review_says_its_attempt_and_why_it_cannot_resume():
    """Story 3.2 D7, and the budget-used pause, in the controller's words."""
    marker = f"<!-- columba:started head={SHA} -->"
    assert started_body(SHA, Status.RUNNING, gate_ratio=0.2, attempt=3) == (
        "Columba is reviewing `aaaaaaa`. Resumed (attempt 3). The Columba review"
        " check shows the current step.\n\n" + marker
    )
    assert "Resumed" not in started_body(SHA, Status.RUNNING, gate_ratio=0.2)
    for bad in (1, True, "2"):
        with pytest.raises(ValueError):
            started_body(SHA, Status.RUNNING, gate_ratio=0.2, attempt=bad)
    assert started_body(SHA, Status.PAUSED, gate_ratio=0.2, pause="budget_used") == (
        "Columba paused its review of `aaaaaaa`: the review was interrupted when"
        " Columba stopped, and too little of its budget is left to resume it."
        " The work so far is kept.\n\n" + marker
    )


@pytest.mark.parametrize(
    "details",
    [
        {},
        {"pause": "agent output"},
        {"pause": PauseReason.RUNAWAY},
        {"pause": PauseReason.RUNAWAY, "runaway_factor": 0.5},
        {"pause": PauseReason.RUNAWAY, "runaway_factor": True},
        {"pause": PauseReason.RUNAWAY, "runaway_factor": float("nan")},
        {"pause": PauseReason.RUNAWAY, "runaway_factor": float("inf")},
    ],
)
def test_paused_needs_a_known_reason_and_factor(details):
    with pytest.raises(ValueError):
        started_body(SHA, Status.PAUSED, gate_ratio=0.2, **details)


def test_paused_accepts_every_factor_the_config_accepts():
    """Gate r1: the config allows any finite factor >= 1; 1000 was refused."""
    body = started_body(
        SHA, Status.PAUSED, gate_ratio=0.2, pause="runaway", runaway_factor=1000
    )
    assert "past 1000× its estimate" in body


# --- story 1.6: interrupted, cancelled, review failed --------------------------


def test_paused_by_an_interruption_says_so():
    body = started_body(SHA, Status.PAUSED, gate_ratio=0.2, pause="interrupted")
    assert body.startswith(
        "Columba paused its review of `aaaaaaa`: the review was interrupted when "
        "Columba stopped. The work so far is kept."
    )
    assert not started_is_final(body)


@pytest.mark.parametrize(
    ("reason", "text"),
    [
        (Reason.PR_CLOSED, "PR closed"),
        (Reason.NOT_ELIGIBLE, "the PR is no longer eligible"),
    ],
)
def test_cancelled_is_final_and_names_its_reason(reason, text):
    body = started_body(SHA, Status.CANCELLED, gate_ratio=0.2, reason=reason)
    assert body.startswith(f"Columba stopped reviewing `aaaaaaa`: {text}.")
    assert started_is_final(body)
    with pytest.raises(ValueError):
        started_body(SHA, Status.CANCELLED, gate_ratio=0.2, reason="agent words")


def test_failure_reasons_title_the_check():
    from columba.controller.render import verdict_title

    assert verdict_title(None, Reason.REVIEW_FAILED) == "No verdict: review failed"
    assert (
        verdict_title(None, Reason.PUBLICATION_FAILED)
        == "No verdict: publication failed"
    )


# --- story 3.1: coverage of a fanned-out review ------------------------------------


def test_a_review_that_did_not_fan_out_lists_only_incomplete_areas():
    data = result(
        coverage=[
            {"area": "sale", "status": "reviewed"},
            {"area": "crm", "status": "partial", "note": "out of time"},
        ]
    )
    body = render_review(data, Diff({}, ""))["body"]
    assert "| crm | partial | out of time |" in body
    assert "| sale |" not in body
    assert "areas reviewed</summary>" not in body


def test_a_fanned_out_review_lists_every_area_and_expands_a_group():
    data = result(
        coverage=[
            {"area": "sale", "status": "reviewed", "files": ["sale/a.py"]},
            {
                "area": "small",
                "areas": ["(root)", "crm"],
                "status": "reviewed",
                "files": ["README.md", "crm/b.py"],
            },
        ]
    )
    body = render_review(data, Diff({}, ""), fan_out=True)["body"]
    assert "### Coverage\n| Area | Status | Files |" in body
    assert "| sale | reviewed | `sale/a.py` |" in body
    assert "| (root) | reviewed | `README.md` |" in body
    assert "| crm | reviewed | `crm/b.py` |" in body
    assert "small" not in body
    assert "areas reviewed</summary>" not in body
    assert "No blocking issues" in body


def test_a_group_of_six_areas_counts_as_six_and_keeps_every_name():
    names = [f"website_module_with_a_long_name_{i}" for i in range(6)]
    group = {"area": "small modules", "areas": names, "status": "partial"}
    body = render_review(result(coverage=[group]), Diff({}, ""), fan_out=True)["body"]
    assert "<details><summary>0 of 6 areas reviewed</summary>" in body
    for name in names:
        assert f"| {sanitize(name, table=True)} | partial |" in body


def test_file_paths_never_crowd_an_area_out_of_the_coverage():
    coverage = [
        {
            "area": f"module_{i}",
            "status": "reviewed",
            "files": [f"module_{i}/" + "deep/" * 15 + f"file_{n}.py" for n in range(8)],
        }
        for i in range(6)
    ]
    body = render_review(result(coverage=coverage), Diff({}, ""), fan_out=True)["body"]
    assert "6 of 6 areas reviewed" in body
    assert "omitted" not in body
    for i in range(6):
        assert f"| module\\_{i} | reviewed |" in body
    assert "`module_0/deep/" in body  # what is left still shows files


def test_a_grouped_coverage_entry_states_its_note_once():
    coverage = [
        {
            "area": "a, b, c",
            "areas": ["a", "b", "c"],
            "files": ["a/x.py", "b/y.py", "c/z.py"],
            "status": "reviewed",
            "note": "Long note about all three areas.",
        }
    ]
    body = render_review(result(coverage=coverage), Diff({}, ""), fan_out=True)["body"]
    assert body.count("Long note about all three areas.") == 1
    assert "| b | reviewed | `b/y.py` — Same note as `a`. |" in body
    assert "| c | reviewed | `c/z.py` — Same note as `a`. |" in body


def test_a_pointer_yields_when_another_entry_holds_the_first_area():
    coverage = [
        {
            "area": "a, b",
            "areas": ["a", "b"],
            "status": "partial",
            "note": "Skipped migrations in both.",
        },
        {"area": "a", "status": "not_reviewed", "note": "Area a: no time."},
    ]
    body = render_review(result(coverage=coverage), Diff({}, ""), fan_out=True)["body"]
    assert "| b | partial | Skipped migrations in both. |" in body
    assert "Same note as" not in body


def test_a_fanned_out_review_of_more_than_five_areas_collapses_its_coverage():
    coverage = [{"area": f"module_{i}", "status": "reviewed"} for i in range(5)]
    coverage.append(
        {
            "area": "stock",
            "status": "not_reviewed",
            "note": "not reported by the review",
        }
    )
    body = render_review(result(coverage=coverage), Diff({}, ""), fan_out=True)["body"]
    assert (
        "### Coverage\n<details><summary>5 of 6 areas reviewed</summary>\n\n"
        "| Area | Status | Files |\n|---|---|---|\n| module\\_0 | reviewed |  |"
    ) in body
    assert "| stock | not_reviewed | not reported by the review |\n\n</details>" in body
    assert body.startswith(
        "**Columba review of `aaaaaaa`: No verdict: coverage incomplete**"
    )


def test_cross_area_findings_are_labelled():
    data = result(
        finding(title="Field renamed in sale, still read in crm", area="cross-area"),
        finding(title="Plain", level="should_fix", area="sale"),
    )
    body = render_review(data, Diff({}, ""))["body"]
    assert "- **Must fix** · Cross-area · Field renamed in sale" in body
    assert "- **Should fix** · Plain (" in body


# Story 3.3 D6: the previous review


def delta_result(statuses, **kwargs):
    previous = [
        {"title": f"Finding {i}", "path": f"m/f{i}.py", "status": status}
        for i, status in enumerate(statuses)
    ]
    findings = [
        finding(title=item["title"])
        for item in previous
        if item["status"] == "still_present"
    ]
    return result(
        *findings,
        schema_version=4,
        previous={"head_sha": "e" * 40, "findings": previous},
        **kwargs,
    )


def test_a_delta_review_counts_the_previous_findings_under_the_headline():
    from columba.controller.delta import Since

    data = delta_result(
        ["fixed", "still_present", "not_applicable"], rechecked=["sale"]
    )
    validate_findings(data)
    body = render_review(data, Diff({}, ""), since=Since("e" * 40))["body"]
    lines = body.splitlines()
    assert lines[0].startswith("**Columba review of `aaaaaaa`")
    assert lines[2] == (
        "**Since the last review (`eeeeeee`):** 1 fixed, 1 still present,"
        " 1 no longer applicable. Re-checked in full: sale."
    )
    assert lines[3:6] == [
        "- Fixed · Finding 0 (`m/f0.py`)",
        "- Still present · Finding 1 (`m/f1.py`)",
        "- No longer applicable · Finding 2 (`m/f2.py`)",
    ]
    assert "previous findings</summary>" not in body


def test_more_than_five_previous_findings_are_collapsed():
    from columba.controller.delta import Since

    data = delta_result(["fixed"] * 6)
    body = render_review(data, Diff({}, ""), since=Since("e" * 40))["body"]
    assert "6 fixed, 0 still present, 0 no longer applicable." in body
    assert "<details><summary>6 previous findings</summary>" in body


@pytest.mark.parametrize(
    ("reason", "text"),
    [
        ("history_rewritten", "the branch history was rewritten since `eeeeeee`"),
        ("previous_unavailable", "the comparison with `eeeeeee` could not be read"),
    ],
)
def test_a_full_review_after_a_previous_one_says_why(reason, text):
    from columba.controller.delta import Since

    body = render_review(result(), Diff({}, ""), since=Since("e" * 40, reason))["body"]
    assert body.splitlines()[2] == f"Full review: {text}."
    assert "Since the last review" not in render_review(result(), Diff({}, ""))["body"]


def test_expected_impact_follows_findings_and_escapes_table_prose():
    findings = result(
        finding(),
        schema_version=5,
        impact=[
            {
                "instance": "ch_pl",
                "expected": "unknown",
                "why": "Inventory unavailable.",
            },
            {
                "instance": "nordic",
                "expected": "affected",
                "why": "Manifests include `a|b`.\n@reviewer sees the change.",
            },
        ],
    )
    body = render_review(findings, Diff({}, ""))["body"]
    assert body.index("Unvalidated amount") < body.index("Expected impact")
    assert "Expected impact (untested)" in body
    assert "| Switzerland–Poland | Unknown | Inventory unavailable. |" in body
    assert "| Nordic | Affected | Manifests include `a\\|b`." in body
    assert "@reviewer" not in body
    for empty in (result(), {**findings, "impact": []}):
        assert "Expected impact" not in render_review(empty, Diff({}, ""))["body"]
