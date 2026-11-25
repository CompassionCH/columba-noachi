"""The agent's browser checks in phase B: story 2.5 replaces this stub.

`run(ctx)` returns one case object of `cases.schema.json` per browser check
of the frozen plan. The stub runs nothing: every check is `skipped`.
"""

from __future__ import annotations

from typing import Any

from columba.runner.e2e import PhaseB


def run(ctx: PhaseB) -> list[dict[str, Any]]:
    cases = [
        {
            "id": case["id"],
            "plan_id": case["id"],
            "layer": "browser",
            "outcome": "skipped",
            "failed_step": None,
            "issue": None,
            "duration_s": None,
        }
        for case in ctx.plan.get("browser") or ()
    ]
    for case in cases:
        ctx.record(case)  # each case the moment it is finished
    return cases
