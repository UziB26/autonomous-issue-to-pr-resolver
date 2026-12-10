# Architecture & Security

This document explains the internal design, Maker-Checker integration with [`Autonomous_PR_Auditor`](https://github.com/UziB26/Autonomous_PR_Auditor), security boundaries, and strict Pydantic v2 contracts of the **Autonomous Issue-to-PR Resolver**.

---

## 1. Issue-Solve 3-Stage Pipeline (`resolve_issue` in `app/resolver.py`)

Every issue resolution executes inside a fresh `WorktreeSandbox(checkout_existing_branch=False)` with a shared `trace_id` UUID.

1. **Stage 1 — Reproduce & Localize (`stage="reproduce"`)**:
   - Pre-seeds the initial user prompt with the repository file tree (capped at 120 files) so the agent jumps straight to reading relevant modules instead of wasting a turn on `list_files`.
   - Allowed tools: `list_files`, `search_symbol`, `read_file_lines`, `create_test_file`, `run_pytest` (`apply_search_replace` is disabled).
   - Emits `ReproductionResult`.
   - Python independently verifies `confirmed_failing_on_base == True`, AST presence of `assert` in `repro_test_file`, and non-zero `pytest` exit code on base. Aborts cleanly without opening a PR if reproduction fails.
2. **Stage 2 — Patch & Iterate (`stage="patch"`)**:
   - Adds `repro_test_file` to `SandboxToolRegistry.read_only_paths` so the agent is programmatically blocked from weakening or deleting assertions.
   - Allowed tools: `list_files`, `search_symbol`, `read_file_lines`, `apply_search_replace`, `run_pytest`, `run_ruff`, `get_git_diff`.
   - Emits `PatchOutcome`.
3. **Stage 3 — Hard Programmatic Verification Gate (`verify_worktree`) + Bounded Self-Heal**:
   - Runs `pytest <repro_test_file>`, full `pytest tests/`, `ruff check .`, `sandbox.get_diff_stats("HEAD")` (`0 < diff_line_count <= MAX_DIFF_LINES`), protected-path check, and AST `assert` check.
   - If the gate fails and `MAX_SELF_HEAL_ATTEMPTS > 0` (default `1`), feeds exact deterministic failure diagnostics (`ruff` / `pytest` output + `failure_reasons`) back to the agent (`stage="patch:self_heal"`, with the reproduction test still locked read-only) for a bounded recovery pass, then re-runs `verify_worktree` independently before deciding pass/fail.
4. **Stage 4 — Idempotent Push & Open/Update PR**:
   - Commits and pushes `fix/issue-<num>` using `Settings.effective_github_token` (`RESOLVER_GITHUB_TOKEN` falling back to `GITHUB_TOKEN`), safely force-updating only `fix/issue-*` if a previous run left a diverged remote branch.
   - Idempotently opens a new PR (or updates an existing open PR for `owner:fix/issue-<num>`, including HTTP 422 race recovery) with `Closes #<num>`, telemetry, `<!-- elenjical-trace:<trace_id> -->` for end-to-end Spark ledger propagation, and `AUDITOR_PR_LABEL` (`agent-pr`) so `Autonomous_PR_Auditor` triggers automatically.
   - Records a structured `RunMetricRecord` to `AUDIT_LOG_PATH` (`.issue-resolver-runs.jsonl`) on every run.
   - If blocked, skips push/PR and posts a transparent diagnostic issue comment.

---

## 2. Maker-Checker Review-Fix Loop (`address_pr_review` in `app/resolver.py`)

When [`Autonomous_PR_Auditor`](https://github.com/UziB26/Autonomous_PR_Auditor) reviews an agent PR and requests changes:

1. **Review Detection & End-to-End Spark Trace Propagation**:
   - `is_actionable_changes_requested_review()` matches both native `review.state == "changes_requested"` AND `Autonomous_PR_Auditor`'s HTTP 422 fallback (`review.state == "commented"` with `**Verdict:** CHANGES REQUESTED` in the review body).
   - `extract_trace_id()` reads `<!-- elenjical-trace:<uuid> -->` from the PR body (or review summary) so `address_pr_review` propagates the **exact same `X-Elenjical-Trace`** UUID through Spark's ledger across the entire Issue → Fix → Audit → Review-Fix lifecycle.
   - `GitHubClient.fetch_pr_review_context()` parses inline comments tied to the review (or matching `<!-- pr-auditor:category=<cat>;fp=<fp> -->`) into `list[InlineReviewComment]`, and counts prior `[agent-review-fix]` commits on the PR.
2. **Hard Circuit Breaker (`MAX_REVIEW_ROUNDS`)**:
   - Before spawning a worktree or making any LLM call, `address_pr_review` checks `review.existing_agent_push_count >= config.MAX_REVIEW_ROUNDS`.
   - When reached, it halts immediately and posts a human-handoff escalation comment on the PR, preventing infinite Resolver ↔ Auditor loops.
3. **Existing PR Branch Worktree**:
   - Opens `WorktreeSandbox(..., branch_name=review.head_branch, checkout_existing_branch=True)`, which runs `git fetch origin <branch>` and checks out `origin/<branch>` onto a local tracking branch inside the temporary worktree.
4. **Review-Fix + Verification Gate + Bounded Self-Heal + Inline Replies**:
   - Pre-seeds the prompt with the repository file tree and lets the agent address inline findings (and optional `Suggested Tests` gaps) using `REVIEW_FIX_TOOLS` (including `get_git_diff`, `stage="review_fix"`).
   - `verify_worktree(..., repro_test_file=None)` independently enforces full `pytest`, `ruff check .`, diff size `<= MAX_DIFF_LINES`, and zero protected-file edits, with up to `MAX_SELF_HEAL_ATTEMPTS` automatic `review_fix:self_heal` recovery before blocking.
   - On pass: commits with `[agent-review-fix]`, pushes via `RESOLVER_GITHUB_TOKEN` (re-triggering `Autonomous_PR_Auditor`), replies to each inline comment via `POST /pulls/{pr}/comments/{id}/replies`, and posts a round summary comment.

---

## 3. Security & Sandbox Boundaries

### Dual-Mode `WorktreeSandbox` (`app/sandbox.py`)

- Isolates every run in `<WORKTREE_BASE_DIR>/<repo>-<issue|pr>-<num>-<uuid>` and symlinks `REPO_ROOT/.venv` for instant offline execution (`uv run --no-project`, avoiding parse failures on non-uv target `pyproject.toml` files).
- Falls back to `--detach` worktree creation automatically if `branch_name` is already checked out in `REPO_ROOT`, and pushes explicitly via `HEAD:refs/heads/<target_branch>`.
- Resets any inherited `http.https://github.com/.extraheader` (e.g. from `actions/checkout@v4`) before injecting `push_token` via an ephemeral per-command git `-c` header—tokens are never written to `.git/config` or remote URLs.
- Excludes `.venv`, `.pytest_cache`, `.ruff_cache`, `__pycache__`, and `*.pyc` from `get_diff_stats()` and `commit_and_push()`, and runs `pytest -p no:cacheprovider`, `ruff check --no-cache`, and `PYTHONDONTWRITEBYTECODE=1` so tool caches never pollute target repositories.
- Always unlinks `.venv` and runs `git worktree remove --force` + `git worktree prune` in `__aexit__`, even on exceptions.

### Path-Jailed Tools (`app/tools.py`)

- Every path resolves via `(worktree_root / rel_path).resolve()` and raises `PermissionError` on traversal (`../`) or symlink escapes.
- Protected paths always reject writes with `PermissionError`: `.env*`, `.git/**`, `.github/workflows/**`, `pyproject.toml`, `uv.lock`, `.issue-resolver.yml`, `.issue-resolver.yaml`, plus any repo-configured `extra_protected_paths` globs/prefixes.
- Supports per-repo policy overrides loaded from `.issue-resolver.yml` (`test_command`, `lint_command`, `extra_protected_paths`, `max_diff_lines`, `custom_instructions`). Custom commands execute via `create_subprocess_exec` (never `shell=True`).
- `apply_search_replace` fails fast on 0 or >1 matches and writes atomically (`tempfile.mkstemp` + `os.replace`).
- `create_test_file` enforces `tests/*.py` and AST validation via `ast.parse`.
- `get_git_diff` lets the agent inspect its cumulative diff against `HEAD` (plus newly created untracked files, excluding transient caches) and path-jails any optional `file_path` filter.

### Webhook Authentication, Authorization, Concurrency & Metrics (`app/main.py`, `app/metrics.py`)

- `POST /webhook/github` verifies `X-Hub-Signature-256` with `hmac.compare_digest` before routing `issues` or `pull_request_review` payloads.
- `is_authorized_trigger()` enforces `ALLOWED_TRIGGER_ASSOCIATIONS` (default `OWNER,MEMBER,COLLABORATOR`) and optional `ALLOWED_TRIGGER_USERS` (while allowing automated bots on `pull_request_review` and repo owners applying labels), protecting public repositories from unauthorized LLM spend. `issue-resolve.yml` mirrors this actor guard in GitHub Actions.
- `JobCoordinator` tracks active job keys (`issue:{owner}/{repo}#{num}`, `pr:{owner}/{repo}#{num}`) to drop duplicate bursts cleanly (`{"status": "duplicate"}`), serializes branch operations via per-branch `asyncio.Lock`s, and guarantees lock/key release in `finally:` blocks even on unhandled exceptions.
- `app/metrics.py` persists every completed run to a JSONL audit log (`AUDIT_LOG_PATH`) and exposes aggregated KPIs (`success_rate`, `total_tokens`, `avg_tokens_per_run`, `avg_elapsed_seconds`, `recent_runs`) via `GET /metrics`.
- GitHub Actions workflows (`ci.yml`, `issue-resolve.yml`, `address-audit.yml`) define explicit `concurrency:` groups to prevent overlapping runs.

---

## 4. SSE-Enabled LLM Client (`app/llm_client.py`)

- Wraps `AsyncOpenAI(..., max_retries=0)` with custom jittered exponential backoff honoring `Retry-After` headers on `429`, `5xx`, connection, and timeout errors (aligned with `Autonomous_PR_Auditor`).
- Reassembles multi-chunk SSE `delta.tool_calls` (by index), `delta.content`, `reasoning_content` (preserved in multi-turn assistant messages), and `usage`.
- Extracts structured JSON via line-anchored reverse fenced-block scanning (matching only ```` ```json ```` or untagged ```` ``` ```` blocks so trailing ```` ```python ```` snippets cannot hijack parsing) + `json.JSONDecoder().raw_decode` with 1 automatic format-repair retry.
- Uses concrete JSON instance field templates (instead of raw JSON Schema objects) alongside `response_format={"type": "json_object"}` (with automatic `BadRequestError` fallback) on final synthesis and repair turns so 35B models like `ornith-1.5-35b` never echo a schema wrapper instead of an instance.
- Allows `max_iterations` tool-calling turns followed by a dedicated final synthesis turn (`range(max_iterations + 1)`) so the agent never runs out of turns right after running `run_pytest`.

---

## 5. Pydantic v2 Schemas (`app/schemas.py`)

- `IssueContext`: Normalized issue metadata (`owner`, `repo`, `issue_number`, `title`, `body`, `comments`, `labels`).
- `InlineReviewComment`: Single inline PR audit comment (`comment_id`, `path`, `line`, `body`, `author`).
- `PRReviewContext`: Full PR review payload (`owner`, `repo`, `pr_number`, `head_branch`, `base_branch`, `pr_title`, `pr_body`, `review_id`, `review_state`, `review_summary`, `inline_comments`, `existing_agent_push_count`).
- `ReproductionResult` & `PatchOutcome`: Structured outputs for Stage 1 and Stage 2 / Review-Fix.
- `VerificationGateReport`: Deterministic verification gate report.
- `ResolutionResult`: Unified end-to-end outcome (`mode: Literal["issue_solve", "review_fix"]`, `target_number`, `success`, `branch_name`, `trace_id`, `pr_url`, stage outputs, and telemetry).
