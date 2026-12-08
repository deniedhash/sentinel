"""GitHub adapter tests. These use httpx.MockTransport: they verify request shapes/parsing against
GitHub's documented REST API and webhook format, NOT a live GitHub."""
import json

import httpx
import pytest

from app.core.errors import PermanentError, PublishUncertainError, TransientError
from app.domain.enums import ChangeRequestState, Category, Severity
from app.domain.events import EventKind
from app.domain.models import ReviewComment, ReviewFinding
from app.providers.github import webhook
from app.providers.github.client import GitHubClient, TokenAuth
from app.providers.github.provider import GitHubProvider
from app.providers.github.publisher import GitHubPublisher, review_fingerprint
from app.domain.interfaces import PublishError
from tests.fakes import cr

API = "https://gh.example"
REPO = "acme/widgets"
PATCH = "@@ -1,3 +1,4 @@\n a\n+b\n c\n d\n"  # new-side lines 1..4 visible; 2 is added


def client(handler) -> GitHubClient:
    return GitHubClient(API, TokenAuth("ghp_SECRET"), transport=httpx.MockTransport(handler))


def pr_payload(action="opened", **pr):
    return {
        "action": action, "number": 7,
        "repository": {"id": 4242, "full_name": REPO, "default_branch": "main"},
        "pull_request": {"number": 7, "title": "T", "html_url": "u", "draft": False,
                         "head": {"sha": "sha1", "ref": "feat"}, "base": {"ref": "main"}, **pr},
    }


def headers(event="pull_request", delivery="d-1"):
    return {"x-github-event": event, "x-github-delivery": delivery}


# --- webhook signature
def test_signature_valid_and_invalid():
    body = b'{"a":1}'
    good = webhook.sign(body, "s3cret")
    assert good.startswith("sha256=")
    assert webhook.verify_signature(good, body, "s3cret")
    assert not webhook.verify_signature(good, body + b" ", "s3cret")  # body tampered
    assert not webhook.verify_signature(webhook.sign(body, "other"), body, "s3cret")
    assert not webhook.verify_signature(None, body, "s3cret")
    assert not webhook.verify_signature("", body, "s3cret")
    assert not webhook.verify_signature("sha256=zz", body, "s3cret")
    assert not webhook.verify_signature(webhook.sign(body, ""), body, "")  # unconfigured secret never authenticates


# --- normalization
@pytest.mark.parametrize("action", ["opened", "reopened", "synchronize", "ready_for_review"])
def test_review_actions(action):
    ev = webhook.normalize(headers(), pr_payload(action), API + "/")
    assert ev.kind == EventKind.REVIEW_REQUESTED
    assert (ev.repo_external_id, ev.repo_name, ev.request_external_id, ev.head_sha) == ("4242", REPO, "7", "sha1")
    assert ev.scope == API and ev.event_key == "delivery:d-1"


def test_closed_draft_and_irrelevant_events():
    assert webhook.normalize(headers(), pr_payload("closed"), API).kind == EventKind.CLOSED
    assert webhook.normalize(headers(), pr_payload("closed", merged=True), API).kind == EventKind.CLOSED
    assert webhook.normalize(headers(), pr_payload("opened", draft=True), API).kind == EventKind.IGNORED
    for action in ("edited", "labeled", "converted_to_draft", "assigned"):
        assert webhook.normalize(headers(), pr_payload(action), API).kind == EventKind.IGNORED
    assert webhook.normalize(headers("ping"), {"zen": "x"}, API).kind == EventKind.IGNORED
    assert webhook.normalize(headers("push"), {}, API).kind == EventKind.IGNORED
    assert webhook.normalize(headers(), {"action": "opened"}, API).kind == EventKind.IGNORED
    no_id = pr_payload()
    del no_id["repository"]["id"]
    assert webhook.normalize(headers(), no_id, API).kind == EventKind.IGNORED  # no stable identity


# --- provider
async def test_get_change_request_maps_state_and_shas():
    def h(req):
        assert req.url.path == f"/repos/{REPO}/pulls/7"
        assert req.headers["authorization"] == "Bearer ghp_SECRET"
        return httpx.Response(200, json={"number": 7, "title": "T", "body": None, "state": "open", "merged": False,
                                         "html_url": "u", "head": {"sha": "h1", "ref": "f"}, "base": {"sha": "b1", "ref": "main"}})
    got = await GitHubProvider(client(h)).get_change_request(REPO, "7")
    assert (got.head_sha, got.base_sha, got.state, got.target_branch) == ("h1", "b1", ChangeRequestState.OPEN, "main")

    merged = lambda req: httpx.Response(200, json={"number": 7, "state": "closed", "merged": True,
                                                   "head": {"sha": "h"}, "base": {"sha": "b"}})
    assert (await GitHubProvider(client(merged)).get_change_request(REPO, "7")).state == ChangeRequestState.MERGED


async def test_changed_files_paginated_with_rename_new_and_omitted_patch():
    def h(req):
        if "page=2" in str(req.url):
            return httpx.Response(200, json=[{"filename": "big.py", "status": "modified", "changes": 9000}])
        return httpx.Response(200, headers={"link": f'<{API}/repos/{REPO}/pulls/7/files?per_page=100&page=2>; rel="next"'}, json=[
            {"filename": "a.py", "status": "added", "patch": PATCH, "changes": 1},
            {"filename": "new/b.py", "previous_filename": "old/b.py", "status": "renamed", "patch": PATCH, "changes": 1},
            {"filename": "gone.py", "status": "removed", "patch": "@@ -1 +0,0 @@\n-x\n", "changes": 1},
            {"filename": "img.png", "status": "added", "changes": 0},
        ])
    files = {f.path: f for f in await GitHubProvider(client(h)).get_changed_files(REPO, "7")}
    assert files["a.py"].is_new and files["a.py"].diff == PATCH
    assert files["new/b.py"].is_renamed and files["new/b.py"].old_path == "old/b.py"
    assert files["gone.py"].is_deleted and not files["gone.py"].diff_truncated
    assert files["big.py"].diff_truncated and not files["img.png"].diff_truncated
    assert len(files) == 5


async def test_read_file_at_exact_sha():
    seen = {}

    def h(req):
        seen["ref"], seen["accept"], seen["path"] = req.url.params["ref"], req.headers["accept"], req.url.raw_path.decode().split("?")[0]
        return httpx.Response(200, content=b"print(1)\n") if "missing" not in req.url.path else httpx.Response(404)
    p = GitHubProvider(client(h))
    assert await p.read_file(REPO, "src/a b.py", "deadbeef") == "print(1)\n"
    assert seen == {"ref": "deadbeef", "accept": "application/vnd.github.raw+json", "path": f"/repos/{REPO}/contents/src/a%20b.py"}
    assert await p.read_file(REPO, "missing.py", "deadbeef") is None


async def test_list_files_returns_blobs_only():
    h = lambda req: httpx.Response(200, json={"tree": [{"path": "a.py", "type": "blob"}, {"path": "d", "type": "tree"}]})
    assert await GitHubProvider(client(h)).list_files(REPO, "sha") == ["a.py"]


# --- error handling
@pytest.mark.parametrize("resp,exc", [
    (httpx.Response(429), TransientError),
    (httpx.Response(503), TransientError),
    (httpx.Response(403, headers={"x-ratelimit-remaining": "0"}), TransientError),
    (httpx.Response(403, headers={"retry-after": "30"}), TransientError),
    (httpx.Response(401, json={"message": "Bad credentials"}), PermanentError),
    (httpx.Response(403, json={"message": "forbidden"}), PermanentError),
    (httpx.Response(404), PermanentError),
])
async def test_api_errors_map_to_transient_or_permanent(resp, exc):
    with pytest.raises(exc) as ei:
        await GitHubProvider(client(lambda req: resp)).get_change_request(REPO, "7")
    assert "ghp_SECRET" not in str(ei.value)


async def test_transport_error_is_transient():
    def h(req):
        raise httpx.ConnectError("boom", request=req)
    with pytest.raises(TransientError):
        await GitHubProvider(client(h)).get_change_request(REPO, "7")


# --- publisher
def comment(path="a.py", line=2, fp="abc123"):
    f = ReviewFinding(file_path=path, new_line=line, severity=Severity.HIGH, category=Category.CORRECTNESS,
                      title="t", description="d", confidence=0.9, fingerprint=fp)
    return ReviewComment(finding=f, body="BODY", file_path=path, new_line=line)


class Gh:
    """Routes GitHub calls for the publisher. Records review submissions and, like GitHub, lists
    accepted reviews afterwards. `accept_then_timeout` = GitHub applies the POST but the client never
    gets the response; `list_status` makes review lookups fail."""

    def __init__(self, existing=(), review_status=200, files=None, existing_reviews=(), accept_then_timeout=False,
                 list_status=200, lookup_fails_after_post=False):
        self.reviews, self.existing, self.review_status = [], list(existing), review_status
        self.files = files if files is not None else [{"filename": "a.py", "status": "modified", "patch": PATCH}]
        self.stored_reviews = list(existing_reviews)
        self.accept_then_timeout, self.list_status = accept_then_timeout, list_status
        self.lookup_fails_after_post = lookup_fails_after_post
        self.posts = 0

    def __call__(self, req):
        path = req.url.path
        if path.endswith("/pulls/7/comments"):
            return httpx.Response(200, json=self.existing)
        if path.endswith("/pulls/7/files"):
            return httpx.Response(200, json=self.files)
        if "/pulls/7/reviews/" in path and path.endswith("/comments"):
            return httpx.Response(200, json=self.existing_review_comments)
        if path.endswith("/pulls/7/reviews") and req.method == "GET":
            if self.list_status != 200 or (self.lookup_fails_after_post and self.posts):
                return httpx.Response(self.list_status if self.list_status != 200 else 503)
            return httpx.Response(200, json=self.stored_reviews)
        if path.endswith("/pulls/7/reviews") and req.method == "POST":
            self.posts += 1
            body = json.loads(req.content)
            self.reviews.append(body)
            status = self.review_status if body["comments"] else 200
            if status == 200:
                self.stored_reviews.append({"id": 99, "body": body["body"]})
                if self.accept_then_timeout:
                    raise httpx.ReadTimeout("response lost", request=req)
            return httpx.Response(status, json={"id": 99})
        return httpx.Response(404)

    existing_review_comments: list = []


def publisher(gh: Gh) -> GitHubPublisher:
    c = client(gh)
    return GitHubPublisher(c, GitHubProvider(c))


async def run(pub, comments):
    summaries = []

    def build(placed, unplaced):
        summaries.append((placed, [c.file_path for c in unplaced]))
        return "SUMMARY"
    res = await pub.publish_review(REPO, cr("sha1").model_copy(update={"external_id": "7"}), comments, build)
    return res, summaries


async def test_review_submitted_once_with_commit_line_side_and_marker():
    gh = Gh()
    res, summaries = await run(publisher(gh), [comment(line=2), comment(line=4, fp="def456")])
    assert len(gh.reviews) == 1
    r = gh.reviews[0]
    assert (r["commit_id"], r["event"]) == ("sha1", "COMMENT")
    assert r["body"].startswith("SUMMARY") and "<!-- sentinel:review-fp=" in r["body"]
    assert [(c["path"], c["line"], c["side"]) for c in r["comments"]] == [("a.py", 2, "RIGHT"), ("a.py", 4, "RIGHT")]
    assert "<!-- sentinel:fp=abc123 -->" in r["comments"][0]["body"]
    assert len(res.placed) == 2 and res.unplaced == [] and res.summary_external_id == "99"
    assert summaries == [(2, [])]


async def test_invalid_positions_go_to_summary_not_inline():
    gh = Gh()
    res, summaries = await run(publisher(gh), [comment(line=2), comment(line=50, fp="f1"),
                                               comment(path="nope.py", line=1, fp="f2")])
    assert [c["line"] for c in gh.reviews[0]["comments"]] == [2]
    assert sorted(c.file_path for c in res.unplaced) == ["a.py", "nope.py"]
    assert summaries == [(1, ["a.py", "nope.py"])]


async def test_file_without_patch_is_unplaceable():
    gh = Gh(files=[{"filename": "a.py", "status": "modified", "changes": 5000}])
    res, _ = await run(publisher(gh), [comment()])
    assert gh.reviews[0]["comments"] == [] and len(res.unplaced) == 1


async def test_duplicate_finding_already_on_pr_is_not_reposted():
    gh = Gh(existing=[{"body": "old text\n\n<!-- sentinel:fp=abc123 -->"}, {"body": "human comment"}])
    res, summaries = await run(publisher(gh), [comment(fp="abc123"), comment(line=4, fp="new1")])
    assert [c["line"] for c in gh.reviews[0]["comments"]] == [4]
    assert len(res.placed) == 1 and res.unplaced == []
    assert summaries == [(1, [])]


async def test_summary_only_review_when_no_comments():
    gh = Gh()
    res, _ = await run(publisher(gh), [])
    assert gh.reviews[0]["comments"] == [] and res.summary_external_id == "99"


async def test_github_422_falls_back_to_summary_only_review():
    gh = Gh(review_status=422)
    res, summaries = await run(publisher(gh), [comment()])
    assert len(gh.reviews) == 2 and gh.reviews[1]["comments"] == []
    assert res.placed == [] and len(res.unplaced) == 1
    assert summaries == [(1, []), (0, ["a.py"])]


async def test_review_failure_propagates():
    class Boom(Gh):
        def __call__(self, req):
            if req.url.path.endswith("/reviews") and req.method == "POST":
                return httpx.Response(404)
            return super().__call__(req)
    with pytest.raises(PublishError):
        await run(publisher(Boom()), [comment()])
    class Limited(Gh):
        def __call__(self, req):
            if req.url.path.endswith("/reviews") and req.method == "POST":
                return httpx.Response(429)
            return super().__call__(req)
    with pytest.raises(TransientError):
        await run(publisher(Limited()), [comment()])


# --- review-level idempotency
def fp_of(sha="sha1", pr="7", repo=REPO):
    return review_fingerprint(repo, cr(sha).model_copy(update={"external_id": pr}))


async def test_review_body_carries_deterministic_review_fingerprint():
    gh = Gh()
    await run(publisher(gh), [comment()])
    assert f"<!-- sentinel:review-fp={fp_of()} -->" in gh.reviews[0]["body"]
    assert gh.posts == 1


async def test_new_head_sha_gets_new_fingerprint_and_new_review():
    assert fp_of("sha1") != fp_of("sha2") and fp_of("sha1") == fp_of("sha1")
    assert fp_of(pr="7") != fp_of(pr="8") and fp_of(repo="1") != fp_of(repo="2")
    # a review for the old commit must not suppress a review of the new one
    gh = Gh(existing_reviews=[{"id": 55, "body": f"old\n<!-- sentinel:review-fp={fp_of('sha1')} -->"}])
    pub = publisher(gh)
    res = await pub.publish_review(REPO, cr("sha2").model_copy(update={"external_id": "7"}), [comment()], lambda p, u: "S")
    assert gh.posts == 1 and gh.reviews[0]["commit_id"] == "sha2" and len(res.placed) == 1


async def test_retry_after_successful_publication_posts_nothing():
    gh = Gh()
    pub = publisher(gh)
    first, _ = await run(pub, [comment()])
    again, summaries = await run(pub, [comment()])  # job retried after the first call really succeeded
    assert gh.posts == 1
    assert again.summary_external_id == "99" and again.unplaced == []
    assert summaries == []  # nothing rendered or posted on the retry


async def test_existing_review_fingerprint_is_detected_and_reports_only_posted_inline_comments():
    gh = Gh(existing_reviews=[{"id": 55, "body": f"S\n<!-- sentinel:review-fp={fp_of()} -->"}])
    gh.existing_review_comments = [{"body": "x\n<!-- sentinel:fp=abc123 -->"}]
    res, summaries = await run(publisher(gh), [comment(fp="abc123"), comment(line=4, fp="other")])
    assert gh.posts == 0 and summaries == []
    assert res.summary_external_id == "55"
    assert [c.finding.fingerprint for c, _ in res.placed] == ["abc123"]


async def test_github_accepts_review_but_client_times_out_is_treated_as_published():
    gh = Gh(accept_then_timeout=True)
    res, _ = await run(publisher(gh), [comment()])
    assert gh.posts == 1  # no second review
    assert res.summary_external_id == "99" and len(res.placed) == 1


async def test_timeout_then_job_retry_does_not_duplicate_even_if_verification_failed():
    gh = Gh(accept_then_timeout=True, lookup_fails_after_post=True)
    pub = publisher(gh)
    with pytest.raises(PublishUncertainError):  # outcome unknown: not reported as success, job must retry
        await run(pub, [comment()])
    gh.lookup_fails_after_post = False  # next attempt: lookup works and finds the accepted review
    res, _ = await run(pub, [comment()])
    assert gh.posts == 1 and res.summary_external_id == "99"


async def test_timeout_when_review_really_not_applied_is_uncertain_and_retryable():
    class Drop(Gh):
        def __call__(self, req):
            if req.method == "POST":
                self.posts += 1
                raise httpx.ConnectTimeout("never arrived", request=req)
            return super().__call__(req)
    gh = Drop()
    with pytest.raises(PublishUncertainError) as ei:
        await run(publisher(gh), [comment()])
    assert isinstance(ei.value, TransientError)  # worker backs off and retries


@pytest.mark.parametrize("status", [429, 500, 503, 401, 404])
async def test_review_lookup_failure_never_posts(status):
    gh = Gh(list_status=status)
    with pytest.raises((TransientError, PermanentError)):
        await run(publisher(gh), [comment()])
    assert gh.posts == 0


async def test_lookup_transport_error_never_posts():
    class Down(Gh):
        def __call__(self, req):
            if req.method == "GET" and req.url.path.endswith("/reviews"):
                raise httpx.ReadTimeout("t", request=req)
            return super().__call__(req)
    gh = Down()
    with pytest.raises(TransientError):
        await run(publisher(gh), [comment()])
    assert gh.posts == 0


async def test_finding_level_markers_still_dedupe_when_review_is_new():
    gh = Gh(existing=[{"body": "x\n<!-- sentinel:fp=abc123 -->"}])
    res, _ = await run(publisher(gh), [comment(fp="abc123"), comment(line=4, fp="n")])
    assert [c["line"] for c in gh.reviews[0]["comments"]] == [4] and gh.posts == 1


# --- repository identity
async def test_numeric_repo_id_resolves_current_name_after_rename():
    seen = []

    def h(req):
        seen.append(req.url.path)
        if req.url.path == "/repositories/4242":
            return httpx.Response(200, json={"id": 4242, "full_name": "acme/renamed"})
        return httpx.Response(200, json={"number": 7, "state": "open", "head": {"sha": "h"}, "base": {"sha": "b"}})
    p = GitHubProvider(client(h))
    await p.get_change_request("4242", "7")
    await p.get_change_request("4242", "7")
    assert seen == ["/repositories/4242", "/repos/acme/renamed/pulls/7", "/repos/acme/renamed/pulls/7"]  # cached
    await p.get_change_request("acme/legacy", "7")  # legacy owner/repo ids still work
    assert seen[-1] == "/repos/acme/legacy/pulls/7"
