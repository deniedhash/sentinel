import asyncio
import signal

from app.agent.google_client import GoogleChatClient
from app.agent.investigator import OpenAIChatClient
from app.core.config import get_settings
from app.core.errors import PermanentError
from app.core.logging import configure_logging, get_logger
from app.persistence.db import get_engine, session_scope
from app.persistence.repositories import jobs as jobs_repo
from app.providers.factory import build_bundle
from app.review.orchestrator import Deps, process_job

log = get_logger("worker")


def make_deps() -> Deps:
    s = get_settings()

    def chat():
        if s.ai_provider == "google":
            if not s.gemini_api_key.get_secret_value():
                raise PermanentError("GEMINI_API_KEY is not configured")
            return GoogleChatClient(
                s.gemini_api_key.get_secret_value(), s.active_model,
                timeout_seconds=s.gemini_timeout_seconds, max_output_tokens=s.gemini_max_output_tokens,
            )
        if not s.openai_api_key.get_secret_value():
            raise PermanentError("OPENAI_API_KEY is not configured")
        return OpenAIChatClient(s.openai_api_key.get_secret_value(), s.active_model)

    return Deps(
        settings=s,
        session_factory=session_scope,
        bundle_factory=lambda j: build_bundle(j.provider, j.scope, j.credential_encrypted, s),
        chat_factory=chat,
    )


async def run_once(deps: Deps) -> bool:
    """Claim and process a single job. Returns True if a job was handled."""
    async with deps.session_factory() as s:
        job = await jobs_repo.claim_next(s, deps.settings.job_lease_seconds, deps.settings.job_max_attempts)
    if job is None:
        return False
    log.info("job_claimed", job_id=str(job.job_id), attempt=job.attempt)
    status = await process_job(job, deps)
    log.info("job_done", job_id=str(job.job_id), status=status.value)
    return True


async def main() -> None:
    configure_logging(get_settings().log_level)
    deps = make_deps()
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, stop.set)
    log.info("worker_started")
    while not stop.is_set():
        try:
            handled = await run_once(deps)
        except Exception:
            log.exception("worker_loop_error")
            handled = False
        if not handled:
            try:
                await asyncio.wait_for(stop.wait(), timeout=deps.settings.worker_poll_seconds)
            except TimeoutError:
                pass
    await get_engine().dispose()


if __name__ == "__main__":
    asyncio.run(main())
