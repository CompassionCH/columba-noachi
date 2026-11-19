"""Load and validate config/columba.yaml (FR36).

Unknown keys are errors, so a typo in the config fails loudly instead of
silently falling back to a default.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

MODES = ("dry-run", "replay", "live")
DEFAULT_SECRETS_DIR = "~/.config/columba"


class ConfigError(ValueError):
    pass


@dataclass(frozen=True)
class GitHubConfig:
    org: str
    app_id: int
    roster_team: str
    alerts_repo: str
    bot_allowlist: tuple[str, ...] = ()


@dataclass(frozen=True)
class RepoConfig:
    name: str
    base_branches: tuple[str, ...]


@dataclass(frozen=True)
class SpendConfig:
    monthly_cap_usd: float
    alert_ratio: float = 0.75
    admit_ratio: float = 0.95
    gate_ratio: float = 0.20
    runaway_factor: float = 3


@dataclass(frozen=True)
class Config:
    mode: str
    github: GitHubConfig
    repos: tuple[RepoConfig, ...]
    spend: SpendConfig
    poll_interval_seconds: int = 120
    concurrency: int = 1
    retention_days: int = 365
    state_dir: Path = Path("var")
    secrets_dir: Path = field(
        default_factory=lambda: Path(DEFAULT_SECRETS_DIR).expanduser()
    )

    def repo(self, name: str) -> RepoConfig:
        for repo in self.repos:
            if repo.name == name:
                return repo
        raise KeyError(name)

    @property
    def db_path(self) -> Path:
        return self.state_dir / "columba.sqlite3"

    @property
    def github_app_key_path(self) -> Path:
        return self.secrets_dir / "github-app.pem"


def _take(data: dict[str, Any], section: str, allowed: set[str]) -> dict[str, Any]:
    unknown = set(data) - allowed
    if unknown:
        raise ConfigError(f"{section}: unknown keys {sorted(unknown)}")
    return data


def _require(data: dict[str, Any], section: str, *keys: str) -> None:
    missing = [k for k in keys if k not in data]
    if missing:
        raise ConfigError(f"{section}: missing keys {missing}")


def parse(data: dict[str, Any], *, secrets_dir: str | None = None) -> Config:
    top = _take(
        dict(data or {}),
        "config",
        {
            "mode",
            "github",
            "repos",
            "spend",
            "poll_interval_seconds",
            "concurrency",
            "retention_days",
            "state_dir",
        },
    )
    _require(top, "config", "mode", "github", "repos", "spend")

    mode = top["mode"]
    if mode not in MODES:
        raise ConfigError(f"mode must be one of {MODES}, got {mode!r}")

    gh = _take(
        dict(top["github"]),
        "github",
        {"org", "app_id", "roster_team", "alerts_repo", "bot_allowlist"},
    )
    _require(gh, "github", "org", "app_id", "roster_team", "alerts_repo")
    github = GitHubConfig(
        org=str(gh["org"]),
        app_id=int(gh["app_id"]),
        roster_team=str(gh["roster_team"]),
        alerts_repo=str(gh["alerts_repo"]),
        bot_allowlist=tuple(str(b) for b in gh.get("bot_allowlist") or ()),
    )

    if not top["repos"]:
        raise ConfigError("repos: at least one repo is required")
    repos = []
    for name, spec in dict(top["repos"]).items():
        spec = _take(dict(spec or {}), f"repos.{name}", {"base_branches"})
        _require(spec, f"repos.{name}", "base_branches")
        branches = tuple(str(b) for b in spec["base_branches"])
        if not branches:
            raise ConfigError(f"repos.{name}: base_branches is empty")
        repos.append(RepoConfig(name=str(name), base_branches=branches))

    sp = _take(
        dict(top["spend"]),
        "spend",
        {
            "monthly_cap_usd",
            "alert_ratio",
            "admit_ratio",
            "gate_ratio",
            "runaway_factor",
        },
    )
    _require(sp, "spend", "monthly_cap_usd")
    spend = SpendConfig(**{k: float(v) for k, v in sp.items()})

    extra: dict[str, Any] = {}
    for key in ("poll_interval_seconds", "concurrency", "retention_days"):
        if key in top:
            extra[key] = int(top[key])
    if "state_dir" in top:
        extra["state_dir"] = Path(top["state_dir"])

    secrets = secrets_dir or os.environ.get("COLUMBA_SECRETS_DIR")
    if secrets:
        extra["secrets_dir"] = Path(secrets).expanduser()

    return Config(mode=mode, github=github, repos=tuple(repos), spend=spend, **extra)


def load(path: str | Path = "config/columba.yaml") -> Config:
    with open(path, encoding="utf-8") as f:
        return parse(yaml.safe_load(f))
