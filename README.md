# Autonomous Issue-to-PR Resolver

A production-grade, local-first **Autonomous Issue-to-PR Resolver** built in Python 3.12+ with `uv`, FastAPI, Pydantic v2, isolated `git worktree` sandboxes, first-class **Spark by Elenjical (`ornith-1.5-35b`)** support, and a strict programmatic test-driven verification gate before opening GitHub Pull Requests.

---

## Why This Exists

Most coding agents edit your live checkout directly and open PRs based on optimistic self-reports. This resolver enforces a disciplined, verifiable engineering loop:

1. **Isolated Sandboxing**: Every run executes inside a dedicated temporary `git worktree` (`fix/issue-<num>`) with `.venv` symlinked for instant `pytest`/`ruff` execution and guaranteed cleanup—even on crashes.
2. **Test-First Reproduction**: The agent must first write a minimal pytest reproduction test under `tests/` and programmatically confirm it **fails** on the base branch before touching any source code.
3. **Immutable Repro Test**: Once confirmed failing, the reproduction test is locked read-only so the agent cannot weaken or delete assertions while patching.
4. **Hard Programmatic Verification Gate**: Python—never the LLM—runs `pytest <repro_test>`, the full `pytest` suite, `ruff check .`, diff-size checks (`<= MAX_DIFF_LINES`), protected-file checks, and AST `assert` checks before allowing a push or PR.
5. **Transparent Outcomes**: Passing fixes push `fix/issue-<num>` and open a PR with `Closes #<num>`, root cause analysis, and telemetry. Blocked runs post a transparent diagnostic comment on the issue explaining why no PR was opened.

```mermaid
flowchart LR
    A["GitHub Issue (label: agent-fix)<br/>or CLI / Webhook"] --> B["WorktreeSandbox<br/>(fix/issue-N + .venv symlink)"]
    B --> C["Stage 1: Reproduce & Localize<br/>Write failing test in tests/"]
    C -->|"Fails on base"| D["Stage 2: Patch & Iterate<br/>Repro test locked read-only"]
    C -->|"Cannot reproduce"| X["Abort & Post Diagnostic Comment"]
    D --> E["Stage 3: Programmatic Verification Gate<br/>pytest + ruff + diff size + protected files + AST asserts"]
    E -->|"All checks pass"| F["Stage 4: Commit, Push & Open PR<br/>Closes #N + Telemetry"]
    E -->|"Any check fails"| X
```

---

## Documentation

| Guide | What It Covers |
| --- | --- |
| **[Usage Guide](docs/USAGE.md)** | Local CLI (`solve`, `local-bug`), GitHub Actions (`agent-fix` label), FastAPI webhook server, and troubleshooting |
| **[Configuration Reference](docs/CONFIGURATION.md)** | All environment variables, Spark by Elenjical auto-detection, OpenAI/Gemini/Groq setup, and tuning limits |
| **[Architecture & Security](docs/ARCHITECTURE.md)** | 3-stage state machine, path-jailed tools, protected paths, SSE streaming reassembly, and Pydantic v2 schemas |

---

## Quickstart

### Prerequisites

- Python **3.12+**
- [`uv`](https://docs.astral.sh/uv/) package manager
- `git` (and optionally `rg` / ripgrep for faster symbol search; a portable fallback is built in)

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

Edit `.env` with your LLM credentials (and `GITHUB_TOKEN` when fetching/opening GitHub PRs).

**Spark by Elenjical (Zero-Config Auto-Detection):**

```env
ELENJICAL_API_KEY=ej_your_spark_api_key
GITHUB_TOKEN=ghp_your_github_token
```

Setting an `ej_` key (or `ELENJICAL_API_KEY` / `SPARK_API_KEY` / Spark URL / `ornith*` model) automatically configures:
- Provider: `spark`
- Base URL: `https://appproxyspark-elenjicalsolutions.msappproxy.net/v1`
- Model: `ornith-1.5-35b`
- Streaming: enabled (`LLM_STREAM=auto` → `True`)
- Telemetry headers: `X-Elenjical-Client`, `X-Elenjical-Prompt`, `X-Elenjical-Prompt-Version`, `X-Elenjical-Trace`

See [docs/CONFIGURATION.md](docs/CONFIGURATION.md) for OpenAI, Gemini, Groq, and all tuning options.

### 3. Run the Product

**Option A — Local CLI (GitHub Issue):**

```bash
# Dry-run: reproduce -> patch -> verify without pushing or opening a PR
uv run python cli.py solve --issue 42 --dry-run

# Full run: push fix/issue-42 and open a PR if all verification gates pass
uv run python cli.py solve --issue 42
```

**Option B — Local CLI (Ad-Hoc Bug, No GitHub Issue Needed):**

```bash
uv run python cli.py local-bug \
  --title "Handle zero divisor in divide()" \
  --description "calc.divide(10, 0) raises ZeroDivisionError instead of ValueError('Cannot divide by zero')."
```

**Option C — FastAPI Webhook Server:**

```bash
uv run uvicorn app.main:app --host 0.0.0.0 --port 8000
```

- `GET /health` → `{"status": "ok"}`
- `POST /webhook/github` → Verifies `X-Hub-Signature-256`, listens for `issues` (`action == "labeled"`, `label.name == "agent-fix"`), queues resolution via `BackgroundTasks`, and returns `202 Accepted`.

**Option D — GitHub Actions (Automatic on `agent-fix` Label):**

Add the `agent-fix` label to any issue in this repository once your LLM secret (`ELENJICAL_API_KEY` or `LLM_API_KEY`) is configured in **Settings → Secrets and variables → Actions**. See [docs/USAGE.md](docs/USAGE.md#3-github-actions-workflow-agent-fix-label).

---

## Project Layout

```text
.
├── .env.example
├── .github/
│   └── workflows/
│       └── issue-resolve.yml    # Triggered when an issue is labeled `agent-fix`
├── app/
│   ├── __init__.py
│   ├── config.py                # Pydantic BaseSettings + Spark auto-detection
│   ├── schemas.py               # Strict Pydantic v2 models
│   ├── sandbox.py               # Async git worktree lifecycle & branch manager
│   ├── tools.py                 # Path-jailed read/search/patch + pytest/ruff tools
│   ├── llm_client.py            # Async SSE tool-calling client + Spark headers
│   ├── resolver.py              # 3-stage Reproduce -> Patch -> Verify state machine
│   ├── github_client.py         # GitHub REST client for issues, PRs, comments
│   └── main.py                  # FastAPI webhook server with HMAC verification
├── cli.py                       # Typer + Rich CLI (`solve`, `local-bug`)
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

Run the test suite and linter locally before pushing changes:

```bash
uv run pytest -v
uv run ruff check .
```

### Documentation Policy

Whenever behavior, configuration, CLI options, endpoints, or workflows change, update **all** affected documentation in `README.md` and `docs/` (`USAGE.md`, `CONFIGURATION.md`, `ARCHITECTURE.md`) in the same commit.
