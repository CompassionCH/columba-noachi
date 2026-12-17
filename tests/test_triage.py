from dataclasses import replace
from decimal import Decimal

import httpx
import pytest

from columba.controller.eligibility import PullHead
from columba.controller.github import GitHub
from columba.controller.triage import (
    TriageIncomplete,
    complete_coverage,
    fetch_triage,
    triage,
)


def test_triage_sorts_files_and_areas_and_totals_renames_and_binary_files(cfg):
    files = [
        {"filename": "sale/z.png", "status": "added", "additions": 0, "deletions": 0},
        {"filename": "README.md", "status": "modified", "additions": 1, "deletions": 1},
        {
            "filename": "sale/a.py",
            "previous_filename": "old/a.py",
            "status": "renamed",
            "additions": 2,
            "deletions": 1,
        },
    ]
    cfg = replace(cfg, review=replace(cfg.review, large_change_lines=5))
    result = triage(files, cfg)
    assert result.changed_lines == 5
    assert result.estimate_usd == Decimal("0.51")
    assert not result.large
    data = result.to_json()
    assert [item["path"] for item in data["files"]] == [
        "README.md",
        "sale/a.py",
        "sale/z.png",
    ]
    assert data["files"][1] == {
        "path": "sale/a.py",
        "status": "renamed",
        "previous_path": "old/a.py",
        "additions": 2,
        "deletions": 1,
    }
    assert data["areas"] == [
        {"name": "(root)", "files": ["README.md"], "changed_lines": 2},
        {"name": "sale", "files": ["sale/a.py", "sale/z.png"], "changed_lines": 3},
    ]
    files[0]["additions"] = 1
    larger = triage(files, cfg)
    assert larger.large and larger.fan_out
    # 0.52 and one planned child (story 3.1)
    assert larger.estimate_usd == Decimal("0.82")


PR = "/repos/acme/site/pulls/12"
HEAD = PullHead(
    "site",
    12,
    "a" * 40,
    "acme/site",
    "feature",
    "dev",
    False,
    "18.0",
    "b" * 40,
    False,
    frozenset(),
    "Feature",
)


@pytest.mark.parametrize(
    ("scenario", "count", "expected_pages"),
    [
        ("complete", 3000, 30),
        ("too many", 3001, 0),
        ("head moved", 101, 2),
        ("base moved", 1, 0),
        ("page fails once", 101, 4),
        ("short list", 101, 2),
    ],
)
def test_fetch_triage_verifies_both_revisions_and_the_complete_list(
    fake, cfg, scenario, count, expected_pages
):
    revision = {
        "changed_files": count,
        "head": {"sha": HEAD.head_sha},
        "base": {"sha": HEAD.base_sha},
    }
    if scenario == "base moved":
        revision["base"]["sha"] = "d" * 40
    fake.on("GET", PR, revision)
    page_calls = 0

    def page(request):
        nonlocal page_calls
        page_calls += 1
        number = int(request.url.params.get("page", "1"))
        assert request.url.params["per_page"] == "100"
        if number == 2:
            if scenario == "head moved":
                revision["head"]["sha"] = "c" * 40
            if scenario == "page fails once" and page_calls == 2:
                return httpx.Response(503)
        start = (number - 1) * 100
        entries = [
            {
                "filename": f"site/{i:04}.py",
                "status": "added",
                "additions": 1,
                "deletions": 0,
            }
            for i in range(start, min(start + 100, count))
        ]
        headers = {}
        if start + 100 < count and scenario != "short list":
            url = request.url.copy_merge_params({"page": number + 1})
            headers["Link"] = f'<{url}>; rel="next"'
        return httpx.Response(200, json=entries, headers=headers)

    fake.on("GET", PR + "/files", page)
    with fake.http() as http:
        reader = GitHub(http, lambda: "test-token")
        if scenario in {"complete", "page fails once"}:
            assert fetch_triage(reader, cfg, HEAD).changed_lines == count
        else:
            with pytest.raises(TriageIncomplete, match=".+"):
                fetch_triage(reader, cfg, HEAD)
    assert page_calls == expected_pages
    if scenario == "complete":
        requests = fake.requests
        assert requests[0].url.path == requests[-1].url.path == PR
        assert len(fake.calls("GET", PR)) == 2


@pytest.mark.parametrize("scenario", ["overlap", "malformed error"])
@pytest.mark.parametrize("retry_succeeds", [True, False])
def test_fetch_triage_retries_overlapping_pages_and_non_object_http_errors(
    fake, cfg, scenario, retry_succeeds
):
    fake.on(
        "GET",
        PR,
        {
            "changed_files": 101,
            "head": {"sha": HEAD.head_sha},
            "base": {"sha": HEAD.base_sha},
        },
    )
    requests = []

    def page(request):
        page_number = int(request.url.params.get("page", "1"))
        requests.append(page_number)
        if page_number == 1:
            url = request.url.copy_merge_params({"page": 2})
            return httpx.Response(
                200,
                json=[file(i) for i in range(100)],
                headers={"Link": f'<{url}>; rel="next"'},
            )

        if retry_succeeds and requests.count(2) == 2:
            return httpx.Response(200, json=[file(100)])
        if scenario == "malformed error":
            return httpx.Response(503, json="temporarily unavailable")
        return httpx.Response(200, json=[file(99)])

    def file(index):
        return {
            "filename": f"site/{index}.py",
            "status": "added",
            "additions": 1,
            "deletions": 0,
        }

    fake.on("GET", PR + "/files", page)
    with fake.http() as http:
        reader = GitHub(http, lambda: "test-token")
        if retry_succeeds:
            assert fetch_triage(reader, cfg, HEAD).changed_lines == 101
        else:
            with pytest.raises(TriageIncomplete):
                fetch_triage(reader, cfg, HEAD)
    assert requests == [1, 2, 1, 2]


# --- story 3.1: fan-out, children and coverage -----------------------------------


def changed(lines_by_path):
    return [
        {"filename": path, "status": "modified", "additions": lines, "deletions": 0}
        for path, lines in lines_by_path.items()
    ]


def test_two_areas_do_not_fan_out_and_plan_no_child(cfg):
    result = triage(changed({"sale/a.py": 100, "crm/b.py": 100}), cfg)
    assert (result.fan_out, result.children) == (False, [])
    data = result.to_json()
    assert data["fan_out"] is False and data["children"] == []


def test_three_areas_fan_out_one_child_each_and_the_estimate_counts_them(cfg):
    cfg = replace(cfg, review=replace(cfg.review, estimate_per_child_usd=0.25))
    files = changed({"sale/a.py": 100, "crm/b.py": 100, "stock/c.py": 100})
    result = triage(files, cfg)
    assert result.fan_out and not result.large
    assert [child.areas for child in result.children] == [
        ["crm"],
        ["sale"],
        ["stock"],
    ]
    # base 0.50 + 300 lines x 0.002 + 3 children x 0.25
    assert result.estimate_usd == Decimal("1.85")
    assert result.to_json()["children"][0] == {"areas": ["crm"], "changed_lines": 100}


def test_a_large_change_of_one_area_fans_out_into_one_child(cfg):
    cfg = replace(cfg, review=replace(cfg.review, large_change_lines=50))
    result = triage(changed({"sale/a.py": 51}), cfg)
    assert result.large and result.fan_out
    assert [child.areas for child in result.children] == [["sale"]]


def test_fan_out_thresholds_come_from_the_config(cfg):
    files = changed({"sale/a.py": 100, "crm/b.py": 100})
    two = replace(cfg, review=replace(cfg.review, fan_out_min_areas=2))
    assert triage(files, two).fan_out
    four = replace(cfg, review=replace(cfg.review, fan_out_min_areas=4))
    three = files + changed({"stock/c.py": 9})
    assert not triage(three, four).fan_out


def test_small_areas_join_their_nearest_neighbour_by_path(cfg):
    files = changed(
        {
            "README.md": 2,  # (root): joins its only neighbour
            "crm_compassion/a.py": 200,
            "website_compassion/b.py": 200,
            "website_crm_request/c.py": 5,  # closer to website_compassion
            "zz_tools/d.py": 100,
        }
    )
    result = triage(files, cfg)
    assert [(child.areas, child.changed_lines) for child in result.children] == [
        (["(root)", "crm_compassion"], 202),
        (["website_compassion", "website_crm_request"], 205),
        (["zz_tools"], 100),
    ]


def test_tiny_areas_merge_until_one_child_has_enough_lines(cfg):
    files = changed({"a/x.py": 5, "b/x.py": 5, "c/x.py": 5, "README.md": 1})
    result = triage(files, cfg)
    assert result.fan_out
    assert [child.areas for child in result.children] == [["(root)", "a", "b", "c"]]
    assert result.children[0].changed_lines == 16


def test_min_lines_is_the_grouping_threshold(cfg):
    files = changed({"a/x.py": 10, "b/x.py": 10, "c/x.py": 10})
    low = replace(cfg, review=replace(cfg.review, fan_out_min_lines=10))
    assert len(triage(files, low).children) == 3
    high = replace(cfg, review=replace(cfg.review, fan_out_min_lines=11))
    assert [c.areas for c in triage(files, high).children] == [["a", "b", "c"]]


TRIAGE = {
    "areas": [
        {"name": "(root)", "files": ["README.md"], "changed_lines": 2},
        {"name": "crm", "files": ["crm/a.py", "crm/b.py"], "changed_lines": 50},
        {"name": "sale", "files": ["sale/c.py"], "changed_lines": 50},
        {"name": "stock", "files": ["stock/d.py"], "changed_lines": 50},
    ]
}


def findings_with(*coverage):
    return {
        "schema_version": 2,
        "head_sha": "a" * 40,
        "summary": "Summary",
        "findings": [],
        "coverage": list(coverage),
    }


def test_a_triage_area_missing_from_coverage_is_added_as_not_reviewed():
    from columba.schemas import validate_findings

    findings = findings_with(
        {"area": "crm", "status": "reviewed"},
        # a group entry names its areas
        {"area": "small ones", "areas": ["(root)", "sale"], "status": "reviewed"},
    )
    completed = complete_coverage(findings, TRIAGE)
    assert completed["coverage"][:2] == findings["coverage"]
    assert completed["coverage"][2:] == [
        {
            "area": "stock",
            "status": "not_reviewed",
            "note": "not reported by the review",
        }
    ]
    assert len(findings["coverage"]) == 2  # the frozen findings are not changed
    validate_findings(completed)


def test_an_area_reported_by_one_of_its_files_or_fully_named_is_complete():
    findings = findings_with(
        {"area": "Sales flow", "files": ["sale/c.py"], "status": "partial"},
        {"area": "(root)", "status": "reviewed"},
        {"area": "crm", "status": "reviewed"},
        {"area": "stock", "status": "not_reviewed", "note": "out of time"},
    )
    assert complete_coverage(findings, TRIAGE) is findings


def test_a_fanned_out_review_must_name_each_area_a_file_is_not_enough():
    findings = findings_with(
        {"area": "crm", "status": "reviewed"},
        {"area": "sale", "status": "reviewed", "files": ["stock/d.py"]},
        {"area": "(root)", "status": "reviewed"},
    )
    completed = complete_coverage(findings, {**TRIAGE, "fan_out": True})
    assert completed["coverage"][3:] == [
        {
            "area": "stock",
            "status": "not_reviewed",
            "note": "not reported by the review",
        }
    ]
    # without fan-out the listed file still counts
    assert complete_coverage(findings, {**TRIAGE, "fan_out": False}) is findings


def test_coverage_completion_without_triage_areas_changes_nothing():
    findings = findings_with({"area": "anything", "status": "reviewed"})
    assert complete_coverage(findings, {}) is findings


# Story 5.4 D2: the tests the PR changes


def pr_file(path, status="modified", previous=None):
    file = {"filename": path, "status": status, "additions": 1, "deletions": 0}
    if previous is not None:
        file["previous_filename"] = previous
    return file


def test_tests_changed_lists_python_tests_and_js_tours_with_their_status(cfg):
    files = [
        pr_file("my_site/tests/test_flow.py", "added"),
        pr_file("my_site/tests/common/helpers.py"),
        pr_file("my_site/static/tests/tours/flow.js", "removed"),
        pr_file("my_site/static/src/js/tours/donate.js", "renamed", "old/x.js"),
        pr_file("my_site/static/src/tours/pay.js", "changed"),
        pr_file("my_site/static/src/js/widget.js"),
        pr_file("my_site/models/tests.py"),
        pr_file("my_site/static/tests/data.json"),
        pr_file("tests/test_root.py"),
    ]
    data = triage(files, cfg).to_json()
    assert data["tests_changed"] == [
        {
            "path": "my_site/static/src/js/tours/donate.js",
            "module": "my_site",
            "status": "modified",
            "previous_path": "old/x.js",
        },
        {
            "path": "my_site/static/src/tours/pay.js",
            "module": "my_site",
            "status": "modified",
        },
        {
            "path": "my_site/static/tests/tours/flow.js",
            "module": "my_site",
            "status": "deleted",
        },
        {
            "path": "my_site/tests/common/helpers.py",
            "module": "my_site",
            "status": "modified",
        },
        {"path": "my_site/tests/test_flow.py", "module": "my_site", "status": "added"},
    ]
    assert "tests_changed_more" not in data


def test_tests_changed_stops_at_fifty_and_counts_the_rest(cfg):
    files = [pr_file(f"m/tests/test_{i:03}.py") for i in range(53)]
    data = triage(files, cfg).to_json()
    assert len(data["tests_changed"]) == 50
    assert data["tests_changed"][-1]["path"] == "m/tests/test_049.py"
    assert data["tests_changed_more"] == 3


def test_a_full_review_drops_the_delta_and_prices_every_area(cfg):
    """Story 7.6 D11: a rerun's triage is the full review's."""
    from columba.controller.triage import full_review

    full = triage([pr_file("a/x.py"), pr_file("b/y.py")], cfg).to_json()
    delta = {
        **full,
        "estimate_usd": 0.01,
        "fan_out": False,
        "previous": {"head_sha": "c" * 40, "findings_path": "x"},
        "delta": {
            "files": [],
            "changed_lines": 0,
            "areas": [],
            "previously_incomplete": [],
        },
        "full_review": {"since": "c" * 40, "reason": None},
    }
    assert full_review(delta, cfg) == full
