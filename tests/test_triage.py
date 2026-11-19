from dataclasses import replace
from decimal import Decimal

import httpx
import pytest

from columba.controller.eligibility import PullHead
from columba.controller.github import GitHub
from columba.controller.triage import TriageIncomplete, fetch_triage, triage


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
    assert larger.estimate_usd == Decimal("0.52")
    assert larger.large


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
