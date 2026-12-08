from collections.abc import AsyncIterator, Callable

from fastapi import Depends, Header, HTTPException, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings, get_settings
from app.core.security import constant_time_equals
from app.persistence.db import session_scope
from app.providers.factory import ProviderBundle, build_bundle


async def get_session() -> AsyncIterator[AsyncSession]:
    async with session_scope() as s:
        yield s


def get_session_factory() -> Callable:
    return session_scope


def get_bundle_builder(settings: Settings = Depends(get_settings)) -> Callable[..., ProviderBundle]:
    return lambda provider, scope, cred: build_bundle(provider, scope, cred, settings)


async def require_admin(authorization: str | None = Header(default=None),
                        settings: Settings = Depends(get_settings)) -> None:
    """Static bearer token. Fails closed when no token is configured."""
    expected = settings.admin_api_token.get_secret_value()
    if not expected:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "admin API disabled: ADMIN_API_TOKEN not set")
    scheme, _, token = (authorization or "").partition(" ")
    if scheme.lower() != "bearer" or not constant_time_equals(token, expected):
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "invalid credentials",
                            headers={"WWW-Authenticate": "Bearer"})
