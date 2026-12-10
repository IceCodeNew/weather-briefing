from __future__ import annotations

import asyncio
import logging
import re
from typing import TYPE_CHECKING, Protocol

from weather_briefing.llm import LLMError
from weather_briefing.notification_decision import NotificationDecisionModel, assess_service_status_notification

if TYPE_CHECKING:
    from collections.abc import Sequence

    import pendulum

    from weather_briefing.delivery import DeliveryProvider
    from weather_briefing.models import ServiceStatusMessage, ServiceStatusSnapshot
    from weather_briefing.persistence.service_status import SQLiteServiceStatusStore

_LOGGER = logging.getLogger("weather_briefing.service_status")
_LETTER = re.compile(r"[^\W\d_]", re.UNICODE)
_ASCII_LETTER = re.compile(r"[A-Za-z]")
_HAN = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff]")
_KANA = re.compile(r"[\u3040-\u30ff]")


class ServiceStatusProvider(Protocol):
    async def fetch(self) -> ServiceStatusSnapshot: ...


class ServiceStatusTranslator(Protocol):
    async def translate_service_status(self, title: str, body: str, target_language: str) -> tuple[str, str]: ...


async def collect_service_status(providers: Sequence[ServiceStatusProvider]) -> tuple[ServiceStatusSnapshot, ...]:
    results = await asyncio.gather(*(p.fetch() for p in providers), return_exceptions=True)
    snapshots: list[ServiceStatusSnapshot] = []
    pending_cancellation: BaseException | None = None
    for result in results:
        if isinstance(result, BaseException):
            if not isinstance(result, Exception):
                pending_cancellation = pending_cancellation or result
                continue
            _LOGGER.warning("Service-status provider failed: %s", result)
            continue
        snapshots.append(result)
    if pending_cancellation is not None:
        raise pending_cancellation
    _LOGGER.info("Fetched %d/%d service-status source(s)", len(snapshots), len(providers))
    return tuple(snapshots)


class ServiceStatusMonitor:
    def __init__(  # noqa: PLR0913
        self,
        providers: Sequence[ServiceStatusProvider],
        state: SQLiteServiceStatusStore,
        deliveries: Sequence[tuple[str, DeliveryProvider]],
        decision_provider: NotificationDecisionModel,
        translator: ServiceStatusTranslator | None = None,
        *,
        language: str = "en",
    ) -> None:
        self._providers = tuple(providers)
        self._state = state
        self._deliveries = tuple(deliveries)
        self._decision_provider = decision_provider
        self._translator = translator
        self._language = language

    async def run(self, now: pendulum.DateTime) -> int:
        snapshots = await collect_service_status(self._providers)
        published = 0
        for snapshot in snapshots:
            for message in snapshot.messages:
                try:
                    if await self._process_message(snapshot, message, now):
                        published += 1
                except Exception:
                    _LOGGER.exception(
                        "Service-status message processing failed source=%s incident=%s",
                        snapshot.source_id,
                        message.incident_id,
                    )
        return published

    async def _process_message(
        self,
        snapshot: ServiceStatusSnapshot,
        message: ServiceStatusMessage,
        now: pendulum.DateTime,
    ) -> bool:
        previous = self._state.service_status_message_state(snapshot.source_id, message.incident_id)
        if previous is not None and previous.handled_revision_id == message.revision_id:
            return False
        self._state.observe_service_status_message(snapshot.source_id, message)
        if previous is None and message.status == "resolved":
            self._state.mark_service_status_message_handled(snapshot.source_id, message, now)
            return False
        if (
            previous is not None
            and previous.decided_revision_id == message.revision_id
            and previous.should_notify is not None
        ):
            should_notify = previous.should_notify
        else:
            should_notify = await assess_service_status_notification(
                self._decision_provider,
                snapshot,
                message,
                previous,
            )
            self._state.mark_service_status_message_decided(
                snapshot.source_id,
                message.incident_id,
                message.revision_id,
                should_notify=should_notify,
            )
        if not should_notify:
            self._state.mark_service_status_message_handled(snapshot.source_id, message, now)
            return False
        title, body = await self._localized_message(message)
        rendered_body = f"{body}\n\n{message.url}"
        delivered = self._state.service_status_delivered_publishers(
            snapshot.source_id,
            message.incident_id,
            message.revision_id,
        )
        for publisher_id, delivery in self._deliveries:
            if publisher_id in delivered:
                continue
            await delivery.publish_alert(title, rendered_body)
            self._state.mark_service_status_message_delivered(
                snapshot.source_id,
                message.incident_id,
                message.revision_id,
                publisher_id,
                now,
            )
        self._state.mark_service_status_message_handled(snapshot.source_id, message, now)
        return True

    async def _localized_message(self, message: ServiceStatusMessage) -> tuple[str, str]:
        if self._translator is None or official_message_matches(message, self._language):
            return message.title, message.body
        try:
            return await self._translator.translate_service_status(message.title, message.body, self._language)
        except LLMError as exc:
            _LOGGER.warning(
                "Service-status translation failed; using the official original text error_type=%s",
                type(exc).__name__,
            )
            return message.title, message.body


def official_message_matches(message: ServiceStatusMessage, target_language: str) -> bool:
    text = f"{message.title}\n{message.body}"
    if _looks_english(message.body) or _looks_english(text):
        return True
    if target_language == "zh-CN":
        return bool(_HAN.search(text)) and not _KANA.search(text)
    if target_language == "ja":
        return bool(_KANA.search(text))
    return False


def _looks_english(text: str) -> bool:
    letters = len(_LETTER.findall(text))
    ascii_letters = len(_ASCII_LETTER.findall(text))
    if letters == ascii_letters:
        return ascii_letters > 0
    return ascii_letters >= 20 and ascii_letters / letters >= 0.75  # noqa: PLR2004
