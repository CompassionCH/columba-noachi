# Standard questions for a payment, donation, sponsorship or checkout change

The orchestrator reads this during its static planning, before it declares
its required checks, when the pull request touches a payment, donation,
sponsorship or checkout flow. These flows carry donors' money and
data on public pages, where a silent failure costs donations, and earlier
reviews missed several of these questions. Answer each one that applies,
by reading and then with a case.

- Declare a paired check for whose record a new stored prefill or fallback shows.
- Each required input, from the browser's check to the server's refusal: a
  value of spaces only; the browser's check bypassed (a forced post, a
  scripted submit); a page opened before the deploy posting the old field
  name. What does the visitor see when the server refuses?
- Each payment method that follows: card, BLIK, a monthly charge. Run a
  case for each method the pull request touches or puts a new required
  input before, on a funnel that offers it, through to a completed test
  payment; one that cannot run goes in `not_tested` with why. A hook
  on a payment transaction is tried on a transaction of the provider it
  targets (a PayU one for PayU) and on one of another provider.
- Each link inside a required label: where it leads, whether it leaves the
  funnel (same tab), and whether its target meets the requirement the pull
  request states.
- The language the server answers in, on each website.
- Which company `env.company` resolves to for each kind of user on each
  website, including a donor of one company on the other's site
  (`ch_donor_on_pl_site`, `pl_donor_on_ch_site`).
- What an upgrade does to records edited in production: a view edited in
  the website builder keeps its old arch; `noupdate` data is not reloaded.

Payments stay in test mode: PayU on its public sandbox, with its published
test cards, and the sandbox orders you create cancelled when the flow
allows it. PostFinance has no test credentials, so it is never paid with.
