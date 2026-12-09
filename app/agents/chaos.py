"""Google ADK ChaosAgent implementation for injecting disasters and detecting impacted jobs."""

from __future__ import annotations

from typing import Any, AsyncGenerator
from uuid import uuid4

from google.adk.agents import BaseAgent, InvocationContext
from google.adk.events import Event, EventActions
from google.genai import types
from pydantic import ConfigDict

from app.db import ReliefDatabase
from app.geo import compute_segment_hazard_exposure, compute_vehicle_route_risk
from app.models import (
    AuctionResult,
    HazardZone,
    ReliefJob,
    SupplyType,
)
from app.ws import EventEmitter


class ChaosAgent(BaseAgent):
    """ADK agent that injects road floods, vehicle breakdowns, or warehouse depletions."""

    model_config = ConfigDict(arbitrary_types_allowed=True)

    db: ReliefDatabase
    emitter: EventEmitter

    async def _run_async_impl(
        self, ctx: InvocationContext
    ) -> AsyncGenerator[Event, None]:
        req: dict[str, Any] = ctx.session.state["chaos_request"]
        chaos_type: str = req["chaos_type"]

        target_id: str
        details: dict[str, Any]
        affected_entries: list[dict[str, Any]] = []

        awarded_jobs = await self.db.list_awarded_jobs()

        if chaos_type == "road_flood":
            hazard_id = f"hz-chaos-{uuid4().hex[:8]}"
            hazard = HazardZone(
                id=hazard_id,
                name=req.get("name") or f"Dynamic Road Flood ({req['lat']:.4f}, {req['lng']:.4f})",
                lat=float(req["lat"]),
                lon=float(req["lng"]),
                radius_km=float(req["radius_km"]),
                severity=float(req["severity"]),
            )
            await self.db.add_hazard_zone(hazard)
            target_id = hazard.id
            details = hazard.model_dump(mode="json")

            all_hazards = await self.db.list_hazard_zones()
            for job, prev_result in awarded_jobs:
                if await self._is_job_affected_by_flood(job, prev_result, hazard, all_hazards):
                    affected_entries.append(
                        {
                            "job": job.model_dump(mode="json"),
                            "previous_result": prev_result.model_dump(mode="json"),
                        }
                    )

        elif chaos_type == "vehicle_breakdown":
            vehicle_id = req["vehicle_id"]
            vehicle = await self.db.get_vehicle(vehicle_id)
            if vehicle is None:
                raise LookupError(f"Unknown vehicle_id: {vehicle_id}")

            await self.db.set_vehicle_status(vehicle_id, "broken_down")
            target_id = vehicle_id
            details = {
                "vehicle_id": vehicle_id,
                "vehicle_name": vehicle.name,
                "previous_status": vehicle.status,
                "new_status": "broken_down",
            }
            for job, prev_result in awarded_jobs:
                combo = prev_result.awarded_combination
                if combo is not None and combo.vehicle_id == vehicle_id:
                    affected_entries.append(
                        {
                            "job": job.model_dump(mode="json"),
                            "previous_result": prev_result.model_dump(mode="json"),
                        }
                    )

        elif chaos_type == "warehouse_depleted":
            warehouse_id = req["warehouse_id"]
            supply_type_raw = req.get("supply_type")
            supply_type = SupplyType(supply_type_raw) if supply_type_raw else None
            warehouse = await self.db.get_warehouse(warehouse_id)
            if warehouse is None:
                raise LookupError(f"Unknown warehouse_id: {warehouse_id}")

            previous_inventory = dict(warehouse.inventory)
            updated_wh = await self.db.deplete_warehouse(
                warehouse_id, supply_type=supply_type
            )
            target_id = warehouse_id
            details = {
                "warehouse_id": warehouse_id,
                "warehouse_name": warehouse.name,
                "depleted_supply_type": supply_type.value if supply_type else "all",
                "previous_inventory": previous_inventory,
                "current_inventory": updated_wh.inventory if updated_wh else {},
            }
            for job, prev_result in awarded_jobs:
                combo = prev_result.awarded_combination
                if combo is not None and combo.warehouse_id == warehouse_id:
                    if supply_type is None or job.supply_type == supply_type:
                        affected_entries.append(
                            {
                                "job": job.model_dump(mode="json"),
                                "previous_result": prev_result.model_dump(mode="json"),
                            }
                        )
        else:
            raise ValueError(f"Unsupported chaos_type: {chaos_type}")

        # Emit CHAOS_INJECTED for each impacted job (or once on a synthetic chaos channel if none)
        if affected_entries:
            for entry in affected_entries:
                job_id = entry["job"]["id"]
                await self.emitter.emit(
                    job_id=job_id,
                    event_type="CHAOS_INJECTED",
                    agent=self.name,
                    payload={
                        "chaos_type": chaos_type,
                        "target_id": target_id,
                        "details": details,
                        "affected_job_id": job_id,
                    },
                )
        else:
            await self.emitter.emit(
                job_id=f"chaos-{uuid4().hex[:8]}",
                event_type="CHAOS_INJECTED",
                agent=self.name,
                payload={
                    "chaos_type": chaos_type,
                    "target_id": target_id,
                    "details": details,
                    "affected_job_id": None,
                },
            )

        chaos_outcome = {
            "chaos_type": chaos_type,
            "target_id": target_id,
            "details": details,
            "affected_entries": affected_entries,
        }
        ctx.session.state["chaos_outcome"] = chaos_outcome

        summary = (
            f"Injected {chaos_type} on {target_id}; "
            f"affected_jobs={len(affected_entries)}"
        )
        yield Event(
            author=self.name,
            invocation_id=ctx.invocation_id,
            content=types.Content(role="model", parts=[types.Part(text=summary)]),
            actions=EventActions(state_delta={"chaos_outcome": chaos_outcome}),
        )

    async def _is_job_affected_by_flood(
        self,
        job: ReliefJob,
        prev_result: AuctionResult,
        new_hazard: HazardZone,
        all_hazards: list[HazardZone],
    ) -> bool:
        combo = prev_result.awarded_combination
        if combo is None:
            return False

        wh = await self.db.get_warehouse(combo.warehouse_id)
        veh = await self.db.get_vehicle(combo.vehicle_id)
        sh = await self.db.get_shelter(job.shelter_id)
        if wh is None or veh is None or sh is None:
            return False

        deadhead_hit = compute_segment_hazard_exposure(
            veh.lat, veh.lon, wh.lat, wh.lon, [new_hazard]
        )
        delivery_hit = compute_segment_hazard_exposure(
            wh.lat, wh.lon, sh.lat, sh.lon, [new_hazard]
        )
        if deadhead_hit > 0.0 or delivery_hit > 0.0:
            return True

        updated_veh_risk = compute_vehicle_route_risk(
            veh_lat=veh.lat,
            veh_lon=veh.lon,
            wh_lat=wh.lat,
            wh_lon=wh.lon,
            sh_lat=sh.lat,
            sh_lon=sh.lon,
            shelter_vulnerability=sh.vulnerability_risk,
            terrain_rating=veh.terrain_rating,
            hazards=all_hazards,
            hazard_multiplier=job.route_hazard_multiplier,
        )
        updated_route_risk = min(1.0, 0.85 * updated_veh_risk + 0.15 * wh.local_risk)
        return updated_route_risk > job.risk_threshold
