# Architecture & Security

This document describes the internal architecture, safety boundaries, and data contracts of the **Autonomous Issue-to-PR Resolver**.

---

## 1. End-to-End 3-Stage Pipeline (`app/resolver.py`)

Every issue resolution runs inside an isolated `WorktreeSandbox` with a single shared `trace_id` UUID propagated across all LLM calls and PR/issue diagnostics.

### Stage 1 — Reproduce & Localize (`stage="reproduce"`)

- **Allowed tools**: `list_files`, `search_symbol`, `read_file_lines`, `create_test_file`, `run_pytest`.
- **Forbidden**: `apply_search_replace` is disabled during Stage 1 so production files cannot be modified before a bug is reproduced.
- **Structured output**: `ReproductionResult` (`root_cause_summary`, `target_files`, `repro_test_file`, `repro_test_name`, `confirmed_failing_on_base`, `failure_output_excerpt`).
- **Programmatic check**: Before advancing to Stage 2, Python independently verifies that:
  1. `confirmed_failing_on_base` is `True`.
  2. `repro_test_file` exists, parses cleanly via `ast.parse`, and contains at least one `assert` statement.
  3. Running `pytest <repro_test_file>` exits with a **non-zero** code on the base commit.
- If reproduction cannot be confirmed within `MAX_REPRO_ITERATIONS`, the pipeline aborts cleanly without opening a PR.

### Stage 2 — Patch & Iterate (`stage="patch"`)

- **Reproduction test lock**: `repro_test_file` is added to `SandboxToolRegistry.read_only_paths`, programmatically blocking any edits to the reproduction test.
- **Allowed tools**: `list_files`, `search_symbol`, `read_file_lines`, `apply_search_replace`, `run_pytest`, `run_ruff`.
- **Structured output**: `PatchOutcome` (`fix_summary`, `modified_files`, `root_cause_explanation`, `verification_notes`).
- Bounded by `MAX_PATCH_ITERATIONS`.

### Stage 3 — Hard Programmatic Verification Gate (`verify_worktree`)

Python executes all gate checks deterministically—never trusting LLM self-reports:

1. **AST Assert Check**: Confirms `repro_test_file` still exists, parses cleanly, and contains at least one `ast.Assert` node.
2. **Reproduction Test**: Runs `uv run pytest <repro_test_file> -q --tb=short` → must exit `0`.
3. **Full Test Suite**: Runs `uv run pytest tests/ -q --tb=short` → must exit `0`.
4. **Linter**: Runs `uv run ruff check .` → must exit `0`.
5. **Diff Budget**: Calls `sandbox.get_diff_stats()` (counting tracked `git diff --numstat HEAD` lines **plus** newly created untracked files, excluding `.venv`) → must satisfy `0 < diff_line_count <= MAX_DIFF_LINES`.
6. **Protected Paths**: Confirms zero modified or newly created files match `is_protected_path(...)`.

### Stage 4 — Push & Open PR (or Comment on Failure)

- If `verification.passed and not dry_run`: commits all non-`.venv` changes, pushes `fix/issue-<num>` to `origin`, and opens a GitHub PR with `Closes #<num>`, root cause explanation, verification checklist, and telemetry.
- If `not verification.passed and not dry_run`: skips push/PR and posts a diagnostic issue comment detailing every failed gate check and the `trace_id`.

---

## 2. Isolation & Security Boundaries

### Git Worktree Sandbox (`app/sandbox.py`)

- Creates `<WORKTREE_BASE_DIR>/<repo>-issue-<num>-<short_uuid>` on branch `fix/issue-<num>` via `git worktree add -B`.
- Symlinks `REPO_ROOT/.venv` into `<worktree>/.venv` when present so `uv run --no-sync pytest` and `uv run --no-sync ruff` execute instantaneously offline.
- Unlinks `.venv` before teardown and always executes `git worktree remove --force` + `git worktree prune` in `__aexit__`, even on unhandled exceptions.
- Excludes `.venv` from `git add` / `get_diff_stats()` so virtual environment symlinks are never staged or committed.

### Path-Jailed Tools (`app/tools.py`)

- Every filesystem path is resolved with `(worktree_root / rel_path).resolve()` and verified to reside inside `worktree_root.resolve()`; any path traversal (`../`) or symlink escape raises `PermissionError`.
- Writes to protected repository paths always raise `PermissionError`:
  - `.env*` (any basename starting with `.env`)
  - `.git/**`
  - `.github/workflows/**`
  - `pyproject.toml`
  - `uv.lock`
- `apply_search_replace` fails fast on `0` matches or `> 1` matches and writes atomically via `tempfile.mkstemp` + `os.replace`.
- `create_test_file` enforces `tests/*.py` and validates Python syntax via `ast.parse` before touching disk.

### Webhook Verification (`app/main.py`)

- `POST /webhook/github` reads the raw request body and verifies `X-Hub-Signature-256` via constant-time `hmac.compare_digest` against `GITHUB_WEBHOOK_SECRET` before parsing or queuing any work.

---

## 3. SSE-Enabled LLM Client (`app/llm_client.py`)

- Instantiates `AsyncOpenAI(..., max_retries=0)` and applies custom jittered exponential backoff on HTTP `429`, `5xx`, connection, and timeout errors to avoid SDK retry stalls.
- Consumes SSE streams (`stream=True`, `stream_options={"include_usage": True}`) and reassembles split `delta.tool_calls` by index, `delta.content`, `reasoning_content`, and final token `usage`.
- Extracts structured JSON via reverse fenced-block scanning combined with `json.JSONDecoder().raw_decode` (preserving outermost JSON objects with nested braces) and performs up to **1 automatic format-repair retry** before raising on schema mismatch.

---

## 4. Pydantic v2 Schemas (`app/schemas.py`)

- `IssueContext`: Normalized issue metadata (`owner`, `repo`, `issue_number`, `title`, `body`, `comments`, `labels`).
- `ReproductionResult`: Stage 1 output capturing root cause, target files, test path/name, and failing confirmation.
- `PatchOutcome`: Stage 2 output capturing fix summary, modified files, explanation, and notes.
- `VerificationGateReport`: Deterministic Stage 3 report with per-check booleans, `diff_line_count`, and `failure_reasons`.
- `ResolutionResult`: End-to-end result with `success`, `branch_name`, `pr_url`, stage outputs, `total_tokens`, `tool_calls_count`, and `elapsed_seconds`.
