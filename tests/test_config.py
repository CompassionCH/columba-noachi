import copy
from pathlib import Path

import pytest

from columba import config
from tests.conftest import BASE_CONFIG


def test_repo_config_loads():
    cfg = config.load(Path(__file__).parent.parent / "config" / "columba.yaml")
    assert cfg.mode == "dry-run"
    assert cfg.repo("compassion-website").base_branches == ("18.0",)
    assert cfg.github.roster_team == "compassion-odoo-contributors"
    assert cfg.spend.monthly_cap_usd == 200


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
