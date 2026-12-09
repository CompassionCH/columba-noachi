**Columba review of `0123456`: Fixes recommended** · 1 should fix · 1 suggestion
Tested on: scratch database ✓ · anonymized copy ✓.

**Needs human attention:** nothing.

### For the author's agent

- **Should fix** · Missing translation wrapper (`website_compassion/controllers/checkout.py:50-51`)

  <details><summary>Details and fix</summary>

  The error message is a plain string. User-facing strings must be wrapped in \_() so they can be translated.

  **Fix:** Wrap the message in self.env.\_(...).

  </details>
- **Suggestion** · Name the minimum amount (PR)

  <details><summary>Details and fix</summary>

  The minimum amount 10 appears in two places. A named constant keeps them in sync.

  **Fix:** Define MIN\_DONATION once at module level.

  </details>

<details>
<summary>End-to-end tests: 2 passed</summary>

Adds a donation amount check to the checkout controller. One blocking problem: the new check trusts a value the visitor controls.

**Other cases**

- ✓ E1 · module tests on the scratch database, code `pr` · website\_compassion's own tests: passed.
- ✓ E2 · browser check on the anonymized copy, code `pr`, both companies, Switzerland active · A negative amount posted past the browser's check: passed.

**Test environment**

With this PR's code (`0123456`).
Databases: the anonymized copy: ready (26 days old); the scratch database: ready.
Whether the test copy already holds `account_compassion`'s change is unknown.
Reviewed with CompassionCH/compassion-accounting#298 (open on GitHub) at `bbbbbbb`.
Deploy orders tried: this pull request first; companions first.

### Expected impact (untested)

| Instance | Expected | Why |
|---|---|---|
| Switzerland–Poland | Affected | The template includes the module that serves the donation flow. |
| Nordic | Unknown | The Nordic manifests reference the module, and its installation is unconfirmed. |

</details>

<!-- columba:human=no -->
<!-- columba:head=0123456789abcdef0123456789abcdef01234567 -->
