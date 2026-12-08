"""HTTP-level tests via ASGI against real Postgres; provider is faked."""
import json

import httpx
import pytest
from sqlalchemy import select, update

from app.api.dependencies import get_bundle_builder
from app.main import app
from app.persistence.models import ReviewJob
from app.providers.factory import ProviderBundle
from tests.fakes import FakeProvider, FakePublisher, cr
from tests.test_gitlab import mr_payload
from tests.test_workflow_db import all_jobs

ADMIN = {"Authorization": "Bearer admin-test-token"}
HOOK = {"X-Gitlab-Token": "hook-secret", "X-Gitlab-Event": "Merge Request Hook", "Idempotency-Key": "k1"}


@pytest.fixture
async def http(db):
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
        yield c
    app.dependency_overrides.clear()


async def send(http, payload, headers=HOOK):
    return await http.post("/api/v1/webhooks/gitlab", content=json.dumps(payload), headers=headers)


async def test_health(http):
    r = await http.get("/health")
    assert r.status_code == 200 and r.json() == {"status": "ok"}


async def test_webhook_rejects_bad_or_missing_token(http):
    assert (await send(http, mr_payload(), {**HOOK, "X-Gitlab-Token": "nope"})).status_code == 401
    assert (await send(http, mr_payload(), {k: v for k, v in HOOK.items() if k != "X-Gitlab-Token"})).status_code == 401


async def test_webhook_rejects_invalid_json(http):
    r = await http.post("/api/v1/webhooks/gitlab", content="not json", headers=HOOK)
    assert r.status_code == 400


async def test_webhook_creates_job_and_duplicate_does_not(http, db):
    r1, r2 = await send(http, mr_payload()), await send(http, mr_payload())
    assert r1.status_code == r2.status_code == 202
    assert (r1.json()["outcome"], r2.json()["outcome"]) == ("queued", "duplicate")
    assert len(await all_jobs(db)) == 1


async def test_admin_endpoints_require_auth(http):
    for path in ("/api/v1/repositories", "/api/v1/reviews/00000000-0000-0000-0000-000000000000"):
        assert (await http.get(path)).status_code == 401
        assert (await http.get(path, headers={"Authorization": "Bearer wrong"})).status_code == 401
    # webhook secret is not an admin credential
    assert (await http.get("/api/v1/repositories", headers={"Authorization": "Bearer hook-secret"})).status_code == 401


async def test_repository_list_get_patch(http):
    await send(http, mr_payload())
    repos = (await http.get("/api/v1/repositories", headers=ADMIN)).json()
    assert len(repos) == 1 and repos[0]["name"] == "g/p"
    rid = repos[0]["id"]
    assert (await http.get(f"/api/v1/repositories/{rid}", headers=ADMIN)).json()["enabled"] is True
    r = await http.patch(f"/api/v1/repositories/{rid}", headers=ADMIN,
                         json={"enabled": False, "review_config": {"confidence_threshold": 0.8}})
    assert r.status_code == 200 and r.json()["enabled"] is False
    bad = await http.patch(f"/api/v1/repositories/{rid}", headers=ADMIN, json={"review_config": {"confidence_threshold": 5}})
    assert bad.status_code == 422
    bad = await http.patch(f"/api/v1/repositories/{rid}", headers=ADMIN, json={"review_config": {"evil": 1}})
    assert bad.status_code == 422
    assert (await http.get("/api/v1/repositories/00000000-0000-0000-0000-000000000000", headers=ADMIN)).status_code == 404


async def test_review_endpoints_and_manual_trigger_and_retry(http, db):
    await send(http, mr_payload())
    rid = (await http.get("/api/v1/repositories", headers=ADMIN)).json()[0]["id"]
    fake = FakeProvider({}, [], cr("sha1").model_copy(update={"external_id": "7"}))

    async def noop(): ...
    app.dependency_overrides[get_bundle_builder] = lambda: (lambda p, s, c: ProviderBundle(fake, FakePublisher(), noop))

    # manual trigger is idempotent per head sha: same job as the webhook created
    r = await http.post(f"/api/v1/repositories/{rid}/change-requests/7/reviews", headers=ADMIN)
    assert r.status_code == 202 and len(await all_jobs(db)) == 1
    review_id = r.json()["id"]

    lst = await http.get(f"/api/v1/repositories/{rid}/change-requests/7/reviews", headers=ADMIN)
    assert [x["id"] for x in lst.json()] == [review_id]
    assert (await http.get(f"/api/v1/repositories/{rid}/change-requests/99/reviews", headers=ADMIN)).status_code == 404
    assert (await http.get(f"/api/v1/reviews/{review_id}", headers=ADMIN)).json()["status"] == "queued"
    assert (await http.get(f"/api/v1/reviews/{review_id}/findings", headers=ADMIN)).json() == []

    # retry only allowed for failed/cancelled
    assert (await http.post(f"/api/v1/reviews/{review_id}/retry", headers=ADMIN)).status_code == 409
    async with db() as s:
        await s.execute(update(ReviewJob).values(status="failed", attempt_count=3, error="x"))
    r = await http.post(f"/api/v1/reviews/{review_id}/retry", headers=ADMIN)
    assert r.status_code == 202 and r.json()["status"] == "queued" and r.json()["attempt_count"] == 0

    # new head -> new job, old one superseded
    fake.cr = fake.cr.model_copy(update={"head_sha": "sha2"})
    await http.post(f"/api/v1/repositories/{rid}/change-requests/7/reviews", headers=ADMIN)
    assert {j.head_sha: j.status for j in await all_jobs(db)} == {"sha1": "superseded", "sha2": "queued"}


async def test_manual_trigger_closed_change_request_conflict(http):
    await send(http, mr_payload())
    rid = (await http.get("/api/v1/repositories", headers=ADMIN)).json()[0]["id"]
    from app.domain.enums import ChangeRequestState
    fake = FakeProvider({}, [], cr("sha1").model_copy(update={"external_id": "7", "state": ChangeRequestState.MERGED}))

    async def noop(): ...
    app.dependency_overrides[get_bundle_builder] = lambda: (lambda p, s, c: ProviderBundle(fake, FakePublisher(), noop))
    assert (await http.post(f"/api/v1/repositories/{rid}/change-requests/7/reviews", headers=ADMIN)).status_code == 409


# ---------- GitHub webhook
GH_SECRET = "gh-hook-secret"


def gh_post(http, payload, *, event="pull_request", delivery="d-1", secret=GH_SECRET, sig=None, raw=None):
    from app.providers.github.webhook import sign
    from tests.test_github import pr_payload  # noqa: F401
    body = raw if raw is not None else json.dumps(payload).encode()
    headers = {"X-GitHub-Event": event, "X-GitHub-Delivery": delivery, "Content-Type": "application/json",
               "X-Hub-Signature-256": sig if sig is not None else sign(body, secret)}
    return http.post("/api/v1/webhooks/github", content=body, headers=headers)


async def test_github_webhook_rejects_invalid_or_missing_signature(http, db):
    from tests.test_github import pr_payload
    assert (await gh_post(http, pr_payload(), secret="wrong")).status_code == 401
    assert (await gh_post(http, pr_payload(), sig="")).status_code == 401
    assert (await gh_post(http, pr_payload(), sig="sha256=00")).status_code == 401
    assert await all_jobs(db) == []
    async with db() as s:
        from app.persistence.models import WebhookEvent
        assert (await s.execute(select(WebhookEvent))).scalars().all() == []  # nothing stored pre-verification


async def test_github_webhook_bad_json_and_missing_delivery(http):
    assert (await gh_post(http, None, raw=b"not json")).status_code == 400
    from app.providers.github.webhook import sign
    r = await http.post("/api/v1/webhooks/github", content=b"{}", headers={"X-Hub-Signature-256": sign(b"{}", GH_SECRET)})
    assert r.status_code == 400


async def test_github_opened_creates_job_and_duplicate_delivery_does_not(http, db):
    from tests.test_github import pr_payload
    r1, r2 = await gh_post(http, pr_payload("opened")), await gh_post(http, pr_payload("opened"))
    assert (r1.status_code, r2.status_code) == (202, 202)
    assert (r1.json()["outcome"], r2.json()["outcome"]) == ("queued", "duplicate")
    jobs_ = await all_jobs(db)
    assert len(jobs_) == 1 and jobs_[0].head_sha == "sha1"
    # repository registered under a github installation
    r = await http.get("/api/v1/repositories", headers=ADMIN)
    assert [x["name"] for x in r.json()] == ["acme/widgets"]


async def test_github_synchronize_supersedes_and_closed_cancels(http, db):
    from tests.test_github import pr_payload
    await gh_post(http, pr_payload("opened"), delivery="d1")
    p2 = pr_payload("synchronize")
    p2["pull_request"]["head"]["sha"] = "sha2"
    assert (await gh_post(http, p2, delivery="d2")).json()["outcome"] == "queued"
    assert [j.status for j in await all_jobs(db)] == ["superseded", "queued"]
    assert (await gh_post(http, pr_payload("closed"), delivery="d3")).json()["outcome"] == "cancelled"
    assert [j.status for j in await all_jobs(db)] == ["superseded", "cancelled"]


async def test_github_ping_and_irrelevant_events_ignored_safely(http, db):
    r = await gh_post(http, {"zen": "x"}, event="ping", delivery="p1")
    assert r.status_code == 202 and r.json()["outcome"] == "ignored"
    from tests.test_github import pr_payload
    assert (await gh_post(http, pr_payload("labeled"), delivery="p2")).json()["outcome"] == "ignored"
    assert (await gh_post(http, {}, event="push", delivery="p3")).json()["outcome"] == "ignored"
    assert await all_jobs(db) == []
