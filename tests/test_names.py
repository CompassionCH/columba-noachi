"""Story 8.3: a review that holds a name or an address of the copy is held.
Every person and address here is invented."""

from __future__ import annotations

import json
import logging
import stat
import subprocess
from pathlib import Path

import pytest

from columba import config
from columba.controller import environment, names
from columba.controller.eligibility import PullHead
from columba.controller.pg import Postgres
from columba.controller.state import State
from tests.conftest import BASE_CONFIG
from tests.test_pg import FakeDocker, rows

COPY, OTHER = "4711-aaaaaaaaaaaaaaaa", "4712-bbbbbbbbbbbbbbbb"
PEOPLE = ["Zélie Quartenoud", "Quartenoud Zélie", "Orsolya Łabędzka-Roth", "Wilhelmina"]
STREETS = ["Chemin des Orvets 14b", "Case postale 8812", "Case postale", "Orvets", "12"]


def server(people=PEOPLE, streets=STREETS, absent=()):
    """A fake columba-pg whose copy holds these values."""

    def answer(argv, stdin):
        if "information_schema.columns" in stdin:
            return (
                0,
                rows(
                    *(
                        (table, column, "character varying", "\\N", "YES")
                        for table, columns in names._COLUMNS.items()
                        for column in columns
                        if (table, column) not in absent
                    )
                ),
                "",
            )
        values = [("name", v) for v in people] + [("address", v) for v in streets]
        return 0, rows(*((kind, v.encode().hex()) for kind, v in values)), ""

    return FakeDocker(answer)


@pytest.fixture
def cfg(tmp_path):
    data = {**BASE_CONFIG, "state_dir": str(tmp_path / "var")}
    return config.parse(data, secrets_dir=str(tmp_path / "secrets"))


def build(cfg, identity=COPY, **kw):
    return names.build(cfg, Postgres(cfg, run=server(**kw)), "candidate", identity)


@pytest.fixture
def review(tmp_path):
    """A review directory whose first attempt was given COPY."""
    root = tmp_path / "review"
    root.mkdir()
    environment.record_secrets(root, 1, ["token"])
    environment.record_secrets(root, 1, ["password"], copy=COPY)
    return root


def head(base="b" * 40, sha="a" * 40, author="contributor"):
    return PullHead(
        repo="site",
        number=1,
        head_sha=sha,
        head_repo="org/site",
        head_ref="change",
        author=author,
        author_is_bot=False,
        base="18.0",
        base_sha=base,
        draft=False,
        title="Change",
    )


def check(cfg, review, pull=None):
    return names.CopyCheck(cfg, review, pull or head())


# -- the index ---------------------------------------------------------------


def test_the_index_holds_hashes_of_complete_names_and_numbered_lines(cfg):
    # a name of one word, a street without its number: not indexed (D1)
    assert build(cfg) == {"name": 3, "address": 2}

    directory = cfg.state_dir / "names"
    assert sorted(p.name for p in directory.iterdir()) == [f"{COPY}.json", "key"]
    for path in directory.iterdir():
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert stat.S_IMODE(directory.stat().st_mode) == 0o700
    text = (directory / f"{COPY}.json").read_text().casefold()
    assert "quartenoud" not in text and "orvets" not in text


@pytest.mark.parametrize(
    ("kw", "problem"),
    [
        ({"absent": [("compassion_child", "firstname")]}, "compassion_child.firstname"),
        ({"people": []}, "no person"),
    ],
)
def test_a_copy_the_index_would_miss_is_refused(cfg, kw, problem):
    with pytest.raises(names.NamesError, match=problem):
        build(cfg, **kw)
    assert names.names_problem(cfg, COPY) is not None


# -- the check ---------------------------------------------------------------


@pytest.mark.parametrize(
    "text",
    [
        "The page greets Zélie Quartenoud twice.",
        "The page greets QUARTENOUD, Zélie.",
        "The page greets Zelie Quartenoud.",  # the accent lost
        "The page greets Zélie Quartenoud.",  # decomposed
        "The page greets Zélie\nQuartenoud.",
        "The page greets **Zélie** _Quartenoud_'s child.",
        "zelie.quartenoud",
        "Orsolya Labedzka Roth",
        "Zé​lie Quartenoud",  # the renderer's zero-width space
        "Sent to Chemin des Orvets 14B, as stored.",
        "Sent to case postale 8812.",
    ],
)
def test_a_value_of_the_copy_holds_the_review(cfg, review, text):
    build(cfg)
    assert check(cfg, review).holds({"findings/0/title": text})


@pytest.mark.parametrize(
    "text",
    [
        "Zélie",
        "Quartenoud",
        "Wilhelmina",
        "Zélie and Quartenoud",
        "Zélie Quartenouds",
        "Azélie Quartenoud",
        "Chemin des Orvets",
        "Chemin des Orvets 14",
        "Case postale",
        "Case 8812",
    ],
)
def test_a_near_miss_does_not(cfg, review, text):
    build(cfg)
    assert not check(cfg, review).holds({"findings/0/title": text})


def test_the_log_names_the_kind_and_the_field_only(cfg, review, caplog):
    build(cfg)
    fields = {"e2e/cases/2/checked": "Chemin des Orvets 14b", "notes": "fine"}
    assert check(cfg, review).holds(fields)
    (record,) = [r for r in caplog.records if r.levelno == logging.ERROR]
    assert record.getMessage() == (
        "names check: address of the copy in e2e/cases/2/checked"
    )
    assert "orvets" not in caplog.text.casefold()


def test_what_is_public_already_does_not_hold(cfg, review):
    """D3: the base tree, the PR's changes, the commit authors, the PR's
    author and the fixtures' invented values."""
    base, sha = _mirror(cfg)
    build(
        cfg,
        people=[
            "Tree Person",
            "Diff Person",
            "Commit Author",
            "Login Name",
            "Ana Fixture",
            "Tree Diff",  # in two public texts, never as one phrase
            *PEOPLE,
        ],
    )
    copy = check(cfg, review, head(base, sha, author="login-name"))
    for text in (
        "`Tree Person` in the manifest",
        "`diff person` in the demo data",
        "as Commit Author wrote",
        "@login-name",
        "Ana Fixture",
    ):
        assert not copy.holds({"summary": text}), text
    assert copy.holds({"summary": "Tree Diff"})
    assert copy.holds({"summary": "Tree Person and Zélie Quartenoud"})


def _mirror(cfg):
    repo = cfg.state_dir / "mirrors" / "site.git"
    repo.mkdir(parents=True)

    def git(*args):
        done = subprocess.run(
            ["git", "-C", str(repo), *args], check=True, capture_output=True, text=True
        )
        return done.stdout.strip()

    git("init", "--quiet")
    shas = []
    for file, line in (("a.py", "author = 'Tree Person'"), ("b.py", "Diff\nPerson")):
        (repo / file).write_text(line + "\n")
        git("add", file)
        git(
            *("-c", "user.name=Commit Author", "-c", "user.email=c@example.org"),
            *("-c", "commit.gpgsign=false", "commit", "--quiet", "-m", "change"),
        )
        shas.append(git("rev-parse", "HEAD"))
    return shas


# -- fail closed (D4, D7) ----------------------------------------------------


def test_a_review_that_had_no_copy_needs_no_index(cfg, tmp_path):
    environment.record_secrets(tmp_path, 1, ["token"])
    assert not check(cfg, tmp_path).holds({"summary": "Zélie Quartenoud"})


def test_an_unknown_record_holds(cfg, review, tmp_path):
    build(cfg)
    path = review / "generated-secrets.json"
    assert not check(cfg, review).holds({"summary": "fine"})
    # a record begun before this check, also once resumed under it
    path.write_text(json.dumps({"attempts": {"1": ["token"]}}))
    environment.record_secrets(review, 2, ["token"], copy=COPY)
    assert check(cfg, review).holds({"summary": "fine"})
    path.unlink()
    assert check(cfg, review).holds({"summary": "fine"})


def _truncate(path: Path):
    path.write_text(path.read_text()[:-40])


@pytest.mark.parametrize("broken", ["missing", "truncated", "other", "key"])
def test_an_unusable_index_holds(cfg, review, broken, caplog):
    build(cfg)
    index = cfg.state_dir / "names" / f"{COPY}.json"
    if broken == "missing":
        index.unlink()
    elif broken == "truncated":
        _truncate(index)
    elif broken == "other":
        build(cfg, OTHER)
        index.write_bytes(index.with_name(f"{OTHER}.json").read_bytes())
    else:
        (cfg.state_dir / "names" / "key").write_bytes(b"another key")
    assert check(cfg, review).holds({"summary": "fine"})
    assert "result held" in caplog.text


def test_every_copy_of_every_attempt_is_checked(cfg, review):
    build(cfg)
    environment.record_secrets(review, 2, ["token"], copy=OTHER)
    assert check(cfg, review).holds({"summary": "fine"})  # OTHER's is missing
    build(cfg, OTHER, people=["Ysaline Broquet"])
    copy = check(cfg, review)
    assert not copy.holds({"summary": "fine"})
    assert copy.holds({"summary": "Ysaline Broquet"})
    assert copy.holds({"summary": "Zélie Quartenoud"})


# -- how long an index is kept (D5, D7) ----------------------------------------


def test_an_index_stays_while_a_review_needs_it(cfg, review):
    state = State(cfg.db_path)
    build(cfg)
    build(cfg, OTHER)
    with state.db:
        state.db.execute(
            "INSERT INTO templates (name, dataset, source, source_sha256, state,"
            " check_json, created_at, approved_at) VALUES ('tpl', 'anonymized',"
            " 'd', ?, 'approved', '{\"oid\": 4712}', 'now', 'now')",
            ("b" * 64,),
        )
        state.db.execute(
            "INSERT INTO jobs (repo, pr, head_sha, base_sha, author, state,"
            " estimate_usd, changed_lines, triage_json, enqueued_at, review_dir)"
            " VALUES ('site', 1, 'a', 'b', 'c', 'paused', 1, 1, '{}', 'now', ?)",
            (str(review),),
        )
    names.prune(cfg, state)
    assert names.names_problem(cfg, COPY) is None
    with state.db:
        state.db.execute("UPDATE jobs SET state = 'done'")
    names.prune(cfg, state)
    assert names.names_problem(cfg, COPY) is not None
    assert names.names_problem(cfg, OTHER) is None
