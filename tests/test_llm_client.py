"""Tests for Spark auto-detection, SSE chunk reassembly, and hardened JSON extraction."""

from __future__ import annotations

from collections.abc import AsyncIterator
from types import SimpleNamespace
from typing import Any

import pytest

from app.config import SPARK_DEFAULT_BASE_URL, SPARK_DEFAULT_MODEL, Settings
from app.llm_client import (
    AsyncLLMClient,
    LLMResponse,
    ToolCall,
    compute_retry_delay,
    extract_json_payload,
    reassemble_stream,
)
from app.schemas import PatchOutcome


def _make_chunk(
    *,
    content: str | None = None,
    reasoning_content: str | None = None,
    tool_calls: list[Any] | None = None,
    finish_reason: str | None = None,
    usage: Any = None,
) -> Any:
    delta = SimpleNamespace(
        content=content,
        reasoning_content=reasoning_content,
        tool_calls=tool_calls,
    )
    choices = (
        [SimpleNamespace(delta=delta, finish_reason=finish_reason)]
        if (content is not None or reasoning_content is not None or tool_calls or finish_reason)
        else []
    )
    return SimpleNamespace(choices=choices, usage=usage)


async def _async_iter(items: list[Any]) -> AsyncIterator[Any]:
    for item in items:
        yield item


def test_spark_auto_detection_and_headers(monkeypatch: pytest.MonkeyPatch) -> None:
    for var in (
        "LLM_PROVIDER",
        "LLM_API_KEY",
        "ELENJICAL_API_KEY",
        "SPARK_API_KEY",
        "LLM_BASE_URL",
        "ELENJICAL_API_URL",
        "LLM_MODEL",
        "LLM_STREAM",
    ):
        monkeypatch.delenv(var, raising=False)

    settings = Settings(
        _env_file=None,  # type: ignore[call-arg]
        LLM_API_KEY="ej_live_secret_token",
    )
    assert settings.resolved_provider == "spark"
    assert settings.LLM_BASE_URL == SPARK_DEFAULT_BASE_URL
    assert settings.LLM_MODEL == SPARK_DEFAULT_MODEL
    assert settings.use_streaming is True

    client = AsyncLLMClient(settings)
    headers = client.build_headers(stage="reproduce", trace_id="trace-1234")
    assert headers == {
        "X-Elenjical-Client": "issue-resolver",
        "X-Elenjical-Prompt": "issue-resolver:reproduce",
        "X-Elenjical-Prompt-Version": "1.0.0",
        "X-Elenjical-Trace": "trace-1234",
    }

    # Trailing slash normalization & elenjical/ prefix stripping (matching Autonomous_PR_Auditor)
    settings_url = Settings(
        _env_file=None,  # type: ignore[call-arg]
        ELENJICAL_API_URL="https://spark.elenjical.example.com/",
        LLM_MODEL="elenjical/ornith-1.5-35b",
        GITHUB_TOKEN="gh_default",
        RESOLVER_GITHUB_TOKEN="ghp_pat_override",
    )
    assert settings_url.resolved_provider == "spark"
    assert settings_url.LLM_BASE_URL == "https://spark.elenjical.example.com/v1"
    assert settings_url.LLM_MODEL == "ornith-1.5-35b"
    assert settings_url.effective_github_token == "ghp_pat_override"


async def test_sse_stream_reassembly_tool_calls_reasoning_and_usage() -> None:
    chunks = [
        _make_chunk(reasoning_content="Checking repo layout... "),
        _make_chunk(reasoning_content="Need to read file."),
        _make_chunk(content="Let me inspect "),
        _make_chunk(content="the module."),
        # Tool call 0 split across 3 chunks
        _make_chunk(
            tool_calls=[
                SimpleNamespace(
                    index=0,
                    id="call_abc",
                    function=SimpleNamespace(name="read_file_", arguments='{"file_path": '),
                )
            ]
        ),
        _make_chunk(
            tool_calls=[
                SimpleNamespace(
                    index=0,
                    id=None,
                    function=SimpleNamespace(
                        name="lines",
                        arguments='"app/calc.py", "start_line": 1, ',
                    ),
                )
            ]
        ),
        _make_chunk(
            tool_calls=[
                SimpleNamespace(
                    index=0,
                    id=None,
                    function=SimpleNamespace(name=None, arguments='"end_line": 20}'),
                )
            ]
        ),
        # Tool call 1 in parallel
        _make_chunk(
            tool_calls=[
                SimpleNamespace(
                    index=1,
                    id="call_def",
                    function=SimpleNamespace(name="run_ruff", arguments='{"target": "."}'),
                )
            ],
            finish_reason="tool_calls",
        ),
        # Final usage-only chunk (OpenAI include_usage style)
        _make_chunk(
            usage=SimpleNamespace(prompt_tokens=120, completion_tokens=45, total_tokens=165)
        ),
    ]

    result = await reassemble_stream(_async_iter(chunks))
    assert result.content == "Let me inspect the module."
    assert result.reasoning_content == "Checking repo layout... Need to read file."
    assert result.finish_reason == "tool_calls"
    assert result.prompt_tokens == 120
    assert result.completion_tokens == 45
    assert result.total_tokens == 165
    assert len(result.tool_calls) == 2

    tc0, tc1 = result.tool_calls
    assert tc0.id == "call_abc"
    assert tc0.name == "read_file_lines"
    assert tc0.arguments == '{"file_path": "app/calc.py", "start_line": 1, "end_line": 20}'
    assert tc1.id == "call_def"
    assert tc1.name == "run_ruff"
    assert tc1.arguments == '{"target": "."}'


def test_reverse_fenced_block_json_extraction() -> None:
    model_output = (
        "First I looked at an earlier draft:\n"
        "```json\n"
        '{"status": "draft", "nested": {"x": 1}}\n'
        "```\n"
        "Here is some python code:\n"
        "```python\n"
        "x = 42\n"
        "```\n"
        "And here is the final answer:\n"
        "```json\n"
        '{"fix_summary": "Handle zero divisor", "modified_files": ["calc.py"], '
        '"root_cause_explanation": "Missing guard", "verification_notes": "All pass"}\n'
        "```\n"
        "Hope that helps!"
    )

    raw_json = extract_json_payload(model_output)
    parsed = PatchOutcome.model_validate_json(raw_json)
    assert parsed.fix_summary == "Handle zero divisor"
    assert parsed.modified_files == ["calc.py"]


async def test_parse_structured_performs_single_format_repair_retry() -> None:
    settings = Settings(
        _env_file=None,  # type: ignore[call-arg]
        LLM_PROVIDER="openai",
        LLM_API_KEY="sk-test",
        LLM_MODEL="gpt-4o",
    )
    client = AsyncLLMClient(settings)

    repaired_json = (
        "```json\n"
        '{"fix_summary": "Fixed bug", "modified_files": ["a.py"], '
        '"root_cause_explanation": "Off by one", "verification_notes": "Green"}\n'
        "```"
    )

    async def _fake_chat_completion(*args: Any, **kwargs: Any) -> LLMResponse:
        assert kwargs["stage"] == "patch:repair"
        return LLMResponse(content=repaired_json, total_tokens=50)

    client.chat_completion = _fake_chat_completion  # type: ignore[method-assign]

    parsed, repair_tokens = await client.parse_structured(
        "not valid json at all",
        PatchOutcome,
        messages=[{"role": "user", "content": "patch it"}],
        stage="patch",
        trace_id="trace-repair",
    )
    assert parsed.fix_summary == "Fixed bug"
    assert repair_tokens == 50


def test_retry_after_and_reasoning_content_serialization() -> None:
    exc = SimpleNamespace(response=SimpleNamespace(headers={"Retry-After": "4.5"}))
    assert compute_retry_delay(exc, attempt=0, base_backoff=1.0) == 4.5  # type: ignore[arg-type]

    resp = LLMResponse(
        content="",
        reasoning_content="Need to inspect line 42 first.",
        tool_calls=[
            ToolCall(id="call_1", name="read_file_lines", arguments='{"file_path":"a.py"}')
        ],
    )
    msg = resp.to_assistant_message()
    assert msg["reasoning_content"] == "Need to inspect line 42 first."
    assert msg["tool_calls"][0]["id"] == "call_1"
