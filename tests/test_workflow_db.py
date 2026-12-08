"""DB-backed tests (real Postgres). Provider and LLM are in-memory fakes, so these test Sentinel's
own workflow (idempotency, retry, staleness, publishing) — not GitLab/OpenAI integrations."""
import json
from datetime import timedelta

from sqlalchemy import select, update

from app.core.config import get_settings
from app.domain.enums import ChangeRequestState, JobStatus
from app.domain.events import EventKind
from app.domain.models import ChangedFile
from app.persistence.models import ReviewCommentRow, ReviewFindingRow, ReviewJob, WebhookEvent
from app.persistence.models.base import utcnow
from app.persistence.repositories import jobs
from app.providers.factory import ProviderBundle
from app.review.ingestion import ingest_event
from app.review.orchestrator import Deps, process_job
from app.workers.runner import run_once
from fixtures import diffs
from tests.fakes import FakeProvider, FakePublisher, ScriptedChat, cr, final_turn, tool_turn
from tests.test_gitlab import mr_payload, norm

SRC = "def show(request, user_id):\n    user = repo.find_user(user_id)\n    name = user.profile.display_name\n    return name\n"


async def ingest(db, payload, headers=None):
    return await ingest_event(db, norm(payload, headers), "env:GITLAB_TOKEN")


async def all_jobs(db):
    async with db() as s:
        return (await s.execute(select(ReviewJob).order_by(ReviewJob.created_at))).scalars().all()


# ---------- idempotency / superseding
async def test_duplicate_webhook_event_creates_one_job(db):
    h = {"idempotency-key": "evt-1"}
    r1 = await ingest(db, mr_payload("open"), h)
    r2 = await ingest(db, mr_payload("open"), h)
    assert r1.outcome == "queued" and r2.outcome == "duplicate"
    assert len(await all_jobs(db)) == 1
    async with db() as s:
        assert len((await s.execute(select(WebhookEvent))).scalars().all()) == 1


async def test_different_event_same_sha_reuses_job(db):
    await ingest(db, mr_payload("open"), {"idempotency-key": "a"})
    r = await ingest(db, mr_payload("reopen"), {"idempotency-key": "b"})
    assert r.outcome == "existing_job" and len(await all_jobs(db)) == 1


async def test_event_stuck_in_received_is_reprocessed(db):
    h = {"idempotency-key": "evt-x"}
    await ingest(db, mr_payload("open"), h)
    async with db() as s:
        await s.execute(update(WebhookEvent).values(status="received"))
    assert (await ingest(db, mr_payload("open"), h)).outcome == "existing_job"  # processed again, still one job
    assert len(await all_jobs(db)) == 1


async def test_new_commit_supersedes_old_job_and_queues_fresh_review(db):
    await ingest(db, mr_payload("open"), {"idempotency-key": "1"})
    r = await ingest(db, mr_payload("update", oldrev="sha1", last_commit={"id": "sha2"}), {"idempotency-key": "2"})
    jobs_ = {j.head_sha: j.status for j in await all_jobs(db)}
    assert r.outcome == "queued"
    assert jobs_ == {"sha1": "superseded", "sha2": "queued"}


async def test_closed_change_request_cancels_active_jobs(db):
    await ingest(db, mr_payload("open"), {"idempotency-key": "1"})
    r = await ingest(db, mr_payload("close"), {"idempotency-key": "2"})
    assert r.outcome == "cancelled" and (await all_jobs(db))[0].status == "cancelled"


async def test_disabled_repository_is_ignored(db):
    await ingest(db, mr_payload("open"), {"idempotency-key": "1"})
    async with db() as s:
        from app.persistence.models import Repository
        await s.execute(update(Repository).values(enabled=False))
        await s.execute(update(ReviewJob).values(status="completed"))
    r = await ingest(db, mr_payload("update", oldrev="x", last_commit={"id": "sha9"}), {"idempotency-key": "2"})
    assert r.outcome == "repository_disabled" and len(await all_jobs(db)) == 1


# ---------- queue: claim / retry / recovery
async def test_claim_marks_processing_and_counts_attempts(db):
    await ingest(db, mr_payload("open"))
    async with db() as s:
        job = await jobs.claim_next(s, 900, 3)
    assert job and job.attempt == 1 and job.provider == "gitlab"
    async with db() as s:
        assert await jobs.claim_next(s, 900, 3) is None  # nothing else due


async def test_concurrent_claims_never_return_same_job(db):
    import asyncio
    for sha in ("s1", "s2", "s3"):  # separate change requests so none supersedes another
        await ingest(db, mr_payload("open", iid=int(sha[1]), last_commit={"id": sha}), {"idempotency-key": sha})

    async def claim():
        async with db() as s:
            j = await jobs.claim_next(s, 900, 3)
            await asyncio.sleep(0.05)
            return j.job_id if j else None
    got = [g for g in await asyncio.gather(*[claim() for _ in range(5)]) if g]
    assert len(got) == len(set(got)) == 3


async def test_backoff_then_fail_after_three_attempts(db):
    await ingest(db, mr_payload("open"))
    delays = []
    for attempt in (1, 2, 3):
        async with db() as s:
            job = await jobs.claim_next(s, 900, 3, now=utcnow() + timedelta(days=attempt))
        assert job and job.attempt == attempt
        async with db() as s:
            st = await jobs.schedule_retry(s, job.job_id, attempt, "boom", 3, 30, now=utcnow())
        row = (await all_jobs(db))[0]
        if attempt < 3:
            assert st == JobStatus.QUEUED
            delays.append(round((row.run_after - utcnow()).total_seconds() / 10) * 10)
    assert delays == [30, 60]
    row = (await all_jobs(db))[0]
    assert row.status == "failed" and "gave up after 3 attempts" in row.error


async def test_backoff_delays_job_until_due(db):
    await ingest(db, mr_payload("open"))
    async with db() as s:
        job = await jobs.claim_next(s, 900, 3)
        await jobs.schedule_retry(s, job.job_id, 1, "x", 3, 30)
    async with db() as s:
        assert await jobs.claim_next(s, 900, 3) is None  # run_after in the future


async def test_abandoned_processing_job_is_recovered(db):
    await ingest(db, mr_payload("open"))
    async with db() as s:
        await jobs.claim_next(s, 900, 3)
    async with db() as s:
        await s.execute(update(ReviewJob).values(lease_expires_at=utcnow() - timedelta(seconds=1)))
    async with db() as s:
        again = await jobs.claim_next(s, 900, 3)
    assert again and again.attempt == 2


async def test_abandoned_job_fails_after_max_attempts(db):
    await ingest(db, mr_payload("open"))
    async with db() as s:
        await jobs.claim_next(s, 900, 3)
        await s.execute(update(ReviewJob).values(attempt_count=3, lease_expires_at=utcnow() - timedelta(seconds=1)))
    async with db() as s:
        assert await jobs.claim_next(s, 900, 3) is None
    assert (await all_jobs(db))[0].status == "failed"


# ---------- orchestrator
def deps_for(db, provider, publisher, chat, **cfg):
    async def noop(): ...
    return Deps(settings=get_settings(), session_factory=db,
                bundle_factory=lambda j: ProviderBundle(provider, publisher, noop), chat_factory=lambda: chat)


def finding_json(line=3, title="Null dereference of profile", conf=0.9, path="app/views.py"):
    return json.dumps({"findings": [{"file_path": path, "new_line": line, "severity": "HIGH",
                                     "category": "CORRECTNESS", "title": title, "description": "user may be None",
                                     "suggestion": "check for None", "confidence": conf,
                                     "evidence": "find_user returns None when missing"}]})


NULL_DIFF = "@@ -1,4 +1,4 @@\n def show(request, user_id):\n     user = repo.find_user(user_id)\n+    name = user.profile.display_name\n-    name = user.name if user else 'anon'\n     return name\n"


def world(diff=NULL_DIFF, sha="sha1"):
    changed = [ChangedFile(old_path="app/views.py", new_path="app/views.py", diff=diff)]
    live = cr(sha).model_copy(update={"external_id": "7", "base_sha": "b", "start_sha": "s"})
    return FakeProvider({"app/views.py": SRC}, changed, live)


async def claim_one(db):
    async with db() as s:
        return await jobs.claim_next(s, 900, 3)


async def test_end_to_end_publishes_inline_and_summary_and_persists(db):
    await ingest(db, mr_payload("open"))
    prov, pub = world(), FakePublisher()
    chat = ScriptedChat([tool_turn("read_file_at_commit", '{"path":"app/views.py"}'), final_turn(finding_json())])
    status = await process_job(await claim_one(db), deps_for(db, prov, pub, chat))
    assert status == JobStatus.COMPLETED
    assert len(pub.inline) == 1 and pub.inline[0].new_line == 3 and len(pub.summaries) == 1
    assert "1 posted inline" in pub.summaries[0]
    async with db() as s:
        fs = (await s.execute(select(ReviewFindingRow))).scalars().all()
        cs = (await s.execute(select(ReviewCommentRow))).scalars().all()
        job = (await s.execute(select(ReviewJob))).scalar_one()
    assert len(fs) == 1 and fs[0].fingerprint
    assert {(c.comment_type, c.status) for c in cs} == {("inline", "published"), ("summary", "published")}
    assert job.execution_metadata["agent"]["tool_calls"] == 1 and job.summary


async def test_stale_head_sha_before_publish_publishes_nothing(db):
    """New commit arrives while the agent is running."""
    await ingest(db, mr_payload("open"))
    prov, pub = world(), FakePublisher()

    class Moving(ScriptedChat):
        async def complete(self, messages, tools, json_output):
            prov.cr = prov.cr.model_copy(update={"head_sha": "sha-NEW"})  # push lands mid-review
            return await super().complete(messages, tools, json_output)
    status = await process_job(await claim_one(db), deps_for(db, prov, pub, Moving([final_turn(finding_json())])))
    assert status == JobStatus.SUPERSEDED
    assert pub.inline == [] and pub.summaries == []
    assert (await all_jobs(db))[0].status == "superseded"


async def test_job_superseded_in_db_during_review_is_not_published(db):
    await ingest(db, mr_payload("open"))
    prov, pub = world(), FakePublisher()

    class Superseder(ScriptedChat):
        async def complete(self, messages, tools, json_output):
            await ingest(db, mr_payload("update", oldrev="sha1", last_commit={"id": "sha2"}), {"idempotency-key": "n"})
            return await super().complete(messages, tools, json_output)
    await process_job(await claim_one(db), deps_for(db, prov, pub, Superseder([final_turn(finding_json())])))
    assert pub.inline == [] and pub.summaries == []
    st = {j.head_sha: j.status for j in await all_jobs(db)}
    assert st == {"sha1": "superseded", "sha2": "queued"}


async def test_closed_during_review_not_published(db):
    await ingest(db, mr_payload("open"))
    prov, pub = world(), FakePublisher()

    class Closer(ScriptedChat):
        async def complete(self, messages, tools, json_output):
            prov.cr = prov.cr.model_copy(update={"state": ChangeRequestState.CLOSED})
            return await super().complete(messages, tools, json_output)
    status = await process_job(await claim_one(db), deps_for(db, prov, pub, Closer([final_turn(finding_json())])))
    assert status == JobStatus.CANCELLED and pub.summaries == []


async def test_invalid_inline_position_falls_back_to_summary(db):
    await ingest(db, mr_payload("open"))
    prov, pub = world(), FakePublisher(reject_inline={"app/views.py"})
    status = await process_job(await claim_one(db), deps_for(db, prov, pub, ScriptedChat([final_turn(finding_json())])))
    assert status == JobStatus.COMPLETED and pub.inline == []
    assert "Null dereference of profile" in pub.summaries[0]
    async with db() as s:
        cs = (await s.execute(select(ReviewCommentRow))).scalars().all()
    assert {c.comment_type for c in cs} == {"summary"} and all(c.status == "published" for c in cs)


async def test_line_outside_diff_and_low_confidence_not_published(db):
    await ingest(db, mr_payload("open"))
    prov, pub = world(), FakePublisher()
    out = json.dumps({"findings": json.loads(finding_json(line=999))["findings"] + json.loads(finding_json(conf=0.2))["findings"]})
    await process_job(await claim_one(db), deps_for(db, prov, pub, ScriptedChat([final_turn(out)])))
    assert pub.inline == [] and "No issues found" in pub.summaries[0]


async def test_rereview_does_not_republish_same_finding(db):
    await ingest(db, mr_payload("open"), {"idempotency-key": "1"})
    prov, pub = world(), FakePublisher()
    await process_job(await claim_one(db), deps_for(db, prov, pub, ScriptedChat([final_turn(finding_json())])))
    # new commit, same unfixed bug
    await ingest(db, mr_payload("update", oldrev="sha1", last_commit={"id": "sha2"}), {"idempotency-key": "2"})
    prov.cr = prov.cr.model_copy(update={"head_sha": "sha2"})
    await process_job(await claim_one(db), deps_for(db, prov, pub, ScriptedChat([final_turn(finding_json())])))
    assert len(pub.inline) == 1  # not duplicated


async def test_transient_provider_failure_requeues_with_backoff(db):
    from app.core.errors import TransientError
    await ingest(db, mr_payload("open"))
    prov, pub = world(), FakePublisher()

    async def boom(*a):
        raise TransientError("gitlab 503")
    prov.get_changed_files = boom
    status = await process_job(await claim_one(db), deps_for(db, prov, pub, ScriptedChat([])))
    j = (await all_jobs(db))[0]
    assert status == JobStatus.QUEUED and j.status == "queued" and j.run_after > utcnow() and "503" in j.error


async def test_permanent_failure_fails_job_without_retry(db):
    from app.core.errors import PermanentError
    await ingest(db, mr_payload("open"))
    prov = world()

    async def nope(*a):
        raise PermanentError("gitlab 401")
    prov.get_change_request = nope
    status = await process_job(await claim_one(db), deps_for(db, prov, FakePublisher(), ScriptedChat([])))
    assert status == JobStatus.FAILED


async def test_formatting_only_change_produces_no_findings_and_no_llm_call(db):
    await ingest(db, mr_payload("open"))
    prov = world(diffs.FORMATTING_ONLY_DIFF)
    pub, chat = FakePublisher(), ScriptedChat([])
    status = await process_job(await claim_one(db), deps_for(db, prov, pub, chat))
    assert status == JobStatus.COMPLETED and chat.calls == [] and "No issues found" in pub.summaries[0]


async def test_partial_review_is_communicated(db):
    await ingest(db, mr_payload("open"))
    prov, pub = world(), FakePublisher()
    deps = deps_for(db, prov, pub, ScriptedChat([final_turn('{"findings":[]}')]))
    deps.settings = deps.settings.model_copy(update={"max_diff_chars": 5})
    # one reviewable file but budget too small -> nothing reviewed, marked partial
    status = await process_job(await claim_one(db), deps)
    assert status == JobStatus.PARTIAL and "Partially reviewed" in pub.summaries[0]
    assert (await all_jobs(db))[0].partial


async def test_agent_limit_hit_marks_partial(db):
    await ingest(db, mr_payload("open"))
    prov, pub = world(), FakePublisher()
    deps = deps_for(db, prov, pub, ScriptedChat([tool_turn("get_changed_files")] * 50))
    deps.settings = deps.settings.model_copy(update={"agent_max_steps": 2})
    status = await process_job(await claim_one(db), deps)
    assert status == JobStatus.PARTIAL and "investigation stopped early" in pub.summaries[0]


async def test_worker_run_once_idle_returns_false(db):
    prov, pub = world(), FakePublisher()
    assert await run_once(deps_for(db, prov, pub, ScriptedChat([]))) is False
    await ingest(db, mr_payload("open"))
    assert await run_once(deps_for(db, prov, pub, ScriptedChat([final_turn('{"findings":[]}')]))) is True


# ---------- batched review publishing (GitHub-style single review)
async def test_batched_publisher_end_to_end_persists_and_lists_unplaced_in_summary(db):
    from tests.fakes import FakeBatchPublisher
    await ingest(db, mr_payload("open"))
    prov, pub = world(), FakeBatchPublisher()
    chat = ScriptedChat([final_turn(finding_json())])
    status = await process_job(await claim_one(db), deps_for(db, prov, pub, chat))
    assert status == JobStatus.COMPLETED
    assert len(pub.reviews) == 1
    placed, body = pub.reviews[0]
    assert [c.new_line for c in placed] == [3] and "1 posted inline" in body
    async with db() as s:
        cs = (await s.execute(select(ReviewCommentRow))).scalars().all()
    assert {(c.comment_type, c.status) for c in cs} == {("inline", "published"), ("summary", "published")}


async def test_batched_unplaceable_comment_falls_back_to_summary(db):
    from tests.fakes import FakeBatchPublisher
    await ingest(db, mr_payload("open"))
    pub = FakeBatchPublisher(unplaceable={"app/views.py"})
    await process_job(await claim_one(db), deps_for(db, world(), pub, ScriptedChat([final_turn(finding_json())])))
    placed, body = pub.reviews[0]
    assert placed == [] and "Null dereference of profile" in body and "0 posted inline, 1 listed below" in body


async def test_batched_stale_head_publishes_nothing(db):
    from tests.fakes import FakeBatchPublisher
    await ingest(db, mr_payload("open"))
    prov, pub = world(), FakeBatchPublisher()

    class Moving(ScriptedChat):
        async def complete(self, messages, tools, json_output):
            prov.cr = prov.cr.model_copy(update={"head_sha": "sha-NEW"})
            return await super().complete(messages, tools, json_output)
    status = await process_job(await claim_one(db), deps_for(db, prov, pub, Moving([final_turn(finding_json())])))
    assert status == JobStatus.SUPERSEDED and pub.reviews == []


async def test_batched_publish_failure_requeues_and_records_nothing(db):
    from app.domain.interfaces import PublishError
    from tests.fakes import FakeBatchPublisher
    await ingest(db, mr_payload("open"))
    pub = FakeBatchPublisher(fail=PublishError("github 500"))
    status = await process_job(await claim_one(db), deps_for(db, world(), pub, ScriptedChat([final_turn(finding_json())])))
    assert status == JobStatus.QUEUED
    async with db() as s:
        assert (await s.execute(select(ReviewCommentRow))).scalars().all() == []


async def test_batched_rereview_does_not_republish_same_finding(db):
    from tests.fakes import FakeBatchPublisher
    await ingest(db, mr_payload("open"))
    pub = FakeBatchPublisher()
    await process_job(await claim_one(db), deps_for(db, world(), pub, ScriptedChat([final_turn(finding_json())])))
    await ingest(db, mr_payload("update", oldrev="o", last_commit={"id": "sha2"}))
    await process_job(await claim_one(db), deps_for(db, world(sha="sha2"), pub, ScriptedChat([final_turn(finding_json())])))
    assert len(pub.reviews) == 2 and pub.reviews[1][0] == []


# ---------- GitHub: retry safety and repository rename (real Postgres)
def gh_event(action="opened", repo_id=4242, name="acme/widgets", sha="sha1", delivery="d1", pr=7):
    from app.providers.github import webhook as ghw
    payload = {"action": action, "number": pr,
               "repository": {"id": repo_id, "full_name": name, "default_branch": "main"},
               "pull_request": {"number": pr, "title": "T", "draft": False,
                                "head": {"sha": sha, "ref": "f"}, "base": {"ref": "main"}}}
    return ghw.normalize({"x-github-event": "pull_request", "x-github-delivery": delivery}, payload, "https://api.github.com")


async def test_renamed_github_repository_keeps_one_record_history_and_config(db):
    from app.persistence.models import Repository as RepoRow
    r1 = await ingest_event(db, gh_event(delivery="d1"), "env:GITHUB_TOKEN")
    async with db() as s:
        repo = (await s.execute(select(RepoRow))).scalar_one()
        repo.review_config = {"max_comments": 3}
        repo_pk = repo.id
    # repository renamed on GitHub; next event reports the new full_name under the same numeric id
    r2 = await ingest_event(db, gh_event("synchronize", name="acme/renamed", sha="sha2", delivery="d2"), "env:GITHUB_TOKEN")
    assert r1.outcome == r2.outcome == "queued"
    async with db() as s:
        repos = (await s.execute(select(RepoRow))).scalars().all()
        jobs_ = (await s.execute(select(ReviewJob).order_by(ReviewJob.created_at))).scalars().all()
    assert len(repos) == 1  # no duplicate registration
    assert repos[0].id == repo_pk and repos[0].external_id == "4242" and repos[0].name == "acme/renamed"
    assert repos[0].review_config == {"max_comments": 3}  # configuration preserved
    assert {j.repository_id for j in jobs_} == {repo_pk} and [j.status for j in jobs_] == ["superseded", "queued"]  # history kept


async def test_duplicate_github_registration_creates_one_repository(db):
    from app.persistence.models import Repository as RepoRow
    await ingest_event(db, gh_event(delivery="a"), "env:GITHUB_TOKEN")
    await ingest_event(db, gh_event("reopened", delivery="b"), "env:GITHUB_TOKEN")
    async with db() as s:
        assert len((await s.execute(select(RepoRow))).scalars().all()) == 1


async def test_batched_uncertain_publish_requeues_then_succeeds_without_duplicate(db):
    """Publisher raises PublishUncertainError (timeout, outcome unknown): job is requeued, nothing recorded as
    published; the retry succeeds and records exactly one summary."""
    from app.core.errors import PublishUncertainError
    from tests.fakes import FakeBatchPublisher
    await ingest(db, mr_payload("open"))
    pub = FakeBatchPublisher(fail=PublishUncertainError("timeout"))
    st = await process_job(await claim_one(db), deps_for(db, world(), pub, ScriptedChat([final_turn(finding_json())])))
    assert st == JobStatus.QUEUED
    async with db() as s:
        assert (await s.execute(select(ReviewCommentRow))).scalars().all() == []
        await s.execute(update(ReviewJob).values(run_after=utcnow() - timedelta(seconds=1)))
    pub.fail = None
    st = await process_job(await claim_one(db), deps_for(db, world(), pub, ScriptedChat([final_turn(finding_json())])))
    assert st == JobStatus.COMPLETED and len(pub.reviews) == 1
    async with db() as s:
        cs = (await s.execute(select(ReviewCommentRow).where(ReviewCommentRow.comment_type == "summary"))).scalars().all()
    assert len(cs) == 1


async def test_github_publisher_timeout_after_acceptance_end_to_end_no_duplicate_review(db):
    """Real GitHubPublisher + orchestrator: GitHub applies the review, the response is lost. The job must
    complete with exactly one review on the PR and one summary row in the DB."""
    import httpx
    from app.providers.github.client import GitHubClient, TokenAuth
    from app.providers.github.provider import GitHubProvider
    from app.providers.github.publisher import GitHubPublisher
    from tests.test_github import Gh
    await ingest(db, mr_payload("open"))
    patch = "@@ -1,4 +1,4 @@\n def show(request, user_id):\n     user = repo.find_user(user_id)\n+    name = user.profile.display_name\n-    name = user.name if user else 'anon'\n     return name\n"
    gh = Gh(files=[{"filename": "app/views.py", "status": "modified", "patch": patch}], accept_then_timeout=True)
    def route(req):  # repo id 5 (from the shared fixture payload) resolves to acme/widgets
        if req.url.path == "/repositories/5":
            return httpx.Response(200, json={"id": 5, "full_name": "acme/widgets"})
        return gh(req)
    c = GitHubClient("https://gh.example", TokenAuth("t"), transport=httpx.MockTransport(route))
    pub = GitHubPublisher(c, GitHubProvider(c))
    st = await process_job(await claim_one(db), deps_for(db, world(), pub, ScriptedChat([final_turn(finding_json())])))
    assert st == JobStatus.COMPLETED and gh.posts == 1
    async with db() as s:
        cs = (await s.execute(select(ReviewCommentRow))).scalars().all()
    assert sorted((c.comment_type, c.status) for c in cs) == [("inline", "published"), ("summary", "published")]


async def test_unknown_error_stores_only_generic_summary_and_is_still_retried(db, capsys):
    await ingest(db, mr_payload("open"))
    prov, pub = world(), FakePublisher()
    leak = "401 Unauthorized key=AIzaSyA1234567890abcdefghijkl prompt=SECRET_CODE"

    class Boom(ScriptedChat):
        async def complete(self, messages, tools, json_output):
            raise RuntimeError(leak)
    status = await process_job(await claim_one(db), deps_for(db, prov, pub, Boom([])))
    assert status == JobStatus.QUEUED  # classification unchanged: unknown -> retry
    job = (await all_jobs(db))[0]
    assert job.error == "unexpected error (RuntimeError)"
    assert "AIza" not in job.error and "SECRET_CODE" not in job.error
    assert pub.inline == [] and pub.summaries == []


from app.domain.interfaces import PublishError  # noqa: E402

LEAK = "github 422 token=ghp_SECRETTOKEN1234567890 body=PRIVATE_CODE_SNIPPET"


async def test_batched_publish_failure_stores_generic_error(db):
    from app.domain.interfaces import PublishError
    from tests.fakes import FakeBatchPublisher
    await ingest(db, mr_payload("open"))
    pub = FakeBatchPublisher(fail=PublishError(LEAK))
    status = await process_job(await claim_one(db), deps_for(db, world(), pub, ScriptedChat([final_turn(finding_json())])))
    assert status == JobStatus.QUEUED  # retry classification unchanged
    job = (await all_jobs(db))[0]
    assert job.error == "review publish failed (PublishError)"
    assert "ghp_" not in job.error and "PRIVATE_CODE" not in job.error


async def test_uncertain_publish_failure_stores_generic_error(db):
    from app.core.errors import PublishUncertainError
    from tests.fakes import FakeBatchPublisher
    await ingest(db, mr_payload("open"))
    err = PublishUncertainError(f"review publish outcome uncertain: {LEAK}")
    err.__cause__ = TimeoutError(LEAK)
    pub = FakeBatchPublisher(fail=err)
    status = await process_job(await claim_one(db), deps_for(db, world(), pub, ScriptedChat([final_turn(finding_json())])))
    assert status == JobStatus.QUEUED
    job = (await all_jobs(db))[0]
    assert job.error == "review publish outcome uncertain (TimeoutError)" and "ghp_" not in job.error


async def _summary_failure(db, exc, with_inline):
    await ingest(db, mr_payload("open"))
    pub = FakePublisher()

    async def boom(*a, **k):
        raise exc
    pub.publish_summary = boom
    findings = finding_json() if with_inline else json.dumps({"findings": []})
    chat = ScriptedChat([final_turn(findings)])
    status = await process_job(await claim_one(db), deps_for(db, world(), pub, chat))
    return status, (await all_jobs(db))[0]


async def test_summary_publish_failure_requeues_with_generic_error(db):
    status, job = await _summary_failure(db, PublishError(LEAK), with_inline=False)
    assert status == JobStatus.QUEUED  # no inline comments landed -> transient, as before
    assert job.error == "summary publish failed (PublishError)" and "ghp_" not in job.error


async def test_summary_publish_failure_after_inline_records_generic_comment_error(db):
    status, job = await _summary_failure(db, PublishError(LEAK), with_inline=True)
    assert status == JobStatus.COMPLETED  # inline posted, summary failure tolerated, as before
    async with db() as s:
        rows = (await s.execute(select(ReviewCommentRow).where(ReviewCommentRow.comment_type == "summary"))).scalars().all()
    errs = {r.error for r in rows if r.status == "failed"}
    assert errs == {"summary publish failed (PublishError)"}
    assert all("ghp_" not in (r.error or "") and "PRIVATE" not in (r.error or "") for r in rows)


async def test_transient_summary_failure_requeues_with_generic_error(db):
    from app.core.errors import TransientError
    status, job = await _summary_failure(db, TransientError(LEAK), with_inline=True)
    assert status == JobStatus.QUEUED
    assert job.error == "summary publish failed (TransientError)"
