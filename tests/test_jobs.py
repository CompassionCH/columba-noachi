import json

from columba.controller.jobs import OPEN_STATES, JobState, load_job, load_jobs
from columba.controller.state import State


def insert(state, pr, sha, job_state="queued"):
    with state.db:
        cur = state.db.execute(
            "INSERT INTO jobs (repo, pr, head_sha, base_sha, author, state,"
            " estimate_usd, changed_lines, triage_json, enqueued_at)"
            " VALUES ('site', ?, ?, 'b', 'alice', ?, 0.6, 50, ?, 'now')",
            (pr, sha, job_state, json.dumps({"areas": []})),
        )
    return cur.lastrowid


def test_jobs_round_trip():
    state = State(":memory:")
    first = insert(state, 1, "a")
    insert(state, 2, "b", "done")
    job = load_job(state, first)
    assert job.state is JobState.QUEUED and job.triage == {"areas": []}
    assert [j.pr for j in load_jobs(state)] == [1, 2]
    assert [j.pr for j in load_jobs(state, OPEN_STATES)] == [1]
    assert load_job(state, 999) is None
