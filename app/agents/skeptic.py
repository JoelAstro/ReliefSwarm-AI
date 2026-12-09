"""Google ADK SkepticAgent with multi-check safety auditing and Gemini/template explanations."""

from __future__ import annotations

import asyncio
import json
import logging
from typing import Any, AsyncGenerator, Awaitable, Callable, Literal

from google.adk.agents import BaseAgent, InvocationContext
from google.adk.events import Event, EventActions
from google.genai import types
from pydantic import ConfigDict

from app.config import settings
from app.db import ReliefDatabase
from app.gemini_client import generate_gemini_text
from app.geo import compute_polyline_hazard_exposure, _point_to_segment_distance_km
from app.models import CombinedBid, HazardZone, ReliefJob, SkepticReview, SupplyType
from app.ws import EventEmitter

logger = logging.getLogger(__name__)


GeminiTextCallable = Callable[[str], str | Awaitable[str]]


def _find_intersected_hazards(
    geometry: list[list[float]], hazards: list[HazardZone]
) -> list[dict[str, Any]]:
    hits: list[dict[str, Any]] = []
    if len(geometry) < 2:
        return hits
    for hz in hazards:
        min_dist = float("inf")
        for idx in range(len(geometry) - 1):
            d = _point_to_segment_distance_km(
                hz.lat,
                hz.lon,
                geometry[idx][0],
                geometry[idx][1],
                geometry[idx + 1][0],
                geometry[idx + 1][1],
            )
            if d < min_dist:
                min_dist = d
        if min_dist <= hz.radius_km:
            hits.append(
                {
                    "id": hz.id,
                    "name": hz.name,
                    "severity": hz.severity,
                    "distance_km": round(min_dist, 2),
                    "radius_km": hz.radius_km,
                }
            )
    return hits


def _deterministic_explanation(
    *,
    reason_code: str,
    vetoed: bool,
    evidence: dict[str, Any],
    proposal: CombinedBid,
    job: ReliefJob,
) -> str:
    if not vetoed:
        return (
            f"Approved dispatch of {proposal.vehicle_name} from {proposal.warehouse_name}: "
            f"route risk {evidence['route_risk']:.2f} is within threshold {evidence['risk_threshold']:.2f}, "
            f"ETA {proposal.total_eta_minutes:.1f} min meets constraints, and capacity "
            f"{proposal.effective_capacity} covers demand."
        )

    templates = {
        "VEHICLE_DOUBLE_BOOKED": (
            f"Vetoed {proposal.vehicle_id}: vehicle is currently '{evidence.get('vehicle_status')}' "
            f"and cannot be double-booked for job {job.id}."
        ),
        "CAPACITY_BELOW_DEMAND": (
            f"Vetoed {proposal.vehicle_id}: capacity ({evidence.get('vehicle_capacity')}) is below "
            f"required shelter demand ({evidence.get('required_demand')} units of {job.supply_type.value})."
        ),
        "PERISHABLE_ETA_EXCEEDED": (
            f"Vetoed {proposal.combination_id}: estimated transit time {evidence.get('total_eta_minutes')} min "
            f"exceeds the {evidence.get('max_perishable_eta_minutes')} min window for perishable/medical "
            f"{job.supply_type.value} supplies."
        ),
        "HAZARD_ZONE_INTERSECTION": (
            f"Vetoed {proposal.combination_id}: route geometry intersects active flood/hazard zone(s) "
            f"(exposure={evidence.get('polyline_exposure')}) with vehicle terrain rating "
            f"{evidence.get('terrain_rating')}."
        ),
        "ROUTE_RISK_EXCEEDED": (
            f"Vetoed {proposal.combination_id}: route risk {evidence.get('route_risk')} exceeds "
            f"the safety threshold {evidence.get('risk_threshold')}."
        ),
    }
    return templates.get(
        reason_code,
        f"Vetoed {proposal.combination_id} under rule {reason_code}: {json.dumps(evidence)}",
    )


class SkepticAgent(BaseAgent):
    """ADK safety-auditor agent performing multi-check vetoes with structured explanations."""

    model_config = ConfigDict(arbitrary_types_allowed=True)

    db: ReliefDatabase
    emitter: EventEmitter
    default_risk_threshold: float = 0.65
    max_perishable_eta_minutes: float = settings.max_perishable_eta_minutes
    gemini_explainer: GeminiTextCallable | None = None

    async def _generate_explanation(
        self,
        *,
        reason_code: str,
        vetoed: bool,
        evidence: dict[str, Any],
        proposal: CombinedBid,
        job: ReliefJob,
    ) -> tuple[str, Literal["gemini", "fallback"]]:
        fallback = _deterministic_explanation(
            reason_code=reason_code,
            vetoed=vetoed,
            evidence=evidence,
            proposal=proposal,
            job=job,
        )
        prompt = (
            "Summarize this disaster-relief dispatch safety audit in 1-2 concise sentences. "
            "Use ONLY the provided numbers without recalculating anything.\n"
            f"Verdict: {'VETOED' if vetoed else 'APPROVED'}\n"
            f"Rule: {reason_code}\n"
            f"Job: {job.quantity} units of {job.supply_type.value} to {job.shelter_id}\n"
            f"Proposal: {proposal.warehouse_name} -> {proposal.vehicle_name} ({proposal.vehicle_type})\n"
            f"Evidence JSON: {json.dumps(evidence)}"
        )

        if self.gemini_explainer is not None:
            try:
                res = self.gemini_explainer(prompt)
                text = await res if asyncio.iscoroutine(res) else str(res)
                if text and text.strip():
                    return text.strip(), "gemini"
                logger.warning(
                    "SkepticAgent falling back to deterministic template (%s): empty response from gemini_explainer",
                    reason_code,
                )
            except Exception as exc:
                logger.warning(
                    "SkepticAgent falling back to deterministic template (%s): %s: %s",
                    reason_code,
                    type(exc).__name__,
                    exc,
                )
                return fallback, "fallback"
        else:
            text, err_reason = await generate_gemini_text(
                prompt, caller_name="SkepticAgent"
            )
            if text:
                return text, "gemini"
            logger.warning(
                "SkepticAgent falling back to deterministic template (%s): %s",
                reason_code,
                err_reason,
            )

        return fallback, "fallback"

    async def _run_async_impl(
        self, ctx: InvocationContext
    ) -> AsyncGenerator[Event, None]:
        job = ReliefJob.model_validate(ctx.session.state["job"])
        proposal = CombinedBid.model_validate(ctx.session.state["proposed_combination"])
        threshold = float(
            ctx.session.state.get("risk_threshold", self.default_risk_threshold)
        )
        max_perishable_eta = float(
            ctx.session.state.get(
                "max_perishable_eta_minutes",
                job.max_perishable_eta_minutes or self.max_perishable_eta_minutes,
            )
        )

        vehicle = await self.db.get_vehicle(proposal.vehicle_id)
        shelter = await self.db.get_shelter(job.shelter_id)
        hazards = await self.db.list_hazard_zones()

        vetoed = False
        reason_code = "APPROVED"
        evidence: dict[str, Any] = {
            "route_risk": proposal.route_risk,
            "risk_threshold": threshold,
            "total_eta_minutes": proposal.total_eta_minutes,
            "effective_capacity": proposal.effective_capacity,
        }

        # Check 1: Vehicle double-booking
        if vehicle is None or vehicle.status != "available":
            vetoed = True
            reason_code = "VEHICLE_DOUBLE_BOOKED"
            evidence["vehicle_id"] = proposal.vehicle_id
            evidence["vehicle_status"] = vehicle.status if vehicle else "missing"

        # Check 2: Vehicle capacity below shelter demand
        if not vetoed:
            shelter_demand = (
                int(shelter.active_demand.get(job.supply_type.value, 0))
                if shelter is not None
                else 0
            )
            required_demand = max(job.quantity, shelter_demand)
            veh_cap = vehicle.capacity if vehicle is not None else proposal.effective_capacity
            if veh_cap < required_demand or proposal.effective_capacity < job.quantity:
                vetoed = True
                reason_code = "CAPACITY_BELOW_DEMAND"
                evidence.update(
                    {
                        "vehicle_capacity": veh_cap,
                        "job_quantity": job.quantity,
                        "shelter_active_demand": shelter_demand,
                        "required_demand": required_demand,
                    }
                )

        # Check 3: Perishable/medical supplies on long trips
        if (
            not vetoed
            and job.supply_type in {SupplyType.FOOD_WATER, SupplyType.MEDICAL}
            and proposal.total_eta_minutes > max_perishable_eta
        ):
            vetoed = True
            reason_code = "PERISHABLE_ETA_EXCEEDED"
            evidence.update(
                {
                    "supply_type": job.supply_type.value,
                    "total_eta_minutes": proposal.total_eta_minutes,
                    "max_perishable_eta_minutes": max_perishable_eta,
                }
            )

        # Check 4: Route geometry intersecting hazard zones
        if not vetoed and proposal.route_geometry:
            polyline_exposure = compute_polyline_hazard_exposure(
                proposal.route_geometry, hazards
            )
            intersected = _find_intersected_hazards(proposal.route_geometry, hazards)
            terrain_rating = vehicle.terrain_rating if vehicle is not None else 0.5
            severe_core_hit = any(
                hz["severity"] >= 0.85 and hz["distance_km"] <= hz["radius_km"] * 0.75
                for hz in intersected
            )
            catastrophic_hit = any(
                hz["severity"] >= 0.96 and hz["distance_km"] <= hz["radius_km"] * 0.5
                for hz in intersected
            )
            if (terrain_rating < 0.85 and (severe_core_hit or polyline_exposure >= 0.85)) or (
                terrain_rating < 0.90 and catastrophic_hit
            ):
                vetoed = True
                reason_code = "HAZARD_ZONE_INTERSECTION"
                evidence.update(
                    {
                        "polyline_exposure": polyline_exposure,
                        "terrain_rating": terrain_rating,
                        "intersected_hazards": intersected,
                    }
                )

        # Check 5: Overall route risk threshold
        if not vetoed and proposal.route_risk > threshold:
            vetoed = True
            reason_code = "ROUTE_RISK_EXCEEDED"
            evidence.update(
                {
                    "route_risk": proposal.route_risk,
                    "risk_threshold": threshold,
                }
            )

        explanation, source = await self._generate_explanation(
            reason_code=reason_code,
            vetoed=vetoed,
            evidence=evidence,
            proposal=proposal,
            job=job,
        )
        event_type = "SKEPTIC_VETO" if vetoed else "SKEPTIC_APPROVED"

        review = SkepticReview(
            job_id=job.id,
            combination_id=proposal.combination_id,
            warehouse_id=proposal.warehouse_id,
            vehicle_id=proposal.vehicle_id,
            route_risk=proposal.route_risk,
            risk_threshold=threshold,
            vetoed=vetoed,
            reason_code=reason_code,
            evidence=evidence,
            explanation=explanation,
            source=source,
            reason=explanation,
        )

        await self.db.save_skeptic_review(review)
        await self.emitter.emit(
            job_id=job.id,
            event_type=event_type,
            agent=self.name,
            payload=review.model_dump(mode="json"),
        )

        reviews = list(ctx.session.state.get("skeptic_reviews", []))
        review_dict = review.model_dump(mode="json")
        reviews.append(review_dict)
        ctx.session.state["last_skeptic_review"] = review_dict
        ctx.session.state["skeptic_reviews"] = reviews

        yield Event(
            author=self.name,
            invocation_id=ctx.invocation_id,
            content=types.Content(role="model", parts=[types.Part(text=explanation)]),
            actions=EventActions(
                state_delta={
                    "last_skeptic_review": review_dict,
                    "skeptic_reviews": reviews,
                }
            ),
        )
