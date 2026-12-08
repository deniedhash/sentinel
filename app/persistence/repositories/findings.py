import uuid

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.domain.models import ReviewFinding
from app.persistence.models import ReviewCommentRow, ReviewFindingRow, ReviewJob


async def published_fingerprints(s: AsyncSession, change_request_id: uuid.UUID) -> set[str]:
    rows = await s.execute(
        select(ReviewFindingRow.fingerprint)
        .join(ReviewCommentRow, ReviewCommentRow.finding_id == ReviewFindingRow.id)
        .join(ReviewJob, ReviewJob.id == ReviewFindingRow.review_job_id)
        .where(ReviewJob.change_request_id == change_request_id, ReviewCommentRow.status == "published")
    )
    return set(rows.scalars())


async def replace_findings(s: AsyncSession, job_id: uuid.UUID, findings: list[ReviewFinding]) -> dict[str, uuid.UUID]:
    """Store findings for a job (a retry replaces the previous attempt's unpublished rows)."""
    published = set((await s.execute(
        select(ReviewFindingRow.id).join(ReviewCommentRow, ReviewCommentRow.finding_id == ReviewFindingRow.id)
        .where(ReviewFindingRow.review_job_id == job_id, ReviewCommentRow.status == "published")
    )).scalars())
    await s.execute(delete(ReviewFindingRow).where(ReviewFindingRow.review_job_id == job_id,
                                                   ReviewFindingRow.id.not_in(published)))
    ids: dict[str, uuid.UUID] = {}
    for f in findings:
        row = ReviewFindingRow(
            id=uuid.uuid4(), review_job_id=job_id, file_path=f.file_path, new_line=f.new_line, old_line=f.old_line,
            severity=f.severity.value, category=f.category.value, title=f.title, description=f.description,
            suggestion=f.suggestion, confidence=f.confidence, fingerprint=f.fingerprint,
        )
        s.add(row)
        ids[f.fingerprint] = row.id
    await s.flush()
    return ids


async def record_comment(s: AsyncSession, job_id: uuid.UUID, finding_id: uuid.UUID | None, comment_type: str,
                         status: str, external_id: str | None = None, error: str | None = None) -> None:
    s.add(ReviewCommentRow(id=uuid.uuid4(), review_job_id=job_id, finding_id=finding_id, comment_type=comment_type,
                           status=status, external_id=external_id, error=error))
    await s.flush()
