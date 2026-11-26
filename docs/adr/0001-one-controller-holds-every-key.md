# One controller holds every key; review agents run unlimited beside it

Columba is split in two on the dedicated machine. The **controller** holds the GitHub App key, the Anthropic key and the spend ledger, and is the only part that posts on GitHub. Each review runs in its own **review container**, where the agents may do anything a senior reviewer would (shell, web, SQL, Odoo servers, migrations) but where no key that can post or spend lives. This keeps the agents unlimited (the maintainer's call: a reviewer that can't dig gives bad reviews) while a PR, even a mistaken one, can never make Columba post, approve or spend on its own.

**Considered options:** bounded tools implemented by the controller, with no shell and no web (the first design), rejected for that reason; GitHub Actions workflows in each repo, rejected because a branch writer can edit the workflow and read its secrets: for a same-repo branch the workflow comes from the PR head.

**Consequences:** anything the agents need that requires a key goes through the controller: model calls through the metering proxy ([0002](0002-claude-code-behind-a-metering-proxy.md)), GitHub reads through a read-only token the controller mints per review.
