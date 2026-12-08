import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import and_, or_, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.domain.enums import JobStatus
from app.persistence.models import ChangeRequestRow, ProviderInstallation, Repository, ReviewJob
from app.persistence.models.base import utcnow

ACTIVE = (JobStatus.QUEUED.value, JobStatus.PROCESSING.value)


def idempotency_key(provider: str, repo_external_id: str, request_external_id: str, head_sha: str) -> str:
    return f"{provider}:{repo_external_id}:{request_external_id}:{head_sha}"


async def enqueue_job(s: AsyncSession, repo: Repository, cr: ChangeRequestRow, head_sha: str,
                      key: str, trigger: str) -> tuple[ReviewJob, bool]:
    """Idempotent: a second call with the same key returns the existing job."""
    stmt = (
        insert(ReviewJob)
        .values(id=uuid.uuid4(), repository_id=repo.id, change_request_id=cr.id, head_sha=head_sha,
                status=JobStatus.QUEUED.value, attempt_count=0, idempotency_key=key, trigger=trigger,
                run_after=utcnow(), execution_metadata={})
        .on_conflict_do_nothing(index_elements=["idempotency_key"])
        .returning(ReviewJob.id)
    )
    created = (await s.execute(stmt)).scalar_one_or_none() is not None
    job = (await s.execute(select(ReviewJob).where(ReviewJob.idempotency_key == key))).scalar_one()
    return job, created


async def supersede_other_jobs(s: AsyncSession, cr_id: uuid.UUID, keep_sha: str | None, status: JobStatus,
                               reason: str) -> int:
    """Obsolete active jobs for a change request (different head SHA, or all if keep_sha is None)."""
    cond = [ReviewJob.change_request_id == cr_id, ReviewJob.status.in_(ACTIVE)]
    if keep_sha is not None:
        cond.append(ReviewJob.head_sha != keep_sha)
    res = await s.execute(
        update(ReviewJob).where(and_(*cond))
        .values(status=status.value, error=reason, finished_at=utcnow(), lease_expires_at=None)
    )
    return res.rowcount


@dataclass
class JobSnapshot:
    job_id: uuid.UUID
    head_sha: str
    attempt: int
    repo_id: uuid.UUID
    repo_external_id: str
    repo_config: dict[str, Any]
    request_external_id: str
    change_request_id: uuid.UUID
    provider: str
    scope: str
    credential_encrypted: str | None


async def recover_abandoned(s: AsyncSession, max_attempts: int, now: datetime) -> int:
    expired = and_(ReviewJob.status == JobStatus.PROCESSING.value, ReviewJob.lease_expires_at < now)
    failed = await s.execute(
        update(ReviewJob).where(expired, ReviewJob.attempt_count >= max_attempts)
        .values(status=JobStatus.FAILED.value, error="abandoned: lease expired after max attempts",
                finished_at=now, lease_expires_at=None)
    )
    requeued = await s.execute(
        update(ReviewJob).where(expired, ReviewJob.attempt_count < max_attempts)
        .values(status=JobStatus.QUEUED.value, error="recovered: lease expired", run_after=now, lease_expires_at=None)
    )
    return failed.rowcount + requeued.rowcount


async def claim_next(s: AsyncSession, lease_seconds: int, max_attempts: int,
                     now: datetime | None = None) -> JobSnapshot | None:
    """Claim one due job with FOR UPDATE SKIP LOCKED. Must run in its own short transaction."""
    now = now or utcnow()
    await recover_abandoned(s, max_attempts, now)
    row = (await s.execute(
        select(ReviewJob).where(ReviewJob.status == JobStatus.QUEUED.value, ReviewJob.run_after <= now)
        .order_by(ReviewJob.run_after).limit(1).with_for_update(skip_locked=True)
    )).scalar_one_or_none()
    if row is None:
        return None
    row.status = JobStatus.PROCESSING.value
    row.attempt_count += 1
    row.started_at = now
    row.lease_expires_at = now + timedelta(seconds=lease_seconds)
    repo = (await s.execute(select(Repository).where(Repository.id == row.repository_id))).scalar_one()
    cr = (await s.execute(select(ChangeRequestRow).where(ChangeRequestRow.id == row.change_request_id))).scalar_one()
    inst: ProviderInstallation = repo.installation
    return JobSnapshot(row.id, row.head_sha, row.attempt_count, repo.id, repo.external_id, repo.review_config or {},
                       cr.external_id, cr.id, inst.provider, inst.scope, inst.credential_encrypted)


async def get_status(s: AsyncSession, job_id: uuid.UUID) -> str | None:
    return (await s.execute(select(ReviewJob.status).where(ReviewJob.id == job_id))).scalar_one_or_none()


async def finish_job(s: AsyncSession, job_id: uuid.UUID, status: JobStatus, *, error: str | None = None,
                     partial: bool = False, partial_reason: str | None = None, summary: str | None = None,
                     metadata: dict[str, Any] | None = None) -> bool:
    """Terminal transition, only if the job is still PROCESSING (never overwrites superseded/cancelled)."""
    res = await s.execute(
        update(ReviewJob).where(ReviewJob.id == job_id, ReviewJob.status == JobStatus.PROCESSING.value)
        .values(status=status.value, error=error, partial=partial, partial_reason=partial_reason, summary=summary,
                execution_metadata=metadata or {}, finished_at=utcnow(), lease_expires_at=None)
    )
    return res.rowcount == 1


async def schedule_retry(s: AsyncSession, job_id: uuid.UUID, attempt: int, error: str, max_attempts: int,
                         backoff_base: int, now: datetime | None = None) -> JobStatus:
    """Transient failure: requeue with exponential backoff, or fail after max attempts."""
    now = now or utcnow()
    if attempt >= max_attempts:
        await finish_job(s, job_id, JobStatus.FAILED, error=f"gave up after {attempt} attempts: {error}")
        return JobStatus.FAILED
    delay = backoff_base * (2 ** (attempt - 1))
    await s.execute(
        update(ReviewJob).where(ReviewJob.id == job_id, ReviewJob.status == JobStatus.PROCESSING.value)
        .values(status=JobStatus.QUEUED.value, error=error, run_after=now + timedelta(seconds=delay),
                lease_expires_at=None)
    )
    return JobStatus.QUEUED


async def reset_for_retry(s: AsyncSession, job_id: uuid.UUID) -> bool:
    res = await s.execute(
        update(ReviewJob).where(ReviewJob.id == job_id, ReviewJob.status.in_([JobStatus.FAILED.value,
                                                                              JobStatus.CANCELLED.value]))
        .values(status=JobStatus.QUEUED.value, attempt_count=0, error=None, run_after=utcnow(),
                finished_at=None, lease_expires_at=None)
    )
    return res.rowcount == 1
