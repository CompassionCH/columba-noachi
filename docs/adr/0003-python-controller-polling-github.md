# The controller is a Python service polling GitHub as one GitHub App

The controller is Python 3.12 with SQLite for its state and ledger: the IT team that maintains Columba writes Odoo, so Python is the language its agents and people read best, and one small service doesn't need a database server of its own. It polls GitHub every 2 minutes as one GitHub App, minting each installation token with only the permissions and repositories its use needs (reader, publisher, alerts).

**Considered options:** webhooks, rejected for v1 because they need the on-premises machine reachable from the internet; several GitHub Apps, one per role, rejected because scoped installation tokens give the same separation with one App to set up.
