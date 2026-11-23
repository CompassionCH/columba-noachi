# Reviews share one PostgreSQL server and clone template databases

All review containers use one PostgreSQL server on the machine. The fixture database (per base revision) and the anonymized staging copy are kept as template databases; each review gets its own clones (`CREATE DATABASE … TEMPLATE …`), owned by a database role that can reach only that review's databases, dropped when the review ends. At most N reviews run at once (config; 1 on the current machine); the rest queue.

**Considered options:** one Odoo and PostgreSQL container pair per PR, rejected because it would overload the dedicated machine (Noé, Spec round 2).

**Consequences:** a template database can't be cloned while someone is connected to it, so nothing connects to templates except the controller's refresh jobs. Cloned tables keep their owner, so the template's Odoo objects belong to `pg_database_owner` and each clone is owned by its review's role. SQL cloning skips Odoo's filestore, so each anonymized clone gets its own copy of the sanitized filestore. The fixture database is never a template: it is installed fresh per review, so a module's first install is tested.

**Superseded in part (2026-11-23):** the fixture database is no longer installed fresh per review; see [0009](0009-e2e-on-the-anonymized-clone.md).
