"""Webhook event -> repository/change request upsert -> idempotent review job."""
from dataclasses import dataclass

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.logging import get_logger
from app.domain.enums import ChangeRequestState, JobStatus, WebhookStatus
from app.domain.events import EventKind, NormalizedEvent
from app.persistence.repositories import catalog, jobs, webhooks

log = get_logger("ingestion")


@dataclass
class IngestResult:
    outcome: str  # duplicate | ignored | queued | existing_job | cancelled | repository_disabled
    job_id: str | None = None


async def ingest_event(session_factory, ev: NormalizedEvent, credential_ref: str) -> IngestResult:
    """session_factory() -> async context manager yielding a transactional AsyncSession."""
    async with session_factory() as s:
        event_id, should_process = await webhooks.record_event(s, ev)
    if not should_process:
        return IngestResult("duplicate")
    try:
        async with session_factory() as s:
            result = await _process(s, ev, credential_ref)
            await webhooks.mark_event(
                s, event_id, WebhookStatus.IGNORED if result.outcome in ("ignored", "repository_disabled")
                else WebhookStatus.PROCESSED)
        return result
    except Exception as exc:
        async with session_factory() as s:
            await webhooks.mark_event(s, event_id, WebhookStatus.FAILED, error=type(exc).__name__)
        raise


async def _process(s: AsyncSession, ev: NormalizedEvent, credential_ref: str) -> IngestResult:
    if ev.kind == EventKind.IGNORED:
        return IngestResult("ignored")
    inst = await catalog.upsert_installation(s, ev.provider.value, ev.scope, credential_ref)
    if not inst.enabled:
        return IngestResult("repository_disabled")
    repo = await catalog.upsert_repository(s, inst, ev)
    if not repo.enabled:
        return IngestResult("repository_disabled")

    if ev.kind == EventKind.CLOSED:
        cr = await catalog.upsert_change_request(s, repo, ev, ChangeRequestState.CLOSED.value)
        n = await jobs.supersede_other_jobs(s, cr.id, None, JobStatus.CANCELLED, "change request closed")
        log.info("change_request_closed", cancelled_jobs=n)
        return IngestResult("cancelled")

    cr = await catalog.upsert_change_request(s, repo, ev, ChangeRequestState.OPEN.value)
    await jobs.supersede_other_jobs(s, cr.id, ev.head_sha, JobStatus.SUPERSEDED, "newer commit pushed")
    key = jobs.idempotency_key(ev.provider.value, ev.repo_external_id, ev.request_external_id, ev.head_sha)
    job, created = await jobs.enqueue_job(s, repo, cr, ev.head_sha, key, trigger="webhook")
    return IngestResult("queued" if created else "existing_job", str(job.id))
