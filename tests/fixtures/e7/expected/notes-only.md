**Columba review of `0123456`: Unfinished review**

**Unfinished review.** The review reached its 120-minute limit.

**Human review needed before merge:** Columba could not reach a verdict: coverage incomplete; the review is unfinished; no test database could be brought up to the PR's code; a required check has no result

The review stopped before it wrote its findings: what it investigated and what is left follow.

### What was investigated
- website\_compassion (done): Read the checkout controller and its callers; traced the amount from the form to the invoice line.
- payment flow (partial): Ran the module's tests on scratch and a browser donation on anon in the Switzerland context.

### What is left
- The BLIK payment method — The PayU sandbox did not answer within the session.

### Coverage
| Area | Status | Files |
|---|---|---|
| website\_compassion | not_reviewed |  |

### End-to-end tests

With this PR's code (`0123456`).
Databases: the anonymized copy: not installed (26 days old); the scratch database: not installed.
No test database could be brought up to the PR's code.
Reviewed with CompassionCH/compassion-accounting#298 (open on GitHub) at `bbbbbbb`.
Required checks without a clear result: the module tests of `account_compassion` (no result), the module tests of `website_compassion` (no result).

No end-to-end case ran yet.

<!-- columba:head=0123456789abcdef0123456789abcdef01234567 -->
