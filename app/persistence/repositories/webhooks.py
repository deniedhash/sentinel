import uuid

from sqlalchemy import select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.domain.enums import WebhookStatus
from app.domain.events import NormalizedEvent
from app.persistence.models import WebhookEvent


async def record_event(s: AsyncSession, ev: NormalizedEvent) -> tuple[uuid.UUID, bool]:
    """Returns (event id, should_process). Duplicates already processed/ignored are skipped;
    events stuck in received/failed (crash mid-processing) are reprocessed safely because
    every downstream step is idempotent."""
    minimal = {"repo": ev.repo_external_id, "request": ev.request_external_id, "head_sha": ev.head_sha,
               "kind": ev.kind.value}
    stmt = (
        insert(WebhookEvent)
        .values(id=uuid.uuid4(), provider=ev.provider.value, event_key=ev.event_key, event_type=ev.event_type,
                payload=minimal, status=WebhookStatus.RECEIVED.value)
        .on_conflict_do_nothing(index_elements=["provider", "event_key"])
        .returning(WebhookEvent.id)
    )
    new_id = (await s.execute(stmt)).scalar_one_or_none()
    if new_id:
        return new_id, True
    row = (await s.execute(
        select(WebhookEvent).where(WebhookEvent.provider == ev.provider.value, WebhookEvent.event_key == ev.event_key)
    )).scalar_one()
    return row.id, row.status in (WebhookStatus.RECEIVED.value, WebhookStatus.FAILED.value)


async def mark_event(s: AsyncSession, event_id: uuid.UUID, status: WebhookStatus, error: str | None = None) -> None:
    await s.execute(update(WebhookEvent).where(WebhookEvent.id == event_id).values(status=status.value, error=error))
