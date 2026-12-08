from app.domain.enums import ChangeRequestState
from app.domain.interfaces import ProviderCapabilities
from app.domain.models import ChangedFile, ChangeRequest, Repository
from app.domain.enums import ProviderType
from app.providers.gitlab.client import GitLabClient

STATE_MAP = {
    "opened": ChangeRequestState.OPEN,
    "locked": ChangeRequestState.OPEN,
    "closed": ChangeRequestState.CLOSED,
    "merged": ChangeRequestState.MERGED,
}


class GitLabProvider:
    """SourceControlProvider backed by GitLab. All GitLab terms (MR, iid, diff_refs)
    stop here: callers see only normalized domain objects."""

    capabilities = ProviderCapabilities(inline_comments=True, summary_comments=True, file_search=True)

    def __init__(self, client: GitLabClient):
        self._c = client

    async def get_repository(self, repo_id: str) -> Repository:
        p = await self._c.get_json(f"/projects/{repo_id}")
        return Repository(provider=ProviderType.GITLAB, external_id=str(p["id"]),
                          name=p.get("path_with_namespace", ""), default_branch=p.get("default_branch") or "main")

    async def get_change_request(self, repo_id: str, request_id: str) -> ChangeRequest:
        mr = await self._c.get_json(f"/projects/{repo_id}/merge_requests/{request_id}")
        refs = mr.get("diff_refs") or {}
        return ChangeRequest(
            external_id=str(mr["iid"]),
            title=mr.get("title", ""),
            description=mr.get("description") or "",
            source_branch=mr.get("source_branch", ""),
            target_branch=mr.get("target_branch", ""),
            head_sha=refs.get("head_sha") or mr.get("sha") or "",
            base_sha=refs.get("base_sha"),
            start_sha=refs.get("start_sha"),
            state=STATE_MAP.get(mr.get("state", "opened"), ChangeRequestState.OPEN),
            web_url=mr.get("web_url", ""),
        )

    async def get_changed_files(self, repo_id: str, request_id: str) -> list[ChangedFile]:
        rows = await self._c.get_paginated(f"/projects/{repo_id}/merge_requests/{request_id}/diffs")
        out = []
        for r in rows:
            diff = r.get("diff") or ""
            out.append(ChangedFile(
                old_path=r["old_path"], new_path=r["new_path"], diff=diff,
                is_new=bool(r.get("new_file")), is_deleted=bool(r.get("deleted_file")),
                is_renamed=bool(r.get("renamed_file")),
                is_binary=diff.startswith("Binary files"),
                diff_truncated=bool(r.get("too_large") or r.get("collapsed")) or (not diff and not r.get("deleted_file") and not r.get("new_file") and not r.get("renamed_file")),
            ))
        return out

    async def read_file(self, repo_id: str, path: str, sha: str) -> str | None:
        return await self._c.get_raw_file(repo_id, path, sha)

    async def list_files(self, repo_id: str, sha: str) -> list[str]:
        rows = await self._c.get_paginated(f"/projects/{repo_id}/repository/tree", max_pages=30,
                                           recursive="true", ref=sha)
        return [r["path"] for r in rows if r.get("type") == "blob"]
