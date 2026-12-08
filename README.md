# Sentinel

Autonomous, provider-agnostic AI code reviewer. GitLab is the first source-control integration;
the review engine only sees normalized domain objects (`Repository`, `ChangeRequest`,
`ChangedFile`, `ReviewFinding`, `ReviewComment`).

## Architecture

```
webhook ─► provider adapter (normalize) ─► ingestion ─► review_jobs (Postgres queue)
                                                              │ FOR UPDATE SKIP LOCKED
                                                              ▼
 worker ─► orchestrator ─► context builder ─► Investigator (one bounded agent, 7 read-only tools)
              │                                      │
              │                       validate ─► dedupe ─► re-check head SHA
              ▼                                                   ▼
        persistence (short transactions)             ReviewPublisher (inline + summary)
```

| Layer | Code |
|---|---|
| Provider (GitLab-specific) | `app/providers/gitlab/` — client, provider, publisher, webhook |
| Provider (GitHub-specific) | `app/providers/github/` — client, provider, publisher, webhook |
| Interfaces | `app/domain/interfaces/` — `SourceControlProvider`, `ReviewPublisher`, `ProviderCapabilities` |
| Review engine | `app/review/` — diff parser, language detection, context builder, validator, dedup, orchestrator |
| Agent | `app/agent/` — OpenAI tool-calling loop, tools, prompts, schemas |
| Publishing | `app/publishing/` — formatting, inline→summary fallback |
| Worker | `app/workers/runner.py` |

Adding GitHub/Bitbucket = new package under `app/providers/` + a branch in `app/providers/factory.py`.

### Reliability
- Webhook idempotency: unique `(provider, event_key)`; key = `Idempotency-Key` header or body hash.
- Job idempotency: unique `idempotency_key = provider:repo:request:head_sha`.
- New commit ⇒ older queued/processing jobs become `superseded`; closed/merged ⇒ `cancelled`.
- Head SHA (and open state, and job status) is re-verified against the provider immediately
  before posting inline comments and before the summary. Stale reviews publish nothing.
- Max 3 attempts, exponential backoff (`30s, 60s`), transient vs. permanent errors, lease-based
  recovery of jobs whose worker died.
- No DB transaction is open during provider or OpenAI calls.
- Already-published findings (by fingerprint) are not re-posted on later commits.

### Agent safety
Seven read-only tools (`get_changed_files`, `read_file_at_commit`, `inspect_diff`, `search_symbols`,
`find_references`, `get_related_tests`, `read_configuration`); no shell, no write, no network except
provider read calls pinned to the head SHA; path traversal rejected; tool output is fenced as untrusted
and the system prompt forbids following instructions found in repository content.
Limits: steps, tool calls, tokens, wall-clock (`AGENT_MAX_*`). Hitting a limit forces a final report and
the review is marked **partial** and says so in the summary.

## Run

```bash
cp .env.example .env     # fill in secrets (see below)
docker compose up -d --build
curl localhost:8000/health
```
Compose starts `db` (host port 5433), `migrate` (alembic), `api` (:8000), `worker`.

### Configuration
| Variable | Purpose |
|---|---|
| `GITLAB_BASE_URL`, `GITLAB_TOKEN` | GitLab API (token needs `api` scope on the projects) |
| `GITLAB_WEBHOOK_SECRET` | must equal the webhook's "Secret token"; empty ⇒ all webhooks rejected |
| `GITHUB_API_URL`, `GITHUB_TOKEN` | GitHub API (fine-grained PAT: Contents read, Pull requests read/write, Metadata read); optional |
| `GITHUB_WEBHOOK_SECRET` | signs `X-Hub-Signature-256`; empty ⇒ all GitHub webhooks rejected |
| `OPENAI_API_KEY`, `OPENAI_MODEL` | agent model |
| `ADMIN_API_TOKEN` | bearer token for `/api/v1/*` admin endpoints (empty ⇒ admin API disabled) |
| `SECRET_KEY` | Fernet key for encrypting credentials stored in `provider_installations` |
| `AGENT_MAX_*`, `CONFIDENCE_THRESHOLD`, `MAX_*` | limits / thresholds (see `.env.example`) |

Credentials: Phase 1 reads the GitLab token from the environment (`credential_ref = env:GITLAB_TOKEN`).
`provider_installations.credential_encrypted` holds Fernet ciphertext for per-installation tokens
(`SecretBox` in `app/core/security.py`); no plaintext credential column exists. There is no admin
endpoint yet to set per-installation credentials.

### GitLab webhook setup
Project → Settings → Webhooks → URL `https://<host>/api/v1/webhooks/gitlab`, Secret token =
`GITLAB_WEBHOOK_SECRET`, trigger **Merge request events**. Repositories are auto-registered
on first event; disable one with `PATCH /api/v1/repositories/{id} {"enabled": false}`.
Per-repo `review_config`: `confidence_threshold`, `max_comments`.

### GitHub
Second adapter (`app/providers/github/`), submits one pull request review per run (inline comments + summary).
Setup and real-repo test walkthrough: [docs/github-integration.md](docs/github-integration.md).
Webhook: `POST /api/v1/webhooks/github` (event **Pull requests**).

## API (`/api/v1`, bearer auth except the webhook)
`POST /webhooks/gitlab` · `POST /webhooks/github` · `GET /repositories` · `GET|PATCH /repositories/{id}` ·
`POST|GET /repositories/{rid}/change-requests/{request_id}/reviews` · `GET /reviews/{id}` ·
`GET /reviews/{id}/findings` · `POST /reviews/{id}/retry` · `GET /health` (unauthenticated)

## Tests
```bash
python3.13 -m venv .venv && .venv/bin/pip install -e ".[dev]"
docker compose up -d db
docker compose exec db psql -U sentinel -c "CREATE DATABASE sentinel_test"
.venv/bin/pytest
```
**What the tests are:** unit tests of the engine; GitLab adapter tests against `httpx.MockTransport`
(request/response shapes per GitLab's REST docs — *mocked*); workflow tests on real Postgres with an
in-memory provider and a scripted LLM (*fakes*). **What they are not:** none of them talks to a real GitLab or
OpenAI. Review *quality* of the model is likewise untested.

### Manual real-integration checklist (needs credentials)
1. Set `GITLAB_*`, `OPENAI_API_KEY`, `ADMIN_API_TOKEN`; `docker compose up -d --build`.
2. Add the webhook (above) on a test project; send "Test → Merge request events" (expect `202`).
3. Open an MR with a deliberate bug; watch `docker compose logs -f worker`.
4. Confirm: inline discussion on the right line, summary note, `GET /reviews/{id}` shows metadata.
5. Push a second commit mid-review ⇒ first review `superseded`, no stale comments.
6. Verify GitLab diff-position comments land correctly for renamed files and multi-hunk diffs
   (known unverified area).

## Known limits (Phase 1)
- GitLab MR diffs the API marks `too_large`/`collapsed` are skipped and the review is marked partial.
- Symbol/reference search scans up to 250 files per call (no index).
- Only the first-class tree-sitter languages (Python, JS, TS, Java, Go) get AST symbols; others use regex.
- Inline comments on deleted-only lines are not generated; findings anchor to new-side lines.
