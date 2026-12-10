"""Render untrusted strings without GitHub mentions, links, or raw HTML."""

from __future__ import annotations

import re
from html import escape

ZERO_WIDTH = "\u200b"
MARKER = re.compile(r"<!--\s*columba:.*?(?:-->|$)", re.DOTALL)
REFERENCE = re.compile(r"^[ \t]*\[((?:\\.|[^\\\]\n])+)\]:[^\n]*", re.MULTILINE)
SHORTCODE = re.compile(r"(?<=:)(?=[a-zA-Z0-9_+-]+:)")
BACKTICKS = re.compile(r"`+")
MARKDOWN = re.compile(r"([\\*_\[\]~|`])")
BLOCK = re.compile(r"^(?:([#=+\-])|([0-9]{1,9})([.)])(?= ))")

# Unicode 18.0 Extended_Pictographic, plus emoji sequence components.
EMOJI = re.compile(
    r"(?:[\u00a9\u00ae\u203c\u2049\u2122\u2139\u2194-\u2199\u21a9-\u21aa"
    r"\u231a-\u231b\u2328\u23cf\u23e9-\u23f3\u23f8-\u23fa\u24c2\u25aa-\u25ab"
    r"\u25b6\u25c0\u25fb-\u25fe\u2600-\u2604\u260e\u2611\u2614-\u2615\u2618"
    r"\u261d\u2620\u2622-\u2623\u2626\u262a\u262e-\u262f\u2638-\u263a\u2640"
    r"\u2642\u2648-\u2653\u265f-\u2660\u2663\u2665-\u2666\u2668\u267b"
    r"\u267e-\u267f\u2692-\u2697\u2699\u269b-\u269c\u26a0-\u26a1\u26a7"
    r"\u26aa-\u26ab\u26b0-\u26b1\u26bd-\u26be\u26c4-\u26c5\u26c8\u26ce-\u26cf"
    r"\u26d1\u26d3-\u26d4\u26e9-\u26ea\u26f0-\u26f5\u26f7-\u26fa\u26fd\u2702"
    r"\u2705\u2708-\u270d\u270f\u2712\u2714\u2716\u271d\u2721\u2728"
    r"\u2733-\u2734\u2744\u2747\u274c\u274e\u2753-\u2755\u2757\u2763-\u2764"
    r"\u2795-\u2797\u27a1\u27b0\u27bf\u2934-\u2935\u2b05-\u2b07\u2b1b-\u2b1c"
    r"\u2b50\u2b55\u3030\u303d\u3297\u3299\U0001f004\U0001f02c-\U0001f02f"
    r"\U0001f094-\U0001f09f\U0001f0af-\U0001f0b0\U0001f0c0"
    r"\U0001f0cf-\U0001f0d0\U0001f0f6-\U0001f0ff\U0001f170-\U0001f171"
    r"\U0001f17e-\U0001f17f\U0001f18e\U0001f191-\U0001f19a"
    r"\U0001f1af-\U0001f1e5\U0001f201-\U0001f20f\U0001f21a\U0001f22f"
    r"\U0001f232-\U0001f23a\U0001f23c-\U0001f23f\U0001f249-\U0001f25f"
    r"\U0001f266-\U0001f321\U0001f324-\U0001f393\U0001f396-\U0001f397"
    r"\U0001f399-\U0001f39b\U0001f39e-\U0001f3f0\U0001f3f3-\U0001f3f5"
    r"\U0001f3f7-\U0001f3fa\U0001f400-\U0001f4fd\U0001f4ff-\U0001f53d"
    r"\U0001f549-\U0001f54e\U0001f550-\U0001f567\U0001f56f-\U0001f570"
    r"\U0001f573-\U0001f57a\U0001f587\U0001f58a-\U0001f58d\U0001f590"
    r"\U0001f595-\U0001f596\U0001f5a4-\U0001f5a5\U0001f5a8"
    r"\U0001f5b1-\U0001f5b2\U0001f5bc\U0001f5c2-\U0001f5c4"
    r"\U0001f5d1-\U0001f5d3\U0001f5dc-\U0001f5de\U0001f5e1\U0001f5e3\U0001f5e8"
    r"\U0001f5ef\U0001f5f3\U0001f5fa-\U0001f64f\U0001f680-\U0001f6c5"
    r"\U0001f6cb-\U0001f6d2\U0001f6d5-\U0001f6e5\U0001f6e9"
    r"\U0001f6eb-\U0001f6f0\U0001f6f3-\U0001f6ff\U0001f7dc-\U0001f7f0"
    r"\U0001f80c-\U0001f80f\U0001f848-\U0001f84f\U0001f85a-\U0001f85f"
    r"\U0001f888-\U0001f88f\U0001f8ae-\U0001f8af\U0001f8bc-\U0001f8bf"
    r"\U0001f8c2-\U0001f8cf\U0001f8d9-\U0001f8ff\U0001f90c-\U0001f93a"
    r"\U0001f93c-\U0001f945\U0001f947-\U0001f9ff\U0001fa58-\U0001fa5f"
    r"\U0001fa6e-\U0001faff\U0001fc00-\U0001fffd"
    r"\U0001f3fb-\U0001f3ff\U000e0020-\U000e007f]"
    r"|[\U0001f1e6-\U0001f1ff]{2}|[#*0-9]\ufe0f?\u20e3)[\ufe0e\ufe0f\u200d]*"
    r"|\ufe0f"
)
INVALID_TEXT = re.compile(r"[\x00\ud800-\udfff]")


def _bracket_pairs(text: str) -> dict[int, int]:
    stacks: dict[str, list[int]] = {"[": [], "(": []}
    opening = {"]": "[", ")": "("}
    pairs = {}
    escaped = False
    for index, char in enumerate(text):
        if escaped:
            escaped = False
        elif char == "\\":
            escaped = True
        elif char in stacks:
            stacks[char].append(index)
        elif char in opening and (stack := stacks[opening[char]]):
            pairs[stack.pop()] = index
    return pairs


def _reference_key(label: str) -> str:
    return " ".join(label.split()).casefold()


def _link_labels(text: str) -> str:
    references = {_reference_key(match[1]) for match in REFERENCE.finditer(text)}
    text = REFERENCE.sub("", text)
    pairs = _bracket_pairs(text)
    code_ends = {start: end for start, _, _, end in code_spans(text)}
    skip = {}
    output = []
    index = 0
    while index < len(text):
        char = text[index]
        if index in skip:
            index = skip[index]
            continue
        if (end := code_ends.get(index)) is not None:
            output.append(text[index:end])
            index = end
            continue
        if char == "\\" and index + 1 < len(text):
            output.append(text[index : index + 2])
            index += 2
            continue
        image = text.startswith("![", index)
        opening = index + int(image)
        closing = pairs.get(opening) if text[opening : opening + 1] == "[" else None
        if closing is not None:
            suffix = closing + 1
            destination = pairs.get(suffix)
            shortcut = (
                references and _reference_key(text[opening + 1 : closing]) in references
            )
            if image or destination is not None or shortcut:
                skip[closing] = destination + 1 if destination is not None else suffix
                index = opening + 1
                continue
        output.append(char)
        index += 1
    return "".join(output)


def plain_text(text: str, *, strip_links: bool = True) -> str:
    """Remove markup and non-text elements before Markdown escaping."""
    text = MARKER.sub("", text)
    if strip_links and "[" in text:
        text = _link_labels(text)
    text = MARKER.sub("", EMOJI.sub("", text))
    text = INVALID_TEXT.sub("\ufffd", text)
    return " ".join(text.splitlines())


def _neutralize(text: str) -> str:
    text = text.replace("@", f"@{ZERO_WIDTH}")
    text = re.sub(r"#(?=\d)", f"#{ZERO_WIDTH}", text)
    return SHORTCODE.sub(ZERO_WIDTH, text)


def _code(text: str, *, table: bool) -> str:
    if not text:
        return ""
    if table:
        text = text.replace("|", r"\|")
    fence = "`" * (1 + max((len(m[0]) for m in BACKTICKS.finditer(text)), default=0))
    if text.strip() and (
        text.startswith("`") or text.endswith("`") or text[0] == text[-1] == " "
    ):
        text = f" {text} "
    return f"{fence}{text}{fence}"


def code_span(text: str, *, table: bool = False) -> str:
    return _code(_neutralize(plain_text(text, strip_links=False)), table=table)


# Decisions Log 2026-12-10 (FR6): prose is published in plain typography.
# A dash between digits or letters is a range or a compound and becomes a
# hyphen; a dash or middle dot used as a separator becomes a comma; a check
# or cross mark becomes the word. Code spans and URLs are not prose.
STATUS_MARKS = {"\u2713": "passed", "\u2717": "failed"}
_JOINING_DASH = re.compile(r"(?<=[^\W_])[\u2013\u2014](?=[^\W_])")
_SEPARATOR = re.compile(r"\s*(?:[\u2013\u2014]+|\u00b7)\s*")
_COMMAS = re.compile(r"(?:\s*,)+")


def _joining_dash(match: re.Match[str]) -> str:
    """113–118 and Switzerland–Poland take a hyphen; word—word a comma."""
    after_digit = match.string[match.start() - 1].isdigit()
    return "-" if after_digit or match[0] == "\u2013" else ", "


def plain_typography(text: str) -> str:
    for mark, word in STATUS_MARKS.items():
        text = text.replace(mark, word)
    text = _JOINING_DASH.sub(_joining_dash, text)
    if not _SEPARATOR.search(text):
        return text
    text = _SEPARATOR.sub(", ", text)
    return _COMMAS.sub(",", text)


def _literal(text: str) -> str:
    return MARKDOWN.sub(r"\\\1", escape(plain_typography(text), quote=False))


_SPECIAL = re.compile(r"[\\`]")
_PROSE_TOKEN = re.compile(
    r"\\.|(?:https?://|www\.)[^\s<>`\\]+", re.IGNORECASE | re.DOTALL
)
URL = re.compile(r"(?:https?://|www\.)[^\s<>`\\]+", re.IGNORECASE)


def code_spans(text: str) -> list[tuple[int, int, int, int]]:
    """The code spans of `text` by CommonMark's rules, each as (opening
    fence start, content start, content end, closing fence end): outside
    code a backslash escapes the next character, so an escaped backtick
    opens nothing; a run of backticks opens a span closed by the next run
    of exactly as many; a run without one is literal (Astra gates 8, 9)."""
    spans = []
    index, size = 0, len(text)
    while (special := _SPECIAL.search(text, index)) is not None:
        index = special.start()
        if text[index] == "\\":
            index += 2
            continue
        run_end = index
        while run_end < size and text[run_end] == "`":
            run_end += 1
        closing = next(
            (
                run
                for run in BACKTICKS.finditer(text, run_end)
                if len(run[0]) == run_end - index
            ),
            None,
        )
        if closing is None:
            index = run_end
            continue
        spans.append((index, run_end, closing.start(), closing.end()))
        index = closing.end()
    return spans


def sanitize(text: str, *, block: bool = False, table: bool = False) -> str:
    """Untrusted text as safe Markdown. Code spans are found first, over
    the whole text (`code_spans`); URLs only in the prose between them."""
    text = _neutralize(plain_text(text)).strip()
    output: list[str] = []

    def code(content: str) -> None:
        if output and output[-1].endswith("`"):
            output.append(ZERO_WIDTH)
        output.append(_code(content, table=table))

    def prose(segment: str) -> None:
        index = 0
        for match in _PROSE_TOKEN.finditer(segment):
            if match[0].startswith("\\") and match[0] != "\\`":
                continue  # an escaped character other than a backtick: prose
            if match.start() > index:
                output.append(_literal(segment[index : match.start()]))
            if match[0] == "\\`":  # an escaped backtick
                output.append("\\`")
            else:
                code(match[0])
            index = match.end()
        if index < len(segment):
            output.append(_literal(segment[index:]))

    index = 0
    for start, content_start, content_end, end in code_spans(text):
        prose(text[index:start])
        content = text[content_start:content_end]
        if content.startswith(" ") and content.endswith(" ") and content.strip():
            content = content[1:-1]
        code(content)
        index = end
    prose(text[index:])
    result = "".join(output)
    if block and (match := BLOCK.match(result)):
        escape_at = match.start(3) if match[3] else 0
        result = result[:escape_at] + "\\" + result[escape_at:]
    return result
