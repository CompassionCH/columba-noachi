"""Story 3.3: a new head reviewed from what changed since the last review."""

import json
from dataclasses import replace
from decimal import Decimal

import pytest

from columba import config
from columba.controller import delta
from columba.controller.github import GitHub
from columba.controller.state import State
from columba.controller.triage import (
    complete_coverage,
    fetch_triage,
    full_review,
    triage,
)
from columba.schemas import previous_review_head
from tests.conftest import BASE_CONFIG, orchestrator_instructions
from tests.test_triage import HEAD, PR

PREVIOUS = "e" * 40
COMPARE = f"/repos/acme/site/compare/{PREVIOUS}...{HEAD.head_sha}"


def file(path, additions=1, deletions=0, status="modified"):
    return {
        "filename": path,
        "status": status,
        "additions": additions,
        "deletions": deletions,
    }


PR_FILES = [
    file("sale/a.py", 40),
    file("sale/b.py", 10),
    file("stock/c.py", 30),
    file("crm/d.py", 20),
]


def previous_findings(**statuses):
    """Archived findings whose coverage gives each named area a status."""
    return {
        "schema_version": 3,
        "head_sha": PREVIOUS,
        "summary": "Summary",
        "findings": [],
        "coverage": [
            {"area": name, "status": status} for name, status in statuses.items()
        ],
    }


def test_compare_ahead_lists_the_files_since_the_previous_head(fake, cfg):
    fake.on("GET", COMPARE, {"status": "ahead", "files": [file("sale/a.py", 3)]})
    with fake.http() as http:
        found = delta.compare(GitHub(http, lambda: "t"), cfg, HEAD, PREVIOUS)
    assert list(found) == ["sale/a.py"]


@pytest.mark.parametrize(
    ("response", "reason"),
    [
        ({"status": "diverged", "files": []}, delta.HISTORY_REWRITTEN),
        ({"status": "behind", "files": []}, delta.HISTORY_REWRITTEN),
        (404, delta.PREVIOUS_UNAVAILABLE),
        ({"status": "ahead"}, delta.PREVIOUS_UNAVAILABLE),
        (
            {"status": "ahead", "files": [file("a.py", additions=None)]},
            delta.PREVIOUS_UNAVAILABLE,
        ),
        (
            {"status": "ahead", "files": [file(f"m/{i}.py") for i in range(300)]},
            delta.DELTA_TOO_LARGE,
        ),
    ],
)
def test_anything_but_ahead_is_a_full_review_with_its_reason(
    fake, cfg, response, reason
):
    fake.on("GET", COMPARE, response)
    with fake.http() as http:
        assert delta.compare(GitHub(http, lambda: "t"), cfg, HEAD, PREVIOUS) == reason


def test_a_delta_triage_prices_the_delta_and_fans_out_over_what_it_reviews(cfg):
    """D2, D4, D7: the delta is the PR's files the comparison also lists (a
    base-branch file merged in does not widen it); its lines and the delta
    base price it; an area the previous review left partial is reviewed
    afresh."""
    previous = delta.Previous(
        PREVIOUS, previous_findings(sale="reviewed", stock="partial", crm="reviewed")
    )
    compared = {
        "sale/a.py": file("sale/a.py", 4, 1),
        "base_only/x.py": file("base_only/x.py", 500),  # "Update branch"
    }
    cfg = replace(
        cfg, review=replace(cfg.review, fan_out_min_areas=2, delta_base_usd=0.25)
    )
    result = triage(PR_FILES, cfg, previous, compared)
    assert result.changed_lines == 100  # the PR's base...head, unchanged
    assert [f.path for f in result.delta_files] == ["sale/a.py"]
    assert result.delta_areas == ["sale"]
    assert result.previously_incomplete == ["stock"]
    # sale (5 delta lines) and stock (30, afresh) fan out into one child
    assert [child.areas for child in result.children] == [["sale", "stock"]]
    # story 7.2 D9: 0.25 delta base (in place of 0.50) + 0.002 * 5 + 0.30
    # per child
    assert result.estimate_usd == Decimal("0.56")
    data = result.to_json()
    assert data["previous"] == {
        "head_sha": PREVIOUS,
        "findings_path": "/review/previous/findings.json",
    }
    assert data["delta"] == {
        "files": [
            {"path": "sale/a.py", "status": "modified", "additions": 4, "deletions": 1}
        ],
        "changed_lines": 5,
        "areas": ["sale"],
        "previously_incomplete": ["stock"],
    }
    assert "full_review" not in data
    assert len(data["areas"]) == 3  # coverage still names every area


def test_a_small_delta_does_not_fan_out_and_costs_less_than_a_full_review(cfg):
    previous = delta.Previous(
        PREVIOUS, previous_findings(sale="reviewed", stock="reviewed", crm="reviewed")
    )
    cfg = replace(cfg, review=replace(cfg.review, delta_base_usd=0.25))
    full = triage(PR_FILES, cfg)
    small = triage(PR_FILES, cfg, previous, {"crm/d.py": file("crm/d.py", 2)})
    assert full.fan_out and not small.fan_out and small.children == []
    assert small.estimate_usd == Decimal("0.26")  # 0.25 + 0.004, rounded up
    assert small.estimate_usd < full.estimate_usd


def test_delta_plans_the_full_size_of_each_previously_incomplete_area(cfg):
    previous = delta.Previous(
        PREVIOUS,
        previous_findings(sale="partial", stock="not_reviewed", crm="reviewed"),
    )
    compared = {"sale/a.py": file("sale/a.py", 1)}
    cfg = replace(cfg, review=replace(cfg.review, fan_out_min_areas=2))
    found = triage(PR_FILES, cfg, previous, compared)

    assert found.delta_areas == ["sale"]
    assert found.previously_incomplete == ["sale", "stock"]
    assert [(child.areas, child.changed_lines) for child in found.children] == [
        (["sale"], 50),
        (["stock"], 30),
    ]


@pytest.mark.parametrize("files", [PR_FILES[:1], PR_FILES], ids=["single", "fan-out"])
def test_delta_estimate_is_capped_at_the_full_review_of_the_same_head(cfg, files):
    previous = delta.Previous(
        PREVIOUS, previous_findings(sale="reviewed", stock="reviewed", crm="reviewed")
    )
    full = triage(files, cfg)
    found = triage(files, cfg, previous, {item["filename"]: item for item in files})

    assert found.delta_files is not None
    assert found.estimate_usd == full.estimate_usd


def test_a_rewritten_history_is_a_full_review_that_names_the_previous_head(cfg):
    previous = delta.Previous(PREVIOUS, previous_findings(sale="reviewed"))
    result = triage(PR_FILES, cfg, previous, delta.HISTORY_REWRITTEN)
    assert result.estimate_usd == triage(PR_FILES, cfg).estimate_usd
    data = result.to_json()
    assert data["full_review"] == {
        "since": PREVIOUS,
        "reason": "history_rewritten",
        "findings_path": delta.PREVIOUS_FINDINGS,
    }
    assert previous_review_head(data) == PREVIOUS  # story 8.7 D4
    assert "previous" not in data and "delta" not in data
    assert delta.since(data) == delta.Since(PREVIOUS, "history_rewritten")
    assert "full_review" not in triage(PR_FILES, cfg).to_json()


def test_fetch_triage_compares_with_the_previous_head(fake, cfg):
    fake.on(
        "GET",
        PR,
        {"changed_files": 4, "head": {"sha": HEAD.head_sha}, "base": {"sha": "b" * 40}},
    )
    fake.on("GET", PR + "/files", PR_FILES)
    fake.on("GET", COMPARE, {"status": "ahead", "files": [file("crm/d.py", 2)]})
    previous = delta.Previous(PREVIOUS, previous_findings(crm="reviewed"))
    with fake.http() as http:
        reader = GitHub(http, lambda: "t")
        found = fetch_triage(reader, cfg, HEAD, previous)
        assert delta.since(found.to_json()) == delta.Since(PREVIOUS)
        assert not fake.calls("GET", COMPARE)[1:]
        fetch_triage(reader, cfg, HEAD)
    assert len(fake.calls("GET", COMPARE)) == 1  # no previous, no compare


class FakePublisher:
    def __init__(self, published, cfg=None):
        self.published = published
        self.cfg = cfg or config.parse(BASE_CONFIG)

    def published_findings(self, repo, pr, sha):
        return self.published.get(sha)


def test_the_previous_review_is_the_latest_published_head(tmp_path):
    """D1: done with a published review, the latest first; a done head with
    no published review (held) and an unfinished one do not count."""
    state = State(tmp_path / "state.sqlite3")
    rows = [
        ("1" * 40, "done", "2026-11-20T10:00:00"),
        ("2" * 40, "done", "2026-11-21T10:00:00"),
        ("3" * 40, "done", "2026-11-22T10:00:00"),  # held: nothing published
        ("4" * 40, "superseded", "2026-11-23T10:00:00"),
        (HEAD.head_sha, "queued", None),
    ]
    with state.db:
        for sha, job_state, finished in rows:
            state.db.execute(
                "INSERT INTO jobs (repo, pr, head_sha, base_sha, author, state,"
                " estimate_usd, changed_lines, triage_json, enqueued_at,"
                " finished_at) VALUES ('site', 12, ?, ?, 'dev', ?, 1, 1, '{}',"
                " '2026-11-20', ?)",
                (sha, "b" * 40, job_state, finished),
            )
    published = {"1" * 40: {"n": 1}, "2" * 40: {"n": 2}, "4" * 40: {"n": 4}}
    found = delta.previous_review(state, FakePublisher(published), HEAD)
    assert found == delta.Previous("2" * 40, {"n": 2})
    assert delta.previous_review(state, FakePublisher({}), HEAD) is None


def coverage_triage():
    return {
        "fan_out": True,
        "areas": [
            {"name": "sale", "files": ["sale/a.py"], "changed_lines": 5},
            {"name": "stock", "files": ["stock/c.py"], "changed_lines": 30},
            {"name": "crm", "files": ["crm/d.py"], "changed_lines": 20},
            {"name": "web", "files": ["web/e.py"], "changed_lines": 20},
        ],
        "delta": {"areas": ["sale"]},
    }


def test_untouched_reviewed_areas_carry_forward_and_the_rest_must_be_fresh():
    """D4b: crm was reviewed and the delta leaves it alone: carried with the
    controller's note. stock was partial and web never covered: not
    reviewed. sale is in the delta: the agent must report it."""
    previous = previous_findings(sale="reviewed", stock="partial", crm="reviewed")
    findings = {"coverage": [{"area": "sale", "status": "reviewed"}]}
    carried = delta.carry_coverage(findings, coverage_triage(), previous)
    completed = complete_coverage(carried, coverage_triage())
    assert completed["coverage"] == [
        {"area": "sale", "status": "reviewed"},
        {"area": "crm", "status": "reviewed", "note": "unchanged since eeeeeee"},
        {
            "area": "stock",
            "status": "not_reviewed",
            "note": "not reported by the review",
        },
        {"area": "web", "status": "not_reviewed", "note": "not reported by the review"},
    ]
    # an unreported delta area is never carried
    empty = delta.carry_coverage({"coverage": []}, coverage_triage(), previous)
    assert [entry["area"] for entry in empty["coverage"]] == ["crm"]
    # a full review carries nothing
    full = {**coverage_triage(), "delta": None}
    assert delta.carry_coverage(findings, full, previous) is findings


def test_an_area_reported_by_the_agent_is_not_carried():
    previous = previous_findings(crm="reviewed")
    findings = {"coverage": [{"area": "crm", "status": "partial", "note": "x"}]}
    assert delta.carry_coverage(findings, coverage_triage(), previous) is findings


def test_previous_status_takes_the_worst_entry_naming_the_area_or_its_files():
    findings = {
        "coverage": [
            {"area": "group", "areas": ["sale", "crm"], "status": "reviewed"},
            {"area": "x", "files": ["sale/a.py"], "status": "partial"},
        ]
    }
    assert delta.previous_status(findings, "sale", ["sale/a.py"]) == "partial"
    assert delta.previous_status(findings, "crm", ["crm/d.py"]) == "reviewed"
    assert delta.previous_status(findings, "web", ["web/e.py"]) is None


def test_since_reads_the_delta_or_the_full_review_from_the_triage():
    assert delta.since(None) is None and delta.since({}) is None
    assert delta.since({"previous": {"head_sha": PREVIOUS}}) == delta.Since(PREVIOUS)


def test_the_orchestrator_names_the_delta_keys_and_the_title_rule():
    """D4: the prompt names each triage key it uses, the three statuses and
    the verbatim title."""
    prompt = orchestrator_instructions()
    for key in (
        "previous",
        "delta",
        "previous.head_sha",
        "previous.findings_path",
        "delta.files",
        "delta.areas",
        "delta.previously_incomplete",
        "full_review",
        "rechecked",
        "fixed",
        "still_present",
        "not_applicable",
        "declined",
        "previous_review.declined",
        "previous_review.answers",
    ):
        assert f"`{key}`" in prompt, key
    assert delta.PREVIOUS_FINDINGS in prompt
    assert "character for character" in prompt


# -- story 7.2 D9: the delta session's estimate and previous/ ------------------


def test_a_delta_costs_its_base_in_place_of_the_full_base_capped_at_full(cfg):
    previous = delta.Previous(
        PREVIOUS, previous_findings(sale="reviewed", stock="reviewed", crm="reviewed")
    )
    assert cfg.review.delta_base_usd == 3.5  # the default
    full = triage(PR_FILES, cfg)
    small = triage(PR_FILES, cfg, previous, {"crm/d.py": file("crm/d.py", 2)})
    # 3.5 + 0.004 is above the full review (0.50 + 0.2 + children): capped
    assert small.estimate_usd == full.estimate_usd
    big = replace(cfg, spend=replace(cfg.spend, estimate_base_usd=5.0))
    found = triage(PR_FILES, big, previous, {"crm/d.py": file("crm/d.py", 2)})
    assert found.estimate_usd == Decimal("3.51")  # 3.5 + 0.004, rounded up
    assert "unfinished" not in found.to_json()["previous"]


def test_after_an_unfinished_review_the_delta_gets_the_full_estimate(cfg):
    previous = delta.Previous(
        PREVIOUS,
        previous_findings(sale="reviewed", stock="reviewed", crm="reviewed"),
        unfinished=True,
    )
    big = replace(cfg, spend=replace(cfg.spend, estimate_base_usd=5.0))
    full = triage(PR_FILES, big)
    found = triage(PR_FILES, big, previous, {"crm/d.py": file("crm/d.py", 2)})
    assert found.estimate_usd == full.estimate_usd
    assert found.to_json()["previous"] == {
        "head_sha": PREVIOUS,
        "findings_path": "/review/previous/findings.json",
        "unfinished": True,
    }


def _published_state(tmp_path):
    state = State(tmp_path / "state.sqlite3")
    with state.db:
        state.db.execute(
            "INSERT INTO jobs (repo, pr, head_sha, base_sha, author, state,"
            " estimate_usd, changed_lines, triage_json, enqueued_at,"
            " finished_at) VALUES ('site', 12, ?, ?, 'dev', 'done', 1, 1, '{}',"
            " '2026-11-20', '2026-11-21T10:00:00')",
            (PREVIOUS, "b" * 40),
        )
    return state


@pytest.mark.parametrize(
    ("stop", "wrap_up", "unfinished"),
    [("budget", None, True), (None, "time", True), (None, None, False)],
)
def test_the_previous_review_is_unfinished_when_its_archive_names_a_stop(
    tmp_path, stop, wrap_up, unfinished
):
    """A stop or a signalled wrap-up (as Publisher.archived_unfinished)."""
    cfg = config.parse({**BASE_CONFIG, "state_dir": str(tmp_path / "var")})
    archive = delta.archive_dir(cfg, "site", 12, PREVIOUS)
    assert archive == tmp_path / "var" / "dry-run" / "site" / "12" / PREVIOUS
    archive.mkdir(parents=True)
    (archive / "stop.json").write_text(json.dumps({"stop": stop, "wrap_up": wrap_up}))
    found = delta.previous_review(
        _published_state(tmp_path), FakePublisher({PREVIOUS: {"n": 1}}, cfg), HEAD
    )
    assert found == delta.Previous(PREVIOUS, {"n": 1}, unfinished=unfinished)


@pytest.mark.parametrize("count", [0, 2])
def test_a_previous_review_of_a_conflicting_head_counts_as_unfinished(tmp_path, count):
    """Story 8.1 D9: its archive has no stop, only the conflict."""
    cfg = config.parse({**BASE_CONFIG, "state_dir": str(tmp_path / "var")})
    archive = delta.archive_dir(cfg, "site", 12, PREVIOUS)
    archive.mkdir(parents=True)
    (archive / "stop.json").write_text(json.dumps({"stop": None, "wrap_up": None}))
    (archive / "base.json").write_text(json.dumps({"conflict_count": count}))
    found = delta.previous_review(
        _published_state(tmp_path), FakePublisher({PREVIOUS: {"n": 1}}, cfg), HEAD
    )
    assert found.unfinished is bool(count)


def test_previous_files_are_the_archived_notes_and_e2e_report_when_present(tmp_path):
    cfg = config.parse({**BASE_CONFIG, "state_dir": str(tmp_path / "var")})
    archive = delta.archive_dir(cfg, "site", 12, PREVIOUS)
    archive.mkdir(parents=True)
    (archive / "notes.json").write_text(json.dumps({"schema_version": 1}))
    (archive / "e2e.json").write_text("not json")
    assert delta.previous_files(cfg, "site", 12, PREVIOUS) == {
        "notes.json": {"schema_version": 1}
    }


def test_a_rerun_s_archive_is_read_for_previous_and_unfinished(tmp_path):
    """Gate O3: rerun n of a head is archived under `<sha>~r<n>` (7.6 D11):
    previous/'s files and the unfinished flag come from there, as the
    publisher's own directory."""
    from columba.controller.publisher import Publisher

    cfg = config.parse({**BASE_CONFIG, "state_dir": str(tmp_path / "var")})
    state = _published_state(tmp_path)
    with state.db:
        state.db.execute("UPDATE jobs SET reruns = 1 WHERE head_sha = ?", (PREVIOUS,))
    archive = delta.archive_dir(cfg, "site", 12, PREVIOUS, state)
    assert archive.name == f"{PREVIOUS}~r1"
    publisher = Publisher.__new__(Publisher)
    publisher.cfg, publisher._state = cfg, state
    publisher._artifact_dir = cfg.state_dir
    publisher._query = lambda sql, args: state.db.execute(sql, args).fetchone()
    assert publisher._findings_directory_of(("site", 12, PREVIOUS)) == archive
    rerun0 = delta.archive_dir(cfg, "site", 12, PREVIOUS)
    rerun0.mkdir(parents=True)
    (rerun0 / "stop.json").write_text(json.dumps({"stop": "budget", "wrap_up": None}))
    (rerun0 / "notes.json").write_text(json.dumps({"from": "rerun 0"}))
    archive.mkdir(parents=True)
    (archive / "stop.json").write_text(json.dumps({"stop": None, "wrap_up": None}))
    (archive / "notes.json").write_text(json.dumps({"from": "rerun 1"}))
    found = delta.previous_review(state, FakePublisher({PREVIOUS: {"n": 1}}, cfg), HEAD)
    assert found == delta.Previous(PREVIOUS, {"n": 1}, unfinished=False)
    assert delta.previous_files(cfg, "site", 12, PREVIOUS, state) == {
        "notes.json": {"from": "rerun 1"}
    }


# --- story 7.5 (C11): the delta session's deadline and target -------------------


def test_a_delta_session_gets_the_delta_deadline_and_target(cfg):
    from columba.controller.launcher import session_limits

    review = cfg.review
    full = (review.timeout_minutes, review.target_minutes)
    assert full == (120, 60)
    assert session_limits(cfg, None) == full
    assert session_limits(cfg, {"areas": []}) == full
    delta = {"previous": {"head_sha": "e" * 40}}
    assert session_limits(cfg, delta) == (60, 30)
    assert review.delta_target_minutes == 30
    # after an unfinished review, the full limits
    unfinished = {"previous": {"head_sha": "e" * 40, "unfinished": True}}
    assert session_limits(cfg, unfinished) == full
    # story 8.7 D4: a full review that is given its previous findings too
    rewritten = {"full_review": {"since": "e" * 40, "findings_path": "x"}}
    assert previous_review_head(rewritten) == "e" * 40
    assert session_limits(cfg, rewritten) == full


# --- story 8.7: the previous findings after a rewrite, what was declined ------


def test_a_rerun_or_an_older_triage_has_no_previous_findings(cfg):
    previous = delta.Previous(PREVIOUS, previous_findings(sale="reviewed"))
    data = triage(PR_FILES, cfg, previous, delta.HISTORY_REWRITTEN).to_json()
    assert previous_review_head(full_review(data, cfg)) is None
    del data["full_review"]["findings_path"]  # triaged before 8.7
    assert previous_review_head(data) is None
    assert delta.since(data) == delta.Since(PREVIOUS, "history_rewritten")


@pytest.mark.parametrize("unfinished", [True, False])
def test_a_rewritten_history_keeps_that_the_review_was_unfinished(cfg, unfinished):
    """Gate 8.7, 5."""
    findings = previous_findings(sale="reviewed")
    previous = delta.Previous(PREVIOUS, findings, unfinished=unfinished)
    data = triage(PR_FILES, cfg, previous, delta.HISTORY_REWRITTEN).to_json()
    assert data["full_review"].get("unfinished", False) is unfinished


def test_what_earlier_reviews_declined_is_told_until_raised_again(tmp_path):
    """D3: a declined finding is in one archive only; the reviews after it
    still know it, one review without `previous` in between included."""

    def archive(*raised, declined=()):
        items = [
            {"title": t, "path": "a.py", "status": "declined", "reason": f"why {t}"}
            for t in declined
        ]
        found = {"findings": [{"title": t} for t in raised]}
        if declined:
            items.append({"title": "Gone", "status": "fixed"})
            found["previous"] = {"head_sha": "0" * 40, "findings": items}
        return found

    state = State(tmp_path / "state.sqlite3")
    with state.db:
        for n in range(1, 4):
            state.db.execute(
                "INSERT INTO jobs (repo, pr, head_sha, base_sha, author, state,"
                " estimate_usd, changed_lines, triage_json, enqueued_at,"
                " finished_at) VALUES ('site', 12, ?, ?, 'dev', 'done', 1, 1, '{}',"
                " '2026-11-20', ?)",
                (str(n) * 40, "b" * 40, f"2026-11-2{n}T10:00:00"),
            )
    published = {
        "1" * 40: archive("X", declined=["Quiet", "Again"]),
        "2" * 40: archive("Again"),
        "3" * 40: archive(declined=["New"]),
    }
    assert delta.declined(state, FakePublisher(published), HEAD) == (
        {"title": "New", "path": "a.py", "reason": "why New"},
        {"title": "Quiet", "path": "a.py", "reason": "why Quiet"},
    )
    assert delta.declined(state, FakePublisher({}), HEAD) == ()
