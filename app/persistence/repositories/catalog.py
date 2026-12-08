import uuid

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.domain.events import NormalizedEvent
from app.persistence.models import ChangeRequestRow, ProviderInstallation, Repository


async def upsert_installation(s: AsyncSession, provider: str, scope: str, credential_ref: str) -> ProviderInstallation:
    stmt = (
        insert(ProviderInstallation)
        .values(id=uuid.uuid4(), provider=provider, scope=scope, credential_ref=credential_ref, enabled=True)
        .on_conflict_do_nothing(index_elements=["provider", "scope"])
    )
    await s.execute(stmt)
    return (await s.execute(
        select(ProviderInstallation).where(ProviderInstallation.provider == provider, ProviderInstallation.scope == scope)
    )).scalar_one()


async def upsert_repository(s: AsyncSession, installation: ProviderInstallation, ev: NormalizedEvent) -> Repository:
    stmt = (
        insert(Repository)
        .values(id=uuid.uuid4(), installation_id=installation.id, external_id=ev.repo_external_id,
                name=ev.repo_name, default_branch=ev.default_branch, enabled=True, review_config={})
        .on_conflict_do_nothing(index_elements=["installation_id", "external_id"])
    )
    await s.execute(stmt)
    repo = (await s.execute(
        select(Repository).where(Repository.installation_id == installation.id,
                                 Repository.external_id == ev.repo_external_id)
    )).scalar_one()
    if ev.repo_name and repo.name != ev.repo_name:
        repo.name = ev.repo_name
    return repo


async def upsert_change_request(s: AsyncSession, repo: Repository, ev: NormalizedEvent, state: str) -> ChangeRequestRow:
    stmt = (
        insert(ChangeRequestRow)
        .values(id=uuid.uuid4(), repository_id=repo.id, external_id=ev.request_external_id, title=ev.title,
                source_branch=ev.source_branch, target_branch=ev.target_branch,
                head_sha=ev.head_sha or "", state=state, web_url=ev.web_url)
        .on_conflict_do_nothing(index_elements=["repository_id", "external_id"])
    )
    await s.execute(stmt)
    cr = (await s.execute(
        select(ChangeRequestRow).where(ChangeRequestRow.repository_id == repo.id,
                                       ChangeRequestRow.external_id == ev.request_external_id)
        .with_for_update()
    )).scalar_one()
    cr.state = state
    if ev.head_sha:
        cr.head_sha = ev.head_sha
    for attr, val in (("title", ev.title), ("source_branch", ev.source_branch),
                      ("target_branch", ev.target_branch), ("web_url", ev.web_url)):
        if val:
            setattr(cr, attr, val)
    return cr
