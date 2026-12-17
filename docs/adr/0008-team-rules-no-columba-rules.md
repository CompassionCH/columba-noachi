# Columba reviews against the team's rules and keeps none of its own

Columba judges a change by the repository's `AGENTS.md`, ADRs and future business-rule docs read from the base branch, and by the team's `code-rules` and `odoo-rules` plugins, running their `rules-reviewer` agent as one of its subagents. Its findings use the same levels as those rules: Must fix, Should fix, Suggestion. A second copy of the rules inside Columba would drift from the ones developers' agents maintain.

**Consequences:** until the plugins are released, Columba reviews from the repository docs and the code alone; when the rules change, Columba follows with no change of its own.

**Amended (2026-12-17, story 9.2).** The plugins are released and every review gets them. The controller keeps its own checkout of the toolkit, refreshed with the Odoo stack; each review keeps the version it started with and records its commit. Only skills and agents reach a review: a plugin that brings hooks, MCP servers, settings or any other component is refused, and the last good checkout stays in use. A review that finds none goes on from the repository docs and the code alone. The skills are not offered to the review's model: the orchestrator gives their folders to `rules-reviewer`, which only reads files, and checks its findings before it reports them.
