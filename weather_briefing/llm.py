from __future__ import annotations

import asyncio
import json
import logging
from inspect import isawaitable
from typing import TYPE_CHECKING, Annotated, Any, Literal, NoReturn, Protocol, TypeAlias, TypeVar

from any_llm import AnyLLM
from any_llm.exceptions import AnyLLMError, LengthFinishReasonError
from pydantic import AfterValidator, BaseModel, ConfigDict, Field, ValidationError

from .api_client import api_call_context, sensitive_logging_enabled
from .models import Advice, AdviceTopic, BriefingResult, Conclusion, RenderedTextDiagnostics, WeatherWarning
from .time_utils import require_aware_datetime

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Mapping

    import pendulum

_LOGGER = logging.getLogger("weather_briefing.llm")
_ModelT = TypeVar("_ModelT", bound=BaseModel)
_ResultT = TypeVar("_ResultT")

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
UNSUPPORTED_JSON_OBJECT_PROVIDERS = UNSUPPORTED_DEFAULT_HEADER_PROVIDERS | frozenset(
    {"anthropic", "azureanthropic", "cerebras", "groq", "together", "vertexaianthropic"}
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


def _fail_req(msg: str, cause: Exception | None = None) -> NoReturn:
    if cause is not None:
        raise LLMRequestError(msg) from cause
    raise LLMRequestError(msg)


def _fail_val(msg: str) -> NoReturn:
    raise ValueError(msg)


def serialize_llm_payload(payload: object) -> str:
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))


def _non_empty(value: str) -> str:
    return value if value.strip() else _fail_val("must not be empty")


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
    return LLMError(f"LLM response schema validation failed at {'.'.join(str(p) for p in exc.errors()[0]['loc'])}")


def decode_response(response: object, model_cls: type[_ModelT]) -> _ModelT:
    if not isinstance(choices := getattr(response, "choices", None), list) or not choices:
        _fail_req("LLM returned no completion choices")
    if (message := getattr(choices[0], "message", None)) is None:
        _fail_req("LLM completion choice is missing a message")
    if isinstance(parsed := getattr(message, "parsed", None), model_cls):
        return parsed
    if not isinstance(content := getattr(message, "content", None), str) or not content.strip():
        _fail_req("LLM returned empty JSON content")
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
        structured.headline,
        cited(structured.headline_source_ids),
        tuple(Conclusion(v.text, cited(v.source_ids)) for v in structured.conclusions),
        tuple(
            WeatherWarning(v.id, v.title, v.status, v.detail, cited(v.source_ids), now)
            for v in structured.active_warnings
        ),
        tuple(structured.resolved_warning_ids),
        tuple(Advice(AdviceTopic(v.topic), v.text, cited(v.source_ids)) for v in structured.advice),
        tuple(Conclusion(v.text, cited(v.source_ids)) for v in structured.disaster_tracking),
        raw_payload=structured.model_dump(mode="json"),
    )


def structured_output_request(
    messages: list[dict[str, str]], response_format: type[BaseModel]
) -> tuple[list[dict[str, str]], dict[str, object]]:
    if (
        not messages
        or messages[-1].get("role") != "user"
        or not isinstance(content := messages[-1].get("content"), str)
    ):
        _fail_val("JSON Object structured output requires a final user message with string content")
    schema = json.dumps(response_format.model_json_schema(), ensure_ascii=False, separators=(",", ":"))
    suffix = (
        f"\n\nReturn only a JSON object matching this JSON Schema exactly. Do not wrap it in Markdown fences.\n{schema}"
    )
    return [*messages[:-1], {**messages[-1], "content": content + suffix}], {"type": "json_object"}


async def _close_resource(resource: object) -> bool:
    close = getattr(resource, "aclose", None)
    if not callable(close):
        close = getattr(resource, "close", None)
    if not callable(close):
        return False
    try:
        if isawaitable(res := close()):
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
        self._client, self._provider, self._model = client, provider, model
        self._max_output_tokens, self._diagnostics = max_output_tokens, diagnostics
        self._owns_client, self._normalize_completion_errors = owns_client, normalize_completion_errors

    async def _request(self, system_prompt: str, user_payload: object, model_cls: type[_ModelT]) -> _ModelT:
        temperature, token_cap, label = _REQUEST_OPTIONS[model_cls]
        max_tokens = self._max_output_tokens if token_cap is None else min(self._max_output_tokens, token_cap)
        req_msgs, req_fmt = structured_output_request(
            [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": serialize_llm_payload(user_payload)},
            ],
            model_cls,
        )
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
            _fail_req(f"{label} request failed", exc)
        except Exception as exc:
            if self._normalize_completion_errors:
                _fail_req(f"{label} request failed", exc)
            raise
        return decode_response(response, model_cls)

    async def summarize(self, system_prompt: str, payload: dict[str, object]) -> dict[str, object]:
        _LOGGER.debug(
            "LLM request prepared: provider=%s model=%r max_output_tokens=%d",
            self._provider,
            self._model,
            self._max_output_tokens,
        )
        if sensitive_logging_enabled(self._diagnostics, _LOGGER, "Sensitive LLM"):
            _LOGGER.debug(
                "Sensitive LLM request diagnostic: provider=%s model=%s system_prompt=%r payload=%r",
                self._provider,
                self._model,
                system_prompt,
                payload,
            )
        result = (await self._request(system_prompt, payload, LLMStructuredOutput)).model_dump(mode="json")
        if sensitive_logging_enabled(self._diagnostics, _LOGGER, "Sensitive LLM"):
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
        if (lang_name := _TRANSLATION_LANGUAGES.get(target_language)) is None:
            _fail_val(f"Unsupported service-status translation language: {target_language}")
        prompt = (
            f"Translate the official service-incident explanation into concise {lang_name}. "
            "Preserve product names, incident facts, status, times, and technical terms. "
            "Do not add analysis, advice, or facts. Return only the requested JSON object."
        )
        parsed = await self._request(prompt, {"title": title, "body": body}, ServiceStatusTranslationOutput)
        return parsed.title, parsed.body

    async def aclose(self) -> None:
        if not self._owns_client or await _close_resource(self._client):
            return
        if not isinstance(attrs := getattr(self._client, "__dict__", None), dict):
            return
        seen = {id(self._client)}
        for resource in attrs.values():
            if id(resource) not in seen:
                seen.add(id(resource))
                await _close_resource(resource)


def _check_provider_caps(name: str, extra_headers: Mapping[str, str] | None) -> None:
    if extra_headers and name in UNSUPPORTED_DEFAULT_HEADER_PROVIDERS:
        _fail_val(f"Custom headers are not supported for any-llm provider: {name}")
    if name in UNSUPPORTED_JSON_OBJECT_PROVIDERS:
        _fail_val(f"any-llm provider does not support required JSON Object output: {name}")


def validate_any_llm_provider(provider: str, *, extra_headers: Mapping[str, str] | None = None) -> str:
    if provider not in AnyLLM.get_supported_providers():
        _fail_val(f"Unsupported any-llm provider: {provider}")
    _check_provider_caps(provider, extra_headers)
    cls = AnyLLM.get_provider_class(provider)
    canonical = cls.PROVIDER_NAME
    if not cls.SUPPORTS_COMPLETION:
        _fail_val(f"any-llm provider does not support completion: {canonical}")
    _check_provider_caps(canonical, extra_headers)
    return canonical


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
    canonical = validate_any_llm_provider(provider, extra_headers=extra_headers)
    kwargs: dict[str, Any] = {
        "api_key": api_key,
        "api_base": api_base,
        **({"default_headers": extra_headers} if extra_headers else {}),
    }
    return AnyLLMStructuredProvider(
        AnyLLM.create(canonical, **kwargs),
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
        self._primary, self._fallback = primary, fallback
        self._primary_name, self._fallback_name = primary_name, fallback_name
        self._using_fallback, self._lock = False, asyncio.Lock()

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
                errors.append(exc)
        if cancelled is not None:
            for error in errors:
                _LOGGER.warning("LLM provider cleanup failed during cancellation error_type=%s", type(error).__name__)
            raise cancelled
        if len(errors) == 1:
            raise errors[0]
        if errors:
            msg = "Failed to close fallback LLM providers"
            raise ExceptionGroup(msg, errors)


class LazyServiceStatusLLM:
    def __init__(self, factory: Callable[[], Awaitable[LLMProvider]]) -> None:
        self._factory, self._provider = factory, None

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
