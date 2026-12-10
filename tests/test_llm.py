from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest
from any_llm.exceptions import AnyLLMError, LengthFinishReasonError

from weather_briefing.llm import (
    AnyLLMStructuredProvider,
    FallbackLLMProvider,
    LazyServiceStatusLLM,
    LLMError,
    LLMOutputLimitError,
    LLMRequestError,
    NotificationDecisionOutput,
    create_any_llm_provider,
    decode_response,
    validate_any_llm_provider,
)


async def test_any_llm_provider_validation_and_error_classification() -> None:
    with pytest.raises(ValueError, match="Unsupported"):
        validate_any_llm_provider("no-such-provider")
    with pytest.raises(ValueError, match="JSON Object"):
        create_any_llm_provider("anthropic", "claude", 1024)
    with pytest.raises(ValueError, match="Custom headers"):
        validate_any_llm_provider("gemini", extra_headers={"X-A": "1"})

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

    closed: list[str] = []

    class _SubResource:
        async def aclose(self) -> None:
            closed.append("sub")

    class _ErrorClient:
        def __init__(self, errors: list[Exception]) -> None:
            self._errors = list(errors)
            self.http = _SubResource()

        async def acompletion(self, **kwargs: object) -> object:
            raise self._errors.pop(0)

    fake_completion: Any = SimpleNamespace()
    provider = AnyLLMStructuredProvider(
        _ErrorClient(
            [
                LengthFinishReasonError(completion=fake_completion, message="cut off"),
                AnyLLMError("upstream down"),
                RuntimeError("unexpected"),
            ]
        ),
        provider="deepseek",
        model="deepseek-chat",
        max_output_tokens=4096,
        owns_client=True,
        normalize_completion_errors=True,
    )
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


async def test_fallback_error_routing_cleanup_and_lazy_instantiation() -> None:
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

    p_schema = FallbackLLMProvider(
        _StubLLM("p", fail=LLMError("bad json")), _StubLLM("f"), primary_name="p", fallback_name="f"
    )
    with pytest.raises(LLMError):
        await p_schema.summarize("s", {})
    assert calls == ["p:summarize"]

    fb = FallbackLLMProvider(
        _StubLLM("p", close_err=RuntimeError("c1")),
        _StubLLM("f", close_err=RuntimeError("c2")),
        primary_name="p",
        fallback_name="f",
    )
    with pytest.raises(ExceptionGroup):
        await fb.aclose()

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
