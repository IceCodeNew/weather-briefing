from __future__ import annotations

import base64
import json
import logging
import secrets
from typing import TYPE_CHECKING

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from weather_briefing.api_client import api_call_extensions
from weather_briefing.data.service_endpoints import BARK_BASE_URL

from .base import (
    BARK_MAX_MESSAGE_LENGTH,
    BARK_NOTIFICATION_LEVEL,
    DeliveryError,
    RenderedTextDiagnostics,
    publish_chunks,
    split_plain_message,
)

if TYPE_CHECKING:
    from collections.abc import Mapping

    import httpx

    from weather_briefing.models import RenderedMessage

_LOGGER = logging.getLogger("weather_briefing.publishers")
_BARK_AES_KEY_LENGTHS = frozenset({16, 24, 32})
_BARK_STATUS_REASONS = {
    401: "unauthorized",
    403: "forbidden",
    404: "endpoint-not-found",
    413: "message-too-long",
    429: "rate-limited",
}


class BarkEncryptor:
    def __init__(self, key: str, iv: str) -> None:
        try:
            key_bytes = key.encode("ascii")
        except UnicodeEncodeError as exc:
            msg = "Bark encryption key must contain only ASCII characters"
            raise ValueError(msg) from exc
        if len(key_bytes) not in _BARK_AES_KEY_LENGTHS:
            msg = "Bark encryption key must contain 16, 24, or 32 ASCII characters"
            raise ValueError(msg)
        try:
            iv_bytes = iv.encode("ascii")
        except UnicodeEncodeError as exc:
            msg = "Bark GCM IV must contain only ASCII characters"
            raise ValueError(msg) from exc
        if len(iv_bytes) != 12:  # noqa: PLR2004
            msg = "Bark GCM IV must contain exactly 12 ASCII characters"
            raise ValueError(msg)
        self._cipher = AESGCM(key_bytes)

    def encrypt(self, parameters: Mapping[str, object]) -> tuple[str, str]:
        iv = secrets.token_urlsafe(9)
        plaintext = json.dumps(parameters, ensure_ascii=False, separators=(",", ":")).encode()
        ciphertext = base64.b64encode(self._cipher.encrypt(iv.encode("ascii"), plaintext, None)).decode("ascii")
        return ciphertext, iv


class BarkPublisher:
    # Content must share APNs' 4 KiB payload with Bark metadata.
    MAX_MESSAGE_LENGTH = BARK_MAX_MESSAGE_LENGTH

    def __init__(  # noqa: PLR0913
        self,
        client: httpx.AsyncClient,
        device_key: str,
        encryption_key: str | None = None,
        encryption_iv: str | None = None,
        diagnostics: RenderedTextDiagnostics | None = None,
        *,
        base_url: str = BARK_BASE_URL,
        group: str = "weather-briefing",
        encryptor: BarkEncryptor | None = None,
    ) -> None:
        if not device_key:
            msg = "Bark device key must not be empty"
            raise ValueError(msg)
        if (encryption_key is None) != (encryption_iv is None):
            msg = "Bark encryption key and IV must be configured together"
            raise ValueError(msg)
        if not group:
            msg = "Bark group must not be empty"
            raise ValueError(msg)
        self._client = client
        self._url = f"{base_url.rstrip('/')}/push"
        self._device_key = device_key
        self._group = group
        self._encryptor = encryptor or (
            BarkEncryptor(encryption_key, encryption_iv) if encryption_key and encryption_iv else None
        )
        self._diagnostics = diagnostics

    async def publish(
        self,
        message: RenderedMessage,
        *,
        single_message: bool = False,
        silent: bool = False,
    ) -> None:
        title = message.title
        title_len = len(title or "")
        body_limit = self.MAX_MESSAGE_LENGTH - title_len
        if body_limit <= 0 or (single_message and title_len + len(message.body) > self.MAX_MESSAGE_LENGTH):
            msg = "Bark message exceeds the platform limit"
            raise DeliveryError(msg, reason="message-too-long")
        chunks = (message.body,) if single_message else split_plain_message(message.body, body_limit)
        _LOGGER.info(
            "Bark delivery prepared: visible_characters=%d payload_characters=%d chunks=%d "
            "single_message=%s silent=%s encrypted=%s",
            message.visible_length,
            sum(len(c) + title_len for c in chunks),
            len(chunks),
            single_message,
            silent,
            self._encryptor is not None,
        )

        def build_payload(chunk: str) -> dict[str, object]:
            params: dict[str, object] = {
                "body": chunk,
                "group": self._group,
                "level": "passive" if silent else BARK_NOTIFICATION_LEVEL,
            }
            if title:
                params["title"] = title
            if self._encryptor is not None:
                ciphertext, iv = self._encryptor.encrypt(params)
                return {"device_key": self._device_key, "ciphertext": ciphertext, "iv": iv}
            return {"device_key": self._device_key, **params}

        await publish_chunks(
            "Bark",
            chunks,
            message.visible_length,
            title=title,
            diagnostics=self._diagnostics,
            send_chunk=lambda chunk: self._client.post(
                self._url,
                json=build_payload(chunk),
                extensions=api_call_extensions("bark", "push", response_error_handled=True),
            ),
            classify_error=bark_error_reason,
            validate_response=_validate_success_response,
        )


def bark_error_reason(response: httpx.Response) -> tuple[str, bool]:
    try:
        payload = response.json()
    except ValueError:
        payload = None
    if isinstance(payload, dict) and isinstance(message := payload.get("message"), str):
        lowered = message.casefold()
        if "failed to get device token" in lowered or "invalid device key" in lowered:
            return "device-key-rejected", True
        if "payloadtoolarge" in lowered or "payload too large" in lowered:
            return "message-too-long", False
    return _BARK_STATUS_REASONS.get(response.status_code, "api-error"), response.status_code == 404  # noqa: PLR2004


def _validate_success_response(response: httpx.Response) -> None:
    payload = response.json()
    if not isinstance(payload, dict) or type(payload.get("code")) is not int or payload["code"] != 200:  # noqa: PLR2004
        msg = "Bark response does not confirm success"
        raise ValueError(msg)
