from __future__ import annotations

import json

import httpx
import pytest

from weather_briefing.delivery import (
    TELEGRAM_MAX_MESSAGE_LENGTH,
    DeliveryError,
    bark_delivery,
    bark_error_reason,
    split_message,
    split_plain_message,
    telegram_delivery,
    telegram_error_reason,
)
from weather_briefing.models import RenderedMessage


def test_split_plain_and_telegram_html_chunking_preserves_balanced_tags_and_entities() -> None:
    assert split_plain_message("short", 10) == ("short",)
    assert split_plain_message("aaa\nbbb\nccc", 7) == ("aaa\nbbb", "ccc")
    assert split_plain_message("abcdefghij", 4) == ("abcd", "efgh", "ij")
    with pytest.raises(ValueError, match="positive"):
        split_plain_message("x", 0)

    html = "<b>Hello &amp; &#65; world</b>"
    chunks = split_message(html, 8)
    assert len(chunks) >= 2
    for chunk in chunks:
        assert chunk.count("<b>") == chunk.count("</b>")
    with pytest.raises(ValueError, match="positive"):
        split_message("x", 0)


def test_telegram_and_bark_error_classifiers() -> None:
    def resp(code: int, body: dict[str, object]) -> httpx.Response:
        return httpx.Response(code, json=body)

    assert telegram_error_reason(resp(400, {"parameters": {"migrate_to_chat_id": -1001}})) == ("chat-migrated", True)
    assert telegram_error_reason(resp(403, {"description": "Forbidden: bot was blocked by the user"})) == (
        "bot-blocked",
        True,
    )
    assert telegram_error_reason(resp(429, {"description": "Too Many Requests"})) == ("rate-limited", False)
    assert telegram_error_reason(httpx.Response(401, text="bad")) == ("bot-token-rejected", True)

    assert bark_error_reason(resp(400, {"message": "failed to get device token"})) == ("device-key-rejected", True)
    assert bark_error_reason(resp(400, {"message": "PayloadTooLarge"})) == ("message-too-long", False)
    assert bark_error_reason(httpx.Response(404, text="missing")) == ("endpoint-not-found", True)


async def test_bark_invalid_json_code_and_telegram_length_limit() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        if body.get("device_key") == "bad-resp":
            return httpx.Response(200, json={"code": 500})
        return httpx.Response(403, json={"description": "Forbidden: bot was blocked by the user"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        tg = telegram_delivery(client, "tok", "123")
        with pytest.raises(DeliveryError) as exc_info:
            await tg.send(RenderedMessage("fail", visible_length=4))
        assert exc_info.value.reason == "bot-blocked"
        assert exc_info.value.channel_unavailable is True

        with pytest.raises(DeliveryError) as too_long:
            await tg.publish_briefing(
                RenderedMessage("x" * (TELEGRAM_MAX_MESSAGE_LENGTH + 1), visible_length=TELEGRAM_MAX_MESSAGE_LENGTH + 1)
            )
        assert too_long.value.reason == "message-too-long"

        bad_bark = bark_delivery(client, "bad-resp")
        with pytest.raises(DeliveryError) as invalid_exc:
            await bad_bark.publish_alert("T", "B")
        assert invalid_exc.value.reason == "invalid-response"


async def test_delivery_translates_transport_errors_to_request_error() -> None:
    def fail_net(request: httpx.Request) -> httpx.Response:
        msg = "connection reset"
        raise httpx.ConnectError(msg, request=request)

    async with httpx.AsyncClient(transport=httpx.MockTransport(fail_net)) as net_client:
        tg_net = telegram_delivery(net_client, "tok", "123")
        with pytest.raises(DeliveryError) as req_exc:
            await tg_net.publish_alert("Title", "Body")
        assert req_exc.value.reason == "request-error"
        assert req_exc.value.channel_unavailable is False
