"""Tiered structured LLM completion."""

import pytest
from common.agent_adapter import ExecutionStepError
from common.execution_timing import WorkerTimingAccumulator
from common.execution_usage import WorkerUsageAccumulator
from common.llm import ChatMessage, ChatModelPort, ChatResponse, TokenUsage
from workers.adapters.simple_schema import FALLBACK_SIMPLE_OUTPUT_SCHEMA, resolve_effective_schema
from workers.adapters.state_utils import parse_json_object_from_assistant_text
from workers.llm.structured import invoke_structured_output


class _JsonContentLLM(ChatModelPort):
    def __init__(self, content: str, *, usage=None) -> None:
        self._content = content
        self._usage = usage

    def bind_tools(self, tools):
        return self

    async def ainvoke(self, messages):
        return ChatResponse(content=self._content, usage=self._usage)


def test_resolve_effective_schema_uses_fallback():
    assert resolve_effective_schema(None) == FALLBACK_SIMPLE_OUTPUT_SCHEMA


def test_parse_json_object_strips_markdown_fence():
    raw = '```json\n{"summary": "ok"}\n```'
    assert parse_json_object_from_assistant_text(raw) == {"summary": "ok"}


def test_parse_json_object_extracts_object_from_preamble():
    raw = 'Here is the result:\n{"summary": "done"}'
    assert parse_json_object_from_assistant_text(raw) == {"summary": "done"}


@pytest.mark.asyncio
async def test_invoke_structured_output_json_mode_success():
    llm = _JsonContentLLM('{"summary": "hello"}')
    payload = await invoke_structured_output(
        llm,
        [ChatMessage(role="human", content="go")],
        FALLBACK_SIMPLE_OUTPUT_SCHEMA,
    )
    assert payload == {"summary": "hello"}


@pytest.mark.asyncio
async def test_invoke_structured_output_records_llm_ms():
    llm = _JsonContentLLM('{"summary": "hello"}')
    timing = WorkerTimingAccumulator()
    await invoke_structured_output(
        llm,
        [ChatMessage(role="human", content="go")],
        FALLBACK_SIMPLE_OUTPUT_SCHEMA,
        timing_acc=timing,
    )
    wire = timing.to_wire() or {}
    assert wire.get("worker", {}).get("llm_ms", 0) >= 0


@pytest.mark.asyncio
async def test_invoke_structured_output_admits_stringified_boolean():
    schema = {
        "type": "object",
        "required": ["feasible", "summary"],
        "properties": {
            "feasible": {"type": "boolean"},
            "summary": {"type": "string"},
        },
    }
    llm = _JsonContentLLM('{"feasible": "false", "summary": "no"}')
    payload = await invoke_structured_output(
        llm,
        [ChatMessage(role="human", content="go")],
        schema,
    )
    assert payload == {"feasible": False, "summary": "no"}


@pytest.mark.asyncio
async def test_invoke_structured_output_fails_on_unparseable_content():
    llm = _JsonContentLLM("not json at all")
    with pytest.raises(ExecutionStepError) as exc_info:
        await invoke_structured_output(
            llm,
            [ChatMessage(role="human", content="go")],
            FALLBACK_SIMPLE_OUTPUT_SCHEMA,
        )
    assert exc_info.value.error_details.get("code") == "structured_output_failed"
    assert exc_info.value.error_details.get("message")


@pytest.mark.asyncio
async def test_invoke_structured_output_enforces_token_budget():
    llm = _JsonContentLLM(
        '{"summary": "hello"}',
        usage=TokenUsage(prompt_tokens=80, completion_tokens=20, total_tokens=100),
    )
    usage_acc = WorkerUsageAccumulator()
    with pytest.raises(ExecutionStepError) as exc_info:
        await invoke_structured_output(
            llm,
            [ChatMessage(role="human", content="go")],
            FALLBACK_SIMPLE_OUTPUT_SCHEMA,
            usage_acc=usage_acc,
            max_step_tokens=50,
        )
    details = exc_info.value.error_details or {}
    assert details.get("code") == "STEP_TOKEN_LIMIT_EXCEEDED"
    assert details.get("tokens_used") == 100
    assert details.get("max_step_tokens") == 50
    assert usage_acc.total_tokens == 100


class _ScriptedJsonLLM(ChatModelPort):
    def __init__(self, contents: list[str]) -> None:
        self._contents = list(contents)
        self.ainvoke_calls = 0
        self.last_messages: list[ChatMessage] | None = None

    def bind_tools(self, tools):
        return self

    async def ainvoke(self, messages):
        self.ainvoke_calls += 1
        self.last_messages = list(messages)
        return ChatResponse(content=self._contents.pop(0))


@pytest.mark.asyncio
async def test_invoke_structured_output_soft_retries_then_succeeds(monkeypatch):
    from common.config import get_settings

    monkeypatch.setenv("WARDEN_LLM_SCHEMA_RETRY_ENABLED", "true")
    monkeypatch.setenv("WARDEN_LLM_SCHEMA_RETRY_MAX_ATTEMPTS", "3")
    get_settings.cache_clear()
    try:
        schema = {
            "type": "object",
            "required": ["summary"],
            "properties": {"summary": {"type": "string"}},
        }
        llm = _ScriptedJsonLLM(['{"wrong": "shape"}', '{"summary": "fixed"}'])
        payload = await invoke_structured_output(
            llm,
            [ChatMessage(role="human", content="go")],
            schema,
        )
        assert payload == {"summary": "fixed"}
        assert llm.ainvoke_calls == 2
        assert llm.last_messages is not None
        assert any(
            m.role == "human" and "output_schema validation" in m.content for m in llm.last_messages
        )
    finally:
        monkeypatch.delenv("WARDEN_LLM_SCHEMA_RETRY_ENABLED", raising=False)
        monkeypatch.delenv("WARDEN_LLM_SCHEMA_RETRY_MAX_ATTEMPTS", raising=False)
        get_settings.cache_clear()


@pytest.mark.asyncio
async def test_invoke_structured_output_soft_retry_exhausted(monkeypatch):
    from common.config import get_settings

    monkeypatch.setenv("WARDEN_LLM_SCHEMA_RETRY_ENABLED", "true")
    monkeypatch.setenv("WARDEN_LLM_SCHEMA_RETRY_MAX_ATTEMPTS", "2")
    get_settings.cache_clear()
    try:
        schema = {
            "type": "object",
            "required": ["summary"],
            "properties": {"summary": {"type": "string"}},
        }
        llm = _ScriptedJsonLLM(['{"wrong": "a"}', '{"wrong": "b"}'])
        with pytest.raises(ExecutionStepError) as exc_info:
            await invoke_structured_output(
                llm,
                [ChatMessage(role="human", content="go")],
                schema,
            )
        assert exc_info.value.error_details.get("code") == "OUTPUT_SCHEMA_VALIDATION_FAILED"
        assert llm.ainvoke_calls == 2
    finally:
        monkeypatch.delenv("WARDEN_LLM_SCHEMA_RETRY_ENABLED", raising=False)
        monkeypatch.delenv("WARDEN_LLM_SCHEMA_RETRY_MAX_ATTEMPTS", raising=False)
        get_settings.cache_clear()


@pytest.mark.asyncio
async def test_invoke_structured_output_soft_retry_disabled(monkeypatch):
    from common.config import get_settings

    monkeypatch.setenv("WARDEN_LLM_SCHEMA_RETRY_ENABLED", "false")
    get_settings.cache_clear()
    try:
        schema = {
            "type": "object",
            "required": ["summary"],
            "properties": {"summary": {"type": "string"}},
        }
        llm = _ScriptedJsonLLM(['{"wrong": "shape"}', '{"summary": "unused"}'])
        with pytest.raises(ExecutionStepError) as exc_info:
            await invoke_structured_output(
                llm,
                [ChatMessage(role="human", content="go")],
                schema,
            )
        assert exc_info.value.error_details.get("code") == "OUTPUT_SCHEMA_VALIDATION_FAILED"
        assert llm.ainvoke_calls == 1
    finally:
        monkeypatch.delenv("WARDEN_LLM_SCHEMA_RETRY_ENABLED", raising=False)
        get_settings.cache_clear()


class _RejectedRequestError(Exception):
    def __init__(self, status_code: int) -> None:
        super().__init__(f"HTTP {status_code}")
        self.status_code = status_code


class _NativeLLM(ChatModelPort):
    """Native structured output gives ``native``; the prompt fallback gives ``fallback``."""

    def __init__(self, native, fallback=None) -> None:
        self._native = native
        self._fallback = fallback
        self.fallback_calls = 0

    def bind_tools(self, tools):
        return self

    async def ainvoke_json(self, messages, schema):
        if isinstance(self._native, Exception):
            raise self._native
        return self._native

    async def ainvoke(self, messages):
        self.fallback_calls += 1
        return self._fallback


_SCHEMA = {
    "type": "object",
    "required": ["summary"],
    "properties": {"summary": {"type": "string"}, "note": {"type": "string"}},
}
_GO = [ChatMessage(role="human", content="go")]


def _usage(total: int) -> TokenUsage:
    return TokenUsage(prompt_tokens=total, total_tokens=total)


async def test_native_answer_is_used_and_stand_in_nulls_dropped():
    llm = _NativeLLM(ChatResponse(content='{"summary": "ok", "note": null}'))
    assert await invoke_structured_output(llm, _GO, _SCHEMA) == {"summary": "ok"}
    assert llm.fallback_calls == 0


@pytest.mark.parametrize(
    "native",
    [None, _RejectedRequestError(400), ChatResponse(content=None, usage=_usage(7))],
)
async def test_falls_back_to_asking_in_the_prompt(native):
    llm = _NativeLLM(native, ChatResponse(content='{"summary": "ok"}', usage=_usage(5)))
    usage_acc = WorkerUsageAccumulator()
    payload = await invoke_structured_output(llm, _GO, _SCHEMA, usage_acc=usage_acc)
    assert payload == {"summary": "ok"}
    # A native answer that could not be used was still paid for.
    assert usage_acc.total_tokens == (12 if isinstance(native, ChatResponse) else 5)


@pytest.mark.parametrize("error", [_RejectedRequestError(401), ConnectionError("down")])
async def test_other_provider_failures_are_not_retried_in_the_prompt(error):
    llm = _NativeLLM(error)
    with pytest.raises(type(error)):
        await invoke_structured_output(llm, _GO, _SCHEMA)
    assert llm.fallback_calls == 0


@pytest.mark.parametrize(
    ("finish", "code"), [("truncated", "MODEL_OUTPUT_TRUNCATED"), ("refused", "MODEL_REFUSED")]
)
async def test_unfinished_answer_fails_the_step(finish, code):
    llm = _NativeLLM(ChatResponse(content='{"summary": "o"}', usage=_usage(9), finish=finish))
    usage_acc = WorkerUsageAccumulator()
    with pytest.raises(ExecutionStepError) as exc_info:
        await invoke_structured_output(llm, _GO, _SCHEMA, usage_acc=usage_acc)
    assert exc_info.value.error_details["code"] == code
    assert usage_acc.total_tokens == 9
