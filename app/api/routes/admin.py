import uuid
from collections.abc import Callable
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.dependencies import get_bundle_builder, get_session, require_admin
from app.core.errors import PermanentError, TransientError
from app.domain.enums import ChangeRequestState, JobStatus
from app.domain.events import NormalizedEvent
from app.persistence.models import ChangeRequestRow, Repository, ReviewFindingRow, ReviewJob
from app.persistence.repositories import catalog, jobs

router = APIRouter(dependencies=[Depends(require_admin)], tags=["admin"])

REVIEW_CONFIG_KEYS = {"confidence_threshold", "max_comments"}


class RepositoryOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: uuid.UUID
    external_id: str
    name: str
    default_branch: str
    enabled: bool
    review_config: dict[str, Any]


class RepositoryPatch(BaseModel):
    enabled: bool | None = None
    review_config: dict[str, Any] | None = None

    @field_validator("review_config")
    @classmethod
    def _check(cls, v):
        if v is None:
            return v
        unknown = set(v) - REVIEW_CONFIG_KEYS
        if unknown:
            raise ValueError(f"unknown review_config keys: {sorted(unknown)}")
        if "confidence_threshold" in v and not (isinstance(v["confidence_threshold"], int | float) and 0 <= v["confidence_threshold"] <= 1):
            raise ValueError("confidence_threshold must be within 0..1")
        if "max_comments" in v and not (isinstance(v["max_comments"], int) and 0 <= v["max_comments"] <= 100):
            raise ValueError("max_comments must be an int within 0..100")
        return v


class ReviewOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: uuid.UUID
    repository_id: uuid.UUID
    change_request_id: uuid.UUID
    head_sha: str
    status: str
    attempt_count: int
    trigger: str
    error: str | None
    partial: bool
    partial_reason: str | None
    summary: str | None
    execution_metadata: dict[str, Any]


class FindingOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: uuid.UUID
    file_path: str
    new_line: int | None
    old_line: int | None
    severity: str
    category: str
    title: str
    description: str
    suggestion: str
    confidence: float
    fingerprint: str


async def _repo_or_404(s: AsyncSession, repo_id: uuid.UUID) -> Repository:
    repo = (await s.execute(select(Repository).where(Repository.id == repo_id))).scalar_one_or_none()
    if repo is None:
        raise HTTPException(404, "repository not found")
    return repo


async def _job_or_404(s: AsyncSession, review_id: uuid.UUID) -> ReviewJob:
    job = (await s.execute(select(ReviewJob).where(ReviewJob.id == review_id))).scalar_one_or_none()
    if job is None:
        raise HTTPException(404, "review not found")
    return job


@router.get("/repositories", response_model=list[RepositoryOut])
async def list_repositories(limit: int = Query(50, ge=1, le=200), offset: int = Query(0, ge=0),
                            s: AsyncSession = Depends(get_session)):
    rows = await s.execute(select(Repository).order_by(Repository.name).limit(limit).offset(offset))
    return rows.scalars().all()


@router.get("/repositories/{repository_id}", response_model=RepositoryOut)
async def get_repository(repository_id: uuid.UUID, s: AsyncSession = Depends(get_session)):
    return await _repo_or_404(s, repository_id)


@router.patch("/repositories/{repository_id}", response_model=RepositoryOut)
async def patch_repository(repository_id: uuid.UUID, body: RepositoryPatch, s: AsyncSession = Depends(get_session)):
    repo = await _repo_or_404(s, repository_id)
    if body.enabled is not None:
        repo.enabled = body.enabled
    if body.review_config is not None:
        repo.review_config = body.review_config
    return repo


@router.post("/repositories/{repository_id}/change-requests/{request_id}/reviews",
             response_model=ReviewOut, status_code=status.HTTP_202_ACCEPTED)
async def trigger_review(repository_id: uuid.UUID, request_id: str, s: AsyncSession = Depends(get_session),
                         build: Callable = Depends(get_bundle_builder)):
    """Manually queue a review for the change request's current head commit (idempotent per head SHA)."""
    repo = await _repo_or_404(s, repository_id)
    inst = repo.installation
    bundle = None
    try:
        bundle = build(inst.provider, inst.scope, inst.credential_encrypted)
        live = await bundle.provider.get_change_request(repo.external_id, request_id)
    except PermanentError as e:
        raise HTTPException(502, f"provider error: {e}")
    except TransientError as e:
        raise HTTPException(503, f"provider unavailable: {e}")
    finally:
        if bundle:
            await bundle.aclose()
    if live.state != ChangeRequestState.OPEN:
        raise HTTPException(409, f"change request is {live.state.value}")
    ev = NormalizedEvent(provider=inst.provider, kind="review_requested", event_key="manual", event_type="manual",
                         repo_external_id=repo.external_id, repo_name=repo.name, request_external_id=live.external_id,
                         head_sha=live.head_sha, title=live.title, source_branch=live.source_branch,
                         target_branch=live.target_branch, web_url=live.web_url)
    cr = await catalog.upsert_change_request(s, repo, ev, ChangeRequestState.OPEN.value)
    await jobs.supersede_other_jobs(s, cr.id, live.head_sha, JobStatus.SUPERSEDED, "newer commit")
    key = jobs.idempotency_key(inst.provider, repo.external_id, live.external_id, live.head_sha)
    job, _ = await jobs.enqueue_job(s, repo, cr, live.head_sha, key, trigger="manual")
    return job


@router.get("/repositories/{repository_id}/change-requests/{request_id}/reviews", response_model=list[ReviewOut])
async def list_reviews(repository_id: uuid.UUID, request_id: str, s: AsyncSession = Depends(get_session)):
    await _repo_or_404(s, repository_id)
    cr = (await s.execute(select(ChangeRequestRow).where(ChangeRequestRow.repository_id == repository_id,
                                                         ChangeRequestRow.external_id == request_id))).scalar_one_or_none()
    if cr is None:
        raise HTTPException(404, "change request not found")
    rows = await s.execute(select(ReviewJob).where(ReviewJob.change_request_id == cr.id)
                           .order_by(ReviewJob.created_at.desc()))
    return rows.scalars().all()


@router.get("/reviews/{review_id}", response_model=ReviewOut)
async def get_review(review_id: uuid.UUID, s: AsyncSession = Depends(get_session)):
    return await _job_or_404(s, review_id)


@router.get("/reviews/{review_id}/findings", response_model=list[FindingOut])
async def get_findings(review_id: uuid.UUID, s: AsyncSession = Depends(get_session)):
    await _job_or_404(s, review_id)
    rows = await s.execute(select(ReviewFindingRow).where(ReviewFindingRow.review_job_id == review_id)
                           .order_by(ReviewFindingRow.created_at))
    return rows.scalars().all()


@router.post("/reviews/{review_id}/retry", response_model=ReviewOut, status_code=status.HTTP_202_ACCEPTED)
async def retry_review(review_id: uuid.UUID, s: AsyncSession = Depends(get_session)):
    job = await _job_or_404(s, review_id)
    if not await jobs.reset_for_retry(s, review_id):
        raise HTTPException(409, f"only failed or cancelled reviews can be retried (status: {job.status})")
    await s.refresh(job)
    return job
