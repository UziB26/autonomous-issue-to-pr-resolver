# Configuration Reference

All settings are loaded via Pydantic v2 `BaseSettings` ([`app/config.py`](../app/config.py)) from environment variables and an optional `.env` file in the project root. See [`.env.example`](../.env.example) for a ready-to-copy template.

---

## Environment Variables

### LLM & Provider Settings

| Variable | Type | Default | Description |
| --- | --- | --- | --- |
| `LLM_PROVIDER` | `"auto" \| "spark" \| "openai" \| "gemini" \| "groq"` | `"auto"` | Target LLM provider. `"auto"` detects Spark, Gemini, Groq, or falls back to OpenAI. |
| `LLM_API_KEY` | `str` | `""` | Primary API key. Falls back to `ELENJICAL_API_KEY`, then `SPARK_API_KEY`. |
| `ELENJICAL_API_KEY` | `str` | `""` | Fallback Spark by Elenjical API key (triggers Spark auto-detection). |
| `SPARK_API_KEY` | `str` | `""` | Alternate fallback Spark API key (triggers Spark auto-detection). |
| `LLM_BASE_URL` | `str` | `""` | OpenAI-compatible base URL. Trailing slashes are normalized so `/v1` is present when needed. Falls back to `ELENJICAL_API_URL`. |
| `ELENJICAL_API_URL` | `str` | `""` | Fallback Spark base URL. |
| `LLM_MODEL` | `str` | `""` | Model identifier. Defaults automatically per provider if omitted. |
| `LLM_STREAM` | `"auto" \| "true" \| "false"` | `"auto"` | Enables SSE streaming. `"auto"` resolves to `True` for `spark` and `False` otherwise. |
| `LLM_TIMEOUT_SECONDS` | `float` | `120.0` | Per-request HTTP timeout in seconds. |
| `LLM_REASONING_EFFORT` | `str` | `"low"` | Passed via `extra_body.reasoning_effort` when non-empty. |

### GitHub & Webhook Settings

| Variable | Type | Default | Description |
| --- | --- | --- | --- |
| `GITHUB_TOKEN` | `str` | `""` | GitHub token with `contents`, `pull-requests`, and `issues` write permissions. |
| `GITHUB_WEBHOOK_SECRET` | `str` | `""` | Shared HMAC-SHA256 secret used by `POST /webhook/github` to validate `X-Hub-Signature-256`. |
| `TARGET_LABEL` | `str` | `"agent-fix"` | Issue label that triggers autonomous resolution. |

### Sandbox & Verification Limits

| Variable | Type | Default | Description |
| --- | --- | --- | --- |
| `REPO_ROOT` | `Path` | `.` | Path to the local git repository root from which worktrees are created. |
| `WORKTREE_BASE_DIR` | `Path` | `/tmp/issue-resolver-worktrees` | Directory where isolated temporary git worktrees are created and cleaned up. |
| `MAX_REPRO_ITERATIONS` | `int` | `5` | Maximum LLM tool-calling turns allowed in Stage 1 (Reproduce & Localize). |
| `MAX_PATCH_ITERATIONS` | `int` | `8` | Maximum LLM tool-calling turns allowed in Stage 2 (Patch & Iterate). |
| `MAX_DIFF_LINES` | `int` | `300` | Maximum added + deleted lines (including new files) allowed by the Stage 3 verification gate. |
| `TEST_TIMEOUT_SECONDS` | `int` | `45` | Subprocess timeout in seconds for `run_pytest` and `run_ruff`. |

---

## Spark by Elenjical Auto-Detection

When `LLM_PROVIDER=auto`, the resolver automatically selects **`spark`** if **any** of the following hold:

1. `LLM_API_KEY` starts with `"ej_"`
2. `ELENJICAL_API_KEY` or `SPARK_API_KEY` is non-empty
3. `LLM_BASE_URL` (or `ELENJICAL_API_URL`) contains `"spark.elenjical"` or `"appproxyspark-elenjicalsolutions.msappproxy.net"`
4. `LLM_MODEL` starts with `"ornith"` or `"elenjical/"`

### Automatic Spark Defaults

- `LLM_BASE_URL` → `https://appproxyspark-elenjicalsolutions.msappproxy.net/v1`
- `LLM_MODEL` → `ornith-1.5-35b`
- `LLM_STREAM=auto` → `True` (SSE streaming enabled to avoid Entra App Proxy idle-socket drops)
- Per-request Spark telemetry headers automatically injected:
  - `X-Elenjical-Client: issue-resolver`
  - `X-Elenjical-Prompt: issue-resolver:<stage>` (`reproduce`, `patch`, `reproduce:repair`, `patch:repair`)
  - `X-Elenjical-Prompt-Version: 1.0.0`
  - `X-Elenjical-Trace: <shared_uuid>`

---

## Provider Configuration Examples

### Spark by Elenjical (`ornith-1.5-35b`)

```env
ELENJICAL_API_KEY=ej_...
LLM_REASONING_EFFORT=low
```

### OpenAI

```env
LLM_PROVIDER=openai
LLM_API_KEY=sk-...
LLM_MODEL=gpt-4o
```

### Gemini (OpenAI-Compatible Endpoint)

```env
LLM_PROVIDER=gemini
LLM_API_KEY=AIza...
LLM_MODEL=gemini-2.5-flash
# Base URL defaults to https://generativelanguage.googleapis.com/v1beta/openai
```

### Groq

```env
LLM_PROVIDER=groq
LLM_API_KEY=gsk_...
LLM_MODEL=llama-3.3-70b-versatile
# Base URL defaults to https://api.groq.com/openai/v1
```
