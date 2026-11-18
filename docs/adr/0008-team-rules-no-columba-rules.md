# Columba reviews against the team's rules and keeps none of its own

Columba judges a change by the repository's `AGENTS.md`, ADRs and future business-rule docs read from the base branch, and by the team's `code-rules` and `odoo-rules` plugins, running their `rules-reviewer` agent as one of its subagents. Its findings use the same levels as those rules: Must fix, Should fix, Suggestion. A second copy of the rules inside Columba would drift from the ones developers' agents maintain (Noé, Discover round 4).

**Consequences:** until the plugins are released, Columba reviews from the repository docs and the code alone; when the rules change, Columba follows with no change of its own.
