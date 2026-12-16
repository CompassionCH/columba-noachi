"""What people wrote about a PR, given to its review as data (story 8.7):
the description, and the team's answers in Columba's own review threads.

Anyone on the team may paste anything there, and the reviewer has a shell:
what a reader of the PR does not see (HTML comments, invisible characters)
is removed, and every text is bounded. What the review may do with an
answer is in the prompts, and `schemas.previous_findings_problems` refuses
what it may not."""

from __future__ import annotations

import json
import logging
import re
import unicodedata
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from columba import session
from columba.controller.render import inline_finding

log = logging.getLogger(__name__)

DESCRIPTION_CHARS = 8000
ANSWER_CHARS = 1000
ANSWERS_CHARS = 10_000  # all answers together
ANSWERS_MAX = 30
TITLE_CHARS = 240

_HTML_COMMENT = re.compile(r"<!--.*?(?:-->|\Z)", re.DOTALL)
_QUOTE = re.compile(r" {0,3}>")
_COMMAND = re.compile(r"\s*/columba(?:\s|$)", re.IGNORECASE)
_QUOTE_HTML = re.compile(
    r"(?P<code>(?<!`)(?P<ticks>`+)[^\n]*?(?P=ticks)(?!`))"
    r"""|<(?P<end>/)?blockquote(?=\s|>)(?:[^>"']|"[^"]*"|'[^']*')*>""",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class Inputs:
    """Taken once per review, at its first launch, and kept by every later
    attempt (D2)."""

    description: str | None = None  # None: a launch recorded before 8.7
    answers: tuple[dict[str, Any], ...] = ()
    declined: tuple[dict[str, Any], ...] = ()  # `delta.declined`


def _visible(text: str) -> str:
    text = _HTML_COMMENT.sub("", text.replace("\r\n", "\n"))
    return "".join(
        char
        for char in text
        if char in "\n\t" or unicodedata.category(char) not in ("Cc", "Cf", "Cs", "Co")
    ).strip()


def _cut(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    return f"{text[:limit].rstrip()} [cut by Columba: {len(text) - limit} more]"


def description(body: str) -> str:
    """D1: the PR's description, as a reader sees it, bounded."""
    return _cut(_visible(body), DESCRIPTION_CHARS)


def _without_html_quotes(text: str) -> str:
    kept = []
    depth = start = 0
    for tag in _QUOTE_HTML.finditer(text):
        if tag["code"]:
            continue
        if tag["end"]:
            if depth:
                depth -= 1
                if not depth:
                    start = tag.end()
        else:
            if not depth:
                kept.append(text[start : tag.start()])
            depth += 1
    if not depth:
        kept.append(text[start:])
    return "".join(kept)


def _own_words(body: str) -> str:
    """An answer without the text it quotes and its commands."""
    kept = []
    quoting = False
    for line in _without_html_quotes(_visible(body)).split("\n"):
        if marker := _QUOTE.match(line):
            quoting = bool(line[marker.end() :].strip())
            continue
        if not line.strip():
            quoting = False
        if not quoting and not _COMMAND.match(line):
            kept.append(line)
    return _cut("\n".join(kept).strip(), ANSWER_CHARS)


def answers(
    comments: Iterable[dict[str, Any]],
    *,
    ours: Callable[[dict[str, Any]], bool],
    titles: Mapping[int, str],
    previous: list[dict[str, Any]],
    roster: frozenset[str],
    author: str,
) -> tuple[dict[str, Any], ...]:
    """D2: what people on the roster replied in Columba's threads, by
    thread. `comments`: the PR's review comments; `ours`: one the App
    posted; `titles`: the previous review's findings by their thread (story
    8.6). For an older thread, match the posted comment to the previous
    findings when unambiguous, otherwise keep its first line as context.
    The threads of the previous findings come first, then the newest
    answers, until a limit is reached."""
    comments = list(comments)
    threads = {c["id"]: c for c in comments if not c.get("in_reply_to_id") and ours(c)}
    replies = []
    for comment in comments:
        thread = threads.get(comment.get("in_reply_to_id"))
        user = comment.get("user") or {}
        if (
            thread is None
            or user.get("type") != "User"
            or str(user.get("login")).lower() not in roster
        ):
            continue
        if text := _own_words(comment.get("body") or ""):
            replies.append((thread, comment, text))
    replies.sort(
        key=lambda r: (r[0]["id"] in titles, r[1]["created_at"], r[1]["id"]),
        reverse=True,
    )
    found: dict[int, dict[str, Any]] = {}
    room = ANSWERS_CHARS
    given = 0
    for thread, comment, text in replies[:ANSWERS_MAX]:
        if len(text) > room:
            break
        room -= len(text)
        given += 1
        title = titles.get(thread["id"])
        if title is None:
            matches = [item for item in previous if inline_finding(thread, [item])]
            if len(matches) == 1:
                title = matches[0]["title"]
        label = (
            {"finding": title}
            if title is not None
            else {
                "older_finding": _cut(
                    _visible(thread.get("body") or "").split("\n")[0].replace("**", ""),
                    TITLE_CHARS,
                )
            }
        )
        entry = found.setdefault(
            thread["id"],
            {**label, "path": thread.get("path"), "answers": []},
        )
        by_author = comment["user"]["login"].lower() == author.lower()
        entry["answers"].insert(
            0,
            {
                "from": "the PR's author" if by_author else "a colleague",
                "at": comment["created_at"],
                "text": text,
            },
        )
    if given < len(replies):
        log.info("%d of %d answers left out", len(replies) - given, len(replies))
    return tuple(found.values())


def recorded(root: Path) -> Inputs:
    """What the last launch in review directory `root` was given
    (controller-written, read-only to the container)."""

    def read(path: Path) -> Any:
        try:
            return json.loads(path.read_bytes())
        except (OSError, ValueError, RecursionError):
            return None

    job = read(root / "job.json")
    job = job if isinstance(job, dict) else {}
    return Inputs(
        job.get("description"),
        tuple(read(root / "previous" / session.ANSWERS) or ()),
        tuple(job.get("declined") or ()),
    )
