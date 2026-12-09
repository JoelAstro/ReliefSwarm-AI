"""Google ADK VehicleAgent implementation."""

from __future__ import annotations

from typing import AsyncGenerator

from google.adk.agents import BaseAgent, InvocationContext
from google.adk.events import Event, EventActions
from google.genai import types
from pydantic import ConfigDict

from app.db import ReliefDatabase
from app.geo import compute_vehicle_route_risk, haversine_km
from app.models import HazardZone, ReliefJob, Shelter, VehicleBid, Warehouse, WarehouseBid
from app.ws import EventEmitter


class VehicleAgent(BaseAgent):
    """ADK agent representing a disaster relief vehicle operating around Hyderabad."""

    model_config = ConfigDict(arbitrary_types_allowed=True)

    vehicle_id: str
    db: ReliefDatabase
    emitter: EventEmitter

    async def _run_async_impl(
        self, ctx: InvocationContext
    ) -> AsyncGenerator[Event, None]:
        job = ReliefJob.model_validate(ctx.session.state["job"])
        shelter = Shelter.model_validate(ctx.session.state["shelter"])
        hazards = [
            HazardZone.model_validate(h) for h in ctx.session.state.get("hazards", [])
        ]
        warehouses_by_id = {
            w["id"]: Warehouse.model_validate(w)
            for w in ctx.session.state.get("warehouses", [])
        }
        eligible_wh_bids = [
            WarehouseBid.model_validate(b)
            for b in ctx.session.state.get("warehouse_bids", [])
            if b.get("eligible")
        ]
        weather_by_location = ctx.session.state.get("weather_by_location", {})
        routes_by_warehouse = ctx.session.state.get("routes_by_warehouse", {})

        vehicle = await self.db.get_vehicle(self.vehicle_id)
        excluded_for_job = await self.db.list_excluded_vehicles_for_job(job.id)
        produced_bids: list[VehicleBid] = []

        if vehicle is None:
            produced_bids.append(
                VehicleBid(
                    job_id=job.id,
                    vehicle_id=self.vehicle_id,
                    vehicle_name=self.vehicle_id,
                    vehicle_type="unknown",
                    eligible=False,
                    reason="Vehicle not found",
                )
            )
        elif vehicle.id in excluded_for_job:
            produced_bids.append(
                VehicleBid(
                    job_id=job.id,
                    vehicle_id=vehicle.id,
                    vehicle_name=vehicle.name,
                    vehicle_type=vehicle.vehicle_type,
                    eligible=False,
                    reason="Driver previously declined or timed out on this job",
                    capacity=vehicle.capacity,
                )
            )
        elif vehicle.status != "available":
            produced_bids.append(
                VehicleBid(
                    job_id=job.id,
                    vehicle_id=vehicle.id,
                    vehicle_name=vehicle.name,
                    vehicle_type=vehicle.vehicle_type,
                    eligible=False,
                    reason=f"Vehicle status is '{vehicle.status}'",
                    capacity=vehicle.capacity,
                )
            )
        elif vehicle.capacity < job.quantity:
            produced_bids.append(
                VehicleBid(
                    job_id=job.id,
                    vehicle_id=vehicle.id,
                    vehicle_name=vehicle.name,
                    vehicle_type=vehicle.vehicle_type,
                    eligible=False,
                    reason=(
                        f"Insufficient vehicle capacity: "
                        f"capacity={vehicle.capacity}, requested={job.quantity}"
                    ),
                    capacity=vehicle.capacity,
                )
            )
        elif not eligible_wh_bids:
            produced_bids.append(
                VehicleBid(
                    job_id=job.id,
                    vehicle_id=vehicle.id,
                    vehicle_name=vehicle.name,
                    vehicle_type=vehicle.vehicle_type,
                    eligible=False,
                    reason="No eligible warehouse bids to pair with",
                    capacity=vehicle.capacity,
                )
            )
        else:
            for wh_bid in eligible_wh_bids:
                wh = warehouses_by_id.get(wh_bid.warehouse_id)
                if wh is None:
                    continue
                d_to_wh = haversine_km(vehicle.lat, vehicle.lon, wh.lat, wh.lon)
                wh_route = routes_by_warehouse.get(wh.id)
                if wh_route:
                    d_to_sh = float(wh_route["distance_km"])
                    delivery_geometry = wh_route.get("geometry") or [
                        [wh.lat, wh.lon],
                        [shelter.lat, shelter.lon],
                    ]
                    route_fallback = bool(wh_route.get("fallback", False))
                    base_sh_eta = float(wh_route["duration_minutes"])
                    # Scale road duration by vehicle speed relative to OSRM baseline (42 km/h)
                    d_sh_eta = base_sh_eta * (42.0 / max(vehicle.speed_kmh, 1.0))
                else:
                    d_to_sh = haversine_km(wh.lat, wh.lon, shelter.lat, shelter.lon)
                    delivery_geometry = [[wh.lat, wh.lon], [shelter.lat, shelter.lon]]
                    route_fallback = True
                    d_sh_eta = (d_to_sh / max(vehicle.speed_kmh, 1.0)) * 60.0

                d_wh_eta = (d_to_wh / max(vehicle.speed_kmh, 1.0)) * 60.0
                total_km = round(d_to_wh + d_to_sh, 2)
                eta = round(d_wh_eta + d_sh_eta, 2)
                cost = round(total_km * vehicle.cost_per_km, 2)

                sh_weather = weather_by_location.get(shelter.id, {})
                corridor_weather = weather_by_location.get(
                    f"corridor:{wh.id}->{shelter.id}", {}
                )
                weather_score = max(
                    float(sh_weather.get("weather_hazard_score", 0.0)),
                    float(corridor_weather.get("weather_hazard_score", 0.0)),
                )

                risk = compute_vehicle_route_risk(
                    veh_lat=vehicle.lat,
                    veh_lon=vehicle.lon,
                    wh_lat=wh.lat,
                    wh_lon=wh.lon,
                    sh_lat=shelter.lat,
                    sh_lon=shelter.lon,
                    shelter_vulnerability=shelter.vulnerability_risk,
                    terrain_rating=vehicle.terrain_rating,
                    hazards=hazards,
                    hazard_multiplier=job.route_hazard_multiplier,
                    weather_score=weather_score,
                    delivery_geometry=delivery_geometry,
                )
                full_geometry = [[vehicle.lat, vehicle.lon]] + [
                    list(pt) for pt in delivery_geometry
                ]
                produced_bids.append(
                    VehicleBid(
                        job_id=job.id,
                        vehicle_id=vehicle.id,
                        vehicle_name=vehicle.name,
                        vehicle_type=vehicle.vehicle_type,
                        warehouse_id=wh.id,
                        eligible=True,
                        cost=cost,
                        eta_minutes=eta,
                        risk=risk,
                        capacity=vehicle.capacity,
                        distance_km=total_km,
                        weather_hazard_score=round(weather_score, 4),
                        route_geometry=full_geometry,
                        route_fallback=route_fallback,
                    )
                )

        for bid in produced_bids:
            await self.db.save_vehicle_bid(bid)
            event_type = (
                "VEHICLE_BID_SUBMITTED" if bid.eligible else "VEHICLE_BID_DECLINED"
            )
            await self.emitter.emit(
                job_id=job.id,
                event_type=event_type,
                agent=self.name,
                payload=bid.model_dump(mode="json"),
            )

        all_bids = list(ctx.session.state.get("vehicle_bids", []))
        all_bids.extend(b.model_dump(mode="json") for b in produced_bids)
        ctx.session.state["vehicle_bids"] = all_bids

        summary = (
            f"Vehicle {self.vehicle_id} produced {len(produced_bids)} bid(s) "
            f"(eligible={sum(1 for b in produced_bids if b.eligible)})"
        )
        yield Event(
            author=self.name,
            invocation_id=ctx.invocation_id,
            content=types.Content(role="model", parts=[types.Part(text=summary)]),
            actions=EventActions(state_delta={"vehicle_bids": all_bids}),
        )
