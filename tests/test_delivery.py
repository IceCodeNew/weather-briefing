from __future__ import annotations

import base64
import json

import httpx
import pendulum
import pytest
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from weather_briefing.delivery import (
    BARK_MAX_MESSAGE_LENGTH,
    TELEGRAM_MAX_MESSAGE_LENGTH,
    DeliveryError,
    DeliveryProvider,
    bark_delivery,
    bark_error_reason,
    render_briefing,
    render_pair,
    split_message,
    split_plain_message,
    stdout_delivery,
    telegram_delivery,
    telegram_error_reason,
)
from weather_briefing.models import (
    Advice,
    AdviceTopic,
    Article,
    BriefingResult,
    Conclusion,
    RenderedMessage,
    SourceDocument,
    WeatherWarning,
)


def _sample_result() -> tuple[BriefingResult, tuple[Article, ...], tuple[SourceDocument, ...]]:
    now = pendulum.datetime(2026, 7, 1, 8, 0, tz="UTC")
    arts = (Article("a1", "rss", "Met Office", "Storm", "https://met.example/1", now, "Windy"),)
    ctx = (SourceDocument("w1", "Open-Meteo", "https://open-meteo.com/", "20C"),)
    res = BriefingResult(
        headline="Warm & breezy",
        headline_source_ids=("w1",),
        conclusions=(Conclusion("High 28C <humid>.", ("w1", "a1")),),
        active_warnings=(WeatherWarning("warn-1", "Wind", "Yellow", "Gusts 60km/h", ("a1",), now),),
        advice=(Advice(AdviceTopic.CLOTHING, "Wear light layers.", ("w1",)),),
        disaster_tracking=(Conclusion("Typhoon nearby.", ("a1",)),),
        output_language="en",
    )
    return res, arts, ctx


def test_render_briefing_and_render_pair_across_plain_telegram_and_bark() -> None:
    res, arts, ctx = _sample_result()

    tg = render_briefing("telegram", res, arts, ctx)
    assert "<b>Warm &amp; breezy</b>" in tg.body
    assert '<a href="https://open-meteo.com/">Open-Meteo</a>' in tg.body
    assert "&lt;humid&gt;" in tg.body

    bark = render_briefing("bark", res, arts, ctx)
    assert bark.title == "Warm & breezy [1]"
    assert "[1] Open-Meteo" in bark.body
    assert "[2] Met Office" in bark.body
    assert "https://" not in bark.body

    plain = render_briefing("plain", res, arts, ctx)
    assert "Open-Meteo: https://open-meteo.com/" in plain.body

    assert "<b>Alert</b>" in render_pair("telegram", "Alert", "Body").body
    assert render_pair("bark", "Alert", "Body").title == "Alert"
    assert render_pair("plain", "Alert", "Body").body == "Alert\n\nBody"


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
    def resp(code, body):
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


async def test_delivery_providers_stdout_telegram_and_encrypted_bark(capsys: pytest.CaptureFixture[str]) -> None:
    out = stdout_delivery()
    await out.publish_alert("Hi", "There")
    assert "Hi\n\nThere" in capsys.readouterr().out

    sent_tg: list[dict[str, object]] = []

    def tg_handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        sent_tg.append(payload)
        if payload["text"] == "fail":
            return httpx.Response(403, json={"description": "Forbidden: bot was blocked by the user"})
        return httpx.Response(200, json={"ok": True})

    async with httpx.AsyncClient(transport=httpx.MockTransport(tg_handler)) as client:
        tg = telegram_delivery(client, "tok", "123")
        await tg.publish_briefing(RenderedMessage("<b>ok</b>", visible_length=2), silent=True)
        assert sent_tg[-1]["disable_notification"] is True
        with pytest.raises(DeliveryError) as exc_info:
            await tg.send(RenderedMessage("fail", visible_length=4))
        assert exc_info.value.reason == "bot-blocked"
        assert exc_info.value.channel_unavailable is True
        with pytest.raises(DeliveryError) as too_long:
            await tg.publish_briefing(
                RenderedMessage("x" * (TELEGRAM_MAX_MESSAGE_LENGTH + 1), visible_length=TELEGRAM_MAX_MESSAGE_LENGTH + 1)
            )
        assert too_long.value.reason == "message-too-long"

    key = "0123456789abcdef"
    iv_cfg = "0123456789ab"
    sent_bark: list[dict[str, object]] = []

    def bark_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        sent_bark.append(body)
        if body.get("device_key") == "bad-resp":
            return httpx.Response(200, json={"code": 500})
        return httpx.Response(200, json={"code": 200})

    async with httpx.AsyncClient(transport=httpx.MockTransport(bark_handler)) as client:
        bark = bark_delivery(client, "dev-1", key, iv_cfg)
        await bark.publish_briefing(RenderedMessage("Body", visible_length=9, title="Title"))
        raw = sent_bark[0]
        assert "ciphertext" in raw
        assert "iv" in raw
        decrypted = json.loads(
            AESGCM(key.encode("ascii")).decrypt(
                str(raw["iv"]).encode("ascii"), base64.b64decode(str(raw["ciphertext"])), None
            )
        )
        assert decrypted["title"] == "Title"
        assert decrypted["body"] == "Body"
        assert bark.briefing_limit(1000) == BARK_MAX_MESSAGE_LENGTH * 2

        bad_bark = bark_delivery(client, "bad-resp")
        with pytest.raises(DeliveryError) as invalid_exc:
            await bad_bark.publish_alert("T", "B")
        assert invalid_exc.value.reason == "invalid-response"

    with pytest.raises(ValueError, match="kebab-case"):
        DeliveryError("bad", reason="NOT_VALID")
    with pytest.raises(ValueError, match="single_message_limit"):
        DeliveryProvider("plain", out.send, briefing_max_messages=2)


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
