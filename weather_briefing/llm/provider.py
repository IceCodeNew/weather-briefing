from __future__ import annotations

import asyncio
import json
import logging
from contextlib import AsyncExitStack
from inspect import isawaitable
from typing import TYPE_CHECKING, Any, TypeVar

from any_llm import AnyLLM
from any_llm.exceptions import AnyLLMError, LengthFinishReasonError
from pydantic import BaseModel, ValidationError

from weather_briefing.api_client import api_call_context
from weather_briefing.models import RenderedTextDiagnostics  # noqa: TC001

from .schema import (
    LLMOutputLimitError,
    LLMProvider,
    LLMRequestError,
    LLMStructuredOutput,
    NotificationDecisionOutput,
    ServiceStatusTranslationOutput,
    decode_response,
    serialize_llm_payload,
)

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Mapping

    from weather_briefing.config import Settings

_LOGGER = logging.getLogger("weather_briefing.llm")
_ModelT = TypeVar("_ModelT", bound=BaseModel)
_ResultT = TypeVar("_ResultT")

UNSUPPORTED_JSON_OBJECT_PROVIDERS = frozenset(
    {
        "anthropic",
        "azure",
        "azureanthropic",
        "bedrock",
        "cerebras",
        "cohere",
        "gemini",
        "groq",
        "huggingface",
        "liner",
        "lmstudio",
        "mistral",
        "ollama",
        "sagemaker",
        "sarvam",
        "together",
        "vertexai",
        "vertexaianthropic",
        "watsonx",
        "xai",
    }
)
UNSUPPORTED_DEFAULT_HEADER_PROVIDERS = frozenset(
    {
        "azure",
        "bedrock",
        "cohere",
        "gemini",
        "huggingface",
        "liner",
        "lmstudio",
        "mistral",
        "ollama",
        "sagemaker",
        "sarvam",
        "vertexai",
        "watsonx",
        "xai",
    }
)
_TRANSLATION_LANGUAGES = {"en": "English", "ja": "Japanese", "zh-CN": "Simplified Chinese"}


def structured_output_request(
    messages: list[dict[str, str]],
    response_format: type[BaseModel],
) -> tuple[list[dict[str, str]], dict[str, object]]:
    if not messages or messages[-1].get("role") != "user":
        msg = "JSON Object structured output requires a final user message"
        raise ValueError(msg)
    content = messages[-1].get("content")
    if not isinstance(content, str):
        msg = "JSON Object structured output final user message must include string content"
        raise ValueError(msg)  # noqa: TRY004
    schema = json.dumps(response_format.model_json_schema(), ensure_ascii=False, separators=(",", ":"))
    final_message = {
        **messages[-1],
        "content": (
            f"{content}\n\n"
            "Return only a JSON object matching this JSON Schema exactly. "
            "Do not wrap it in Markdown fences.\n"
            f"{schema}"
        ),
    }
    return [*messages[:-1], final_message], {"type": "json_object"}


async def _close_resource(resource: object) -> bool:
    close = getattr(resource, "aclose", None)
    if not callable(close):
        close = getattr(resource, "close", None)
    if not callable(close):
        return False
    try:
        result = close()
        if isawaitable(result):
            await result
    except Exception as exc:  # noqa: BLE001
        _LOGGER.warning(
            "Failed to close LLM SDK resource type=%s error_type=%s", type(resource).__name__, type(exc).__name__
        )
        return False
    return True


def _sensitive_diagnostics_enabled(diagnostics: RenderedTextDiagnostics | None) -> bool:
    if diagnostics is None or not _LOGGER.isEnabledFor(logging.DEBUG):
        return False
    try:
        return diagnostics.rendered_text_logging_enabled()
    except Exception:
        _LOGGER.warning("Sensitive LLM diagnostic state check failed", exc_info=True)
        return False


class AnyLLMStructuredProvider:
    def __init__(  # noqa: PLR0913
        self,
        client: Any,  # noqa: ANN401
        *,
        provider: str,
        model: str,
        max_output_tokens: int,
        diagnostics: RenderedTextDiagnostics | None = None,
        owns_client: bool = False,
        normalize_completion_errors: bool = False,
    ) -> None:
        self._client = client
        self._provider = provider
        self._model = model
        self._max_output_tokens = max_output_tokens
        self._diagnostics = diagnostics
        self._owns_client = owns_client
        self._normalize_completion_errors = normalize_completion_errors

    @property
    def provider(self) -> str:
        return self._provider

    async def _request_structured(
        self,
        messages: list[dict[str, str]],
        response_format: type[_ModelT],
        *,
        temperature: float,
        max_tokens: int,
        label: str,
    ) -> _ModelT:
        req_messages, req_format = structured_output_request(messages, response_format)
        try:
            with api_call_context(self._provider, "chat-completions"):
                if isinstance(self._client, AnyLLM):
                    response = await self._client.acompletion(
                        model=self._model,
                        messages=[dict(m) for m in req_messages],
                        response_format=req_format,
                        stream=False,
                        temperature=temperature,
                        max_tokens=max_tokens,
                    )
                else:
                    response = await self._client.acompletion(
                        model=self._model,
                        messages=req_messages,
                        response_format=req_format,
                        temperature=temperature,
                        max_tokens=max_tokens,
                    )
        except LengthFinishReasonError as exc:
            _LOGGER.warning(
                "%s reached output token limit: provider=%s model=%r max_output_tokens=%d error_type=%s",
                label,
                self._provider,
                self._model,
                max_tokens,
                type(exc).__name__,
            )
            msg = f"{label} reached output token limit"
            raise LLMOutputLimitError(msg) from exc
        except ValidationError:
            raise
        except AnyLLMError as exc:
            msg = f"{label} request failed"
            raise LLMRequestError(msg) from exc
        except Exception as exc:
            if self._normalize_completion_errors:
                msg = f"{label} request failed"
                raise LLMRequestError(msg) from exc
            raise
        return decode_response(response, response_format)

    async def summarize(self, system_prompt: str, payload: dict[str, object]) -> dict[str, object]:
        log_sensitive = _sensitive_diagnostics_enabled(self._diagnostics)
        _LOGGER.debug(
            "LLM request prepared: provider=%s model=%r max_output_tokens=%d",
            self._provider,
            self._model,
            self._max_output_tokens,
        )
        if log_sensitive:
            _LOGGER.debug(
                "Sensitive LLM request diagnostic: provider=%s model=%s system_prompt=%r payload=%r",
                self._provider,
                self._model,
                system_prompt,
                payload,
            )
        parsed = await self._request_structured(
            [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": serialize_llm_payload(payload)},
            ],
            LLMStructuredOutput,
            temperature=0.2,
            max_tokens=self._max_output_tokens,
            label="LLM response",
        )
        result_payload = parsed.model_dump(mode="json")
        if log_sensitive:
            _LOGGER.debug(
                "Sensitive LLM response diagnostic: provider=%s model=%s payload=%r",
                self._provider,
                self._model,
                result_payload,
            )
        return result_payload

    async def decide_notification(self, system_prompt: str, payload: dict[str, object]) -> bool:
        parsed = await self._request_structured(
            [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": serialize_llm_payload(payload)},
            ],
            NotificationDecisionOutput,
            temperature=0.0,
            max_tokens=min(self._max_output_tokens, 256),
            label="LLM notification decision",
        )
        return parsed.should_notify

    async def translate_service_status(self, title: str, body: str, target_language: str) -> tuple[str, str]:
        language_name = _TRANSLATION_LANGUAGES.get(target_language)
        if language_name is None:
            msg = f"Unsupported service-status translation language: {target_language}"
            raise ValueError(msg)
        parsed = await self._request_structured(
            [
                {
                    "role": "system",
                    "content": (
                        f"Translate the official service-incident explanation into concise {language_name}. "
                        "Preserve product names, incident facts, status, times, and technical terms. "
                        "Do not add analysis, advice, or facts. Return only the requested JSON object."
                    ),
                },
                {"role": "user", "content": serialize_llm_payload({"title": title, "body": body})},
            ],
            ServiceStatusTranslationOutput,
            temperature=0.0,
            max_tokens=min(self._max_output_tokens, 2048),
            label="LLM translation",
        )
        return parsed.title, parsed.body

    async def aclose(self) -> None:
        if not self._owns_client or await _close_resource(self._client):
            return
        attrs = getattr(self._client, "__dict__", None)
        if not isinstance(attrs, dict):
            _LOGGER.debug("LLM SDK resource has no discoverable nested resources type=%s", type(self._client).__name__)
            return
        seen = {id(self._client)}
        for resource in attrs.values():
            if id(resource) not in seen:
                seen.add(id(resource))
                await _close_resource(resource)


def create_any_llm_provider(  # noqa: PLR0913
    provider: str,
    model: str,
    max_output_tokens: int,
    *,
    api_key: str | None = None,
    api_base: str | None = None,
    extra_headers: Mapping[str, str] | None = None,
    diagnostics: RenderedTextDiagnostics | None = None,
) -> AnyLLMStructuredProvider:
    provider_class = AnyLLM.get_provider_class(provider)
    canonical = provider_class.PROVIDER_NAME
    if not provider_class.SUPPORTS_COMPLETION:
        msg = f"any-llm provider does not support completion: {canonical}"
        raise ValueError(msg)
    if extra_headers and canonical in UNSUPPORTED_DEFAULT_HEADER_PROVIDERS:
        msg = f"Custom headers are not supported for any-llm provider: {canonical}"
        raise ValueError(msg)
    if canonical in UNSUPPORTED_JSON_OBJECT_PROVIDERS:
        msg = f"any-llm provider does not support required JSON Object output: {canonical}"
        raise ValueError(msg)
    sdk_client = (
        AnyLLM.create(canonical, api_key=api_key, api_base=api_base, default_headers=extra_headers)
        if extra_headers
        else AnyLLM.create(canonical, api_key=api_key, api_base=api_base)
    )
    return AnyLLMStructuredProvider(
        sdk_client,
        provider=canonical,
        model=model,
        max_output_tokens=max_output_tokens,
        diagnostics=diagnostics,
        owns_client=True,
        normalize_completion_errors=True,
    )


class FallbackLLMProvider:
    # Sticky one-way failover after a primary request error; see docs/notes.md.

    def __init__(
        self,
        primary: LLMProvider,
        fallback: LLMProvider,
        *,
        primary_name: str,
        fallback_name: str,
    ) -> None:
        self._primary = primary
        self._fallback = fallback
        self._primary_name = primary_name
        self._fallback_name = fallback_name
        self._using_fallback = False
        self._transition_lock = asyncio.Lock()

    async def _request(
        self,
        operation: str,
        primary_call: Callable[[], Awaitable[_ResultT]],
        fallback_call: Callable[[], Awaitable[_ResultT]],
    ) -> _ResultT:
        if self._using_fallback:
            return await fallback_call()
        async with self._transition_lock:
            if self._using_fallback:
                return await fallback_call()
            try:
                return await primary_call()
            except LLMRequestError as exc:
                self._using_fallback = True
                _LOGGER.warning(
                    "Primary LLM request failed; trying fallback operation=%s primary=%s fallback=%s error_type=%s",
                    operation,
                    self._primary_name,
                    self._fallback_name,
                    type(exc.__cause__ or exc).__name__,
                )
                return await fallback_call()

    async def summarize(self, system_prompt: str, payload: dict[str, object]) -> dict[str, object]:
        return await self._request(
            "summarize",
            lambda: self._primary.summarize(system_prompt, payload),
            lambda: self._fallback.summarize(system_prompt, payload),
        )

    async def decide_notification(self, system_prompt: str, payload: dict[str, object]) -> bool:
        return await self._request(
            "decide-notification",
            lambda: self._primary.decide_notification(system_prompt, payload),
            lambda: self._fallback.decide_notification(system_prompt, payload),
        )

    async def translate_service_status(self, title: str, body: str, target_language: str) -> tuple[str, str]:
        return await self._request(
            "translate-service-status",
            lambda: self._primary.translate_service_status(title, body, target_language),
            lambda: self._fallback.translate_service_status(title, body, target_language),
        )

    async def aclose(self) -> None:
        errors: list[Exception] = []
        cancelled: asyncio.CancelledError | None = None
        for target in (self._primary, self._fallback):
            try:
                await target.aclose()
            except asyncio.CancelledError as exc:
                if cancelled is None:
                    cancelled = exc
                else:
                    _LOGGER.warning("Fallback LLM provider cleanup was cancelled while preserving primary cancellation")
            except Exception as exc:  # noqa: BLE001
                if cancelled is not None:
                    _LOGGER.warning(
                        "Failed to close LLM provider during cancellation error_type=%s", type(exc).__name__
                    )
                else:
                    errors.append(exc)
        if cancelled is not None:
            if errors:
                _LOGGER.warning(
                    "Fallback LLM provider cleanup was cancelled after close failure "
                    "primary=%s fallback=%s error_type=%s",
                    self._primary_name,
                    self._fallback_name,
                    type(errors[0]).__name__,
                )
            raise cancelled
        if len(errors) == 1:
            raise errors[0]
        if errors:
            msg = "Failed to close fallback LLM providers"
            raise ExceptionGroup(msg, errors)


class LazyServiceStatusLLM:
    def __init__(self, factory: Callable[[], Awaitable[LLMProvider]]) -> None:
        self._factory = factory
        self._provider: LLMProvider | None = None

    async def _get(self) -> LLMProvider:
        if self._provider is None:
            self._provider = await self._factory()
        return self._provider

    async def decide_notification(self, system_prompt: str, payload: dict[str, object]) -> bool:
        return await (await self._get()).decide_notification(system_prompt, payload)

    async def translate_service_status(self, title: str, body: str, target_language: str) -> tuple[str, str]:
        return await (await self._get()).translate_service_status(title, body, target_language)

    async def aclose(self) -> None:
        if self._provider is not None:
            await self._provider.aclose()


async def create_llm_provider(
    settings: Settings,
    diagnostics: RenderedTextDiagnostics | None = None,
) -> LLMProvider:
    primary = create_any_llm_provider(
        settings.llm_provider,
        settings.llm_model,
        settings.llm_max_output_tokens,
        api_key=settings.api_key,
        api_base=settings.llm_base_url,
        extra_headers=settings.llm_extra_headers,
        diagnostics=diagnostics,
    )
    if settings.llm_fallback_provider is None or settings.llm_fallback_model is None:
        return primary
    async with AsyncExitStack() as stack:
        stack.push_async_callback(primary.aclose)
        fallback = create_any_llm_provider(
            settings.llm_fallback_provider,
            settings.llm_fallback_model,
            settings.llm_max_output_tokens,
            extra_headers=settings.llm_fallback_extra_headers,
            diagnostics=diagnostics,
        )
        stack.push_async_callback(fallback.aclose)
        provider = FallbackLLMProvider(
            primary,
            fallback,
            primary_name=settings.llm_provider,
            fallback_name=settings.llm_fallback_provider,
        )
        stack.pop_all()
        return provider
