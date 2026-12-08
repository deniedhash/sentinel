"""Publish findings through a ReviewPublisher; fall back to the summary when an
inline comment cannot be placed."""
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field

from app.core.logging import get_logger
from app.domain.enums import SEVERITY_RANK
from app.domain.interfaces import BatchReviewPublisher, PublishError, ReviewPublisher
from app.domain.models import ChangeRequest, ReviewComment, ReviewFinding

log = get_logger("publishing")


def format_inline(f: ReviewFinding) -> str:
    body = f"**[{f.severity}] {f.title}** · _{f.category.lower()}_ · confidence {f.confidence:.0%}\n\n{f.description}"
    if f.suggestion:
        body += f"\n\n**Suggestion:** {f.suggestion}"
    return body


def format_summary(
    head_sha: str, inline_count: int, unplaced: list[ReviewFinding], *, partial: bool, partial_reason: str,
    skipped: list[tuple[str, str]], limit_note: str = "", suppressed: int = 0,
) -> str:
    lines = [f"## Sentinel review · `{head_sha[:8]}`", ""]
    total = inline_count + len(unplaced)
    if total == 0:
        lines.append("No issues found in the reviewed changes.")
    else:
        lines.append(f"{total} finding(s): {inline_count} posted inline, {len(unplaced)} listed below.")
    for f in sorted(unplaced, key=lambda f: -SEVERITY_RANK[f.severity]):
        loc = f"`{f.file_path}`" + (f":{f.new_line}" if f.new_line else "")
        lines += ["", f"- **[{f.severity}] {f.title}** ({f.category.lower()}) — {loc}", f"  {f.description}"]
        if f.suggestion:
            lines.append(f"  _Suggestion:_ {f.suggestion}")
    if suppressed:
        lines += ["", f"{suppressed} lower-priority finding(s) omitted to limit noise."]
    if partial:
        lines += ["", f"> ⚠️ **Partially reviewed:** {partial_reason}. Findings may be incomplete."]
    if limit_note:
        lines += ["", f"> ℹ️ {limit_note}"]
    unreviewed = [f"`{p}` ({r})" for p, r in skipped if r not in ("deleted", "formatting-only change", "lockfile", "non-code file", "binary")]
    if unreviewed:
        lines += ["", "Not reviewed: " + ", ".join(unreviewed[:20])]
    return "\n".join(lines)


@dataclass
class PublishOutcome:
    # (finding, external_id) per inline success
    inline_ok: list[tuple[ReviewFinding, str | None]] = field(default_factory=list)
    unplaced: list[ReviewFinding] = field(default_factory=list)
    errors: list[tuple[ReviewFinding, str]] = field(default_factory=list)


async def publish_inline_findings(
    publisher: ReviewPublisher, repo_id: str, cr: ChangeRequest, anchored: list[ReviewFinding],
    unanchored: list[ReviewFinding], max_comments: int,
) -> tuple[PublishOutcome, int]:
    """Post up to max_comments inline; everything else goes to the summary. Never raises on
    position problems. Returns (outcome, suppressed_count)."""
    out = PublishOutcome(unplaced=list(unanchored))
    ranked = sorted(anchored, key=lambda f: (-SEVERITY_RANK[f.severity], -f.confidence))
    suppressed = 0
    for f in ranked:
        if not publisher.capabilities.inline_comments or len(out.inline_ok) >= max_comments:
            out.unplaced.append(f)
            continue
        comment = ReviewComment(finding=f, body=format_inline(f), file_path=f.file_path,
                                new_line=f.new_line, old_line=f.old_line)
        try:
            pc = await publisher.publish_inline(repo_id, cr, comment)
            out.inline_ok.append((f, pc.external_id))
        except PublishError as e:
            log.warning("inline_publish_failed", invalid_position=e.invalid_position)
            out.unplaced.append(f)
            if not e.invalid_position:
                out.errors.append((f, str(e)))
    # anything beyond the inline cap but low value is still listed in the summary; trim the tail
    if len(out.unplaced) > max_comments:
        suppressed = len(out.unplaced) - max_comments
        out.unplaced = sorted(out.unplaced, key=lambda f: -SEVERITY_RANK[f.severity])[:max_comments]
    return out, suppressed


@dataclass
class BatchedOutcome:
    outcome: PublishOutcome
    suppressed: int
    summary: str
    summary_external_id: str | None


async def publish_batched(
    publisher: BatchReviewPublisher, repo_id: str, cr: ChangeRequest, anchored: list[ReviewFinding],
    unanchored: list[ReviewFinding], max_comments: int,
    make_summary: Callable[[int, list[ReviewFinding], int], str],
) -> BatchedOutcome:
    """Submit up to max_comments inline plus the summary as one review. `make_summary(inline_count,
    unplaced_findings, suppressed)` renders the body once the publisher knows what it could anchor.
    All-or-nothing: raises (publishing nothing recorded) if the review submission fails."""
    ranked = sorted(anchored, key=lambda f: (-SEVERITY_RANK[f.severity], -f.confidence))
    to_post, overflow = ranked[:max_comments], ranked[max_comments:]
    comments = [ReviewComment(finding=f, body=format_inline(f), file_path=f.file_path,
                              new_line=f.new_line, old_line=f.old_line) for f in to_post]
    listed: list[ReviewFinding] = []
    suppressed = 0
    summary = ""

    def build(placed: int, unplaced: list[ReviewComment]) -> str:
        nonlocal listed, suppressed, summary
        every = sorted(unanchored + overflow + [c.finding for c in unplaced if c.finding],
                       key=lambda f: -SEVERITY_RANK[f.severity])
        listed, suppressed = every[:max_comments], max(0, len(every) - max_comments)
        summary = make_summary(placed, listed, suppressed)
        return summary

    result = await publisher.publish_review(repo_id, cr, comments, build)
    if not summary:  # publisher found this review already published and posted nothing new
        summary = make_summary(len(result.placed), [], 0)
    out = PublishOutcome(inline_ok=[(c.finding, ext) for c, ext in result.placed if c.finding], unplaced=listed)
    return BatchedOutcome(out, suppressed, summary, result.summary_external_id)
