from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any

import httpx
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from columba import config
from columba.controller.github import new_http_client

BASE_CONFIG: dict[str, Any] = {
    "mode": "dry-run",
    "github": {
        "org": "acme",
        "app_id": 42,
        "roster_team": "staff",
        "alerts_repo": "columba",
        "bot_allowlist": ["helper-bot[bot]"],
    },
    "repos": {"site": {"base_branches": ["18.0"]}},
    # the tests' estimates were written at the old 0.50 base (the default
    # is 5 since E7's milestone 2, L1)
    "spend": {"monthly_cap_usd": 200, "estimate_base_usd": 0.5},
}


def orchestrator_instructions() -> str:
    """The orchestrator's prompt followed by the reference files it reads on
    demand: together, what the orchestrator is told."""
    from columba.controller import launcher

    names = ("orchestrator.md", *launcher.REFERENCE_FILES)
    return "\n".join((launcher.AGENTS_DIR / name).read_text() for name in names)


@pytest.fixture
def cfg(tmp_path):
    return config.parse(
        {**BASE_CONFIG, "e2e": {"stack_dir": str(tmp_path / "stack")}},
        secrets_dir=str(tmp_path / "secrets"),
    )


@pytest.fixture(scope="session")
def rsa_key():
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.TraditionalOpenSSL,
        serialization.NoEncryption(),
    ).decode()
    return key, pem


Handler = Callable[[httpx.Request], httpx.Response | dict | list]


class FakeGitHub:
    """Routes (METHOD, path) to canned responses and records every request."""

    def __init__(self) -> None:
        self.routes: dict[tuple[str, str], Handler | dict | list | int] = {}
        self.requests: list[httpx.Request] = []

    def on(self, method: str, path: str, response: Handler | dict | list | int):
        self.routes[(method, path)] = response

    def calls(self, method: str, path: str) -> list[httpx.Request]:
        return [r for r in self.requests if r.method == method and r.url.path == path]

    def _handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        route = self.routes.get((request.method, request.url.path))
        if route is None:
            return httpx.Response(404, json={"message": "Not Found"})
        if isinstance(route, int):
            return httpx.Response(route, json={"message": f"status {route}"})
        if callable(route):
            result = route(request)
            if isinstance(result, httpx.Response):
                return result
            route = result
        return httpx.Response(200, content=json.dumps(route).encode())

    def http(self) -> httpx.Client:
        return new_http_client(httpx.MockTransport(self._handle))


@pytest.fixture
def fake():
    return FakeGitHub()
