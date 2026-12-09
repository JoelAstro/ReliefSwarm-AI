"""Google ADK WeatherAgent using Open-Meteo API with SQLite TTL caching and offline fallback."""

from __future__ import annotations

from typing import Any, AsyncGenerator, Callable

from google.adk.agents import BaseAgent, InvocationContext
from google.adk.events import Event, EventActions
from google.genai import types
import httpx
from pydantic import ConfigDict

from app.config import settings
from app.db import ReliefDatabase
from app.models import ReliefJob, Shelter, Warehouse, WarehouseBid, WeatherAssessment
from app.ws import EventEmitter


OPEN_METEO_URL = "https://api.open-meteo.com/v1/forecast"


def compute_weather_hazard_score(
    rainfall_mm: float, wind_speed_kmh: float, temperature_c: float
) -> float:
    """Convert rainfall (mm), wind speed (km/h), and temperature (C) into a [0, 1] hazard score."""
    rain_risk = min(1.0, max(0.0, rainfall_mm) / 35.0)
    wind_risk = min(1.0, max(0.0, wind_speed_kmh - 15.0) / 65.0)
    if temperature_c >= 38.0:
        temp_risk = min(1.0, (temperature_c - 38.0) / 10.0)
    elif temperature_c <= 5.0:
        temp_risk = min(1.0, (5.0 - temperature_c) / 10.0)
    else:
        temp_risk = 0.0
    score = 0.60 * rain_risk + 0.28 * wind_risk + 0.12 * temp_risk
    return round(max(0.0, min(1.0, score)), 4)


class WeatherAgent(BaseAgent):
    """ADK agent assessing weather hazard along shelters and relief corridors."""

    model_config = ConfigDict(arbitrary_types_allowed=True)

    db: ReliefDatabase
    emitter: EventEmitter
    cache_ttl_seconds: int = settings.weather_cache_ttl_seconds
    http_timeout_seconds: float = settings.external_http_timeout_seconds
    http_client_factory: Callable[[], httpx.AsyncClient] | None = None

    async def assess_location(
        self,
        *,
        location_id: str,
        lat: float,
        lon: float,
        job_id: str | None = None,
        emit_event: bool = True,
    ) -> WeatherAssessment:
        """Fetch weather from SQLite cache or Open-Meteo API, falling back offline if needed."""
        cache_key = f"weather:{round(lat, 3)}:{round(lon, 3)}"
        cached = await self.db.get_cached_api(cache_key)

        from_cache = False
        fallback = False

        if cached is not None:
            rainfall_mm = float(cached["rainfall_mm"])
            wind_speed_kmh = float(cached["wind_speed_kmh"])
            temperature_c = float(cached["temperature_c"])
            from_cache = True
        else:
            fetched = await self._fetch_open_meteo(lat, lon)
            if fetched is not None:
                rainfall_mm, wind_speed_kmh, temperature_c = fetched
                await self.db.set_cached_api(
                    cache_key=cache_key,
                    provider="open-meteo",
                    payload={
                        "rainfall_mm": rainfall_mm,
                        "wind_speed_kmh": wind_speed_kmh,
                        "temperature_c": temperature_c,
                    },
                    ttl_seconds=self.cache_ttl_seconds,
                )
            else:
                # Deterministic mild Hyderabad offline fallback
                rainfall_mm = 2.0
                wind_speed_kmh = 14.0
                temperature_c = 29.0
                fallback = True

        score = compute_weather_hazard_score(
            rainfall_mm=rainfall_mm,
            wind_speed_kmh=wind_speed_kmh,
            temperature_c=temperature_c,
        )
        assessment = WeatherAssessment(
            location_id=location_id,
            lat=lat,
            lon=lon,
            rainfall_mm=round(rainfall_mm, 2),
            wind_speed_kmh=round(wind_speed_kmh, 2),
            temperature_c=round(temperature_c, 2),
            weather_hazard_score=score,
            from_cache=from_cache,
            fallback=fallback,
        )
        await self.db.save_weather_assessment(assessment)

        if emit_event and job_id:
            await self.emitter.emit(
                job_id=job_id,
                event_type="WEATHER_ASSESSED",
                agent=self.name,
                payload=assessment.model_dump(mode="json"),
            )
        return assessment

    async def _fetch_open_meteo(
        self, lat: float, lon: float
    ) -> tuple[float, float, float] | None:
        params = {
            "latitude": lat,
            "longitude": lon,
            "current": "temperature_2m,rain,precipitation,wind_speed_10m",
            "forecast_days": 1,
        }
        try:
            client = (
                self.http_client_factory()
                if self.http_client_factory is not None
                else httpx.AsyncClient(timeout=self.http_timeout_seconds)
            )
            async with client:
                resp = await client.get(OPEN_METEO_URL, params=params)
                resp.raise_for_status()
                data: dict[str, Any] = resp.json()
            current = data.get("current") or {}
            if not current and "hourly" in data:
                hourly = data["hourly"]
                rainfall = float((hourly.get("precipitation") or [0.0])[0])
                wind = float((hourly.get("wind_speed_10m") or [10.0])[0])
                temp = float((hourly.get("temperature_2m") or [28.0])[0])
                return rainfall, wind, temp
            rainfall = float(
                current.get("precipitation", current.get("rain", 0.0)) or 0.0
            )
            wind = float(current.get("wind_speed_10m", 10.0) or 0.0)
            temp = float(current.get("temperature_2m", 28.0) or 28.0)
            return rainfall, wind, temp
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

        weather_by_location: dict[str, dict[str, Any]] = {}

        sh_assessment = await self.assess_location(
            location_id=shelter.id,
            lat=shelter.lat,
            lon=shelter.lon,
            job_id=job.id,
            emit_event=True,
        )
        weather_by_location[shelter.id] = sh_assessment.model_dump(mode="json")

        for wh_bid in eligible_wh_bids:
            wh = warehouses_by_id.get(wh_bid.warehouse_id)
            if wh is None:
                continue
            mid_lat = (wh.lat + shelter.lat) / 2.0
            mid_lon = (wh.lon + shelter.lon) / 2.0
            corridor_id = f"corridor:{wh.id}->{shelter.id}"
            corridor_assessment = await self.assess_location(
                location_id=corridor_id,
                lat=mid_lat,
                lon=mid_lon,
                job_id=job.id,
                emit_event=True,
            )
            weather_by_location[corridor_id] = corridor_assessment.model_dump(
                mode="json"
            )

        ctx.session.state["weather_by_location"] = weather_by_location
        summary = (
            f"Weather assessed for {len(weather_by_location)} location(s); "
            f"shelter_score={sh_assessment.weather_hazard_score}"
        )
        yield Event(
            author=self.name,
            invocation_id=ctx.invocation_id,
            content=types.Content(role="model", parts=[types.Part(text=summary)]),
            actions=EventActions(
                state_delta={"weather_by_location": weather_by_location}
            ),
        )
