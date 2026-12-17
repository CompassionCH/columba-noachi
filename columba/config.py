"""Load and validate config/columba.yaml (FR36).

Unknown keys are errors, so a typo in the config fails loudly instead of
silently falling back to a default.
"""

from __future__ import annotations

import math
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal, get_args

import yaml

MODES = ("dry-run", "replay", "live")
DEFAULT_SECRETS_DIR = "~/.config/columba"
# The port of `odoo-env test`, the third of e2e.http_ports (story 8.4).
TEST_PORT = 8069
ReviewEffort = Literal["low", "medium", "high", "xhigh", "max"]
REVIEW_EFFORTS = get_args(ReviewEffort)
DEFAULT_REVIEW_EFFORT: ReviewEffort = "high"


class ConfigError(ValueError):
    pass


@dataclass(frozen=True)
class HumanNeededRule:
    """A changed path matching `pattern` (a glob, `**/` for any directories)
    adds `reason` to the review's human-needed block (story 3.4 D4)."""

    pattern: str
    reason: str


_PAYMENT = "The PR changes payment provider code."
_DONATION = "The PR changes donation or crowdfunding code."
_SPONSORSHIP = "The PR changes sponsorship code."
DEFAULT_HUMAN_NEEDED = (
    HumanNeededRule("**/*payment*/**", _PAYMENT),
    HumanNeededRule("**/*payment*.py", _PAYMENT),
    HumanNeededRule("**/*donation*/**", _DONATION),
    HumanNeededRule("crowdfunding_compassion/**", _DONATION),
    HumanNeededRule("**/*sponsorship*/**", _SPONSORSHIP),
    HumanNeededRule("**/security/**", "The PR changes access rules."),
    HumanNeededRule("**/migrations/**", "The PR changes data migrations."),
)


@dataclass(frozen=True)
class GitHubConfig:
    org: str
    app_id: int
    roster_team: str
    alerts_repo: str
    bot_allowlist: tuple[str, ...] = ()
    # Accounts whose `/columba go <sha>` comment releases a review held by the
    # large-review gate (FR34).
    gate_approvers: tuple[str, ...] = ()


@dataclass(frozen=True)
class RepoConfig:
    name: str
    base_branches: tuple[str, ...]
    # The PRs that get jobs and, in live mode, real GitHub writes: a tuple
    # of PR numbers (a staged rollout; empty: none), or None for every
    # eligible PR (`live_prs: all`, go-live 2026-12-08).
    live_prs: tuple[int, ...] | None = ()
    # The labels that make a draft eligible (FR2); empty: no draft is.
    draft_labels: tuple[str, ...] = ()

    def is_live(self, pr: int) -> bool:
        return self.live_prs is None or pr in self.live_prs


@dataclass(frozen=True)
class SpendConfig:
    monthly_cap_usd: float
    alert_ratio: float = 0.75
    admit_ratio: float = 0.95
    gate_ratio: float = 0.20
    runaway_factor: float = 3
    # Estimate = base + per changed line (FR15); E7 (C12): 5, so the 3x
    # budget holds the final reserve; recalibrated after the replays.
    estimate_base_usd: float = 5.0
    estimate_per_line_usd: float = 0.002
    # Output a cut stream may have produced after the proxy stopped seeing it
    # (story 3.7): a cut call is booked at no less output than this.
    incomplete_output_floor_tokens: int = 4096


@dataclass(frozen=True)
class GuardConfig:
    """Identifier guard (ADR 0006). Reserved example domains (RFC 2606)
    cannot hold personal data, so they are allowed by explicit decision."""

    allowed_email_domains: tuple[str, ...] = (
        "example.com",
        "example.org",
        "example.net",
    )


@dataclass(frozen=True)
class ProxyConfig:
    """Metering proxy (ADR 0002). listen_* is where it binds on the controller;
    containers reach it through review.proxy_url_in_container."""

    listen_host: str = "127.0.0.1"
    listen_port: int = 8788
    upstream_url: str = "https://api.anthropic.com"


@dataclass(frozen=True)
class LongContextPrice:
    above_tokens: int
    input: float
    cache_write_5m: float
    cache_write_1h: float
    cache_read: float
    output: float


@dataclass(frozen=True)
class ModelPrice:
    """USD per million tokens."""

    input: float
    cache_write_5m: float
    cache_write_1h: float
    cache_read: float
    output: float
    long_context: LongContextPrice | None = None


@dataclass(frozen=True)
class PricesConfig:
    models: dict[str, ModelPrice] = field(default_factory=dict)
    web_search_per_1k: float = 10.0


@dataclass(frozen=True)
class ReviewConfig:
    """The review container (story 1.4b)."""

    image: str = "columba-review:dev"
    cpus: float = 2
    # The review's hard deadline (E7, story 7.5: the live session's). The
    # agents' GitHub token is renewed meanwhile (3.2).
    timeout_minutes: int = 120
    model: str = "sonnet"
    effort: ReviewEffort = DEFAULT_REVIEW_EFFORT
    background_model: str = "claude-haiku-5-5"
    proxy_url_in_container: str = "http://host.docker.internal:8788"
    # The proxy token's limit when the launcher is given no budget; every
    # scheduler claim passes its own (runaway_factor x estimate, story 1.5).
    budget_usd: float = 2.0
    # The review image is rebuilt when older than this (FR45).
    image_max_age_hours: int = 24
    # A change above this many lines is flagged large by triage (FR16, E3).
    large_change_lines: int = 1500
    # Fan-out (story 3.1): a large change, or one of this many areas, is
    # reviewed area by area by code-reviewer subagents; an area under
    # fan_out_min_lines changed lines shares a child with its neighbour.
    fan_out_min_areas: int = 3
    fan_out_min_lines: int = 30
    # Added to the estimate per planned child, so the reservation covers it.
    estimate_per_child_usd: float = 0.30
    # E7 (story 7.2 D9): the delta session's base, in place of
    # spend.estimate_base_usd (its per-line term counts the delta only); set
    # so its budget holds the final reserve and one ordinary call,
    # recalibrated on the acceptance's delta review.
    delta_base_usd: float = 3.5
    # E7, the live session (ADR 0011, docs/stories/README.md "E7"). The
    # agent is told target_minutes; timeout_minutes is the hard stop; the
    # final turn starts final_turn_minutes before it at the latest.
    target_minutes: int = 60
    final_turn_minutes: int = 15
    # The final reserve: final_turn_calls calls at the final bound, each
    # with at most the largest recorded request (in tokens) plus the margin
    # as input and final_turn_max_output_tokens as output (spike 7.0).
    final_turn_calls: int = 3
    final_turn_max_output_tokens: int = 8000
    final_turn_input_margin_tokens: int = 40000
    # The ordinary session's output cap (milestone 2, M2): the runner sets
    # CLAUDE_CODE_MAX_OUTPUT_TOKENS to it (the final turn keeps its lower
    # cap) and the proxy prices an ordinary call's output at no more.
    max_output_tokens: int = 32000
    # A delta review's hard stop (FR18); its target scales in proportion
    # (delta_target_minutes).
    delta_timeout_minutes: int = 60
    # Companion PRs checked out with a review, at most (story 7.3).
    max_companions: int = 4
    # Repos the agents' read-only GitHub token may read, besides the watched
    # ones (the Odoo stack). Empty: the watched repos only.
    read_repos: tuple[str, ...] = ()
    # The team's rules plugins (ADR 0008, story 9.2): the org's public
    # repository that holds them, and those every review gets. Empty: none.
    plugins_repo: str = "compassion-agent-toolkit"
    plugins: tuple[str, ...] = ()
    # Story 3.2: how many times an interrupted review may resume before it
    # fails (`resume_limit`).
    max_resumes: int = 2
    # Story 8.2: a head waits until its branch had no push for this long; a
    # review that has run this long finishes although newer commits came.
    settle_minutes: int = 20
    finish_after_minutes: int = 10
    # Critical paths that always ask for a human (story 3.4 D4).
    human_needed: tuple[HumanNeededRule, ...] = DEFAULT_HUMAN_NEEDED

    @property
    def delta_target_minutes(self) -> int:
        """The target told to a delta session: the full review's target in
        the proportion of the two deadlines (60 of 120 gives 30 of 60)."""
        return self.target_minutes * self.delta_timeout_minutes // self.timeout_minutes


@dataclass(frozen=True)
class E2EConfig:
    """End-to-end tests on a per-review clone (epic E2, ADR 0009).

    Off by default: a review is then the E1 code review only. The PostgreSQL
    server is Columba's own (`deploy/compose.yaml`): it holds only checked
    templates and review clones, never a database with real data.
    """

    enabled: bool = False
    # The approved template database each review clones (story 2.1 imports
    # it, 2.2 can build a fixture one). What it holds (anonymized or
    # fixture) is recorded with it in the `templates` table, not here.
    template: str = "columba_template"
    template_max_age_days: int = 28  # FR30
    postgres_container: str = "columba-pg"
    # The server's name on the E2E network, as the review container sees it.
    postgres_host: str = "columba-pg"
    postgres_port: int = 5432
    # The Docker network a review container joins between create and start.
    network: str = "columba-e2e"
    # odoo/ and the two parent addon repos with their submodules (story 2.2).
    stack_dir: Path = Path("var/stack")
    stack_branch: str = "18.0"
    # The controller syncs an older stack when no review runs (story 8.5).
    stack_max_age_hours: int = 12
    # A review container gets this memory (E7: two Odoo servers and a live
    # session, spike 7.0).
    memory: str = "9g"
    # E7: the port pool. The first two serve the review databases, in the
    # order of columba.session.DATABASES (anon, scratch), fixed for the
    # review; `odoo-env test` runs on the third only, one run at a
    # time: 8069, which some tours have hard-coded.
    http_ports: tuple[int, ...] = (8070, 8071, 8069)
    # At most this many Odoo servers at once in a review container.
    max_servers: int = 2
    # Bring-up step timeouts, in minutes (spike 7.0): the clone of the
    # anonymized template (controller), the catch-up at the base, the PR's
    # upgrade, an install from nothing (with the fixtures' modules), the
    # fixture script alone, and a server start until /web/login answers.
    clone_timeout_minutes: int = 10
    catch_up_timeout_minutes: int = 15
    upgrade_timeout_minutes: int = 10
    install_timeout_minutes: int = 15
    fixtures_timeout_minutes: int = 3
    server_start_timeout_minutes: int = 3
    # Story 5.2 (ADR 0010): the staging proxy the controller serves beside
    # the metering proxy, on proxy.listen_host; off without staging.yaml.
    staging_proxy_port: int = 8789
    staging_url_in_container: str = "http://host.docker.internal:8789"
    staging_max_calls: int = 500  # per review, then 429


@dataclass(frozen=True)
class Config:
    mode: str
    github: GitHubConfig
    repos: tuple[RepoConfig, ...]
    spend: SpendConfig
    guard: GuardConfig = field(default_factory=GuardConfig)
    proxy: ProxyConfig = field(default_factory=ProxyConfig)
    prices: PricesConfig = field(default_factory=PricesConfig)
    review: ReviewConfig = field(default_factory=ReviewConfig)
    e2e: E2EConfig = field(default_factory=E2EConfig)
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

    def live_pr(self, repo: str, pr: int) -> bool:
        """The go-live rule (D5): whether a PR of a watched repo gets jobs
        and, in live mode, GitHub writes; its repo's `live_prs` lists it or
        is `all`. False for a repo Columba does not watch."""
        return any(r.name == repo and r.is_live(pr) for r in self.repos)

    @property
    def db_path(self) -> Path:
        return self.state_dir / "columba.sqlite3"

    @property
    def github_app_key_path(self) -> Path:
        return self.secrets_dir / "github-app.pem"

    @property
    def postgres_password_path(self) -> Path:
        """The superuser password of Columba's PostgreSQL (story 2.1)."""
        return self.secrets_dir / "columba-pg.password"


def _take(data: dict[str, Any], section: str, allowed: set[str]) -> dict[str, Any]:
    unknown = set(data) - allowed
    if unknown:
        raise ConfigError(f"{section}: unknown keys {sorted(unknown)}")
    return data


def _require(data: dict[str, Any], section: str, *keys: str) -> None:
    missing = [k for k in keys if k not in data]
    if missing:
        raise ConfigError(f"{section}: missing keys {missing}")


def _live_prs(value: object, where: str) -> tuple[int, ...] | None:
    """`all` (every eligible PR: None) or a list of PR numbers."""
    if value is None:
        return ()
    if value == "all":
        return None
    if not isinstance(value, list | tuple) or not all(
        isinstance(n, int) and not isinstance(n, bool) and n > 0 for n in value
    ):
        raise ConfigError(f"{where}: `all` or a list of PR numbers, not {value!r}")
    return tuple(value)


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
            "guard",
            "proxy",
            "prices",
            "review",
            "e2e",
        },
    )
    _require(top, "config", "mode", "github", "repos", "spend")

    mode = top["mode"]
    if mode not in MODES:
        raise ConfigError(f"mode must be one of {MODES}, got {mode!r}")

    gh = _take(
        dict(top["github"]),
        "github",
        {
            "org",
            "app_id",
            "roster_team",
            "alerts_repo",
            "bot_allowlist",
            "gate_approvers",
        },
    )
    _require(gh, "github", "org", "app_id", "roster_team", "alerts_repo")
    github = GitHubConfig(
        org=str(gh["org"]),
        app_id=int(gh["app_id"]),
        roster_team=str(gh["roster_team"]),
        alerts_repo=str(gh["alerts_repo"]),
        bot_allowlist=tuple(str(b) for b in gh.get("bot_allowlist") or ()),
        gate_approvers=tuple(str(a) for a in gh.get("gate_approvers") or ()),
    )

    if not top["repos"]:
        raise ConfigError("repos: at least one repo is required")
    repos = []
    for name, spec in dict(top["repos"]).items():
        spec = _take(
            dict(spec or {}),
            f"repos.{name}",
            {"base_branches", "live_prs", "draft_labels"},
        )
        _require(spec, f"repos.{name}", "base_branches")
        branches = tuple(str(b) for b in spec["base_branches"])
        if not branches:
            raise ConfigError(f"repos.{name}: base_branches is empty")
        live = _live_prs(spec.get("live_prs"), f"repos.{name}.live_prs")
        labels = tuple(str(label) for label in spec.get("draft_labels") or ())
        repos.append(
            RepoConfig(
                name=str(name),
                base_branches=branches,
                live_prs=live,
                draft_labels=labels,
            )
        )

    sp = _take(
        dict(top["spend"]),
        "spend",
        {
            "monthly_cap_usd",
            "estimate_base_usd",
            "estimate_per_line_usd",
            "alert_ratio",
            "admit_ratio",
            "gate_ratio",
            "runaway_factor",
            "incomplete_output_floor_tokens",
        },
    )
    _require(sp, "spend", "monthly_cap_usd")
    floor = sp.pop("incomplete_output_floor_tokens", 4096)
    if isinstance(floor, bool) or not isinstance(floor, int) or floor <= 0:
        raise ConfigError("spend.incomplete_output_floor_tokens must be an int > 0")
    spend = SpendConfig(
        **{k: float(v) for k, v in sp.items()}, incomplete_output_floor_tokens=floor
    )
    for key, value in vars(spend).items():
        if key == "incomplete_output_floor_tokens":
            continue
        if not math.isfinite(value) or value < 0:
            raise ConfigError(f"spend.{key} must be a finite number >= 0")
    if spend.monthly_cap_usd <= 0:
        raise ConfigError("spend.monthly_cap_usd must be > 0")
    for key in ("alert_ratio", "admit_ratio", "gate_ratio"):
        if not 0 < getattr(spend, key) <= 1:
            raise ConfigError(f"spend.{key} must be in (0, 1]")
    if spend.runaway_factor < 1:
        raise ConfigError("spend.runaway_factor must be >= 1")

    extra: dict[str, Any] = {}
    if "guard" in top:
        g = _take(dict(top["guard"] or {}), "guard", {"allowed_email_domains"})
        if "allowed_email_domains" in g:
            domains = tuple(str(d).lower() for d in g["allowed_email_domains"] or ())
            extra["guard"] = GuardConfig(allowed_email_domains=domains)
    if "proxy" in top:
        px = _take(
            dict(top["proxy"] or {}),
            "proxy",
            {"listen_host", "listen_port", "upstream_url"},
        )
        if "listen_port" in px:
            px["listen_port"] = int(px["listen_port"])
        extra["proxy"] = ProxyConfig(**px)
    if "prices" in top:
        extra["prices"] = _prices(dict(top["prices"] or {}))
    if "review" in top:
        extra["review"] = _review(dict(top["review"] or {}))
    if "e2e" in top:
        extra["e2e"] = _e2e(dict(top["e2e"] or {}))
    for key in ("poll_interval_seconds", "concurrency", "retention_days"):
        if key in top:
            extra[key] = int(top[key])
    if "state_dir" in top:
        extra["state_dir"] = Path(top["state_dir"])

    secrets = secrets_dir or os.environ.get("COLUMBA_SECRETS_DIR")
    if secrets:
        extra["secrets_dir"] = Path(secrets).expanduser()

    return Config(mode=mode, github=github, repos=tuple(repos), spend=spend, **extra)


_PRICE_KEYS = ("input", "cache_write_5m", "cache_write_1h", "cache_read", "output")


def _model_price(name: str, spec: dict[str, Any]) -> ModelPrice:
    spec = _take(dict(spec), f"prices.models.{name}", {*_PRICE_KEYS, "long_context"})
    _require(spec, f"prices.models.{name}", *_PRICE_KEYS)
    long_context = None
    if spec.get("long_context"):
        lc = _take(
            dict(spec["long_context"]),
            f"prices.models.{name}.long_context",
            {"above_tokens", *_PRICE_KEYS},
        )
        _require(lc, f"prices.models.{name}.long_context", "above_tokens", *_PRICE_KEYS)
        long_context = LongContextPrice(
            above_tokens=int(lc["above_tokens"]),
            **{k: float(lc[k]) for k in _PRICE_KEYS},
        )
    return ModelPrice(
        **{k: float(spec[k]) for k in _PRICE_KEYS}, long_context=long_context
    )


def _prices(data: dict[str, Any]) -> PricesConfig:
    data = _take(data, "prices", {"models", "web_search_per_1k"})
    models = {
        str(name): _model_price(str(name), spec or {})
        for name, spec in dict(data.get("models") or {}).items()
    }
    return PricesConfig(
        models=models, web_search_per_1k=float(data.get("web_search_per_1k", 10.0))
    )


def _review(data: dict[str, Any]) -> ReviewConfig:
    data = _take(
        data,
        "review",
        {
            "image",
            "cpus",
            "timeout_minutes",
            "model",
            "effort",
            "background_model",
            "proxy_url_in_container",
            "budget_usd",
            "read_repos",
            "plugins_repo",
            "plugins",
            "image_max_age_hours",
            "large_change_lines",
            "fan_out_min_areas",
            "fan_out_min_lines",
            "estimate_per_child_usd",
            "delta_base_usd",
            "max_resumes",
            "human_needed",
            *_REVIEW_SESSION_INT,
        },
    )
    kwargs: dict[str, Any] = {}
    for key in ("image", "model", "background_model", "plugins_repo"):
        if key in data:
            kwargs[key] = str(data[key])
    if "effort" in data:
        if data["effort"] not in REVIEW_EFFORTS:
            allowed = ", ".join(REVIEW_EFFORTS)
            raise ConfigError(f"review.effort must be one of {allowed}")
        kwargs["effort"] = data["effort"]
    if "proxy_url_in_container" in data:
        kwargs["proxy_url_in_container"] = str(data["proxy_url_in_container"])
    if "cpus" in data:
        kwargs["cpus"] = float(data["cpus"])
    if "timeout_minutes" in data:
        kwargs["timeout_minutes"] = int(data["timeout_minutes"])
    for key in (
        "image_max_age_hours",
        "large_change_lines",
        "fan_out_min_areas",
        "fan_out_min_lines",
        "max_resumes",
    ):
        if key in data:
            kwargs[key] = int(data[key])
    if kwargs.get("max_resumes", 0) < 0:
        raise ConfigError("review.max_resumes must be 0 or more")
    if "budget_usd" in data:
        kwargs["budget_usd"] = float(data["budget_usd"])
    for key in ("estimate_per_child_usd", "delta_base_usd"):
        if key in data:
            value = float(data[key])
            if not math.isfinite(value) or value < 0:
                raise ConfigError(f"review.{key} must be a finite number >= 0")
            kwargs[key] = value
    for key in ("read_repos", "plugins"):
        if key in data:
            kwargs[key] = tuple(str(x) for x in data[key] or ())
    if "human_needed" in data:
        kwargs["human_needed"] = tuple(
            _human_needed_rule(i, rule)
            for i, rule in enumerate(data["human_needed"] or ())
        )
    for key in _REVIEW_SESSION_INT:
        if key in data:
            kwargs[key] = _int_at_least(data[key], f"review.{key}", 0)
    review = ReviewConfig(**kwargs)
    _check_session(review)
    return review


# E7's live-session keys (story 7.5 applies them).
_REVIEW_SESSION_INT = (
    "target_minutes",
    "final_turn_minutes",
    "final_turn_calls",
    "final_turn_max_output_tokens",
    "final_turn_input_margin_tokens",
    "max_output_tokens",
    "delta_timeout_minutes",
    "max_companions",
    "settle_minutes",
    "finish_after_minutes",
)


def _int_at_least(value: Any, where: str, minimum: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
        raise ConfigError(f"{where} must be an int >= {minimum}")
    return value


def _check_session(review: ReviewConfig) -> None:
    """The live session's limits must fit inside each other."""
    for key in (
        "timeout_minutes",
        "target_minutes",
        "final_turn_minutes",
        "final_turn_calls",
        "final_turn_max_output_tokens",
        "max_output_tokens",
        "delta_timeout_minutes",
    ):
        if getattr(review, key) < 1:
            raise ConfigError(f"review.{key} must be at least 1")
    if review.target_minutes > review.timeout_minutes:
        raise ConfigError("review.target_minutes must not exceed timeout_minutes")
    if review.delta_timeout_minutes > review.timeout_minutes:
        raise ConfigError(
            "review.delta_timeout_minutes must not exceed timeout_minutes"
        )
    if review.final_turn_minutes >= review.delta_timeout_minutes:
        raise ConfigError(
            "review.final_turn_minutes must be below delta_timeout_minutes"
            " (and so below timeout_minutes)"
        )


def _human_needed_rule(index: int, rule: Any) -> HumanNeededRule:
    where = f"review.human_needed[{index}]"
    if not isinstance(rule, dict):
        raise ConfigError(f"{where} must be a mapping with pattern and reason")
    rule = _take(dict(rule), where, {"pattern", "reason"})
    _require(rule, where, "pattern", "reason")
    pattern, reason = rule["pattern"], rule["reason"]
    if not isinstance(pattern, str) or not pattern:
        raise ConfigError(f"{where}.pattern must be a non-empty string")
    if not isinstance(reason, str) or not 0 < len(reason) <= 1000:
        raise ConfigError(f"{where}.reason must be a string of 1 to 1000 characters")
    return HumanNeededRule(pattern, reason)


_E2E_STR = (
    "template",
    "postgres_container",
    "postgres_host",
    "network",
    "stack_branch",
    "memory",
    "staging_url_in_container",
)
_E2E_INT = (
    "template_max_age_days",
    "postgres_port",
    "staging_proxy_port",
    "staging_max_calls",
)
# E7: at least 1 (story 7.2, 7.4a and 7.4b read them).
_E2E_POSITIVE = (
    "stack_max_age_hours",
    "max_servers",
    "clone_timeout_minutes",
    "catch_up_timeout_minutes",
    "upgrade_timeout_minutes",
    "install_timeout_minutes",
    "fixtures_timeout_minutes",
    "server_start_timeout_minutes",
)


def _e2e(data: dict[str, Any]) -> E2EConfig:
    data = _take(
        data,
        "e2e",
        {"enabled", "stack_dir", "http_ports", *_E2E_STR, *_E2E_INT, *_E2E_POSITIVE},
    )
    kwargs: dict[str, Any] = {}
    if "enabled" in data:
        if not isinstance(data["enabled"], bool):
            raise ConfigError("e2e.enabled must be true or false")
        kwargs["enabled"] = data["enabled"]
    for key in _E2E_STR:
        if key in data:
            kwargs[key] = str(data[key])
    for key in _E2E_INT:
        if key in data:
            kwargs[key] = int(data[key])
    if "stack_dir" in data:
        kwargs["stack_dir"] = Path(data["stack_dir"])
    for key in _E2E_POSITIVE:
        if key in data:
            kwargs[key] = _int_at_least(data[key], f"e2e.{key}", 1)
    if "http_ports" in data:
        ports = data["http_ports"]
        if not isinstance(ports, list):
            raise ConfigError("e2e.http_ports must be a list of ports")
        kwargs["http_ports"] = tuple(
            _int_at_least(port, "e2e.http_ports[]", 1024) for port in ports
        )
    e2e = E2EConfig(**kwargs)
    ports = e2e.http_ports
    # One port per review database (columba.session.DATABASES), then the
    # spare one for `odoo-env test`: on another port, a tour with 8069
    # hard-coded would talk to a database's server.
    if len(ports) != 3 or len(set(ports)) != 3 or max(ports) > 65535:
        raise ConfigError("e2e.http_ports must be 3 different ports, 1024-65535")
    if ports[2] != TEST_PORT:
        raise ConfigError(
            f"e2e.http_ports must end with {TEST_PORT}, the port of `odoo-env"
            " test` (for example [8070, 8071, 8069])"
        )
    if e2e.max_servers > 2:
        raise ConfigError("e2e.max_servers must not exceed 2 (one per database)")
    return e2e


def load(path: str | Path = "config/columba.yaml") -> Config:
    with open(path, encoding="utf-8") as f:
        return parse(yaml.safe_load(f))
