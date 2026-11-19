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
