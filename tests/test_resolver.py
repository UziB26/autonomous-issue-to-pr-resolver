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

from app.config import Settings
from app.github_client import AGENT_REVIEW_FIX_MARKER, GitHubClient
from app.llm_client import LLMResponse, ToolCall
from app.main import app as fastapi_app
from app.main import verify_github_signature
from app.resolver import address_pr_review, resolve_issue
from app.schemas import InlineReviewComment, IssueContext, PRReviewContext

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

    async def chat_completion(
        self,
        messages: list[dict[str, Any]],
        *,
        stage: str,
        trace_id: str,
        tools: list[dict[str, Any]] | None = None,
        tool_choice: str | dict[str, Any] | None = None,
        stream: bool | None = None,
    ) -> LLMResponse:
        self.calls.append(stage)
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
) -> Settings:
    return Settings(
        _env_file=None,  # type: ignore[call-arg]
        LLM_PROVIDER="openai",
        LLM_API_KEY="sk-test",
        LLM_MODEL="gpt-4o",
        REPO_ROOT=repo_dir,
        WORKTREE_BASE_DIR=tmp_path / "worktrees",
        MAX_REPRO_ITERATIONS=4,
        MAX_PATCH_ITERATIONS=4,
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
