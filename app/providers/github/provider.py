from typing import Any

from app.domain.enums import ChangeRequestState, ProviderType
from app.domain.interfaces import ProviderCapabilities
from app.domain.models import ChangedFile, ChangeRequest, Repository
from app.providers.github.client import GitHubClient


class GitHubProvider:
    """SourceControlProvider backed by GitHub. GitHub terms (pull request, number, head.sha)
    stop here: callers see only normalized domain objects. `repo_id` is "owner/repo"."""

    capabilities = ProviderCapabilities(inline_comments=True, summary_comments=True, file_search=True,
                                        batched_review=True)

    def __init__(self, client: GitHubClient):
        self._c = client
        self._slugs: dict[str, str] = {}

    async def resolve(self, repo_id: str) -> str:
        """`repo_id` is GitHub's immutable numeric repository id (legacy rows may hold "owner/repo").
        REST paths need the current "owner/repo", which changes on rename, so look it up by id."""
        if not repo_id.isdigit():
            return repo_id
        if repo_id not in self._slugs:
            self._slugs[repo_id] = (await self._c.get_json(f"/repositories/{repo_id}"))["full_name"]
        return self._slugs[repo_id]

    async def get_repository(self, repo_id: str) -> Repository:
        r = await self._c.get_json(f"/repos/{await self.resolve(repo_id)}")
        return Repository(provider=ProviderType.GITHUB, external_id=str(r["id"]), name=r["full_name"],
                          default_branch=r.get("default_branch") or "main")

    async def get_change_request(self, repo_id: str, request_id: str) -> ChangeRequest:
        pr = await self._c.get_json(f"/repos/{await self.resolve(repo_id)}/pulls/{request_id}")
        if pr.get("merged"):
            state = ChangeRequestState.MERGED
        elif pr.get("state") == "closed":
            state = ChangeRequestState.CLOSED
        else:
            state = ChangeRequestState.OPEN
        return ChangeRequest(
            external_id=str(pr["number"]),
            title=pr.get("title", ""),
            description=pr.get("body") or "",
            source_branch=(pr.get("head") or {}).get("ref", ""),
            target_branch=(pr.get("base") or {}).get("ref", ""),
            head_sha=(pr.get("head") or {}).get("sha", ""),
            base_sha=(pr.get("base") or {}).get("sha"),
            state=state,
            web_url=pr.get("html_url", ""),
        )

    async def get_changed_files(self, repo_id: str, request_id: str) -> list[ChangedFile]:
        return [changed_file(r) for r in await self.list_pull_files(repo_id, request_id)]

    async def list_pull_files(self, repo_id: str, request_id: str) -> list[dict[str, Any]]:
        # GitHub caps this listing at 3000 files (30 pages of 100).
        return await self._c.get_paginated(f"/repos/{await self.resolve(repo_id)}/pulls/{request_id}/files", max_pages=30)

    async def list_review_comments(self, repo_id: str, request_id: str) -> list[dict[str, Any]]:
        return await self._c.get_paginated(f"/repos/{await self.resolve(repo_id)}/pulls/{request_id}/comments",
                                           max_pages=20)

    async def list_reviews(self, repo_id: str, request_id: str) -> list[dict[str, Any]]:
        return await self._c.get_paginated(f"/repos/{await self.resolve(repo_id)}/pulls/{request_id}/reviews",
                                           max_pages=20)

    async def list_review_comments_of(self, repo_id: str, request_id: str, review_id: str) -> list[dict[str, Any]]:
        return await self._c.get_paginated(
            f"/repos/{await self.resolve(repo_id)}/pulls/{request_id}/reviews/{review_id}/comments", max_pages=20)

    async def read_file(self, repo_id: str, path: str, sha: str) -> str | None:
        return await self._c.get_raw_file(await self.resolve(repo_id), path, sha)

    async def list_files(self, repo_id: str, sha: str) -> list[str]:
        tree = await self._c.get_json(f"/repos/{await self.resolve(repo_id)}/git/trees/{sha}", recursive="1")
        return [e["path"] for e in tree.get("tree", []) if e.get("type") == "blob"]


def changed_file(r: dict[str, Any]) -> ChangedFile:
    status = r.get("status", "modified")
    patch = r.get("patch") or ""
    renamed = status == "renamed"
    deleted = status == "removed"
    # No patch on a modified/renamed file means GitHub omitted it (too large) or the file is binary.
    omitted = not patch and not deleted and (status in ("modified", "changed") or
                                             (status in ("added", "renamed") and r.get("changes", 0) > 0))
    return ChangedFile(
        old_path=r.get("previous_filename") or r["filename"],
        new_path=r["filename"],
        diff=patch,
        is_new=status == "added",
        is_deleted=deleted,
        is_renamed=renamed,
        diff_truncated=omitted,
    )
