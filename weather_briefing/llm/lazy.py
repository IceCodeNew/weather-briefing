"""Lazy LLM boundary for service-status decisions and translations."""

from __future__ import annotations

from typing import TYPE_CHECKING, Protocol

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable


class ServiceStatusLLM(Protocol):
    async def decide_notification(self, system_prompt: str, payload: dict[str, object]) -> bool: ...
    async def translate_service_status(self, title: str, body: str, target_language: str) -> tuple[str, str]: ...
    async def aclose(self) -> None: ...


class LazyServiceStatusLLM:
    def __init__(self, factory: Callable[[], Awaitable[ServiceStatusLLM]]) -> None:
        self._factory = factory
        self._provider: ServiceStatusLLM | None = None

    async def _get(self) -> ServiceStatusLLM:
        if self._provider is None:
            self._provider = await self._factory()
        return self._provider

    async def decide_notification(self, system_prompt: str, payload: dict[str, object]) -> bool:
        provider = await self._get()
        return await provider.decide_notification(system_prompt, payload)

    async def translate_service_status(
        self,
        title: str,
        body: str,
        target_language: str,
    ) -> tuple[str, str]:
        """Lazily translate an official service-status message."""
        provider = await self._get()
        return await provider.translate_service_status(title, body, target_language)

    async def aclose(self) -> None:
        """Close the real provider only when it was created."""
        if self._provider is not None:
            await self._provider.aclose()
