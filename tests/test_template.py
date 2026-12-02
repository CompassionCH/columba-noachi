"""Story 5.1: which `payment_provider` columns hold a credential (D3) and how
the clearing of them is verified (D4). Names, types and counts only: like the
check itself, none of this ever reads a value."""

from __future__ import annotations

import pytest

from columba import config
from columba.controller import template
from columba.controller.pg import Postgres
from tests.conftest import BASE_CONFIG
from tests.test_pg import FakeDocker, rows

# A provider table as `information_schema.columns` answers it: the two
# providers of the copy, one module added later (seQura, Vipps) and the
# references and settings that are not credentials.
COLUMNS = [
    ("id", "integer"),
    ("company_id", "integer"),
    ("journal_id", "integer"),
    ("module_id", "integer"),
    ("name", "character varying"),
    ("state", "character varying"),
    ("allow_tokenization", "boolean"),
    ("redirect_to_payment", "boolean"),
    ("postfinance_api_application_key", "character varying"),
    ("postfinance_api_user_id", "character varying"),
    ("postfinance_api_space_id", "integer"),  # a number, still a credential
    ("payu_gpo_client_secret", "text"),
    ("payu_gpo_second_key", "character varying"),
    ("sequra_account_key", "character varying"),
    ("vipps_client_id", "character varying"),
    ("worldpay_merchant_id", "bigint"),
    ("adyen_pos_id", "integer"),
]


@pytest.fixture
def cfg(tmp_path):
    data = {**BASE_CONFIG, "state_dir": str(tmp_path / "var")}
    return config.parse(data, secrets_dir=str(tmp_path / "secrets"))


# -- D3: every credential column, not a fixed list -------------------------


def test_credential_columns_are_named_by_pattern_and_type():
    assert template.credential_columns(COLUMNS) == [
        "adyen_pos_id",
        "payu_gpo_client_secret",
        "payu_gpo_second_key",
        "postfinance_api_application_key",
        "postfinance_api_space_id",
        "postfinance_api_user_id",
        "sequra_account_key",
        "vipps_client_id",
        "worldpay_merchant_id",
    ]


def test_a_setting_keeps_its_value():
    # `allow_tokenization` holds "token" and is a provider setting, so it is
    # the type that decides: no boolean column is ever cleared.
    assert not template.is_credential_column("allow_tokenization", "boolean")
    assert not template.is_credential_column("state", "character varying")
    assert not template.is_credential_column("name", "character varying")


def test_the_matching_is_case_insensitive():
    assert template.is_credential_column("Acme_API_Secret", "text")
    assert template.is_credential_column("ACME_userid", "bigint")


def test_the_fixed_list_stays_a_floor(monkeypatch):
    # A name the patterns miss is still cleared while it is listed.
    monkeypatch.setattr(
        template, "PAYMENT_SECRETS", (*template.PAYMENT_SECRETS, "acme_passphrase")
    )
    assert template.is_credential_column("acme_passphrase", "text")
    assert not template.is_credential_column("acme_passphrase2", "text")


def test_the_query_asks_for_the_provider_columns_without_their_values(cfg):
    fake = FakeDocker(
        lambda argv, stdin: (0, rows(("payu_gpo_client_secret", "text")), "")
    )

    assert template.payment_credential_columns(Postgres(cfg, run=fake), "cand") == [
        "payu_gpo_client_secret"
    ]

    (script,) = fake.scripts
    assert "information_schema.columns" in script
    assert "table_name = 'payment_provider'" in script
    # A column behind a foreign key is a reference (company_id, journal_id).
    assert "contype = 'f'" in script
    assert "SELECT value" not in script and "SELECT *" not in script


def test_a_table_that_is_not_there_has_no_credential_columns(cfg):
    fake = FakeDocker()  # the copy has no payment module: no rows back

    assert template.payment_credential_columns(Postgres(cfg, run=fake), "cand") == []


# -- D4: verified after the clearing, before the promotion -----------------


def test_the_verification_reads_a_credential_of_any_type():
    (space_id,) = template.credential_check_items(["postfinance_api_space_id"])

    assert space_id.table == "payment_provider"
    assert space_id.columns == ("postfinance_api_space_id",)
    assert space_id.expect == 0
    # `coalesce(col, '')` would fail here: an integer has no empty string.
    assert space_id.where == (
        '"postfinance_api_space_id" IS NOT NULL'
        " AND \"postfinance_api_space_id\"::text <> ''"
    )


def test_one_item_per_credential_column():
    items = template.credential_check_items(
        ["payu_gpo_client_secret", "vipps_client_id"]
    )

    assert [item.key for item in items] == [
        "payment_provider.payu_gpo_client_secret",
        "payment_provider.vipps_client_id",
    ]
    assert all(item.where.startswith('"') for item in items)


def test_nothing_to_verify_passes_without_a_query(cfg):
    fake = FakeDocker()

    passed, report = template.check(
        Postgres(cfg, run=fake),
        "cand",
        template.credential_check_items(()),
        matviews=False,
    )

    assert passed and report == {}
    assert fake.calls == []  # `IN ()` would not even be SQL


def test_a_credential_left_behind_is_counted_not_shown(cfg):
    def answer(argv, stdin):
        if "pg_attribute" in stdin:
            return (
                0,
                rows(
                    ("payment_provider", "id"),
                    ("payment_provider", "sequra_account_key"),
                ),
                "",
            )
        if stdin.startswith("SELECT\n"):
            return 0, rows((1,)), ""  # one row still holds a value
        return None

    fake = FakeDocker(answer)
    passed, report = template.check(
        Postgres(cfg, run=fake),
        "cand",
        template.credential_check_items(["sequra_account_key"]),
        matviews=False,
    )

    assert not passed
    assert report == {"payment_provider.sequra_account_key": 1}
    assert "count(*)" in fake.scripts[-1]  # a count, never a value
