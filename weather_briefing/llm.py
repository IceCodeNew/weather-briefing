from __future__ import annotations

import asyncio
import json
import logging
from contextlib import AsyncExitStack
from inspect import isawaitable
from typing import TYPE_CHECKING, Annotated, Any, Literal, Protocol, TypeAlias, TypeVar

from any_llm import AnyLLM
from any_llm.exceptions import AnyLLMError, LengthFinishReasonError
from pydantic import AfterValidator, BaseModel, ConfigDict, Field, ValidationError

from .api_client import api_call_context
from .models import Advice, AdviceTopic, BriefingResult, Conclusion, RenderedTextDiagnostics, WeatherWarning
from .time_utils import require_aware_datetime

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Mapping

    import pendulum

    from .config import Settings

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


class LLMError(RuntimeError):
    pass


class LLMRequestError(LLMError):
    pass


class LLMOutputLimitError(LLMError):
    pass


class LLMProvider(Protocol):
    async def summarize(self, system_prompt: str, payload: dict[str, object]) -> dict[str, object]: ...
    async def decide_notification(self, system_prompt: str, payload: dict[str, object]) -> bool: ...
    async def translate_service_status(self, title: str, body: str, target_language: str) -> tuple[str, str]: ...
    async def aclose(self) -> None: ...


def serialize_llm_payload(payload: object) -> str:
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))


def _non_empty(value: str) -> str:
    if not value.strip():
        msg = "must not be empty"
        raise ValueError(msg)
    return value


NonEmptyString: TypeAlias = Annotated[str, AfterValidator(_non_empty)]
CitedSourceIds: TypeAlias = Annotated[list[NonEmptyString], Field(min_length=1)]


class _StrictPayload(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class SourcedTextPayload(_StrictPayload):
    text: NonEmptyString
    source_ids: CitedSourceIds


class WarningPayload(_StrictPayload):
    id: NonEmptyString
    title: NonEmptyString
    status: NonEmptyString
    detail: NonEmptyString
    source_ids: CitedSourceIds


class AdvicePayload(SourcedTextPayload):
    topic: Literal["clothing", "dehumidification", "exercise", "mask", "allergen"]


class ServiceStatusTranslationOutput(_StrictPayload):
    title: NonEmptyString
    body: NonEmptyString


class NotificationDecisionOutput(_StrictPayload):
    should_notify: bool


class LLMStructuredOutput(_StrictPayload):
    headline: NonEmptyString
    headline_source_ids: CitedSourceIds
    conclusions: list[SourcedTextPayload]
    active_warnings: list[WarningPayload]
    resolved_warning_ids: list[NonEmptyString]
    disaster_tracking: list[SourcedTextPayload]
    advice: list[AdvicePayload]


_REQUEST_OPTIONS: dict[type[BaseModel], tuple[float, int | None, str]] = {
    LLMStructuredOutput: (0.2, None, "LLM response"),
    NotificationDecisionOutput: (0.0, 256, "LLM notification decision"),
    ServiceStatusTranslationOutput: (0.0, 2048, "LLM translation"),
}


def _schema_error(exc: ValidationError) -> LLMError:
    loc = ".".join(str(part) for part in exc.errors()[0]["loc"])
    return LLMError(f"LLM response schema validation failed at {loc}")


def decode_response(response: object, model_cls: type[_ModelT]) -> _ModelT:
    choices = getattr(response, "choices", None)
    if not isinstance(choices, list) or not choices:
        msg = "LLM returned no completion choices"
        raise LLMRequestError(msg)
    message = getattr(choices[0], "message", None)
    if message is None:
        msg = "LLM completion choice is missing a message"
        raise LLMRequestError(msg)
    parsed = getattr(message, "parsed", None)
    if isinstance(parsed, model_cls):
        return parsed
    content = getattr(message, "content", None)
    if not isinstance(content, str) or not content.strip():
        msg = "LLM returned empty JSON content"
        raise LLMRequestError(msg)
    try:
        return model_cls.model_validate_json(content)
    except ValidationError as exc:
        raise _schema_error(exc) from exc


def parse_result(payload: Mapping[str, Any], now: pendulum.DateTime, valid_source_ids: set[str]) -> BriefingResult:
    require_aware_datetime(now, context="Briefing result time")
    try:
        structured = LLMStructuredOutput.model_validate(payload)
    except ValidationError as exc:
        raise _schema_error(exc) from exc

    def cited(sids: list[str]) -> tuple[str, ...]:
        if unknown := set(sids) - valid_source_ids:
            msg = f"Model cited unknown source IDs: {sorted(unknown)}"
            raise LLMError(msg)
        return tuple(sids)

    return BriefingResult(
        headline=structured.headline,
        headline_source_ids=cited(structured.headline_source_ids),
        conclusions=tuple(Conclusion(v.text, cited(v.source_ids)) for v in structured.conclusions),
        active_warnings=tuple(
            WeatherWarning(v.id, v.title, v.status, v.detail, cited(v.source_ids), now)
            for v in structured.active_warnings
        ),
        resolved_warning_ids=tuple(structured.resolved_warning_ids),
        advice=tuple(Advice(AdviceTopic(v.topic), v.text, cited(v.source_ids)) for v in structured.advice),
        disaster_tracking=tuple(Conclusion(v.text, cited(v.source_ids)) for v in structured.disaster_tracking),
        raw_payload=structured.model_dump(mode="json"),
    )


def structured_output_request(
    messages: list[dict[str, str]],
    response_format: type[BaseModel],
) -> tuple[list[dict[str, str]], dict[str, object]]:
    if (
        not messages
        or messages[-1].get("role") != "user"
        or not isinstance(content := messages[-1].get("content"), str)
    ):
        msg = "JSON Object structured output requires a final user message with string content"
        raise ValueError(msg)
    schema = json.dumps(response_format.model_json_schema(), ensure_ascii=False, separators=(",", ":"))
    prompt_suffix = (
        f"\n\nReturn only a JSON object matching this JSON Schema exactly. Do not wrap it in Markdown fences.\n{schema}"
    )
    return [*messages[:-1], {**messages[-1], "content": content + prompt_suffix}], {"type": "json_object"}


async def _close_resource(resource: object) -> bool:
    close = getattr(resource, "aclose", None)
    if not callable(close):
        close = getattr(resource, "close", None)
    if not callable(close):
        return False
    try:
        res = close()
        if isawaitable(res):
            await res
    except Exception as exc:  # noqa: BLE001
        _LOGGER.warning(
            "Failed to close LLM SDK resource type=%s error_type=%s", type(resource).__name__, type(exc).__name__
        )
        return False
    return True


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

    def _sensitive_enabled(self) -> bool:
        if self._diagnostics is None or not _LOGGER.isEnabledFor(logging.DEBUG):
            return False
        try:
            return self._diagnostics.rendered_text_logging_enabled()
        except Exception:
            _LOGGER.warning("Sensitive LLM diagnostic state check failed", exc_info=True)
            return False

    async def _request(
        self,
        system_prompt: str,
        user_payload: object,
        model_cls: type[_ModelT],
    ) -> _ModelT:
        temperature, token_cap, label = _REQUEST_OPTIONS[model_cls]
        max_tokens = self._max_output_tokens if token_cap is None else min(self._max_output_tokens, token_cap)
        messages = [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": serialize_llm_payload(user_payload)},
        ]
        req_msgs, req_fmt = structured_output_request(messages, model_cls)
        extra: dict[str, object] = {"stream": False} if isinstance(self._client, AnyLLM) else {}
        try:
            with api_call_context(self._provider, "chat-completions"):
                response = await self._client.acompletion(
                    model=self._model,
                    messages=req_msgs,
                    response_format=req_fmt,
                    temperature=temperature,
                    max_tokens=max_tokens,
                    **extra,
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
        return decode_response(response, model_cls)

    async def summarize(self, system_prompt: str, payload: dict[str, object]) -> dict[str, object]:
        log_sensitive = self._sensitive_enabled()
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
        parsed = await self._request(system_prompt, payload, LLMStructuredOutput)
        result = parsed.model_dump(mode="json")
        if log_sensitive:
            _LOGGER.debug(
                "Sensitive LLM response diagnostic: provider=%s model=%s payload=%r",
                self._provider,
                self._model,
                result,
            )
        return result

    async def decide_notification(self, system_prompt: str, payload: dict[str, object]) -> bool:
        return (await self._request(system_prompt, payload, NotificationDecisionOutput)).should_notify

    async def translate_service_status(self, title: str, body: str, target_language: str) -> tuple[str, str]:
        language_name = _TRANSLATION_LANGUAGES.get(target_language)
        if language_name is None:
            msg = f"Unsupported service-status translation language: {target_language}"
            raise ValueError(msg)
        prompt = (
            f"Translate the official service-incident explanation into concise {language_name}. "
            "Preserve product names, incident facts, status, times, and technical terms. "
            "Do not add analysis, advice, or facts. Return only the requested JSON object."
        )
        parsed = await self._request(prompt, {"title": title, "body": body}, ServiceStatusTranslationOutput)
        return parsed.title, parsed.body

    async def aclose(self) -> None:
        if not self._owns_client or await _close_resource(self._client):
            return
        attrs = getattr(self._client, "__dict__", None)
        if not isinstance(attrs, dict):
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
    cls = AnyLLM.get_provider_class(provider)
    canonical = cls.PROVIDER_NAME
    if not cls.SUPPORTS_COMPLETION:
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

    def __init__(self, primary: LLMProvider, fallback: LLMProvider, *, primary_name: str, fallback_name: str) -> None:
        self._primary = primary
        self._fallback = fallback
        self._primary_name = primary_name
        self._fallback_name = fallback_name
        self._using_fallback = False
        self._lock = asyncio.Lock()

    async def _call(self, op: str, fn: Callable[[LLMProvider], Awaitable[_ResultT]]) -> _ResultT:
        if self._using_fallback:
            return await fn(self._fallback)
        async with self._lock:
            if self._using_fallback:
                return await fn(self._fallback)
            try:
                return await fn(self._primary)
            except LLMRequestError as exc:
                self._using_fallback = True
                _LOGGER.warning(
                    "Primary LLM request failed; trying fallback operation=%s primary=%s fallback=%s error_type=%s",
                    op,
                    self._primary_name,
                    self._fallback_name,
                    type(exc.__cause__ or exc).__name__,
                )
                return await fn(self._fallback)

    async def summarize(self, system_prompt: str, payload: dict[str, object]) -> dict[str, object]:
        return await self._call("summarize", lambda p: p.summarize(system_prompt, payload))

    async def decide_notification(self, system_prompt: str, payload: dict[str, object]) -> bool:
        return await self._call("decide-notification", lambda p: p.decide_notification(system_prompt, payload))

    async def translate_service_status(self, title: str, body: str, target_language: str) -> tuple[str, str]:
        return await self._call(
            "translate-service-status", lambda p: p.translate_service_status(title, body, target_language)
        )

    async def aclose(self) -> None:
        errors: list[Exception] = []
        cancelled: asyncio.CancelledError | None = None
        for target in (self._primary, self._fallback):
            try:
                await target.aclose()
            except asyncio.CancelledError as exc:
                cancelled = cancelled or exc
            except Exception as exc:  # noqa: BLE001
                if cancelled is None:
                    errors.append(exc)
        if cancelled is not None:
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


async def create_llm_provider(settings: Settings, diagnostics: RenderedTextDiagnostics | None = None) -> LLMProvider:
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
            primary, fallback, primary_name=settings.llm_provider, fallback_name=settings.llm_fallback_provider
        )
        stack.pop_all()
        return provider
