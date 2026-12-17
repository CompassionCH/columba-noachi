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
from threading import Lock
from typing import Any

import httpx
import jwt

from columba.config import Config

API_URL = "https://api.github.com"
API_VERSION = "2026-03-10"
TOKEN_MARGIN = timedelta(minutes=5)


class GitHubError(RuntimeError):
    def __init__(self, status: int, method: str, path: str, message: str | None = None):
        diagnostic = f"GitHub {method} {path} -> {status}"
        super().__init__(f"{diagnostic}: {message}" if message else diagnostic)
        self.status = status


class SecretFileError(RuntimeError):
    pass


class Role(StrEnum):
    """What a token is for. Each role gets its own scoped token."""

    READER = "reader"  # PRs, code, roster; watched repos plus read_repos
    PUBLISHER = "publisher"  # comments, reviews, checks on the watched repos
    ALERTS = "alerts"  # issues on the alerts repo
    INVENTORY = "inventory"  # metadata only: which repos the App can see


def role_scopes(cfg: Config) -> dict[Role, dict[str, Any]]:
    """Request bodies for POST /app/installations/{id}/access_tokens."""
    watched = [repo.name for repo in cfg.repos]
    # Story 7.3 D5: the reader also finds and fetches companion PRs.
    read = watched + [r for r in cfg.review.read_repos if r not in watched]
    return {
        Role.READER: {
            "repositories": read,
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
    # Errors also reach poll logs and SQLite. Never fall back to the raw body.
    try:
        data = response.json()
    except (ValueError, RecursionError):
        data = None
    message = data.get("message") if isinstance(data, dict) else None
    raise GitHubError(
        response.status_code,
        response.request.method,
        response.request.url.path,
        message if isinstance(message, str) else None,
    )


@dataclass
class _Token:
    value: str
    expires_at: datetime


@dataclass(frozen=True)
class WriteTiming:
    """Share pacing across clients. The caller holds the publication lock."""

    read: Callable[[], float | None]
    record: Callable[[float], None]


class _WritePacer:
    def __init__(self, sleep: Callable[[float], None], clock: Callable[[], float]):
        self.sleep = sleep
        self.clock = clock
        self.lock = Lock()
        self.last_write: float | None = None

    def send(
        self,
        send: Callable[[], httpx.Response],
        before_send: Callable[[], None] | None,
        timing: WriteTiming | None,
        retry_interval: float,
    ) -> httpx.Response:
        with self.lock:
            delay = 0
            for attempt in range(2):
                now = self.clock()
                shared = timing.read() if timing is not None else None
                # The persisted monotonic clock can be ahead after a reboot.
                last = max(
                    (
                        stamp
                        for stamp in (self.last_write, shared)
                        if stamp is not None and stamp <= now
                    ),
                    default=now - 1,
                )
                wait = max(delay, 1 - (now - last))
                if wait > 0:
                    self.sleep(wait)
                if before_send is not None:
                    before_send()
                if timing is not None:
                    timing.record(self.clock())
                try:
                    response = send()
                finally:
                    self.last_write = self.clock()
                    if timing is not None:
                        timing.record(self.last_write)
                if attempt or response.status_code not in (403, 429):
                    return response
                retry_after = response.headers.get("retry-after", "")
                delay = max(
                    retry_interval,
                    (
                        int(retry_after)
                        if retry_after.isascii() and retry_after.isdigit()
                        else 60
                    ),
                )
            raise AssertionError("unreachable")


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
        sleep: Callable[[float], None] = time.sleep,
        monotonic: Callable[[], float] = time.monotonic,
    ):
        self._app_id = app_id
        self._org = org
        self._private_key = private_key
        self._scopes = scopes
        self._http = http
        self._clock = clock
        self._writes = _WritePacer(sleep, monotonic)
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

    def bot_login(self) -> str:
        """The author GitHub shows on what the App writes."""
        return f"{self.app_info()['slug']}[bot]"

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

    def client(
        self,
        role: Role,
        *,
        write_timing: WriteTiming | None = None,
        own_pace: bool = False,
    ) -> GitHub:
        """`own_pace`: when GitHub makes this client's write wait, no other
        client's write waits with it."""
        paced = self._writes
        if own_pace:
            paced = _WritePacer(paced.sleep, paced.clock)
        return GitHub(
            self._http,
            lambda: self.token(role),
            _writes=paced,
            write_timing=write_timing,
        )


class GitHub:
    """A small REST client that authenticates every call with one role's token."""

    def __init__(
        self,
        http: httpx.Client,
        token: Callable[[], str],
        *,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
        _writes: _WritePacer | None = None,
        write_timing: WriteTiming | None = None,
    ):
        self._http = http
        self._token = token
        self._writes = _writes or _WritePacer(sleep, clock)
        self._timing = write_timing

    def _request(self, method: str, url: str, **kwargs: Any) -> httpx.Response:
        headers = {"Authorization": f"Bearer {self._token()}"}
        return _check(self._http.request(method, url, headers=headers, **kwargs))

    def get(self, path: str, params: dict[str, Any] | None = None) -> Any:
        return self._request("GET", path, params=params).json()

    def _write(
        self,
        method: str,
        path: str,
        json: dict[str, Any],
        before_send: Callable[[], None] | None = None,
        retry_interval: float = 0,
    ) -> Any:
        headers = {"Authorization": f"Bearer {self._token()}"}
        response = self._writes.send(
            lambda: self._http.request(method, path, headers=headers, json=json),
            before_send,
            self._timing,
            retry_interval,
        )
        return _check(response).json()

    def post(
        self,
        path: str,
        json: dict[str, Any],
        *,
        before_send: Callable[[], None] | None = None,
    ) -> Any:
        return self._write("POST", path, json, before_send)

    def patch(
        self,
        path: str,
        json: dict[str, Any],
        *,
        before_send: Callable[[], None] | None = None,
        retry_interval: float = 0,
    ) -> Any:
        return self._write("PATCH", path, json, before_send, retry_interval)

    def paginate(
        self, path: str, params: dict[str, Any] | None = None, *, key: str | None = None
    ) -> Iterator[Any]:
        """Yield items across pages, following the Link header.

        `key` names the list inside an object response, for endpoints such as
        GET /installation/repositories that wrap their list. A page that is
        not a list raises GitHubError: a listing is never read as empty.
        """
        url: str | None = path
        query: dict[str, Any] | None = {"per_page": 100, **(params or {})}
        while url:
            response = self._request("GET", url, params=query)
            data = response.json()
            if key:
                data = data.get(key) if isinstance(data, dict) else None
            if not isinstance(data, list):
                raise GitHubError(
                    response.status_code,
                    "GET",
                    response.request.url.path,
                    "expected a list",
                )
            yield from data
            url = response.links.get("next", {}).get("url")
            query = None  # the next URL already carries the query
