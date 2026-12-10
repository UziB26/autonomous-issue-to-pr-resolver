# Configuration Reference

All settings are loaded via Pydantic v2 `BaseSettings` ([`app/config.py`](../app/config.py)) from environment variables and `.env`. Copy [`.env.example`](../.env.example) to `.env` to get started.

---

## Environment Variables

### LLM & Spark Settings

| Variable | Type | Default | Description |
| --- | --- | --- | --- |
| `LLM_PROVIDER` | `"auto" \| "spark" \| "openai" \| "gemini" \| "groq"` | `"auto"` | Target LLM provider. `"auto"` detects Spark, Gemini, Groq, or defaults to OpenAI. |
| `LLM_API_KEY` | `str` | `""` | Primary API key. Falls back to `ELENJICAL_API_KEY`, then `SPARK_API_KEY`. |
| `ELENJICAL_API_KEY` | `str` | `""` | Fallback Spark by Elenjical API key (triggers Spark auto-detection). |
| `SPARK_API_KEY` | `str` | `""` | Alternate fallback Spark API key (triggers Spark auto-detection). |
| `LLM_BASE_URL` | `str` | `""` | OpenAI-compatible base URL. Trailing slashes are normalized so `/v1` is present when needed. Falls back to `ELENJICAL_API_URL`. |
| `ELENJICAL_API_URL` | `str` | `""` | Fallback Spark base URL (triggers Spark auto-detection). |
| `LLM_MODEL` | `str` | `""` | Model identifier. Defaults per provider if omitted; strips `elenjical/` prefix for Spark (matching `Autonomous_PR_Auditor`). |
| `LLM_STREAM` | `"auto" \| "true" \| "false"` | `"auto"` | Enables SSE streaming. `"auto"` resolves to `True` for `spark` and `False` otherwise. |
| `LLM_TIMEOUT_SECONDS` | `float` | `120.0` | Per-request HTTP timeout in seconds. |
| `LLM_REASONING_EFFORT` | `str` | `"low"` | Passed via `extra_body.reasoning_effort` when non-empty. |

### GitHub & `Autonomous_PR_Auditor` Bridge Settings

| Variable | Type | Default | Description |
| --- | --- | --- | --- |
| `GITHUB_TOKEN` | `str` | `""` | Base GitHub API token. |
| `RESOLVER_GITHUB_TOKEN` | `str` | `""` | PAT or GitHub App token used for opening PRs and pushing review-fix commits so GitHub Actions triggers downstream `Autonomous_PR_Auditor` workflows. Falls back to `GITHUB_TOKEN` if unset via `Settings.effective_github_token`. |
| `GITHUB_WEBHOOK_SECRET` | `str` | `""` | Shared HMAC-SHA256 secret used by `POST /webhook/github` to validate `X-Hub-Signature-256`. |
| `TARGET_ISSUE_LABEL` | `str` | `"agent-fix"` | Issue label that triggers `resolve_issue` (`issue-resolve.yml` and `/webhook/github`). |
| `AUDITOR_PR_LABEL` | `str` | `"agent-pr"` | Label applied to agent-opened PRs and used to scope `pull_request_review` automation. |
| `MAX_REVIEW_ROUNDS` | `int` (1–10) | `2` | Hard circuit breaker capping automated review-fix rounds per PR to prevent infinite Resolver ↔ Auditor ping-pong loops. |

### Sandbox & Verification Limits

| Variable | Type | Default | Description |
| --- | --- | --- | --- |
| `REPO_ROOT` | `Path` | `.` | Path to the local git repository root from which worktrees are created. |
| `WORKTREE_BASE_DIR` | `Path` | `/tmp/issue-resolver-worktrees` | Directory where temporary git worktrees are created and cleaned up. |
| `MAX_REPRO_ITERATIONS` | `int` | `5` | Maximum LLM tool-calling iterations in Stage 1 (`reproduce`). |
| `MAX_PATCH_ITERATIONS` | `int` | `8` | Maximum LLM tool-calling iterations in Stage 2 (`patch`) and `review_fix`. |
| `MAX_SELF_HEAL_ATTEMPTS` | `int` (0–3) | `1` | Bounded Stage 3 self-heal recovery passes when verification fails (e.g. minor `ruff` or test errors); set `0` to disable. |
| `MAX_DIFF_LINES` | `int` | `300` | Maximum added + deleted lines (including new files) permitted by the verification gate. |
| `TEST_TIMEOUT_SECONDS` | `int` | `45` | Subprocess timeout in seconds for `run_pytest` and `run_ruff`. |

---

## Spark by Elenjical Auto-Detection

When `LLM_PROVIDER=auto`, the resolver selects **`spark`** if **any** of the following match:

1. `LLM_API_KEY` starts with `"ej_"`
2. `ELENJICAL_API_KEY`, `SPARK_API_KEY`, or `ELENJICAL_API_URL` is set
3. `LLM_BASE_URL` contains `"spark.elenjical"` or `"appproxyspark-elenjicalsolutions.msappproxy.net"`
4. `LLM_MODEL` starts with `"ornith"` or `"elenjical/"`

### Automatic Spark Defaults & Alignment with `Autonomous_PR_Auditor`

- `LLM_BASE_URL` → `https://appproxyspark-elenjicalsolutions.msappproxy.net/v1` (trailing `/` normalized to `/v1`)
- `LLM_MODEL` → `ornith-1.5-35b` (`elenjical/` prefix stripped cleanly)
- `LLM_STREAM=auto` → `True` (keeps Entra App Proxy connections alive via SSE)
- Per-request Spark telemetry headers:
  - `X-Elenjical-Client: issue-resolver`
  - `X-Elenjical-Prompt: issue-resolver:<stage>` (`reproduce`, `patch`, `patch:self_heal`, `review_fix`, `review_fix:self_heal`, `*:repair`)
  - `X-Elenjical-Prompt-Version: 1.0.0`
  - `X-Elenjical-Trace: <shared_uuid>`

---

## Provider Examples

### Spark by Elenjical (`ornith-1.5-35b`)

```env
ELENJICAL_API_KEY=ej_...
LLM_REASONING_EFFORT=low
RESOLVER_GITHUB_TOKEN=ghp_...
```

### OpenAI

```env
LLM_PROVIDER=openai
LLM_API_KEY=sk-...
LLM_MODEL=gpt-4o
```

### Gemini

```env
LLM_PROVIDER=gemini
LLM_API_KEY=AIza...
LLM_MODEL=gemini-2.5-flash
```

### Groq

```env
LLM_PROVIDER=groq
LLM_API_KEY=gsk_...
LLM_MODEL=llama-3.3-70b-versatile
```
