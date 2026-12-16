import pytest

from columba.controller.guard import Hit, scan


@pytest.mark.parametrize(
    ("kind", "value"),
    [
        ("email", "someone@private.test"),
        ("email", "someone@private.xn--80asehdb"),
        ("email", '"first last"@private.test'),
        ("iban", "CH93 0076 2011 6238 5295 7"),
        ("iban", "GB82WEST12345698765432"),
        ("phone", "+41 (79) 123-45.67"),
        ("phone", "+41 [79] 123-45.67"),
        ("phone", "079 123 45 67"),
        ("phone", "0791234567"),
    ],
)
def test_identifiers_need_verbatim_diff_evidence(kind, value):
    fields = {"findings/0/why": f"The result contains {value}."}
    hit = Hit(kind, "findings/0/why")

    assert scan(fields, diff_text="", secrets=()) == [hit]
    assert scan(fields, diff_text=f"only this line includes {value}", secrets=()) == []
    assert value not in repr(hit)


def test_invalid_checksums_and_allowed_domains():
    fields = {"summary": "CH94 0076 2011 6238 5295 7 and editor@EXAMPLE.COM."}

    assert scan(fields, diff_text="", secrets=()) == []
    assert scan(fields, diff_text="", secrets=(), allowed_email_domains=()) == [
        Hit("email", "summary")
    ]


@pytest.mark.parametrize(
    "value",
    [
        "ghs_fictional",
        "ghp_fictional",
        "gho_fictional",
        "ghu_fictional",
        "github_pat_fictional",
        "sk-ant-fictional",
        "-----BEGIN OPENSSH PRIVATE KEY-----",
        "synthetic exact secret",
    ],
)
def test_credentials_hold_even_if_in_the_diff(value):
    fields = {"coverage/0/files/2": f"prefix/{value}/suffix"}

    assert scan(fields, diff_text=value, secrets=("synthetic exact secret",)) == [
        Hit("credential", "coverage/0/files/2")
    ]


@pytest.mark.parametrize(
    "value",
    [
        '`@api.depends("name")` now decorates `_deadline_passed`',
        "the `@api.model` decorator and `@api.constrains`",
        "a decorator like -@api.onchange in prose",
    ],
)
def test_odoo_decorators_in_code_spans_are_not_emails(value):
    # run 5 on compassion-website#456 (2026-11-26): a finding quoting
    # `@api.depends` was held as an e-mail address.
    assert scan({"findings/0/title": value}, diff_text="", secrets=()) == []


# --- story 7.6 D8: a live result's prose and generated secrets ------------------


def _live(tmp_path, secret_attempts):
    import json as _json

    from tests.test_report import Collected

    c = Collected(tmp_path)
    (c.root / "generated-secrets.json").write_text(
        _json.dumps({"attempts": secret_attempts, "copies": {"1": None}})
    )
    return c


@pytest.mark.parametrize("attempt", ["1", "2"])
def test_a_generated_password_in_an_e2e_sentence_holds_the_result(
    cfg, tmp_path, attempt
):
    from columba.controller.diff import Diff
    from columba.controller.publisher import guard_hits

    password = "Zq8-vT3r-Kp2w-Lm9x"
    attempts = {"1": [password if attempt == "1" else "other-1"]}
    if attempt == "2":
        attempts["2"] = [password]
    c = _live(tmp_path, attempts)
    report = c.load()
    clean = guard_hits(
        cfg, report.findings, Diff.from_files([]), report.secrets, report.prose()
    )
    assert not clean
    c.case("E1", checked=f"Logged in as admin with {password} and ran the tests.")
    report = c.load()
    assert guard_hits(
        cfg, report.findings, Diff.from_files([]), report.secrets, report.prose()
    )


def test_a_secret_in_the_notes_holds_the_result(cfg, tmp_path):
    from columba.controller.diff import Diff
    from columba.controller.publisher import guard_hits

    c = _live(tmp_path, {"1": ["s3cret-role-pw"]})
    c.edit("notes.json", lambda n: n["left"][0].update(why="PGPASSWORD=s3cret-role-pw"))
    report = c.load()
    assert guard_hits(
        cfg, report.findings, Diff.from_files([]), report.secrets, report.prose()
    )
