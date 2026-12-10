# Companions and deployment orders

The orchestrator reads this, during its reading, whenever the job block
lists a companion pull request, and when the deploy depends on the order
of upgrades.

Read each companion at its SHA and judge the pair against the pull
request's stated purpose. Then ask what breaks when only one side is
deployed or upgraded, in each order: a field read before its module adds
it, a view anchored on markup the other side changes, a migration that
assumes the other side ran, an upgrade of one module that creates a column
without upgrading the module that owns it.

## Reproducing an order

Reproduce the risky order with `odoo-env order scratch --first pr` or
`--first companions` (progress step "trying a deployment order"). `order`
stops after the first side's upgrade and leaves `scratch` half-deployed;
it checks only that upgrade. A clean upgrade proves little, because the
hazard is usually at run time (a hook on a completed transaction, a page, a
cron). So exercise the risky flow on that half-deployed state, with a shell
script or a test at `--code pr-only` after `--first pr`, or
`--code companions-only` after `--first companions`. These profiles keep
the other side's code out; the default `--code pr` would put it back and
hide the hazard.

## Recording the result

Record the result as a case of kind `deploy_order`. A wrong order that the
upgrade refuses (loud, rolled back) is the expected result: record it as
`pass`, with `checked` saying that the upgrade refused it. Only a wrong
order that upgrades and then breaks a flow is a `fail`, with
`caused_by_pr: yes`, and a finding with `verified.how: deploy_order`.

In the texts, say which order fails and how (at upgrade, loudly and rolled
back; or at run time, silently) and what that costs, rather than "breaks
in either order".

## Companions outside the stack

A companion outside the stack (such as `tools`) with eligibility `run` may
run as a script: `odoo-env shell scratch
/review/companions/<repo>/head/<path>`. A companion with any other
eligibility is read only.
