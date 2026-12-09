**Columba review of `0123456`: Unfinished review**
Tested on: scratch database ✗ (not installed) · anonymized copy ✗ (not installed).

**Unfinished review.** The review reached its 120-minute limit.

No verdict: coverage incomplete; the review is unfinished; no test database could be brought up to the PR's code; a required check has no result.

### Needs human attention

- **Required check** · The module tests of `account_compassion` — no result; rerun them on the PR's code.
- **Required check** · The module tests of `website_compassion` — no result; rerun them on the PR's code.
- **Not done** · The BLIK payment method — The PayU sandbox did not answer within the session.

### For the author's agent

### Coverage
| Area | Status | Files |
|---|---|---|
| website\_compassion | not_reviewed |  |

<details>
<summary>End-to-end tests: no case ran</summary>

The review stopped before it wrote its findings. What it investigated follows; what is left is listed under Needs human attention.

### What was investigated
- website\_compassion (done): Read the checkout controller and its callers; traced the amount from the form to the invoice line.
- payment flow (partial): Ran the module's tests on scratch and a browser donation on anon in the Switzerland context.

No end-to-end case ran yet.

**Test environment**

With this PR's code (`0123456`).
Databases: the anonymized copy: not installed (26 days old); the scratch database: not installed.
No test database could be brought up to the PR's code.
Reviewed with CompassionCH/compassion-accounting#298 (open on GitHub) at `bbbbbbb`.

</details>

<!-- columba:human=yes -->
<!-- columba:head=0123456789abcdef0123456789abcdef01234567 -->
