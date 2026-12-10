from __future__ import annotations

import base64

import httpx
import jwt
import pendulum
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from weather_briefing.models import AirQualityTimeKind, ResolvedLocation, WeatherContextSnapshot
from weather_briefing.weather import (
    AQICNProvider,
    CapabilityProviderSet,
    JMAJapanForecastProvider,
    NEASingaporeNowcastProvider,
    OpenMeteoProvider,
    QWeatherJWTAuthenticator,
    QWeatherProvider,
    UnsupportedForecastDateError,
    WeatherContextError,
    allergen_guidance,
    health_guidance,
    validate_weather_provider_order,
    weather_context_provider,
    weather_providers_for,
)


def _ed25519_pair() -> tuple[str, bytes]:
    priv = Ed25519PrivateKey.generate()
    priv_pem = priv.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
    )
    pub_pem = priv.public_key().public_bytes(
        serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
    )
    return base64.b64encode(priv_pem).decode("ascii"), pub_pem


def test_weather_provider_routing_and_guidance_bands() -> None:
    cn = ResolvedLocation("cn", "Shanghai", 31.2, 121.4, "CN", "Shanghai", "Asia/Shanghai", True)
    sg = ResolvedLocation("sg", "Singapore", 1.35, 103.82, "SG", None, "Asia/Singapore", False)
    jp_no_code = ResolvedLocation("jp", "Tokyo", 35.6, 139.7, "JP", "Tokyo", "Asia/Tokyo", False)
    jp_code = ResolvedLocation("jp", "Tokyo", 35.6, 139.7, "JP", "Tokyo", "Asia/Tokyo", False, jma_office_code="130000")
    us = ResolvedLocation("us", "NYC", 40.7, -74.0, "US", "NY", "America/New_York", False)

    assert weather_providers_for(cn, None) == ("qweather", "open-meteo")
    assert weather_providers_for(sg, None) == ("open-meteo", "nea-sg")
    assert weather_providers_for(jp_no_code, None) == ("open-meteo",)
    assert weather_providers_for(jp_code, None) == ("open-meteo", "jma-jp")
    assert weather_providers_for(us, None) == ("open-meteo",)
    assert weather_providers_for(us, ("open-meteo", "nea-sg")) == ("open-meteo",)

    with pytest.raises(ValueError, match="after all primary"):
        validate_weather_provider_order(("nea-sg", "open-meteo"))
    with pytest.raises(ValueError, match="Singapore"):
        weather_providers_for(us, ("nea-sg",))

    assert health_guidance(40)[0] == "Good"
    assert health_guidance(350)[0] == "Hazardous"
    assert allergen_guidance(0)[0] == "None"
    assert allergen_guidance(120)[0] == "Very high"
    with pytest.raises(ValueError, match="finite and non-negative"):
        allergen_guidance(-1.0)


async def test_qweather_jwt_forecast_indices_air_quality_and_future_date() -> None:
    priv_b64, pub_pem = _ed25519_pair()
    auth = QWeatherJWTAuthenticator(
        project_id="proj-1",
        credential_id="cred-1",
        private_key_base64=priv_b64,
        lifetime_seconds=600,
        clock=lambda: 1000.0,
    )
    header = auth.authorization_header()
    assert header.startswith("Bearer ")
    claims = jwt.decode(header.removeprefix("Bearer "), pub_pem, algorithms=["EdDSA"], options={"verify_exp": False})
    assert claims == {"sub": "proj-1", "iat": 970, "exp": 1570}

    with pytest.raises(ValueError, match="between 1 and 86400"):
        QWeatherJWTAuthenticator(project_id="p", credential_id="c", private_key_base64=priv_b64, lifetime_seconds=0)
    with pytest.raises(ValueError, match="Base64"):
        QWeatherJWTAuthenticator(project_id="p", credential_id="c", private_key_base64="!!!bad!!!")

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v7/weather/3d":
            return httpx.Response(
                200,
                json={
                    "code": "200",
                    "updateTime": "2026-07-01T08:00+08:00",
                    "fxLink": "https://qweather.example/sh",
                    "daily": [
                        {
                            "fxDate": "2026-07-01",
                            "textDay": "晴",
                            "textNight": "多云",
                            "tempMin": "22",
                            "tempMax": "30",
                            "windDirDay": "东南风",
                            "windScaleDay": "3-4",
                            "humidity": "65",
                            "precip": "0.0",
                        },
                        {
                            "fxDate": "2026-07-02",
                            "textDay": "小雨",
                            "textNight": "阴",
                            "tempMin": "21",
                            "tempMax": "27",
                            "windDirDay": "东风",
                            "windScaleDay": "3",
                            "humidity": "80",
                            "precip": "5.2",
                        },
                    ],
                },
            )
        if request.url.path.startswith("/v7/indices/"):
            return httpx.Response(
                200,
                json={
                    "code": "200",
                    "daily": [
                        {
                            "date": "2026-07-01",
                            "type": "7",
                            "name": "过敏指数",
                            "category": "极不易发",
                            "text": "安心外出",
                        },
                        {"date": "2026-07-02", "type": "7", "name": "过敏指数", "category": "易发", "text": "戴口罩"},
                    ],
                },
            )
        if "/airquality/v1/current/" in request.url.path:
            return httpx.Response(
                200,
                json={
                    "indexes": [
                        {
                            "code": "cn-mee",
                            "name": "AQI (CN)",
                            "aqi": 42,
                            "aqiDisplay": "42",
                            "category": "优",
                            "health": {"advice": {"generalPopulation": "空气良好"}},
                        }
                    ],
                    "pollutants": [
                        {
                            "code": "pm2p5",
                            "concentration": {"value": 15.0, "unit": "μg/m³"},
                            "subIndexes": [{"code": "cn-mee", "aqi": 21}],
                        }
                    ],
                },
            )
        if "/airquality/v1/daily/" in request.url.path:
            return httpx.Response(
                200,
                json={
                    "days": [
                        {"forecastStartTime": "2026-07-01T00:00+08:00", "indexes": [], "pollutants": []},
                        {
                            "forecastStartTime": "2026-07-02T00:00+08:00",
                            "indexes": [
                                {
                                    "code": "cn-mee",
                                    "name": "AQI (CN)",
                                    "aqi": 68,
                                    "category": "良",
                                    "health": {"effect": "轻微影响"},
                                }
                            ],
                            "pollutants": [{"code": "pm2p5", "concentration": {"value": 28.0, "unit": "μg/m³"}}],
                        },
                    ]
                },
            )
        return httpx.Response(404)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        qw = QWeatherProvider(client, authenticator=auth, base_url="https://qw.example", output_language="zh-CN")
        snap = await qw.fetch(31.23, 121.47)
        assert snap.allergen_advice_available is True
        assert snap.air_quality is not None
        assert snap.air_quality.aqi_display == "42"
        fut = await qw.fetch(31.23, 121.47, forecast_date=pendulum.date(2026, 7, 2))
        assert fut.air_quality is not None
        assert fut.air_quality.time_kind is AirQualityTimeKind.FORECAST
        assert fut.air_quality.aqi_display == "68"


async def test_aqicn_fallback_and_provider_factory_constraints() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if "/feed/geo:" in request.url.path:
            return httpx.Response(
                200,
                json={
                    "status": "ok",
                    "data": {
                        "aqi": 55,
                        "iaqi": {"pm25": {"v": 52}},
                        "city": {"name": "Station A", "url": "https://aqicn.example/a"},
                        "time": {"iso": "2026-07-01T08:00:00+08:00"},
                    },
                },
            )
        return httpx.Response(500)

    class _NoAQPrimary:
        async def fetch(
            self, latitude: float, longitude: float, *, forecast_date: pendulum.Date | None = None
        ) -> WeatherContextSnapshot:
            return WeatherContextSnapshot(
                "weather:primary",
                "Primary",
                "https://p.example",
                pendulum.datetime(2026, 7, 1, 8, 0, tz="Asia/Singapore"),
                ("Clear",),
            )

    class _FailingProvider:
        async def fetch(
            self, latitude: float, longitude: float, *, forecast_date: pendulum.Date | None = None
        ) -> WeatherContextSnapshot:
            msg = "down"
            raise WeatherContextError(msg)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        nea = NEASingaporeNowcastProvider(client, api_key="nea-k")
        with pytest.raises(UnsupportedForecastDateError):
            await nea.fetch(1.35, 103.82, forecast_date=pendulum.date(2026, 7, 2))

        aqicn = AQICNProvider(client, token="test-aqicn-key")  # noqa: S106
        cap = CapabilityProviderSet(
            weather_providers=(("failing", _FailingProvider()), ("primary", _NoAQPrimary())),
            air_quality=aqicn,
            supplements=(("broken-supp", _FailingProvider()),),
        )
        snaps = await cap.fetch_all(1.35, 103.82)
        assert len(snaps) == 1
        assert snaps[0].air_quality is not None
        assert snaps[0].air_quality.source_id == "air-quality:aqicn"

        cap_no_aq = CapabilityProviderSet(weather_providers=(("primary", _NoAQPrimary()),))
        with pytest.raises(WeatherContextError, match="AQICN_API_TOKEN"):
            await cap_no_aq.fetch(1.35, 103.82)

        loc_cn = ResolvedLocation("cn", "Shanghai", 31.2, 121.4, "CN", "Shanghai", "Asia/Shanghai", True)
        built_default = weather_context_provider(client, loc_cn)
        assert [name for name, _ in built_default.weather_providers] == ["open-meteo"]
        with pytest.raises(ValueError, match="missing JWT configuration"):
            weather_context_provider(client, loc_cn, configured_providers=("qweather",))

        loc_jp_no_code = ResolvedLocation("jp", "Tokyo", 35.6, 139.7, "JP", "Tokyo", "Asia/Tokyo", False)
        built_jp = weather_context_provider(client, loc_jp_no_code, configured_providers=("open-meteo", "jma-jp"))
        assert built_jp.supplements == ()
        with pytest.raises(ValueError, match="six digits"):
            JMAJapanForecastProvider(client, office_code=None)


async def test_weather_provider_malformed_response_guards() -> None:
    priv_b64, _ = _ed25519_pair()
    auth = QWeatherJWTAuthenticator(project_id="p", credential_id="c", private_key_base64=priv_b64)

    def bad_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/forecast":
            return httpx.Response(200, json={"daily": "not-a-dict"})
        if request.url.path == "/v7/weather/3d":
            return httpx.Response(200, json={"code": "403"})
        if request.url.path.endswith("/130000.json"):
            return httpx.Response(200, json=[{"timeSeries": []}])
        if request.url.path == "/v2/real-time/api/two-hr-forecast":
            return httpx.Response(200, json={"data": {"items": []}})
        if "/feed/geo:" in request.url.path:
            return httpx.Response(200, json={"status": "error"})
        return httpx.Response(500)

    async with httpx.AsyncClient(transport=httpx.MockTransport(bad_handler)) as client:
        with pytest.raises(WeatherContextError, match="daily forecast must be an object"):
            await OpenMeteoProvider(client).fetch(1.0, 2.0)
        with pytest.raises(WeatherContextError, match="non-success weather status code=403"):
            await QWeatherProvider(client, authenticator=auth, base_url="https://qw.example").fetch(31.2, 121.4)
        with pytest.raises(WeatherContextError, match="no time series"):
            await JMAJapanForecastProvider(client, office_code="130000").fetch(35.6, 139.7)
        with pytest.raises(WeatherContextError, match="contains no item"):
            await NEASingaporeNowcastProvider(client).fetch(1.35, 103.82)

        class _PlainPrimary:
            async def fetch(
                self, latitude: float, longitude: float, *, forecast_date: pendulum.Date | None = None
            ) -> WeatherContextSnapshot:
                return WeatherContextSnapshot(
                    "w", "W", "https://w", pendulum.datetime(2026, 7, 1, 8, 0, tz="UTC"), ("Ok",)
                )

        cap_fail = CapabilityProviderSet(
            weather_providers=(("p", _PlainPrimary()),),
            air_quality=AQICNProvider(client, token="test-aqicn-key"),  # noqa: S106
        )
        with pytest.raises(WeatherContextError, match="AQICN fallback failed"):
            await cap_fail.fetch(1.0, 2.0)
