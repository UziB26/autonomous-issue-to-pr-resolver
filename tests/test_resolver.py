"""Tests for the 3-stage resolver, hard verification gate, and webhook HMAC security."""

from __future__ import annotations

import hashlib
import hmac
import json
import subprocess
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient

from app.config import Settings
from app.llm_client import LLMResponse, ToolCall
from app.main import app as fastapi_app
from app.main import verify_github_signature
from app.resolver import resolve_issue
from app.schemas import IssueContext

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
        "[tool.pytest.ini_options]\npythonpath = [\".\"]\n",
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


def _make_settings(repo_dir: Path, tmp_path: Path, max_diff_lines: int = 300) -> Settings:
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

    # Patch fixes the bug, but introduces an unused import (`import os`) so ruff fails!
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
    # Tight diff limit (5 lines) will be exceeded by repro test + patch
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

    # Patch makes a no-op comment change, so repro test still fails!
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

    assert result.success is True
    assert result.branch_name == "fix/issue-7"
    assert result.verification is not None
    assert result.verification.passed is True
    assert result.verification.repro_test_passed is True
    assert result.verification.full_suite_passed is True
    assert result.verification.ruff_clean is True
    assert result.verification.protected_files_untouched is True
    assert result.total_tokens == 280
    assert result.tool_calls_count == 3


def test_webhook_hmac_verification_and_health(monkeypatch: pytest.MonkeyPatch) -> None:
    secret = "super-secret-webhook-key"
    payload = json.dumps({"action": "opened"}).encode("utf-8")
    good_sig = "sha256=" + hmac.new(secret.encode(), payload, hashlib.sha256).hexdigest()

    assert verify_github_signature(payload, good_sig, secret) is True
    assert verify_github_signature(payload, "sha256=bad", secret) is False
    assert verify_github_signature(payload, None, secret) is False

    test_settings = Settings(
        _env_file=None,  # type: ignore[call-arg]
        GITHUB_WEBHOOK_SECRET=secret,
        TARGET_LABEL="agent-fix",
    )
    monkeypatch.setattr("app.main.get_settings", lambda: test_settings)

    client = TestClient(fastapi_app)
    assert client.get("/health").json() == {"status": "ok"}

    # Invalid signature returns 401
    bad_resp = client.post(
        "/webhook/github",
        content=payload,
        headers={
            "X-GitHub-Event": "issues",
            "X-Hub-Signature-256": "sha256=invalid",
        },
    )
    assert bad_resp.status_code == 401

    # Valid signature with non-matching action is ignored cleanly
    ok_resp = client.post(
        "/webhook/github",
        content=payload,
        headers={
            "X-GitHub-Event": "issues",
            "X-Hub-Signature-256": good_sig,
        },
    )
    assert ok_resp.status_code == 202
    assert ok_resp.json()["status"] == "ignored"
