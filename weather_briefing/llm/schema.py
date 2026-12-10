from __future__ import annotations

import json
from typing import TYPE_CHECKING, Annotated, Any, Literal, Protocol, TypeAlias, TypeVar

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, ValidationError

from weather_briefing.models import Advice, AdviceTopic, BriefingResult, Conclusion, WeatherWarning
from weather_briefing.time_utils import require_aware_datetime

if TYPE_CHECKING:
    from collections.abc import Mapping

    import pendulum

_ModelT = TypeVar("_ModelT", bound=BaseModel)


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


class RenderedTextDiagnostics(Protocol):
    def rendered_text_logging_enabled(self) -> bool: ...


def serialize_llm_payload(payload: object) -> str:
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))


def _non_empty(value: str) -> str:
    if not value.strip():
        msg = "must not be empty"
        raise ValueError(msg)
    return value


NonEmptyString: TypeAlias = Annotated[str, AfterValidator(_non_empty)]
CitedSourceIds: TypeAlias = Annotated[list[NonEmptyString], Field(min_length=1)]


class _StrictLLMPayload(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class SourcedTextPayload(_StrictLLMPayload):
    text: NonEmptyString
    source_ids: CitedSourceIds


class WarningPayload(_StrictLLMPayload):
    id: NonEmptyString
    title: NonEmptyString
    status: NonEmptyString
    detail: NonEmptyString
    source_ids: CitedSourceIds


class AdvicePayload(SourcedTextPayload):
    topic: Literal["clothing", "dehumidification", "exercise", "mask", "allergen"]


class ServiceStatusTranslationOutput(_StrictLLMPayload):
    title: NonEmptyString
    body: NonEmptyString


class NotificationDecisionOutput(_StrictLLMPayload):
    should_notify: bool


class LLMStructuredOutput(_StrictLLMPayload):
    headline: NonEmptyString
    headline_source_ids: CitedSourceIds
    conclusions: list[SourcedTextPayload]
    active_warnings: list[WarningPayload]
    resolved_warning_ids: list[NonEmptyString]
    disaster_tracking: list[SourcedTextPayload]
    advice: list[AdvicePayload]


def _schema_error(exc: ValidationError) -> LLMError:
    location = ".".join(str(part) for part in exc.errors()[0]["loc"])
    return LLMError(f"LLM response schema validation failed at {location}")


def validate_structured_output(payload: Mapping[str, Any]) -> LLMStructuredOutput:
    try:
        return LLMStructuredOutput.model_validate(payload)
    except ValidationError as exc:
        raise _schema_error(exc) from exc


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


def parse_result(
    payload: Mapping[str, Any],
    now: pendulum.DateTime,
    valid_source_ids: set[str],
) -> BriefingResult:
    require_aware_datetime(now, context="Briefing result time")
    structured = validate_structured_output(payload)

    def cited(source_ids: list[str]) -> tuple[str, ...]:
        unknown = set(source_ids) - valid_source_ids
        if unknown:
            msg = f"Model cited unknown source IDs: {sorted(unknown)}"
            raise LLMError(msg)
        return tuple(source_ids)

    def items(values: list[SourcedTextPayload]) -> tuple[Conclusion, ...]:
        return tuple(Conclusion(text=v.text, source_ids=cited(v.source_ids)) for v in values)

    return BriefingResult(
        headline=structured.headline,
        headline_source_ids=cited(structured.headline_source_ids),
        conclusions=items(structured.conclusions),
        active_warnings=tuple(
            WeatherWarning(
                id=v.id,
                title=v.title,
                status=v.status,
                detail=v.detail,
                source_ids=cited(v.source_ids),
                last_confirmed_at=now,
            )
            for v in structured.active_warnings
        ),
        resolved_warning_ids=tuple(structured.resolved_warning_ids),
        advice=tuple(
            Advice(topic=AdviceTopic(v.topic), text=v.text, source_ids=cited(v.source_ids)) for v in structured.advice
        ),
        disaster_tracking=items(structured.disaster_tracking),
        raw_payload=structured.model_dump(mode="json"),
    )
