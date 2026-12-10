from __future__ import annotations

import base64
import json
import logging
import secrets
from typing import TYPE_CHECKING

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from weather_briefing.api_client import api_call_extensions

from .core import DeliveryProvider, _fail, _fail_delivery, publish_chunks, split_plain_message

if TYPE_CHECKING:
    from collections.abc import Mapping

    import httpx

    from weather_briefing.models import RenderedMessage, RenderedTextDiagnostics

_LOGGER = logging.getLogger("weather_briefing.publishers")
BARK_BASE_URL = "https://api.day.app"
# Content must share APNs' 4 KiB payload with Bark metadata.
BARK_MAX_MESSAGE_LENGTH = 650
BARK_DEFAULT_LLM_MAX_OUTPUT_TOKENS = 4096
BARK_NOTIFICATION_LEVEL = "timeSensitive"

_BARK_STATUS_REASONS = {
    401: "unauthorized",
    403: "forbidden",
    404: "endpoint-not-found",
    413: "message-too-long",
    429: "rate-limited",
}


def validate_bark_ascii(value: str, label: str, lengths: set[int], length_msg: str) -> bytes:
    try:
        raw = value.encode("ascii")
    except UnicodeEncodeError as exc:
        _fail(f"{label} must contain only ASCII characters", exc)
    if len(raw) not in lengths:
        _fail(f"{label} {length_msg}")
    return raw


def encrypt_bark_payload(cipher: AESGCM, parameters: Mapping[str, object]) -> tuple[str, str]:
    iv = secrets.token_urlsafe(9)
    plaintext = json.dumps(parameters, ensure_ascii=False, separators=(",", ":")).encode()
    return base64.b64encode(cipher.encrypt(iv.encode("ascii"), plaintext, None)).decode("ascii"), iv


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


def _validate_bark_response(response: httpx.Response) -> None:
    payload = response.json()
    if not isinstance(payload, dict) or type(payload.get("code")) is not int or payload["code"] != 200:  # noqa: PLR2004
        _fail("Bark response does not confirm success")


def bark_delivery(  # noqa: PLR0913
    client: httpx.AsyncClient,
    device_key: str,
    encryption_key: str | None = None,
    encryption_iv: str | None = None,
    diagnostics: RenderedTextDiagnostics | None = None,
    *,
    base_url: str = BARK_BASE_URL,
    group: str = "weather-briefing",
) -> DeliveryProvider:
    if not device_key:
        _fail("Bark device key must not be empty")
    if (encryption_key is None) != (encryption_iv is None):
        _fail("Bark encryption key and IV must be configured together")
    if not group:
        _fail("Bark group must not be empty")
    url = f"{base_url.rstrip('/')}/push"
    cipher = (
        AESGCM(
            validate_bark_ascii(
                encryption_key, "Bark encryption key", {16, 24, 32}, "must contain 16, 24, or 32 ASCII characters"
            )
        )
        if encryption_key
        and encryption_iv
        and validate_bark_ascii(encryption_iv, "Bark GCM IV", {12}, "must contain exactly 12 ASCII characters")
        else None
    )

    async def send(message: RenderedMessage, *, single_message: bool = False, silent: bool = False) -> None:
        title, title_len = message.title, len(message.title or "")
        body_limit = BARK_MAX_MESSAGE_LENGTH - title_len
        if body_limit <= 0 or (single_message and title_len + len(message.body) > BARK_MAX_MESSAGE_LENGTH):
            _fail_delivery("Bark message exceeds the platform limit", reason="message-too-long")
        chunks = (message.body,) if single_message else split_plain_message(message.body, body_limit)
        _LOGGER.info(
            "Bark delivery prepared: visible_characters=%d payload_characters=%d chunks=%d "
            "single_message=%s silent=%s encrypted=%s",
            message.visible_length,
            sum(len(c) + title_len for c in chunks),
            len(chunks),
            single_message,
            silent,
            cipher is not None,
        )

        def payload(chunk: str) -> dict[str, object]:
            params: dict[str, object] = {
                "body": chunk,
                "group": group,
                "level": "passive" if silent else BARK_NOTIFICATION_LEVEL,
                **({"title": title} if title else {}),
            }
            if cipher is not None:
                ciphertext, iv = encrypt_bark_payload(cipher, params)
                return {"device_key": device_key, "ciphertext": ciphertext, "iv": iv}
            return {"device_key": device_key, **params}

        await publish_chunks(
            "Bark",
            chunks,
            message.visible_length,
            title=title,
            diagnostics=diagnostics,
            send_chunk=lambda chunk: client.post(
                url, json=payload(chunk), extensions=api_call_extensions("bark", "push", response_error_handled=True)
            ),
            classify_error=bark_error_reason,
            validate_response=_validate_bark_response,
        )

    return DeliveryProvider(
        "bark", send, single_message_limit=BARK_MAX_MESSAGE_LENGTH, briefing_max_messages=2, diagnostics=diagnostics
    )
