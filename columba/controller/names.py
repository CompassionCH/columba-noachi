"""Hold a review that names a person or an address of the copy (story 8.3).

FR9, ADR 0011: the review session reads a clone of the anonymized copy, and
what it wrote may be posted where anyone can read it. For each approved
template the controller keeps an index of keyed hashes of the copy's person
names and street lines (`build`), under `<state_dir>/names/`, with the key
beside it. A review records which templates it was given a clone of
(`environment.record_secrets`), and `CopyCheck` compares every string the
agent wrote, and the rendered texts, with the indexes of all of them.

The check fails closed: a record or an index that is missing, unreadable or
another template's holds the review. A value read from the copy, or a text
that matched one, is never written, logged or put in an exception.
"""

from __future__ import annotations

import hmac
import json
import logging
import os
import re
import secrets
import subprocess
import unicodedata
from collections.abc import Iterable, Iterator, Mapping
from contextlib import suppress
from functools import cached_property
from pathlib import Path
from typing import Any

from columba.config import Config
from columba.controller.eligibility import PullHead
from columba.controller.guard import Hit
from columba.controller.launcher import _git_env
from columba.controller.pg import Postgres, template_identity
from columba.controller.report import GENERATED_SECRETS
from columba.controller.retention import ENDED_STATES
from columba.controller.state import State
from columba.runner import fixtures

log = logging.getLogger(__name__)

DIRECTORY = "names"
KEY = "key"
NAME, ADDRESS = "name", "address"
_HASH_BYTES = 16

# -- normalization (D2) ----------------------------------------------------

_WORD = re.compile(r"[^\W_]+")
# Letters Unicode does not decompose into a base letter and an accent.
_LETTERS = str.maketrans(
    {"ł": "l", "ø": "o", "đ": "d", "ð": "d", "þ": "th", "æ": "ae", "œ": "oe", "ı": "i"}
)


def words(text: str) -> list[str]:
    """The words of `text`, the same for a value of the copy and for prose:
    compatibility form, case and accents folded, invisible characters (the
    renderer's zero-width spaces) dropped, and every other character a
    separator. Folding both sides matches an accent kept or lost."""
    if not text.isascii():
        text = unicodedata.normalize("NFKD", text).casefold()
        text = "".join(
            c
            for c in unicodedata.normalize("NFKD", text)
            if unicodedata.category(c) not in ("Mn", "Cf")
        ).translate(_LETTERS)
    return _WORD.findall(text.casefold())


def _is_name(value: list[str]) -> bool:
    return len(value) >= 2


def _is_address(value: list[str]) -> bool:
    """A street or a post box with its number, however short its name
    (`CP 12`, `B.P. 12`, `Au 3`). One letter and a number is no address:
    reviews number things that way."""
    letters = sum(len(w) for w in value if w.isalpha())
    return letters >= 2 and any(w[0].isdigit() for w in value)


# -- the index (D1) --------------------------------------------------------

_COLUMNS = {
    "res_partner": ("name", "firstname", "lastname", "is_company")
    + ("street", "street2", "street3"),
    "compassion_child": ("name", "firstname", "lastname", "preferred_name"),
}
# Each value as hex: whatever it holds, it is one field of one line.
_VALUES = """
SELECT DISTINCT kind, encode(convert_to(value, 'UTF8'), 'hex') FROM (
  SELECT 'name', unnest(ARRAY[name, firstname || ' ' || lastname,
                              lastname || ' ' || firstname])
    FROM res_partner WHERE is_company IS NOT TRUE
  UNION ALL
  SELECT 'name', unnest(ARRAY[name, firstname || ' ' || lastname,
                              lastname || ' ' || firstname,
                              preferred_name || ' ' || lastname,
                              lastname || ' ' || preferred_name])
    FROM compassion_child
  UNION ALL
  SELECT 'address', unnest(ARRAY[street, street2, street3]) FROM res_partner
) AS v (kind, value) WHERE value <> '';
"""


class NamesError(RuntimeError):
    """The index cannot be built or used. Never quotes a value."""


def _hash(key: bytes, value: Iterable[str]) -> str:
    return hmac.digest(key, " ".join(value).encode(), "sha256")[:_HASH_BYTES].hex()


def _seal(key: bytes, identity: str) -> str:
    """Ties an index to its template and to the key it was made with."""
    return hmac.digest(key, f"template:{identity}".encode(), "sha256").hex()


def _path(cfg: Config, identity: str) -> Path:
    return cfg.state_dir / DIRECTORY / f"{identity}.json"


def _key(cfg: Config) -> bytes:
    return (cfg.state_dir / DIRECTORY / KEY).read_bytes()


def _ensure_key(cfg: Config) -> bytes:
    """One random key for every index, made once, owner-only."""
    directory = cfg.state_dir / DIRECTORY
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    with suppress(FileExistsError):
        fd = os.open(directory / KEY, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as file:
            file.write(secrets.token_bytes(32))
    return _key(cfg)


def build(cfg: Config, pg: Postgres, db: str, identity: str) -> dict[str, int]:
    """Read the names and street lines of `db` and write the index of the
    template `identity`. Returns how many entries of each kind it holds."""
    wanted = [(table, column) for table in _COLUMNS for column in _COLUMNS[table]]
    missing = set(wanted) - set(pg.column_shapes(db, wanted))
    if missing:
        # a changed schema must not leave an index that finds nothing
        names = ", ".join(sorted(f"{t}.{c}" for t, c in missing))
        raise NamesError(f"the copy has no {names}")
    try:
        key = _ensure_key(cfg)
    except OSError as error:
        raise NamesError(f"key not written ({type(error).__name__})") from None
    kept = {NAME: _is_name, ADDRESS: _is_address}
    lengths: dict[str, set[int]] = {kind: set() for kind in kept}
    hashes: dict[str, set[str]] = {kind: set() for kind in kept}
    for kind, value in pg.psql(_VALUES, db=db, what="read the copy's names"):
        found = words(bytes.fromhex(value).decode())
        if kept[kind](found):
            lengths[kind].add(len(found))
            hashes[kind].add(_hash(key, found))
    if not hashes[NAME]:
        raise NamesError("the copy holds no person's name")
    data = {
        "seal": _seal(key, identity),
        "kinds": {
            kind: {"lengths": sorted(lengths[kind]), "hashes": sorted(hashes[kind])}
            for kind in kept
        },
    }
    path = _path(cfg, identity)
    tmp = path.with_suffix(".building")
    try:
        tmp.unlink(missing_ok=True)
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as file:
            json.dump(data, file)
        os.replace(tmp, path)
    except OSError as error:
        raise NamesError(f"index not written ({type(error).__name__})") from None
    return {kind: len(hashes[kind]) for kind in kept}


class Index:
    """The index of one template, read and checked; NamesError otherwise."""

    def __init__(self, cfg: Config, identity: str):
        try:
            self._key = _key(cfg)
            data = json.loads(_path(cfg, identity).read_text(encoding="utf-8"))
            sealed = hmac.compare_digest(data["seal"], _seal(self._key, identity))
            self._kinds = [
                (kind, entry["lengths"], frozenset(entry["hashes"]))
                for kind, entry in data["kinds"].items()
            ]
        except (OSError, ValueError, KeyError, TypeError, AttributeError) as error:
            raise NamesError(f"index unusable ({type(error).__name__})") from None
        if not sealed:
            raise NamesError("index of another template or key")

    def matches(self, text: str) -> Iterator[tuple[str, str]]:
        """(kind, matched words) for each run of words the index holds."""
        found = words(text)
        for kind, lengths, hashes in self._kinds:
            for length in lengths:
                for start in range(len(found) - length + 1):
                    run = found[start : start + length]
                    if _hash(self._key, run) in hashes:
                        yield kind, " ".join(run)


def names_problem(cfg: Config, identity: str) -> str | None:
    """Why the index of a template cannot be used, or None."""
    try:
        Index(cfg, identity)
    except NamesError as error:
        return str(error)
    return None


def prune(cfg: Config, state: State) -> None:
    """D5, D7: delete the indexes no approved template and no unfinished
    review needs. A review whose record cannot be read keeps them all."""
    keep = {
        template_identity(row)
        for row in state.db.execute("SELECT * FROM templates WHERE state = 'approved'")
    }
    for (review_dir,) in state.db.execute(
        "SELECT review_dir FROM jobs WHERE review_dir IS NOT NULL"
        " AND state NOT IN (?, ?, ?, ?)",
        ENDED_STATES,
    ):
        copies = copies_seen(Path(review_dir))
        if copies is None:
            return
        keep |= copies
    for path in (cfg.state_dir / DIRECTORY).glob("*.json"):
        if path.stem not in keep:
            path.unlink()


# -- the check (D3, D4, D7) ------------------------------------------------


def copies_seen(review_dir: Path) -> set[str] | None:
    """The templates the review was given a clone of, all attempts; None
    when unknown: the record is unreadable, or has no entry of the first
    attempt, lost with an earlier file (`environment.record_copy`)."""
    try:
        data = json.loads((review_dir / GENERATED_SECRETS).read_text("utf-8"))
        data["copies"]["1"]
        copies = {copy for copy in data["copies"].values() if copy is not None}
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return None
    return copies if all(isinstance(copy, str) for copy in copies) else None


def rendered_texts(payload: Mapping[str, Any]) -> dict[str, str]:
    """The texts of a review as GitHub gets them."""
    comments = payload.get("comments") or ()
    return {"review/body": payload["body"]} | {
        f"review/comments/{index}": comment["body"]
        for index, comment in enumerate(comments)
    }


class CopyCheck:
    """Whether a review of `head` in `review_dir` may hold a name or an
    address of a copy it has seen."""

    def __init__(self, cfg: Config, review_dir: Path, head: PullHead):
        self._cfg = cfg
        self._head = head
        self._indexes: list[Index] | None = None
        copies = copies_seen(review_dir)
        if copies is None:
            log.error("the copies this review has seen are unknown: result held")
            return
        try:
            self._indexes = [Index(cfg, copy) for copy in sorted(copies)]
        except NamesError as error:
            log.error("names check: %s: result held", error)

    def holds(self, fields: Mapping[str, str]) -> bool:
        if self._indexes is None:
            return True
        found = {
            (Hit(kind, field), run)
            for field, text in fields.items()
            for index in self._indexes
            for kind, run in index.matches(text)
        }
        hits = {hit for hit, run in found if f" {run} " not in self._public}
        for hit in sorted(hits, key=lambda h: (h.field, h.kind)):
            log.error("names check: %s of the copy in %s", hit.kind, hit.field)
        return bool(hits)

    @cached_property
    def _public(self) -> str:
        """What anyone can read already, as words: each file of the PR's
        base and head (so its diff too), each author and committer of its
        commits, the PR's author and the fixtures' invented names. Read only
        once something matched; what cannot be read exempts nothing."""
        head = self._head
        texts = [head.author, *fixtures.INVENTED_NAMES]
        for sha in (head.base_sha, head.head_sha):
            texts += self._files(sha)
        texts += self._git("log", "--format=%an%n%cn", head.head_sha).splitlines()
        # a sign no word holds: a phrase never spans two texts
        return f" {' | '.join(' '.join(words(text)) for text in texts)} "

    def _files(self, sha: str) -> list[str]:
        """The text of each file of a commit (`<file>NUL<line>` each line)."""
        files: dict[str, list[str]] = {}
        for line in self._git("grep", "-I", "-z", "-e", "", sha).split("\n"):
            name, _, text = line.partition("\0")
            files.setdefault(name, []).append(text)
        return ["\n".join(lines) for lines in files.values()]

    def _git(self, *args: str) -> str:
        state_dir = self._cfg.state_dir.resolve()
        mirror = state_dir / "mirrors" / f"{self._head.repo}.git"
        try:
            done = subprocess.run(
                ["git", "-C", str(mirror), *args],
                capture_output=True,
                timeout=300,
                env=_git_env(state_dir),
                check=True,
            )
        except (OSError, subprocess.SubprocessError) as error:
            log.warning("names check: git %s: %s", args[0], type(error).__name__)
            return ""
        return done.stdout.decode("utf-8", "replace")
