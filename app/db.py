"""Async SQLite state and event store for the disaster relief Contract Net system."""

from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import datetime, timezone
import json
from pathlib import Path
import time
from typing import Any, AsyncIterator

import aiosqlite

from app.models import (
    AuctionEvent,
    AuctionResult,
    BenchmarkResult,
    DriverMessage,
    HazardZone,
    JobStatus,
    PriorityLevel,
    ReliefJob,
    RouteLeg,
    Shelter,
    SkepticReview,
    SupplyType,
    Vehicle,
    VehicleBid,
    Warehouse,
    WarehouseBid,
    WeatherAssessment,
)
from app.seed import (
    get_seed_hazard_zones,
    get_seed_shelters,
    get_seed_vehicles,
    get_seed_warehouses,
)


SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS warehouses (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    area TEXT NOT NULL,
    lat REAL NOT NULL,
    lon REAL NOT NULL,
    inventory_json TEXT NOT NULL,
    max_capacity INTEGER NOT NULL,
    handling_cost_per_unit REAL NOT NULL,
    loading_eta_minutes REAL NOT NULL,
    local_risk REAL NOT NULL,
    active INTEGER NOT NULL DEFAULT 1
);

CREATE TABLE IF NOT EXISTS vehicles (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    vehicle_type TEXT NOT NULL,
    lat REAL NOT NULL,
    lon REAL NOT NULL,
    capacity INTEGER NOT NULL,
    speed_kmh REAL NOT NULL,
    cost_per_km REAL NOT NULL,
    terrain_rating REAL NOT NULL,
    status TEXT NOT NULL DEFAULT 'available'
);

CREATE TABLE IF NOT EXISTS shelters (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    area TEXT NOT NULL,
    lat REAL NOT NULL,
    lon REAL NOT NULL,
    population INTEGER NOT NULL,
    vulnerability_risk REAL NOT NULL,
    priority TEXT NOT NULL,
    active_demand_json TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS hazard_zones (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    lat REAL NOT NULL,
    lon REAL NOT NULL,
    radius_km REAL NOT NULL,
    severity REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS relief_jobs (
    id TEXT PRIMARY KEY,
    shelter_id TEXT NOT NULL,
    supply_type TEXT NOT NULL,
    quantity INTEGER NOT NULL,
    priority TEXT NOT NULL,
    risk_threshold REAL NOT NULL,
    route_hazard_multiplier REAL NOT NULL,
    max_perishable_eta_minutes REAL NOT NULL DEFAULT 60.0,
    status TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS warehouse_bids (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id TEXT NOT NULL,
    warehouse_id TEXT NOT NULL,
    eligible INTEGER NOT NULL,
    reason TEXT,
    cost REAL NOT NULL,
    eta_minutes REAL NOT NULL,
    risk REAL NOT NULL,
    capacity INTEGER NOT NULL,
    payload_json TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS vehicle_bids (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id TEXT NOT NULL,
    vehicle_id TEXT NOT NULL,
    warehouse_id TEXT,
    eligible INTEGER NOT NULL,
    reason TEXT,
    cost REAL NOT NULL,
    eta_minutes REAL NOT NULL,
    risk REAL NOT NULL,
    capacity INTEGER NOT NULL,
    distance_km REAL NOT NULL,
    payload_json TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS skeptic_reviews (
    review_id TEXT PRIMARY KEY,
    job_id TEXT NOT NULL,
    combination_id TEXT NOT NULL,
    warehouse_id TEXT NOT NULL,
    vehicle_id TEXT NOT NULL,
    route_risk REAL NOT NULL,
    risk_threshold REAL NOT NULL,
    vetoed INTEGER NOT NULL,
    reason_code TEXT NOT NULL DEFAULT 'APPROVED',
    evidence_json TEXT NOT NULL DEFAULT '{}',
    explanation TEXT NOT NULL DEFAULT '',
    source TEXT NOT NULL DEFAULT 'fallback',
    reason TEXT NOT NULL,
    reviewed_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS auction_results (
    job_id TEXT PRIMARY KEY,
    status TEXT NOT NULL,
    awarded_combination_json TEXT,
    result_json TEXT NOT NULL,
    completed_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS events (
    event_id TEXT PRIMARY KEY,
    job_id TEXT NOT NULL,
    sequence INTEGER NOT NULL,
    event_type TEXT NOT NULL,
    agent TEXT NOT NULL,
    timestamp TEXT NOT NULL,
    payload_json TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_events_job_seq ON events(job_id, sequence);

CREATE TABLE IF NOT EXISTS api_cache (
    cache_key TEXT PRIMARY KEY,
    provider TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    expires_at REAL NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS weather_assessments (
    location_id TEXT PRIMARY KEY,
    payload_json TEXT NOT NULL,
    assessed_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS route_records (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id TEXT NOT NULL,
    warehouse_id TEXT NOT NULL,
    vehicle_id TEXT,
    shelter_id TEXT NOT NULL,
    leg_type TEXT NOT NULL,
    distance_km REAL NOT NULL,
    duration_minutes REAL NOT NULL,
    geometry_json TEXT NOT NULL,
    from_cache INTEGER NOT NULL,
    fallback INTEGER NOT NULL,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_routes_job ON route_records(job_id);

CREATE TABLE IF NOT EXISTS benchmark_runs (
    benchmark_id TEXT PRIMARY KEY,
    seed INTEGER NOT NULL,
    result_json TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS driver_messages (
    message_id TEXT PRIMARY KEY,
    vehicle_id TEXT NOT NULL,
    job_id TEXT,
    direction TEXT NOT NULL,
    channel TEXT NOT NULL,
    text TEXT NOT NULL,
    status TEXT NOT NULL,
    lat REAL,
    lng REAL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS job_excluded_vehicles (
    job_id TEXT NOT NULL,
    vehicle_id TEXT NOT NULL,
    reason TEXT NOT NULL,
    PRIMARY KEY (job_id, vehicle_id)
);
"""


class ReliefDatabase:
    """SQLite persistence repository for relief entities, auctions, and events."""

    def __init__(self, db_path: str | Path) -> None:
        self.db_path = str(db_path)

    @asynccontextmanager
    async def _connect(self) -> AsyncIterator[aiosqlite.Connection]:
        async with aiosqlite.connect(self.db_path) as conn:
            conn.row_factory = aiosqlite.Row
            await conn.execute("PRAGMA foreign_keys = ON;")
            yield conn

    async def init_db(self, seed: bool = True) -> None:
        """Create schema tables and optionally seed Hyderabad synthetic data if empty."""
        Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
        async with self._connect() as conn:
            await conn.executescript(SCHEMA_SQL)
            await conn.commit()
        if seed:
            await self.seed_if_empty()

    async def seed_if_empty(self) -> None:
        """Populate Hyderabad warehouses, vehicles, shelters, and hazard zones if empty."""
        async with self._connect() as conn:
            cursor = await conn.execute("SELECT COUNT(*) AS cnt FROM warehouses")
            row = await cursor.fetchone()
            if row and row["cnt"] > 0:
                return
            await self._insert_seed_data(conn)
            await conn.commit()

    async def reset_state(self) -> None:
        """Clear all operational state and re-seed initial Hyderabad entities."""
        async with self._connect() as conn:
            for table in (
                "job_excluded_vehicles",
                "driver_messages",
                "route_records",
                "weather_assessments",
                "api_cache",
                "events",
                "auction_results",
                "skeptic_reviews",
                "vehicle_bids",
                "warehouse_bids",
                "relief_jobs",
                "hazard_zones",
                "shelters",
                "vehicles",
                "warehouses",
            ):
                await conn.execute(f"DELETE FROM {table}")
            await self._insert_seed_data(conn)
            await conn.commit()

    async def _insert_seed_data(self, conn: aiosqlite.Connection) -> None:
        for wh in get_seed_warehouses():
            await conn.execute(
                """
                INSERT INTO warehouses (
                    id, name, area, lat, lon, inventory_json, max_capacity,
                    handling_cost_per_unit, loading_eta_minutes, local_risk, active
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    wh.id,
                    wh.name,
                    wh.area,
                    wh.lat,
                    wh.lon,
                    json.dumps(wh.inventory),
                    wh.max_capacity,
                    wh.handling_cost_per_unit,
                    wh.loading_eta_minutes,
                    wh.local_risk,
                    int(wh.active),
                ),
            )

        for veh in get_seed_vehicles():
            await conn.execute(
                """
                INSERT INTO vehicles (
                    id, name, vehicle_type, lat, lon, capacity,
                    speed_kmh, cost_per_km, terrain_rating, status
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    veh.id,
                    veh.name,
                    veh.vehicle_type,
                    veh.lat,
                    veh.lon,
                    veh.capacity,
                    veh.speed_kmh,
                    veh.cost_per_km,
                    veh.terrain_rating,
                    veh.status,
                ),
            )

        for sh in get_seed_shelters():
            await conn.execute(
                """
                INSERT INTO shelters (
                    id, name, area, lat, lon, population,
                    vulnerability_risk, priority, active_demand_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    sh.id,
                    sh.name,
                    sh.area,
                    sh.lat,
                    sh.lon,
                    sh.population,
                    sh.vulnerability_risk,
                    sh.priority.value,
                    json.dumps(sh.active_demand),
                ),
            )

        for hz in get_seed_hazard_zones():
            await conn.execute(
                """
                INSERT INTO hazard_zones (id, name, lat, lon, radius_km, severity)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (hz.id, hz.name, hz.lat, hz.lon, hz.radius_km, hz.severity),
            )

    @staticmethod
    def _row_to_warehouse(row: aiosqlite.Row) -> Warehouse:
        return Warehouse(
            id=row["id"],
            name=row["name"],
            area=row["area"],
            lat=row["lat"],
            lon=row["lon"],
            inventory=json.loads(row["inventory_json"]),
            max_capacity=row["max_capacity"],
            handling_cost_per_unit=row["handling_cost_per_unit"],
            loading_eta_minutes=row["loading_eta_minutes"],
            local_risk=row["local_risk"],
            active=bool(row["active"]),
        )

    @staticmethod
    def _row_to_vehicle(row: aiosqlite.Row) -> Vehicle:
        return Vehicle(
            id=row["id"],
            name=row["name"],
            vehicle_type=row["vehicle_type"],
            lat=row["lat"],
            lon=row["lon"],
            capacity=row["capacity"],
            speed_kmh=row["speed_kmh"],
            cost_per_km=row["cost_per_km"],
            terrain_rating=row["terrain_rating"],
            status=row["status"],
        )

    @staticmethod
    def _row_to_shelter(row: aiosqlite.Row) -> Shelter:
        return Shelter(
            id=row["id"],
            name=row["name"],
            area=row["area"],
            lat=row["lat"],
            lon=row["lon"],
            population=row["population"],
            vulnerability_risk=row["vulnerability_risk"],
            priority=PriorityLevel(row["priority"]),
            active_demand=json.loads(row["active_demand_json"]),
        )

    async def list_warehouses(self) -> list[Warehouse]:
        async with self._connect() as conn:
            cursor = await conn.execute("SELECT * FROM warehouses ORDER BY id")
            rows = await cursor.fetchall()
            return [self._row_to_warehouse(r) for r in rows]

    async def get_warehouse(self, warehouse_id: str) -> Warehouse | None:
        async with self._connect() as conn:
            cursor = await conn.execute(
                "SELECT * FROM warehouses WHERE id = ?", (warehouse_id,)
            )
            row = await cursor.fetchone()
            return self._row_to_warehouse(row) if row else None

    async def list_vehicles(self) -> list[Vehicle]:
        async with self._connect() as conn:
            cursor = await conn.execute("SELECT * FROM vehicles ORDER BY id")
            rows = await cursor.fetchall()
            return [self._row_to_vehicle(r) for r in rows]

    async def get_vehicle(self, vehicle_id: str) -> Vehicle | None:
        async with self._connect() as conn:
            cursor = await conn.execute(
                "SELECT * FROM vehicles WHERE id = ?", (vehicle_id,)
            )
            row = await cursor.fetchone()
            return self._row_to_vehicle(row) if row else None

    async def list_shelters(self) -> list[Shelter]:
        async with self._connect() as conn:
            cursor = await conn.execute("SELECT * FROM shelters ORDER BY id")
            rows = await cursor.fetchall()
            return [self._row_to_shelter(r) for r in rows]

    async def get_shelter(self, shelter_id: str) -> Shelter | None:
        async with self._connect() as conn:
            cursor = await conn.execute(
                "SELECT * FROM shelters WHERE id = ?", (shelter_id,)
            )
            row = await cursor.fetchone()
            return self._row_to_shelter(row) if row else None

    async def list_hazard_zones(self) -> list[HazardZone]:
        async with self._connect() as conn:
            cursor = await conn.execute("SELECT * FROM hazard_zones ORDER BY id")
            rows = await cursor.fetchall()
            return [
                HazardZone(
                    id=r["id"],
                    name=r["name"],
                    lat=r["lat"],
                    lon=r["lon"],
                    radius_km=r["radius_km"],
                    severity=r["severity"],
                )
                for r in rows
            ]

    async def create_job(self, job: ReliefJob) -> ReliefJob:
        async with self._connect() as conn:
            await conn.execute(
                """
                INSERT INTO relief_jobs (
                    id, shelter_id, supply_type, quantity, priority,
                    risk_threshold, route_hazard_multiplier, max_perishable_eta_minutes,
                    status, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    job.id,
                    job.shelter_id,
                    job.supply_type.value,
                    job.quantity,
                    job.priority.value,
                    job.risk_threshold,
                    job.route_hazard_multiplier,
                    job.max_perishable_eta_minutes,
                    job.status.value,
                    job.created_at,
                ),
            )
            await conn.commit()
        return job

    async def update_job_status(self, job_id: str, status: JobStatus) -> None:
        async with self._connect() as conn:
            await conn.execute(
                "UPDATE relief_jobs SET status = ? WHERE id = ?",
                (status.value, job_id),
            )
            await conn.commit()

    async def get_job(self, job_id: str) -> ReliefJob | None:
        async with self._connect() as conn:
            cursor = await conn.execute(
                "SELECT * FROM relief_jobs WHERE id = ?", (job_id,)
            )
            r = await cursor.fetchone()
            if not r:
                return None
            return ReliefJob(
                id=r["id"],
                shelter_id=r["shelter_id"],
                supply_type=SupplyType(r["supply_type"]),
                quantity=r["quantity"],
                priority=PriorityLevel(r["priority"]),
                risk_threshold=r["risk_threshold"],
                route_hazard_multiplier=r["route_hazard_multiplier"],
                max_perishable_eta_minutes=r["max_perishable_eta_minutes"],
                status=JobStatus(r["status"]),
                created_at=r["created_at"],
            )

    async def list_jobs(self) -> list[ReliefJob]:
        async with self._connect() as conn:
            cursor = await conn.execute(
                "SELECT * FROM relief_jobs ORDER BY created_at DESC"
            )
            rows = await cursor.fetchall()
            return [
                ReliefJob(
                    id=r["id"],
                    shelter_id=r["shelter_id"],
                    supply_type=SupplyType(r["supply_type"]),
                    quantity=r["quantity"],
                    priority=PriorityLevel(r["priority"]),
                    risk_threshold=r["risk_threshold"],
                    route_hazard_multiplier=r["route_hazard_multiplier"],
                    max_perishable_eta_minutes=r["max_perishable_eta_minutes"],
                    status=JobStatus(r["status"]),
                    created_at=r["created_at"],
                )
                for r in rows
            ]

    async def save_warehouse_bid(self, bid: WarehouseBid) -> None:
        async with self._connect() as conn:
            await conn.execute(
                """
                INSERT INTO warehouse_bids (
                    job_id, warehouse_id, eligible, reason, cost,
                    eta_minutes, risk, capacity, payload_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    bid.job_id,
                    bid.warehouse_id,
                    int(bid.eligible),
                    bid.reason,
                    bid.cost,
                    bid.eta_minutes,
                    bid.risk,
                    bid.capacity,
                    bid.model_dump_json(),
                ),
            )
            await conn.commit()

    async def save_vehicle_bid(self, bid: VehicleBid) -> None:
        async with self._connect() as conn:
            await conn.execute(
                """
                INSERT INTO vehicle_bids (
                    job_id, vehicle_id, warehouse_id, eligible, reason, cost,
                    eta_minutes, risk, capacity, distance_km, payload_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    bid.job_id,
                    bid.vehicle_id,
                    bid.warehouse_id,
                    int(bid.eligible),
                    bid.reason,
                    bid.cost,
                    bid.eta_minutes,
                    bid.risk,
                    bid.capacity,
                    bid.distance_km,
                    bid.model_dump_json(),
                ),
            )
            await conn.commit()

    async def save_skeptic_review(self, review: SkepticReview) -> None:
        async with self._connect() as conn:
            await conn.execute(
                """
                INSERT INTO skeptic_reviews (
                    review_id, job_id, combination_id, warehouse_id, vehicle_id,
                    route_risk, risk_threshold, vetoed, reason_code, evidence_json,
                    explanation, source, reason, reviewed_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    review.review_id,
                    review.job_id,
                    review.combination_id,
                    review.warehouse_id,
                    review.vehicle_id,
                    review.route_risk,
                    review.risk_threshold,
                    int(review.vetoed),
                    review.reason_code,
                    json.dumps(review.evidence),
                    review.explanation,
                    review.source,
                    review.reason,
                    review.reviewed_at,
                ),
            )
            await conn.commit()

    async def save_auction_result(self, result: AuctionResult) -> None:
        async with self._connect() as conn:
            awarded_json = (
                result.awarded_combination.model_dump_json()
                if result.awarded_combination
                else None
            )
            await conn.execute(
                """
                INSERT OR REPLACE INTO auction_results (
                    job_id, status, awarded_combination_json, result_json, completed_at
                ) VALUES (?, ?, ?, ?, ?)
                """,
                (
                    result.job_id,
                    result.status.value,
                    awarded_json,
                    result.model_dump_json(),
                    result.completed_at,
                ),
            )
            await conn.commit()

    async def get_auction_result(self, job_id: str) -> AuctionResult | None:
        async with self._connect() as conn:
            cursor = await conn.execute(
                "SELECT result_json FROM auction_results WHERE job_id = ?", (job_id,)
            )
            row = await cursor.fetchone()
            if not row:
                return None
            return AuctionResult.model_validate_json(row["result_json"])

    async def apply_award(
        self, job: ReliefJob, warehouse_id: str, vehicle_id: str
    ) -> None:
        """Persist state mutations for an awarded relief dispatch."""
        async with self._connect() as conn:
            wh_cursor = await conn.execute(
                "SELECT inventory_json FROM warehouses WHERE id = ?", (warehouse_id,)
            )
            wh_row = await wh_cursor.fetchone()
            if wh_row:
                inventory = json.loads(wh_row["inventory_json"])
                current = int(inventory.get(job.supply_type.value, 0))
                inventory[job.supply_type.value] = max(0, current - job.quantity)
                await conn.execute(
                    "UPDATE warehouses SET inventory_json = ? WHERE id = ?",
                    (json.dumps(inventory), warehouse_id),
                )

            await conn.execute(
                "UPDATE vehicles SET status = 'dispatched' WHERE id = ?",
                (vehicle_id,),
            )

            sh_cursor = await conn.execute(
                "SELECT active_demand_json FROM shelters WHERE id = ?",
                (job.shelter_id,),
            )
            sh_row = await sh_cursor.fetchone()
            if sh_row:
                demand = json.loads(sh_row["active_demand_json"])
                current_demand = int(demand.get(job.supply_type.value, 0))
                demand[job.supply_type.value] = max(0, current_demand - job.quantity)
                await conn.execute(
                    "UPDATE shelters SET active_demand_json = ? WHERE id = ?",
                    (json.dumps(demand), job.shelter_id),
                )

            await conn.execute(
                "UPDATE relief_jobs SET status = ? WHERE id = ?",
                (JobStatus.AWARDED.value, job.id),
            )
            await conn.commit()

    async def get_max_event_sequence(self, job_id: str) -> int:
        async with self._connect() as conn:
            cursor = await conn.execute(
                "SELECT COALESCE(MAX(sequence), 0) AS max_seq FROM events WHERE job_id = ?",
                (job_id,),
            )
            row = await cursor.fetchone()
            return int(row["max_seq"]) if row else 0

    async def save_event(self, event: AuctionEvent) -> None:
        async with self._connect() as conn:
            await conn.execute(
                """
                INSERT INTO events (
                    event_id, job_id, sequence, event_type, agent, timestamp, payload_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    event.event_id,
                    event.job_id,
                    event.sequence,
                    event.event_type,
                    event.agent,
                    event.timestamp,
                    json.dumps(event.payload),
                ),
            )
            await conn.commit()

    async def list_events(self, job_id: str | None = None) -> list[AuctionEvent]:
        async with self._connect() as conn:
            if job_id:
                cursor = await conn.execute(
                    "SELECT * FROM events WHERE job_id = ? ORDER BY sequence ASC",
                    (job_id,),
                )
            else:
                cursor = await conn.execute(
                    "SELECT * FROM events ORDER BY timestamp ASC, sequence ASC"
                )
            rows = await cursor.fetchall()
            return [
                AuctionEvent(
                    event_id=r["event_id"],
                    job_id=r["job_id"],
                    sequence=r["sequence"],
                    event_type=r["event_type"],
                    agent=r["agent"],
                    timestamp=r["timestamp"],
                    payload=json.loads(r["payload_json"]),
                )
                for r in rows
            ]

    async def list_skeptic_reviews(self, job_id: str) -> list[SkepticReview]:
        async with self._connect() as conn:
            cursor = await conn.execute(
                "SELECT * FROM skeptic_reviews WHERE job_id = ? ORDER BY reviewed_at ASC",
                (job_id,),
            )
            rows = await cursor.fetchall()
            return [
                SkepticReview(
                    review_id=r["review_id"],
                    job_id=r["job_id"],
                    combination_id=r["combination_id"],
                    warehouse_id=r["warehouse_id"],
                    vehicle_id=r["vehicle_id"],
                    route_risk=r["route_risk"],
                    risk_threshold=r["risk_threshold"],
                    vetoed=bool(r["vetoed"]),
                    reason_code=r["reason_code"],
                    evidence=json.loads(r["evidence_json"]),
                    explanation=r["explanation"],
                    source=r["source"] if "source" in r.keys() else "fallback",
                    reason=r["reason"],
                    reviewed_at=r["reviewed_at"],
                )
                for r in rows
            ]

    async def add_hazard_zone(self, hazard: HazardZone) -> HazardZone:
        async with self._connect() as conn:
            await conn.execute(
                """
                INSERT INTO hazard_zones (id, name, lat, lon, radius_km, severity)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    hazard.id,
                    hazard.name,
                    hazard.lat,
                    hazard.lon,
                    hazard.radius_km,
                    hazard.severity,
                ),
            )
            await conn.commit()
        return hazard

    async def deplete_warehouse(
        self, warehouse_id: str, supply_type: SupplyType | None = None
    ) -> Warehouse | None:
        async with self._connect() as conn:
            cursor = await conn.execute(
                "SELECT * FROM warehouses WHERE id = ?", (warehouse_id,)
            )
            row = await cursor.fetchone()
            if not row:
                return None
            inventory = json.loads(row["inventory_json"])
            if supply_type is not None:
                inventory[supply_type.value] = 0
            else:
                for key in list(inventory.keys()):
                    inventory[key] = 0
            await conn.execute(
                "UPDATE warehouses SET inventory_json = ? WHERE id = ?",
                (json.dumps(inventory), warehouse_id),
            )
            await conn.commit()
            cursor = await conn.execute(
                "SELECT * FROM warehouses WHERE id = ?", (warehouse_id,)
            )
            updated = await cursor.fetchone()
            return self._row_to_warehouse(updated) if updated else None

    async def list_awarded_jobs(self) -> list[tuple[ReliefJob, AuctionResult]]:
        """Return all currently awarded, in-progress jobs paired with their AuctionResult."""
        async with self._connect() as conn:
            cursor = await conn.execute(
                """
                SELECT j.*, ar.result_json
                FROM relief_jobs j
                JOIN auction_results ar ON ar.job_id = j.id
                WHERE j.status = ?
                ORDER BY j.created_at ASC
                """,
                (JobStatus.AWARDED.value,),
            )
            rows = await cursor.fetchall()
            results: list[tuple[ReliefJob, AuctionResult]] = []
            for r in rows:
                job = ReliefJob(
                    id=r["id"],
                    shelter_id=r["shelter_id"],
                    supply_type=SupplyType(r["supply_type"]),
                    quantity=r["quantity"],
                    priority=PriorityLevel(r["priority"]),
                    risk_threshold=r["risk_threshold"],
                    route_hazard_multiplier=r["route_hazard_multiplier"],
                    status=JobStatus(r["status"]),
                    created_at=r["created_at"],
                )
                auction_result = AuctionResult.model_validate_json(r["result_json"])
                results.append((job, auction_result))
            return results

    async def release_award(
        self,
        job: ReliefJob,
        warehouse_id: str,
        vehicle_id: str,
        *,
        restore_stock: bool = True,
        release_vehicle: bool = True,
    ) -> None:
        """Revoke an awarded dispatch and release locked warehouse stock, vehicle, and demand."""
        async with self._connect() as conn:
            if restore_stock:
                wh_cursor = await conn.execute(
                    "SELECT inventory_json FROM warehouses WHERE id = ?",
                    (warehouse_id,),
                )
                wh_row = await wh_cursor.fetchone()
                if wh_row:
                    inventory = json.loads(wh_row["inventory_json"])
                    current = int(inventory.get(job.supply_type.value, 0))
                    inventory[job.supply_type.value] = current + job.quantity
                    await conn.execute(
                        "UPDATE warehouses SET inventory_json = ? WHERE id = ?",
                        (json.dumps(inventory), warehouse_id),
                    )

            if release_vehicle:
                await conn.execute(
                    "UPDATE vehicles SET status = 'available' WHERE id = ? AND status = 'dispatched'",
                    (vehicle_id,),
                )

            sh_cursor = await conn.execute(
                "SELECT active_demand_json FROM shelters WHERE id = ?",
                (job.shelter_id,),
            )
            sh_row = await sh_cursor.fetchone()
            if sh_row:
                demand = json.loads(sh_row["active_demand_json"])
                current_demand = int(demand.get(job.supply_type.value, 0))
                demand[job.supply_type.value] = current_demand + job.quantity
                await conn.execute(
                    "UPDATE shelters SET active_demand_json = ? WHERE id = ?",
                    (json.dumps(demand), job.shelter_id),
                )

            await conn.execute(
                "UPDATE relief_jobs SET status = ? WHERE id = ?",
                (JobStatus.REVOKED.value, job.id),
            )
            await conn.commit()

    async def set_vehicle_status(self, vehicle_id: str, status: str) -> None:
        async with self._connect() as conn:
            await conn.execute(
                "UPDATE vehicles SET status = ? WHERE id = ?",
                (status, vehicle_id),
            )
            await conn.commit()

    async def set_hazard_severity(self, hazard_id: str, severity: float) -> None:
        async with self._connect() as conn:
            await conn.execute(
                "UPDATE hazard_zones SET severity = ? WHERE id = ?",
                (severity, hazard_id),
            )
            await conn.commit()

    async def get_cached_api(self, cache_key: str) -> dict[str, Any] | None:
        async with self._connect() as conn:
            cursor = await conn.execute(
                "SELECT payload_json, expires_at FROM api_cache WHERE cache_key = ?",
                (cache_key,),
            )
            row = await cursor.fetchone()
            if not row:
                return None
            if float(row["expires_at"]) <= time.time():
                await conn.execute(
                    "DELETE FROM api_cache WHERE cache_key = ?", (cache_key,)
                )
                await conn.commit()
                return None
            return json.loads(row["payload_json"])

    async def set_cached_api(
        self,
        cache_key: str,
        provider: str,
        payload: dict[str, Any],
        ttl_seconds: int,
    ) -> None:
        now = time.time()
        expires_at = now + ttl_seconds
        created_at = datetime.now(timezone.utc).isoformat()
        async with self._connect() as conn:
            await conn.execute(
                """
                INSERT OR REPLACE INTO api_cache (
                    cache_key, provider, payload_json, expires_at, created_at
                ) VALUES (?, ?, ?, ?, ?)
                """,
                (cache_key, provider, json.dumps(payload), expires_at, created_at),
            )
            await conn.commit()

    async def save_weather_assessment(self, assessment: WeatherAssessment) -> None:
        async with self._connect() as conn:
            await conn.execute(
                """
                INSERT OR REPLACE INTO weather_assessments (
                    location_id, payload_json, assessed_at
                ) VALUES (?, ?, ?)
                """,
                (
                    assessment.location_id,
                    assessment.model_dump_json(),
                    assessment.assessed_at,
                ),
            )
            await conn.commit()

    async def get_weather_assessment(
        self, location_id: str
    ) -> WeatherAssessment | None:
        async with self._connect() as conn:
            cursor = await conn.execute(
                "SELECT payload_json FROM weather_assessments WHERE location_id = ?",
                (location_id,),
            )
            row = await cursor.fetchone()
            if not row:
                return None
            return WeatherAssessment.model_validate_json(row["payload_json"])

    async def save_route_leg(self, leg: RouteLeg) -> None:
        async with self._connect() as conn:
            await conn.execute(
                """
                INSERT INTO route_records (
                    job_id, warehouse_id, vehicle_id, shelter_id, leg_type,
                    distance_km, duration_minutes, geometry_json, from_cache, fallback, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    leg.job_id,
                    leg.warehouse_id,
                    leg.vehicle_id,
                    leg.shelter_id,
                    leg.leg_type,
                    leg.distance_km,
                    leg.duration_minutes,
                    json.dumps(leg.geometry),
                    int(leg.from_cache),
                    int(leg.fallback),
                    leg.created_at,
                ),
            )
            await conn.commit()

    async def list_route_legs(self, job_id: str) -> list[RouteLeg]:
        async with self._connect() as conn:
            cursor = await conn.execute(
                "SELECT * FROM route_records WHERE job_id = ? ORDER BY id ASC",
                (job_id,),
            )
            rows = await cursor.fetchall()
            return [
                RouteLeg(
                    job_id=r["job_id"],
                    warehouse_id=r["warehouse_id"],
                    vehicle_id=r["vehicle_id"],
                    shelter_id=r["shelter_id"],
                    leg_type=r["leg_type"],
                    distance_km=r["distance_km"],
                    duration_minutes=r["duration_minutes"],
                    geometry=json.loads(r["geometry_json"]),
                    from_cache=bool(r["from_cache"]),
                    fallback=bool(r["fallback"]),
                    created_at=r["created_at"],
                )
                for r in rows
            ]

    async def save_benchmark_result(self, result: BenchmarkResult) -> None:
        async with self._connect() as conn:
            await conn.execute(
                """
                INSERT INTO benchmark_runs (benchmark_id, seed, result_json, created_at)
                VALUES (?, ?, ?, ?)
                """,
                (
                    result.benchmark_id,
                    result.seed,
                    result.model_dump_json(),
                    result.created_at,
                ),
            )
            await conn.commit()

    async def get_latest_benchmark_result(self) -> BenchmarkResult | None:
        async with self._connect() as conn:
            cursor = await conn.execute(
                "SELECT result_json FROM benchmark_runs ORDER BY created_at DESC LIMIT 1"
            )
            row = await cursor.fetchone()
            if not row:
                return None
            return BenchmarkResult.model_validate_json(row["result_json"])

    async def save_driver_message(self, msg: DriverMessage) -> None:
        async with self._connect() as conn:
            await conn.execute(
                """
                INSERT INTO driver_messages (
                    message_id, vehicle_id, job_id, direction, channel,
                    text, status, lat, lng, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    msg.message_id,
                    msg.vehicle_id,
                    msg.job_id,
                    msg.direction,
                    msg.channel,
                    msg.text,
                    msg.status,
                    msg.lat,
                    msg.lng,
                    msg.created_at,
                ),
            )
            await conn.commit()

    async def list_driver_outbox(self, vehicle_id: str) -> list[DriverMessage]:
        async with self._connect() as conn:
            cursor = await conn.execute(
                """
                SELECT * FROM driver_messages
                WHERE vehicle_id = ? AND direction = 'outbound'
                ORDER BY created_at ASC
                """,
                (vehicle_id,),
            )
            rows = await cursor.fetchall()
            return [
                DriverMessage(
                    message_id=r["message_id"],
                    vehicle_id=r["vehicle_id"],
                    job_id=r["job_id"],
                    direction=r["direction"],
                    channel=r["channel"],
                    text=r["text"],
                    status=r["status"],
                    lat=r["lat"],
                    lng=r["lng"],
                    created_at=r["created_at"],
                )
                for r in rows
            ]

    async def get_pending_driver_dispatch(
        self, vehicle_id: str
    ) -> DriverMessage | None:
        async with self._connect() as conn:
            cursor = await conn.execute(
                """
                SELECT * FROM driver_messages
                WHERE vehicle_id = ? AND direction = 'outbound' AND status = 'pending'
                ORDER BY created_at DESC LIMIT 1
                """,
                (vehicle_id,),
            )
            r = await cursor.fetchone()
            if not r:
                return None
            return DriverMessage(
                message_id=r["message_id"],
                vehicle_id=r["vehicle_id"],
                job_id=r["job_id"],
                direction=r["direction"],
                channel=r["channel"],
                text=r["text"],
                status=r["status"],
                lat=r["lat"],
                lng=r["lng"],
                created_at=r["created_at"],
            )

    async def update_driver_message_status(
        self, message_id: str, status: str
    ) -> None:
        async with self._connect() as conn:
            await conn.execute(
                "UPDATE driver_messages SET status = ? WHERE message_id = ?",
                (status, message_id),
            )
            await conn.commit()

    async def exclude_vehicle_for_job(
        self, job_id: str, vehicle_id: str, reason: str
    ) -> None:
        async with self._connect() as conn:
            await conn.execute(
                """
                INSERT OR REPLACE INTO job_excluded_vehicles (job_id, vehicle_id, reason)
                VALUES (?, ?, ?)
                """,
                (job_id, vehicle_id, reason),
            )
            await conn.commit()

    async def list_excluded_vehicles_for_job(self, job_id: str) -> set[str]:
        async with self._connect() as conn:
            cursor = await conn.execute(
                "SELECT vehicle_id FROM job_excluded_vehicles WHERE job_id = ?",
                (job_id,),
            )
            rows = await cursor.fetchall()
            return {str(r["vehicle_id"]) for r in rows}

    async def get_summary(self) -> dict[str, Any]:
        warehouses = await self.list_warehouses()
        vehicles = await self.list_vehicles()
        shelters = await self.list_shelters()
        jobs = await self.list_jobs()
        return {
            "warehouses": len(warehouses),
            "vehicles_total": len(vehicles),
            "vehicles_available": sum(1 for v in vehicles if v.status == "available"),
            "shelters": len(shelters),
            "jobs": len(jobs),
        }
