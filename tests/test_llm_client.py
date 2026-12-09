"""Tests for Spark auto-detection, SSE chunk reassembly, and hardened JSON extraction."""

from __future__ import annotations

from collections.abc import AsyncIterator
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from openai import BadRequestError, InternalServerError, RateLimitError

from app.config import (
    GEMINI_DEFAULT_BASE_URL,
    GROQ_DEFAULT_BASE_URL,
    SPARK_DEFAULT_BASE_URL,
    SPARK_DEFAULT_MODEL,
    Settings,
)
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


def test_config_whitespace_provider_defaults_and_stream_overrides(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for var in (
        "LLM_PROVIDER",
        "LLM_API_KEY",
        "ELENJICAL_API_KEY",
        "SPARK_API_KEY",
        "LLM_BASE_URL",
        "ELENJICAL_API_URL",
        "LLM_MODEL",
        "LLM_STREAM",
        "GITHUB_TOKEN",
        "RESOLVER_GITHUB_TOKEN",
    ):
        monkeypatch.delenv(var, raising=False)

    # Whitespace around ej_ key still detects Spark; explicit LLM_STREAM="false" overrides
    s_spark = Settings(
        _env_file=None,  # type: ignore[call-arg]
        LLM_API_KEY="  ej_trimmed_key  ",
        LLM_STREAM="false",
        GITHUB_TOKEN="gh_fallback",
    )
    assert s_spark.resolved_provider == "spark"
    assert s_spark.LLM_API_KEY == "ej_trimmed_key"
    assert s_spark.use_streaming is False
    assert s_spark.effective_github_token == "gh_fallback"

    s_gemini = Settings(_env_file=None, LLM_PROVIDER="gemini", LLM_API_KEY="AIza123")  # type: ignore[call-arg]
    assert s_gemini.LLM_BASE_URL == GEMINI_DEFAULT_BASE_URL
    assert s_gemini.use_streaming is False

    s_groq = Settings(
        _env_file=None,  # type: ignore[call-arg]
        LLM_PROVIDER="groq",
        LLM_API_KEY="gsk_123",
        LLM_STREAM="true",
    )
    assert s_groq.LLM_BASE_URL == GROQ_DEFAULT_BASE_URL
    assert s_groq.use_streaming is True


def test_extract_json_ignores_trailing_python_fence_with_list_literal() -> None:
    model_output = (
        "Here is my structured summary:\n"
        "```json\n"
        '{"fix_summary": "Guarded edge case", "modified_files": ["a.py"], '
        '"root_cause_explanation": "None check", "verification_notes": "All pass"}\n'
        "```\n"
        "For reference, the sample inputs tested were:\n"
        "```python\n"
        "inputs = [1, 2, 3]\n"
        "```\n"
    )
    extracted = extract_json_payload(model_output)
    parsed = PatchOutcome.model_validate_json(extracted)
    assert parsed.fix_summary == "Guarded edge case"

    # Raw text without fences containing prose braces and nested JSON object
    raw_prose = 'Checked {config} then produced {"a": {"b": [1, 2]}, "ok": true} done.'
    assert extract_json_payload(raw_prose) == '{"a": {"b": [1, 2]}, "ok": true}'


async def test_backoff_retries_429_and_500_but_not_400() -> None:
    settings = Settings(
        _env_file=None,  # type: ignore[call-arg]
        LLM_PROVIDER="spark",
        LLM_API_KEY="ej_test",
        LLM_STREAM="false",
    )
    req = httpx.Request("POST", "https://example.test/v1/chat/completions")
    attempts = 0
    seen_headers: list[dict[str, str]] = []

    async def _create(**kwargs: Any) -> Any:
        nonlocal attempts
        attempts += 1
        seen_headers.append(kwargs.get("extra_headers", {}))
        if attempts == 1:
            raise RateLimitError(
                "rate limited",
                response=httpx.Response(429, request=req, headers={"Retry-After": "0"}),
                body=None,
            )
        if attempts == 2:
            raise InternalServerError(
                "gateway 502",
                response=httpx.Response(502, request=req),
                body=None,
            )
        return SimpleNamespace(
            choices=[
                SimpleNamespace(
                    message=SimpleNamespace(content="ok", tool_calls=None),
                    finish_reason="stop",
                )
            ],
            usage=SimpleNamespace(prompt_tokens=10, completion_tokens=5, total_tokens=15),
        )

    fake_openai = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=_create)))
    client = AsyncLLMClient(settings, client=fake_openai, max_retries=3, base_backoff=0.0)  # type: ignore[arg-type]
    resp = await client.chat_completion(
        [{"role": "user", "content": "hi"}],
        stage="reproduce",
        trace_id="trace-xyz",
    )
    assert attempts == 3
    assert resp.content == "ok"
    assert resp.total_tokens == 15
    assert seen_headers[0]["X-Elenjical-Trace"] == "trace-xyz"
    assert seen_headers[0]["X-Elenjical-Prompt"] == "issue-resolver:reproduce"

    # HTTP 400 BadRequestError must NOT be retried
    bad_attempts = 0

    async def _bad_create(**kwargs: Any) -> Any:
        nonlocal bad_attempts
        bad_attempts += 1
        raise BadRequestError(
            "invalid model",
            response=httpx.Response(400, request=req),
            body=None,
        )

    bad_openai = SimpleNamespace(
        chat=SimpleNamespace(completions=SimpleNamespace(create=_bad_create))
    )
    bad_client = AsyncLLMClient(settings, client=bad_openai, max_retries=3, base_backoff=0.0)  # type: ignore[arg-type]
    with pytest.raises(BadRequestError):
        await bad_client.chat_completion(
            [{"role": "user", "content": "hi"}],
            stage="patch",
            trace_id="trace-bad",
        )
    assert bad_attempts == 1


async def test_streaming_fallback_when_stream_options_rejected() -> None:
    settings = Settings(
        _env_file=None,  # type: ignore[call-arg]
        LLM_PROVIDER="spark",
        LLM_API_KEY="ej_test",
        LLM_STREAM="true",
    )
    req = httpx.Request("POST", "https://example.test/v1/chat/completions")
    calls: list[dict[str, Any]] = []

    async def _create(**kwargs: Any) -> Any:
        calls.append(kwargs)
        if "stream_options" in kwargs:
            raise BadRequestError(
                "Unknown parameter: stream_options",
                response=httpx.Response(400, request=req),
                body=None,
            )
        return _async_iter([_make_chunk(content="streamed-ok", finish_reason="stop")])

    fake_openai = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=_create)))
    client = AsyncLLMClient(settings, client=fake_openai, max_retries=0, base_backoff=0.0)  # type: ignore[arg-type]
    resp = await client.chat_completion(
        [{"role": "user", "content": "hi"}],
        stage="patch",
        trace_id="trace-stream",
    )
    assert resp.content == "streamed-ok"
    assert len(calls) == 2
    assert "stream_options" in calls[0]
    assert "stream_options" not in calls[1]


async def test_response_format_fallback_and_field_template_repair() -> None:
    settings = Settings(
        _env_file=None,  # type: ignore[call-arg]
        LLM_PROVIDER="spark",
        LLM_API_KEY="ej_test",
        LLM_STREAM="true",
    )
    req = httpx.Request("POST", "https://example.test/v1/chat/completions")
    seen_kwargs: list[dict[str, Any]] = []

    async def _create(**kwargs: Any) -> Any:
        seen_kwargs.append(kwargs)
        if "response_format" in kwargs:
            raise BadRequestError(
                "Unsupported parameter: response_format",
                response=httpx.Response(400, request=req),
                body=None,
            )
        return _async_iter(
            [
                _make_chunk(
                    content=(
                        '{"fix_summary": "Done", "modified_files": ["a.py"], '
                        '"root_cause_explanation": "Bug", "verification_notes": "Pass"}'
                    ),
                    finish_reason="stop",
                )
            ]
        )

    fake_openai = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=_create)))
    client = AsyncLLMClient(settings, client=fake_openai, max_retries=0, base_backoff=0.0)  # type: ignore[arg-type]

    # Empty initial content triggers repair using concrete JSON template (not JSON Schema)
    parsed, _ = await client.parse_structured(
        "",
        PatchOutcome,
        messages=[{"role": "user", "content": "fix it"}],
        stage="patch",
        trace_id="trace-rf",
    )
    assert parsed.fix_summary == "Done"
    assert len(seen_kwargs) == 2
    assert seen_kwargs[0].get("response_format") == {"type": "json_object"}
    assert "response_format" not in seen_kwargs[1]
    repair_user_prompt = seen_kwargs[0]["messages"][-1]["content"]
    assert '"fix_summary"' in repair_user_prompt
    assert '"properties"' not in repair_user_prompt
