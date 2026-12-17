"""The sign of life Columba leaves on GitHub, and the outside check that
reads it (FR38, NFR4, story 9.3).

After a successful poll the controller writes the time into one issue of its
own repository (`incidents.sign_of_life`). A scheduled workflow there,
`.github/workflows/outside-check.yml`, runs this module: it opens one alert
issue when that time is too old or cannot be found, and closes it when
Columba polls again. Both issues hold a time and a link, nothing else.

Standard library only: the workflow runs it from a bare checkout.
"""

from __future__ import annotations

import json
import os
import re
import urllib.request
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

LATE_AFTER = timedelta(hours=2)  # NFR4
# Who writes each issue. GitHub leaves `performed_via_github_app` empty on an
# App's issues, so the App's ID in config/columba.yaml cannot tell.
COLUMBA = "columba-noachi[bot]"
WORKFLOW = "github-actions[bot]"
TITLE = "Columba: last poll"
SIGN_MARKER = "<!-- columba:last-poll -->"
ALERT_MARKER = "<!-- columba:alert outside last-poll -->"
RUNBOOK = (
    "https://github.com/CompassionCH/columba-noachi/blob/main/docs/operations.md"
    "#when-columba-has-stopped-polling"
)
_FORMAT = "%Y-%m-%d %H:%M UTC"
_TIME = re.compile(r"^Last recorded poll: `([^`]+)`$", re.MULTILINE)
_PAGE = 100


def sign(when: datetime) -> str:
    """The body of the issue the controller keeps."""
    return (
        f"Last recorded poll: `{when.astimezone(UTC):{_FORMAT}}`\n\n"
        "Columba rewrites this time about every 30 minutes while it polls"
        " GitHub. A workflow of this repository reads it every hour and opens"
        f" an alert when it is more than 2 hours old ([runbook]({RUNBOOK})).\n\n"
        f"{SIGN_MARKER}"
    )


def time_of(body: str) -> datetime | None:
    found = _TIME.search(body)
    try:
        return datetime.strptime(found[1], _FORMAT).replace(tzinfo=UTC)
    except (TypeError, ValueError):  # no such line, or no time in it
        return None


def wrote(login: str, issue: Any, marker: str) -> bool:
    """Whether this App wrote the issue, and its last line is this marker. In
    a public repository anyone may open an issue that holds the marker."""
    if not isinstance(issue, dict) or "pull_request" in issue:
        return False
    user, body = issue.get("user"), issue.get("body")
    lines = body.strip().splitlines() if isinstance(body, str) else []
    return (
        isinstance(user, dict)
        and user.get("type") == "Bot"
        and user.get("login") == login
        and bool(lines)
        and lines[-1].strip() == marker
    )


# --- the outside check ----------------------------------------------------------

Request = Callable[..., Any]  # (method, path, body=None) -> the decoded answer


def _issues(request: Request, path: str) -> list[dict[str, Any]]:
    """Every issue, open and closed: closing the sign of life loses nothing."""
    found: list[dict[str, Any]] = []
    page = 1
    while True:
        query = f"state=all&per_page={_PAGE}&page={page}"
        items = request("GET", f"{path}?{query}")
        found += items
        if len(items) < _PAGE:
            return found
        page += 1


def check(request: Request, repo: str, now: datetime) -> str:
    """Open or close the alert issue as the sign of life asks; what was done.
    Raises when GitHub cannot be read: the run fails, and nothing is opened."""
    path = f"/repos/{repo}/issues"
    issues = _issues(request, path)
    times = [time_of(i["body"]) for i in issues if wrote(COLUMBA, i, SIGN_MARKER)]
    last = max((t for t in times if t is not None), default=None)
    alerts = [
        i["number"]
        for i in issues
        if i["state"] == "open" and wrote(WORKFLOW, i, ALERT_MARKER)
    ]
    seen = f"last recorded poll: {last:{_FORMAT}}" if last else "no sign of life"
    if last is not None and now - last <= LATE_AFTER:
        for number in alerts:
            request("PATCH", f"{path}/{number}", {"state": "closed"})
        return f"{seen}; alerts closed: {len(alerts)}"
    if alerts:
        return f"{seen}; the alert is open already"
    what = (
        f"Columba's last recorded poll was at `{last:{_FORMAT}}`, more than 2 hours"
        " ago."
        if last is not None
        else "Columba's last poll could not be found in this repository at"
        f" `{now:{_FORMAT}}`."
    )
    body = (
        f"{what} Pull requests get no review until it polls again.\n\n"
        f"What to do: [runbook]({RUNBOOK}). This issue closes by itself once"
        f" Columba polls again.\n\n{ALERT_MARKER}"
    )
    request("POST", path, {"title": "Columba has stopped polling", "body": body})
    return f"{seen}; alert opened"


def main() -> None:
    api, token = os.environ["GITHUB_API_URL"], os.environ["GH_TOKEN"]

    def request(method: str, path: str, body: dict[str, Any] | None = None) -> Any:
        call = urllib.request.Request(
            api + path,
            method=method,
            data=None if body is None else json.dumps(body).encode(),
            headers={
                "Accept": "application/vnd.github+json",
                "Authorization": f"Bearer {token}",
                "Content-Type": "application/json",
                "User-Agent": "columba",
            },
        )
        with urllib.request.urlopen(call, timeout=30) as answer:
            return json.load(answer)

    print(check(request, os.environ["GITHUB_REPOSITORY"], datetime.now(UTC)))


if __name__ == "__main__":
    main()
