from __future__ import annotations

from importlib import resources
from typing import TYPE_CHECKING, Protocol

if TYPE_CHECKING:
    from collections.abc import Mapping

    from .models import BriefingResult, ServiceStatusMessage, ServiceStatusSnapshot
    from .persistence import ServiceStatusMessageState

_ARTICLE_KEYS = ("source_id", "publisher", "title", "published_at", "verbatim")
_WARNING_KEYS = ("id", "title", "status", "last_confirmed_at")
_DATA = resources.files("weather_briefing.data")
WEATHER_NOTIFICATION_PROMPT = _DATA.joinpath("notification_weather.txt").read_text("utf-8")
SERVICE_STATUS_NOTIFICATION_PROMPT = _DATA.joinpath("notification_service_status.txt").read_text("utf-8")


class NotificationDecisionModel(Protocol):
    async def decide_notification(self, system_prompt: str, payload: dict[str, object]) -> bool: ...


def _pick_fields(items: object, keys: tuple[str, ...]) -> list[dict[str, object]]:
    if not isinstance(items, list):
        return []
    return [{k: item[k] for k in keys if k in item} for item in items if isinstance(item, dict)]


def weather_notification_payload(
    briefing_payload: Mapping[str, object],
    result: BriefingResult,
    previous_candidate_message: Mapping[str, object] | None = None,
) -> dict[str, object]:
    previous = previous_candidate_message
    if previous is None and isinstance(recent := briefing_payload.get("recent_briefings"), list):
        previous = next(
            (item for item in reversed(recent) if isinstance(item, dict) and item.get("mode") == "briefing"), None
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
    prev_msg: dict[str, object] | None = None
    if (
        previous
        and previous.handled_title is not None
        and previous.handled_status is not None
        and previous.handled_body is not None
    ):
        prev_msg = {"title": previous.handled_title, "status": previous.handled_status, "body": previous.handled_body}
        if previous.handled_surfaces is not None:
            prev_msg["surfaces"] = [s.value for s in previous.handled_surfaces]
    return {
        "source": snapshot.source_name,
        "previous": prev_msg,
        "current": {
            "title": message.title,
            "status": message.status,
            "body": message.body,
            "surfaces": [s.value for s in message.surfaces],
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
