from app.domain.interfaces import ProviderCapabilities, PublishedComment, PublishError
from app.domain.models import ChangeRequest, ReviewComment
from app.providers.gitlab.client import GitLabClient


class GitLabPublisher:
    capabilities = ProviderCapabilities(inline_comments=True, summary_comments=True)

    def __init__(self, client: GitLabClient):
        self._c = client

    async def publish_inline(self, repo_id: str, request: ChangeRequest, comment: ReviewComment) -> PublishedComment:
        if not (request.base_sha and request.start_sha):
            raise PublishError("missing diff refs", invalid_position=True)
        data = {
            "body": comment.body,
            "position[position_type]": "text",
            "position[base_sha]": request.base_sha,
            "position[start_sha]": request.start_sha,
            "position[head_sha]": request.head_sha,
            "position[old_path]": comment.file_path,
            "position[new_path]": comment.file_path,
        }
        if comment.new_line is not None:
            data["position[new_line]"] = str(comment.new_line)
        if comment.old_line is not None:
            data["position[old_line]"] = str(comment.old_line)
        resp = await self._c.post_json(f"/projects/{repo_id}/merge_requests/{request.external_id}/discussions", data)
        if resp.status_code in (200, 201):
            return PublishedComment(str(resp.json().get("id")), True)
        if resp.status_code == 400:
            raise PublishError("gitlab rejected position", invalid_position=True)
        raise PublishError(f"gitlab {resp.status_code}")

    async def publish_summary(self, repo_id: str, request: ChangeRequest, body: str) -> PublishedComment:
        resp = await self._c.post_json(f"/projects/{repo_id}/merge_requests/{request.external_id}/notes", {"body": body})
        if resp.status_code in (200, 201):
            return PublishedComment(str(resp.json().get("id")), False)
        raise PublishError(f"gitlab {resp.status_code}")
