from columba.controller.diff import Diff


def test_right_side_lines_and_identifier_evidence():
    diff = Diff.from_files(
        [
            {
                "filename": "renamed.py",
                "patch": (
                    "@@ -5,3 +8,3 @@ description\n"
                    " context@example.test\n"
                    "-removed@example.test\n"
                    "+added@example.test\n"
                    "\\ No newline at end of file\n"
                    " last context\n"
                    "@@ -20 +20 @@\n"
                    "-before\n"
                    "+after"
                ),
            },
            {"filename": "binary.png"},
            {"filename": "gone.py", "patch": "@@ -1 +0,0 @@\n-deleted"},
        ]
    )

    assert diff.commentable("renamed.py", 8)
    assert diff.commentable("renamed.py", 10, 8)
    assert diff.commentable("renamed.py", 20)
    assert not diff.commentable("renamed.py", 20, 10)
    assert not diff.commentable("renamed.py", 8, 10)
    assert not diff.commentable("renamed.py", 11)
    assert not diff.commentable("binary.png", 1)
    assert not diff.commentable("gone.py", 1)
    assert diff.text.splitlines() == [
        "removed@example.test",
        "added@example.test",
        "before",
        "after",
        "deleted",
    ]


def test_a_git_diff_reads_like_githubs_patches():
    """Story 8.2 D6: content that looks like a header stays content."""
    diff = Diff.from_git(
        "diff --git a b.py a b.py\n"
        "index 1..2 100644\n"
        "--- a b.py\t\n"
        "+++ a b.py\t\n"
        "@@ -1,2 +1,3 @@ def f():\n"
        " one\n"
        "--- two\n"
        "+diff --git x y\n"
        "+@@ -1 +1 @@\n"
        "diff --git old.py new.py\n"
        "similarity index 100%\n"
        "rename from old.py\n"
        "rename to new.py\n"
        "diff --git logo.png logo.png\n"
        "Binary files logo.png and logo.png differ\n"
        "diff --git gone.py gone.py\n"
        "deleted file mode 100644\n"
        "--- gone.py\n"
        "+++ /dev/null\n"
        "@@ -1 +0,0 @@\n"
        "-bye\n"
    )
    assert diff.hunks == {"a b.py": (range(1, 4),)}
    assert diff.text.splitlines() == ["-- two", "diff --git x y", "@@ -1 +1 @@", "bye"]
    assert Diff.from_git("") == Diff({}, "")
