"""Company contexts of the end-to-end tests (story 5.5, FR26, ADR 0006).

The Switzerland–Poland instance is one database with two companies. A case
of a live session may run in a company context (e2e.json `context`,
`odoo-env login`):

- `ch_only`: a user allowed only the Switzerland company;
- `pl_only`: a user allowed only the Poland company;
- `both_ch`, `both_pl`: the admin, both companies allowed, Switzerland or
  Poland active;
- `ch_donor_on_pl_site`, `pl_donor_on_ch_site`: a portal donor of one
  company on the other company's website.

Only these enums and the controller's labels reach GitHub, never a company
name or id read from a database.
"""

from __future__ import annotations

CONTEXTS = ("ch_only", "pl_only", "both_ch", "both_pl")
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
