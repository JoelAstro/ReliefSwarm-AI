"""Unit tests for Google ADK Contract Net auction and agent bidding."""

from __future__ import annotations

import pytest

from app.agents.coordinator import AuctionOrchestrator
from app.db import ReliefDatabase
from app.models import JobStatus, PriorityLevel, ReliefJobCreate, SupplyType


@pytest.mark.asyncio
async def test_contract_net_auction_happy_path(
    db: ReliefDatabase, orchestrator: AuctionOrchestrator
) -> None:
    result = await orchestrator.run_auction(
        ReliefJobCreate(
            shelter_id="sh-secbad",
            supply_type=SupplyType.MEDICAL,
            quantity=250,
            priority=PriorityLevel.HIGH,
        )
    )

    assert result.status == JobStatus.AWARDED
    assert result.awarded_combination is not None
    assert len(result.warehouse_bids) == 4
    assert all(b.eligible for b in result.warehouse_bids)
    for wb in result.warehouse_bids:
        assert wb.cost > 0
        assert wb.eta_minutes > 0
        assert 0.0 <= wb.risk <= 1.0
        assert wb.capacity >= 250

    assert len(result.vehicle_bids) == 32  # 8 vehicles x 4 eligible warehouses
    for vb in result.vehicle_bids:
        assert vb.cost > 0
        assert vb.eta_minutes > 0
        assert 0.0 <= vb.risk <= 1.0
        assert vb.capacity >= 250
    assert result.awarded_combination.total_cost > 0
    assert result.awarded_combination.total_eta_minutes > 0
    assert result.awarded_combination.effective_capacity >= 250
    assert result.awarded_combination.route_risk <= 0.65

    # Verify SQLite state updated for awarded warehouse & vehicle
    awarded = result.awarded_combination
    wh = await db.get_warehouse(awarded.warehouse_id)
    veh = await db.get_vehicle(awarded.vehicle_id)
    assert wh is not None and veh is not None
    assert veh.status == "dispatched"

    # Verify sequenced events persisted in SQLite
    events = await db.list_events(result.job_id)
    event_types = [e.event_type for e in events]
    assert event_types[0] == "AUCTION_STARTED"
    assert event_types[1] == "CFP_BROADCAST"
    assert "WAREHOUSE_BID_SUBMITTED" in event_types
    assert "VEHICLE_BID_SUBMITTED" in event_types
    assert "BIDS_EVALUATED" in event_types
    assert "AWARD_PROPOSED" in event_types
    assert "SKEPTIC_APPROVED" in event_types
    assert event_types[-1] == "AUCTION_AWARDED"
    assert [e.sequence for e in events] == list(range(1, len(events) + 1))


@pytest.mark.asyncio
async def test_dispatched_vehicle_cannot_win_second_auction(
    db: ReliefDatabase, orchestrator: AuctionOrchestrator
) -> None:
    first = await orchestrator.run_auction(
        ReliefJobCreate(
            shelter_id="sh-madhapur",
            supply_type=SupplyType.FOOD_WATER,
            quantity=500,
            priority=PriorityLevel.MEDIUM,
        )
    )
    assert first.awarded_combination is not None
    first_vehicle_id = first.awarded_combination.vehicle_id

    second = await orchestrator.run_auction(
        ReliefJobCreate(
            shelter_id="sh-madhapur",
            supply_type=SupplyType.FOOD_WATER,
            quantity=500,
            priority=PriorityLevel.MEDIUM,
        )
    )
    assert second.awarded_combination is not None
    assert second.awarded_combination.vehicle_id != first_vehicle_id

    declined_for_first = [
        b
        for b in second.vehicle_bids
        if b.vehicle_id == first_vehicle_id and not b.eligible
    ]
    assert len(declined_for_first) == 1
    assert "dispatched" in (declined_for_first[0].reason or "")


@pytest.mark.asyncio
async def test_oversized_quantity_fails_auction_gracefully(
    orchestrator: AuctionOrchestrator,
) -> None:
    result = await orchestrator.run_auction(
        ReliefJobCreate(
            shelter_id="sh-lbnagar",
            supply_type=SupplyType.FOOD_WATER,
            quantity=9500,  # Exceeds every warehouse stock & every vehicle capacity
            priority=PriorityLevel.CRITICAL,
        )
    )

    assert result.status == JobStatus.FAILED
    assert result.awarded_combination is None
    assert all(not b.eligible for b in result.warehouse_bids)
