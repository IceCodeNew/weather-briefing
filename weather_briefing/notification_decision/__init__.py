from __future__ import annotations

from collections.abc import Mapping
from importlib import resources
from typing import TYPE_CHECKING, Protocol

if TYPE_CHECKING:
    from weather_briefing.models import BriefingResult
    from weather_briefing.persistence.service_status import ServiceStatusMessageState
    from weather_briefing.service_status.models import ServiceStatusMessage, ServiceStatusSnapshot

_ARTICLE_KEYS = ("source_id", "publisher", "title", "published_at", "verbatim")
_WARNING_KEYS = ("id", "title", "status", "last_confirmed_at")


def _load_prompt(filename: str) -> str:
    pkg = __package__ or "weather_briefing.notification_decision"
    return resources.files(pkg).joinpath(filename).read_text("utf-8")


WEATHER_NOTIFICATION_PROMPT = _load_prompt("weather.txt")
SERVICE_STATUS_NOTIFICATION_PROMPT = _load_prompt("service_status.txt")


class NotificationDecisionModel(Protocol):
    async def decide_notification(self, system_prompt: str, payload: dict[str, object]) -> bool: ...


def _pick_fields(items: object, keys: tuple[str, ...]) -> list[dict[str, object]]:
    if not isinstance(items, list):
        return []
    return [{k: item[k] for k in keys if k in item} for item in items if isinstance(item, Mapping)]


def weather_notification_payload(
    briefing_payload: Mapping[str, object],
    result: BriefingResult,
    previous_candidate_message: Mapping[str, object] | None = None,
) -> dict[str, object]:
    previous = previous_candidate_message
    if previous is None and isinstance(recent := briefing_payload.get("recent_briefings"), list):
        previous = next(
            (item for item in reversed(recent) if isinstance(item, Mapping) and item.get("mode") == "briefing"),
            None,
        )
    return {
        "mode": briefing_payload["mode"],
        "now": briefing_payload["now"],
        "forecast_date": briefing_payload["forecast_date"],
        "location_scope": briefing_payload["location_scope"],
        "new_articles": _pick_fields(briefing_payload.get("new_articles"), _ARTICLE_KEYS),
        "deferred_articles": _pick_fields(briefing_payload.get("deferred_articles"), _ARTICLE_KEYS),
        "previous_briefing": previous,
        "previous_active_warnings": _pick_fields(briefing_payload.get("currently_active_warnings"), _WARNING_KEYS),
        "candidate_message": result.raw_payload,
    }


def service_status_notification_payload(
    snapshot: ServiceStatusSnapshot,
    message: ServiceStatusMessage,
    previous: ServiceStatusMessageState | None,
) -> dict[str, object]:
    previous_message: dict[str, object] | None = None
    if (
        previous is not None
        and previous.handled_title is not None
        and previous.handled_status is not None
        and previous.handled_body is not None
    ):
        previous_message = {
            "title": previous.handled_title,
            "status": previous.handled_status,
            "body": previous.handled_body,
        }
        if previous.handled_surfaces is not None:
            previous_message["surfaces"] = [surface.value for surface in previous.handled_surfaces]
    return {
        "source": snapshot.source_name,
        "previous": previous_message,
        "current": {
            "title": message.title,
            "status": message.status,
            "body": message.body,
            "surfaces": [surface.value for surface in message.surfaces],
            "published_at": message.published_at.to_iso8601_string(),
        },
    }


async def assess_weather_notification(
    model: NotificationDecisionModel,
    briefing_payload: Mapping[str, object],
    result: BriefingResult,
    previous_candidate_message: Mapping[str, object] | None = None,
) -> bool:
    return await model.decide_notification(
        WEATHER_NOTIFICATION_PROMPT,
        weather_notification_payload(briefing_payload, result, previous_candidate_message),
    )


async def assess_service_status_notification(
    model: NotificationDecisionModel,
    snapshot: ServiceStatusSnapshot,
    message: ServiceStatusMessage,
    previous: ServiceStatusMessageState | None,
) -> bool:
    return await model.decide_notification(
        SERVICE_STATUS_NOTIFICATION_PROMPT,
        service_status_notification_payload(snapshot, message, previous),
    )
