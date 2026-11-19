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
