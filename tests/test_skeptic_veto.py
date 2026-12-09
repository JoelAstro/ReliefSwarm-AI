"""Unit tests verifying SkepticAgent route-risk vetoes and fallback awards."""

from __future__ import annotations

import pytest

from app.agents.coordinator import AuctionOrchestrator
from app.db import ReliefDatabase
from app.models import JobStatus, PriorityLevel, ReliefJobCreate, SupplyType


@pytest.mark.asyncio
async def test_skeptic_vetoes_unsafe_truck_and_awards_resilient_vehicle(
    db: ReliefDatabase, orchestrator: AuctionOrchestrator
) -> None:
    # Amberpet Musi Relief Camp lies inside the Musi River Flash-Flood Corridor.
    # Standard trucks/vans exceed risk_threshold=0.65; Skeptic vetoes them and
    # Coordinator falls back to a flood-resilient vehicle (all-terrain or amphibious).
    result = await orchestrator.run_auction(
        ReliefJobCreate(
            shelter_id="sh-musi-east",
            supply_type=SupplyType.FOOD_WATER,
            quantity=900,
            priority=PriorityLevel.CRITICAL,
            risk_threshold=0.65,
        )
    )

    assert result.status == JobStatus.AWARDED
    assert result.awarded_combination is not None
    assert result.awarded_combination.route_risk <= 0.65
    assert result.awarded_combination.vehicle_type in {"amphibious", "all_terrain"}

    vetoed_reviews = [r for r in result.skeptic_reviews if r.vetoed]
    approved_reviews = [r for r in result.skeptic_reviews if not r.vetoed]
    assert len(vetoed_reviews) >= 1
    assert len(approved_reviews) == 1
    assert all(r.route_risk > 0.65 for r in vetoed_reviews)

    events = await db.list_events(result.job_id)
    event_types = [e.event_type for e in events]
    assert "SKEPTIC_VETO" in event_types
    assert "SKEPTIC_APPROVED" in event_types
    assert event_types[-1] == "AUCTION_AWARDED"


@pytest.mark.asyncio
async def test_skeptic_vetoes_all_when_route_hazard_exceeds_threshold(
    db: ReliefDatabase, orchestrator: AuctionOrchestrator
) -> None:
    warehouses_before = {w.id: w.inventory["medical"] for w in await db.list_warehouses()}

    result = await orchestrator.run_auction(
        ReliefJobCreate(
            shelter_id="sh-musi-east",
            supply_type=SupplyType.MEDICAL,
            quantity=300,
            priority=PriorityLevel.HIGH,
            risk_threshold=0.20,
            route_hazard_multiplier=2.0,
        )
    )

    assert result.status == JobStatus.VETOED
    assert result.awarded_combination is None
    assert len(result.skeptic_reviews) == len(result.ranked_combinations)
    assert all(r.vetoed for r in result.skeptic_reviews)

    # Ensure zero state mutations occurred on full veto
    warehouses_after = {w.id: w.inventory["medical"] for w in await db.list_warehouses()}
    assert warehouses_after == warehouses_before
    vehicles_after = await db.list_vehicles()
    assert all(v.status == "available" for v in vehicles_after)

    events = await db.list_events(result.job_id)
    assert events[-1].event_type == "AUCTION_FAILED"
