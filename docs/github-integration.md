# Testing Sentinel against a real GitHub repository

Sentinel reviews a pull request when GitHub sends a signed `pull_request` webhook, then posts **one
pull request review**: inline comments on changed lines plus an overall summary as the review body.

## 1. Fine-grained personal access token
GitHub → Settings → Developer settings → Personal access tokens → **Fine-grained tokens** → Generate.
- Resource owner: the account/org that owns the test repo. Repository access: **Only select repositories** → your test repo.
- Repository permissions (nothing else):
  - **Contents:** Read-only
  - **Pull requests:** Read and write
  - **Metadata:** Read-only (added automatically)
- Put it in `.env` as `GITHUB_TOKEN=github_pat_...`. Never commit it. For GitHub Enterprise Server set `GITHUB_API_URL=https://<host>/api/v3`.

## 2. Webhook secret
```bash
openssl rand -hex 32
```
Put the value in `.env` as `GITHUB_WEBHOOK_SECRET=...`. Empty secret ⇒ every GitHub webhook is rejected (401).

Also set `OPENAI_API_KEY`, `ADMIN_API_TOKEN`, `SECRET_KEY` (see `.env.example`), then:
```bash
docker compose up -d --build
curl localhost:8000/health
```

## 3. HTTPS tunnel to the local API
GitHub must reach `localhost:8000` over HTTPS. Any tunnel works:
```bash
ngrok http 8000            # or: cloudflared tunnel --url http://localhost:8000
```
Note the `https://<random>.ngrok-free.app` URL.

## 4. Configure the webhook
Repo → Settings → Webhooks → Add webhook:
- **Payload URL:** `https://<tunnel-host>/api/v1/webhooks/github`
- **Content type:** `application/json`
- **Secret:** the `GITHUB_WEBHOOK_SECRET` value
- **Events:** "Let me select individual events" → tick **Pull requests** only (untick Pushes).
- Active ✔. After saving, GitHub sends a `ping`; under *Recent Deliveries* it should show `202`.

Handled actions: `opened`, `reopened`, `synchronize` (new commits), `ready_for_review` → review;
`closed` → cancels pending reviews. Drafts, edits, labels etc. are acknowledged and ignored.
Redelivering a delivery from GitHub's UI never creates a second review (idempotent on `X-GitHub-Delivery`).

## 5. Create a test pull request
```bash
git checkout -b sentinel-test
# add a deliberate bug, e.g. in Python:
#   user = repo.find_user(user_id)          # may return None
#   name = user.profile.display_name        # no None check
git commit -am "Add profile lookup" && git push -u origin sentinel-test
gh pr create --fill       # or open the PR in the web UI
```

## 6. Verify
1. `docker compose logs -f worker` → `job_claimed` … `job_done status=completed`.
2. On the PR → **Files changed**: inline Sentinel comments on the right lines; **Conversation**: a
   "Sentinel review · `<sha>`" review with the summary (findings that could not be anchored are listed there).
3. Admin API:
   ```bash
   curl -H "Authorization: Bearer $ADMIN_API_TOKEN" localhost:8000/api/v1/repositories
   curl -H "Authorization: Bearer $ADMIN_API_TOKEN" localhost:8000/api/v1/repositories/<id>/change-requests/<pr-number>/reviews
   curl -H "Authorization: Bearer $ADMIN_API_TOKEN" localhost:8000/api/v1/reviews/<review-id>/findings
   ```
4. Push another commit to the PR ⇒ new review for the new head SHA; an in-flight review for the old
   SHA is `superseded` and posts nothing. Already-posted findings are not re-posted (each comment embeds a
   hidden `sentinel:fp=` marker that is checked against existing PR comments).
5. Manual trigger without a webhook: `POST /api/v1/repositories/<id>/change-requests/<pr-number>/reviews`.

## Troubleshooting
| Symptom | Cause |
|---|---|
| Webhook delivery `401` | secret mismatch, or `GITHUB_WEBHOOK_SECRET` empty |
| Delivery `202` but no review | event ignored (check `outcome` in the response body), repository disabled, or worker not running |
| Job `failed`: `github 404` / `401` | token lacks access to the repo / wrong permissions / expired |
| Job retrying with `github 403/429` | rate limit; worker backs off and retries (max `JOB_MAX_ATTEMPTS`) |
| Comments only in the summary | the line is outside the diff, or GitHub omitted the file's patch (very large files) |

## Notes and limits
- Repositories are identified by GitHub's immutable numeric id; the `owner/repo` name is looked up by id and refreshed on every event, so renames keep history and config. Repositories registered by the earlier build under `owner/repo` are not migrated and would register again under the numeric id (disable the old row via `PATCH /repositories/{id}`).
- Files whose diff GitHub omits (very large/binary) are skipped and the review is marked partial.
- Retry safety: every review body carries a hidden `sentinel:review-fp=` marker (hash of repo id, PR number, head SHA). Before posting, and after any timeout/5xx on the POST, Sentinel lists the PR's reviews; if the marker exists the review counts as published. If that lookup fails, nothing is posted and the job is retried with backoff (after `JOB_MAX_ATTEMPTS` it ends `failed`, with the review possibly present on the PR). A genuinely new commit has a new fingerprint and gets a new review.
- Authentication goes through `GitHubAuth` (`app/providers/github/client.py`); a GitHub App implementation can replace the PAT without touching the review engine.
