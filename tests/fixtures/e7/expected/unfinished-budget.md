**Columba review of `0123456`: Unfinished review · Changes requested**

**Unfinished review.** The review used its budget and wrote what it had found in a final turn.

**Human review needed before merge:**
- Changes the public donation flow.
- `website_compassion/controllers/checkout.py:42`: Line 42 reads `amount = float(post.get('amount'))`. Is a donation below 10 CHF allowed for a one-off gift? docs/rules/donations.md gives the minimum only for sponsorships.

Adds a donation amount check to the checkout controller. One blocking problem: the new check trusts a value the visitor controls.

- **Must fix** · Amount read from the request without validation (`website_compassion/controllers/checkout.py:42`)

  The amount comes straight from the form and is used to create the invoice line. A visitor can submit a negative or zero amount; the team's rules require server-side validation of every user input.

  **Fix:** Parse the amount with float(), reject values below the minimum donation, and raise a ValidationError with a translated message.
- **Should fix** · Missing translation wrapper (`website_compassion/controllers/checkout.py:50-51`)

  The error message is a plain string. User-facing strings must be wrapped in \_() so they can be translated.

  **Fix:** Wrap the message in self.env.\_(...).
- **Suggestion** · Name the minimum amount (PR)

  The minimum amount 10 appears in two places. A named constant keeps them in sync.

  **Fix:** Define MIN\_DONATION once at module level.

### What was investigated
- website\_compassion (done): Read the checkout controller and its callers; traced the amount from the form to the invoice line.
- payment flow (partial): Ran the module's tests on scratch and a browser donation on anon in the Switzerland context.

### What is left
- The BLIK payment method — The PayU sandbox did not answer within the session.

### Expected impact (untested)

| Instance | Expected | Why |
|---|---|---|
| Switzerland–Poland | Affected | The template includes the module that serves the donation flow. |
| Nordic | Unknown | The Nordic manifests reference the module, and its installation is unconfirmed. |

### End-to-end tests

With this PR's code (`0123456`).
Databases: the anonymized copy: ready (26 days old); the scratch database: ready.
Whether the test copy already holds `account_compassion`'s change is unknown.
Reviewed with CompassionCH/compassion-accounting#298 (open on GitHub) at `bbbbbbb`.
Deploy orders tried: this pull request first; companions first.
Required checks without a clear result: the module tests of `account_compassion` (no result).

- ✓ E1 · module tests on the scratch database, code `pr` · website\_compassion's own tests: passed. Ran the module's tests at install and post-install on a fresh install with demo data.
- ✗ E2 · browser check on the anonymized copy, code `pr`, both companies, Switzerland active · A negative amount posted past the browser's check: failed (wrong result), caused by this pull request. Posted the donation form with a negative amount after removing the browser's check; the server created the invoice line.

Still for a human tester:
- BLIK payment — The PayU sandbox did not answer.

<!-- columba:head=0123456789abcdef0123456789abcdef01234567 -->
