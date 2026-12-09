**Columba review of `0123456`: Unfinished review · Changes requested** · 1 must fix · 1 should fix · 1 suggestion
Tested on: scratch database ✓ · anonymized copy ✓.

**Unfinished review.** The review used its budget and wrote what it had found in a final turn.

### Needs human attention

- **Decision** · Changes the public donation flow.
- **Decision** · `website_compassion/controllers/checkout.py:42`: Line 42 reads `amount = float(post.get('amount'))`. Is a donation below 10 CHF allowed for a one-off gift? docs/rules/donations.md gives the minimum only for sponsorships.
- **Manual test** · BLIK payment — The PayU sandbox did not answer.
- **Required check** · The module tests of `account_compassion` — no result; rerun them on the PR's code.
- **Not done** · The BLIK payment method — The PayU sandbox did not answer within the session.

### For the author's agent

- **Must fix** · Amount read from the request without validation (`website_compassion/controllers/checkout.py:42`)

  <details><summary>Details and fix</summary>

  The amount comes straight from the form and is used to create the invoice line. A visitor can submit a negative or zero amount; the team's rules require server-side validation of every user input.

  **Fix:** Parse the amount with float(), reject values below the minimum donation, and raise a ValidationError with a translated message.

  </details>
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
<summary>End-to-end tests: 1 passed · 1 failed, caused by this PR</summary>

Adds a donation amount check to the checkout controller. One blocking problem: the new check trusts a value the visitor controls.

### What was investigated
- website\_compassion (done): Read the checkout controller and its callers; traced the amount from the form to the invoice line.
- payment flow (partial): Ran the module's tests on scratch and a browser donation on anon in the Switzerland context.

**Failures caused by this PR**

- ✗ E2 · browser check on the anonymized copy, code `pr`, both companies, Switzerland active · A negative amount posted past the browser's check: failed (wrong result), caused by this pull request. Posted the donation form with a negative amount after removing the browser's check; the server created the invoice line.

**Other cases**

- ✓ E1 · module tests on the scratch database, code `pr` · website\_compassion's own tests: passed.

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

<!-- columba:human=yes -->
<!-- columba:head=0123456789abcdef0123456789abcdef01234567 -->
