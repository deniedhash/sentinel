import hashlib
import re
from collections.abc import Callable

from app.core.errors import PermanentError, PublishUncertainError, TransientError
from app.core.logging import get_logger
from app.domain.interfaces import BatchResult, ProviderCapabilities, PublishedComment, PublishError
from app.domain.models import ChangeRequest, ReviewComment
from app.providers.github.client import GitHubClient
from app.providers.github.provider import GitHubProvider
from app.review.diff_parser import parse_diff

log = get_logger("github_publisher")

MARKER_RE = re.compile(r"<!-- sentinel:fp=([0-9a-f]+) -->")
REVIEW_MARKER_RE = re.compile(r"<!-- sentinel:review-fp=([0-9a-f]+) -->")


def review_fingerprint(repo_id: str, request: ChangeRequest) -> str:
    """One review per (repository, pull request, head commit). Deliberately independent of the findings:
    a retried job re-runs the investigation and may word things differently, but must still be recognized
    as the same publication."""
    raw = f"github-review|{repo_id}|{request.external_id}|{request.head_sha}"
    return hashlib.sha256(raw.encode()).hexdigest()[:32]


def with_marker(comment: ReviewComment) -> str:
    fp = comment.finding.fingerprint if comment.finding else ""
    return f"{comment.body}\n\n<!-- sentinel:fp={fp} -->" if fp else comment.body


class GitHubPublisher:
    """Publishes one pull request review: inline comments anchored on the reviewed commit plus the
    overall summary as the review body. Only comments that map onto a changed line of the diff are
    sent; the rest go to the summary."""

    capabilities = ProviderCapabilities(inline_comments=True, summary_comments=True, batched_review=True)

    def __init__(self, client: GitHubClient, provider: GitHubProvider):
        self._c = client
        self._p = provider

    async def publish_review(
        self, repo_id: str, request: ChangeRequest, comments: list[ReviewComment],
        build_summary: Callable[[int, list[ReviewComment]], str],
    ) -> BatchResult:
        pr = request.external_id
        fp = review_fingerprint(repo_id, request)
        # A failed lookup propagates (job retried later): never post when we can't tell whether we already did.
        prior = await self._find_review(repo_id, pr, fp)
        if prior is not None:
            log.info("github_review_already_published", review_id=prior)
            return await self._already_published(repo_id, pr, prior, comments)

        existing = {m.group(1) for c in await self._p.list_review_comments(repo_id, pr)
                    if (m := MARKER_RE.search(c.get("body") or ""))}
        fresh = [c for c in comments if not (c.finding and c.finding.fingerprint in existing)]

        lines_by_path: dict[str, set[int]] = {}
        if fresh:
            for f in await self._p.list_pull_files(repo_id, pr):
                if f.get("patch"):
                    lines_by_path[f["filename"]] = parse_diff(f["patch"]).commentable_new_lines
        placeable = [c for c in fresh if c.new_line in lines_by_path.get(c.file_path or "", ())]
        unplaced = [c for c in fresh if c not in placeable]

        try:
            ext = await self._submit(repo_id, request, fp, placeable, build_summary(len(placeable), unplaced))
            return BatchResult(placed=[(c, None) for c in placeable], unplaced=unplaced, summary_external_id=ext)
        except PublishError as e:
            if not e.invalid_position or not placeable:
                raise
        # GitHub rejected an anchor our diff check accepted: post everything through the summary instead.
        log.warning("github_review_position_rejected", comments=len(placeable))
        everything = unplaced + placeable
        ext = await self._submit(repo_id, request, fp, [], build_summary(0, everything))
        return BatchResult(placed=[], unplaced=everything, summary_external_id=ext)

    async def _find_review(self, repo_id: str, pr: str, fp: str) -> str | None:
        for r in await self._p.list_reviews(repo_id, pr):
            m = REVIEW_MARKER_RE.search(r.get("body") or "")
            if m and m.group(1) == fp:
                return str(r["id"])
        return None

    async def _already_published(self, repo_id: str, pr: str, review_id: str,
                                 comments: list[ReviewComment]) -> BatchResult:
        """Same review already on the PR: report it as published, post nothing. Only comments that
        really are in that review count as placed; this run's other findings are not claimed."""
        posted = {m.group(1) for c in await self._p.list_review_comments_of(repo_id, pr, review_id)
                  if (m := MARKER_RE.search(c.get("body") or ""))}
        placed = [(c, None) for c in comments if c.finding and c.finding.fingerprint in posted]
        return BatchResult(placed=placed, unplaced=[], summary_external_id=review_id)

    async def _submit(self, repo_id: str, request: ChangeRequest, fp: str, comments: list[ReviewComment],
                      body: str) -> str | None:
        payload = {
            "commit_id": request.head_sha,
            "event": "COMMENT",
            "body": f"{body}\n\n<!-- sentinel:review-fp={fp} -->",
            "comments": [{"path": c.file_path, "line": c.new_line, "side": "RIGHT", "body": with_marker(c)}
                         for c in comments],
        }
        slug = await self._p.resolve(repo_id)
        try:
            resp = await self._c.post_json(f"/repos/{slug}/pulls/{request.external_id}/reviews", payload)
        except TransientError as e:
            # Timeout / 5xx / reset: GitHub may have accepted the review. Don't assume it failed.
            try:
                found = await self._find_review(repo_id, request.external_id, fp)
            except (TransientError, PermanentError):
                found = None
            if found is not None:
                log.info("github_review_accepted_despite_error", review_id=found)
                return found
            raise PublishUncertainError(f"review publish outcome uncertain: {e}") from e
        if resp.status_code in (200, 201):
            return str(resp.json().get("id"))
        if resp.status_code == 422:
            raise PublishError("github rejected review", invalid_position=True)
        raise PublishError(f"github {resp.status_code}")

    # Per-comment publishing is not supported: GitHub reviews are submitted as one unit.
    async def publish_inline(self, repo_id, request, comment) -> PublishedComment:
        raise PublishError("github publishes inline comments through publish_review")

    async def publish_summary(self, repo_id: str, request: ChangeRequest, body: str) -> PublishedComment:
        ext = await self._submit(repo_id, request, review_fingerprint(repo_id, request), [], body)
        return PublishedComment(ext, False)
