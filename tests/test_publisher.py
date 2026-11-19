from __future__ import annotations

import json

import httpx
import pytest

from columba.controller.github import GitHub


@pytest.mark.parametrize(
    ("status", "retry_after", "delay"), [(403, "4", 4), (429, None, 60)]
)
def test_github_writes_are_paced_and_retry_once(fake, status, retry_after, delay):
    now = 0.0
    sent = []

    def sleep(seconds):
        nonlocal now
        now += seconds

    def response(request):
        sent.append((now, request.method, json.loads(request.content)))
        if len(sent) in (2, 3):
            headers = {"retry-after": retry_after} if retry_after else {}
            return httpx.Response(status, headers=headers, json={"message": "limited"})
        return {"id": 1}

    from columba.controller.github import GitHubError

    fake.on("POST", "/publication", response)
    fake.on("PATCH", "/publication", response)
    gh = GitHub(fake.http(), lambda: "fake", sleep=sleep, clock=lambda: now)
    assert gh.post("/publication", {"body": "create"}) == {"id": 1}
    with pytest.raises(GitHubError) as error:
        gh.patch("/publication", {"body": "update"})
    assert error.value.status == status
    assert sent == [
        (0, "POST", {"body": "create"}),
        (1, "PATCH", {"body": "update"}),
        (1 + delay, "PATCH", {"body": "update"}),
    ]
