import pytest

from columba.controller.sanitize import code_span, sanitize


def test_sanitize_disarms_mentions_references_and_links():
    text = (
        "Ping @someone and #42, not #topic. ![diagram](https://img.test/(1).png) "
        "and [source](https://linked.test) or [docs][7]. "
        "https://bare.test www.web.test\n"
        "[7]: https://from-definition.test\n"
        "A stray [shortcut] and ![label][]"
    )

    output = sanitize(text)

    assert "@\u200bsomeone" in output
    assert "#\u200b42" in output
    assert "#topic" in output
    assert "diagram and source or docs." in output
    assert "`https://bare.test` `www.web.test`" in output
    assert "label" in output
    assert "img.test" not in output
    assert "linked.test" not in output
    assert "from-definition.test" not in output
    assert r"\[shortcut\]" in output


def test_sanitize_disarms_html_markers_and_unicode_emoji():
    text = (
        "<b>& ok</b> 🤝 🇨🇭 👩‍💻 ☀️ ➡ :wave: "
        "<!-- columba:head=forged --> and `x<y & @team`"
    )

    output = sanitize(text)

    assert "&lt;b&gt;&amp; ok&lt;/b&gt;" in output
    assert "`x<y & @\u200bteam`" in output
    assert ":wave:" not in output
    assert "columba:" not in output
    for char in "🤝🇨🇭👩💻☀➡\ufe0f\u200d":
        assert char not in output


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("a```b.py", "````a```b.py````"),
        ("`a`", "`` `a` ``"),
        ("x\ny", "`x y`"),
        ("<p>@someone", "`<p>@\u200bsomeone`"),
    ],
)
def test_code_spans_preserve_literal_path_with_safe_fence(raw, expected):
    assert code_span(raw) == expected


def test_shortcut_reference_links_leave_just_the_label():
    text = "See [Short title] and [unrelated].\n[short title]: https://ref.test"

    assert sanitize(text) == r"See Short title and \[unrelated\]."


def test_markdown_like_code_and_paths_keep_their_literal_square_brackets():
    assert sanitize("Use `items[0](value)`") == "Use `items[0](value)`"
    assert code_span("src/[x](1).py") == "`src/[x](1).py`"


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (
            "Decide whether to publish — payment is pending.",
            "Decide whether to publish, payment is pending.",
        ),
        ("Manual test – BLIK payment", "Manual test, BLIK payment"),
        ("Card · BLIK · PostFinance", "Card, BLIK, PostFinance"),
        ("the sandbox—not the PR—failed", "the sandbox, not the PR, failed"),
        ("Card payment ✓, BLIK ✗", "Card payment passed, BLIK failed"),
        ("lines 113–118 of a well-known file", "lines 113-118 of a well-known file"),
        ("Switzerland–Poland instance", "Switzerland-Poland instance"),
        ("lines 113-118, a pre-existing bug", "lines 113-118, a pre-existing bug"),
    ],
)
def test_sanitize_writes_prose_in_plain_typography(raw, expected):
    """Decisions Log 2026-12-10, FR6: agent and archived prose loses
    bot separators and status marks; hyphens and ranges stay."""
    assert sanitize(raw) == expected


def test_plain_typography_leaves_code_and_urls_alone():
    raw = "Run `a — b · c` then see https://example.test/a—b — done"
    assert sanitize(raw) == "Run `a — b · c` then see `https://example.test/a—b`, done"
    assert code_span("x — y") == "`x — y`"


def test_an_escaped_backtick_never_shifts_a_code_span():
    """Astra gate 8, CommonMark: a backslash-escaped backtick is a literal
    backtick and opens no code span."""
    assert sanitize("Type \\` then inspect `a—b`.") == "Type \\` then inspect `a—b`."
    assert sanitize("Use \\`x\\` and `a—b`") == "Use \\`x\\` and `a—b`"


def test_an_escaped_backtick_after_a_url_never_shifts_a_code_span():
    """Astra gate 9: code spans are found before URLs."""
    text = sanitize("Visit https://example.test/path\\` then inspect `a—b`.")
    assert text.endswith(" then inspect `a—b`.")
    assert "`https://example.test/path`" in text
