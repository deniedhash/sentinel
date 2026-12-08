"""Provider-independent domain objects consumed by the review engine."""
from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field

from app.domain.enums import Category, ChangeRequestState, ProviderType, Severity


class Repository(BaseModel):
    model_config = ConfigDict(frozen=True)

    provider: ProviderType
    external_id: str
    name: str
    default_branch: str = "main"


class ChangeRequest(BaseModel):
    model_config = ConfigDict(frozen=True)

    external_id: str
    title: str
    description: str = ""
    source_branch: str
    target_branch: str
    head_sha: str
    base_sha: str | None = None
    start_sha: str | None = None  # provider diff-anchor; opaque to the engine
    state: ChangeRequestState = ChangeRequestState.OPEN
    web_url: str = ""


class ChangedFile(BaseModel):
    model_config = ConfigDict(frozen=True)

    old_path: str
    new_path: str
    diff: str  # unified diff hunks only (no file header)
    is_new: bool = False
    is_deleted: bool = False
    is_renamed: bool = False
    is_binary: bool = False
    diff_truncated: bool = False  # provider omitted/truncated this diff

    @property
    def path(self) -> str:
        return self.new_path if not self.is_deleted else self.old_path


class ReviewFinding(BaseModel):
    file_path: str
    new_line: int | None = None
    old_line: int | None = None
    severity: Severity
    category: Category
    title: str
    description: str
    suggestion: str = ""
    confidence: float = Field(ge=0, le=1)
    fingerprint: str = ""


class ReviewComment(BaseModel):
    """A publishable unit: inline (anchored to a changed line) or summary."""

    finding: ReviewFinding | None = None
    body: str
    file_path: str | None = None
    new_line: int | None = None
    old_line: int | None = None

    @property
    def is_inline(self) -> bool:
        return self.finding is not None and self.file_path is not None


class Review(BaseModel):
    head_sha: str
    findings: list[ReviewFinding] = Field(default_factory=list)
    partial: bool = False
    partial_reason: str = ""
    started_at: datetime | None = None
    summary_note: str = ""
