**No verdict** on `0123456`: coverage incomplete; no test database could be brought up to the PR's code; a required check has no result. This review is unfinished. The review reached its 120-minute limit.

### Human review needed before merge

- Run the module tests of `account_compassion` on the PR's code; they have no result yet.
- Run the module tests of `website_compassion` on the PR's code; they have no result yet.
- The BLIK payment method. The PayU sandbox did not answer within the session.

### Findings

### Coverage
| Area | Status | Files |
|---|---|---|
| website\_compassion | not_reviewed |  |

<details>
<summary>Agent details: no end-to-end check ran</summary>

The review stopped before it wrote its findings. What it investigated follows; what is left is listed under Human review needed before merge.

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
