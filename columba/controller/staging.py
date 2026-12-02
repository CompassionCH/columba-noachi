"""The staging proxy: phase B's only road to staging Connect (story 5.2,
ADR 0010, ADR 0001).

Odoo and the review agent share the container, so no staging credential
may enter it. The clone gets dummy Connect parameters and this proxy's
URLs, which carry the review's metering token:

- `/t/<token>/token`: the proxy asks staging's token server for a bearer
  with the staging client and secret, keeps it on the host for the review,
  and answers Odoo with the dummy `columba-dummy-token`;
- `/t/<token>/connect/<rest>`: forwarded to `connect_url + <rest>` with the
  staging API key and the kept bearer in place of the dummies; the answer
  comes back with any credential in it replaced by a dummy.

A token works only while its review's staging window is open: from the
hand-over's `go` to the end of phase B (D8). Phase A never reaches staging.

The credentials live only in this process's memory. Logs carry the review
id, method, route, status and duration, never a token, a query string, a
header value or a credential (D6).
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import threading
import time
from collections.abc import Mapping
from contextlib import suppress
from dataclasses import dataclass, field
from urllib.parse import quote, unquote

import aiohttp
import yaml
from aiohttp import web
from multidict import CIMultiDict
from yarl import URL

from columba.config import Config
from columba.controller.github import SecretFileError, read_secret
from columba.controller.ledger import TokenStore
from columba.controller.proxy import SERVER_KWARGS, UPSTREAM_TIMEOUT, _hop_by_hop
from columba.controller.state import State

log = logging.getLogger("columba.staging")

STAGING_FILE = "staging.yaml"
# The keys phase B needs, under `connect:` (connect_token_cert serves
# inbound calls from Connect, out of scope).
CONNECT_KEYS = (
    "connect_url",
    "connect_api_key",
    "connect_client",
    "connect_secret",
    "connect_token_server",
)
# wiring.json's `staging` (README E5, contract C3)
STAGING, CONNECT_FAKE = "staging", "connect_fake"
DUMMY = "columba-dummy"
DUMMY_TOKEN = "columba-dummy-token"
# What the hand-over sets on the clone (D3); Odoo reads them through
# res.config.settings.get_param.
DUMMY_PARAMETERS: Mapping[str, str] = {
    "message_center_compassion.connect_api_key": DUMMY,
    "message_center_compassion.connect_client": DUMMY,
    "message_center_compassion.connect_secret": DUMMY,
}
DEFAULT_SCOPE = "connect/read-write"  # onramp_connector.get_gmc_token's
# A kept bearer is renewed this long before staging says it expires.
TOKEN_MARGIN_SECONDS = 60.0
# D4: writes refused on the shared test system, (method, lowercased path
# fragment). Easy to extend.
REFUSED_WRITES: tuple[tuple[str, str], ...] = (
    ("POST", "/dataprotection"),
    ("PUT", "egresscontrol"),
)
_ROUTE = re.compile(r"^/t/([A-Za-z0-9_-]{1,200})(/.*)$")
_DROPPED_REQUEST_HEADERS = frozenset(
    # Host is staging's; the other three are set again by the proxy
    {"host", "authorization", "accept-encoding", "content-length"}
)


# -- credentials ------------------------------------------------------------


@dataclass(frozen=True)
class Credentials:
    """The staging Connect credentials, read once by path. Never printed."""

    url: str = field(repr=False)
    api_key: str = field(repr=False)
    client: str = field(repr=False)
    secret: str = field(repr=False)
    token_server: str = field(repr=False)


def _is_origin_url(value: str) -> bool:
    try:
        url = URL(value)
    except ValueError:
        return False
    return url.scheme in ("http", "https") and bool(url.host)


def load_credentials(cfg: Config) -> Credentials | None:
    """`$COLUMBA_SECRETS_DIR/staging.yaml`'s Connect keys, or None (the
    proxy stays off) with one line in the log saying why: key names only,
    never a value or a parser message (it may quote the file)."""
    path = cfg.secrets_dir / STAGING_FILE
    if not path.exists():
        log.info("staging proxy off: no %s; phase B keeps connect_fake", STAGING_FILE)
        return None
    try:
        data = yaml.safe_load(read_secret(path))
    except SecretFileError as error:
        log.warning("staging proxy off: %s; phase B keeps connect_fake", error)
        return None
    except (OSError, UnicodeError, yaml.YAMLError) as error:
        log.warning(
            "staging proxy off: %s unreadable (%s); phase B keeps connect_fake",
            STAGING_FILE,
            type(error).__name__,
        )
        return None
    connect = data.get("connect") if isinstance(data, dict) else None
    if not isinstance(connect, dict):
        log.warning(
            "staging proxy off: %s has no connect section; phase B keeps connect_fake",
            STAGING_FILE,
        )
        return None
    missing = [
        key
        for key in CONNECT_KEYS
        if not isinstance(connect.get(key), str) or not connect[key].strip()
    ]
    bad = [
        key
        for key in ("connect_url", "connect_token_server")
        if key not in missing and not _is_origin_url(connect[key].strip())
    ]
    if missing or bad:
        log.warning(
            "staging proxy off: %s connect keys missing or empty %s, not http(s)"
            " URLs %s; phase B keeps connect_fake",
            STAGING_FILE,
            missing,
            bad,
        )
        return None
    values = {key: connect[key].strip() for key in CONNECT_KEYS}
    return Credentials(
        url=values["connect_url"],
        api_key=values["connect_api_key"],
        client=values["connect_client"],
        secret=values["connect_secret"],
        token_server=values["connect_token_server"],
    )


# -- the staging window (D8) --------------------------------------------------


@dataclass
class _Open:
    calls: int = 0
    scope: str = DEFAULT_SCOPE
    bearer: str | None = field(default=None, repr=False)
    renew_at: float = 0.0


class Window:
    """The reviews whose phase B may reach staging now, with what the proxy
    keeps for each (its call count and staging bearer). In memory, shared
    between the launcher's threads and the proxy's: a restart starts empty."""

    CLOSED, CAPPED = "closed", "capped"

    def __init__(self, clock=time.monotonic) -> None:
        self._lock = threading.Lock()
        self._open: dict[str, _Open] = {}
        self._clock = clock

    def open(self, review_id: str) -> None:
        with self._lock:
            self._open[review_id] = _Open()
        log.info("review %s: staging window open", review_id)

    def close(self, review_id: str) -> None:
        with self._lock:
            was = self._open.pop(review_id, None)
        if was is not None:
            log.info(
                "review %s: staging window closed after %d call(s)",
                review_id,
                was.calls,
            )

    def is_open(self, review_id: str) -> bool:
        with self._lock:
            return review_id in self._open

    def admit(self, review_id: str, max_calls: int) -> str | None:
        """Count one call: None to serve it, CLOSED or CAPPED to refuse."""
        with self._lock:
            entry = self._open.get(review_id)
            if entry is None:
                return self.CLOSED
            if entry.calls >= max_calls:
                return self.CAPPED
            entry.calls += 1
            return None

    def bearer(self, review_id: str) -> tuple[str | None, str]:
        """The review's kept bearer if still fresh, and its scope."""
        with self._lock:
            entry = self._open.get(review_id)
            if entry is None:
                return None, DEFAULT_SCOPE
            fresh = entry.bearer is not None and self._clock() < entry.renew_at
            return (entry.bearer if fresh else None), entry.scope

    def keep(self, review_id: str, bearer: str, expires_in: float, scope: str) -> bool:
        """Keep a new bearer; False when the window closed meanwhile."""
        with self._lock:
            entry = self._open.get(review_id)
            if entry is None:
                return False
            entry.bearer, entry.scope = bearer, scope
            entry.renew_at = self._clock() + expires_in - TOKEN_MARGIN_SECONDS
            return True


# -- the proxy ------------------------------------------------------------------


class _Upstream(Exception):
    """Staging did not answer usably. The message is controller text."""

    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status


def _refusal(status: int, message: str) -> web.Response:
    # `Error`: where Odoo's Connect callers read an error's message
    # (e.g. child_compassion's global child search), so the reason shows.
    return web.json_response({"Error": f"Columba: {message}"}, status=status)


def _variants(value: str) -> list[str]:
    encoded = quote(value, safe="")
    return [value, encoded] if encoded != value else [value]


class StagingProxy:
    def __init__(
        self,
        cfg: Config,
        state: State,
        credentials: Credentials,
        window: Window,
        *,
        timeout: aiohttp.ClientTimeout = UPSTREAM_TIMEOUT,
    ) -> None:
        self._creds = credentials
        self._base = URL(credentials.url)
        self._window = window
        self._tokens = TokenStore(state)
        self._max_calls = cfg.e2e.staging_max_calls
        self._timeout = timeout
        self._session: aiohttp.ClientSession | None = None
        self._fetching: dict[str, asyncio.Lock] = {}

    def __repr__(self) -> str:
        return "<StagingProxy>"

    async def on_startup(self, app: web.Application) -> None:
        self._session = aiohttp.ClientSession(
            timeout=self._timeout, cookie_jar=aiohttp.DummyCookieJar()
        )

    async def on_cleanup(self, app: web.Application) -> None:
        if self._session is not None:
            await self._session.close()

    async def handle(self, request: web.Request) -> web.StreamResponse:
        started = time.monotonic()
        review, route, status = "-", "-", 500
        try:
            match = _ROUTE.match(request.rel_url.raw_path)
            if match is None:
                status = 404
                return _refusal(404, "not found")
            token, route = match.groups()
            route = route[:200]
            info = self._tokens.lookup(token)
            if info is None:
                status = 403
                return _refusal(403, "staging Connect is closed for this token")
            review = info.review_id
            verdict = self._window.admit(review, self._max_calls)
            if verdict == Window.CLOSED:
                status = 403
                return _refusal(403, "staging Connect is closed for this token")
            if verdict == Window.CAPPED:
                status = 429
                return _refusal(429, "this review reached its staging call limit")
            try:
                if route == "/token":
                    response = await self._token(request, review)
                elif route.startswith("/connect/"):
                    response = await self._connect(
                        request, review, match.group(2)[len("/connect/") :]
                    )
                else:
                    response = _refusal(404, "not found")
            except _Upstream as error:
                response = _refusal(error.status, str(error))
            status = response.status
            return response
        except Exception as error:  # noqa: BLE001 - never a message: it may hold a URL
            log.error("staging call failed (%s)", type(error).__name__)
            status = 500
            return _refusal(500, "internal error")
        finally:
            log.info(
                "staging review=%s %s %s %d %.2fs",
                review,
                request.method,
                route,
                status,
                time.monotonic() - started,
            )

    # /token

    async def _token(self, request: web.Request, review: str) -> web.Response:
        if request.method != "POST":
            return _refusal(405, "method not allowed")
        raw = await request.read()
        scope = DEFAULT_SCOPE
        for pair in raw.decode("utf-8", "replace").split("&"):
            name, _, value = pair.partition("=")
            if unquote(name) == "scope" and value:
                scope = unquote(value.replace("+", " "))
        _, expires_in, token_type = await self._fetch(review, scope)
        return web.json_response(
            {
                "token_type": token_type,
                "access_token": DUMMY_TOKEN,
                "expires_in": expires_in,
            }
        )

    async def _fetch(self, review: str, scope: str) -> tuple[str, int, str]:
        """A new staging bearer for the review, kept on the host."""
        assert self._session is not None, "the staging proxy has not started"
        try:
            async with self._session.post(
                self._creds.token_server,
                data={"grant_type": "client_credentials", "scope": scope},
                headers={
                    "Authorization": aiohttp.encode_basic_auth(
                        self._creds.client, self._creds.secret
                    )
                },
                allow_redirects=False,
            ) as answer:
                status = answer.status
                body = await answer.read()
        except TimeoutError:
            raise _Upstream(504, "staging token server timed out") from None
        except aiohttp.ClientError as error:
            log.warning("staging token server unreachable (%s)", type(error).__name__)
            raise _Upstream(502, "staging token server unreachable") from None
        if status != 200:
            raise _Upstream(502, f"staging token server answered {status}")
        try:
            data = json.loads(body)
        except (ValueError, RecursionError):
            data = None
        bearer = data.get("access_token") if isinstance(data, dict) else None
        if not isinstance(bearer, str) or not bearer:
            raise _Upstream(502, "staging token server gave no token")
        expires = data.get("expires_in")
        try:
            expires_in = int(expires) if expires not in (None, "") else 3600
        except (TypeError, ValueError):
            expires_in = 3600
        token_type = data.get("token_type")
        if not isinstance(token_type, str) or not re.fullmatch(r"\w{1,20}", token_type):
            token_type = "Bearer"
        if not self._window.keep(review, bearer, expires_in, scope):
            raise _Upstream(403, "staging Connect is closed for this token")
        return bearer, expires_in, token_type

    # /connect/<rest>

    def _target(self, rest: str) -> URL | None:
        """`connect_url + rest`, or None when it may leave connect_url."""
        decoded = unquote(rest)
        if (
            not rest
            or rest.startswith("/")
            or decoded.startswith("/")
            or ".." in decoded
            or "\\" in decoded
        ):
            return None
        try:
            url = URL(self._creds.url + rest, encoded=True)
        except ValueError:
            return None
        base = self._base
        if (url.scheme, url.host, url.port) != (base.scheme, base.host, base.port):
            return None
        return url

    async def _connect(
        self, request: web.Request, review: str, rest: str
    ) -> web.Response:
        assert self._session is not None, "the staging proxy has not started"
        target = self._target(rest)
        if target is None:
            return _refusal(403, "this path leaves staging Connect")
        path = "/" + unquote(rest).lower()
        for method, fragment in REFUSED_WRITES:
            if request.method == method and fragment in path:
                return _refusal(403, "this write is refused on staging Connect")
        query = [
            (name, value)
            for name, value in request.rel_url.query.items()
            if name != "api_key"
        ]
        query.append(("api_key", self._creds.api_key))
        target = target.with_query(query)
        bearer = await self._bearer(review)
        stop = _hop_by_hop(request.headers) | _DROPPED_REQUEST_HEADERS
        headers: CIMultiDict[str] = CIMultiDict(
            (name, value)
            for name, value in request.headers.items()
            if name.lower() not in stop
        )
        headers["Authorization"] = f"Bearer {bearer}"
        headers["Accept-Encoding"] = "identity"
        body = await request.read()
        try:
            async with self._session.request(
                request.method,
                target,
                data=body or None,
                headers=headers,
                allow_redirects=False,
                skip_auto_headers=[
                    h for h in ("User-Agent", "Content-Type") if h not in headers
                ],
            ) as answer:
                payload = await answer.read()
                status, reason = answer.status, answer.reason
                upstream_headers = answer.headers
        except TimeoutError:
            return _refusal(504, "staging Connect timed out")
        except aiohttp.ClientError as error:
            log.warning("staging Connect unreachable (%s)", type(error).__name__)
            return _refusal(502, "staging Connect unreachable")
        secrets = self._secrets(bearer)
        # the body comes back decoded: its encoding and length are new
        drop = _hop_by_hop(upstream_headers) | {"content-encoding"}
        out: CIMultiDict[str] = CIMultiDict()
        for name, value in upstream_headers.items():
            if name.lower() not in drop:
                out.add(name, _scrub_text(value, secrets))
        return web.Response(
            status=status,
            reason=reason,
            body=_scrub_bytes(payload, secrets),
            headers=out,
        )

    async def _bearer(self, review: str) -> str:
        """The review's kept staging bearer, fetched first if it has none or
        it expired (one fetch at a time per review)."""
        bearer, scope = self._window.bearer(review)
        if bearer is not None:
            return bearer
        lock = self._fetching.setdefault(review, asyncio.Lock())
        async with lock:
            bearer, scope = self._window.bearer(review)
            if bearer is None:
                bearer, _, _ = await self._fetch(review, scope)
        return bearer

    def _secrets(self, bearer: str) -> list[tuple[str, str]]:
        """(value, dummy) pairs, longest first."""
        creds = self._creds
        pairs = [
            (variant, dummy)
            for value, dummy in (
                (creds.api_key, DUMMY),
                (creds.client, DUMMY),
                (creds.secret, DUMMY),
                (bearer, DUMMY_TOKEN),
            )
            for variant in _variants(value)
        ]
        return sorted(pairs, key=lambda pair: len(pair[0]), reverse=True)


def _scrub_text(text: str, secrets: list[tuple[str, str]]) -> str:
    for value, dummy in secrets:
        text = text.replace(value, dummy)
    return text


def _scrub_bytes(data: bytes, secrets: list[tuple[str, str]]) -> bytes:
    for value, dummy in secrets:
        data = data.replace(value.encode(), dummy.encode())
    return data


STAGING_KEY = web.AppKey("staging", StagingProxy)


def create_app(
    cfg: Config,
    state: State,
    credentials: Credentials,
    window: Window,
    *,
    timeout: aiohttp.ClientTimeout = UPSTREAM_TIMEOUT,
) -> web.Application:
    proxy = StagingProxy(cfg, state, credentials, window, timeout=timeout)
    app = web.Application()
    app[STAGING_KEY] = proxy
    app.on_startup.append(proxy.on_startup)
    app.on_cleanup.append(proxy.on_cleanup)
    app.router.add_route("*", "/{tail:.*}", proxy.handle)
    return app


# -- what the launcher and the hand-over see ------------------------------------


class Staging:
    """The staging proxy, served on its own thread and loop (as the metering
    proxy's ProxyThread), and its window. The launcher gets this object
    only when the proxy runs."""

    def __init__(self, cfg: Config, credentials: Credentials) -> None:
        self.cfg = cfg
        self.window = Window()
        self.port = 0
        self._credentials = credentials
        self._ready = threading.Event()
        self._error: BaseException | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._stopping: asyncio.Event | None = None
        self.thread = threading.Thread(
            target=self._main, name="columba-staging", daemon=True
        )

    def __repr__(self) -> str:
        return "<Staging>"

    def urls(self, proxy_token: str) -> tuple[str, str]:
        """Odoo's (connect_url, connect_token_server) for this review (D2)."""
        base = self.cfg.e2e.staging_url_in_container.rstrip("/")
        return f"{base}/t/{proxy_token}/connect/", f"{base}/t/{proxy_token}/token"

    def start(self, timeout: float = 60.0) -> None:
        self.thread.start()
        if not self._ready.wait(timeout):
            raise RuntimeError("the staging proxy did not start in time")
        if self._error is not None:
            self.thread.join()
            raise self._error

    def stop(self) -> None:
        loop, stopping = self._loop, self._stopping
        if loop is not None and stopping is not None and self.thread.is_alive():
            with suppress(RuntimeError):
                loop.call_soon_threadsafe(stopping.set)
        if self.thread.is_alive():
            self.thread.join()

    def _main(self) -> None:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        try:
            loop.run_until_complete(self._serve())
        except BaseException as e:  # never leave start() waiting
            if not self._ready.is_set():
                self._error = e
                self._ready.set()
            else:
                log.error("staging proxy stopped: %s", type(e).__name__)
        finally:
            loop.close()

    async def _serve(self) -> None:
        self._loop = asyncio.get_running_loop()
        self._stopping = asyncio.Event()
        state = State(self.cfg.db_path)
        try:
            app = create_app(self.cfg, state, self._credentials, self.window)
            runner = web.AppRunner(
                app, handle_signals=False, handler_cancellation=True, **SERVER_KWARGS
            )
            await runner.setup()
            try:
                host = self.cfg.proxy.listen_host
                site = web.TCPSite(runner, host, self.cfg.e2e.staging_proxy_port)
                await site.start()
                self.port = runner.addresses[0][1]
                log.info("staging proxy on http://%s:%d", host, self.port)
                self._ready.set()
                await self._stopping.wait()
            finally:
                await runner.cleanup()
        finally:
            state.db.close()


def start(cfg: Config) -> Staging | None:
    """The staging proxy when staging.yaml holds its keys and it starts;
    None otherwise (said once in the log): phase B keeps connect_fake."""
    credentials = load_credentials(cfg)
    if credentials is None:
        return None
    staging = Staging(cfg, credentials)
    try:
        staging.start()
    except Exception as error:  # noqa: BLE001 - reviews run with connect_fake
        log.error(
            "staging proxy not started (%s); phase B keeps connect_fake",
            type(error).__name__,
        )
        return None
    return staging
