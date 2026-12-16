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
        f"**No verdict** on `aaaaaaa`: {Reason.COVERAGE_INCOMPLETE}."
    )


NOTHING = "No human review needed before merge.\n\n"


@pytest.mark.parametrize(
    ("extra", "blockers", "checklist"),
    [
        ({}, (), NOTHING),
        (
            {
                "human_needed": [
                    {"reason": "Confirm the routing policy.", "kind": "decision"}
                ]
            },
            (),
            "### Human review needed before merge\n\n- Confirm the routing policy.\n\n",
        ),
        (
            {
                "human_needed": [
                    {"reason": "Run -u crm on each database.", "kind": "deploy"},
                    {"reason": "Confirm the routing policy.", "kind": "decision"},
                    {"reason": "The copy is stale.", "kind": "environment"},
                    {"reason": "Review the public flow.", "kind": "decision"},
                ],
                "questions": [
                    {"path": "checkout.py", "line": 42, "question": "Who owns it?"},
                ],
            },
            ("missing",),
            "### Human review needed before merge\n\n"
            "- Confirm the routing policy.\n"
            "- Review the public flow.\n"
            "- `checkout.py:42`: Who owns it?\n\n"
            "### Deploy\n\n"
            "- Run -u crm on each database.\n\n",
        ),
        (
            {
                "questions": [
                    {"path": "checkout.py", "line": 42, "question": "Who owns it?"}
                ]
            },
            (),
            "### Human review needed before merge\n\n"
            "- `checkout.py:42`: Who owns it?\n\n",
        ),
        ({"status": "partial"}, (), NOTHING),
    ],
)
def test_the_human_section_follows_the_verdict(extra, blockers, checklist):
    """The human callout comes first, then any deploy steps and the findings.
    Environment notes appear with the test environment in the collapsed block."""
    review = render_review(result(**extra), Diff({}, ""), blockers=blockers)
    _, body = review["body"].split("\n\n", 1)
    assert body.startswith(checklist + "### Findings\n\n")
    assert body.count("### Human review needed before merge") == (checklist != NOTHING)
    assert "could not reach a verdict" not in body
    before_findings, findings = body.split("### Findings")
    assert "The copy is stale." not in before_findings
    has_environment_note = any(
        item.get("kind") == "environment" for item in extra.get("human_needed", [])
    )
    assert findings.count("The copy is stale.") == has_environment_note
    if has_environment_note:
        assert findings.index("**Test environment**") < findings.index(
            "The copy is stale."
        )
    assert "<summary>Agent details</summary>\n\nSummary\n" in body
    assert "### Questions" not in body


@pytest.mark.parametrize(
    "reason",
    [
        "Deployment condition of the review stack: accounting is behind."
        " Before merging, synchronize the deployed branches.",
        "Environment, not the change: the sandbox refuses orders.",
        "Deployment condition of the review stack: test data was unavailable"
        " in the review copy.",
        "Business rule change: confirm it.",
        "Deploy note: restart and run -u crm together.",
    ],
)
def test_each_legacy_human_item_stays_in_the_human_section(reason):
    body = render_review(result(human_needed=[{"reason": reason}]), Diff({}, ""))[
        "body"
    ]
    human, findings = body.split("### Findings")
    assert f"- {reason}\n" in human
    assert "### Deploy" not in body
    assert reason not in findings
    assert "<!-- columba:human=yes -->" in body


def test_every_checklist_item_is_shown_when_the_review_fits():
    reasons = [
        {"reason": f"Confirm policy {i}, " + "x" * 300, "kind": "decision"}
        for i in range(8)
    ]
    review = render_review(result(human_needed=reasons), Diff({}, ""))
    assert all(f"- {item['reason']}\n" in review["body"] for item in reasons)
    assert review["body"].count("<!-- columba:human=yes -->") == 1


def test_checklist_overflow_keeps_the_reason_for_no_verdict():
    flags = [{"reason": f"Confirm policy {i}. Then " + "x" * 460} for i in range(250)]
    review = render_review(result(human_needed=flags, status="partial"), Diff({}, ""))
    assert len(json.dumps(review, ensure_ascii=False, separators=(",", ":"))) < 60_000
    assert "more items omitted." not in review["body"]  # Astra gate 8
    assert all(f"- Confirm policy {i}.\n" in review["body"] for i in range(250))
    assert review["body"].startswith(
        "**No verdict** on `aaaaaaa`: coverage incomplete."
    )


def test_deploy_overflow_keeps_the_review_within_the_publication_limit():
    steps = [
        {"reason": f"Upgrade database {i}. " + "x" * 460, "kind": "deploy"}
        for i in range(250)
    ]
    review = render_review(result(human_needed=steps), Diff({}, ""))
    assert len(json.dumps(review, ensure_ascii=False, separators=(",", ":"))) < 60_000
    assert f"{NOTHING}### Deploy\n\n- Upgrade database 0." in review["body"]
    assert "more items omitted." in review["body"]
    assert "<!-- columba:human=no -->" in review["body"]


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

    done_by = "Done by: Claude Sonnet 5.5, high effort, Claude Code 2.1.330, 0.08 $"
    review = render_review(data, Diff({path: (range(14, 18),)}, ""), done_by=done_by)

    body = review["body"]
    index = (
        "#### Must fix\n\n"
        "- Anonymous visitors can choose the responsible user of a request"
        f" (`{path}:14-17`).\n\n"
        "#### Should fix\n\n"
        rf"- Non-numeric assign\_to raises ValueError (`{path}:16`)."
        "\n\n"
        "#### Suggestions\n\n"
        f"- No test for the new behaviour (`{path}:17`)."
    )
    assert body.startswith(
        "**Changes requested** on `eadbdb1` (1 must fix, 1 should fix, 1 suggestion).\n"
    )
    assert (
        body.index("### Human review needed before merge")
        < body.index("### Findings")
        < body.index(index)
        < body.index("<details>\n<summary>Agent details</summary>")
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
        assert f"\n\n{what} {why}\n\nFix: {fix}" in comment["body"]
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
        "- Validate the amount (`checkout.py:80`).\n\n"
        "  <details><summary>Details and fix</summary>\n\n"
        "  What happened Why it matters\n\n  Fix: Validate the amount\n\n"
        "  </details>"
    ) in body
    assert body.index("Fix:") < body.index("### Coverage")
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
    assert "| b | reviewed | `b/y.py`; Same note as `a`. |" in body
    assert "| c | reviewed | `c/z.py`; Same note as `a`. |" in body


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
    assert body.startswith("**No verdict** on `aaaaaaa`: coverage incomplete.")


def test_cross_area_findings_are_labelled():
    data = result(
        finding(title="Field renamed in sale, still read in crm", area="cross-area"),
        finding(title="Plain", level="should_fix", area="sale"),
    )
    body = render_review(data, Diff({}, ""))["body"]
    assert (
        "- Field renamed in sale, still read in crm (`checkout.py:42`, cross-area)."
        in body
    )
    assert "- Plain (`checkout.py:42`).\n" in body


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
    assert lines[0].startswith("**Changes requested** on `aaaaaaa`")
    assert lines[2] == (
        "Since the last review of `eeeeeee`: 1 fixed, 1 still present,"
        " 1 no longer applicable. Re-checked in full: sale."
    )
    # story 8.6 D6: a finding still present stands once, under Findings
    assert lines[3:6] == [
        "- Fixed: Finding 0 (`m/f0.py`).",
        "- No longer applicable: Finding 2 (`m/f2.py`).",
        "",
    ]
    assert body.count("Finding 1") == 1
    assert "- Finding 1 (`checkout.py:42`, still present).\n" in body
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
    assert body.splitlines()[2] == f"Reviewed in full because {text}."
    assert "Since the last review" not in render_review(result(), Diff({}, ""))["body"]


def test_a_declined_finding_is_said_once_with_its_reason():
    """Story 8.7 D3: counted only when there is one; the reason is prose of
    the agent and rendered as such."""
    from columba.controller.delta import Since

    data = delta_result(["fixed", "declined"])
    data["previous"]["findings"][1]["reason"] = "Deployed at night, says @bob."
    validate_findings(data)
    body = render_review(data, Diff({}, ""), since=Since("e" * 40))["body"]
    assert (
        "1 fixed, 0 still present, 0 no longer applicable, 1 declined.\n"
        "- Fixed: Finding 0 (`m/f0.py`).\n"
        "- Declined: Finding 1 (`m/f1.py`). Deployed at night, says @\u200bbob.\n"
    ) in body
    assert body.count("Finding 1") == 1


def test_a_full_review_given_the_previous_findings_says_what_became_of_them():
    """Story 8.7 D4."""
    from columba.controller.delta import Since

    data = delta_result(["still_present", "not_applicable"])
    since = Since("e" * 40, "history_rewritten")
    body = render_review(data, Diff({}, ""), since=since)["body"]
    assert body.splitlines()[2:4] == [
        "Reviewed in full because the branch history was rewritten since `eeeeeee`."
        " Since that review: 0 fixed, 1 still present, 1 no longer applicable.",
        "- No longer applicable: Finding 1 (`m/f1.py`).",
    ]
    assert "- Finding 0 (`checkout.py:42`, still present).\n" in body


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
    assert "| Switzerland and Poland | Unknown | Inventory unavailable. |" in body
    assert "| Nordic | Affected | Manifests include `a\\|b`." in body
    assert "@reviewer" not in body
    for empty in (result(), {**findings, "impact": []}):
        assert "Expected impact" not in render_review(empty, Diff({}, ""))["body"]


# --- Decisions Log 2026-12-10: a review a person can read in one pass ---------

BOT_TYPOGRAPHY = ("·", "—", "–", "✓", "✗")


def plain(text: str) -> bool:
    return not any(symbol in text for symbol in BOT_TYPOGRAPHY)


def test_the_verdict_line_is_one_plain_sentence():
    data = result(
        finding(),
        finding(level="suggestion", title="Name it"),
        finding(level="suggestion", title="Test it"),
    )
    body = render_review(data, Diff({}, ""))["body"]
    assert body.splitlines()[0] == (
        "**Changes requested** on `aaaaaaa` (1 must fix, 2 suggestions)."
    )
    assert render_review(result(), Diff({}, ""))["body"].splitlines()[0] == (
        "**No blocking issues** on `aaaaaaa`."
    )


def test_without_a_verdict_the_line_says_why():
    body = render_review(result(status="partial"), Diff({}, ""))["body"]
    assert body.splitlines()[0] == "**No verdict** on `aaaaaaa`: coverage incomplete."


def test_findings_are_grouped_by_level_with_plain_bullets():
    data = result(
        finding(title="Unvalidated amount"),
        finding(level="suggestion", title="Name the minimum.", line=50),
    )
    body = render_review(data, Diff({}, ""), inline=False)["body"]
    findings = body.split("### Findings\n\n", 1)[1]
    assert findings.startswith(
        "#### Must fix\n\n- Unvalidated amount (`checkout.py:42`).\n"
    )
    assert "#### Suggestions\n\n- Name the minimum (`checkout.py:50`).\n" in findings
    assert "#### Should fix" not in body
    assert "**Must fix**" not in body


def test_an_inline_comment_has_no_bold_labels():
    review = render_review(
        result(finding()), Diff({"checkout.py": (range(42, 43),)}, "")
    )
    (comment,) = review["comments"]
    assert comment["body"] == (
        "**Unvalidated amount** (must fix)\n\nWhat happened Why it matters\n\n"
        "Fix: Validate the amount"
    )


def test_an_empty_human_section_is_one_plain_line():
    from columba.controller.render import HUMAN_NOTHING

    assert HUMAN_NOTHING == "No human review needed before merge."
    body = render_review(result(), Diff({}, ""))["body"]
    assert body.split("\n\n")[1] == HUMAN_NOTHING
    assert body.endswith(f"<!-- columba:human=no -->\n<!-- columba:head={SHA} -->")


def test_human_items_are_plain_bullets_without_tags():
    data = result(
        human_needed=[
            {
                "reason": "Decide whether one-off gifts may go below 10 CHF.",
                "kind": "decision",
            },
            {"reason": "Check the refund flow."},  # legacy, no kind
        ]
    )
    human = render_review(data, Diff({}, ""))["body"].split("### Findings")[0]
    assert (
        "### Human review needed before merge\n\n"
        "- Decide whether one-off gifts may go below 10 CHF.\n"
        "- Check the refund flow.\n"
    ) in human
    assert "**" not in human.split("\n", 1)[1]


def test_long_human_text_is_cut_by_sentence_and_kept_whole_in_the_details():
    long = (
        "Decide whether the fallback may show stored names. The page is public."
        " Every visitor who matches a partner by name fragments and zip would"
        " then see that partner's first and last name, which the old page never"
        " showed, and the team's privacy rules say nothing about this case yet,"
        " so the call is a product one that someone who owns the sponsorship"
        " pages, the privacy policy and the support answers must make."
    )
    body = render_review(
        result(human_needed=[{"reason": long, "kind": "decision"}]), Diff({}, "")
    )["body"]
    human, rest = body.split("### Findings")
    assert (
        "- Decide whether the fallback may show stored names. The page is public.\n"
        in human
    )
    assert "…" not in human and "zip" not in human
    details = rest.split("<details>", 1)[1]
    assert long in details


def test_no_bot_typography_anywhere_in_a_posted_review():
    from columba.controller.delta import Since
    from columba.controller.render import done_by_line

    archive = (
        Path(__file__).with_name("fixtures") / "compassion-website-456-findings.json"
    )
    data = json.loads(archive.read_text())
    data["findings"][0]["area"] = "cross-area"
    data["coverage"] = [
        {"area": "a", "status": "partial", "files": ["a/x.py"], "note": "No time."}
    ]
    data["impact"] = [
        {"instance": "ch_pl", "expected": "affected", "why": "Installed."}
    ]
    done_by = done_by_line(["claude-opus-5-5"], "high", "2.1", "0.08 $", "14 min")
    assert (
        done_by
        == "Done by: Claude Opus 5.5, high effort, Claude Code 2.1, 0.08 $, 14 min"
    )
    path = "website_crm_request/models/crm_claim.py"
    review = render_review(
        data,
        Diff({path: (range(14, 18),)}, ""),
        done_by=done_by,
        since=Since("e" * 40),
    )
    assert plain(review["body"])
    assert all(plain(comment["body"]) for comment in review["comments"])
    assert "| Switzerland and Poland | Affected | Installed. |" in review["body"]
    assert "| a | partial | `a/x.py`; No time. |" in review["body"]


def test_unfinished_review_reads_both_headline_forms():
    from columba.controller.render import unfinished_review

    assert unfinished_review(
        "**Columba review of `aaaaaaa`: Unfinished review · Changes requested**"
    )
    assert not unfinished_review("**Columba review of `aaaaaaa`: Changes requested**")
    assert unfinished_review(
        "**Changes requested** on `aaaaaaa` (1 must fix). This review is unfinished."
        " The review reached its 120-minute limit.\n\nrest"
    )
    assert not unfinished_review("**Changes requested** on `aaaaaaa` (1 must fix).")
    assert not unfinished_review("Agent text. This review is unfinished.")


# --- Astra gate 7: nothing a person must read is lost --------------------------


LONG_DECISION = (
    "Decide whether the fallback may show stored names. The page is public."
    " Every visitor who matches a partner by name fragments and zip would"
    " then see that partner's first and last name, which the old page never"
    " showed, so the call is a product one for the owner of the pages."
    " Repeat the decision for the Polish site, whose privacy text differs."
)


def test_a_schema_valid_long_decision_is_kept_whole_after_escaping():
    reason = "Decide whether " + "`a_b` and *c_d* " * 60
    reason = reason[:990] + "end."
    data = result(human_needed=[{"reason": reason, "kind": "decision"}])
    validate_findings({**data, "schema_version": 6})
    body = render_review(data, Diff({}, ""))["body"]
    assert sanitize(reason) in body


def test_shortened_human_text_survives_every_shorter_retry():
    findings = [
        finding(
            title=f"Finding {i}",
            line=i + 1,
            what="w" * 1900,
            why="y" * 1900,
            fix="f" * 2900,
        )
        for i in range(12)
    ]
    data = result(
        *findings, human_needed=[{"reason": LONG_DECISION, "kind": "decision"}]
    )
    body = render_review(data, Diff({}, ""), inline=False)["body"]
    assert "shortened" in body  # a retry with shorter finding details
    assert LONG_DECISION in body.split("### Findings")[1]


def test_archived_prose_is_published_in_plain_typography():
    data = result(
        human_needed=[
            {
                "reason": "Decide whether to publish — payment is pending.",
                "kind": "decision",
            }
        ],
        summary="Card ✓ · BLIK ✗",
    )
    body = render_review(data, Diff({}, ""))["body"]
    assert "- Decide whether to publish, payment is pending.\n" in body
    assert plain(body)


def test_no_retry_drops_a_visible_human_action():
    """Astra gate 8: 58 schema-valid decisions whose whole text does not
    fit beside them; every decision stays visible, the last one too."""
    decisions = [
        {
            "reason": f"Decide on policy {i} " + "and its wording " * 50 + "now."
            " " + "Then confirm the details with the owner " * 4 + "today.",
            "kind": "decision",
        }
        for i in range(57)
    ]
    decisions.append(
        {
            "reason": "Decide whether refunds are emailed "
            + "to donors " * 70
            + "now. Then tell support.",
            "kind": "decision",
        }
    )
    data = result(finding(), human_needed=decisions)
    validate_findings(data)
    review = render_review(data, Diff({}, ""))
    body = review["body"]
    assert len(json.dumps(review, ensure_ascii=False, separators=(",", ":"))) < 60_000
    assert "more items omitted" not in body
    human = body.split("### Findings")[0]
    assert all(f"- Decide on policy {i} and" in human for i in range(57))
    assert "- Decide whether refunds are emailed to donors" in human
    assert "#### Must fix" in body


def test_deploy_steps_never_push_out_human_items_that_fit():
    """Astra gate 9: 60 decisions that fit beside a finding stay visible
    when two deploy steps are added; deploy and collapsible parts shrink
    first."""
    decisions = [
        {
            "reason": f"Decide on policy {i:02} " + "and its wording " * 59 + "now.",
            "kind": "decision",
        }
        for i in range(60)
    ]
    deploy = [
        {"reason": f"Upgrade database {i} with the companion. " * 20, "kind": "deploy"}
        for i in range(2)
    ]
    alone = render_review(result(finding(), human_needed=decisions), Diff({}, ""))
    assert all(f"- Decide on policy {i:02} " in alone["body"] for i in range(60))
    review = render_review(
        result(finding(), human_needed=decisions + deploy), Diff({}, "")
    )
    body = review["body"]
    assert len(json.dumps(review, ensure_ascii=False, separators=(",", ":"))) < 60_000
    human = body.split("### Findings")[0].split("### Deploy")[0]
    assert all(f"- Decide on policy {i:02} " in human for i in range(60))
    assert "more items omitted" not in human


def test_a_human_bullet_that_fits_is_never_rewritten():
    """Astra gate 9: whitespace inside code survives."""
    reason = "Check that `message == 'Done.  Next'` is shown. It is new."
    body = render_review(
        result(human_needed=[{"reason": reason, "kind": "decision"}]), Diff({}, "")
    )["body"]
    human = body.split("### Findings")[0]
    assert "- Check that `message == 'Done.  Next'` is shown. It is new.\n" in human
    assert "Human review items in full" not in body


def test_a_cut_human_bullet_keeps_the_code_it_shows():
    reason = (
        "Check that `message == 'Done.  Next'` is shown. " + "It is new. " * 40
    ).strip()
    body = render_review(
        result(human_needed=[{"reason": reason, "kind": "decision"}]), Diff({}, "")
    )["body"]
    human = body.split("### Findings")[0]
    assert "`message == 'Done.  Next'`" in human
    assert "- Check that `message == 'Done.  Next'` is shown." in human


# --- Astra gate 10: human rows that fit stay whole; no cut inside code ---------


def test_a_cut_never_falls_inside_a_code_span():
    from columba.controller.render import _fit

    title = "Field " + "word " * 21 + "`x = a—b and c` is renamed"
    for limit in range(100, 150):
        out = _fit(title, limit)
        assert "a, b" not in out and ", b" not in out, limit
        assert out.count("`") % 2 == 0, limit


def test_findings_collapse_before_any_human_row_is_cut():
    """Astra gate 10: 60 decisions that fit alone stay whole beside 20
    findings; the findings list is collapsed first."""
    decisions = [
        {
            "reason": f"Decide on policy {i:02} " + "and its wording " * 59 + "now.",
            "kind": "decision",
        }
        for i in range(60)
    ]
    findings = [
        finding(
            level="must_fix" if i < 3 else "should_fix",
            title=f"Finding {i:02} " + "word " * 20 + "`x = a—b and c` is renamed",
            line=i + 1,
            what="w" * 900,
            why="y" * 900,
            fix="f" * 900,
        )
        for i in range(20)
    ]
    data = result(*findings, human_needed=decisions)
    validate_findings(data)
    review = render_review(data, Diff({}, ""))
    body = review["body"]
    assert len(json.dumps(review, ensure_ascii=False, separators=(",", ":"))) < 60_000
    human = body.split("### Findings")[0]
    assert all(f"- Decide on policy {i:02} " in human for i in range(60))
    assert "more items omitted" not in human
    assert "findings left out to fit GitHub's size limit" in body
    assert "a, b" not in body
