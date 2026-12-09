"""Unit and integration tests for WeatherAgent, RouteAgent, TTL caching, fallback, and risk integration."""

from __future__ import annotations

from fastapi.testclient import TestClient
import httpx
import pytest

from app.agents.coordinator import AuctionOrchestrator
from app.db import ReliefDatabase
from app.models import PriorityLevel, ReliefJobCreate, SupplyType


@pytest.mark.asyncio
async def test_weather_agent_cache_hits_and_ttl_expiry(
    db: ReliefDatabase, orchestrator: AuctionOrchestrator
) -> None:
    call_count = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal call_count
        call_count += 1
        return httpx.Response(
            200,
            json={
                "current": {
                    "temperature_2m": 39.0,
                    "precipitation": 24.5,
                    "wind_speed_10m": 45.0,
                }
            },
        )

    transport = httpx.MockTransport(handler)
    orchestrator.weather_agent.http_client_factory = lambda: httpx.AsyncClient(
        transport=transport
    )

    first = await orchestrator.weather_agent.assess_location(
        location_id="sh-secbad",
        lat=17.4435,
        lon=78.4970,
        job_id="job-w-1",
        emit_event=True,
    )
    assert first.from_cache is False
    assert first.fallback is False
    assert first.rainfall_mm == 24.5
    assert first.weather_hazard_score > 0.5
    assert call_count == 1

    # Second assessment for same location must hit SQLite cache
    second = await orchestrator.weather_agent.assess_location(
        location_id="sh-secbad",
        lat=17.4435,
        lon=78.4970,
        job_id="job-w-1",
        emit_event=True,
    )
    assert second.from_cache is True
    assert second.weather_hazard_score == first.weather_hazard_score
    assert call_count == 1

    # Verify WEATHER_ASSESSED events emitted
    events = await db.list_events("job-w-1")
    assert [e.event_type for e in events] == ["WEATHER_ASSESSED", "WEATHER_ASSESSED"]

    # Verify expired TTL forces a fresh HTTP fetch
    orchestrator.weather_agent.cache_ttl_seconds = 0
    await db.set_cached_api(
        cache_key="weather:17.444:78.497",
        provider="open-meteo",
        payload={"rainfall_mm": 1.0, "wind_speed_kmh": 1.0, "temperature_c": 20.0},
        ttl_seconds=-10,
    )
    third = await orchestrator.weather_agent.assess_location(
        location_id="sh-secbad",
        lat=17.4435,
        lon=78.4970,
        emit_event=False,
    )
    assert third.from_cache is False
    assert call_count == 2


@pytest.mark.asyncio
async def test_weather_agent_offline_fallback(
    orchestrator: AuctionOrchestrator,
) -> None:
    def failing_handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectTimeout("Open-Meteo unreachable")

    transport = httpx.MockTransport(failing_handler)
    orchestrator.weather_agent.http_client_factory = lambda: httpx.AsyncClient(
        transport=transport
    )

    assessment = await orchestrator.weather_agent.assess_location(
        location_id="sh-madhapur",
        lat=17.4483,
        lon=78.3915,
        emit_event=False,
    )
    assert assessment.fallback is True
    assert assessment.from_cache is False
    assert 0.0 <= assessment.weather_hazard_score <= 1.0


@pytest.mark.asyncio
async def test_route_agent_osrm_cache_and_haversine_fallback(
    orchestrator: AuctionOrchestrator,
) -> None:
    osrm_calls = 0

    def osrm_handler(request: httpx.Request) -> httpx.Response:
        nonlocal osrm_calls
        osrm_calls += 1
        return httpx.Response(
            200,
            json={
                "code": "Ok",
                "routes": [
                    {
                        "distance": 14250.0,
                        "duration": 1260.0,
                        "geometry": {
                            "type": "LineString",
                            "coordinates": [
                                [78.4138, 17.4849],
                                [78.4500, 17.4600],
                                [78.4970, 17.4435],
                            ],
                        },
                    }
                ],
            },
        )

    transport = httpx.MockTransport(osrm_handler)
    orchestrator.route_agent.http_client_factory = lambda: httpx.AsyncClient(
        transport=transport
    )

    leg1 = await orchestrator.route_agent.get_route(
        job_id="job-r-1",
        warehouse_id="wh-kukatpally",
        shelter_id="sh-secbad",
        from_lat=17.4849,
        from_lon=78.4138,
        to_lat=17.4435,
        to_lon=78.4970,
    )
    assert leg1.fallback is False
    assert leg1.from_cache is False
    assert leg1.distance_km == 14.25
    assert leg1.duration_minutes == 21.0
    assert leg1.geometry == [[17.4849, 78.4138], [17.46, 78.45], [17.4435, 78.497]]
    assert osrm_calls == 1

    # Second call uses 24h SQLite cache
    leg2 = await orchestrator.route_agent.get_route(
        job_id="job-r-1",
        warehouse_id="wh-kukatpally",
        shelter_id="sh-secbad",
        from_lat=17.4849,
        from_lon=78.4138,
        to_lat=17.4435,
        to_lon=78.4970,
    )
    assert leg2.from_cache is True
    assert leg2.fallback is False
    assert osrm_calls == 1

    # Different destination with failing OSRM falls back cleanly to Haversine
    def failing_osrm(request: httpx.Request) -> httpx.Response:
        return httpx.Response(503, json={"code": "Error"})

    fail_transport = httpx.MockTransport(failing_osrm)
    orchestrator.route_agent.http_client_factory = lambda: httpx.AsyncClient(
        transport=fail_transport
    )
    fallback_leg = await orchestrator.route_agent.get_route(
        job_id="job-r-1",
        warehouse_id="wh-uppal",
        shelter_id="sh-lbnagar",
        from_lat=17.4065,
        from_lon=78.5591,
        to_lat=17.3457,
        to_lon=78.5522,
    )
    assert fallback_leg.fallback is True
    assert fallback_leg.distance_km > 0
    assert len(fallback_leg.geometry) == 2


@pytest.mark.asyncio
async def test_weather_and_route_geometry_increase_vehicle_risk(
    db: ReliefDatabase, orchestrator: AuctionOrchestrator
) -> None:
    # Clear weather baseline
    calm = await orchestrator.run_auction(
        ReliefJobCreate(
            job_id="job-calm-weather",
            shelter_id="sh-madhapur",
            supply_type=SupplyType.FOOD_WATER,
            quantity=300,
            priority=PriorityLevel.HIGH,
        )
    )
    assert calm.awarded_combination is not None
    calm_risk = calm.awarded_combination.route_risk

    await db.reset_state()

    # Severe storm + OSRM route detouring directly through Hussain Sagar hazard zone
    storm_transport = httpx.MockTransport(
        lambda req: httpx.Response(
            200,
            json={
                "current": {
                    "temperature_2m": 40.0,
                    "precipitation": 35.0,
                    "wind_speed_10m": 70.0,
                }
            },
        )
    )
    detour_osrm_transport = httpx.MockTransport(
        lambda req: httpx.Response(
            200,
            json={
                "code": "Ok",
                "routes": [
                    {
                        "distance": 16000.0,
                        "duration": 600.0,
                        "geometry": {
                            "type": "LineString",
                            "coordinates": [
                                [78.3489, 17.4401],
                                [78.4750, 17.4160],  # Passes right through hz-hussain-sagar
                                [78.3915, 17.4483],
                            ],
                        },
                    }
                ],
            },
        )
    )
    orchestrator.weather_agent.http_client_factory = lambda: httpx.AsyncClient(
        transport=storm_transport
    )
    orchestrator.route_agent.http_client_factory = lambda: httpx.AsyncClient(
        transport=detour_osrm_transport
    )

    stormy = await orchestrator.run_auction(
        ReliefJobCreate(
            job_id="job-storm-weather",
            shelter_id="sh-madhapur",
            supply_type=SupplyType.SHELTER_KITS,
            quantity=300,
            priority=PriorityLevel.HIGH,
        )
    )
    assert stormy.awarded_combination is not None
    assert stormy.awarded_combination.weather_hazard_score > 0.7
    assert stormy.awarded_combination.route_risk > calm_risk
    assert len(stormy.awarded_combination.route_geometry) >= 3


def test_weather_and_routes_rest_endpoints(app) -> None:
    with TestClient(app) as client:
        weather_resp = client.get("/weather/sh-secbad")
        assert weather_resp.status_code == 200
        weather_data = weather_resp.json()
        assert weather_data["location_id"] == "sh-secbad"
        assert 0.0 <= weather_data["weather_hazard_score"] <= 1.0

        assert client.get("/weather/sh-missing").status_code == 404

        job_resp = client.post(
            "/jobs",
            json={
                "job_id": "job-routes-api",
                "shelter_id": "sh-secbad",
                "supply_type": "medical",
                "quantity": 150,
            },
        )
        assert job_resp.status_code == 201

        routes_resp = client.get("/routes/job-routes-api")
        assert routes_resp.status_code == 200
        legs = routes_resp.json()
        assert len(legs) == 4
        assert all(leg["job_id"] == "job-routes-api" for leg in legs)
        assert all(len(leg["geometry"]) >= 2 for leg in legs)

        assert client.get("/routes/job-missing").status_code == 404
