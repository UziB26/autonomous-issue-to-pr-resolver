# Usage Guide

This guide covers every way to operate the **Autonomous Issue-to-PR Resolver**, including the native **Maker-Checker** bridge with [`Autonomous_PR_Auditor`](https://github.com/UziB26/Autonomous_PR_Auditor).

---

## 1. CLI: Solve a GitHub Issue (`solve`)

Fetches a GitHub issue + comments, runs the 3-stage Reproduce → Patch → Verify loop inside an isolated git worktree, pushes `fix/issue-<num>` using `RESOLVER_GITHUB_TOKEN`, and opens a PR labeled `agent-pr` (`AUDITOR_PR_LABEL`).

```bash
uv run python cli.py solve --issue <ISSUE_NUMBER> [--owner <OWNER>] [--repo <REPO>] [--dry-run]
```

| Flag | Required | Description |
| --- | --- | --- |
| `--issue`, `-i` | Yes | GitHub issue number to resolve |
| `--owner` | No | GitHub repository owner (auto-detected from `git remote get-url origin` if omitted) |
| `--repo` | No | GitHub repository name (auto-detected from `git remote get-url origin` if omitted) |
| `--dry-run` | No | Runs reproduce → patch → verify locally without pushing, opening a PR, or posting comments |

```bash
# Safe dry-run
uv run python cli.py solve --issue 12 --dry-run

# Live run (opens PR labeled `agent-pr` so Autonomous_PR_Auditor triggers automatically)
uv run python cli.py solve --issue 12
```

---

## 2. CLI: Address PR Audit Feedback (`address-review`)

Fetches a Pull Request's review summary, inline `Autonomous_PR_Auditor` comments (`<!-- pr-auditor:category=...;fp=... -->`), and prior `[agent-review-fix]` commit count, checks out the existing PR branch in an isolated worktree, fixes the findings, passes the hard verification gate, pushes, and replies to each inline review thread.

```bash
uv run python cli.py address-review --pr <PR_NUMBER> [--review-id <REVIEW_ID>] [--owner <OWNER>] [--repo <REPO>] [--dry-run]
```

| Flag | Required | Description |
| --- | --- | --- |
| `--pr`, `-p` | Yes | Pull Request number to address |
| `--review-id` | No | Specific review ID (defaults to the latest `CHANGES_REQUESTED` review or `pr-auditor` `COMMENT` fallback) |
| `--owner` | No | GitHub repository owner (auto-detected from `origin` if omitted) |
| `--repo` | No | GitHub repository name (auto-detected from `origin` if omitted) |
| `--dry-run` | No | Runs review-fix and verification gate locally without pushing or posting replies |

```bash
# Dry-run review-fix locally
uv run python cli.py address-review --pr 19 --dry-run

# Push fix commit and reply to inline review comments
uv run python cli.py address-review --pr 19 --review-id 501
```

### Circuit Breaker Behavior

If the PR already has `>= MAX_REVIEW_ROUNDS` (default `2`) commits containing `[agent-review-fix]`, `address-review` immediately halts without invoking the LLM, posts an escalation comment on the PR, and exits with code `1`.

---

## 3. CLI: Test on an Ad-Hoc Bug (`local-bug`)

Tests the full worktree reproduce → patch → verify loop locally on a free-form bug description without needing a GitHub issue.

```bash
uv run python cli.py local-bug \
  --title "<SHORT_TITLE>" \
  --description "<BUG_DESCRIPTION_OR_REPRO_STEPS>" \
  [--dry-run | --no-dry-run]
```

| Flag | Default | Description |
| --- | --- | --- |
| `--title` | Required | Short summary of the bug |
| `--description` | Required | Detailed bug report, stack trace, or expected vs. actual behavior |
| `--dry-run` / `--no-dry-run` | `--dry-run` | Skips git push and PR creation by default |

---

## 4. GitHub Actions: CI & Maker-Checker Automation

The repository ships three coordinated GitHub Actions workflows, each protected by `concurrency:` groups to prevent overlapping runs:

1. **[`.github/workflows/ci.yml`](../.github/workflows/ci.yml)** — Runs `uv run ruff check .` and `uv run pytest -v` on every push to `main` and every Pull Request (`cancel-in-progress: true`).
2. **[`.github/workflows/issue-resolve.yml`](../.github/workflows/issue-resolve.yml)** — Runs `cli.py solve` when an issue is labeled `agent-fix` (serialized per issue, `cancel-in-progress: false`).
3. **[`.github/workflows/address-audit.yml`](../.github/workflows/address-audit.yml)** — Runs `cli.py address-review` when a `pull_request_review` (`submitted`) requests changes on a PR labeled `agent-pr` or branch `fix/issue-*` (serialized per PR, `cancel-in-progress: false`).

### Repository Setup Checklist

1. **Labels**: Create both `agent-fix` (for issues) and `agent-pr` (for agent-opened PRs) under **Issues → Labels**.
2. **Actions Secrets** (**Settings → Secrets and variables → Actions → Secrets**):
   - **LLM key**: `ELENJICAL_API_KEY` (starts with `ej_`, for Spark) or `LLM_API_KEY` (OpenAI / Gemini / Groq).
   - **`RESOLVER_GITHUB_TOKEN`** *(recommended for Maker-Checker)*: A fine-grained PAT or GitHub App installation token with `contents: write`, `pull-requests: write`, and `issues: write`. Because GitHub suppresses downstream Actions triggers from the default `GITHUB_TOKEN`, using `RESOLVER_GITHUB_TOKEN` ensures that opening a PR or pushing a `[agent-review-fix]` commit automatically triggers `Autonomous_PR_Auditor`!
3. **Actions Variables** *(optional)*:
   - `TARGET_ISSUE_LABEL` (default: `agent-fix`)
   - `AUDITOR_PR_LABEL` (default: `agent-pr`)
   - `MAX_REVIEW_ROUNDS` (default: `2`)
   - `LLM_PROVIDER`, `LLM_BASE_URL` / `ELENJICAL_API_URL`, `LLM_MODEL`, `LLM_STREAM`, `LLM_REASONING_EFFORT`
4. **End-to-End Flow**:
   - Label an issue `agent-fix` → `issue-resolve.yml` opens a verified PR labeled `agent-pr`.
   - `Autonomous_PR_Auditor` audits the PR and posts inline findings.
   - If `Autonomous_PR_Auditor` requests changes → `address-audit.yml` checks out the PR branch, fixes findings, re-verifies with `pytest` & `ruff`, pushes `[agent-review-fix]`, replies inline, and triggers re-audit (up to `MAX_REVIEW_ROUNDS`).

---

## 5. FastAPI Webhook Server

```bash
uv run uvicorn app.main:app --host 0.0.0.0 --port 8000
```

| Method & Path | Response | Behavior |
| --- | --- | --- |
| `GET /health` | `200 OK` | Returns `{"status": "ok"}` |
| `GET /metrics` | `200 OK` | Returns aggregated solve-rate, token spend, average latency, per-mode counts, and recent runs from `AUDIT_LOG_PATH` |
| `POST /webhook/github` | `202 Accepted` / `401` / `500` | Validates `X-Hub-Signature-256` with `hmac.compare_digest` and enforces trigger authorization (`ALLOWED_TRIGGER_ASSOCIATIONS` / `ALLOWED_TRIGGER_USERS`). Deduplicates in-flight jobs per issue/PR (`{"status": "duplicate"}` if already running) and serializes per-branch operations via `JobCoordinator`. Routes `issues` (`labeled` + `TARGET_ISSUE_LABEL`) to `resolve_issue` and `pull_request_review` (`submitted` + `changes_requested` / auditor fallback on `AUDITOR_PR_LABEL` PRs) to `address_pr_review` via `BackgroundTasks`. |

### GitHub Webhook Events

Under **Settings → Webhooks → Add webhook**, subscribe to both:
- **Issues**
- **Pull request reviews**

Set **Payload URL** to `https://<your-host>/webhook/github`, **Content type** to `application/json`, and **Secret** to `GITHUB_WEBHOOK_SECRET`.

---

## 6. Troubleshooting

| Symptom | Likely Cause & Fix |
| --- | --- |
| Downstream `Autonomous_PR_Auditor` workflow does not trigger on PR open or review-fix push | Configure `RESOLVER_GITHUB_TOKEN` with a PAT or GitHub App token (GitHub's default `GITHUB_TOKEN` cannot trigger downstream workflows). |
| Circuit breaker trips immediately on `address-review` | The PR already has `MAX_REVIEW_ROUNDS` `[agent-review-fix]` commits. Review manually or raise `MAX_REVIEW_ROUNDS` if appropriate. |
| `GITHUB_WEBHOOK_SECRET is not configured` (HTTP 500) | Set `GITHUB_WEBHOOK_SECRET` in `.env` before starting `uvicorn`. |
| `Invalid X-Hub-Signature-256 signature` (HTTP 401) | Confirm the webhook secret matches `GITHUB_WEBHOOK_SECRET` and Content-Type is `application/json`. |
| Stage 1 aborts ("did not confirm a failing reproduction test on base") | Add concrete reproduction steps or a stack trace to the issue and re-apply `agent-fix`. |
| Webhook returns `{"status": "ignored", "reason": "unauthorized_trigger"}` | The sender is not in `ALLOWED_TRIGGER_ASSOCIATIONS` (default `OWNER,MEMBER,COLLABORATOR`) or `ALLOWED_TRIGGER_USERS`. Add trusted accounts to `ALLOWED_TRIGGER_USERS` or leave both empty for private internal deployments. |
| Stage 3 blocks push ("Ruff lint check failed" or "Diff too large") | The resolver automatically attempts up to `MAX_SELF_HEAL_ATTEMPTS` (default `1`) recovery pass with full diagnostics before blocking. If still blocked, check the diagnostic comment on the issue/PR and increase `MAX_PATCH_ITERATIONS`, `MAX_SELF_HEAL_ATTEMPTS`, or `MAX_DIFF_LINES` if legitimately needed. |
