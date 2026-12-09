"""FastAPI entrypoint for the Hyderabad multi-agent disaster relief backend."""

from __future__ import annotations

from contextlib import asynccontextmanager
import asyncio
import hmac
import logging
import os
from typing import Any

from fastapi import Body, Depends, FastAPI, Header, HTTPException, Query, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware

from app.agents.coordinator import AuctionOrchestrator
from app.benchmark import run_benchmark
from app.config import settings
from app.db import ReliefDatabase
from app.field import FieldDispatchService
from app.models import (
    AuctionEvent,
    AuctionResult,
    BenchmarkRequest,
    BenchmarkResult,
    ChaosInjectionResult,
    DemoRunRequest,
    DemoRunResult,
    DriverMessage,
    HazardZone,
    IntakeRequest,
    IntakeResponse,
    PriorityLevel,
    ReliefJob,
    ReliefJobCreate,
    RoadFloodChaosRequest,
    RouteLeg,
    Shelter,
    SimInboxRequest,
    SimInboxResponse,
    SkepticReview,
    SupplyType,
    TimelineEvent,
    Vehicle,
    Warehouse,
    WarehouseDepletedChaosRequest,
    WeatherAssessment,
)
from app.timeline import build_job_timeline
from app.ws import EventEmitter, WebSocketManager


def create_app(
    db_path: str | None = None,
    risk_threshold: float | None = None,
    driver_reply_timeout_seconds: float | None = None,
    telegram_token: str | None = None,
    admin_token: str | None = None,
    cors_origins: list[str] | tuple[str, ...] | None = None,
) -> FastAPI:
    """Create and configure a FastAPI application instance with SQLite & ADK agents."""
    resolved_db_path = db_path or settings.db_path
    resolved_admin_token = (
        admin_token if admin_token is not None else settings.admin_token
    )
    resolved_cors_origins = list(
        cors_origins if cors_origins is not None else settings.cors_origins
    )
    db = ReliefDatabase(resolved_db_path)
    ws_manager = WebSocketManager()
    emitter = EventEmitter(db=db, ws_manager=ws_manager)
    orchestrator = AuctionOrchestrator(
        db=db,
        emitter=emitter,
        default_risk_threshold=risk_threshold,
    )
    field_service = FieldDispatchService(
        db=db,
        emitter=emitter,
        orchestrator=orchestrator,
        telegram_token=telegram_token,
        driver_reply_timeout_seconds=driver_reply_timeout_seconds,
    )
    orchestrator.on_awarded_callback = field_service.on_auction_awarded
    demo_lock = asyncio.Lock()

    def require_admin(
        x_admin_token: str | None = Header(default=None, alias="X-Admin-Token"),
    ) -> None:
        if not resolved_admin_token:
            return
        if not x_admin_token or not hmac.compare_digest(
            x_admin_token, resolved_admin_token
        ):
            raise HTTPException(
                status_code=401, detail="Missing or invalid X-Admin-Token"
            )

    @asynccontextmanager
    async def lifespan(app_instance: FastAPI):
        gemini_enabled = bool(os.getenv("GOOGLE_API_KEY") or settings.google_api_key)
        gemini_model = (
            os.getenv("GEMINI_MODEL")
            or os.getenv("ADK_MODEL")
            or settings.gemini_model
        )
        logging.getLogger(__name__).info(
            "Relief Bazaar startup: gemini_enabled=%s model=%s field_mode=%s",
            gemini_enabled,
            gemini_model,
            field_service.mode,
        )
        await db.init_db(seed=True)
        await field_service.start()
        try:
            yield
        finally:
            await field_service.shutdown()

    app = FastAPI(
        title="Hyderabad Multi-Agent Disaster Relief API",
        version="0.1.0",
        description=(
            "FastAPI + Google ADK Contract Net auction backend for Hyderabad "
            "disaster relief coordination with real-time WebSocket events and SQLite state."
        ),
        lifespan=lifespan,
    )

    app.add_middleware(
        CORSMiddleware,
        allow_origins=resolved_cors_origins,
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    app.state.db = db
    app.state.ws_manager = ws_manager
    app.state.emitter = emitter
    app.state.orchestrator = orchestrator
    app.state.field_service = field_service

    @app.get("/health")
    async def health() -> dict[str, Any]:
        summary = await db.get_summary()
        return {"status": "ok", "summary": summary}

    @app.get("/warehouses", response_model=list[Warehouse])
    async def list_warehouses() -> list[Warehouse]:
        return await db.list_warehouses()

    @app.get("/vehicles", response_model=list[Vehicle])
    async def list_vehicles() -> list[Vehicle]:
        return await db.list_vehicles()

    @app.get("/shelters", response_model=list[Shelter])
    async def list_shelters() -> list[Shelter]:
        return await db.list_shelters()

    @app.get("/hazards", response_model=list[HazardZone])
    async def list_hazards() -> list[HazardZone]:
        return await db.list_hazard_zones()

    @app.get("/jobs", response_model=list[ReliefJob])
    async def list_jobs() -> list[ReliefJob]:
        return await db.list_jobs()

    @app.post("/jobs", response_model=AuctionResult, status_code=201)
    async def create_and_run_job(payload: ReliefJobCreate) -> AuctionResult:
        try:
            return await orchestrator.run_auction(payload)
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @app.post("/intake", response_model=IntakeResponse, status_code=201)
    async def intake_and_run_job(payload: IntakeRequest) -> IntakeResponse:
        return await orchestrator.handle_intake(payload)

    @app.get("/jobs/{job_id}", response_model=AuctionResult)
    async def get_job_auction_result(job_id: str) -> AuctionResult:
        result = await db.get_auction_result(job_id)
        if result is None:
            raise HTTPException(status_code=404, detail=f"Job '{job_id}' not found")
        return result

    @app.get("/jobs/{job_id}/reviews", response_model=list[SkepticReview])
    async def get_job_skeptic_reviews(job_id: str) -> list[SkepticReview]:
        job = await db.get_job(job_id)
        if job is None:
            raise HTTPException(status_code=404, detail=f"Job '{job_id}' not found")
        return await db.list_skeptic_reviews(job_id)

    @app.get("/jobs/{job_id}/timeline", response_model=list[TimelineEvent])
    async def get_job_timeline(job_id: str) -> list[TimelineEvent]:
        job = await db.get_job(job_id)
        if job is None:
            raise HTTPException(status_code=404, detail=f"Job '{job_id}' not found")
        events = await db.list_events(job_id=job_id)
        return build_job_timeline(events)

    @app.get("/events", response_model=list[AuctionEvent])
    async def list_events(
        job_id: str | None = Query(default=None),
    ) -> list[AuctionEvent]:
        return await db.list_events(job_id=job_id)

    @app.get("/weather/{shelter_id}", response_model=WeatherAssessment)
    async def get_shelter_weather(shelter_id: str) -> WeatherAssessment:
        shelter = await db.get_shelter(shelter_id)
        if shelter is None:
            raise HTTPException(
                status_code=404, detail=f"Shelter '{shelter_id}' not found"
            )
        return await orchestrator.weather_agent.assess_location(
            location_id=shelter.id,
            lat=shelter.lat,
            lon=shelter.lon,
            job_id=None,
            emit_event=False,
        )

    @app.get("/routes/{job_id}", response_model=list[RouteLeg])
    async def get_job_routes(job_id: str) -> list[RouteLeg]:
        job = await db.get_job(job_id)
        if job is None:
            raise HTTPException(status_code=404, detail=f"Job '{job_id}' not found")
        return await db.list_route_legs(job_id)

    @app.post("/reset", dependencies=[Depends(require_admin)])
    async def reset_state() -> dict[str, Any]:
        field_service.cancel_all_timers()
        await db.reset_state()
        emitter.reset_sequences()
        orchestrator.reset_sessions()
        return {"status": "reset", "summary": await db.get_summary()}

    @app.get("/sim/outbox/{vehicle_id}", response_model=list[DriverMessage])
    async def sim_get_outbox(vehicle_id: str) -> list[DriverMessage]:
        if await db.get_vehicle(vehicle_id) is None:
            raise HTTPException(
                status_code=404, detail=f"Vehicle '{vehicle_id}' not found"
            )
        return await db.list_driver_outbox(vehicle_id)

    @app.post("/sim/inbox/{vehicle_id}", response_model=SimInboxResponse)
    async def sim_post_inbox(
        vehicle_id: str, payload: SimInboxRequest
    ) -> SimInboxResponse:
        try:
            return await field_service.handle_inbox(vehicle_id, payload)
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.post("/benchmark", response_model=BenchmarkResult)
    async def run_benchmark_endpoint(payload: BenchmarkRequest) -> BenchmarkResult:
        return await run_benchmark(
            db,
            payload,
            weather_client_factory=orchestrator.weather_agent.http_client_factory,
            route_client_factory=orchestrator.route_agent.http_client_factory,
            risk_threshold=orchestrator.default_risk_threshold,
        )

    @app.get("/benchmark/latest", response_model=BenchmarkResult)
    async def get_latest_benchmark() -> BenchmarkResult:
        latest = await db.get_latest_benchmark_result()
        if latest is None:
            raise HTTPException(status_code=404, detail="No benchmark runs recorded")
        return latest

    @app.post(
        "/demo/run",
        response_model=DemoRunResult,
        dependencies=[Depends(require_admin)],
    )
    async def run_demo_scenario(
        payload: DemoRunRequest | None = Body(default=None),
    ) -> DemoRunResult:
        delay = payload.step_delay_seconds if payload is not None else 0.25

        async with demo_lock:
            field_service.cancel_all_timers()
            await db.reset_state()
            emitter.reset_sequences()
            orchestrator.reset_sessions()

            # 1. Submit initial shelter relief request -> clean auction & award
            initial_award = await orchestrator.run_auction(
                ReliefJobCreate(
                    job_id="demo-job-secbad",
                    shelter_id="sh-secbad",
                    supply_type=SupplyType.MEDICAL,
                    quantity=200,
                    priority=PriorityLevel.HIGH,
                    risk_threshold=0.65,
                )
            )
            if delay > 0:
                await asyncio.sleep(delay)

            # 2. Inject a road flood along the awarded corridor -> revoke & re-auction
            assert initial_award.awarded_combination is not None
            wh = await db.get_warehouse(initial_award.awarded_combination.warehouse_id)
            sh = await db.get_shelter("sh-secbad")
            mid_lat = ((wh.lat + sh.lat) / 2.0) if (wh and sh) else 17.46
            mid_lng = ((wh.lon + sh.lon) / 2.0) if (wh and sh) else 78.45

            chaos_result = await orchestrator.inject_chaos(
                {
                    "chaos_type": "road_flood",
                    "lat": mid_lat,
                    "lng": mid_lng,
                    "radius_km": 6.0,
                    "severity": 0.98,
                    "name": "Demo Flash Flood Corridor",
                }
            )
            if delay > 0:
                await asyncio.sleep(delay)

            # 3. Submit Musi flood-zone request -> triggers Skeptic veto before resilient award
            veto_job_result = await orchestrator.run_auction(
                ReliefJobCreate(
                    job_id="demo-job-musi-veto",
                    shelter_id="sh-musi-east",
                    supply_type=SupplyType.FOOD_WATER,
                    quantity=900,
                    priority=PriorityLevel.CRITICAL,
                    risk_threshold=0.65,
                )
            )

            all_events = await db.list_events()
            return DemoRunResult(
                job_id=initial_award.job_id,
                veto_demo_job_id=veto_job_result.job_id,
                initial_award=initial_award,
                chaos_result=chaos_result,
                veto_job_result=veto_job_result,
                events_emitted=len(all_events),
            )

    @app.post(
        "/chaos/road-flood",
        response_model=ChaosInjectionResult,
        dependencies=[Depends(require_admin)],
    )
    async def inject_road_flood(
        payload: RoadFloodChaosRequest,
    ) -> ChaosInjectionResult:
        return await orchestrator.inject_chaos(
            {
                "chaos_type": "road_flood",
                "lat": payload.lat,
                "lng": payload.lng,
                "radius_km": payload.radius_km,
                "severity": payload.severity,
                "name": payload.name,
            }
        )

    @app.post(
        "/chaos/vehicle-breakdown/{vehicle_id}",
        response_model=ChaosInjectionResult,
        dependencies=[Depends(require_admin)],
    )
    async def inject_vehicle_breakdown(vehicle_id: str) -> ChaosInjectionResult:
        try:
            return await orchestrator.inject_chaos(
                {
                    "chaos_type": "vehicle_breakdown",
                    "vehicle_id": vehicle_id,
                }
            )
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.post(
        "/chaos/warehouse-depleted/{warehouse_id}",
        response_model=ChaosInjectionResult,
        dependencies=[Depends(require_admin)],
    )
    async def inject_warehouse_depleted(
        warehouse_id: str,
        payload: WarehouseDepletedChaosRequest | None = Body(default=None),
    ) -> ChaosInjectionResult:
        try:
            return await orchestrator.inject_chaos(
                {
                    "chaos_type": "warehouse_depleted",
                    "warehouse_id": warehouse_id,
                    "supply_type": (
                        payload.supply_type.value
                        if payload and payload.supply_type
                        else None
                    ),
                }
            )
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    async def _serve_ws(websocket: WebSocket, job_id: str | None = None) -> None:
        await ws_manager.connect(websocket, job_id=job_id)
        try:
            while True:
                # Keep socket open and allow optional client ping/text frames
                await websocket.receive_text()
        except WebSocketDisconnect:
            await ws_manager.disconnect(websocket, job_id=job_id)

    @app.websocket("/ws/events")
    async def ws_all_events(websocket: WebSocket) -> None:
        await _serve_ws(websocket, job_id=None)

    @app.websocket("/ws/events/{job_id}")
    async def ws_job_events(websocket: WebSocket, job_id: str) -> None:
        await _serve_ws(websocket, job_id=job_id)

    return app


app = create_app()
