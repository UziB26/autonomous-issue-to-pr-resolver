# Usage Guide

This guide explains every way to run the **Autonomous Issue-to-PR Resolver**—locally via CLI, continuously via GitHub Actions, or self-hosted via the FastAPI webhook server.

---

## 1. CLI: Solve a GitHub Issue (`solve`)

The `solve` command fetches an issue and its comments from GitHub, executes the 3-stage Reproduce → Patch → Verify loop inside an isolated git worktree, and opens a Pull Request if the verification gate passes.

```bash
uv run python cli.py solve --issue <ISSUE_NUMBER> [--owner <OWNER>] [--repo <REPO>] [--dry-run]
```

### Options

| Flag | Required | Description |
| --- | --- | --- |
| `--issue`, `-i` | Yes | GitHub issue number to resolve |
| `--owner` | No | GitHub repository owner (auto-detected from `git remote get-url origin` if omitted) |
| `--repo` | No | GitHub repository name (auto-detected from `git remote get-url origin` if omitted) |
| `--dry-run` | No | Runs the full worktree reproduce → patch → verify pipeline **without** pushing a branch, opening a PR, or posting issue comments |

### Examples

```bash
# Auto-detect owner/repo from origin and test safely without opening a PR
uv run python cli.py solve --issue 12 --dry-run

# Explicitly target owner/repo and open a PR upon verification pass
uv run python cli.py solve --owner UziB26 --repo autonomous-issue-to-pr-resolver --issue 12
```

### Output & Exit Codes

- Displays live stage progress spinners, a **Resolution Summary** panel, a **Verification Gate** pass/fail table, and a **Telemetry** table (total tokens, tool calls, elapsed seconds).
- Exits `0` if verification passed, or `1` if reproduction failed or any verification gate check failed.

---

## 2. CLI: Test on an Ad-Hoc Bug (`local-bug`)

Use `local-bug` to test the resolver on a bug description right on your local checkout—no GitHub issue or `GITHUB_TOKEN` required.

```bash
uv run python cli.py local-bug \
  --title "<SHORT_TITLE>" \
  --description "<BUG_DESCRIPTION_OR_REPRO_STEPS>" \
  [--dry-run | --no-dry-run]
```

### Options

| Flag | Default | Description |
| --- | --- | --- |
| `--title` | Required | Short summary of the bug |
| `--description` | Required | Detailed bug report, stack trace, or expected vs. actual behavior |
| `--dry-run` / `--no-dry-run` | `--dry-run` | Skips git push and PR creation by default for safe local experimentation |

### Example

```bash
uv run python cli.py local-bug \
  --title "Fix trailing slash handling in normalize_base_url" \
  --description "Passing a URL with multiple trailing slashes should normalize cleanly to a single /v1 suffix."
```

---

## 3. GitHub Actions Workflow (`agent-fix` Label)

The repository includes [`.github/workflows/issue-resolve.yml`](../.github/workflows/issue-resolve.yml), which automatically triggers whenever an issue is labeled **`agent-fix`**.

### Repository Setup Checklist

1. **Create the label** `agent-fix` in your repository (**Issues → Labels**).
2. **Add Actions Secrets** (**Settings → Secrets and variables → Actions → Secrets**):
   - For **Spark by Elenjical**: add `ELENJICAL_API_KEY` (starts with `ej_`) or `SPARK_API_KEY`.
   - For **OpenAI / Gemini / Groq**: add `LLM_API_KEY`.
   - *(Optional)* `RESOLVER_PAT`: A fine-grained Personal Access Token (or GitHub App token) with `contents: write`, `pull-requests: write`, and `issues: write`. Using a PAT allows PRs opened by this workflow to trigger downstream CI / PR-audit workflows (GitHub's default `GITHUB_TOKEN` suppresses recursive workflow triggers).
3. **Add Actions Variables** *(optional, under **Variables**)*:
   - `LLM_PROVIDER` (default: `auto`)
   - `LLM_BASE_URL` or `ELENJICAL_API_URL`
   - `LLM_MODEL` (default for Spark: `ornith-1.5-35b`)
   - `LLM_STREAM` (default: `auto`)
   - `LLM_REASONING_EFFORT` (default: `low`)
4. **Trigger a run**: Apply the `agent-fix` label to any open issue.

### What Happens Next

- If all verification gates pass: the workflow pushes `fix/issue-<num>` and opens a PR with `Closes #<num>`, root cause explanation, verification checklist, and token/latency telemetry.
- If reproduction or verification fails: no PR is opened, and the workflow posts a transparent diagnostic comment on the issue listing the exact failure reasons and trace ID.

---

## 4. FastAPI Webhook Server

Run the FastAPI server to receive real-time GitHub issue webhooks on your own infrastructure or workstation.

### Start the Server

```bash
uv run uvicorn app.main:app --host 0.0.0.0 --port 8000
```

### Endpoints

| Method & Path | Response | Behavior |
| --- | --- | --- |
| `GET /health` | `200 OK` | Returns `{"status": "ok"}` for health checks |
| `POST /webhook/github` | `202 Accepted` / `401` / `500` | Verifies `X-Hub-Signature-256` with `hmac.compare_digest` using `GITHUB_WEBHOOK_SECRET`. Filters for `X-GitHub-Event: issues`, `action == "labeled"`, and `label.name == TARGET_LABEL`. Queues `resolve_issue` in `BackgroundTasks` and immediately returns `202 Accepted`. |

### Configure GitHub Webhook

In your GitHub repository (**Settings → Webhooks → Add webhook**):

- **Payload URL**: `https://<your-host>/webhook/github`
- **Content type**: `application/json`
- **Secret**: Same value as `GITHUB_WEBHOOK_SECRET` in `.env`
- **Events**: Select **Let me select individual events** → check **Issues**

---

## 5. Troubleshooting

| Symptom | Likely Cause & Fix |
| --- | --- |
| `GITHUB_WEBHOOK_SECRET is not configured` (HTTP 500) | Set `GITHUB_WEBHOOK_SECRET` in `.env` before starting `uvicorn`. |
| `Invalid X-Hub-Signature-256 signature` (HTTP 401) | Ensure the webhook secret in GitHub matches `GITHUB_WEBHOOK_SECRET` exactly and Content-Type is `application/json`. |
| Stage 1 aborts ("did not confirm a failing reproduction test on base") | Either the bug could not be reproduced from the issue description, or the test already passed on `HEAD`. Add concrete reproduction steps or a stack trace to the issue and re-apply `agent-fix`. |
| Stage 3 blocks PR ("Ruff lint check failed") | The agent's patch introduced lint issues. Check the failure comment or CLI output; increase `MAX_PATCH_ITERATIONS` if the issue is complex. |
| Stage 3 blocks PR ("Diff too large") | Changed lines exceeded `MAX_DIFF_LINES` (default `300`). Raise `MAX_DIFF_LINES` in `.env` if a larger change is legitimately needed. |
| `Could not detect GitHub owner/repo` in CLI | Your local repo has no `origin` remote or uses an unrecognized URL format. Pass `--owner` and `--repo` explicitly. |
