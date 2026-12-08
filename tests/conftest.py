import os

TEST_DB = os.environ.get("TEST_DATABASE_URL", "postgresql+asyncpg://sentinel:sentinel@localhost:5433/sentinel_test")
os.environ["DATABASE_URL"] = TEST_DB
os.environ.setdefault("ADMIN_API_TOKEN", "admin-test-token")
os.environ["GITLAB_WEBHOOK_SECRET"] = "hook-secret"
os.environ["GITLAB_TOKEN"] = "glpat-test"
os.environ["GITHUB_WEBHOOK_SECRET"] = "gh-hook-secret"
os.environ["GITHUB_TOKEN"] = "github_pat_test"

import pytest  # noqa: E402
from sqlalchemy import text  # noqa: E402

from app.persistence.db import get_engine, session_scope  # noqa: E402
from app.persistence.models import Base  # noqa: E402


@pytest.fixture(scope="session")
async def engine():
    eng = get_engine()
    async with eng.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)
        await conn.run_sync(Base.metadata.create_all)
    yield eng
    await eng.dispose()


@pytest.fixture
async def db(engine):
    """Clean tables before each test; yields the session factory used by the app."""
    async with engine.begin() as conn:
        names = ", ".join(t.name for t in Base.metadata.sorted_tables)
        await conn.execute(text(f"TRUNCATE {names} CASCADE"))
    return session_scope
