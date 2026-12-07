"""Company contexts of the end-to-end tests (story 5.5, FR26, ADR 0006).

The Switzerland–Poland instance is one database with two companies. A plan
item (tour or browser check) may ask to run once per company context:

- `ch_only`: a user allowed only the Switzerland company;
- `pl_only`: a user allowed only the Poland company;
- `both_ch`, `both_pl`: the admin, both companies allowed, Switzerland or
  Poland active. Tours take only these two: a tour logs in as the admin.

The hand-over decides which of the asked contexts run (`decide`) and writes
the result in the trusted `expected.json` under `contexts`; the runner and
the controller expand case IDs only from that map (`runs`, `case_id`), so
both sides expect the same IDs. Only these enums and the controller's labels
reach GitHub, never a company name or id read from the clone.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

CONTEXTS = ("ch_only", "pl_only", "both_ch", "both_pl")
TOUR_CONTEXTS = ("both_ch", "both_pl")
# D2: at most this many browser runs in all (checks times contexts).
MAX_BROWSER_RUNS = 8
# D3: the companies are found on the clone by country.
COUNTRIES = ("CH", "PL")
ALLOWED = {
    "ch_only": ("CH",),
    "pl_only": ("PL",),
    "both_ch": ("CH", "PL"),
    "both_pl": ("CH", "PL"),
}
ACTIVE = {"ch_only": "CH", "pl_only": "PL", "both_ch": "CH", "both_pl": "PL"}
# D4: the user of a one-company context; `both_*` runs as the admin.
USERS = {"ch_only": "columba_ch", "pl_only": "columba_pl"}
# E7 (ADR 0011, #419): a portal donor of one company, with invented
# values, on the other company's website; set up by `odoo-env login`.
CROSS_SITE_CONTEXTS = ("ch_donor_on_pl_site", "pl_donor_on_ch_site")
# Every context of a live session (e2e.json `context`, `odoo-env login`).
LIVE_CONTEXTS = CONTEXTS + CROSS_SITE_CONTEXTS
# D1: the labels on GitHub, controller text.
LABELS = {
    "ch_only": "Switzerland only",
    "pl_only": "Poland only",
    "both_ch": "both companies, Switzerland active",
    "both_pl": "both companies, Poland active",
    "ch_donor_on_pl_site": "a Switzerland donor on the Poland website",
    "pl_donor_on_ch_site": "a Poland donor on the Switzerland website",
}
# Why the hand-over dropped an asked context (hand-over log and
# expected.json only, nothing on GitHub).
NOT_MULTI_COMPANY = "not_multi_company"  # triage.companies below 2 or unknown
NO_COMPANY_HINT = "no_company_hint"  # no mc_hints, no affected ch_pl impact
DROPPED = (NOT_MULTI_COMPANY, NO_COMPANY_HINT)
# setup.contexts in cases.json (D3)
STATUSES = ("ok", "company_not_found", "failed")


def requested(item: Mapping[str, Any]) -> list[str]:
    """The contexts a plan item asks for, in its order."""
    asked = item.get("contexts")
    return [c for c in asked if c in CONTEXTS] if isinstance(asked, list) else []


def browser_runs(plan: Mapping[str, Any]) -> int:
    """D2: the browser runs a plan asks for, a check without contexts once."""
    return sum(max(1, len(requested(c))) for c in plan.get("browser") or ())


def wanted(triage: Mapping[str, Any] | None, impact: list[Any] | None) -> str | None:
    """D2: None when contexts may run, else why they are dropped: at least
    two companies, and a company hint or an affected Switzerland–Poland
    impact row."""
    triage = triage or {}
    companies = triage.get("companies")
    if isinstance(companies, bool) or not isinstance(companies, int) or companies < 2:
        return NOT_MULTI_COMPANY
    hints = triage.get("mc_hints")
    affected = any(
        isinstance(row, Mapping)
        and row.get("instance") == "ch_pl"
        and row.get("expected") == "affected"
        for row in impact or ()
    )
    if (isinstance(hints, list) and hints) or affected:
        return None
    return NO_COMPANY_HINT


def decide(
    plan: Mapping[str, Any],
    triage: Mapping[str, Any] | None,
    impact: list[Any] | None,
) -> dict[str, dict[str, Any]]:
    """D7: `expected.json`'s `contexts`, one entry per plan item that asks
    for contexts: the runs kept and, for the others, why they were dropped."""
    reason = wanted(triage, impact)
    decided: dict[str, dict[str, Any]] = {}
    for item in (*(plan.get("tours") or ()), *(plan.get("browser") or ())):
        asked = requested(item)
        if not asked:
            continue
        if reason is None:
            decided[item["id"]] = {"runs": asked, "dropped": {}}
        else:
            decided[item["id"]] = {"runs": [], "dropped": dict.fromkeys(asked, reason)}
    return decided


def runs(expected: Mapping[str, Any], plan_id: str) -> list[str | None]:
    """The effective runs of a plan item: its contexts, or `[None]` for one
    run without a context (an item absent from the map, or no run kept)."""
    contexts = expected.get("contexts")
    entry = contexts.get(plan_id) if isinstance(contexts, Mapping) else None
    kept = entry.get("runs") if isinstance(entry, Mapping) else None
    found = [c for c in kept if c in CONTEXTS] if isinstance(kept, list) else []
    return list(found) or [None]


def case_id(base: str, context: str | None) -> str:
    """`B1` or `B1@pl_only`, `T1.test_flow` or `T1.test_flow@both_ch`."""
    return base if context is None else f"{base}@{context}"


def base_id(case: str) -> str:
    """The case ID without its context suffix."""
    return case.split("@", 1)[0]
