"""Swarm vs. naive_nearest benchmark runner on isolated SQLite databases."""

from __future__ import annotations

from pathlib import Path
import random
import tempfile
import time
from typing import Any, Callable
from uuid import uuid4

from app.agents.coordinator import AuctionOrchestrator
from app.db import ReliefDatabase
from app.geo import compute_vehicle_route_risk, haversine_km
from app.models import (
    AuctionResult,
    BenchmarkMetrics,
    BenchmarkRequest,
    BenchmarkResult,
    CombinedBid,
    HazardZone,
    JobStatus,
    PriorityLevel,
    ReliefJob,
    ReliefJobCreate,
    SupplyType,
)
from app.seed import get_seed_shelters
from app.ws import EventEmitter, WebSocketManager


async def naive_nearest_dispatch(
    db: ReliefDatabase, request: ReliefJobCreate, risk_threshold: float = 0.65
) -> AuctionResult:
    """Baseline dispatcher: nearest warehouse with stock + nearest free vehicle, no auction/Skeptic."""
    shelter = await db.get_shelter(request.shelter_id)
    if shelter is None:
        raise LookupError(f"Unknown shelter_id: {request.shelter_id}")

    job_id = request.job_id or f"naive-{uuid4().hex[:10]}"
    threshold = (
        request.risk_threshold if request.risk_threshold is not None else risk_threshold
    )
    job = ReliefJob(
        id=job_id,
        shelter_id=request.shelter_id,
        supply_type=request.supply_type,
        quantity=request.quantity,
        priority=request.priority,
        risk_threshold=threshold,
        route_hazard_multiplier=request.route_hazard_multiplier,
    )
    if await db.get_job(job_id) is None:
        await db.create_job(job)

    warehouses = [
        w
        for w in await db.list_warehouses()
        if w.active and int(w.inventory.get(job.supply_type.value, 0)) >= job.quantity
    ]
    vehicles = [
        v
        for v in await db.list_vehicles()
        if v.status == "available" and v.capacity >= job.quantity
    ]

    if not warehouses or not vehicles:
        await db.update_job_status(job.id, JobStatus.FAILED)
        res = AuctionResult(
            job_id=job.id,
            status=JobStatus.FAILED,
            awarded_combination=None,
            summary="Naive dispatcher found no warehouse/vehicle with capacity.",
        )
        await db.save_auction_result(res)
        return res

    # Nearest warehouse to shelter
    best_wh = min(
        warehouses,
        key=lambda w: haversine_km(w.lat, w.lon, shelter.lat, shelter.lon),
    )
    # Nearest available vehicle to that warehouse
    best_veh = min(
        vehicles,
        key=lambda v: haversine_km(v.lat, v.lon, best_wh.lat, best_wh.lon),
    )

    d_to_wh = haversine_km(best_veh.lat, best_veh.lon, best_wh.lat, best_wh.lon)
    d_to_sh = haversine_km(best_wh.lat, best_wh.lon, shelter.lat, shelter.lon)
    total_km = round(d_to_wh + d_to_sh, 2)
    loading_eta = round(best_wh.loading_eta_minutes + (job.quantity / 500.0) * 2.0, 2)
    travel_eta = round((total_km / max(best_veh.speed_kmh, 1.0)) * 60.0, 2)
    total_eta = round(loading_eta + travel_eta, 2)
    total_cost = round(
        best_wh.handling_cost_per_unit * job.quantity
        + total_km * best_veh.cost_per_km,
        2,
    )

    hazards = await db.list_hazard_zones()
    veh_risk = compute_vehicle_route_risk(
        veh_lat=best_veh.lat,
        veh_lon=best_veh.lon,
        wh_lat=best_wh.lat,
        wh_lon=best_wh.lon,
        sh_lat=shelter.lat,
        sh_lon=shelter.lon,
        shelter_vulnerability=shelter.vulnerability_risk,
        terrain_rating=best_veh.terrain_rating,
        hazards=hazards,
        hazard_multiplier=job.route_hazard_multiplier,
    )
    route_risk = round(min(1.0, 0.85 * veh_risk + 0.15 * best_wh.local_risk), 4)

    combo = CombinedBid(
        combination_id=f"{best_wh.id}__{best_veh.id}",
        job_id=job.id,
        warehouse_id=best_wh.id,
        warehouse_name=best_wh.name,
        vehicle_id=best_veh.id,
        vehicle_name=best_veh.name,
        vehicle_type=best_veh.vehicle_type,
        total_cost=total_cost,
        total_eta_minutes=total_eta,
        route_risk=route_risk,
        effective_capacity=min(
            int(best_wh.inventory.get(job.supply_type.value, 0)),
            best_veh.capacity,
        ),
        score=total_km,
        distance_km=total_km,
        route_geometry=[
            [best_veh.lat, best_veh.lon],
            [best_wh.lat, best_wh.lon],
            [shelter.lat, shelter.lon],
        ],
        route_fallback=True,
    )
    await db.apply_award(job, best_wh.id, best_veh.id)
    res = AuctionResult(
        job_id=job.id,
        status=JobStatus.AWARDED,
        awarded_combination=combo,
        summary=f"Naive nearest dispatched {best_wh.id} + {best_veh.id}.",
    )
    await db.save_auction_result(res)
    return res


def _generate_workload(
    num_jobs: int, chaos_probability: float, seed: int
) -> list[dict[str, Any]]:
    rng = random.Random(seed)
    shelters = get_seed_shelters()
    supply_types = [SupplyType.FOOD_WATER, SupplyType.MEDICAL, SupplyType.SHELTER_KITS]
    priorities = [PriorityLevel.HIGH, PriorityLevel.CRITICAL, PriorityLevel.MEDIUM]
    chaos_kinds = ["road_flood", "vehicle_breakdown", "warehouse_depleted"]

    workload: list[dict[str, Any]] = []
    for idx in range(num_jobs):
        shelter = shelters[idx % len(shelters)] if idx < len(shelters) else rng.choice(shelters)
        supply = supply_types[idx % len(supply_types)]
        qty = rng.choice([200, 250, 300, 350, 400])
        priority = rng.choice(priorities)
        trigger_chaos = rng.random() < chaos_probability
        chaos_kind = rng.choice(chaos_kinds) if trigger_chaos else None
        workload.append(
            {
                "index": idx,
                "job_id": f"bench-job-{seed}-{idx}",
                "shelter_id": shelter.id,
                "supply_type": supply,
                "quantity": qty,
                "priority": priority,
                "chaos_kind": chaos_kind,
            }
        )
    return workload


def _compute_metrics(
    strategy: str,
    results: list[AuctionResult],
    dispatch_times_ms: list[float],
    replan_times_ms: list[float],
    chaos_count: int,
    risk_threshold: float,
) -> BenchmarkMetrics:
    total = len(results)
    awarded = [r for r in results if r.status == JobStatus.AWARDED and r.awarded_combination]
    failed = total - len(awarded)

    safe_count = sum(
        1 for r in awarded if r.awarded_combination.route_risk <= risk_threshold
    )
    safe_pct = round((safe_count / len(awarded)) * 100.0, 2) if awarded else 0.0
    fail_rate = round((failed / total) * 100.0, 2) if total else 0.0
    avg_eta = (
        round(
            sum(r.awarded_combination.total_eta_minutes for r in awarded) / len(awarded),
            2,
        )
        if awarded
        else 0.0
    )
    avg_dispatch = (
        round(sum(dispatch_times_ms) / len(dispatch_times_ms), 2)
        if dispatch_times_ms
        else 0.0
    )
    avg_replan = (
        round(sum(replan_times_ms) / len(replan_times_ms), 2)
        if replan_times_ms
        else 0.0
    )

    return BenchmarkMetrics(
        strategy=strategy,  # type: ignore[arg-type]
        total_jobs=total,
        awarded_jobs=len(awarded),
        failed_jobs=failed,
        chaos_events_triggered=chaos_count,
        average_dispatch_time_ms=avg_dispatch,
        average_replan_time_ms=avg_replan,
        safe_route_percentage=safe_pct,
        failure_rate=fail_rate,
        average_delivery_eta_minutes=avg_eta,
    )


async def run_benchmark(
    main_db: ReliefDatabase,
    request: BenchmarkRequest,
    *,
    weather_client_factory: Callable[[], Any] | None = None,
    route_client_factory: Callable[[], Any] | None = None,
    risk_threshold: float = 0.65,
) -> BenchmarkResult:
    """Run identical generated jobs & chaos events on isolated Swarm and Naive SQLite DBs."""
    workload = _generate_workload(
        request.num_jobs, request.chaos_probability, request.seed
    )

    with tempfile.TemporaryDirectory() as tmpdir:
        tmp_path = Path(tmpdir)
        swarm_db = ReliefDatabase(tmp_path / "swarm_bench.db")
        naive_db = ReliefDatabase(tmp_path / "naive_bench.db")
        await swarm_db.init_db(seed=True)
        await naive_db.init_db(seed=True)

        swarm_orch = AuctionOrchestrator(
            db=swarm_db,
            emitter=EventEmitter(swarm_db, WebSocketManager()),
            default_risk_threshold=risk_threshold,
        )
        if weather_client_factory is not None:
            swarm_orch.weather_agent.http_client_factory = weather_client_factory
        if route_client_factory is not None:
            swarm_orch.route_agent.http_client_factory = route_client_factory

        # --- 1. Swarm Execution ---
        swarm_results: list[AuctionResult] = []
        swarm_dispatch_ms: list[float] = []
        swarm_replan_ms: list[float] = []
        swarm_chaos_count = 0

        for item in workload:
            job_req = ReliefJobCreate(
                job_id=f"swarm-{item['job_id']}",
                shelter_id=item["shelter_id"],
                supply_type=item["supply_type"],
                quantity=item["quantity"],
                priority=item["priority"],
                risk_threshold=risk_threshold,
            )
            t0 = time.perf_counter()
            res = await swarm_orch.run_auction(job_req)
            swarm_dispatch_ms.append((time.perf_counter() - t0) * 1000.0)

            if item["chaos_kind"] and res.awarded_combination is not None:
                swarm_chaos_count += 1
                combo = res.awarded_combination
                chaos_payload = await _build_chaos_payload(
                    swarm_db, item["chaos_kind"], item["shelter_id"], combo
                )
                chaos_out = await swarm_orch.inject_chaos(chaos_payload)
                if chaos_out.reauctions:
                    res = chaos_out.reauctions[-1]
                    if res.replan_time_ms is not None:
                        swarm_replan_ms.append(res.replan_time_ms)

            swarm_results.append(res)

        # --- 2. Naive Nearest Execution ---
        naive_results: list[AuctionResult] = []
        naive_dispatch_ms: list[float] = []
        naive_replan_ms: list[float] = []
        naive_chaos_count = 0

        for item in workload:
            job_req = ReliefJobCreate(
                job_id=f"naive-{item['job_id']}",
                shelter_id=item["shelter_id"],
                supply_type=item["supply_type"],
                quantity=item["quantity"],
                priority=item["priority"],
                risk_threshold=risk_threshold,
            )
            t0 = time.perf_counter()
            res = await naive_nearest_dispatch(naive_db, job_req, risk_threshold)
            naive_dispatch_ms.append((time.perf_counter() - t0) * 1000.0)

            if item["chaos_kind"] and res.awarded_combination is not None:
                naive_chaos_count += 1
                combo = res.awarded_combination
                r0 = time.perf_counter()
                job_obj = await naive_db.get_job(res.job_id)
                if job_obj is not None:
                    kind = item["chaos_kind"]
                    if kind == "road_flood":
                        wh = await naive_db.get_warehouse(combo.warehouse_id)
                        sh = await naive_db.get_shelter(item["shelter_id"])
                        if wh and sh:
                            await naive_db.add_hazard_zone(
                                HazardZone(
                                    id=f"hz-naive-{item['index']}",
                                    name="Benchmark Road Flood",
                                    lat=(wh.lat + sh.lat) / 2.0,
                                    lon=(wh.lon + sh.lon) / 2.0,
                                    radius_km=5.0,
                                    severity=0.95,
                                )
                            )
                        await naive_db.release_award(
                            job_obj, combo.warehouse_id, combo.vehicle_id
                        )
                    elif kind == "vehicle_breakdown":
                        await naive_db.set_vehicle_status(
                            combo.vehicle_id, "broken_down"
                        )
                        await naive_db.release_award(
                            job_obj,
                            combo.warehouse_id,
                            combo.vehicle_id,
                            restore_stock=True,
                            release_vehicle=False,
                        )
                    elif kind == "warehouse_depleted":
                        await naive_db.deplete_warehouse(
                            combo.warehouse_id, job_obj.supply_type
                        )
                        await naive_db.release_award(
                            job_obj,
                            combo.warehouse_id,
                            combo.vehicle_id,
                            restore_stock=False,
                            release_vehicle=True,
                        )
                    res = await naive_nearest_dispatch(
                        naive_db, job_req, risk_threshold
                    )
                naive_replan_ms.append((time.perf_counter() - r0) * 1000.0)

            naive_results.append(res)

    swarm_metrics = _compute_metrics(
        "swarm",
        swarm_results,
        swarm_dispatch_ms,
        swarm_replan_ms,
        swarm_chaos_count,
        risk_threshold,
    )
    naive_metrics = _compute_metrics(
        "naive_nearest",
        naive_results,
        naive_dispatch_ms,
        naive_replan_ms,
        naive_chaos_count,
        risk_threshold,
    )

    benchmark_result = BenchmarkResult(
        num_jobs=request.num_jobs,
        chaos_probability=request.chaos_probability,
        seed=request.seed,
        swarm=swarm_metrics,
        naive=naive_metrics,
    )
    await main_db.save_benchmark_result(benchmark_result)
    return benchmark_result


async def _build_chaos_payload(
    db: ReliefDatabase,
    chaos_kind: str,
    shelter_id: str,
    combo: CombinedBid,
) -> dict[str, Any]:
    if chaos_kind == "road_flood":
        wh = await db.get_warehouse(combo.warehouse_id)
        sh = await db.get_shelter(shelter_id)
        lat = ((wh.lat + sh.lat) / 2.0) if (wh and sh) else 17.39
        lng = ((wh.lon + sh.lon) / 2.0) if (wh and sh) else 78.49
        return {
            "chaos_type": "road_flood",
            "lat": lat,
            "lng": lng,
            "radius_km": 5.0,
            "severity": 0.95,
            "name": "Benchmark Road Flood",
        }
    if chaos_kind == "vehicle_breakdown":
        return {
            "chaos_type": "vehicle_breakdown",
            "vehicle_id": combo.vehicle_id,
        }
    return {
        "chaos_type": "warehouse_depleted",
        "warehouse_id": combo.warehouse_id,
        "supply_type": None,
    }
