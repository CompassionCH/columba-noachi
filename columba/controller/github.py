"""GitHub access as one GitHub App (ADR 0003).

Every call uses an installation token minted with only the permissions and
repositories its use needs (NFR5). Installation tokens live one hour; they are
cached until five minutes before they expire. The App's private key is read
from the secrets directory and never logged or printed.
"""

from __future__ import annotations

import stat
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from pathlib import Path
from typing import Any

import httpx
import jwt

from columba.config import Config

API_URL = "https://api.github.com"
API_VERSION = "2026-03-10"
TOKEN_MARGIN = timedelta(minutes=5)


class GitHubError(RuntimeError):
    def __init__(self, status: int, method: str, path: str, message: str):
        super().__init__(f"GitHub {method} {path} -> {status}: {message}")
        self.status = status


class SecretFileError(RuntimeError):
    pass


class Role(StrEnum):
    """What a token is for. Each role gets its own scoped token."""

    READER = "reader"  # PRs, code, roster of the watched repos
    PUBLISHER = "publisher"  # comments, reviews, checks on the watched repos
    ALERTS = "alerts"  # issues on the alerts repo
    INVENTORY = "inventory"  # metadata only: which repos the App can see


def role_scopes(cfg: Config) -> dict[Role, dict[str, Any]]:
    """Request bodies for POST /app/installations/{id}/access_tokens."""
    watched = [repo.name for repo in cfg.repos]
    return {
        Role.READER: {
            "repositories": watched,
            "permissions": {
                "contents": "read",
                "pull_requests": "read",
                "members": "read",
            },
        },
        Role.PUBLISHER: {
            "repositories": watched,
            "permissions": {"pull_requests": "write", "checks": "write"},
        },
        Role.ALERTS: {
            "repositories": [cfg.github.alerts_repo],
            "permissions": {"issues": "write"},
        },
        Role.INVENTORY: {"permissions": {"metadata": "read"}},
    }


def read_secret(path: Path) -> str:
    """Read a secret file, refusing one that others can read."""
    try:
        mode = path.stat().st_mode
    except FileNotFoundError:
        raise SecretFileError(f"missing secret file {path}") from None
    if mode & (stat.S_IRWXG | stat.S_IRWXO):
        raise SecretFileError(f"{path} is readable by others; run chmod 600 on it")
    return path.read_text(encoding="utf-8")


def new_http_client(transport: httpx.BaseTransport | None = None) -> httpx.Client:
    return httpx.Client(
        base_url=API_URL,
        timeout=30,
        transport=transport,
        headers={
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": API_VERSION,
            "User-Agent": "columba",
        },
    )


def _check(response: httpx.Response) -> httpx.Response:
    if response.is_success:
        return response
    try:
        message = response.json().get("message", "")
    except ValueError:
        message = response.text[:200]
    raise GitHubError(
        response.status_code,
        response.request.method,
        response.request.url.path,
        message,
    )


@dataclass
class _Token:
    value: str
    expires_at: datetime


class GitHubApp:
    """Mints scoped installation tokens for one organization's installation."""

    def __init__(
        self,
        *,
        app_id: int,
        org: str,
        private_key: str,
        scopes: dict[Role, dict[str, Any]],
        http: httpx.Client,
        clock: Callable[[], float] = time.time,
    ):
        self._app_id = app_id
        self._org = org
        self._private_key = private_key
        self._scopes = scopes
        self._http = http
        self._clock = clock
        self._installation_id: int | None = None
        self._tokens: dict[Role, _Token] = {}

    @classmethod
    def from_config(cls, cfg: Config, http: httpx.Client) -> GitHubApp:
        return cls(
            app_id=cfg.github.app_id,
            org=cfg.github.org,
            private_key=read_secret(cfg.github_app_key_path),
            scopes=role_scopes(cfg),
            http=http,
        )

    def app_jwt(self) -> str:
        now = int(self._clock())
        payload = {"iat": now - 60, "exp": now + 9 * 60, "iss": str(self._app_id)}
        return jwt.encode(payload, self._private_key, algorithm="RS256")

    def _as_app(self, method: str, path: str, **kwargs: Any) -> Any:
        headers = {"Authorization": f"Bearer {self.app_jwt()}"}
        return _check(self._http.request(method, path, headers=headers, **kwargs))

    def app_info(self) -> dict[str, Any]:
        return self._as_app("GET", "/app").json()

    def installation_id(self) -> int:
        if self._installation_id is None:
            data = self._as_app("GET", f"/orgs/{self._org}/installation").json()
            self._installation_id = int(data["id"])
        return self._installation_id

    def token(self, role: Role) -> str:
        now = datetime.fromtimestamp(self._clock(), UTC)
        cached = self._tokens.get(role)
        if cached and cached.expires_at - TOKEN_MARGIN > now:
            return cached.value
        data = self._as_app(
            "POST",
            f"/app/installations/{self.installation_id()}/access_tokens",
            json=self._scopes[role],
        ).json()
        expires_at = datetime.fromisoformat(data["expires_at"].replace("Z", "+00:00"))
        self._tokens[role] = _Token(data["token"], expires_at)
        return data["token"]

    def mint(self, scope: dict[str, Any]) -> str:
        """A new installation token with exactly this scope, never cached.

        For a review container's read-only token (story 1.4b): each review
        gets its own, and no other caller can be handed it.
        """
        data = self._as_app(
            "POST",
            f"/app/installations/{self.installation_id()}/access_tokens",
            json=scope,
        ).json()
        return data["token"]

    def revoke(self, token: str) -> None:
        """Revoke one installation token, authenticated as that token
        (DELETE /installation/token). The cached role tokens stay valid."""
        _check(
            self._http.request(
                "DELETE",
                "/installation/token",
                headers={"Authorization": f"Bearer {token}"},
            )
        )

    def client(self, role: Role) -> GitHub:
        return GitHub(self._http, lambda: self.token(role))


class GitHub:
    """A small REST client that authenticates every call with one role's token."""

    def __init__(self, http: httpx.Client, token: Callable[[], str]):
        self._http = http
        self._token = token

    def _request(self, method: str, url: str, **kwargs: Any) -> httpx.Response:
        headers = {"Authorization": f"Bearer {self._token()}"}
        return _check(self._http.request(method, url, headers=headers, **kwargs))

    def get(self, path: str, params: dict[str, Any] | None = None) -> Any:
        return self._request("GET", path, params=params).json()

    def paginate(
        self, path: str, params: dict[str, Any] | None = None, *, key: str | None = None
    ) -> Iterator[Any]:
        """Yield items across pages, following the Link header.

        `key` names the list inside an object response, for endpoints such as
        GET /installation/repositories that wrap their list.
        """
        url: str | None = path
        query: dict[str, Any] | None = {"per_page": 100, **(params or {})}
        while url:
            response = self._request("GET", url, params=query)
            data = response.json()
            yield from data[key] if key else data
            url = response.links.get("next", {}).get("url")
            query = None  # the next URL already carries the query
