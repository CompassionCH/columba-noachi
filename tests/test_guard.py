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
