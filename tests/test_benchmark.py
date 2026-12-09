"""Tests for swarm vs. naive_nearest benchmark runner and persistence endpoints."""

from __future__ import annotations

from fastapi.testclient import TestClient
import pytest

from app.benchmark import naive_nearest_dispatch
from app.db import ReliefDatabase
from app.models import JobStatus, PriorityLevel, ReliefJobCreate, SupplyType


@pytest.mark.asyncio
async def test_naive_nearest_dispatcher_ignores_skeptic(db: ReliefDatabase) -> None:
    res = await naive_nearest_dispatch(
        db,
        ReliefJobCreate(
            job_id="naive-test-1",
            shelter_id="sh-musi-east",
            supply_type=SupplyType.FOOD_WATER,
            quantity=500,
            priority=PriorityLevel.CRITICAL,
            risk_threshold=0.65,
        ),
    )
    assert res.status == JobStatus.AWARDED
    assert res.awarded_combination is not None
    # Naive picks nearest warehouse (wh-uppal) + nearest vehicle (veh-1), even if unsafe
    assert res.awarded_combination.warehouse_id == "wh-uppal"
    assert res.awarded_combination.vehicle_id == "veh-1"
    assert res.awarded_combination.route_risk > 0.65


def test_benchmark_determinism_structure_and_latest(app) -> None:
    with TestClient(app) as client:
        assert client.get("/benchmark/latest").status_code == 404

        req_payload = {
            "num_jobs": 4,
            "chaos_probability": 0.5,
            "seed": 12345,
        }
        r1 = client.post("/benchmark", json=req_payload)
        assert r1.status_code == 200
        d1 = r1.json()

        r2 = client.post("/benchmark", json=req_payload)
        assert r2.status_code == 200
        d2 = r2.json()

        # Verify expected structure
        for metrics_key in ("swarm", "naive"):
            m = d1[metrics_key]
            assert m["total_jobs"] == 4
            assert 0.0 <= m["safe_route_percentage"] <= 100.0
            assert 0.0 <= m["failure_rate"] <= 100.0
            assert m["average_dispatch_time_ms"] >= 0.0
            assert m["average_replan_time_ms"] >= 0.0
            assert m["average_delivery_eta_minutes"] >= 0.0

        # Swarm avoids unsafe routes whereas naive takes unsafe shortcuts on flood shelters
        assert d1["swarm"]["safe_route_percentage"] >= d1["naive"]["safe_route_percentage"]

        # Determinism check (ignoring timing wall-clock jitter and generated UUID)
        for field in (
            "total_jobs",
            "awarded_jobs",
            "failed_jobs",
            "chaos_events_triggered",
            "safe_route_percentage",
            "failure_rate",
            "average_delivery_eta_minutes",
        ):
            assert d1["swarm"][field] == d2["swarm"][field]
            assert d1["naive"][field] == d2["naive"][field]

        # Main DB must remain clean after isolated benchmark runs
        assert client.get("/health").json()["summary"]["jobs"] == 0

        latest = client.get("/benchmark/latest")
        assert latest.status_code == 200
        assert latest.json()["benchmark_id"] == d2["benchmark_id"]
