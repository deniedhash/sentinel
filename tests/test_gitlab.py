"""GitLab adapter tests. These use httpx.MockTransport: they verify request
shapes/parsing against GitLab's documented API, NOT a live GitLab instance."""
import json
from urllib.parse import parse_qs

import httpx
import pytest

from app.core.errors import PermanentError, TransientError
from app.domain.enums import ChangeRequestState
from app.domain.events import EventKind
from app.domain.interfaces import PublishError
from app.domain.models import ReviewComment
from app.providers.gitlab import webhook
from app.providers.gitlab.client import GitLabClient
from app.providers.gitlab.provider import GitLabProvider
from app.providers.gitlab.publisher import GitLabPublisher
from tests.fakes import cr

BASE = "https://gl.example"


def client(handler) -> GitLabClient:
    return GitLabClient(BASE, "tok", transport=httpx.MockTransport(handler))


def mr_payload(action="open", **attrs):
    return {
        "object_kind": "merge_request",
        "project": {"id": 5, "path_with_namespace": "g/p", "default_branch": "main"},
        "object_attributes": {"iid": 7, "action": action, "title": "T", "source_branch": "f", "target_branch": "main",
                              "url": "u", "last_commit": {"id": "sha1"}, **attrs},
    }


def norm(payload, headers=None):
    body = json.dumps(payload).encode()
    return webhook.normalize({"x-gitlab-event": "Merge Request Hook", **(headers or {})}, payload, body, BASE)


# --- webhook validation
def test_webhook_token_validation():
    assert webhook.verify_token("s3cret", "s3cret")
    assert not webhook.verify_token("wrong", "s3cret")
    assert not webhook.verify_token(None, "s3cret")
    assert not webhook.verify_token("", "")  # unconfigured secret never authenticates


def test_webhook_normalization_kinds():
    assert norm(mr_payload("open")).kind == EventKind.REVIEW_REQUESTED
    assert norm(mr_payload("reopen")).kind == EventKind.REVIEW_REQUESTED
    assert norm(mr_payload("update", oldrev="old")).kind == EventKind.REVIEW_REQUESTED
    assert norm(mr_payload("update")).kind == EventKind.IGNORED  # title edit, no new commits
    assert norm(mr_payload("close")).kind == EventKind.CLOSED
    assert norm(mr_payload("merge")).kind == EventKind.CLOSED
    assert norm(mr_payload("open", draft=True)).kind == EventKind.IGNORED
    assert norm({"object_kind": "push"}).kind == EventKind.IGNORED


def test_webhook_event_key_prefers_idempotency_header_else_body_hash():
    a = norm(mr_payload(), {"idempotency-key": "abc"})
    assert a.event_key == "abc"
    b, c = norm(mr_payload()), norm(mr_payload())
    assert b.event_key == c.event_key and b.event_key.startswith("sha256:")
    ev = norm(mr_payload())
    assert (ev.repo_external_id, ev.request_external_id, ev.head_sha) == ("5", "7", "sha1")


# --- provider
async def test_get_change_request_maps_fields():
    def h(req):
        assert req.headers["PRIVATE-TOKEN"] == "tok" and req.url.path == "/api/v4/projects/5/merge_requests/7"
        return httpx.Response(200, json={"iid": 7, "title": "T", "state": "opened", "sha": "x", "web_url": "w",
                                         "source_branch": "f", "target_branch": "main",
                                         "diff_refs": {"base_sha": "b", "head_sha": "h", "start_sha": "s"}})
    got = await GitLabProvider(client(h)).get_change_request("5", "7")
    assert (got.head_sha, got.base_sha, got.start_sha, got.state) == ("h", "b", "s", ChangeRequestState.OPEN)


async def test_changed_files_paginate_and_flag_truncated():
    def h(req):
        page = req.url.params.get("page")
        if page == "1":
            return httpx.Response(200, json=[{"old_path": "a", "new_path": "a", "diff": "@@ -1 +1 @@\n-x\n+y\n"}],
                                  headers={"x-next-page": "2"})
        return httpx.Response(200, json=[{"old_path": "b", "new_path": "b", "diff": "", "too_large": True}])
    files = await GitLabProvider(client(h)).get_changed_files("5", "7")
    assert [f.path for f in files] == ["a", "b"] and files[1].diff_truncated and not files[0].diff_truncated


async def test_read_file_encodes_path_pins_sha_and_handles_404():
    seen = {}

    def h(req):
        seen["raw"] = req.url.raw_path.decode()
        seen["ref"] = req.url.params["ref"]
        return httpx.Response(404) if "missing" in seen["raw"] else httpx.Response(200, content=b"code")
    p = GitLabProvider(client(h))
    assert await p.read_file("5", "src/a b.py", "deadbeef") == "code"
    assert "src%2Fa%20b.py" in seen["raw"] and seen["ref"] == "deadbeef"
    assert await p.read_file("5", "missing.py", "deadbeef") is None


async def test_error_mapping_transient_vs_permanent():
    p = lambda code: GitLabProvider(client(lambda r: httpx.Response(code)))
    with pytest.raises(TransientError):
        await p(503).get_change_request("5", "7")
    with pytest.raises(TransientError):
        await p(429).get_change_request("5", "7")
    with pytest.raises(PermanentError):
        await p(401).get_change_request("5", "7")

    def boom(req):
        raise httpx.ConnectTimeout("x")
    with pytest.raises(TransientError):
        await GitLabProvider(client(boom)).get_change_request("5", "7")


async def test_list_files_only_blobs():
    def h(req):
        return httpx.Response(200, json=[{"path": "a.py", "type": "blob"}, {"path": "d", "type": "tree"}])
    assert await GitLabProvider(client(h)).list_files("5", "sha") == ["a.py"]


# --- publisher
def cr_refs():
    return cr("h").model_copy(update={"base_sha": "b", "start_sha": "s", "external_id": "7"})


async def test_publish_inline_sends_position():
    got = {}

    def h(req):
        got["path"], got["form"] = req.url.path, parse_qs(req.content.decode())
        return httpx.Response(201, json={"id": "disc1"})
    res = await GitLabPublisher(client(h)).publish_inline(
        "5", cr_refs(), ReviewComment(body="b", file_path="a.py", new_line=11, old_line=None))
    assert res.external_id == "disc1" and res.inline
    f = got["form"]
    assert got["path"].endswith("/merge_requests/7/discussions")
    assert f["position[new_line]"] == ["11"] and f["position[head_sha]"] == ["h"] and "position[old_line]" not in f


async def test_publish_inline_invalid_position_flagged():
    pub = GitLabPublisher(client(lambda r: httpx.Response(400, json={"message": "line_code"})))
    with pytest.raises(PublishError) as e:
        await pub.publish_inline("5", cr_refs(), ReviewComment(body="b", file_path="a.py", new_line=99))
    assert e.value.invalid_position


async def test_publish_summary_note():
    pub = GitLabPublisher(client(lambda r: httpx.Response(201, json={"id": 42})))
    assert (await pub.publish_summary("5", cr_refs(), "hello")).external_id == "42"
