# Autonomous Issue-to-PR Resolver

A production-grade, local-first **Autonomous Issue-to-PR Resolver** built in Python 3.12+ with `uv`, FastAPI, Pydantic v2, isolated `git worktree` sandboxes, first-class **Spark by Elenjical (`ornith-1.5-35b`)** support, a strict test-driven verification gate, and a native **Maker-Checker integration bridge** with [`Autonomous_PR_Auditor`](https://github.com/UziB26/Autonomous_PR_Auditor).

---

## Why This Exists

Most coding agents edit your live checkout directly and open PRs based on optimistic self-reports. This resolver pairs a strict engineering loop (**Maker**) with automated adversarial review (**Checker**):

1. **Isolated Sandboxing**: Every run executes inside a dedicated temporary `git worktree` (new `fix/issue-<num>` branch or existing PR branch via `checkout_existing_branch=True`) with `.venv` symlinked for instant `pytest`/`ruff` execution and guaranteed cleanup—even on crashes.
2. **Test-First Reproduction**: In `solve` mode, the agent must first write a minimal pytest reproduction test under `tests/` and programmatically confirm it **fails** on the base branch before touching any source code.
3. **Immutable Repro Test**: Once confirmed failing, the reproduction test is locked read-only so the agent cannot weaken or delete assertions while patching.
4. **Hard Programmatic Verification Gate + Automatic Self-Heal**: Python—never the LLM—runs `pytest <repro_test>`, the full `pytest` suite, `ruff check .`, diff-size checks (`<= MAX_DIFF_LINES`), protected-file checks, and AST `assert` checks. If a minor lint or test check fails, the resolver feeds exact diagnostics back to the agent for up to `MAX_SELF_HEAL_ATTEMPTS` (default `1`) bounded self-heal pass and re-verifies independently before allowing any push or PR.
5. **Maker-Checker Bridge (`Autonomous_PR_Auditor`)**:
   - PRs are opened using `RESOLVER_GITHUB_TOKEN` (PAT/App token) and labeled `agent-pr` (`AUDITOR_PR_LABEL`), triggering `Autonomous_PR_Auditor` automatically.
   - When `Autonomous_PR_Auditor` submits `changes_requested` (or its 422 `COMMENT` fallback containing `**Verdict:** CHANGES REQUESTED`), `address-audit.yml` or `/webhook/github` runs `address-review` to check out the PR branch, fix inline audit findings, re-verify, push with `[agent-review-fix]`, and reply to inline review threads.
   - A hard **`MAX_REVIEW_ROUNDS`** (default `2`) circuit breaker prevents infinite Resolver ↔ Auditor ping-pong loops and escalates to a human maintainer if exceeded.

```mermaid
flowchart LR
    A["GitHub Issue<br/>(label: agent-fix)"] --> B["WorktreeSandbox<br/>(fix/issue-N)"]
    B --> C["Stage 1: Reproduce<br/>Failing test in tests/"]
    C -->|"Fails on base"| D["Stage 2: Patch<br/>Repro test locked"]
    C -->|"Cannot reproduce"| X["Abort & Comment"]
    D --> E["Stage 3: Verification Gate<br/>pytest + ruff + diff + protected files"]
    E -->|"Pass"| F["Push via RESOLVER_GITHUB_TOKEN<br/>Open PR (label: agent-pr)"]
    E -->|"Fail"| X
    F --> G["Autonomous_PR_Auditor<br/>(Checker)"]
    G -->|"APPROVE"| H["Ready to Merge"]
    G -->|"CHANGES REQUESTED"| I{"Rounds < MAX_REVIEW_ROUNDS?"}
    I -->|"Yes"| J["address-review<br/>Checkout PR branch -> Fix -> Gate -> Push & Reply"]
    J --> G
    I -->|"No (Circuit Breaker)"| K["Escalate to Human Maintainer"]
```

---

## Documentation

| Guide | What It Covers |
| --- | --- |
| **[Usage Guide](docs/USAGE.md)** | Local CLI (`solve`, `address-review`, `local-bug`), GitHub Actions (`issue-resolve.yml` & `address-audit.yml`), FastAPI webhooks, Maker-Checker setup, and troubleshooting |
| **[Configuration Reference](docs/CONFIGURATION.md)** | All environment variables including `RESOLVER_GITHUB_TOKEN`, `TARGET_ISSUE_LABEL`, `AUDITOR_PR_LABEL`, `MAX_REVIEW_ROUNDS`, Spark auto-detection, and OpenAI/Gemini/Groq setup |
| **[Architecture & Security](docs/ARCHITECTURE.md)** | 3-stage state machine, Maker-Checker review-fix loop & circuit breaker, dual-mode `WorktreeSandbox`, path-jailed tools, Spark SSE streaming, and Pydantic v2 schemas |

---

## Quickstart

### Prerequisites

- Python **3.12+**
- [`uv`](https://docs.astral.sh/uv/) package manager
- `git` (and optionally `rg` / ripgrep; a portable search fallback is built in)

### 1. Clone and Install

```bash
git clone https://github.com/UziB26/autonomous-issue-to-pr-resolver.git
cd autonomous-issue-to-pr-resolver
uv sync
```

### 2. Configure Environment

```bash
cp .env.example .env
```

**Spark by Elenjical (Zero-Config Auto-Detection):**

```env
ELENJICAL_API_KEY=ej_your_spark_api_key
GITHUB_TOKEN=ghp_your_github_token
RESOLVER_GITHUB_TOKEN=ghp_your_pat_for_downstream_auditor_triggers
```

Setting an `ej_` key (or `ELENJICAL_API_KEY` / `SPARK_API_KEY` / `ELENJICAL_API_URL` / Spark URL / `ornith*` or `elenjical/*` model) automatically configures:
- Provider: `spark`
- Base URL: `https://appproxyspark-elenjicalsolutions.msappproxy.net/v1`
- Model: `ornith-1.5-35b` (`elenjical/` prefix stripped automatically)
- Streaming: enabled (`LLM_STREAM=auto` → `True`)
- Telemetry headers: `X-Elenjical-Client`, `X-Elenjical-Prompt`, `X-Elenjical-Prompt-Version`, `X-Elenjical-Trace`

See [docs/CONFIGURATION.md](docs/CONFIGURATION.md) for all providers and bridge settings.

### 3. Run the Product

**Option A — CLI: Solve a GitHub Issue (`solve`):**

```bash
# Dry-run: reproduce -> patch -> verify without pushing or opening a PR
uv run python cli.py solve --issue 42 --dry-run

# Full run: push fix/issue-42 and open a PR labeled `agent-pr`
uv run python cli.py solve --issue 42
```

**Option B — CLI: Address `Autonomous_PR_Auditor` Review Feedback (`address-review`):**

```bash
# Dry-run against the latest CHANGES_REQUESTED review on PR #19
uv run python cli.py address-review --pr 19 --dry-run

# Fix inline findings, verify, push `[agent-review-fix]`, and reply to inline threads
uv run python cli.py address-review --pr 19 --review-id 501
```

**Option C — CLI: Local Ad-Hoc Bug (`local-bug`):**

```bash
uv run python cli.py local-bug \
  --title "Handle zero divisor in divide()" \
  --description "calc.divide(10, 0) raises ZeroDivisionError instead of ValueError('Cannot divide by zero')."
```

**Option D — FastAPI Webhook Server:**

```bash
uv run uvicorn app.main:app --host 0.0.0.0 --port 8000
```

- `GET /health` → `{"status": "ok"}`
- `GET /metrics` → Aggregated solve-rate, token spend, latency, and recent run KPIs from the JSONL audit log (`AUDIT_LOG_PATH`)
- `POST /webhook/github` → Verifies `X-Hub-Signature-256`, enforces trigger authorization (`ALLOWED_TRIGGER_ASSOCIATIONS` / `ALLOWED_TRIGGER_USERS`), deduplicates in-flight jobs, and handles both:
  - `issues` (`action == "labeled"`, `label.name == TARGET_ISSUE_LABEL`) → queues `resolve_issue`
  - `pull_request_review` (`action == "submitted"`, `changes_requested` / auditor fallback on `AUDITOR_PR_LABEL` PRs) → queues `address_pr_review`

**Option E — GitHub Actions (CI + Maker-Checker Automation):**

1. [`.github/workflows/ci.yml`](.github/workflows/ci.yml): Runs `ruff check .` and `pytest -v` on every push to `main` and every Pull Request.
2. [`.github/workflows/issue-resolve.yml`](.github/workflows/issue-resolve.yml): Triggers on `issues: [labeled]` (`agent-fix`) with per-issue concurrency serialization.
3. [`.github/workflows/address-audit.yml`](.github/workflows/address-audit.yml): Triggers on `pull_request_review: [submitted]` (`changes_requested`) for `agent-pr` / `fix/issue-*` PRs with per-PR concurrency serialization.

---

## Project Layout

```text
.
├── .env.example
├── .github/
│   └── workflows/
│       ├── ci.yml                  # Lint + pytest on every push to main & PR
│       ├── issue-resolve.yml       # Triggers on `issues: [labeled]` (`agent-fix`)
│       └── address-audit.yml       # Triggers on `pull_request_review: [submitted]`
├── app/
│   ├── __init__.py
│   ├── config.py                   # Pydantic BaseSettings + Spark auto-detection + bridge settings
│   ├── schemas.py                  # Pydantic v2 models for issues, PR reviews, edits & verification
│   ├── sandbox.py                  # Async git worktree manager (new branch or existing PR branch)
│   ├── tools.py                    # Path-jailed read/search/patch + sandboxed pytest/ruff tools
│   ├── llm_client.py               # Async SSE tool-calling client + Spark headers + Retry-After
│   ├── metrics.py                  # Structured JSONL run audit log & KPI aggregation
│   ├── resolver.py                 # 3-stage Reproduce -> Patch -> Verify + Review-Fix loop
│   ├── github_client.py            # GitHub REST client (issues, PRs, inline comments, replies)
│   └── main.py                     # FastAPI server (`/health`, `/metrics`, `/webhook/github`)
├── cli.py                          # Typer + Rich CLI (`solve`, `address-review`, `local-bug`)
├── docs/
│   ├── ARCHITECTURE.md
│   ├── CONFIGURATION.md
│   └── USAGE.md
├── pyproject.toml
├── tests/
│   ├── test_sandbox.py
│   ├── test_tools.py
│   ├── test_llm_client.py
│   └── test_resolver.py
└── uv.lock
```

---

## Development & Verification

```bash
uv run pytest -v
uv run ruff check .
```

### Documentation Policy

Whenever behavior, configuration, CLI options, endpoints, schemas, or workflows change, update **all** affected documentation in `README.md` and `docs/` (`USAGE.md`, `CONFIGURATION.md`, `ARCHITECTURE.md`) in the same commit.
