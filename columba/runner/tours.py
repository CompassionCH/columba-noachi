"""Tours in phase B: story 2.4 replaces this stub.

`run(ctx)` returns one case object of `cases.schema.json` per expected tour
method of the trusted inventory. The stub runs nothing: every method is
`skipped`, a planned class not found is `missing`.
"""

from __future__ import annotations

from typing import Any

from columba.runner.e2e import PhaseB, expected_cases


def run(ctx: PhaseB) -> list[dict[str, Any]]:
    cases = [
        {
            "id": case_id,
            "plan_id": plan_id,
            "layer": "tour",
            "outcome": "missing" if status is None else "skipped",
            "failed_step": None,
            "issue": None,
            "duration_s": None,
        }
        for case_id, plan_id, status in expected_cases(ctx.expected)
    ]
    for case in cases:
        ctx.record(case)  # each case the moment it is finished
    return cases
