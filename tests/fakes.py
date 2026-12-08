"""In-memory fakes for tests. NOT integrations: they stand in for GitLab/OpenAI."""
from typing import Any

from app.agent.investigator import ChatTurn, ToolCall
from app.domain.interfaces import BatchResult, ProviderCapabilities, PublishedComment, PublishError
from app.domain.models import ChangedFile, ChangeRequest, ReviewComment


class FakeProvider:
    capabilities = ProviderCapabilities()

    def __init__(self, files: dict[str, str], changed: list[ChangedFile], cr: ChangeRequest):
        self.files, self.changed, self.cr = files, changed, cr
        self.reads: list[str] = []

    async def get_change_request(self, repo_id, request_id):
        return self.cr

    async def get_changed_files(self, repo_id, request_id):
        return self.changed

    async def read_file(self, repo_id, path, sha):
        self.reads.append(path)
        return self.files.get(path)

    async def list_files(self, repo_id, sha):
        return list(self.files)


class FakePublisher:
    capabilities = ProviderCapabilities()

    def __init__(self, reject_inline: set[str] | None = None):
        self.inline: list[ReviewComment] = []
        self.summaries: list[str] = []
        self.reject_inline = reject_inline or set()

    async def publish_inline(self, repo_id, request, comment):
        if comment.file_path in self.reject_inline:
            raise PublishError("bad position", invalid_position=True)
        self.inline.append(comment)
        return PublishedComment(f"d{len(self.inline)}", True)

    async def publish_summary(self, repo_id, request, body):
        self.summaries.append(body)
        return PublishedComment(f"s{len(self.summaries)}", False)


class FakeBatchPublisher:
    """Stands in for a publisher that submits one review (capabilities.batched_review)."""
    capabilities = ProviderCapabilities(batched_review=True)

    def __init__(self, unplaceable: set[str] | None = None, fail: Exception | None = None):
        self.reviews: list[tuple[list[ReviewComment], str]] = []
        self.unplaceable, self.fail = unplaceable or set(), fail

    async def publish_review(self, repo_id, request, comments, build_summary):
        if self.fail:
            raise self.fail
        placed = [c for c in comments if c.file_path not in self.unplaceable]
        unplaced = [c for c in comments if c.file_path in self.unplaceable]
        body = build_summary(len(placed), unplaced)
        self.reviews.append((placed, body))
        return BatchResult(placed=[(c, f"r{i}") for i, c in enumerate(placed)], unplaced=unplaced,
                           summary_external_id="rev1")

    async def publish_inline(self, *a):
        raise AssertionError("batched publisher must not be used per comment")

    async def publish_summary(self, *a):
        raise AssertionError("batched publisher must not be used per comment")


class ScriptedChat:
    """Replays scripted ChatTurns; records what it was sent."""

    def __init__(self, turns: list[ChatTurn]):
        self.turns, self.calls = list(turns), []

    async def complete(self, messages, tools, json_output) -> ChatTurn:
        self.calls.append({"n": len(messages), "tools": tools, "json": json_output})
        return self.turns.pop(0) if self.turns else ChatTurn("{}", [], 1)


def tool_turn(name: str, args: str = "{}", tokens: int = 10, id: str = "c1") -> ChatTurn:
    return ChatTurn(None, [ToolCall(id, name, args)], tokens)


def final_turn(json_text: str, tokens: int = 10) -> ChatTurn:
    return ChatTurn(json_text, [], tokens)


def cr(sha: str = "abc123") -> ChangeRequest:
    return ChangeRequest(external_id="7", title="t", source_branch="feat", target_branch="main", head_sha=sha)
