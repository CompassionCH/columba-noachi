import json
from datetime import UTC, datetime, timedelta

import httpx
import jwt
import pytest

from columba.controller.github import (
    GitHubApp,
    GitHubError,
    Role,
    SecretFileError,
    read_secret,
    role_scopes,
)

NOW = 1_800_000_000.0


def _expiry(minutes: int) -> str:
    when = datetime.fromtimestamp(NOW, UTC) + timedelta(minutes=minutes)
    return when.isoformat().replace("+00:00", "Z")


def make_app(cfg, fake, rsa_key, clock=lambda: NOW):
    fake.on("GET", "/orgs/acme/installation", {"id": 7})
    return GitHubApp(
        app_id=cfg.github.app_id,
        org=cfg.github.org,
        private_key=rsa_key[1],
        scopes=role_scopes(cfg),
        http=fake.http(),
        clock=clock,
    )


def test_app_jwt_is_short_lived_and_names_the_app(cfg, fake, rsa_key):
    app = make_app(cfg, fake, rsa_key)
    claims = jwt.decode(
        app.app_jwt(),
        rsa_key[0].public_key(),
        algorithms=["RS256"],
        options={"verify_exp": False, "verify_iat": False},
    )
    assert claims["iss"] == "42"
    assert claims["exp"] - claims["iat"] <= 600  # GitHub's 10-minute limit
    assert claims["iat"] < NOW  # backdated for clock drift


def test_each_role_gets_only_its_scope(cfg, fake, rsa_key):
    bodies = []

    def mint(request):
        bodies.append(json.loads(request.content))
        return {"token": f"t{len(bodies)}", "expires_at": _expiry(60)}

    fake.on("POST", "/app/installations/7/access_tokens", mint)
    app = make_app(cfg, fake, rsa_key)
    app.token(Role.READER)
    app.token(Role.PUBLISHER)
    app.token(Role.ALERTS)

    reader, publisher, alerts = bodies
    assert reader == {
        "repositories": ["site"],
        "permissions": {
            "contents": "read",
            "pull_requests": "read",
            "members": "read",
        },
    }
    assert publisher["permissions"] == {"pull_requests": "write", "checks": "write"}
    assert alerts == {"repositories": ["columba"], "permissions": {"issues": "write"}}
    assert all("contents" not in b["permissions"] for b in (publisher, alerts))


def test_token_is_cached_until_near_expiry(cfg, fake, rsa_key):
    now = [NOW]
    fake.on(
        "POST",
        "/app/installations/7/access_tokens",
        lambda r: {"token": "tok", "expires_at": _expiry(60)},
    )
    app = make_app(cfg, fake, rsa_key, clock=lambda: now[0])
    app.token(Role.READER)
    now[0] += 50 * 60  # 10 minutes left: still cached
    app.token(Role.READER)
    assert len(fake.calls("POST", "/app/installations/7/access_tokens")) == 1
    now[0] += 6 * 60  # 4 minutes left: refreshed
    app.token(Role.READER)
    assert len(fake.calls("POST", "/app/installations/7/access_tokens")) == 2


def test_api_calls_carry_the_token_and_follow_pages(cfg, fake, rsa_key):
    fake.on(
        "POST",
        "/app/installations/7/access_tokens",
        lambda r: {"token": "tok", "expires_at": _expiry(60)},
    )

    def pulls(request):
        assert request.headers["Authorization"] == "Bearer tok"
        assert request.headers["X-GitHub-Api-Version"] == "2026-03-10"
        if request.url.params.get("page") == "2":
            return [{"number": 2}]
        return httpx.Response(
            200,
            json=[{"number": 1}],
            headers={"Link": '<https://api.github.com/x/pulls?page=2>; rel="next"'},
        )

    fake.on("GET", "/x/pulls", pulls)
    app = make_app(cfg, fake, rsa_key)
    numbers = [p["number"] for p in app.client(Role.READER).paginate("/x/pulls")]
    assert numbers == [1, 2]


def test_errors_name_the_call_not_the_token(cfg, fake, rsa_key):
    fake.on("POST", "/app/installations/7/access_tokens", 422)
    app = make_app(cfg, fake, rsa_key)
    with pytest.raises(GitHubError) as err:
        app.token(Role.READER)
    assert err.value.status == 422
    assert "access_tokens" in str(err.value)


def test_secret_file_must_be_private(tmp_path):
    secret = tmp_path / "github-app.pem"
    secret.write_text("x")
    secret.chmod(0o644)
    with pytest.raises(SecretFileError, match="chmod 600"):
        read_secret(secret)
    secret.chmod(0o600)
    assert read_secret(secret) == "x"
    with pytest.raises(SecretFileError, match="missing"):
        read_secret(tmp_path / "absent.key")


# --- story 1.5 gate r1: response shapes ----------------------------------------


def _client(fake):
    from columba.controller.github import GitHub

    return GitHub(fake.http(), lambda: "tok", sleep=lambda s: None)


@pytest.mark.parametrize(
    "body",
    [b'["not", "an", "object"]', b'{"message": ["x"]}', b"null", b"<html>bad"],
)
def test_error_bodies_of_any_shape_are_github_errors(fake, body):
    fake.on("POST", "/graphql", lambda r: httpx.Response(502, content=body))
    fake.on("GET", "/thing", lambda r: httpx.Response(404, content=body))
    with pytest.raises(GitHubError) as raised:
        _client(fake).post("/graphql", {"query": "{}"})
    assert raised.value.status == 502
    with pytest.raises(GitHubError):
        _client(fake).get("/thing")


@pytest.mark.parametrize(
    ("page", "key"),
    [
        ({"items": [1]}, None),  # an object where a list belongs
        ("text", None),
        (42, None),
        ({"repositories": {"a": 1}}, "repositories"),
        ([1, 2], "repositories"),
    ],
)
def test_every_page_must_be_a_list(fake, page, key):
    fake.on("GET", "/list", page)
    with pytest.raises(GitHubError):
        list(_client(fake).paginate("/list", key=key))


def test_a_bad_later_page_fails_the_whole_listing(fake):
    def pages(request):
        if request.url.params.get("page") == "2":
            return {"not": "a list"}
        link = '<https://api.github.com/list?page=2>; rel="next"'
        return httpx.Response(200, json=[1], headers={"link": link})

    fake.on("GET", "/list", pages)
    with pytest.raises(GitHubError):
        list(_client(fake).paginate("/list"))
