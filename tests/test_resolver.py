"""Tests for 3-stage resolver, Maker-Checker audit bridge, circuit breaker, and webhooks."""

from __future__ import annotations

import hashlib
import hmac
import json
import subprocess
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi.testclient import TestClient
from typer.testing import CliRunner

import cli as cli_module
from app.config import Settings, load_repo_policy
from app.github_client import AGENT_REVIEW_FIX_MARKER, GitHubClient, GitHubClientError
from app.llm_client import LLMResponse, ToolCall
from app.main import (
    _handle_labeled_issue,
    coordinator,
    is_authorized_trigger,
    verify_github_signature,
)
from app.main import app as fastapi_app
from app.metrics import summarize_metrics
from app.resolver import address_pr_review, extract_trace_id, resolve_issue, verify_worktree
from app.sandbox import WorktreeSandbox
from app.schemas import InlineReviewComment, IssueContext, PRReviewContext, ResolutionResult
from app.tools import SandboxToolRegistry

PROJECT_VENV = Path(__file__).resolve().parent.parent / ".venv"


def _create_buggy_repo(tmp_path: Path) -> Path:
    """Create a real git repo with a buggy calculator module and symlinked project .venv."""
    repo_dir = tmp_path / "buggy-repo"
    repo_dir.mkdir()
    subprocess.run(["git", "init"], cwd=repo_dir, check=True, capture_output=True)
    subprocess.run(
        ["git", "config", "user.email", "ci@example.com"],
        cwd=repo_dir,
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "config", "user.name", "CI Bot"],
        cwd=repo_dir,
        check=True,
        capture_output=True,
    )
    (repo_dir / "calc.py").write_text(
        "def divide(a: float, b: float) -> float:\n"
        "    return a / b\n",
        encoding="utf-8",
    )
    (repo_dir / "tests").mkdir()
    (repo_dir / "tests" / "test_calc.py").write_text(
        "from calc import divide\n\n\n"
        "def test_divide_basic() -> None:\n"
        "    assert divide(10, 2) == 5.0\n",
        encoding="utf-8",
    )
    (repo_dir / "pyproject.toml").write_text(
        '[tool.pytest.ini_options]\npythonpath = ["."]\n',
        encoding="utf-8",
    )
    subprocess.run(["git", "add", "."], cwd=repo_dir, check=True, capture_output=True)
    subprocess.run(
        ["git", "commit", "-m", "Initial buggy commit"],
        cwd=repo_dir,
        check=True,
        capture_output=True,
    )
    if PROJECT_VENV.exists():
        (repo_dir / ".venv").symlink_to(PROJECT_VENV)
    return repo_dir


class ScriptedLLMClient:
    """Deterministic fake AsyncLLMClient that returns scripted tool calls and responses."""

    def __init__(self, script: list[LLMResponse]) -> None:
        self._script = list(script)
        self.calls: list[str] = []
        self.trace_ids: list[str] = []
        self.seen_messages: list[list[dict[str, Any]]] = []

    async def chat_completion(
        self,
        messages: list[dict[str, Any]],
        *,
        stage: str,
        trace_id: str,
        tools: list[dict[str, Any]] | None = None,
        tool_choice: str | dict[str, Any] | None = None,
        response_format: dict[str, Any] | None = None,
        stream: bool | None = None,
    ) -> LLMResponse:
        self.calls.append(stage)
        self.trace_ids.append(trace_id)
        self.seen_messages.append([dict(m) for m in messages])
        return self._script.pop(0)

    async def parse_structured(
        self,
        content: str,
        response_model: Any,
        *,
        messages: list[dict[str, Any]],
        stage: str,
        trace_id: str,
    ) -> tuple[Any, int]:
        from app.llm_client import extract_json_payload

        return response_model.model_validate_json(extract_json_payload(content)), 0


def _repro_stage_responses() -> list[LLMResponse]:
    repro_code = (
        "import pytest\n\n"
        "from calc import divide\n\n\n"
        "def test_divide_by_zero_raises_value_error() -> None:\n"
        "    with pytest.raises(ValueError, match='zero'):\n"
        "        divide(10, 0)\n"
        "    assert divide(6, 3) == 2.0\n"
    )
    repro_json = json.dumps(
        {
            "root_cause_summary": (
                "divide() raises ZeroDivisionError instead of ValueError on b == 0"
            ),
            "target_files": ["calc.py"],
            "repro_test_file": "tests/test_repro_issue_7.py",
            "repro_test_name": "test_divide_by_zero_raises_value_error",
            "confirmed_failing_on_base": True,
            "failure_output_excerpt": "ZeroDivisionError: division by zero",
        }
    )
    return [
        LLMResponse(
            tool_calls=[
                ToolCall(
                    id="c1",
                    name="create_test_file",
                    arguments=json.dumps(
                        {"file_path": "tests/test_repro_issue_7.py", "content": repro_code}
                    ),
                ),
                ToolCall(
                    id="c2",
                    name="run_pytest",
                    arguments=json.dumps({"test_target": "tests/test_repro_issue_7.py"}),
                ),
            ],
            total_tokens=100,
        ),
        LLMResponse(content=f"```json\n{repro_json}\n```", total_tokens=50),
    ]


def _make_settings(
    repo_dir: Path,
    tmp_path: Path,
    max_diff_lines: int = 300,
    max_review_rounds: int = 2,
    max_self_heal_attempts: int = 0,
) -> Settings:
    return Settings(
        _env_file=None,  # type: ignore[call-arg]
        LLM_PROVIDER="openai",
        LLM_API_KEY="sk-test",
        LLM_MODEL="gpt-4o",
        REPO_ROOT=repo_dir,
        WORKTREE_BASE_DIR=tmp_path / "worktrees",
        AUDIT_LOG_PATH=tmp_path / "runs.jsonl",
        MAX_REPRO_ITERATIONS=4,
        MAX_PATCH_ITERATIONS=4,
        MAX_SELF_HEAL_ATTEMPTS=max_self_heal_attempts,
        MAX_DIFF_LINES=max_diff_lines,
        MAX_REVIEW_ROUNDS=max_review_rounds,
        TEST_TIMEOUT_SECONDS=30,
    )


def _sample_issue() -> IssueContext:
    return IssueContext(
        owner="acme",
        repo="buggy-repo",
        issue_number=7,
        title="divide() should raise ValueError when dividing by zero",
        body=(
            "Currently divide(10, 0) raises ZeroDivisionError instead of "
            "ValueError('Cannot divide by zero')."
        ),
    )


async def test_verification_gate_blocks_pr_when_ruff_fails(tmp_path: Path) -> None:
    repo_dir = _create_buggy_repo(tmp_path)
    settings = _make_settings(repo_dir, tmp_path)

    patch_json = json.dumps(
        {
            "fix_summary": "Guard against zero divisor",
            "modified_files": ["calc.py"],
            "root_cause_explanation": "Missing zero check",
            "verification_notes": "Claimed clean",
        }
    )
    script = [
        *_repro_stage_responses(),
        LLMResponse(
            tool_calls=[
                ToolCall(
                    id="c3",
                    name="apply_search_replace",
                    arguments=json.dumps(
                        {
                            "file_path": "calc.py",
                            "old_str": "def divide(a: float, b: float) -> float:\n    return a / b",
                            "new_str": (
                                "import os\n\n\n"
                                "def divide(a: float, b: float) -> float:\n"
                                "    if b == 0:\n"
                                "        raise ValueError('Cannot divide by zero')\n"
                                "    return a / b"
                            ),
                        }
                    ),
                )
            ],
            total_tokens=90,
        ),
        LLMResponse(content=f"```json\n{patch_json}\n```", total_tokens=40),
    ]

    gh_mock = AsyncMock()
    result = await resolve_issue(
        _sample_issue(),
        settings,
        dry_run=False,
        llm_client=ScriptedLLMClient(script),  # type: ignore[arg-type]
        github_client=gh_mock,
    )

    assert result.mode == "issue_solve"
    assert result.target_number == 7
    assert result.success is False
    assert result.pr_url is None
    assert result.verification is not None
    assert result.verification.repro_test_passed is True
    assert result.verification.full_suite_passed is True
    assert result.verification.ruff_clean is False
    assert result.verification.passed is False
    assert any("Ruff" in reason for reason in result.verification.failure_reasons)

    gh_mock.create_pull_request.assert_not_called()
    gh_mock.post_issue_comment.assert_awaited_once()


async def test_verification_gate_blocks_pr_when_diff_exceeds_max_lines(tmp_path: Path) -> None:
    repo_dir = _create_buggy_repo(tmp_path)
    settings = _make_settings(repo_dir, tmp_path, max_diff_lines=5)

    patch_json = json.dumps(
        {
            "fix_summary": "Guard against zero divisor",
            "modified_files": ["calc.py"],
            "root_cause_explanation": "Missing zero check",
            "verification_notes": "Clean",
        }
    )
    script = [
        *_repro_stage_responses(),
        LLMResponse(
            tool_calls=[
                ToolCall(
                    id="c3",
                    name="apply_search_replace",
                    arguments=json.dumps(
                        {
                            "file_path": "calc.py",
                            "old_str": "def divide(a: float, b: float) -> float:\n    return a / b",
                            "new_str": (
                                "def divide(a: float, b: float) -> float:\n"
                                "    if b == 0:\n"
                                "        raise ValueError('Cannot divide by zero')\n"
                                "    return a / b"
                            ),
                        }
                    ),
                )
            ],
            total_tokens=80,
        ),
        LLMResponse(content=f"```json\n{patch_json}\n```", total_tokens=30),
    ]

    gh_mock = AsyncMock()
    result = await resolve_issue(
        _sample_issue(),
        settings,
        dry_run=False,
        llm_client=ScriptedLLMClient(script),  # type: ignore[arg-type]
        github_client=gh_mock,
    )

    assert result.success is False
    assert result.pr_url is None
    assert result.verification is not None
    assert result.verification.repro_test_passed is True
    assert result.verification.ruff_clean is True
    assert result.verification.diff_line_count > 5
    assert result.verification.passed is False
    assert any("Diff too large" in r for r in result.verification.failure_reasons)
    gh_mock.create_pull_request.assert_not_called()


async def test_verification_gate_blocks_pr_when_repro_test_still_fails(tmp_path: Path) -> None:
    repo_dir = _create_buggy_repo(tmp_path)
    settings = _make_settings(repo_dir, tmp_path)

    patch_json = json.dumps(
        {
            "fix_summary": "Added comment",
            "modified_files": ["calc.py"],
            "root_cause_explanation": "Incomplete",
            "verification_notes": "False self-report",
        }
    )
    script = [
        *_repro_stage_responses(),
        LLMResponse(
            tool_calls=[
                ToolCall(
                    id="c3",
                    name="apply_search_replace",
                    arguments=json.dumps(
                        {
                            "file_path": "calc.py",
                            "old_str": "return a / b",
                            "new_str": "# still buggy\n    return a / b",
                        }
                    ),
                )
            ],
            total_tokens=70,
        ),
        LLMResponse(content=f"```json\n{patch_json}\n```", total_tokens=30),
    ]

    gh_mock = AsyncMock()
    result = await resolve_issue(
        _sample_issue(),
        settings,
        dry_run=False,
        llm_client=ScriptedLLMClient(script),  # type: ignore[arg-type]
        github_client=gh_mock,
    )

    assert result.success is False
    assert result.pr_url is None
    assert result.verification is not None
    assert result.verification.repro_test_passed is False
    assert result.verification.full_suite_passed is False
    assert result.verification.passed is False
    gh_mock.create_pull_request.assert_not_called()
    gh_mock.post_issue_comment.assert_awaited_once()


async def test_end_to_end_happy_path_dry_run_passes_gate(tmp_path: Path) -> None:
    repo_dir = _create_buggy_repo(tmp_path)
    settings = _make_settings(repo_dir, tmp_path)

    patch_json = json.dumps(
        {
            "fix_summary": "Raise ValueError when divisor is zero",
            "modified_files": ["calc.py"],
            "root_cause_explanation": "divide() did not guard against b == 0",
            "verification_notes": "pytest and ruff passed",
        }
    )
    script = [
        *_repro_stage_responses(),
        LLMResponse(
            tool_calls=[
                ToolCall(
                    id="c3",
                    name="apply_search_replace",
                    arguments=json.dumps(
                        {
                            "file_path": "calc.py",
                            "old_str": "def divide(a: float, b: float) -> float:\n    return a / b",
                            "new_str": (
                                "def divide(a: float, b: float) -> float:\n"
                                "    if b == 0:\n"
                                "        raise ValueError('Cannot divide by zero')\n"
                                "    return a / b"
                            ),
                        }
                    ),
                )
            ],
            total_tokens=85,
        ),
        LLMResponse(content=f"```json\n{patch_json}\n```", total_tokens=45),
    ]

    result = await resolve_issue(
        _sample_issue(),
        settings,
        dry_run=True,
        llm_client=ScriptedLLMClient(script),  # type: ignore[arg-type]
    )

    assert result.mode == "issue_solve"
    assert result.target_number == 7
    assert result.success is True
    assert result.branch_name == "fix/issue-7"
    assert result.verification is not None
    assert result.verification.passed is True
    assert result.total_tokens == 280
    assert result.tool_calls_count == 3


async def test_address_pr_review_happy_path_commits_pushes_and_replies(tmp_path: Path) -> None:
    bare_origin = tmp_path / "origin.git"
    subprocess.run(["git", "init", "--bare", str(bare_origin)], check=True, capture_output=True)

    repo_dir = _create_buggy_repo(tmp_path)
    subprocess.run(
        ["git", "remote", "add", "origin", str(bare_origin)],
        cwd=repo_dir,
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "checkout", "-b", "fix/issue-7"],
        cwd=repo_dir,
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "push", "-u", "origin", "fix/issue-7"],
        cwd=repo_dir,
        check=True,
        capture_output=True,
    )
    subprocess.run(["git", "checkout", "-"], cwd=repo_dir, check=True, capture_output=True)

    settings = _make_settings(repo_dir, tmp_path)
    review_ctx = PRReviewContext(
        owner="UziB26",
        repo="buggy-repo",
        pr_number=19,
        head_branch="fix/issue-7",
        base_branch="main",
        pr_title="fix: guard divide by zero (#7)",
        pr_body="Closes #7",
        review_id=501,
        review_state="changes_requested",
        review_summary="**Verdict:** CHANGES REQUESTED\n\nHandle b == 0 cleanly.",
        inline_comments=[
            InlineReviewComment(
                comment_id=9001,
                path="calc.py",
                line=2,
                body=(
                    "**[HIGH]** `logic` — Unchecked zero divisor *(confidence: 95%)*\n\n"
                    "<!-- pr-auditor:category=logic;fp=abcd1234ef567890 -->"
                ),
                author="github-actions[bot]",
            )
        ],
        existing_agent_push_count=0,
    )

    patch_json = json.dumps(
        {
            "fix_summary": "Added zero-divisor guard per PR audit finding",
            "modified_files": ["calc.py"],
            "root_cause_explanation": "divide() lacked b == 0 guard",
            "verification_notes": "pytest and ruff passed",
        }
    )
    script = [
        LLMResponse(
            tool_calls=[
                ToolCall(
                    id="rf1",
                    name="apply_search_replace",
                    arguments=json.dumps(
                        {
                            "file_path": "calc.py",
                            "old_str": "def divide(a: float, b: float) -> float:\n    return a / b",
                            "new_str": (
                                "def divide(a: float, b: float) -> float:\n"
                                "    if b == 0:\n"
                                "        raise ValueError('Cannot divide by zero')\n"
                                "    return a / b"
                            ),
                        }
                    ),
                )
            ],
            total_tokens=110,
        ),
        LLMResponse(content=f"```json\n{patch_json}\n```", total_tokens=40),
    ]

    gh_mock = AsyncMock()
    result = await address_pr_review(
        review_ctx,
        settings,
        dry_run=False,
        llm_client=ScriptedLLMClient(script),  # type: ignore[arg-type]
        github_client=gh_mock,
    )

    assert result.mode == "review_fix"
    assert result.target_number == 19
    assert result.success is True
    assert result.branch_name == "fix/issue-7"
    assert result.verification is not None
    assert result.verification.passed is True

    # Confirm commit pushed to origin with [agent-review-fix] marker
    head_msg = subprocess.run(
        ["git", "--git-dir", str(bare_origin), "log", "-1", "--pretty=%s", "fix/issue-7"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    assert AGENT_REVIEW_FIX_MARKER in head_msg

    gh_mock.reply_to_review_comment.assert_awaited_once()
    gh_mock.post_issue_comment.assert_awaited_once()


async def test_address_pr_review_circuit_breaker_halts_at_max_rounds(tmp_path: Path) -> None:
    repo_dir = _create_buggy_repo(tmp_path)
    settings = _make_settings(repo_dir, tmp_path, max_review_rounds=2)

    review_ctx = PRReviewContext(
        owner="UziB26",
        repo="buggy-repo",
        pr_number=19,
        head_branch="fix/issue-7",
        base_branch="main",
        pr_title="fix: guard divide by zero (#7)",
        pr_body="Closes #7",
        review_id=502,
        review_state="changes_requested",
        review_summary="**Verdict:** CHANGES REQUESTED",
        inline_comments=[],
        existing_agent_push_count=2,  # Already at MAX_REVIEW_ROUNDS!
    )

    llm = ScriptedLLMClient([])
    gh_mock = AsyncMock()
    result = await address_pr_review(
        review_ctx,
        settings,
        dry_run=False,
        llm_client=llm,  # type: ignore[arg-type]
        github_client=gh_mock,
    )

    assert result.mode == "review_fix"
    assert result.target_number == 19
    assert result.success is False
    assert llm.calls == []  # Zero LLM calls made!
    assert result.verification is not None
    assert any("Circuit breaker" in r for r in result.verification.failure_reasons)
    gh_mock.post_issue_comment.assert_awaited_once()


async def test_github_client_fetch_pr_review_context_parses_auditor_comments() -> None:
    def _handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/repos/UziB26/demo/pulls/15":
            return httpx.Response(
                200,
                json={
                    "number": 15,
                    "title": "fix: demo",
                    "body": "Closes #1",
                    "head": {"ref": "fix/issue-1"},
                    "base": {"ref": "main"},
                },
            )
        if path == "/repos/UziB26/demo/pulls/15/reviews":
            return httpx.Response(
                200,
                json=[
                    {
                        "id": 77,
                        "state": "COMMENTED",
                        "body": "**Verdict:** CHANGES REQUESTED\n\nFound 1 high issue.",
                    }
                ],
            )
        if path == "/repos/UziB26/demo/pulls/15/comments":
            return httpx.Response(
                200,
                json=[
                    {
                        "id": 801,
                        "pull_request_review_id": 77,
                        "path": "app/foo.py",
                        "line": 42,
                        "body": (
                            "**[HIGH]** `security` — Unsafe eval\n\n"
                            "<!-- pr-auditor:category=security;fp=1234567890abcdef -->"
                        ),
                        "user": {"login": "github-actions[bot]"},
                    }
                ],
            )
        if path == "/repos/UziB26/demo/pulls/15/commits":
            return httpx.Response(
                200,
                json=[
                    {"commit": {"message": "fix: resolve issue #1"}},
                    {"commit": {"message": "fix(review): address audit [agent-review-fix]"}},
                ],
            )
        return httpx.Response(404)

    gh = GitHubClient("tok", transport=httpx.MockTransport(_handler))
    ctx = await gh.fetch_pr_review_context("UziB26", "demo", 15)
    assert ctx.pr_number == 15
    assert ctx.head_branch == "fix/issue-1"
    assert ctx.review_id == 77
    assert ctx.existing_agent_push_count == 1
    assert len(ctx.inline_comments) == 1
    assert ctx.inline_comments[0].comment_id == 801
    assert ctx.inline_comments[0].path == "app/foo.py"
    assert ctx.inline_comments[0].line == 42


def test_webhook_hmac_issues_and_pull_request_review_routing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    coordinator.reset()
    secret = "super-secret-webhook-key"
    test_settings = Settings(
        _env_file=None,  # type: ignore[call-arg]
        GITHUB_WEBHOOK_SECRET=secret,
        TARGET_ISSUE_LABEL="agent-fix",
        AUDITOR_PR_LABEL="agent-pr",
    )
    monkeypatch.setattr("app.main.get_settings", lambda: test_settings)
    monkeypatch.setattr("app.main._handle_pr_review", AsyncMock())

    def _sign(body: bytes) -> str:
        return "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()

    payload = json.dumps({"action": "opened"}).encode("utf-8")
    assert verify_github_signature(payload, _sign(payload), secret) is True
    assert verify_github_signature(payload, "sha256=bad", secret) is False
    assert verify_github_signature(payload, None, secret) is False

    client = TestClient(fastapi_app)
    assert client.get("/health").json() == {"status": "ok"}

    # Invalid signature returns 401
    bad_resp = client.post(
        "/webhook/github",
        content=payload,
        headers={"X-GitHub-Event": "issues", "X-Hub-Signature-256": "sha256=invalid"},
    )
    assert bad_resp.status_code == 401

    # pull_request_review changes_requested on an `agent-pr` PR -> accepted!
    pr_review_payload = json.dumps(
        {
            "action": "submitted",
            "repository": {"name": "demo", "owner": {"login": "UziB26"}},
            "review": {
                "id": 99,
                "state": "changes_requested",
                "body": "**Verdict:** CHANGES REQUESTED",
            },
            "pull_request": {
                "number": 12,
                "title": "fix: bug",
                "body": "Closes #5",
                "head": {"ref": "fix/issue-5"},
                "base": {"ref": "main"},
                "labels": [{"name": "agent-pr"}],
            },
        }
    ).encode("utf-8")
    accepted = client.post(
        "/webhook/github",
        content=pr_review_payload,
        headers={
            "X-GitHub-Event": "pull_request_review",
            "X-Hub-Signature-256": _sign(pr_review_payload),
        },
    )
    assert accepted.status_code == 202
    assert accepted.json()["status"] == "accepted"
    assert accepted.json()["mode"] == "review_fix"

    # Non-agent PR review is ignored
    human_pr_payload = json.dumps(
        {
            "action": "submitted",
            "repository": {"name": "demo", "owner": {"login": "UziB26"}},
            "review": {"id": 100, "state": "changes_requested", "body": "Fix typo"},
            "pull_request": {
                "number": 13,
                "title": "feat: human PR",
                "head": {"ref": "feat/human-work"},
                "base": {"ref": "main"},
                "labels": [],
            },
        }
    ).encode("utf-8")
    ignored = client.post(
        "/webhook/github",
        content=human_pr_payload,
        headers={
            "X-GitHub-Event": "pull_request_review",
            "X-Hub-Signature-256": _sign(human_pr_payload),
        },
    )
    assert ignored.status_code == 202
    assert ignored.json()["status"] == "ignored"

    # pull_request_review COMMENT fallback (422) on fix/issue-* branch without agent-pr label -> 202
    fallback_review_payload = json.dumps(
        {
            "action": "submitted",
            "repository": {"name": "demo", "owner": {"login": "UziB26"}},
            "review": {
                "id": 101,
                "state": "commented",
                "body": "**Verdict:** CHANGES REQUESTED\n\nPlease guard None.",
            },
            "pull_request": {
                "number": 14,
                "title": "fix: guard none",
                "body": "Closes #9",
                "head": {"ref": "fix/issue-9"},
                "base": {"ref": "main"},
                "labels": [],
            },
        }
    ).encode("utf-8")
    fallback_resp = client.post(
        "/webhook/github",
        content=fallback_review_payload,
        headers={
            "X-GitHub-Event": "pull_request_review",
            "X-Hub-Signature-256": _sign(fallback_review_payload),
        },
    )
    assert fallback_resp.status_code == 202
    assert fallback_resp.json()["status"] == "accepted"
    assert fallback_resp.json()["mode"] == "review_fix"

    # Unknown event ignored, malformed issues payload -> 400
    push_resp = client.post(
        "/webhook/github",
        content=payload,
        headers={"X-GitHub-Event": "push", "X-Hub-Signature-256": _sign(payload)},
    )
    assert push_resp.json()["status"] == "ignored"

    bad_issue_payload = json.dumps(
        {
            "action": "labeled",
            "label": {"name": "agent-fix"},
            "repository": {"name": "demo", "owner": {"login": "UziB26"}},
            "issue": {"number": 0},
        }
    ).encode("utf-8")
    bad_issue_resp = client.post(
        "/webhook/github",
        content=bad_issue_payload,
        headers={
            "X-GitHub-Event": "issues",
            "X-Hub-Signature-256": _sign(bad_issue_payload),
        },
    )
    assert bad_issue_resp.status_code == 400

    # Missing webhook secret returns 500
    no_secret_settings = Settings(_env_file=None, GITHUB_WEBHOOK_SECRET="")  # type: ignore[call-arg]
    monkeypatch.setattr("app.main.get_settings", lambda: no_secret_settings)
    no_secret_resp = client.post(
        "/webhook/github",
        content=payload,
        headers={"X-GitHub-Event": "issues", "X-Hub-Signature-256": _sign(payload)},
    )
    assert no_secret_resp.status_code == 500
    coordinator.reset()


async def test_live_resolve_issue_pushes_branch_and_opens_agent_pr(tmp_path: Path) -> None:
    bare_origin = tmp_path / "origin.git"
    subprocess.run(["git", "init", "--bare", str(bare_origin)], check=True, capture_output=True)
    repo_dir = _create_buggy_repo(tmp_path)
    subprocess.run(
        ["git", "remote", "add", "origin", str(bare_origin)],
        cwd=repo_dir,
        check=True,
        capture_output=True,
    )
    settings = _make_settings(repo_dir, tmp_path)

    patch_json = json.dumps(
        {
            "fix_summary": "Raise ValueError on zero divisor",
            "modified_files": ["calc.py"],
            "root_cause_explanation": "divide() did not guard b == 0",
            "verification_notes": "All checks passed",
        }
    )
    # Stage 2 also tries to tamper with locked repro test first (must be blocked!), then fixes calc
    script = [
        *_repro_stage_responses(),
        LLMResponse(
            tool_calls=[
                ToolCall(
                    id="tamper",
                    name="apply_search_replace",
                    arguments=json.dumps(
                        {
                            "file_path": "tests/test_repro_issue_7.py",
                            "old_str": "divide(10, 0)",
                            "new_str": "divide(10, 2)",
                        }
                    ),
                ),
                ToolCall(
                    id="fix",
                    name="apply_search_replace",
                    arguments=json.dumps(
                        {
                            "file_path": "calc.py",
                            "old_str": "def divide(a: float, b: float) -> float:\n    return a / b",
                            "new_str": (
                                "def divide(a: float, b: float) -> float:\n"
                                "    if b == 0:\n"
                                "        raise ValueError('Cannot divide by zero')\n"
                                "    return a / b"
                            ),
                        }
                    ),
                ),
            ],
            total_tokens=95,
        ),
        LLMResponse(content=f"```json\n{patch_json}\n```", total_tokens=35),
    ]

    gh_mock = AsyncMock()
    gh_mock.get_default_branch.return_value = "main"
    gh_mock.create_pull_request.return_value = "https://github.com/acme/buggy-repo/pull/42"

    result = await resolve_issue(
        _sample_issue(),
        settings,
        dry_run=False,
        llm_client=ScriptedLLMClient(script),  # type: ignore[arg-type]
        github_client=gh_mock,
    )

    assert result.success is True
    assert result.pr_url == "https://github.com/acme/buggy-repo/pull/42"
    gh_mock.create_pull_request.assert_awaited_once()
    pr_kwargs = gh_mock.create_pull_request.call_args.kwargs
    assert pr_kwargs["labels"] == ["agent-pr"]
    assert pr_kwargs["head_branch"] == "fix/issue-7"
    assert "Closes #7" in pr_kwargs["body"]

    # Confirm fix/issue-7 exists on bare origin and does NOT contain .venv
    files_on_origin = subprocess.run(
        ["git", "--git-dir", str(bare_origin), "ls-tree", "-r", "--name-only", "fix/issue-7"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.splitlines()
    assert "calc.py" in files_on_origin
    assert "tests/test_repro_issue_7.py" in files_on_origin
    assert ".venv" not in files_on_origin


async def test_stage1_aborts_when_repro_passes_on_base_or_escapes_jail(tmp_path: Path) -> None:
    repo_dir = _create_buggy_repo(tmp_path)
    settings = _make_settings(repo_dir, tmp_path)

    # Case 1: Agent returns a path traversal repro_test_file -> clean abort, no unhandled error
    escape_json = json.dumps(
        {
            "root_cause_summary": "hallucinated",
            "target_files": ["calc.py"],
            "repro_test_file": "../outside.py",
            "repro_test_name": "test_escape",
            "confirmed_failing_on_base": True,
            "failure_output_excerpt": "fake",
        }
    )
    gh_mock = AsyncMock()
    res_escape = await resolve_issue(
        _sample_issue(),
        settings,
        dry_run=False,
        llm_client=ScriptedLLMClient([LLMResponse(content=escape_json, total_tokens=20)]),  # type: ignore[arg-type]
        github_client=gh_mock,
    )
    assert res_escape.success is False
    gh_mock.create_pull_request.assert_not_called()
    gh_mock.post_issue_comment.assert_awaited_once()

    # Case 2: Repro test actually PASSES on base (fails to reproduce bug) -> clean abort
    passing_test = (
        "from calc import divide\n\n\n"
        "def test_passes() -> None:\n"
        "    assert divide(4, 2) == 2.0\n"
    )
    passing_json = json.dumps(
        {
            "root_cause_summary": "wrong repro",
            "target_files": ["calc.py"],
            "repro_test_file": "tests/test_repro_bad.py",
            "repro_test_name": "test_passes",
            "confirmed_failing_on_base": True,
            "failure_output_excerpt": "claimed fail",
        }
    )
    script = [
        LLMResponse(
            tool_calls=[
                ToolCall(
                    id="c1",
                    name="create_test_file",
                    arguments=json.dumps(
                        {"file_path": "tests/test_repro_bad.py", "content": passing_test}
                    ),
                )
            ],
            total_tokens=20,
        ),
        LLMResponse(content=passing_json, total_tokens=20),
    ]
    res_pass = await resolve_issue(
        _sample_issue(),
        settings,
        dry_run=True,
        llm_client=ScriptedLLMClient(script),  # type: ignore[arg-type]
    )
    assert res_pass.success is False


async def test_verify_worktree_catches_gutted_test_protected_file_and_empty_diff(
    tmp_path: Path,
) -> None:
    repo_dir = _create_buggy_repo(tmp_path)
    sandbox = WorktreeSandbox(
        repo_root=repo_dir,
        worktree_base_dir=tmp_path / "worktrees",
        repo_name="buggy-repo",
        issue_number=88,
    )
    async with sandbox as wt_path:
        tools = SandboxToolRegistry(wt_path, test_timeout_seconds=30)

        # 1. Empty diff must fail verification
        report_empty = await verify_worktree(
            wt_path, sandbox, tools, repro_test_file=None, max_diff_lines=300
        )
        assert report_empty.passed is False
        assert any("empty" in r.lower() for r in report_empty.failure_reasons)

        # 2. Gutted reproduction test (no assert statements) + protected file edit
        (wt_path / "tests" / "test_gutted.py").write_text(
            "def test_gutted() -> None:\n    pass\n",
            encoding="utf-8",
        )
        (wt_path / "pyproject.toml").write_text(
            '[tool.pytest.ini_options]\npythonpath = ["."]\n# tampered\n',
            encoding="utf-8",
        )
        report_bad = await verify_worktree(
            wt_path,
            sandbox,
            tools,
            repro_test_file="tests/test_gutted.py",
            max_diff_lines=300,
        )
        assert report_bad.passed is False
        assert report_bad.repro_test_passed is False
        assert report_bad.protected_files_untouched is False
        assert any("assert" in r for r in report_bad.failure_reasons)
        assert any("Protected files" in r for r in report_bad.failure_reasons)


async def test_github_client_crud_and_error_handling() -> None:
    def _handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET" and request.url.path == "/repos/acme/app":
            return httpx.Response(200, json={"default_branch": "develop"})
        if request.method == "GET" and request.url.path == "/repos/acme/fail":
            return httpx.Response(404, text="not found")
        if request.method == "GET" and request.url.path == "/repos/acme/app/issues/5":
            return httpx.Response(
                200,
                json={"title": "Bug", "body": "Details", "labels": [{"name": "agent-fix"}]},
            )
        if request.method == "GET" and request.url.path == "/repos/acme/app/issues/5/comments":
            return httpx.Response(
                200,
                json=[{"user": {"login": "alice"}, "body": "Repro steps here"}],
            )
        if request.method == "POST" and request.url.path == "/repos/acme/app/pulls":
            return httpx.Response(
                201,
                json={"number": 10, "html_url": "https://github.com/acme/app/pull/10"},
            )
        if request.method == "GET" and request.url.path == "/repos/acme/app/pulls":
            return httpx.Response(200, json=[])
        if request.method == "POST" and request.url.path == "/repos/acme/app/issues/10/labels":
            return httpx.Response(403, text="forbidden label")
        if (
            request.method == "POST"
            and request.url.path == "/repos/acme/app/pulls/10/comments/99/replies"
        ):
            return httpx.Response(201, json={"html_url": "https://github.com/acme/app/pull/10#r1"})
        return httpx.Response(500, text="server boom")

    gh = GitHubClient("tok", transport=httpx.MockTransport(_handler))
    assert await gh.get_default_branch("acme", "app") == "develop"
    assert await gh.get_default_branch("acme", "fail") == "main"

    issue = await gh.fetch_issue("acme", "app", 5)
    assert issue.title == "Bug"
    assert issue.labels == ["agent-fix"]
    assert "@alice: Repro steps here" in issue.comments

    # create_pull_request succeeds gracefully even if optional add_labels fails (403)
    pr_url = await gh.create_pull_request(
        "acme", "app", "fix/issue-5", "develop", "fix", "body", labels=["agent-pr"]
    )
    assert pr_url == "https://github.com/acme/app/pull/10"

    reply_url = await gh.reply_to_review_comment("acme", "app", 10, 99, "Fixed!")
    assert reply_url.endswith("#r1")

    with pytest.raises(GitHubClientError, match="HTTP 500"):
        await gh.post_issue_comment("acme", "app", 5, "boom")


def test_cli_remote_detection_and_typer_commands(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = tmp_path / "cli-repo"
    repo.mkdir()
    subprocess.run(["git", "init"], cwd=repo, check=True, capture_output=True)

    # No remote -> BadParameter
    with pytest.raises(Exception, match="Could not detect"):
        cli_module.detect_github_remote(repo)

    subprocess.run(
        ["git", "remote", "add", "origin", "https://github.com/UziB26/my-repo.git"],
        cwd=repo,
        check=True,
        capture_output=True,
    )
    assert cli_module.detect_github_remote(repo) == ("UziB26", "my-repo")

    subprocess.run(
        ["git", "remote", "set-url", "origin", "git@github.com:UziB26/my-repo.git"],
        cwd=repo,
        check=True,
        capture_output=True,
    )
    assert cli_module.detect_github_remote(repo) == ("UziB26", "my-repo")

    # Smoke-test CLI commands via CliRunner (both pass exit 0 and fail exit 1)
    runner = CliRunner()
    ok_res = ResolutionResult(
        mode="review_fix",
        target_number=19,
        success=True,
        branch_name="fix/issue-7",
        pr_url="https://github.com/UziB26/my-repo/pull/19",
        total_tokens=120,
        tool_calls_count=2,
        elapsed_seconds=1.5,
    )
    fail_res = ResolutionResult(
        mode="issue_solve",
        target_number=0,
        success=False,
        branch_name="fix/issue-0",
    )

    monkeypatch.setattr(
        "cli.GitHubClient.fetch_pr_review_context",
        AsyncMock(
            return_value=PRReviewContext(
                owner="UziB26",
                repo="my-repo",
                pr_number=19,
                head_branch="fix/issue-7",
                base_branch="main",
                pr_title="fix",
                pr_body="",
                review_id=1,
                review_state="changes_requested",
                review_summary="",
            )
        ),
    )
    monkeypatch.setattr("cli.address_pr_review", AsyncMock(return_value=ok_res))
    monkeypatch.setattr("cli.resolve_issue", AsyncMock(return_value=fail_res))

    res_review = runner.invoke(
        cli_module.cli,
        ["address-review", "--owner", "UziB26", "--repo", "my-repo", "--pr", "19", "--dry-run"],
    )
    assert res_review.exit_code == 0
    assert "PASSED" in res_review.stdout

    res_local = runner.invoke(
        cli_module.cli,
        ["local-bug", "--title", "Test bug", "--description", "Breaks on 0"],
    )
    assert res_local.exit_code == 1
    assert "FAILED / BLOCKED" in res_local.stdout


async def test_stage1_preseed_and_stage3_self_heal_recovers_ruff_failure(tmp_path: Path) -> None:
    repo_dir = _create_buggy_repo(tmp_path)
    settings = _make_settings(repo_dir, tmp_path, max_self_heal_attempts=1)

    patch_json = json.dumps(
        {
            "fix_summary": "Guard against zero divisor",
            "modified_files": ["calc.py"],
            "root_cause_explanation": "Missing zero check",
            "verification_notes": "Cleaned unused import during self-heal",
        }
    )
    script = [
        *_repro_stage_responses(),
        # Stage 2 introduces an unused import (`import os`) -> Stage 3 fails ruff!
        LLMResponse(
            tool_calls=[
                ToolCall(
                    id="p1",
                    name="apply_search_replace",
                    arguments=json.dumps(
                        {
                            "file_path": "calc.py",
                            "old_str": "def divide(a: float, b: float) -> float:\n    return a / b",
                            "new_str": (
                                "import os\n\n\n"
                                "def divide(a: float, b: float) -> float:\n"
                                "    if b == 0:\n"
                                "        raise ValueError('Cannot divide by zero')\n"
                                "    return a / b"
                            ),
                        }
                    ),
                )
            ],
            total_tokens=90,
        ),
        LLMResponse(content=f"```json\n{patch_json}\n```", total_tokens=30),
        # Automatic Stage 3 self-heal removes `import os` and inspects diff!
        LLMResponse(
            tool_calls=[
                ToolCall(
                    id="h1",
                    name="apply_search_replace",
                    arguments=json.dumps(
                        {
                            "file_path": "calc.py",
                            "old_str": "import os\n\n\ndef divide",
                            "new_str": "def divide",
                        }
                    ),
                ),
                ToolCall(id="h2", name="get_git_diff", arguments="{}"),
            ],
            total_tokens=60,
        ),
        LLMResponse(content=f"```json\n{patch_json}\n```", total_tokens=25),
    ]

    llm = ScriptedLLMClient(script)
    result = await resolve_issue(
        _sample_issue(),
        settings,
        dry_run=True,
        llm_client=llm,  # type: ignore[arg-type]
    )

    assert result.success is True
    assert result.verification is not None
    assert result.verification.passed is True
    assert result.verification.ruff_clean is True
    assert "patch:self_heal" in llm.calls

    # Verify Stage 1 pre-seeded the repository file tree on Turn 0
    stage1_user_prompt = llm.seen_messages[0][1]["content"]
    assert "### Repository File Tree" in stage1_user_prompt
    assert "calc.py" in stage1_user_prompt
    assert "tests/test_calc.py" in stage1_user_prompt

    # Verify self-heal prompt included exact ruff diagnostic output
    heal_idx = llm.calls.index("patch:self_heal")
    heal_user_msg = llm.seen_messages[heal_idx][-1]["content"]
    assert "Ruff Diagnostics" in heal_user_msg
    assert "F401" in heal_user_msg


async def test_stage3_self_heal_still_blocks_if_unfixed(tmp_path: Path) -> None:
    repo_dir = _create_buggy_repo(tmp_path)
    settings = _make_settings(repo_dir, tmp_path, max_self_heal_attempts=1)

    patch_json = json.dumps(
        {
            "fix_summary": "Still has lint error",
            "modified_files": ["calc.py"],
            "root_cause_explanation": "Missing zero check",
            "verification_notes": "Unresolved",
        }
    )
    script = [
        *_repro_stage_responses(),
        # Stage 2 introduces unused `import os`
        LLMResponse(
            tool_calls=[
                ToolCall(
                    id="p1",
                    name="apply_search_replace",
                    arguments=json.dumps(
                        {
                            "file_path": "calc.py",
                            "old_str": "def divide(a: float, b: float) -> float:\n    return a / b",
                            "new_str": (
                                "import os\n\n\n"
                                "def divide(a: float, b: float) -> float:\n"
                                "    if b == 0:\n"
                                "        raise ValueError('Cannot divide by zero')\n"
                                "    return a / b"
                            ),
                        }
                    ),
                )
            ],
            total_tokens=90,
        ),
        LLMResponse(content=f"```json\n{patch_json}\n```", total_tokens=30),
        # Self-heal tries to tamper with locked repro test instead of fixing ruff -> still fails
        LLMResponse(
            tool_calls=[
                ToolCall(
                    id="h1",
                    name="apply_search_replace",
                    arguments=json.dumps(
                        {
                            "file_path": "tests/test_repro_issue_7.py",
                            "old_str": "divide(10, 0)",
                            "new_str": "divide(10, 2)",
                        }
                    ),
                )
            ],
            total_tokens=40,
        ),
        LLMResponse(content=f"```json\n{patch_json}\n```", total_tokens=20),
    ]

    gh_mock = AsyncMock()
    llm = ScriptedLLMClient(script)
    result = await resolve_issue(
        _sample_issue(),
        settings,
        dry_run=False,
        llm_client=llm,  # type: ignore[arg-type]
        github_client=gh_mock,
    )

    assert "patch:self_heal" in llm.calls
    assert result.success is False
    assert result.verification is not None
    assert result.verification.ruff_clean is False
    gh_mock.create_pull_request.assert_not_called()
    gh_mock.post_issue_comment.assert_awaited_once()


async def test_github_client_create_pull_request_idempotent_and_422_race() -> None:
    patched_calls: list[dict[str, Any]] = []
    post_attempts = 0
    get_calls = 0

    def _existing_handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET" and request.url.path == "/repos/acme/app/pulls":
            return httpx.Response(
                200,
                json=[{"number": 10, "html_url": "https://github.com/acme/app/pull/10"}],
            )
        if request.method == "PATCH" and request.url.path == "/repos/acme/app/pulls/10":
            patched_calls.append(json.loads(request.content.decode()))
            return httpx.Response(
                200,
                json={"number": 10, "html_url": "https://github.com/acme/app/pull/10"},
            )
        if request.method == "POST" and request.url.path == "/repos/acme/app/issues/10/labels":
            return httpx.Response(200, json=[])
        return httpx.Response(500, text="unexpected")

    gh_existing = GitHubClient("tok", transport=httpx.MockTransport(_existing_handler))
    url1 = await gh_existing.create_pull_request(
        "acme", "app", "fix/issue-5", "main", "Updated title", "Updated body", labels=["agent-pr"]
    )
    assert url1 == "https://github.com/acme/app/pull/10"
    assert patched_calls == [{"title": "Updated title", "body": "Updated body"}]

    def _race_handler(request: httpx.Request) -> httpx.Response:
        nonlocal post_attempts, get_calls
        if request.method == "GET" and request.url.path == "/repos/acme/app/pulls":
            get_calls += 1
            if get_calls == 1:
                return httpx.Response(200, json=[])
            return httpx.Response(
                200,
                json=[{"number": 11, "html_url": "https://github.com/acme/app/pull/11"}],
            )
        if request.method == "POST" and request.url.path == "/repos/acme/app/pulls":
            post_attempts += 1
            return httpx.Response(422, text="A pull request already exists")
        if request.method == "PATCH" and request.url.path == "/repos/acme/app/pulls/11":
            return httpx.Response(
                200,
                json={"number": 11, "html_url": "https://github.com/acme/app/pull/11"},
            )
        if request.method == "POST" and request.url.path == "/repos/acme/app/issues/11/labels":
            return httpx.Response(200, json=[])
        return httpx.Response(500, text="unexpected")

    gh_race = GitHubClient("tok", transport=httpx.MockTransport(_race_handler))
    url2 = await gh_race.create_pull_request(
        "acme", "app", "fix/issue-6", "main", "Raced title", "Raced body", labels=["agent-pr"]
    )
    assert url2 == "https://github.com/acme/app/pull/11"
    assert post_attempts == 1
    assert get_calls == 2


async def test_webhook_deduplication_and_lock_release_on_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    coordinator.reset()
    secret = "dedup-secret"
    test_settings = Settings(
        _env_file=None,  # type: ignore[call-arg]
        GITHUB_WEBHOOK_SECRET=secret,
        TARGET_ISSUE_LABEL="agent-fix",
        AUDITOR_PR_LABEL="agent-pr",
    )
    monkeypatch.setattr("app.main.get_settings", lambda: test_settings)

    def _sign(body: bytes) -> str:
        return "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()

    client = TestClient(fastapi_app)

    # Pre-claim active issue and PR keys to simulate in-flight background jobs
    assert coordinator.try_claim("issue:UziB26/demo#5") is True
    assert coordinator.try_claim("pr:UziB26/demo#12") is True

    issue_payload = json.dumps(
        {
            "action": "labeled",
            "label": {"name": "agent-fix"},
            "repository": {"name": "demo", "owner": {"login": "UziB26"}},
            "issue": {"number": 5, "title": "Bug", "body": "Details", "labels": []},
        }
    ).encode("utf-8")
    dup_issue = client.post(
        "/webhook/github",
        content=issue_payload,
        headers={
            "X-GitHub-Event": "issues",
            "X-Hub-Signature-256": _sign(issue_payload),
        },
    )
    assert dup_issue.status_code == 202
    assert dup_issue.json()["status"] == "duplicate"
    assert dup_issue.json()["job_key"] == "issue:UziB26/demo#5"

    pr_payload = json.dumps(
        {
            "action": "submitted",
            "repository": {"name": "demo", "owner": {"login": "UziB26"}},
            "review": {"id": 99, "state": "changes_requested", "body": "Fix it"},
            "pull_request": {
                "number": 12,
                "title": "fix",
                "head": {"ref": "fix/issue-5"},
                "base": {"ref": "main"},
                "labels": [{"name": "agent-pr"}],
            },
        }
    ).encode("utf-8")
    dup_pr = client.post(
        "/webhook/github",
        content=pr_payload,
        headers={
            "X-GitHub-Event": "pull_request_review",
            "X-Hub-Signature-256": _sign(pr_payload),
        },
    )
    assert dup_pr.status_code == 202
    assert dup_pr.json()["status"] == "duplicate"
    assert dup_pr.json()["job_key"] == "pr:UziB26/demo#12"

    # Unhandled crash inside _handle_labeled_issue must still release job_key in finally
    monkeypatch.setattr("app.main.resolve_issue", AsyncMock(side_effect=RuntimeError("boom")))
    await _handle_labeled_issue(
        "UziB26",
        "demo",
        5,
        IssueContext(owner="UziB26", repo="demo", issue_number=5, title="Bug", body="Details"),
        test_settings,
        job_key="issue:UziB26/demo#5",
    )
    assert coordinator.is_active("issue:UziB26/demo#5") is False
    coordinator.reset()


async def test_spark_trace_propagation_repo_policy_and_metrics_endpoint(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bare_origin = tmp_path / "origin.git"
    subprocess.run(["git", "init", "--bare", str(bare_origin)], check=True, capture_output=True)
    repo_dir = _create_buggy_repo(tmp_path)
    (repo_dir / ".issue-resolver.yml").write_text(
        "max_diff_lines: 250\n"
        "extra_protected_paths:\n"
        "  - 'migrations/**'\n"
        "custom_instructions:\n"
        "  - 'Always include docstrings on modified functions.'\n",
        encoding="utf-8",
    )
    subprocess.run(["git", "add", ".issue-resolver.yml"], cwd=repo_dir, check=True)
    subprocess.run(
        ["git", "commit", "-m", "Add resolver policy"],
        cwd=repo_dir,
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "remote", "add", "origin", str(bare_origin)],
        cwd=repo_dir,
        check=True,
        capture_output=True,
    )

    loaded_policy = load_repo_policy(repo_dir)
    assert loaded_policy.max_diff_lines == 250
    assert "migrations/**" in loaded_policy.extra_protected_paths
    assert loaded_policy.custom_instructions == ["Always include docstrings on modified functions."]

    settings = _make_settings(repo_dir, tmp_path)
    patch_json = json.dumps(
        {
            "fix_summary": "Raise ValueError on zero divisor",
            "modified_files": ["calc.py"],
            "root_cause_explanation": "divide() lacked b == 0 guard",
            "verification_notes": "All checks passed",
        }
    )
    script = [
        *_repro_stage_responses(),
        LLMResponse(
            tool_calls=[
                ToolCall(
                    id="p1",
                    name="apply_search_replace",
                    arguments=json.dumps(
                        {
                            "file_path": "calc.py",
                            "old_str": "def divide(a: float, b: float) -> float:\n    return a / b",
                            "new_str": (
                                "def divide(a: float, b: float) -> float:\n"
                                "    if b == 0:\n"
                                "        raise ValueError('Cannot divide by zero')\n"
                                "    return a / b"
                            ),
                        }
                    ),
                )
            ],
            total_tokens=80,
        ),
        LLMResponse(content=f"```json\n{patch_json}\n```", total_tokens=30),
    ]

    gh_mock = AsyncMock()
    gh_mock.get_default_branch.return_value = "main"
    gh_mock.create_pull_request.return_value = "https://github.com/acme/buggy-repo/pull/7"

    llm_solve = ScriptedLLMClient(script)
    solve_res = await resolve_issue(
        _sample_issue(),
        settings,
        dry_run=False,
        llm_client=llm_solve,  # type: ignore[arg-type]
        github_client=gh_mock,
    )
    assert solve_res.success is True
    assert solve_res.trace_id != ""
    # Custom policy instructions injected into Stage 1 system prompt
    stage1_sys = llm_solve.seen_messages[0][0]["content"]
    assert "Always include docstrings on modified functions." in stage1_sys

    # PR body embeds <!-- elenjical-trace:<trace_id> --> for downstream propagation
    pr_body = gh_mock.create_pull_request.call_args.kwargs["body"]
    extracted_trace = extract_trace_id(pr_body)
    assert extracted_trace == solve_res.trace_id

    # address_pr_review reuses the EXACT same Spark trace_id from pr_body
    review_ctx = PRReviewContext(
        owner="acme",
        repo="buggy-repo",
        pr_number=7,
        head_branch="fix/issue-7",
        base_branch="main",
        pr_title="fix: divide",
        pr_body=pr_body,
        review_id=300,
        review_state="changes_requested",
        review_summary="**Verdict:** CHANGES REQUESTED",
        inline_comments=[],
        existing_agent_push_count=2,  # Trip circuit breaker quickly to verify trace & metrics
    )
    review_res = await address_pr_review(
        review_ctx,
        settings,
        dry_run=True,
        llm_client=ScriptedLLMClient([]),  # type: ignore[arg-type]
    )
    assert review_res.trace_id == solve_res.trace_id

    # Verify JSONL audit log & GET /metrics endpoint
    summary = summarize_metrics(settings.AUDIT_LOG_PATH)
    assert summary["total_runs"] == 2
    assert summary["successful_runs"] == 1
    assert summary["failed_runs"] == 1
    assert summary["success_rate"] == 0.5
    assert summary["by_mode"] == {"issue_solve": 1, "review_fix": 1}

    monkeypatch.setattr("app.main.get_settings", lambda: settings)
    client = TestClient(fastapi_app)
    metrics_resp = client.get("/metrics")
    assert metrics_resp.status_code == 200
    assert metrics_resp.json()["total_runs"] == 2


def test_webhook_trigger_authorization(monkeypatch: pytest.MonkeyPatch) -> None:
    coordinator.reset()
    secret = "auth-secret"
    settings = Settings(
        _env_file=None,  # type: ignore[call-arg]
        GITHUB_WEBHOOK_SECRET=secret,
        ALLOWED_TRIGGER_ASSOCIATIONS="OWNER,MEMBER,COLLABORATOR",
        ALLOWED_TRIGGER_USERS="trusted-bot",
    )
    monkeypatch.setattr("app.main.get_settings", lambda: settings)
    monkeypatch.setattr("app.main._handle_labeled_issue", AsyncMock())

    # External non-collaborator applying label on their own issue -> denied
    stranger_payload = {
        "action": "labeled",
        "label": {"name": "agent-fix"},
        "repository": {"name": "demo", "owner": {"login": "UziB26"}},
        "sender": {"login": "random-user", "type": "User"},
        "issue": {"number": 1, "author_association": "NONE", "title": "t", "body": "b"},
    }
    assert is_authorized_trigger(stranger_payload, settings, event="issues") is False

    # Repo owner applying label on an external user's issue -> allowed!
    owner_payload = {
        **stranger_payload,
        "sender": {"login": "UziB26", "type": "User"},
    }
    assert is_authorized_trigger(owner_payload, settings, event="issues") is True

    # Allowlisted user -> allowed!
    allowlisted = {**stranger_payload, "sender": {"login": "trusted-bot", "type": "User"}}
    assert is_authorized_trigger(allowlisted, settings, event="issues") is True

    # Bot submitting PR review (Autonomous_PR_Auditor) -> allowed!
    bot_review = {
        "repository": {"name": "demo", "owner": {"login": "UziB26"}},
        "sender": {"login": "github-actions[bot]", "type": "Bot"},
        "review": {"author_association": "NONE"},
    }
    assert is_authorized_trigger(bot_review, settings, event="pull_request_review") is True

    # External non-collaborator submitting PR review -> denied!
    stranger_review = {
        "repository": {"name": "demo", "owner": {"login": "UziB26"}},
        "sender": {"login": "random-user", "type": "User"},
        "review": {"author_association": "NONE"},
    }
    assert is_authorized_trigger(stranger_review, settings, event="pull_request_review") is False

    # End-to-end HTTP webhook check rejects stranger cleanly as ignored/unauthorized_trigger
    raw = json.dumps(stranger_payload).encode("utf-8")
    sig = "sha256=" + hmac.new(secret.encode(), raw, hashlib.sha256).hexdigest()
    client = TestClient(fastapi_app)
    resp = client.post(
        "/webhook/github",
        content=raw,
        headers={"X-GitHub-Event": "issues", "X-Hub-Signature-256": sig},
    )
    assert resp.status_code == 202
    assert resp.json()["status"] == "ignored"
    assert resp.json()["reason"] == "unauthorized_trigger"
    coordinator.reset()
