# Spec — Round 2 — 2026-11-18
# Persona: Engineer

Round 1 lifted two limits: no deadline, and agents "not limited". The second
collides with a security line in the brief, so it comes back as a decision.
Claude and Codex debated it and agree on one design (Q1). The other two
questions decide what gets built for the test runs.

Reply: answered in chat 2026-11-18 (see A-lines).

## Research annex (agent-verified, cited)

- **The brief line Q1 overturns** (Tech, Static review): "bounded,
  controller-implemented tools ... No shell, no PR-supplied skills or agent
  config, no web tools." It was written to keep credentials and anonymized
  data away from whatever reads PR content.
- **The joint design (Claude + Codex):** the review runs Claude Code through
  the Agent SDK, with the team's plugins (`agent-browser`, `find-docs`), in two
  throwaway sandboxes holding no credentials. The code sandbox has the repo at
  base and head, a shell, the repo's own linters (ruff, pylint, eslint,
  prettier, configured from the base branch) and docs lookups. The E2E
  sandbox has the browser, read-only SQL on the staging copy, logs, and the
  staging integrations. The Anthropic key stays with Columba: a proxy meters
  every call against the review's budget. Docs lookups send only public
  library names and versions. Only case IDs and outcomes leave the E2E
  sandbox for the text posted on GitHub.
- **Reviewers that lead do this.** CodeRabbit runs the repo's own linters
  (ruff, ESLint, Semgrep, secret scanners) in a sandbox on every PR.
  ([CodeRabbit tools](https://docs.coderabbit.ai/tools/))
- **Claude Code can run with no extra outbound traffic:**
  `CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC` turns off telemetry, error
  reporting and surveys. ([Claude Code data usage](https://code.claude.com/docs/en/data-usage))
- **Your harness already avoids one integration:** it stops before
  Compassion's global Connect API, even its staging; a fake Connect API for
  tests already exists (CompassionCH/compassion-modules#2148).
  (evidence.md, 2026-11-18)

## Tools

**Q1. [KEY]** Brief: "No shell ... no web tools". You want agents not limited. Replace that line with the joint design above?
→ Default: **(a) yes: Claude Code with the team's plugins, a shell and docs lookups, in two credential-free sandboxes; key and posting stay with Columba** · (b) keep the brief's controller-built tools only
A1: (a) "and even beyond". Shell and web tools; independent agents that write test scripts, run SQL, start Odoo servers, test migrations, read docs on the web and Context7 (with its free API key); full-auto Claude Code, never blocked by an approval prompt; no sudo unless needed. Containers maybe, but one Odoo + Postgres container per PR may overload the small machine. Asked what "only test results leave the E2E sandbox" means → explained in chat (it governs only what is posted on public GitHub).

## Test runs

**Q2. [KEY]** FR24: "The scripted runner is Alexandre's `tours.yml` ... only the controller starts it." On GitHub Actions or at home?
→ Default: **(a) run its test steps locally on the dedicated machine: no Actions token, no test logs on public GitHub** · (b) GitHub Actions with a runner on the machine
A2: (a), but the agents must not become a black box: he wants to see, like in CI, what is running right now → FR43 (live GitHub check).

**Q3. [KEY]** FR27: "Integrations without a staging system: spec round 2." What do the test databases do with them?
→ Default: **(a) stub them; the Connect API gets the existing fake one, as your harness avoids even its staging** · (b) use every staging system that exists, Connect API staging included
A3: (b): every staging system that exists, Connect API staging included.
