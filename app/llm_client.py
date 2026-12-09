"""Async SSE-enabled OpenAI-compatible LLM client with Spark by Elenjical telemetry."""

from __future__ import annotations

import asyncio
import json
import logging
import random
import re
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Any, TypeVar

from openai import (
    APIConnectionError,
    APIStatusError,
    APITimeoutError,
    AsyncOpenAI,
    BadRequestError,
    InternalServerError,
    RateLimitError,
)
from pydantic import BaseModel, Field, ValidationError

from app.config import Settings

logger = logging.getLogger(__name__)

T = TypeVar("T", bound=BaseModel)

PROMPT_VERSION = "1.0.0"
CLIENT_NAME = "issue-resolver"

_FENCED_BLOCK_RE = re.compile(
    r"^[ \t]*```([a-zA-Z0-9_-]*)[ \t]*\r?\n(.*?)^[ \t]*```[ \t]*$",
    re.DOTALL | re.MULTILINE,
)


class ToolCall(BaseModel):
    """Normalized tool call reassembled from streaming or non-streaming completions."""

    id: str
    name: str
    arguments: str


class LLMResponse(BaseModel):
    """Unified response returned by AsyncLLMClient.chat_completion."""

    content: str = ""
    reasoning_content: str = ""
    tool_calls: list[ToolCall] = Field(default_factory=list)
    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0
    finish_reason: str | None = None

    def to_assistant_message(self) -> dict[str, Any]:
        """Convert response to an OpenAI chat message dict, preserving reasoning_content."""
        msg: dict[str, Any] = {
            "role": "assistant",
            "content": self.content or ("" if self.tool_calls else None),
        }
        if self.tool_calls:
            msg["tool_calls"] = [
                {
                    "id": tc.id,
                    "type": "function",
                    "function": {
                        "name": tc.name,
                        "arguments": tc.arguments or "{}",
                    },
                }
                for tc in self.tool_calls
            ]
        if self.reasoning_content:
            msg["reasoning_content"] = self.reasoning_content
        return msg


def _extract_last_top_level_json(text: str) -> str | None:
    """Scan text forward using JSONDecoder.raw_decode and return the last top-level JSON object."""
    decoder = json.JSONDecoder()
    pos = 0
    length = len(text)
    last_obj: str | None = None
    last_any: str | None = None

    while pos < length:
        next_obj = text.find("{", pos)
        next_arr = text.find("[", pos)
        candidates = [idx for idx in (next_obj, next_arr) if idx != -1]
        if not candidates:
            break
        start = min(candidates)
        try:
            decoded, end = decoder.raw_decode(text, start)
            snippet = text[start:end]
            last_any = snippet
            if isinstance(decoded, dict):
                last_obj = snippet
            pos = end
        except json.JSONDecodeError:
            pos = start + 1

    return last_obj if last_obj is not None else last_any


def extract_json_payload(text: str) -> str:
    """Extract JSON using reverse fenced-block scanning + JSONDecoder.raw_decode."""
    if not text or not text.strip():
        raise ValueError("Empty response text; no JSON payload found.")

    # 1. Reverse scan fenced markdown blocks (only ```json or untagged ``` blocks)
    fenced_blocks = _FENCED_BLOCK_RE.findall(text)
    for lang, block in reversed(fenced_blocks):
        if lang.strip().lower() not in {"", "json"}:
            continue
        extracted = _extract_last_top_level_json(block.strip())
        if extracted is not None:
            return extracted

    # 2. Fallback to scanning the raw response text
    extracted = _extract_last_top_level_json(text.strip())
    if extracted is not None:
        return extracted

    raise ValueError("No valid JSON object or array found in model output.")


def _get_reasoning_delta(delta: Any) -> str | None:
    val = getattr(delta, "reasoning_content", None)
    if isinstance(val, str) and val:
        return val
    model_extra = getattr(delta, "model_extra", None)
    if isinstance(model_extra, dict):
        extra_val = model_extra.get("reasoning_content")
        if isinstance(extra_val, str) and extra_val:
            return extra_val
    return None


async def reassemble_stream(stream: AsyncIterator[Any]) -> LLMResponse:
    """Consume an OpenAI SSE chunk stream and reassemble content, tool_calls, reasoning, usage."""
    content_parts: list[str] = []
    reasoning_parts: list[str] = []
    tool_calls_by_index: dict[int, dict[str, Any]] = {}
    finish_reason: str | None = None
    prompt_tokens = 0
    completion_tokens = 0
    total_tokens = 0

    async for chunk in stream:
        usage = getattr(chunk, "usage", None)
        if usage is not None:
            prompt_tokens = getattr(usage, "prompt_tokens", 0) or 0
            completion_tokens = getattr(usage, "completion_tokens", 0) or 0
            total_tokens = getattr(usage, "total_tokens", 0) or (
                prompt_tokens + completion_tokens
            )

        choices = getattr(chunk, "choices", None) or []
        if not choices:
            continue

        choice = choices[0]
        if getattr(choice, "finish_reason", None):
            finish_reason = choice.finish_reason

        delta = getattr(choice, "delta", None)
        if delta is None:
            continue

        delta_content = getattr(delta, "content", None)
        if isinstance(delta_content, str) and delta_content:
            content_parts.append(delta_content)

        delta_reasoning = _get_reasoning_delta(delta)
        if delta_reasoning:
            reasoning_parts.append(delta_reasoning)

        delta_tool_calls = getattr(delta, "tool_calls", None) or []
        for tc in delta_tool_calls:
            idx = getattr(tc, "index", 0)
            if idx is None:
                idx = 0
            entry = tool_calls_by_index.setdefault(
                idx,
                {"id": "", "name": "", "arguments": []},
            )
            tc_id = getattr(tc, "id", None)
            if tc_id:
                entry["id"] = tc_id

            fn = getattr(tc, "function", None)
            if fn is not None:
                fn_name = getattr(fn, "name", None)
                if fn_name:
                    entry["name"] += fn_name
                fn_args = getattr(fn, "arguments", None)
                if fn_args:
                    entry["arguments"].append(fn_args)

    tool_calls = [
        ToolCall(
            id=entry["id"] or f"call_{idx}",
            name=entry["name"],
            arguments="".join(entry["arguments"]),
        )
        for idx, entry in sorted(tool_calls_by_index.items())
    ]

    return LLMResponse(
        content="".join(content_parts),
        reasoning_content="".join(reasoning_parts),
        tool_calls=tool_calls,
        prompt_tokens=prompt_tokens,
        completion_tokens=completion_tokens,
        total_tokens=total_tokens or (prompt_tokens + completion_tokens),
        finish_reason=finish_reason,
    )


def _should_retry_error(exc: Exception) -> bool:
    if isinstance(
        exc,
        (RateLimitError, InternalServerError, APIConnectionError, APITimeoutError, TimeoutError),
    ):
        return True
    if isinstance(exc, APIStatusError):
        status = getattr(exc, "status_code", 0) or 0
        return status == 429 or status >= 500
    return False


def compute_retry_delay(exc: Exception, attempt: int, base_backoff: float) -> float:
    """Compute jittered exponential backoff delay, honoring Retry-After when supplied."""
    response = getattr(exc, "response", None)
    headers = getattr(response, "headers", None) if response is not None else None
    if headers:
        retry_after = headers.get("retry-after") or headers.get("Retry-After")
        if retry_after:
            try:
                parsed = float(retry_after)
                if parsed >= 0:
                    return min(parsed, 60.0)
            except ValueError:
                pass
    if base_backoff <= 0:
        return 0.0
    jitter = random.uniform(0.75, 1.25)
    return min(base_backoff * (2**attempt) * jitter, 60.0)


def _build_field_template(response_model: type[BaseModel]) -> str:
    """Render a concrete JSON field template (avoids raw JSON Schema echo on 35B models)."""
    template: dict[str, Any] = {}
    for field_name, field_info in response_model.model_fields.items():
        ann = str(field_info.annotation)
        if "bool" in ann:
            template[field_name] = True
        elif "list[" in ann:
            template[field_name] = ["..."]
        elif "int" in ann:
            template[field_name] = 0
        else:
            template[field_name] = "<string>"
    return json.dumps(template, indent=2)


class AsyncLLMClient:
    """Async OpenAI-compatible client with SSE streaming, Spark headers, and custom backoff."""

    def __init__(
        self,
        settings: Settings,
        client: AsyncOpenAI | None = None,
        max_retries: int = 3,
        base_backoff: float = 1.0,
    ) -> None:
        self.settings = settings
        self.max_retries = max_retries
        self.base_backoff = base_backoff
        self._client = client or AsyncOpenAI(
            api_key=settings.LLM_API_KEY or "not-configured",
            base_url=settings.LLM_BASE_URL or None,
            timeout=settings.LLM_TIMEOUT_SECONDS,
            max_retries=0,
        )

    def build_headers(self, stage: str, trace_id: str) -> dict[str, str]:
        """Inject Spark by Elenjical attribution headers when provider is spark."""
        if self.settings.resolved_provider != "spark":
            return {}
        return {
            "X-Elenjical-Client": CLIENT_NAME,
            "X-Elenjical-Prompt": f"{CLIENT_NAME}:{stage}",
            "X-Elenjical-Prompt-Version": PROMPT_VERSION,
            "X-Elenjical-Trace": trace_id,
        }

    async def _call_with_backoff(self, fn: Callable[[], Awaitable[Any]]) -> Any:
        last_exc: Exception | None = None
        for attempt in range(self.max_retries + 1):
            try:
                return await fn()
            except Exception as exc:
                if not _should_retry_error(exc) or attempt >= self.max_retries:
                    raise
                last_exc = exc
                delay = compute_retry_delay(exc, attempt, self.base_backoff)
                logger.warning(
                    "Transient LLM error (%s); retrying attempt %d/%d in %.2fs",
                    type(exc).__name__,
                    attempt + 1,
                    self.max_retries,
                    delay,
                )
                if delay > 0:
                    await asyncio.sleep(delay)
        if last_exc is not None:
            raise last_exc
        raise RuntimeError("Unexpected retry exit")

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
        """Send a chat completion request with Spark headers, SSE streaming, and retries."""
        use_stream = self.settings.use_streaming if stream is None else stream
        headers = self.build_headers(stage=stage, trace_id=trace_id)

        kwargs: dict[str, Any] = {
            "model": self.settings.LLM_MODEL,
            "messages": messages,
            "stream": use_stream,
        }
        if headers:
            kwargs["extra_headers"] = headers
        if tools:
            kwargs["tools"] = tools
            if tool_choice is not None:
                kwargs["tool_choice"] = tool_choice
        elif response_format is not None:
            kwargs["response_format"] = response_format
        if self.settings.LLM_REASONING_EFFORT:
            kwargs["extra_body"] = {"reasoning_effort": self.settings.LLM_REASONING_EFFORT}

        if use_stream:
            kwargs["stream_options"] = {"include_usage": True}

            async def _invoke_stream() -> LLMResponse:
                active_kwargs = dict(kwargs)
                for _ in range(3):
                    try:
                        raw_stream = await self._client.chat.completions.create(**active_kwargs)
                        return await reassemble_stream(raw_stream)
                    except BadRequestError as exc:
                        err_lower = str(exc).lower()
                        if "stream_options" in err_lower and "stream_options" in active_kwargs:
                            active_kwargs.pop("stream_options", None)
                            continue
                        if "response_format" in err_lower and "response_format" in active_kwargs:
                            active_kwargs.pop("response_format", None)
                            continue
                        raise
                raise RuntimeError("Exceeded stream parameter fallback attempts")

            return await self._call_with_backoff(_invoke_stream)

        async def _invoke_non_stream() -> LLMResponse:
            active_kwargs = dict(kwargs)
            try:
                response = await self._client.chat.completions.create(**active_kwargs)
            except BadRequestError as exc:
                if "response_format" in str(exc).lower() and "response_format" in active_kwargs:
                    active_kwargs.pop("response_format", None)
                    response = await self._client.chat.completions.create(**active_kwargs)
                else:
                    raise
            choice = response.choices[0]
            message = choice.message
            tool_calls = [
                ToolCall(
                    id=tc.id,
                    name=tc.function.name,
                    arguments=tc.function.arguments,
                )
                for tc in (message.tool_calls or [])
            ]
            usage = response.usage
            prompt_tokens = getattr(usage, "prompt_tokens", 0) or 0
            completion_tokens = getattr(usage, "completion_tokens", 0) or 0
            total_tokens = getattr(usage, "total_tokens", 0) or (
                prompt_tokens + completion_tokens
            )
            return LLMResponse(
                content=message.content or "",
                reasoning_content=_get_reasoning_delta(message) or "",
                tool_calls=tool_calls,
                prompt_tokens=prompt_tokens,
                completion_tokens=completion_tokens,
                total_tokens=total_tokens,
                finish_reason=choice.finish_reason,
            )

        return await self._call_with_backoff(_invoke_non_stream)

    async def parse_structured(
        self,
        content: str,
        response_model: type[T],
        *,
        messages: list[dict[str, Any]],
        stage: str,
        trace_id: str,
    ) -> tuple[T, int]:
        """Validate model output into response_model with 1 automatic format-repair retry."""
        error_detail = ""
        try:
            json_str = extract_json_payload(content)
            return response_model.model_validate_json(json_str), 0
        except (ValueError, ValidationError) as first_err:
            error_detail = str(first_err)
            logger.info(
                "Structured JSON validation failed for %s (%s); requesting format repair.",
                response_model.__name__,
                error_detail,
            )

        field_template = _build_field_template(response_model)
        repair_messages = list(messages)
        if content.strip():
            repair_messages.append({"role": "assistant", "content": content})
        repair_messages.append(
            {
                "role": "user",
                "content": (
                    "Your previous response could not be validated as a JSON instance of "
                    f"`{response_model.__name__}`.\n"
                    f"Validation error: {error_detail}\n\n"
                    "Respond ONLY with a single valid JSON object populated with real values "
                    "for these exact keys (do NOT return a JSON Schema with 'properties' or "
                    "'type: object'):\n"
                    f"{field_template}"
                ),
            }
        )
        repaired = await self.chat_completion(
            repair_messages,
            stage=f"{stage}:repair",
            trace_id=trace_id,
            response_format={"type": "json_object"},
        )
        json_str = extract_json_payload(repaired.content)
        validated = response_model.model_validate_json(json_str)
        return validated, repaired.total_tokens
