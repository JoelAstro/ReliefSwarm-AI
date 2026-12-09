"""Failure-mode and concurrency hardening tests for Relief Bazaar."""

from __future__ import annotations

import asyncio
from pathlib import Path

from fastapi.testclient import TestClient
import httpx
import pytest

from app.agents.coordinator import AuctionOrchestrator
from app.db import ReliefDatabase
from app.main import create_app
from app.models import JobStatus, PriorityLevel, ReliefJobCreate, SupplyType


def test_full_system_works_offline_without_internet(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Block Open-Meteo, OSRM, and Gemini explicitly
    def blocked_handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("Network disabled for offline failure-mode test")

    blocked_transport = httpx.MockTransport(blocked_handler)
    monkeypatch.delenv("GOOGLE_API_KEY", raising=False)

    offline_app = create_app(
        db_path=str(tmp_path / "offline.db"),
        risk_threshold=0.65,
        driver_reply_timeout_seconds=0.0,
    )
    offline_app.state.orchestrator.weather_agent.http_client_factory = (
        lambda: httpx.AsyncClient(transport=blocked_transport)
    )
    offline_app.state.orchestrator.route_agent.http_client_factory = (
        lambda: httpx.AsyncClient(transport=blocked_transport)
    )

    with TestClient(offline_app) as client:
        # 1. Auction completes via Haversine + weather fallback
        job_resp = client.post(
            "/jobs",
            json={
                "job_id": "offline-job-1",
                "shelter_id": "sh-secbad",
                "supply_type": "medical",
                "quantity": 150,
            },
        )
        assert job_resp.status_code == 201
        job_data = job_resp.json()
        assert job_data["status"] == "awarded"
        assert job_data["awarded_combination"]["route_fallback"] is True

        # 2. Chaos road flood + re-auction completes offline
        flood_resp = client.post(
            "/chaos/road-flood",
            json={"lat": 17.46, "lng": 78.45, "radius_km": 6.0, "severity": 0.98},
        )
        assert flood_resp.status_code == 200
        assert "offline-job-1" in flood_resp.json()["affected_job_ids"]

        # 3. Benchmark completes offline
        bench_resp = client.post(
            "/benchmark",
            json={"num_jobs": 2, "chaos_probability": 0.5, "seed": 9},
        )
        assert bench_resp.status_code == 200
        assert bench_resp.json()["swarm"]["total_jobs"] == 2

        # 4. Demo run completes offline
        demo_resp = client.post("/demo/run", json={"step_delay_seconds": 0.0})
        assert demo_resp.status_code == 200
        assert demo_resp.json()["status"] == "completed"


@pytest.mark.asyncio
async def test_simultaneous_competing_jobs_never_double_award_vehicle(
    db: ReliefDatabase, orchestrator: AuctionOrchestrator
) -> None:
    req1 = ReliefJobCreate(
        job_id="sim-race-1",
        shelter_id="sh-secbad",
        supply_type=SupplyType.MEDICAL,
        quantity=200,
        priority=PriorityLevel.CRITICAL,
    )
    req2 = ReliefJobCreate(
        job_id="sim-race-2",
        shelter_id="sh-secbad",
        supply_type=SupplyType.MEDICAL,
        quantity=200,
        priority=PriorityLevel.CRITICAL,
    )

    res1, res2 = await asyncio.gather(
        orchestrator.run_auction(req1),
        orchestrator.run_auction(req2),
    )

    assert res1.status == JobStatus.AWARDED
    assert res2.status == JobStatus.AWARDED
    assert res1.awarded_combination is not None
    assert res2.awarded_combination is not None
    assert (
        res1.awarded_combination.vehicle_id != res2.awarded_combination.vehicle_id
    )

    v1 = await db.get_vehicle(res1.awarded_combination.vehicle_id)
    v2 = await db.get_vehicle(res2.awarded_combination.vehicle_id)
    assert v1 is not None and v1.status == "dispatched"
    assert v2 is not None and v2.status == "dispatched"


def test_all_vehicles_broken_down_fails_cleanly_without_crash(app) -> None:
    with TestClient(app) as client:
        vehicles = client.get("/vehicles").json()
        for v in vehicles:
            r = client.post(f"/chaos/vehicle-breakdown/{v['id']}")
            assert r.status_code == 200

        job_resp = client.post(
            "/jobs",
            json={
                "job_id": "job-no-vehicles",
                "shelter_id": "sh-madhapur",
                "supply_type": "food_water",
                "quantity": 200,
            },
        )
        assert job_resp.status_code == 201
        data = job_resp.json()
        assert data["status"] == "failed"
        assert data["awarded_combination"] is None
        assert all(not b["eligible"] for b in data["vehicle_bids"])

        events = client.get("/events?job_id=job-no-vehicles").json()
        assert events[-1]["event_type"] == "AUCTION_FAILED"


def test_flood_covering_destination_shelter_itself_handles_gracefully(app) -> None:
    with TestClient(app) as client:
        shelters = {s["id"]: s for s in client.get("/shelters").json()}
        secbad = shelters["sh-secbad"]

        # Award an initial job to sh-secbad
        first = client.post(
            "/jobs",
            json={
                "job_id": "job-flood-shelter",
                "shelter_id": "sh-secbad",
                "supply_type": "food_water",
                "quantity": 300,
            },
        )
        assert first.status_code == 201
        assert first.json()["status"] == "awarded"

        # Inject a catastrophic flood centered directly on the destination shelter itself
        flood = client.post(
            "/chaos/road-flood",
            json={
                "lat": secbad["lat"],
                "lng": secbad["lon"],
                "radius_km": 3.5,
                "severity": 0.99,
                "name": "Direct Shelter Flood",
            },
        )
        assert flood.status_code == 200
        flood_data = flood.json()
        assert "job-flood-shelter" in flood_data["affected_job_ids"]

        reauction = flood_data["reauctions"][0]
        # Either Skeptic approves only flood-resilient vehicles (terrain_rating >= 0.90)
        # or vetoes all candidates cleanly; never awards a standard van into a 0.99 epicenter.
        if reauction["status"] == "awarded":
            assert reauction["awarded_combination"]["vehicle_type"] in {
                "amphibious",
                "all_terrain",
            }
            assert reauction["awarded_combination"]["route_risk"] <= 0.65
        else:
            assert reauction["status"] == "vetoed"
            assert any(r["vetoed"] for r in reauction["skeptic_reviews"])
