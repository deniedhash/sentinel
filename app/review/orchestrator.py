"""End-to-end processing of one claimed review job.

No DB transaction is held across provider or AI calls: every DB interaction is a short
`session_factory()` block."""
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from app.agent.investigator import ChatClient, Investigator
from app.agent.schemas import AgentLimits
from app.agent.tools import AgentTools
from app.core.config import Settings
from app.core.errors import PermanentError, PublishUncertainError, StaleReviewError, TransientError
from app.core.logging import get_logger
from app.domain.enums import (
    Category, ChangeRequestState, CommentType, JobStatus, PublishStatus, Severity,
)
from app.domain.interfaces import PublishError
from app.domain.models import ChangeRequest, ReviewFinding
from app.persistence.repositories import findings as findings_repo
from app.persistence.repositories import jobs as jobs_repo
from app.providers.factory import ProviderBundle
from app.publishing.service import format_summary, publish_batched, publish_inline_findings
from app.review.context_builder import build_context
from app.review.deduplication import deduplicate
from app.review.finding_validator import validate_findings

log = get_logger("orchestrator")


@dataclass
class Deps:
    settings: Settings
    session_factory: Callable[[], Any]
    bundle_factory: Callable[[jobs_repo.JobSnapshot], ProviderBundle]
    chat_factory: Callable[[], ChatClient]


async def assert_fresh(bundle: ProviderBundle, job: jobs_repo.JobSnapshot, deps: Deps) -> ChangeRequest:
    """Head SHA unchanged, change request open, and this job not superseded/cancelled."""
    live = await bundle.provider.get_change_request(job.repo_external_id, job.request_external_id)
    if live.state != ChangeRequestState.OPEN:
        raise StaleReviewError("closed")
    if live.head_sha != job.head_sha:
        raise StaleReviewError("superseded")
    async with deps.session_factory() as s:
        status = await jobs_repo.get_status(s, job.job_id)
    if status != JobStatus.PROCESSING.value:
        raise StaleReviewError(status or "missing")
    return live


async def process_job(job: jobs_repo.JobSnapshot, deps: Deps) -> JobStatus:
    """Run one claimed job to a terminal or requeued state. Never raises."""
    t0 = time.monotonic()
    bundle: ProviderBundle | None = None
    try:
        bundle = deps.bundle_factory(job)
        return await _run(job, deps, bundle, t0)
    except StaleReviewError as e:
        return await _finish_stale(job, deps, bundle, str(e))
    except TransientError as e:
        # PublishUncertainError text embeds the raw publisher exception; store only its type.
        err = f"review publish outcome uncertain ({type(e.__cause__ or e).__name__})" if isinstance(
            e, PublishUncertainError) else str(e)
        async with deps.session_factory() as s:
            st = await jobs_repo.schedule_retry(s, job.job_id, job.attempt, err, deps.settings.job_max_attempts,
                                                deps.settings.job_backoff_base_seconds)
        log.warning("job_transient_failure", job_id=str(job.job_id), attempt=job.attempt, next=st.value)
        return st
    except PermanentError as e:
        return await _fail(job, deps, str(e))
    except Exception as e:  # unknown errors are treated as transient but bounded by max attempts
        log.exception("job_unexpected_error", job_id=str(job.job_id), error_type=type(e).__name__)
        async with deps.session_factory() as s:
            # Raw exception text can echo provider payloads/credentials and is exposed by the admin API:
            # store only the type; the traceback stays in the (redacted) server log.
            return await jobs_repo.schedule_retry(s, job.job_id, job.attempt, f"unexpected error ({type(e).__name__})",
                                                  deps.settings.job_max_attempts, deps.settings.job_backoff_base_seconds)
    finally:
        if bundle is not None:
            await bundle.aclose()


async def _fail(job, deps: Deps, error: str) -> JobStatus:
    async with deps.session_factory() as s:
        await jobs_repo.finish_job(s, job.job_id, JobStatus.FAILED, error=error[:1000])
    return JobStatus.FAILED


async def _finish_stale(job, deps: Deps, bundle: ProviderBundle | None, reason: str) -> JobStatus:
    status = JobStatus.CANCELLED if reason == "closed" else JobStatus.SUPERSEDED
    async with deps.session_factory() as s:
        current = await jobs_repo.get_status(s, job.job_id)
        if current == JobStatus.PROCESSING.value:
            await jobs_repo.finish_job(s, job.job_id, status, error=f"stale: {reason}")
        elif current is not None:
            status = JobStatus(current)
    log.info("review_stale_not_published", job_id=str(job.job_id), reason=reason)
    return status


async def _run(job: jobs_repo.JobSnapshot, deps: Deps, bundle: ProviderBundle, t0: float) -> JobStatus:
    st = deps.settings
    cfg = job.repo_config
    threshold = float(cfg.get("confidence_threshold", st.confidence_threshold))
    max_comments = int(cfg.get("max_comments", st.max_comments_per_review))

    cr = await assert_fresh(bundle, job, deps)  # also covers closed / already-superseded
    files = await bundle.provider.get_changed_files(job.repo_external_id, job.request_external_id)

    ctx = await build_context(bundle.provider, job.repo_external_id, cr, files,
                              max_files=st.max_files_per_review, max_diff_chars=st.max_diff_chars)
    if not ctx.reviewed:
        return await _publish_and_finish(job, deps, bundle, cr, [], [], ctx, None, t0, 0)

    tools = AgentTools(bundle.provider, job.repo_external_id, job.head_sha, files, st.max_file_chars)
    limits = AgentLimits(max_steps=st.agent_max_steps, max_tool_calls=st.agent_max_tool_calls,
                         max_tokens=st.agent_max_tokens, max_seconds=st.agent_max_seconds)
    report, stats = await Investigator(deps.chat_factory(), tools, limits).run(ctx.text)

    raw = [ReviewFinding(file_path=f.file_path, new_line=f.new_line, old_line=f.old_line, severity=f.severity,
                         category=f.category, title=f.title, description=f.description,
                         suggestion=f.suggestion, confidence=f.confidence) for f in report.findings]
    validated = validate_findings(raw, files, threshold)
    async with deps.session_factory() as s:
        already = await findings_repo.published_fingerprints(s, job.change_request_id)
    unique = deduplicate(validated.valid, already)
    anchored_fp = {f.fingerprint for f in validated.anchored}
    anchored = [f for f in unique if f.fingerprint in anchored_fp]
    unanchored = [f for f in unique if f.fingerprint not in anchored_fp]
    return await _publish_and_finish(job, deps, bundle, cr, anchored, unanchored, ctx, stats, t0,
                                     len(validated.rejected))


async def _publish_and_finish(job, deps: Deps, bundle: ProviderBundle, cr: ChangeRequest,
                              anchored: list[ReviewFinding], unanchored: list[ReviewFinding], ctx, stats,
                              t0: float, rejected: int) -> JobStatus:
    st = deps.settings
    max_comments = int(job.repo_config.get("max_comments", st.max_comments_per_review))

    async with deps.session_factory() as s:
        ids = await findings_repo.replace_findings(s, job.job_id, anchored + unanchored)

    # Never publish stale findings: re-check immediately before posting anything.
    cr = await assert_fresh(bundle, job, deps)

    limit_note = ""
    partial, reason = ctx.partial, ctx.partial_reason
    if stats and stats.hit_limit:
        partial = True
        reason = (reason + "; " if reason else "") + f"investigation stopped early ({stats.stopped_reason})"
    if stats and stats.discarded_unparseable:
        partial = True
        reason = (reason + "; " if reason else "") + "agent produced no valid report"

    def render(inline_count: int, unplaced: list[ReviewFinding], suppressed: int) -> str:
        return format_summary(job.head_sha, inline_count, unplaced, partial=partial, partial_reason=reason,
                              skipped=ctx.skipped, limit_note=limit_note, suppressed=suppressed)

    batched = None
    if bundle.publisher.capabilities.batched_review:
        # Platform submits inline comments and summary as one review: nothing is recorded unless it succeeds.
        try:
            batched = await publish_batched(bundle.publisher, job.repo_external_id, cr, anchored, unanchored,
                                            max_comments, render)
        except PublishError as e:
            # Publisher text may echo remote payloads; job.error is exposed by the admin API, so keep it generic.
            log.warning("review_publish_failed", job_id=str(job.job_id), error_type=type(e).__name__, exc_info=True)
            raise TransientError(f"review publish failed ({type(e).__name__})") from e
        outcome, summary = batched.outcome, batched.summary
    else:
        outcome, suppressed = await publish_inline_findings(bundle.publisher, job.repo_external_id, cr, anchored,
                                                            unanchored, max_comments)
        summary = render(len(outcome.inline_ok), outcome.unplaced, suppressed)

    async with deps.session_factory() as s:
        for f, ext in outcome.inline_ok:
            await findings_repo.record_comment(s, job.job_id, ids[f.fingerprint], CommentType.INLINE.value,
                                               PublishStatus.PUBLISHED.value, ext)

    summary_status, summary_ext, summary_err = PublishStatus.PUBLISHED, None, None
    if batched is not None:
        summary_ext = batched.summary_external_id
    else:
        await assert_fresh(bundle, job, deps)  # summary too must target the same head
        try:
            pc = await bundle.publisher.publish_summary(job.repo_external_id, cr, summary)
            summary_ext = pc.external_id
        except Exception as e:
            summary_status, summary_err = PublishStatus.FAILED, f"summary publish failed ({type(e).__name__})"
            log.warning("summary_publish_failed", job_id=str(job.job_id), error_type=type(e).__name__, exc_info=True)
            if isinstance(e, TransientError) or not outcome.inline_ok:
                raise TransientError(summary_err) from e

    async with deps.session_factory() as s:
        await findings_repo.record_comment(s, job.job_id, None, CommentType.SUMMARY.value, summary_status.value,
                                           summary_ext, summary_err)
        if summary_status == PublishStatus.PUBLISHED:
            for f in outcome.unplaced:
                await findings_repo.record_comment(s, job.job_id, ids[f.fingerprint], CommentType.SUMMARY.value,
                                                   PublishStatus.PUBLISHED.value, summary_ext)
        meta = {
            "duration_seconds": round(time.monotonic() - t0, 2),
            "files_reviewed": len(ctx.reviewed), "files_skipped": len(ctx.skipped),
            "findings_rejected": rejected, "inline_published": len(outcome.inline_ok),
            "summary_listed": len(outcome.unplaced), "model": st.active_model,
            **({"agent": stats.model_dump()} if stats else {}),
        }
        final = JobStatus.PARTIAL if partial else JobStatus.COMPLETED
        await jobs_repo.finish_job(s, job.job_id, final, partial=partial, partial_reason=reason or None,
                                   summary=summary, metadata=meta)
    return final
