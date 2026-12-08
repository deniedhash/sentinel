import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import (
    Boolean,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.persistence.models.base import Base, IdMixin, TimestampMixin, utcnow


class ProviderInstallation(IdMixin, TimestampMixin, Base):
    __tablename__ = "provider_installations"
    __table_args__ = (UniqueConstraint("provider", "scope"),)

    provider: Mapped[str] = mapped_column(String(32))
    scope: Mapped[str] = mapped_column(String(512))  # e.g. base URL / group / org
    # Fernet-encrypted credential, or NULL when the credential comes from env config.
    credential_encrypted: Mapped[str | None] = mapped_column(Text)
    credential_ref: Mapped[str | None] = mapped_column(String(128))  # e.g. "env:GITLAB_TOKEN"
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)


class Repository(IdMixin, TimestampMixin, Base):
    __tablename__ = "repositories"
    __table_args__ = (UniqueConstraint("installation_id", "external_id"),)

    installation_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("provider_installations.id", ondelete="CASCADE"), index=True
    )
    external_id: Mapped[str] = mapped_column(String(128))
    name: Mapped[str] = mapped_column(String(512))
    default_branch: Mapped[str] = mapped_column(String(256), default="main")
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    review_config: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict)

    installation: Mapped[ProviderInstallation] = relationship(lazy="joined")


class ChangeRequestRow(IdMixin, TimestampMixin, Base):
    __tablename__ = "change_requests"
    __table_args__ = (UniqueConstraint("repository_id", "external_id"),)

    repository_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("repositories.id", ondelete="CASCADE"), index=True
    )
    external_id: Mapped[str] = mapped_column(String(128))
    title: Mapped[str] = mapped_column(Text, default="")
    source_branch: Mapped[str] = mapped_column(String(512), default="")
    target_branch: Mapped[str] = mapped_column(String(512), default="")
    head_sha: Mapped[str] = mapped_column(String(64))
    state: Mapped[str] = mapped_column(String(16), default="open")
    web_url: Mapped[str] = mapped_column(Text, default="")


class ReviewJob(IdMixin, TimestampMixin, Base):
    __tablename__ = "review_jobs"
    __table_args__ = (
        UniqueConstraint("idempotency_key"),
        Index("ix_review_jobs_claim", "status", "run_after"),
        Index("ix_review_jobs_change_request", "change_request_id", "created_at"),
    )

    repository_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("repositories.id", ondelete="CASCADE"), index=True
    )
    change_request_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("change_requests.id", ondelete="CASCADE")
    )
    head_sha: Mapped[str] = mapped_column(String(64))
    status: Mapped[str] = mapped_column(String(16), default="queued")
    attempt_count: Mapped[int] = mapped_column(Integer, default=0)
    idempotency_key: Mapped[str] = mapped_column(String(256))
    trigger: Mapped[str] = mapped_column(String(32), default="webhook")
    error: Mapped[str | None] = mapped_column(Text)
    run_after: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    lease_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    partial: Mapped[bool] = mapped_column(Boolean, default=False)
    partial_reason: Mapped[str | None] = mapped_column(Text)
    summary: Mapped[str | None] = mapped_column(Text)
    execution_metadata: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict)


class ReviewFindingRow(IdMixin, Base):
    __tablename__ = "review_findings"
    __table_args__ = (
        UniqueConstraint("review_job_id", "fingerprint"),
        Index("ix_review_findings_fingerprint", "fingerprint"),
    )

    review_job_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("review_jobs.id", ondelete="CASCADE"), index=True
    )
    file_path: Mapped[str] = mapped_column(Text)
    new_line: Mapped[int | None] = mapped_column(Integer)
    old_line: Mapped[int | None] = mapped_column(Integer)
    severity: Mapped[str] = mapped_column(String(16))
    category: Mapped[str] = mapped_column(String(32))
    title: Mapped[str] = mapped_column(Text)
    description: Mapped[str] = mapped_column(Text)
    suggestion: Mapped[str] = mapped_column(Text, default="")
    confidence: Mapped[float] = mapped_column(Float)
    fingerprint: Mapped[str] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class ReviewCommentRow(IdMixin, Base):
    __tablename__ = "review_comments"

    review_job_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("review_jobs.id", ondelete="CASCADE"), index=True
    )
    finding_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("review_findings.id", ondelete="CASCADE"), index=True
    )
    external_id: Mapped[str | None] = mapped_column(String(256))
    comment_type: Mapped[str] = mapped_column(String(16))
    status: Mapped[str] = mapped_column(String(16), default="pending")
    error: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class WebhookEvent(IdMixin, Base):
    __tablename__ = "webhook_events"
    __table_args__ = (UniqueConstraint("provider", "event_key"),)

    provider: Mapped[str] = mapped_column(String(32))
    event_key: Mapped[str] = mapped_column(String(256))
    event_type: Mapped[str] = mapped_column(String(64))
    payload: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict)  # minimal fields only
    status: Mapped[str] = mapped_column(String(16), default="received")
    error: Mapped[str | None] = mapped_column(Text)
    received_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
