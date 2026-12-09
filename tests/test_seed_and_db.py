"""Unit tests for Hyderabad synthetic seed data and SQLite state persistence."""

from __future__ import annotations

import pytest

from app.db import ReliefDatabase
from app.models import JobStatus, PriorityLevel, ReliefJob, SupplyType


@pytest.mark.asyncio
async def test_seed_counts_and_hyderabad_bounds(db: ReliefDatabase) -> None:
    warehouses = await db.list_warehouses()
    vehicles = await db.list_vehicles()
    shelters = await db.list_shelters()
    hazards = await db.list_hazard_zones()

    assert len(warehouses) == 4
    assert len(vehicles) == 8
    assert len(shelters) == 6
    assert len(hazards) >= 3

    for entity in [*warehouses, *vehicles, *shelters]:
        assert 17.1 <= entity.lat <= 17.6
        assert 78.2 <= entity.lon <= 78.7


@pytest.mark.asyncio
async def test_sqlite_award_mutation_and_reset(db: ReliefDatabase) -> None:
    wh_before = await db.get_warehouse("wh-uppal")
    veh_before = await db.get_vehicle("veh-1")
    sh_before = await db.get_shelter("sh-secbad")
    assert wh_before is not None and veh_before is not None and sh_before is not None

    job = ReliefJob(
        id="job-test-db-1",
        shelter_id="sh-secbad",
        supply_type=SupplyType.FOOD_WATER,
        quantity=300,
        priority=PriorityLevel.HIGH,
    )
    await db.create_job(job)
    await db.apply_award(job, "wh-uppal", "veh-1")

    wh_after = await db.get_warehouse("wh-uppal")
    veh_after = await db.get_vehicle("veh-1")
    sh_after = await db.get_shelter("sh-secbad")
    job_after = await db.get_job("job-test-db-1")

    assert wh_after is not None and veh_after is not None and sh_after is not None
    assert job_after is not None
    assert wh_after.inventory["food_water"] == wh_before.inventory["food_water"] - 300
    assert veh_after.status == "dispatched"
    assert sh_after.active_demand["food_water"] == sh_before.active_demand["food_water"] - 300
    assert job_after.status == JobStatus.AWARDED

    await db.reset_state()
    wh_reset = await db.get_warehouse("wh-uppal")
    veh_reset = await db.get_vehicle("veh-1")
    assert wh_reset is not None and veh_reset is not None
    assert wh_reset.inventory["food_water"] == wh_before.inventory["food_water"]
    assert veh_reset.status == "available"
    assert await db.list_jobs() == []
