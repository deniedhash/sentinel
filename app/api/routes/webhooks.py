import json
from collections.abc import Callable

from fastapi import APIRouter, Depends, HTTPException, Request, status

from app.api.dependencies import get_session_factory
from app.core.config import Settings, get_settings
from app.core.logging import get_logger
from app.providers.github import webhook as github_webhook
from app.providers.gitlab import webhook as gitlab_webhook
from app.review.ingestion import ingest_event

router = APIRouter(tags=["webhooks"])
log = get_logger("webhooks")


@router.post("/webhooks/gitlab", status_code=status.HTTP_202_ACCEPTED)
async def gitlab_webhook_endpoint(
    request: Request,
    settings: Settings = Depends(get_settings),
    session_factory: Callable = Depends(get_session_factory),
) -> dict[str, str | None]:
    """Authenticated by the GitLab secret token, independent of the admin API auth."""
    if not gitlab_webhook.verify_token(request.headers.get("x-gitlab-token"),
                                       settings.gitlab_webhook_secret.get_secret_value()):
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "invalid webhook token")
    body = await request.body()
    try:
        payload = json.loads(body)
        assert isinstance(payload, dict)
    except (ValueError, AssertionError):
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "invalid JSON body")
    headers = {k.lower(): v for k, v in request.headers.items()}
    event = gitlab_webhook.normalize(headers, payload, body, settings.gitlab_base_url)
    result = await ingest_event(session_factory, event, credential_ref="env:GITLAB_TOKEN")
    log.info("webhook_handled", kind=event.kind.value, outcome=result.outcome)
    return {"outcome": result.outcome, "job_id": result.job_id}


@router.post("/webhooks/github", status_code=status.HTTP_202_ACCEPTED)
async def github_webhook_endpoint(
    request: Request,
    settings: Settings = Depends(get_settings),
    session_factory: Callable = Depends(get_session_factory),
) -> dict[str, str | None]:
    """Authenticated by the HMAC signature over the raw body; nothing is parsed or stored before it verifies."""
    body = await request.body()
    if not github_webhook.verify_signature(request.headers.get("x-hub-signature-256"), body,
                                           settings.github_webhook_secret.get_secret_value()):
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "invalid webhook signature")
    headers = {k.lower(): v for k, v in request.headers.items()}
    if not headers.get("x-github-delivery"):
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "missing X-GitHub-Delivery")
    try:
        payload = json.loads(body)
        assert isinstance(payload, dict)
    except (ValueError, AssertionError):
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "invalid JSON body")
    event = github_webhook.normalize(headers, payload, settings.github_api_url)
    result = await ingest_event(session_factory, event, credential_ref="env:GITHUB_TOKEN")
    log.info("webhook_handled", provider="github", kind=event.kind.value, outcome=result.outcome)
    return {"outcome": result.outcome, "job_id": result.job_id}
