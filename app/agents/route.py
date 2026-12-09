"""Google ADK RouteAgent using OSRM routing API with 24h SQLite cache and Haversine fallback."""

from __future__ import annotations

from typing import Any, AsyncGenerator, Callable

from google.adk.agents import BaseAgent, InvocationContext
from google.adk.events import Event, EventActions
from google.genai import types
import httpx
from pydantic import ConfigDict

from app.config import settings
from app.db import ReliefDatabase
from app.geo import haversine_km
from app.models import ReliefJob, RouteLeg, Shelter, Warehouse, WarehouseBid
from app.ws import EventEmitter


OSRM_BASE_URL = "https://router.project-osrm.org/route/v1/driving"


class RouteAgent(BaseAgent):
    """ADK agent computing road distances, durations, and polyline geometries via OSRM."""

    model_config = ConfigDict(arbitrary_types_allowed=True)

    db: ReliefDatabase
    emitter: EventEmitter
    cache_ttl_seconds: int = settings.route_cache_ttl_seconds
    http_timeout_seconds: float = settings.external_http_timeout_seconds
    fallback_speed_kmh: float = 42.0
    http_client_factory: Callable[[], httpx.AsyncClient] | None = None

    async def get_route(
        self,
        *,
        job_id: str,
        warehouse_id: str,
        shelter_id: str,
        from_lat: float,
        from_lon: float,
        to_lat: float,
        to_lon: float,
        vehicle_id: str | None = None,
        leg_type: str = "pickup_to_shelter",
        persist_leg: bool = True,
    ) -> RouteLeg:
        """Fetch OSRM road route (cached 24h in SQLite) or fall back to Haversine."""
        cache_key = (
            f"osrm:{round(from_lat, 4)},{round(from_lon, 4)}"
            f"->{round(to_lat, 4)},{round(to_lon, 4)}"
        )
        cached = await self.db.get_cached_api(cache_key)

        from_cache = False
        fallback = False

        if cached is not None:
            distance_km = float(cached["distance_km"])
            duration_minutes = float(cached["duration_minutes"])
            geometry = cached["geometry"]
            from_cache = True
        else:
            fetched = await self._fetch_osrm(from_lat, from_lon, to_lat, to_lon)
            if fetched is not None:
                distance_km, duration_minutes, geometry = fetched
                await self.db.set_cached_api(
                    cache_key=cache_key,
                    provider="osrm",
                    payload={
                        "distance_km": distance_km,
                        "duration_minutes": duration_minutes,
                        "geometry": geometry,
                    },
                    ttl_seconds=self.cache_ttl_seconds,
                )
            else:
                distance_km = round(
                    haversine_km(from_lat, from_lon, to_lat, to_lon), 2
                )
                duration_minutes = round(
                    (distance_km / max(self.fallback_speed_kmh, 1.0)) * 60.0, 2
                )
                geometry = [[from_lat, from_lon], [to_lat, to_lon]]
                fallback = True

        leg = RouteLeg(
            job_id=job_id,
            warehouse_id=warehouse_id,
            vehicle_id=vehicle_id,
            shelter_id=shelter_id,
            leg_type=leg_type,
            distance_km=round(distance_km, 2),
            duration_minutes=round(duration_minutes, 2),
            geometry=geometry,
            from_cache=from_cache,
            fallback=fallback,
        )
        if persist_leg:
            await self.db.save_route_leg(leg)
        return leg

    async def _fetch_osrm(
        self, from_lat: float, from_lon: float, to_lat: float, to_lon: float
    ) -> tuple[float, float, list[list[float]]] | None:
        url = (
            f"{OSRM_BASE_URL}/{from_lon},{from_lat};{to_lon},{to_lat}"
        )
        params = {"overview": "full", "geometries": "geojson"}
        try:
            client = (
                self.http_client_factory()
                if self.http_client_factory is not None
                else httpx.AsyncClient(timeout=self.http_timeout_seconds)
            )
            async with client:
                resp = await client.get(url, params=params)
                resp.raise_for_status()
                data: dict[str, Any] = resp.json()
            routes = data.get("routes") or []
            if data.get("code") != "Ok" or not routes:
                return None
            route = routes[0]
            distance_km = round(float(route["distance"]) / 1000.0, 2)
            duration_minutes = round(float(route["duration"]) / 60.0, 2)
            raw_coords = (route.get("geometry") or {}).get("coordinates") or []
            # Convert GeoJSON [lon, lat] -> Leaflet-friendly [lat, lon]
            geometry = [[float(c[1]), float(c[0])] for c in raw_coords]
            if len(geometry) < 2:
                geometry = [[from_lat, from_lon], [to_lat, to_lon]]
            return distance_km, duration_minutes, geometry
        except Exception:
            return None

    async def _run_async_impl(
        self, ctx: InvocationContext
    ) -> AsyncGenerator[Event, None]:
        job = ReliefJob.model_validate(ctx.session.state["job"])
        shelter = Shelter.model_validate(ctx.session.state["shelter"])
        warehouses_by_id = {
            w["id"]: Warehouse.model_validate(w)
            for w in ctx.session.state.get("warehouses", [])
        }
        eligible_wh_bids = [
            WarehouseBid.model_validate(b)
            for b in ctx.session.state.get("warehouse_bids", [])
            if b.get("eligible")
        ]

        routes_by_warehouse: dict[str, dict[str, Any]] = {}
        for wh_bid in eligible_wh_bids:
            wh = warehouses_by_id.get(wh_bid.warehouse_id)
            if wh is None:
                continue
            leg = await self.get_route(
                job_id=job.id,
                warehouse_id=wh.id,
                shelter_id=shelter.id,
                from_lat=wh.lat,
                from_lon=wh.lon,
                to_lat=shelter.lat,
                to_lon=shelter.lon,
                leg_type="pickup_to_shelter",
                persist_leg=True,
            )
            routes_by_warehouse[wh.id] = leg.model_dump(mode="json")

        ctx.session.state["routes_by_warehouse"] = routes_by_warehouse
        fallback_count = sum(
            1 for r in routes_by_warehouse.values() if r.get("fallback")
        )
        summary = (
            f"Computed {len(routes_by_warehouse)} pickup-to-shelter route(s) "
            f"(fallback={fallback_count})"
        )
        yield Event(
            author=self.name,
            invocation_id=ctx.invocation_id,
            content=types.Content(role="model", parts=[types.Part(text=summary)]),
            actions=EventActions(
                state_delta={"routes_by_warehouse": routes_by_warehouse}
            ),
        )
