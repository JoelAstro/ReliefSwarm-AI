"""Google ADK CoordinatorAgent and Contract Net auction orchestrator."""

from __future__ import annotations

import asyncio
import time
from typing import Any, AsyncGenerator, Awaitable, Callable
from uuid import uuid4

from google.adk.agents import BaseAgent, InvocationContext
from google.adk.events import Event, EventActions
from google.adk.runners import Runner
from google.adk.sessions import InMemorySessionService
from google.genai import types
from pydantic import ConfigDict

from app.agents.chaos import ChaosAgent
from app.agents.intake import IntakeAgent
from app.agents.route import RouteAgent
from app.agents.skeptic import SkepticAgent
from app.agents.vehicle import VehicleAgent
from app.agents.warehouse import WarehouseAgent
from app.agents.weather import WeatherAgent
from app.config import settings
from app.db import ReliefDatabase
from app.models import (
    AuctionResult,
    ChaosInjectionResult,
    CombinedBid,
    IntakeRequest,
    IntakeResponse,
    JobStatus,
    PriorityLevel,
    ReliefJob,
    ReliefJobCreate,
    SkepticReview,
    VehicleBid,
    WarehouseBid,
)
from app.seed import get_seed_vehicles, get_seed_warehouses
from app.ws import EventEmitter


_PRIORITY_WEIGHTS: dict[PriorityLevel, tuple[float, float, float, float]] = {
    # (cost_weight, eta_weight, risk_weight, capacity_bonus_weight)
    PriorityLevel.CRITICAL: (0.20, 0.48, 0.27, 0.05),
    PriorityLevel.HIGH: (0.30, 0.40, 0.25, 0.05),
    PriorityLevel.MEDIUM: (0.35, 0.30, 0.30, 0.05),
    PriorityLevel.LOW: (0.40, 0.25, 0.30, 0.05),
}


def score_and_rank_combinations(
    job: ReliefJob,
    warehouse_bids: list[WarehouseBid],
    vehicle_bids: list[VehicleBid],
) -> list[CombinedBid]:
    """Combine eligible warehouse and vehicle bids and rank by weighted normalized utility."""
    wh_by_id = {b.warehouse_id: b for b in warehouse_bids if b.eligible}
    raw_pairs: list[tuple[WarehouseBid, VehicleBid, float, float, float, int]] = []

    for veh_bid in vehicle_bids:
        if not veh_bid.eligible or not veh_bid.warehouse_id:
            continue
        wh_bid = wh_by_id.get(veh_bid.warehouse_id)
        if wh_bid is None:
            continue
        total_cost = round(wh_bid.cost + veh_bid.cost, 2)
        total_eta = round(wh_bid.eta_minutes + veh_bid.eta_minutes, 2)
        route_risk = round(min(1.0, 0.85 * veh_bid.risk + 0.15 * wh_bid.risk), 4)
        eff_cap = min(wh_bid.capacity, veh_bid.capacity)
        raw_pairs.append(
            (wh_bid, veh_bid, total_cost, total_eta, route_risk, eff_cap)
        )

    if not raw_pairs:
        return []

    costs = [p[2] for p in raw_pairs]
    etas = [p[3] for p in raw_pairs]
    risks = [p[4] for p in raw_pairs]

    min_cost, max_cost = min(costs), max(costs)
    min_eta, max_eta = min(etas), max(etas)
    min_risk, max_risk = min(risks), max(risks)

    w_cost, w_eta, w_risk, w_cap = _PRIORITY_WEIGHTS[job.priority]
    ranked: list[CombinedBid] = []

    for wh_bid, veh_bid, total_cost, total_eta, route_risk, eff_cap in raw_pairs:
        norm_cost = (
            (total_cost - min_cost) / (max_cost - min_cost)
            if max_cost > min_cost
            else 0.0
        )
        norm_eta = (
            (total_eta - min_eta) / (max_eta - min_eta)
            if max_eta > min_eta
            else 0.0
        )
        norm_risk = (
            (route_risk - min_risk) / (max_risk - min_risk)
            if max_risk > min_risk
            else 0.0
        )
        cap_headroom = min(1.0, (eff_cap - job.quantity) / max(job.quantity, 1))
        score = round(
            w_cost * norm_cost
            + w_eta * norm_eta
            + w_risk * norm_risk
            - w_cap * cap_headroom,
            6,
        )

        ranked.append(
            CombinedBid(
                combination_id=f"{wh_bid.warehouse_id}__{veh_bid.vehicle_id}",
                job_id=job.id,
                warehouse_id=wh_bid.warehouse_id,
                warehouse_name=wh_bid.warehouse_name,
                vehicle_id=veh_bid.vehicle_id,
                vehicle_name=veh_bid.vehicle_name,
                vehicle_type=veh_bid.vehicle_type,
                total_cost=total_cost,
                total_eta_minutes=total_eta,
                route_risk=route_risk,
                effective_capacity=eff_cap,
                score=score,
                distance_km=veh_bid.distance_km,
                route_geometry=veh_bid.route_geometry,
                route_fallback=veh_bid.route_fallback,
                weather_hazard_score=veh_bid.weather_hazard_score,
            )
        )

    ranked.sort(key=lambda c: (c.score, c.total_eta_minutes, c.total_cost))
    return ranked


class CoordinatorAgent(BaseAgent):
    """ADK Coordinator agent implementing the Contract Net auction protocol."""

    model_config = ConfigDict(arbitrary_types_allowed=True)

    db: ReliefDatabase
    emitter: EventEmitter
    warehouse_agents: list[WarehouseAgent]
    vehicle_agents: list[VehicleAgent]
    weather_agent: WeatherAgent
    route_agent: RouteAgent
    skeptic_agent: SkepticAgent

    async def _run_async_impl(
        self, ctx: InvocationContext
    ) -> AsyncGenerator[Event, None]:
        job = ReliefJob.model_validate(ctx.session.state["job"])
        is_reauction = bool(ctx.session.state.get("is_reauction", False))
        replan_count = int(ctx.session.state.get("replan_count", 0))
        replan_start_perf = ctx.session.state.get("replan_start_perf")

        if is_reauction:
            prev_award = CombinedBid.model_validate(
                ctx.session.state["previous_award"]
            )
            chaos_type = str(ctx.session.state.get("chaos_type", "unknown"))
            chaos_target_id = str(ctx.session.state.get("chaos_target_id", ""))
            restore_stock = chaos_type != "warehouse_depleted"
            release_vehicle = chaos_type != "vehicle_breakdown"

            await self.db.release_award(
                job,
                prev_award.warehouse_id,
                prev_award.vehicle_id,
                restore_stock=restore_stock,
                release_vehicle=release_vehicle,
            )

            # Refresh warehouse & hazard snapshots after releasing locked resources
            warehouses = await self.db.list_warehouses()
            hazards = await self.db.list_hazard_zones()
            ctx.session.state["warehouses"] = [
                w.model_dump(mode="json") for w in warehouses
            ]
            ctx.session.state["hazards"] = [
                h.model_dump(mode="json") for h in hazards
            ]

            await self.emitter.emit(
                job_id=job.id,
                event_type="AWARD_REVOKED",
                agent=self.name,
                payload={
                    "job_id": job.id,
                    "chaos_type": chaos_type,
                    "chaos_target_id": chaos_target_id,
                    "previous_award": prev_award.model_dump(mode="json"),
                    "released_warehouse_id": prev_award.warehouse_id,
                    "released_vehicle_id": prev_award.vehicle_id,
                    "restored_stock": restore_stock,
                    "released_vehicle": release_vehicle,
                    "reason": (
                        f"Award revoked due to {chaos_type} ({chaos_target_id})."
                    ),
                },
            )

            await self.db.update_job_status(job.id, JobStatus.AUCTIONING)
            await self.emitter.emit(
                job_id=job.id,
                event_type="REAUCTION_STARTED",
                agent=self.name,
                payload={
                    "job": job.model_dump(mode="json"),
                    "replan_count": replan_count,
                    "chaos_type": chaos_type,
                    "chaos_target_id": chaos_target_id,
                    "risk_threshold": job.risk_threshold,
                },
            )
        else:
            await self.db.update_job_status(job.id, JobStatus.AUCTIONING)
            # Step 1: Start auction
            await self.emitter.emit(
                job_id=job.id,
                event_type="AUCTION_STARTED",
                agent=self.name,
                payload={
                    "job": job.model_dump(mode="json"),
                    "warehouse_agents": [a.warehouse_id for a in self.warehouse_agents],
                    "vehicle_agents": [a.vehicle_id for a in self.vehicle_agents],
                    "risk_threshold": job.risk_threshold,
                },
            )

        # Step 2: Broadcast Call For Proposals (CFP)
        await self.emitter.emit(
            job_id=job.id,
            event_type="CFP_BROADCAST",
            agent=self.name,
            payload={
                "job_id": job.id,
                "shelter_id": job.shelter_id,
                "supply_type": job.supply_type.value,
                "quantity": job.quantity,
                "priority": job.priority.value,
                "recipients": (
                    [a.name for a in self.warehouse_agents]
                    + [a.name for a in self.vehicle_agents]
                ),
            },
        )

        # Step 3: Collect Warehouse bids via ADK WarehouseAgents
        for wh_agent in self.warehouse_agents:
            async for event in wh_agent.run_async(ctx):
                yield event

        # Step 3b: Assess weather & compute real road routes for eligible warehouses
        async for event in self.weather_agent.run_async(ctx):
            yield event
        async for event in self.route_agent.run_async(ctx):
            yield event

        # Step 4: Collect Vehicle bids via ADK VehicleAgents
        for veh_agent in self.vehicle_agents:
            async for event in veh_agent.run_async(ctx):
                yield event

        wh_bids = [
            WarehouseBid.model_validate(b)
            for b in ctx.session.state.get("warehouse_bids", [])
        ]
        veh_bids = [
            VehicleBid.model_validate(b)
            for b in ctx.session.state.get("vehicle_bids", [])
        ]

        # Step 5: Score & rank combinations
        ranked = score_and_rank_combinations(job, wh_bids, veh_bids)
        await self.emitter.emit(
            job_id=job.id,
            event_type="BIDS_EVALUATED",
            agent=self.name,
            payload={
                "eligible_warehouse_bids": sum(1 for b in wh_bids if b.eligible),
                "eligible_vehicle_bids": sum(1 for b in veh_bids if b.eligible),
                "candidate_combinations": len(ranked),
                "top_candidates": [c.model_dump(mode="json") for c in ranked[:5]],
            },
        )

        # Step 6: Propose best combination to Skeptic agent; handle vetoes
        awarded: CombinedBid | None = None
        for idx, candidate in enumerate(ranked, start=1):
            await self.emitter.emit(
                job_id=job.id,
                event_type="AWARD_PROPOSED",
                agent=self.name,
                payload={
                    "attempt": idx,
                    "candidate": candidate.model_dump(mode="json"),
                },
            )
            ctx.session.state["proposed_combination"] = candidate.model_dump(
                mode="json"
            )
            async for event in self.skeptic_agent.run_async(ctx):
                yield event

            last_review = SkepticReview.model_validate(
                ctx.session.state["last_skeptic_review"]
            )
            if not last_review.vetoed:
                awarded = candidate
                break

        reviews = [
            SkepticReview.model_validate(r)
            for r in ctx.session.state.get("skeptic_reviews", [])
        ]

        replan_time_ms: float | None = (
            round((time.perf_counter() - float(replan_start_perf)) * 1000.0, 2)
            if is_reauction and replan_start_perf is not None
            else None
        )

        if awarded is not None:
            await self.db.apply_award(job, awarded.warehouse_id, awarded.vehicle_id)
            final_status = JobStatus.AWARDED
            summary = (
                f"Awarded {job.quantity} {job.supply_type.value} from "
                f"{awarded.warehouse_name} via {awarded.vehicle_name} "
                f"(cost={awarded.total_cost}, eta={awarded.total_eta_minutes}m, "
                f"risk={awarded.route_risk})."
            )
            result = AuctionResult(
                job_id=job.id,
                status=final_status,
                awarded_combination=awarded,
                warehouse_bids=wh_bids,
                vehicle_bids=veh_bids,
                ranked_combinations=ranked,
                skeptic_reviews=reviews,
                replan_count=replan_count,
                replan_time_ms=replan_time_ms,
                summary=summary,
            )
            await self.db.save_auction_result(result)
            await self.emitter.emit(
                job_id=job.id,
                event_type="AUCTION_AWARDED",
                agent=self.name,
                payload=result.model_dump(mode="json"),
            )
        else:
            any_vetoed = any(r.vetoed for r in reviews)
            final_status = JobStatus.VETOED if any_vetoed else JobStatus.FAILED
            await self.db.update_job_status(job.id, final_status)
            summary = (
                f"All {len(ranked)} candidate route(s) exceeded risk threshold "
                f"{job.risk_threshold:.2f} and were vetoed by SkepticAgent."
                if any_vetoed
                else "No eligible (warehouse, vehicle) combination could fulfill the relief job."
            )
            result = AuctionResult(
                job_id=job.id,
                status=final_status,
                awarded_combination=None,
                warehouse_bids=wh_bids,
                vehicle_bids=veh_bids,
                ranked_combinations=ranked,
                skeptic_reviews=reviews,
                replan_count=replan_count,
                replan_time_ms=replan_time_ms,
                summary=summary,
            )
            await self.db.save_auction_result(result)
            await self.emitter.emit(
                job_id=job.id,
                event_type="AUCTION_FAILED",
                agent=self.name,
                payload=result.model_dump(mode="json"),
            )

        result_dict = result.model_dump(mode="json")
        ctx.session.state["auction_result"] = result_dict
        yield Event(
            author=self.name,
            invocation_id=ctx.invocation_id,
            content=types.Content(role="model", parts=[types.Part(text=summary)]),
            actions=EventActions(state_delta={"auction_result": result_dict}),
        )


class AuctionOrchestrator:
    """High-level Google ADK Runner wrapper for Contract Net auctions."""

    def __init__(
        self,
        db: ReliefDatabase,
        emitter: EventEmitter,
        default_risk_threshold: float | None = None,
    ) -> None:
        self.db = db
        self.emitter = emitter
        self.default_risk_threshold = (
            default_risk_threshold
            if default_risk_threshold is not None
            else settings.default_risk_threshold
        )
        self._auction_lock = asyncio.Lock()
        self.on_awarded_callback: Callable[[ReliefJob, AuctionResult], Awaitable[None]] | None = None
        self.session_service = InMemorySessionService()

        wh_agents = [
            WarehouseAgent(
                name=f"warehouse_{wh.id.replace('-', '_')}",
                description=f"Warehouse bidding agent for {wh.name}",
                warehouse_id=wh.id,
                db=db,
                emitter=emitter,
            )
            for wh in get_seed_warehouses()
        ]
        veh_agents = [
            VehicleAgent(
                name=f"vehicle_{veh.id.replace('-', '_')}",
                description=f"Vehicle bidding agent for {veh.name}",
                vehicle_id=veh.id,
                db=db,
                emitter=emitter,
            )
            for veh in get_seed_vehicles()
        ]
        self.skeptic_agent = SkepticAgent(
            name="skeptic_agent",
            description="Route-risk auditor that vetoes unsafe dispatch awards",
            db=db,
            emitter=emitter,
            default_risk_threshold=self.default_risk_threshold,
        )
        self.weather_agent = WeatherAgent(
            name="weather_agent",
            description="Open-Meteo weather hazard assessor with 30m SQLite cache",
            db=db,
            emitter=emitter,
        )
        self.route_agent = RouteAgent(
            name="route_agent",
            description="OSRM road router with 24h SQLite cache and Haversine fallback",
            db=db,
            emitter=emitter,
        )
        self.intake_agent = IntakeAgent(
            name="intake_agent",
            description="Natural-language relief request parser",
            db=db,
        )

        self.coordinator = CoordinatorAgent(
            name="coordinator_agent",
            description="Contract Net auction coordinator for Hyderabad disaster relief",
            db=db,
            emitter=emitter,
            warehouse_agents=wh_agents,
            vehicle_agents=veh_agents,
            weather_agent=self.weather_agent,
            route_agent=self.route_agent,
            skeptic_agent=self.skeptic_agent,
            sub_agents=[
                *wh_agents,
                self.weather_agent,
                self.route_agent,
                *veh_agents,
                self.skeptic_agent,
            ],
        )
        self.runner = Runner(
            agent=self.coordinator,
            app_name=settings.app_name,
            session_service=self.session_service,
        )
        self.chaos_agent = ChaosAgent(
            name="chaos_agent",
            description="Chaos injection agent for road floods, vehicle breakdowns, and warehouse depletion",
            db=db,
            emitter=emitter,
        )
        self.chaos_runner = Runner(
            agent=self.chaos_agent,
            app_name=settings.app_name,
            session_service=self.session_service,
        )

    async def run_auction(self, request: ReliefJobCreate) -> AuctionResult:
        """Persist a new ReliefJob and execute the Contract Net auction via ADK Runner."""
        async with self._auction_lock:
            shelter = await self.db.get_shelter(request.shelter_id)
            if shelter is None:
                raise LookupError(f"Unknown shelter_id: {request.shelter_id}")

            job_id = request.job_id or f"job-{uuid4().hex[:10]}"
            if await self.db.get_job(job_id) is not None:
                raise ValueError(f"Job '{job_id}' already exists")

            threshold = (
                request.risk_threshold
                if request.risk_threshold is not None
                else self.default_risk_threshold
            )
            max_perishable_eta = (
                request.max_perishable_eta_minutes
                if request.max_perishable_eta_minutes is not None
                else settings.max_perishable_eta_minutes
            )
            job = ReliefJob(
                id=job_id,
                shelter_id=request.shelter_id,
                supply_type=request.supply_type,
                quantity=request.quantity,
                priority=request.priority,
                risk_threshold=threshold,
                route_hazard_multiplier=request.route_hazard_multiplier,
                max_perishable_eta_minutes=max_perishable_eta,
            )
            await self.db.create_job(job)

            warehouses = await self.db.list_warehouses()
            hazards = await self.db.list_hazard_zones()

            session_id = f"session_{job.id}_{uuid4().hex[:6]}"
            user_id = "dispatch_operator"
            await self.session_service.create_session(
                app_name=settings.app_name,
                user_id=user_id,
                session_id=session_id,
                state={
                    "job": job.model_dump(mode="json"),
                    "shelter": shelter.model_dump(mode="json"),
                    "warehouses": [w.model_dump(mode="json") for w in warehouses],
                    "hazards": [h.model_dump(mode="json") for h in hazards],
                    "risk_threshold": threshold,
                    "max_perishable_eta_minutes": max_perishable_eta,
                    "warehouse_bids": [],
                    "vehicle_bids": [],
                    "skeptic_reviews": [],
                },
            )

            trigger = types.Content(
                role="user",
                parts=[
                    types.Part(
                        text=(
                            f"Execute Contract Net auction for job {job.id}: "
                            f"{job.quantity} units of {job.supply_type.value} to {shelter.name}."
                        )
                    )
                ],
            )

            async for _ in self.runner.run_async(
                user_id=user_id,
                session_id=session_id,
                new_message=trigger,
            ):
                pass

            result = await self.db.get_auction_result(job.id)
            if result is None:
                raise RuntimeError(f"Auction {job.id} completed without persisting result")
            if result.status == JobStatus.AWARDED and self.on_awarded_callback is not None:
                await self.on_awarded_callback(job, result)
            return result

    def reset_sessions(self) -> None:
        """Clear in-memory ADK session state on system reset."""
        self.session_service = InMemorySessionService()
        self.runner.session_service = self.session_service
        self.chaos_runner.session_service = self.session_service

    async def handle_intake(self, request: IntakeRequest) -> IntakeResponse:
        """Parse free-text relief request via IntakeAgent and run Contract Net auction."""
        parsed = await self.intake_agent.parse_text(request.text)
        job_create = ReliefJobCreate(
            shelter_id=parsed.shelter_id,
            supply_type=parsed.supply_type,
            quantity=parsed.quantity,
            priority=parsed.priority,
            risk_threshold=request.risk_threshold,
        )
        auction = await self.run_auction(job_create)
        return IntakeResponse(parsed=parsed, auction=auction)

    async def inject_chaos(self, chaos_request: dict[str, Any]) -> ChaosInjectionResult:
        """Invoke ChaosAgent and automatically re-auction any impacted awarded jobs."""
        async with self._auction_lock:
            chaos_session_id = f"chaos_{uuid4().hex[:10]}"
            user_id = "chaos_operator"
            await self.session_service.create_session(
                app_name=settings.app_name,
                user_id=user_id,
                session_id=chaos_session_id,
                state={"chaos_request": chaos_request},
            )
            trigger = types.Content(
                role="user",
                parts=[
                    types.Part(
                        text=f"Inject chaos event: {chaos_request['chaos_type']}"
                    )
                ],
            )
            async for _ in self.chaos_runner.run_async(
                user_id=user_id,
                session_id=chaos_session_id,
                new_message=trigger,
            ):
                pass

            session = await self.session_service.get_session(
                app_name=settings.app_name,
                user_id=user_id,
                session_id=chaos_session_id,
            )
            outcome = session.state["chaos_outcome"]
            affected_entries = outcome["affected_entries"]

            affected_job_ids: list[str] = []
            reauctions: list[AuctionResult] = []
            replan_times_ms: dict[str, float] = {}

            for entry in affected_entries:
                job = ReliefJob.model_validate(entry["job"])
                prev_result = AuctionResult.model_validate(entry["previous_result"])
                updated_result = await self._execute_reauction_unlocked(
                    job=job,
                    prev_result=prev_result,
                    chaos_type=outcome["chaos_type"],
                    chaos_target_id=outcome["target_id"],
                )
                if updated_result is not None:
                    affected_job_ids.append(job.id)
                    reauctions.append(updated_result)
                    if updated_result.replan_time_ms is not None:
                        replan_times_ms[job.id] = updated_result.replan_time_ms

            return ChaosInjectionResult(
                chaos_type=outcome["chaos_type"],
                target_id=outcome["target_id"],
                details=outcome["details"],
                affected_job_ids=affected_job_ids,
                reauctions=reauctions,
                replan_times_ms=replan_times_ms,
            )

    async def reauction_job(
        self,
        *,
        job_id: str,
        chaos_type: str,
        chaos_target_id: str,
    ) -> AuctionResult | None:
        """Public locked entry point to revoke and re-auction a specific awarded job."""
        async with self._auction_lock:
            job = await self.db.get_job(job_id)
            prev_result = await self.db.get_auction_result(job_id)
            if job is None or prev_result is None or prev_result.awarded_combination is None:
                return None
            return await self._execute_reauction_unlocked(
                job=job,
                prev_result=prev_result,
                chaos_type=chaos_type,
                chaos_target_id=chaos_target_id,
            )

    async def _execute_reauction_unlocked(
        self,
        *,
        job: ReliefJob,
        prev_result: AuctionResult,
        chaos_type: str,
        chaos_target_id: str,
    ) -> AuctionResult | None:
        if prev_result.awarded_combination is None:
            return None
        replan_start_perf = time.perf_counter()
        shelter = await self.db.get_shelter(job.shelter_id)
        if shelter is None:
            return None
        warehouses = await self.db.list_warehouses()
        hazards = await self.db.list_hazard_zones()
        next_replan_count = prev_result.replan_count + 1
        user_id = "chaos_operator"

        reauction_session_id = (
            f"session_{job.id}_replan_{next_replan_count}_{uuid4().hex[:6]}"
        )
        await self.session_service.create_session(
            app_name=settings.app_name,
            user_id=user_id,
            session_id=reauction_session_id,
            state={
                "job": job.model_dump(mode="json"),
                "shelter": shelter.model_dump(mode="json"),
                "warehouses": [w.model_dump(mode="json") for w in warehouses],
                "hazards": [h.model_dump(mode="json") for h in hazards],
                "risk_threshold": job.risk_threshold,
                "max_perishable_eta_minutes": job.max_perishable_eta_minutes,
                "warehouse_bids": [],
                "vehicle_bids": [],
                "skeptic_reviews": [],
                "is_reauction": True,
                "replan_count": next_replan_count,
                "replan_start_perf": replan_start_perf,
                "previous_award": prev_result.awarded_combination.model_dump(
                    mode="json"
                ),
                "chaos_type": chaos_type,
                "chaos_target_id": chaos_target_id,
            },
        )
        reauction_trigger = types.Content(
            role="user",
            parts=[
                types.Part(
                    text=(
                        f"Revoke and re-auction job {job.id} after "
                        f"{chaos_type} ({chaos_target_id})."
                    )
                )
            ],
        )
        async for _ in self.runner.run_async(
            user_id=user_id,
            session_id=reauction_session_id,
            new_message=reauction_trigger,
        ):
            pass

        updated_result = await self.db.get_auction_result(job.id)
        if (
            updated_result is not None
            and updated_result.status == JobStatus.AWARDED
            and self.on_awarded_callback is not None
        ):
            await self.on_awarded_callback(job, updated_result)
        return updated_result
