"""Environment incidents: what stops Columba itself, told to people (FR38,
story 8.5).

An incident is one problem, named by its `key`: while its issue is open
nothing is added, and the next occurrence after it was closed opens another
(`AlertSink.open_incident`). The text names a step, a module and the review
that met it: never data, a machine or a database's name.
"""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from columba.config import Config
from columba.controller import money
from columba.controller.github import GitHubApp
from columba.controller.state import State

log = logging.getLogger(__name__)

_KEY = re.compile(r"[a-z0-9-]{1,60}")
CLOSING = (
    "Close this issue once it is fixed. Nothing is added while it is open;"
    " if the problem comes back after that, a new issue is opened."
)


@dataclass(frozen=True)
class Incident:
    key: str  # one per problem: lower case, digits and dashes
    title: str
    text: str


def report(
    cfg: Config, state: State, app: GitHubApp, incident: Incident
) -> money.AlertOutcome:
    """Open the incident's issue (a local file outside live mode) unless it
    is open already. `state` is the calling thread's own."""
    if _KEY.fullmatch(incident.key) is None:
        raise ValueError("invalid incident key")
    log.warning("incident %s: %s", incident.key, incident.title)
    marker = money.alert_marker(money.INCIDENT, incident.key)
    alert = money.Alert(
        kind=money.INCIDENT,
        period=incident.key,
        title=f"Columba: {incident.title}",
        body=f"{incident.text}\n\n{CLOSING}\n\n{marker}",
    )
    return money.alert_sink(cfg, state, app).open_incident(alert)


# --- a review's environment -----------------------------------------------------

_DATABASES = {"anon": "the production copy", "scratch": "the scratch database"}
_STEPS = {
    "catch_up": "catch-up to the base branch",
    "install": "install",
    "upgrade": "upgrade",
    "fixtures": "fixtures",
    "probe": "schema probe",
    "isolate": "isolation",
    "rehearsal": "rehearsal",
}
# env-status.json's reasons that are not the pull request's. `ahead` and
# `replay` are expected, `pr_step_failed` is the pull request's.
_NOT_THE_PRS = {"base_step_failed", "stack_failed"}
_TEMPLATE = {
    "template_missing": "the template it is cloned from is missing",
    "template_too_old": "the template it is cloned from is too old",
}


def of_environment(status: Mapping[str, Any], review_id: str) -> list[Incident]:
    """What env-status.json (C3) says of Columba's own environment: each
    database that did not come up for a reason that is not the pull
    request's, whatever the other one did. The key holds the database and
    the step, not the module: while one is broken, a second module failing
    at the same step is the same thing to look into."""
    if status["e2e"] == "no_stack":
        return [
            Incident(
                "stack-missing",
                "the Odoo stack is missing",
                "A review ran without end-to-end tests: the Odoo stack is missing"
                f" or incomplete on Columba's side.\n\n{_seen(review_id)}",
            )
        ]
    if status["e2e"] != "runs":
        return []
    found = []
    for name, entry in status["databases"].items():
        database, reason = _DATABASES[name], entry["reason"]
        if entry["state"] == "failed" and reason in _NOT_THE_PRS:
            step = entry.get("step")
            words = _STEPS.get(step or "", "bring-up")
            why = (
                "in a module no pull request changes"
                if reason == "stack_failed"
                else "before any code of the pull request ran"
            )
            lines = [
                f"A review worked without {database}: its {words} failed {why}.",
                "",
                f"- Step: `{step or 'unknown'}`",
                f"- Module being loaded: {_code(entry.get('module'))}",
            ]
            key = f"{name}-{(step or 'bring-up').replace('_', '-')}"
            title = f"{database} does not come up ({words} failed)"
        elif entry["state"] == "unavailable" and reason in _TEMPLATE:
            lines = [f"A review worked without {database}: {_TEMPLATE[reason]}."]
            key, title = f"{name}-template", f"{database} is not available"
        else:
            continue
        text = "\n".join([*lines, "", _seen(review_id)])
        found.append(Incident(key, title, text))
    return found


def of_preparation(error: BaseException, review_id: str) -> Incident:
    """A review that could not start because its environment could not be
    prepared (`launcher.EnvironmentFailed`, whose text names a type)."""
    return Incident(
        "environment-preparation",
        "a review's environment could not be prepared",
        "A review did not start: the preparation of its databases and"
        f" configuration failed.\n\n- Error: `{error}`\n\n{_seen(review_id)}",
    )


def _code(module: str | None) -> str:
    return f"`{module}`" if module else "unknown"


def _seen(review_id: str) -> str:
    return f"First seen in review `{review_id}`, whose directory keeps the logs."


# --- the controller's own steps ---------------------------------------------------


class Failing:
    """Since when each of the controller's own steps fails without a success
    between, kept in a file: a restart does not start the day again."""

    def __init__(self, path: Path):
        self._path = path

    def _read(self) -> dict[str, str]:
        try:
            data = json.loads(self._path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        return data if isinstance(data, dict) else {}

    def failed(self, step: str, now: datetime) -> timedelta:
        """Record a failure; how long the step has been failing."""
        since = self._read()
        try:
            return now - datetime.fromisoformat(since[step])
        except (KeyError, ValueError, TypeError):
            self._write(since | {step: now.isoformat()})
            return timedelta(0)

    def worked(self, step: str) -> None:
        since = self._read()
        if since.pop(step, None) is not None:
            self._write(since)

    def _write(self, since: dict[str, str]) -> None:
        money.write_atomically(self._path, json.dumps(since) + "\n")
