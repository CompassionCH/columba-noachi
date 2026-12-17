import copy
from pathlib import Path

import pytest

from columba import config
from tests.conftest import BASE_CONFIG


def test_repo_config_loads():
    cfg = config.load(Path(__file__).parent.parent / "config" / "columba.yaml")
    # live on every eligible PR since go-live (PRD Decisions Log 2026-12-08)
    assert cfg.mode == "live"
    assert cfg.repo("compassion-website").base_branches == ("18.0",)
    assert cfg.repo("compassion-website").live_prs is None
    assert cfg.live_pr("compassion-website", 999)
    assert cfg.repo("compassion-website").draft_labels == ("on-stage",)
    assert cfg.github.roster_team == "compassion-odoo-contributors"
    assert cfg.spend.monthly_cap_usd == 300
    assert cfg.review.effort == "high"


def test_unknown_key_is_an_error():
    data = copy.deepcopy(BASE_CONFIG)
    data["github"]["rooster_team"] = "typo"
    with pytest.raises(config.ConfigError, match="rooster_team"):
        config.parse(data)


@pytest.mark.parametrize(
    ("value", "expected"), [("all", None), ([3, 1], (3, 1)), (None, ()), ([], ())]
)
def test_live_prs_is_all_or_a_list_of_numbers(value, expected):
    data = copy.deepcopy(BASE_CONFIG)
    data["repos"]["site"]["live_prs"] = value
    cfg = config.parse(data)
    assert cfg.repo("site").live_prs == expected
    assert cfg.live_pr("site", 3) == (expected is None or 3 in expected)
    assert not cfg.live_pr("elsewhere", 3)


@pytest.mark.parametrize("value", ["All", "456", 456, [0], ["1"], [True]])
def test_live_prs_rejects_anything_else(value):
    data = copy.deepcopy(BASE_CONFIG)
    data["repos"]["site"]["live_prs"] = value
    with pytest.raises(config.ConfigError, match="live_prs"):
        config.parse(data)


def test_unknown_mode_is_an_error():
    data = copy.deepcopy(BASE_CONFIG)
    data["mode"] = "yolo"
    with pytest.raises(config.ConfigError, match="mode"):
        config.parse(data)


def test_secrets_dir_from_environment(monkeypatch, tmp_path):
    monkeypatch.setenv("COLUMBA_SECRETS_DIR", str(tmp_path))
    cfg = config.parse(BASE_CONFIG)
    assert cfg.github_app_key_path == tmp_path / "github-app.pem"


def test_new_sections_have_safe_defaults():
    cfg = config.parse(BASE_CONFIG)
    assert cfg.repo("site").live_prs == ()
    assert cfg.repo("site").draft_labels == ()
    assert cfg.proxy.listen_host == "127.0.0.1"
    assert cfg.review.budget_usd > 0
    assert cfg.review.effort == "high"
    assert "example.com" in cfg.guard.allowed_email_domains


def test_repo_config_has_prices_for_the_default_models():
    cfg = config.load(Path(__file__).parent.parent / "config" / "columba.yaml")
    for model in ("claude-sonnet-5-5", "claude-opus-5-5", "claude-haiku-5-5"):
        assert model in cfg.prices.models
    assert cfg.prices.models["claude-haiku-5-5"].long_context.above_tokens == 100_000


def test_unknown_review_key_is_an_error():
    data = copy.deepcopy(BASE_CONFIG)
    data["review"] = {"imgae": "x"}
    with pytest.raises(config.ConfigError, match="imgae"):
        config.parse(data)


def test_fan_out_keys_have_defaults_and_are_read_from_review():
    defaults = config.parse(copy.deepcopy(BASE_CONFIG)).review
    assert (
        defaults.fan_out_min_areas,
        defaults.fan_out_min_lines,
        defaults.estimate_per_child_usd,
    ) == (3, 30, 0.30)
    data = {
        **BASE_CONFIG,
        "review": {
            "fan_out_min_areas": 4,
            "fan_out_min_lines": 50,
            "estimate_per_child_usd": 0.5,
        },
    }
    review = config.parse(data).review
    assert (review.fan_out_min_areas, review.fan_out_min_lines) == (4, 50)
    assert review.estimate_per_child_usd == 0.5
    with pytest.raises(config.ConfigError, match="estimate_per_child_usd"):
        config.parse({**BASE_CONFIG, "review": {"estimate_per_child_usd": -1}})


def test_delta_base_has_a_default_and_is_read_from_review():
    assert config.parse(copy.deepcopy(BASE_CONFIG)).review.delta_base_usd == 3.5
    data = {**BASE_CONFIG, "review": {"delta_base_usd": 0.35}}
    assert config.parse(data).review.delta_base_usd == 0.35
    with pytest.raises(config.ConfigError, match="delta_base_usd"):
        config.parse({**BASE_CONFIG, "review": {"delta_base_usd": float("inf")}})


@pytest.mark.parametrize("effort", ["highest", None, 3, ["high"]])
def test_invalid_review_effort_is_a_config_error(effort):
    data = {**BASE_CONFIG, "review": {"effort": effort}}
    with pytest.raises(config.ConfigError, match=r"review\.effort"):
        config.parse(data)


@pytest.mark.parametrize(
    "key, value",
    [
        ("admit_ratio", 1.5),
        ("gate_ratio", 0),
        ("monthly_cap_usd", float("nan")),
        ("runaway_factor", 0.5),
        ("estimate_per_line_usd", -1),
    ],
)
def test_bad_spend_values_are_errors(key, value):
    data = copy.deepcopy(BASE_CONFIG)
    data["spend"][key] = value
    with pytest.raises(config.ConfigError, match=key):
        config.parse(data)


def test_incomplete_output_floor_defaults_and_is_checked():
    """Story 3.7: output a cut stream may have produced unseen."""
    assert config.parse(BASE_CONFIG).spend.incomplete_output_floor_tokens == 4096
    repo = config.load(Path(__file__).parent.parent / "config" / "columba.yaml")
    assert repo.spend.incomplete_output_floor_tokens == 4096
    data = copy.deepcopy(BASE_CONFIG)
    data["spend"]["incomplete_output_floor_tokens"] = 8000
    assert config.parse(data).spend.incomplete_output_floor_tokens == 8000
    for bad in (0, -1, 1.5, "4096", True, None):
        data["spend"]["incomplete_output_floor_tokens"] = bad
        with pytest.raises(config.ConfigError, match="incomplete_output_floor"):
            config.parse(data)


def test_max_resumes_defaults_to_two_and_is_checked():
    """Story 3.2 D2."""
    assert config.parse(BASE_CONFIG).review.max_resumes == 2
    repo = config.load(Path(__file__).parent.parent / "config" / "columba.yaml")
    assert (repo.review.max_resumes, repo.review.timeout_minutes) == (2, 120)
    data = copy.deepcopy(BASE_CONFIG)
    data["review"] = {"max_resumes": -1}
    with pytest.raises(config.ConfigError, match="max_resumes"):
        config.parse(data)


# --- E7 contracts: the live session's keys (docs/stories/README.md "E7") ------


def test_live_session_keys_have_v4_defaults():
    data = copy.deepcopy(BASE_CONFIG)
    # Until stories 7.2 and 7.5 change the defaults of these existing keys,
    # E7's values come from config/columba.yaml.
    data["review"] = {"timeout_minutes": 120, "delta_base_usd": 3.5}
    review = config.parse(data).review
    assert (review.timeout_minutes, review.target_minutes) == (120, 60)
    assert review.final_turn_minutes == 15
    assert review.final_turn_calls == 3
    assert review.final_turn_max_output_tokens == 8000
    assert review.final_turn_input_margin_tokens == 40000
    assert (review.delta_timeout_minutes, review.delta_target_minutes) == (60, 30)
    assert review.delta_base_usd == 3.5
    assert review.max_companions == 4
    assert (review.settle_minutes, review.finish_after_minutes) == (20, 10)
    assert review.max_output_tokens == 32000  # milestone 2, M2


def test_the_estimate_base_defaults_to_the_e7_value():
    """Milestone 2, L1: the dataclass default is C12's 5, as the YAML."""
    data = copy.deepcopy(BASE_CONFIG)
    data["spend"] = {"monthly_cap_usd": 200}
    assert config.parse(data).spend.estimate_base_usd == 5
    repo = config.load(Path(__file__).parent.parent / "config" / "columba.yaml")
    assert repo.review.max_output_tokens == 32000
    e2e = config.parse(BASE_CONFIG).e2e
    assert (e2e.http_ports, e2e.max_servers) == ((8070, 8071, 8069), 2)
    assert (
        e2e.clone_timeout_minutes,
        e2e.catch_up_timeout_minutes,
        e2e.upgrade_timeout_minutes,
        e2e.install_timeout_minutes,
        e2e.fixtures_timeout_minutes,
        e2e.server_start_timeout_minutes,
    ) == (10, 15, 10, 15, 3, 3)


def test_repo_config_holds_the_live_session_values():
    cfg = config.load(Path(__file__).parent.parent / "config" / "columba.yaml")
    assert cfg.review.target_minutes == 60
    assert cfg.review.delta_base_usd == 3.5
    assert cfg.spend.estimate_base_usd == 5
    assert "tools" in cfg.review.read_repos
    assert cfg.e2e.http_ports == (8070, 8071, 8069)
    assert cfg.e2e.memory == "9g"


def test_delta_target_scales_with_the_deadlines():
    data = copy.deepcopy(BASE_CONFIG)
    data["review"] = {"timeout_minutes": 100, "target_minutes": 50}
    data["review"]["delta_timeout_minutes"] = 40
    assert config.parse(data).review.delta_target_minutes == 20


@pytest.mark.parametrize(
    "review, where",
    [
        ({"target_minutes": 121}, "target_minutes"),
        ({"delta_timeout_minutes": 121}, "delta_timeout_minutes"),
        ({"final_turn_minutes": 60}, "final_turn_minutes"),
        ({"final_turn_calls": 0}, "final_turn_calls"),
        ({"final_turn_max_output_tokens": 0}, "final_turn_max_output_tokens"),
        ({"max_output_tokens": 0}, "max_output_tokens"),
        ({"final_turn_input_margin_tokens": -1}, "final_turn_input_margin_tokens"),
        ({"max_companions": -1}, "max_companions"),
        ({"settle_minutes": -1}, "settle_minutes"),
        ({"finish_after_minutes": 1.5}, "finish_after_minutes"),
        ({"target_minutes": 1.5}, "target_minutes"),
        ({"final_turn_calls": True}, "final_turn_calls"),
    ],
)
def test_live_session_limits_are_checked(review, where):
    data = copy.deepcopy(BASE_CONFIG)
    data["review"] = review
    with pytest.raises(config.ConfigError, match=where):
        config.parse(data)


@pytest.mark.parametrize(
    "e2e, where",
    [
        ({"http_ports": [8069]}, "http_ports"),
        ({"http_ports": [8069, 8069]}, "http_ports"),
        ({"http_ports": [8069, 8070]}, "http_ports"),
        ({"http_ports": [8069, 8070, 8071]}, "must end with 8069"),
        ({"http_ports": [8070, 8071, 8072, 8069]}, "http_ports"),
        ({"http_ports": [80, 8070, 8071]}, "http_ports"),
        ({"http_ports": [8069, 8070, 70000]}, "http_ports"),
        ({"http_ports": "8069"}, "http_ports"),
        ({"max_servers": 3, "http_ports": [8070, 8071, 8069]}, "max_servers"),
        ({"max_servers": 0}, "max_servers"),
        ({"install_timeout_minutes": 0}, "install_timeout_minutes"),
    ],
)
def test_e2e_live_keys_are_checked(e2e, where):
    data = copy.deepcopy(BASE_CONFIG)
    data["e2e"] = e2e
    with pytest.raises(config.ConfigError, match=where):
        config.parse(data)
