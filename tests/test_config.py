import copy
from pathlib import Path

import pytest

from columba import config
from tests.conftest import BASE_CONFIG


def test_repo_config_loads():
    cfg = config.load(Path(__file__).parent.parent / "config" / "columba.yaml")
    # live, but GitHub writes only on the listed PRs: the E1 test PR and the
    # preview PRs (PRD Decisions Log 2026-11-23)
    assert cfg.mode == "live"
    assert cfg.repo("compassion-website").base_branches == ("18.0",)
    assert 456 in cfg.repo("compassion-website").live_prs
    assert cfg.github.roster_team == "compassion-odoo-contributors"
    assert cfg.spend.monthly_cap_usd == 200
    assert cfg.review.effort == "high"


def test_unknown_key_is_an_error():
    data = copy.deepcopy(BASE_CONFIG)
    data["github"]["rooster_team"] = "typo"
    with pytest.raises(config.ConfigError, match="rooster_team"):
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
    assert config.parse(copy.deepcopy(BASE_CONFIG)).review.delta_base_usd == 0.20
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
    assert (repo.review.max_resumes, repo.review.timeout_minutes) == (2, 90)
    data = copy.deepcopy(BASE_CONFIG)
    data["review"] = {"max_resumes": -1}
    with pytest.raises(config.ConfigError, match="max_resumes"):
        config.parse(data)
