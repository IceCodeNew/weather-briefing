from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any

import pendulum
import pytest
from any_llm.exceptions import AnyLLMError, LengthFinishReasonError

from weather_briefing.llm import (
    AnyLLMStructuredProvider,
    FallbackLLMProvider,
    LazyServiceStatusLLM,
    LLMError,
    LLMOutputLimitError,
    LLMRequestError,
    LLMStructuredOutput,
    NotificationDecisionOutput,
    create_any_llm_provider,
    decode_response,
    parse_result,
    structured_output_request,
    validate_any_llm_provider,
)


def _valid_briefing_json() -> dict[str, object]:
    return {
        "headline": "Sunny",
        "headline_source_ids": ["w1"],
        "conclusions": [{"text": "High 28C", "source_ids": ["w1"]}],
        "active_warnings": [
            {"id": "warn-1", "title": "Heat", "status": "Yellow", "detail": "Hot", "source_ids": ["w1"]}
        ],
        "resolved_warning_ids": [],
        "disaster_tracking": [],
        "advice": [{"topic": "clothing", "text": "Light shirt", "source_ids": ["w1"]}],
    }


def test_structured_output_request_decode_and_parse_result() -> None:
    msgs, fmt = structured_output_request([{"role": "user", "content": "{}"}], NotificationDecisionOutput)
    assert fmt == {"type": "json_object"}
    assert "should_notify" in msgs[-1]["content"]
    with pytest.raises(ValueError, match="final user message"):
        structured_output_request([{"role": "system", "content": "x"}], NotificationDecisionOutput)

    parsed_obj = NotificationDecisionOutput(should_notify=True)
    assert (
        decode_response(
            SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(parsed=parsed_obj))]),
            NotificationDecisionOutput,
        )
        is parsed_obj
    )
    raw_resp = SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content='{"should_notify": false}'))])
    assert decode_response(raw_resp, NotificationDecisionOutput).should_notify is False

    for bad_resp, exc_cls in (
        (SimpleNamespace(choices=[]), LLMRequestError),
        (SimpleNamespace(choices=[SimpleNamespace(message=None)]), LLMRequestError),
        (SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content="  "))]), LLMRequestError),
        (
            SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content='{"should_notify": "yes"}'))]),
            LLMError,
        ),
    ):
        with pytest.raises(exc_cls):
            decode_response(bad_resp, NotificationDecisionOutput)

    now = pendulum.datetime(2026, 7, 1, 8, 0, tz="UTC")
    res = parse_result(_valid_briefing_json(), now, {"w1"})
    assert res.headline == "Sunny"
    assert res.active_warnings[0].id == "warn-1"
    with pytest.raises(LLMError, match="unknown source IDs"):
        parse_result(_valid_briefing_json(), now, {"other"})
    with pytest.raises(LLMError, match="schema validation"):
        parse_result({"headline": ""}, now, {"w1"})


async def test_any_llm_structured_provider_operations_errors_and_close() -> None:
    closed: list[str] = []

    class _SubResource:
        async def aclose(self) -> None:
            closed.append("sub")

    class _FakeClient:
        def __init__(self, responses: list[object]) -> None:
            self._responses = list(responses)
            self.http = _SubResource()

        async def acompletion(self, **kwargs: object) -> object:
            item = self._responses.pop(0)
            if isinstance(item, Exception):
                raise item
            return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=json.dumps(item)))])

    fake_completion: Any = SimpleNamespace()
    client = _FakeClient(
        [
            _valid_briefing_json(),
            {"should_notify": True},
            {"title": "标题", "body": "内容"},
            LengthFinishReasonError(completion=fake_completion, message="cut off"),
            AnyLLMError("upstream down"),
            RuntimeError("unexpected"),
        ]
    )
    provider = AnyLLMStructuredProvider(
        client,
        provider="deepseek",
        model="deepseek-chat",
        max_output_tokens=4096,
        owns_client=True,
        normalize_completion_errors=True,
    )
    assert (await provider.summarize("sys", {}))["headline"] == "Sunny"
    assert await provider.decide_notification("sys", {}) is True
    assert await provider.translate_service_status("Title", "Body", "zh-CN") == ("标题", "内容")

    with pytest.raises(ValueError, match="Unsupported service-status translation language"):
        await provider.translate_service_status("T", "B", "fr")
    with pytest.raises(LLMOutputLimitError):
        await provider.summarize("sys", {})
    with pytest.raises(LLMRequestError):
        await provider.summarize("sys", {})
    with pytest.raises(LLMRequestError):
        await provider.summarize("sys", {})

    await provider.aclose()
    assert closed == ["sub"]

    with pytest.raises(ValueError, match="Unsupported"):
        validate_any_llm_provider("no-such-provider")
    with pytest.raises(ValueError, match="JSON Object"):
        create_any_llm_provider("anthropic", "claude", 1024)
    with pytest.raises(ValueError, match="Custom headers"):
        validate_any_llm_provider("gemini", extra_headers={"X-A": "1"})


async def test_fallback_and_lazy_service_status_llm_failover_and_cleanup() -> None:
    calls: list[str] = []

    class _StubLLM:
        def __init__(self, name: str, *, fail: Exception | None = None, close_err: Exception | None = None) -> None:
            self._name, self._fail, self._close_err = name, fail, close_err

        async def summarize(self, system_prompt: str, payload: dict[str, object]) -> dict[str, object]:
            calls.append(f"{self._name}:summarize")
            if self._fail is not None:
                raise self._fail
            return {"ok": True}

        async def decide_notification(self, system_prompt: str, payload: dict[str, object]) -> bool:
            calls.append(f"{self._name}:decide")
            return True

        async def translate_service_status(self, title: str, body: str, target_language: str) -> tuple[str, str]:
            calls.append(f"{self._name}:translate")
            return title, body

        async def aclose(self) -> None:
            calls.append(f"{self._name}:close")
            if self._close_err is not None:
                raise self._close_err

    # Schema error does NOT trigger fallback
    p_schema = FallbackLLMProvider(
        _StubLLM("p", fail=LLMError("bad json")), _StubLLM("f"), primary_name="p", fallback_name="f"
    )
    with pytest.raises(LLMError):
        await p_schema.summarize("s", {})
    assert calls == ["p:summarize"]

    # Request error triggers sticky failover
    calls.clear()
    fb = FallbackLLMProvider(
        _StubLLM("p", fail=LLMRequestError("timeout"), close_err=RuntimeError("c1")),
        _StubLLM("f", close_err=RuntimeError("c2")),
        primary_name="p",
        fallback_name="f",
    )
    assert await fb.summarize("s", {}) == {"ok": True}
    assert await fb.decide_notification("s", {}) is True
    assert await fb.translate_service_status("T", "B", "en") == ("T", "B")
    assert calls == ["p:summarize", "f:summarize", "f:decide", "f:translate"]
    with pytest.raises(ExceptionGroup):
        await fb.aclose()

    # LazyServiceStatusLLM defers instantiation until first call
    created = 0

    async def make_llm() -> _StubLLM:
        nonlocal created
        created += 1
        return _StubLLM("lazy")

    lazy = LazyServiceStatusLLM(make_llm)
    await lazy.aclose()
    assert created == 0
    assert await lazy.decide_notification("s", {}) is True
    assert await lazy.translate_service_status("T", "B", "en") == ("T", "B")
    assert created == 1
    await lazy.aclose()
    assert isinstance(LLMStructuredOutput.model_validate(_valid_briefing_json()), LLMStructuredOutput)
