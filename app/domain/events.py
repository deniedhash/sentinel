from enum import StrEnum

from pydantic import BaseModel

from app.domain.enums import ProviderType


class EventKind(StrEnum):
    REVIEW_REQUESTED = "review_requested"  # opened / reopened / new commits
    CLOSED = "closed"  # closed or merged
    IGNORED = "ignored"


class NormalizedEvent(BaseModel):
    """Provider-independent webhook result consumed by the ingestion service."""

    provider: ProviderType
    kind: EventKind
    event_key: str
    event_type: str
    repo_external_id: str = ""
    repo_name: str = ""
    default_branch: str = "main"
    scope: str = ""  # installation scope, e.g. GitLab base URL
    request_external_id: str = ""
    head_sha: str = ""
    title: str = ""
    source_branch: str = ""
    target_branch: str = ""
    web_url: str = ""
    reason: str = ""  # why ignored
