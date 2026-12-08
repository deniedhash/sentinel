import hashlib
import hmac
from typing import Any

from app.core.security import constant_time_equals
from app.domain.enums import ProviderType
from app.domain.events import EventKind, NormalizedEvent

REVIEW_ACTIONS = {"opened", "reopened", "synchronize", "ready_for_review"}


def sign(body: bytes, secret: str) -> str:
    return "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()


def verify_signature(header_value: str | None, body: bytes, secret: str) -> bool:
    """X-Hub-Signature-256 is `sha256=` + HMAC-SHA256(secret, raw body). An unconfigured secret never authenticates."""
    return bool(secret) and bool(header_value) and constant_time_equals(header_value, sign(body, secret))


def normalize(headers: dict[str, str], payload: dict[str, Any], api_url: str) -> NormalizedEvent:
    """Translate a GitHub webhook into a provider-neutral event. Headers must be lower-cased."""
    gh_event = headers.get("x-github-event", "")
    delivery = headers.get("x-github-delivery", "")
    base = dict(provider=ProviderType.GITHUB, event_key=f"delivery:{delivery}", event_type=gh_event)
    if gh_event != "pull_request":
        return NormalizedEvent(kind=EventKind.IGNORED, reason=f"event {gh_event!r} not handled", **base)

    pr = payload.get("pull_request") or {}
    repo = payload.get("repository") or {}
    head = pr.get("head") or {}
    common = dict(
        **base,
        scope=api_url.rstrip("/"),
        repo_external_id=str(repo.get("id") or ""),  # immutable; full_name changes on rename
        repo_name=repo.get("full_name", ""),
        default_branch=repo.get("default_branch") or "main",
        request_external_id=str(pr.get("number") or payload.get("number") or ""),
        head_sha=head.get("sha", ""),
        title=pr.get("title", ""),
        source_branch=head.get("ref", ""),
        target_branch=(pr.get("base") or {}).get("ref", ""),
        web_url=pr.get("html_url", ""),
    )
    if not common["repo_external_id"] or not common["request_external_id"]:
        return NormalizedEvent(kind=EventKind.IGNORED, reason="missing repository id or pull request number", **common)
    action = payload.get("action", "")
    if action == "closed":
        return NormalizedEvent(kind=EventKind.CLOSED, **common)
    if action in REVIEW_ACTIONS:
        if pr.get("draft"):
            return NormalizedEvent(kind=EventKind.IGNORED, reason="draft", **common)
        if not common["head_sha"]:
            return NormalizedEvent(kind=EventKind.IGNORED, reason="no head sha", **common)
        return NormalizedEvent(kind=EventKind.REVIEW_REQUESTED, **common)
    return NormalizedEvent(kind=EventKind.IGNORED, reason=f"action {action!r} does not change code", **common)
