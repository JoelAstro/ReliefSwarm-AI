"""Shared pytest fixtures for the Hyderabad disaster relief backend tests."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import httpx
import pytest
import pytest_asyncio

from app.agents.coordinator import AuctionOrchestrator
from app.config import settings
from app.db import ReliefDatabase
from app.geo import haversine_km
from app.main import create_app
from app.ws import EventEmitter, WebSocketManager


def _default_mock_handler(request: httpx.Request) -> httpx.Response:
    host = request.url.host
    if "open-meteo.com" in host:
        return httpx.Response(
            200,
            json={
                "current": {
                    "temperature_2m": 29.0,
                    "precipitation": 1.5,
                    "rain": 1.5,
                    "wind_speed_10m": 12.0,
                }
            },
        )
    if "project-osrm.org" in host:
        # Parse /route/v1/driving/{lon1},{lat1};{lon2},{lat2}
        coords_part = request.url.path.split("/")[-1]
        p1, p2 = coords_part.split(";")
        lon1, lat1 = map(float, p1.split(","))
        lon2, lat2 = map(float, p2.split(","))
        dist_km = haversine_km(lat1, lon1, lat2, lon2)
        return httpx.Response(
            200,
            json={
                "code": "Ok",
                "routes": [
                    {
                        "distance": dist_km * 1000.0,
                        "duration": (dist_km / 42.0) * 3600.0,
                        "geometry": {
                            "type": "LineString",
                            "coordinates": [
                                [lon1, lat1],
                                [(lon1 + lon2) / 2.0, (lat1 + lat2) / 2.0],
                                [lon2, lat2],
                            ],
                        },
                    }
                ],
            },
        )
    return httpx.Response(404, json={"error": "Unexpected external URL in test"})


@pytest.fixture(autouse=True)
def mock_external_http(monkeypatch: pytest.MonkeyPatch) -> None:
    """Ensure all external Open-Meteo, OSRM, and Gemini calls are isolated during unit tests."""
    monkeypatch.delenv("GOOGLE_API_KEY", raising=False)
    no_key_settings = replace(settings, google_api_key=None)
    monkeypatch.setattr("app.gemini_client.settings", no_key_settings)
    monkeypatch.setattr("app.main.settings", no_key_settings)

    real_async_client = httpx.AsyncClient
    default_transport = httpx.MockTransport(_default_mock_handler)

    class PatchedAsyncClient(real_async_client):
        def __init__(self, *args, **kwargs):
            if "transport" not in kwargs:
                kwargs["transport"] = default_transport
            super().__init__(*args, **kwargs)

    monkeypatch.setattr("app.agents.weather.httpx.AsyncClient", PatchedAsyncClient)
    monkeypatch.setattr("app.agents.route.httpx.AsyncClient", PatchedAsyncClient)


@pytest_asyncio.fixture
async def db(tmp_path: Path) -> ReliefDatabase:
    database = ReliefDatabase(tmp_path / "test_relief.db")
    await database.init_db(seed=True)
    return database


@pytest.fixture
def ws_manager() -> WebSocketManager:
    return WebSocketManager()


@pytest.fixture
def emitter(db: ReliefDatabase, ws_manager: WebSocketManager) -> EventEmitter:
    return EventEmitter(db=db, ws_manager=ws_manager)


@pytest.fixture
def orchestrator(db: ReliefDatabase, emitter: EventEmitter) -> AuctionOrchestrator:
    return AuctionOrchestrator(db=db, emitter=emitter, default_risk_threshold=0.65)


@pytest.fixture
def app(tmp_path: Path):
    return create_app(db_path=str(tmp_path / "api_test.db"), risk_threshold=0.65)
