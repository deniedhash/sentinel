from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Protocol

from app.domain.models import ChangedFile, ChangeRequest, ReviewComment


@dataclass(frozen=True)
class ProviderCapabilities:
    inline_comments: bool = True
    summary_comments: bool = True
    file_search: bool = True
    batched_review: bool = False  # publisher submits all comments + summary as one atomic review


class SourceControlProvider(Protocol):
    """Read-only access to a repository. Everything the review engine may know
    about the outside world goes through this interface."""

    capabilities: ProviderCapabilities

    async def get_change_request(self, repo_id: str, request_id: str) -> ChangeRequest: ...

    async def get_changed_files(self, repo_id: str, request_id: str) -> list[ChangedFile]: ...

    async def read_file(self, repo_id: str, path: str, sha: str) -> str | None:
        """File content at an exact commit, or None if absent."""

    async def list_files(self, repo_id: str, sha: str) -> list[str]:
        """All file paths at a commit."""


@dataclass(frozen=True)
class PublishedComment:
    external_id: str | None
    inline: bool


class PublishError(Exception):
    """Raised when a comment cannot be published. `invalid_position` marks
    anchoring failures so the caller can fall back to the summary."""

    def __init__(self, message: str, *, invalid_position: bool = False):
        super().__init__(message)
        self.invalid_position = invalid_position


class ReviewPublisher(Protocol):
    capabilities: ProviderCapabilities

    async def publish_inline(
        self, repo_id: str, request: ChangeRequest, comment: ReviewComment
    ) -> PublishedComment: ...

    async def publish_summary(
        self, repo_id: str, request: ChangeRequest, body: str
    ) -> PublishedComment: ...


@dataclass
class BatchResult:
    placed: list[tuple[ReviewComment, str | None]] = field(default_factory=list)
    unplaced: list[ReviewComment] = field(default_factory=list)
    summary_external_id: str | None = None


class BatchReviewPublisher(ReviewPublisher, Protocol):
    """Publishers whose platform submits inline comments and the summary as a single review
    (capabilities.batched_review). The publisher decides which comments can be anchored and
    calls `build_summary(placed_count, unplaced)` to obtain the summary body. Comments the platform
    already shows (duplicates) appear in neither list."""

    async def publish_review(
        self, repo_id: str, request: ChangeRequest, comments: list[ReviewComment],
        build_summary: Callable[[int, list[ReviewComment]], str],
    ) -> BatchResult: ...
