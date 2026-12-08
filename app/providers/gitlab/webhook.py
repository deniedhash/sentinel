import hashlib
from typing import Any

from app.core.security import constant_time_equals
from app.domain.enums import ProviderType
from app.domain.events import EventKind, NormalizedEvent


def verify_token(header_value: str | None, secret: str) -> bool:
    """GitLab sends the configured secret verbatim in X-Gitlab-Token."""
    return bool(secret) and header_value is not None and constant_time_equals(header_value, secret)


def event_key(headers: dict[str, str], body: bytes) -> str:
    return (
        headers.get("idempotency-key")
        or headers.get("x-gitlab-event-uuid")
        or "sha256:" + hashlib.sha256(body).hexdigest()
    )


def normalize(headers: dict[str, str], payload: dict[str, Any], body: bytes, base_url: str) -> NormalizedEvent:
    """Translate a GitLab webhook into a provider-neutral event."""
    key = event_key(headers, body)
    gl_event = headers.get("x-gitlab-event", "")
    base = dict(provider=ProviderType.GITLAB, event_key=key, event_type=gl_event or payload.get("object_kind", ""))
    if payload.get("object_kind") != "merge_request":
        return NormalizedEvent(kind=EventKind.IGNORED, reason="not a merge request event", **base)

    attrs = payload.get("object_attributes") or {}
    project = payload.get("project") or {}
    common = dict(
        **base,
        scope=base_url.rstrip("/"),
        repo_external_id=str(project.get("id") or payload.get("project", {}).get("id", "")),
        repo_name=project.get("path_with_namespace", ""),
        default_branch=project.get("default_branch") or "main",
        request_external_id=str(attrs.get("iid", "")),
        head_sha=(attrs.get("last_commit") or {}).get("id", ""),
        title=attrs.get("title", ""),
        source_branch=attrs.get("source_branch", ""),
        target_branch=attrs.get("target_branch", ""),
        web_url=attrs.get("url", ""),
    )
    if not common["repo_external_id"] or not common["request_external_id"]:
        return NormalizedEvent(kind=EventKind.IGNORED, reason="missing project or iid", **common)
    action = attrs.get("action", "")
    if action in ("close", "merge") or attrs.get("state") in ("closed", "merged"):
        return NormalizedEvent(kind=EventKind.CLOSED, **common)
    if attrs.get("draft") or attrs.get("work_in_progress"):
        return NormalizedEvent(kind=EventKind.IGNORED, reason="draft", **common)
    if action in ("open", "reopen") or (action == "update" and attrs.get("oldrev")):
        if not common["head_sha"]:
            return NormalizedEvent(kind=EventKind.IGNORED, reason="no head sha", **common)
        return NormalizedEvent(kind=EventKind.REVIEW_REQUESTED, **common)
    return NormalizedEvent(kind=EventKind.IGNORED, reason=f"action {action!r} does not change code", **common)
