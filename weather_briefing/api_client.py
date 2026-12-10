from __future__ import annotations

import logging
import re
import time
from contextlib import contextmanager
from contextvars import ContextVar
from typing import TYPE_CHECKING, Any

import httpx

if TYPE_CHECKING:
    from collections.abc import Generator

    from .models import RenderedTextDiagnostics

_LOGGER = logging.getLogger("weather_briefing.api_client")
_API_CALL_EXT = "weather_briefing.api_call"
_HANDLED_EXT = "weather_briefing.response_error_handled"
_SAFE_LABEL = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")
_CURRENT_API_CALL: ContextVar[tuple[str, str] | None] = ContextVar("current_api_call", default=None)


def sensitive_logging_enabled(diagnostics: RenderedTextDiagnostics | None, logger: logging.Logger, label: str) -> bool:
    if diagnostics is None or not logger.isEnabledFor(logging.DEBUG):
        return False
    try:
        return diagnostics.rendered_text_logging_enabled()
    except Exception as exc:  # noqa: BLE001
        logger.warning("%s diagnostic state check failed error_type=%s", label, type(exc).__name__)
        return False


def api_call_extensions(provider: str, operation: str, *, response_error_handled: bool = False) -> dict[str, object]:
    if not isinstance(response_error_handled, bool):
        msg = "response_error_handled must be a bool"
        raise TypeError(msg)
    if _SAFE_LABEL.fullmatch(provider) is None or _SAFE_LABEL.fullmatch(operation) is None:
        msg = "API provider and operation must be lowercase kebab-case labels"
        raise ValueError(msg)
    ext: dict[str, object] = {_API_CALL_EXT: (provider, operation)}
    if response_error_handled:
        ext[_HANDLED_EXT] = True
    return ext


@contextmanager
def api_call_context(provider: str, operation: str) -> Generator[None]:
    api_call_extensions(provider, operation)
    token = _CURRENT_API_CALL.set((provider, operation))
    try:
        yield
    finally:
        _CURRENT_API_CALL.reset(token)


class LoggedAsyncClient(httpx.AsyncClient):
    async def send(self, request: httpx.Request, **kwargs: Any) -> httpx.Response:  # noqa: ANN401
        raw_id = request.extensions.get(_API_CALL_EXT, _CURRENT_API_CALL.get())
        provider, operation = (
            raw_id
            if isinstance(raw_id, tuple)
            and len(raw_id) == 2  # noqa: PLR2004
            and all(isinstance(s, str) and _SAFE_LABEL.fullmatch(s) is not None for s in raw_id)
            else ("unclassified", "request")
        )
        method = (
            request.method
            if request.method.isascii() and request.method.isalpha() and request.method.isupper()
            else "INVALID"
        )
        started = time.monotonic()
        _LOGGER.info("API call started provider=%s operation=%s method=%s", provider, operation, method)
        try:
            response = await super().send(request, **kwargs)
        except Exception as exc:
            _LOGGER.warning(
                "API call failed provider=%s operation=%s method=%s duration_ms=%d reason=%s",
                provider,
                operation,
                method,
                round((time.monotonic() - started) * 1000),
                type(exc).__name__,
            )
            raise
        elapsed = round((time.monotonic() - started) * 1000)
        unhandled_err = response.is_error and request.extensions.get(_HANDLED_EXT) is not True
        event = "failed" if unhandled_err else ("returned handled error" if response.is_error else "succeeded")
        (_LOGGER.warning if unhandled_err else _LOGGER.info)(
            "API call %s provider=%s operation=%s method=%s duration_ms=%d status_code=%d",
            event,
            provider,
            operation,
            method,
            elapsed,
            response.status_code,
        )
        return response
