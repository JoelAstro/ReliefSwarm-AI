"""Pydantic domain models and event schemas for the Contract Net disaster relief system."""

from __future__ import annotations

from datetime import datetime, timezone
from enum import Enum
from typing import Any, Literal
from uuid import uuid4

from pydantic import AliasChoices, BaseModel, Field


class SupplyType(str, Enum):
    FOOD_WATER = "food_water"
    MEDICAL = "medical"
    SHELTER_KITS = "shelter_kits"


class PriorityLevel(str, Enum):
    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"
    CRITICAL = "critical"


class JobStatus(str, Enum):
    PENDING = "pending"
    AUCTIONING = "auctioning"
    AWARDED = "awarded"
    REVOKED = "revoked"
    COMPLETED = "completed"
    VETOED = "vetoed"
    FAILED = "failed"


class Coordinates(BaseModel):
    lat: float
    lon: float


class Warehouse(BaseModel):
    id: str
    name: str
    area: str
    lat: float
    lon: float
    inventory: dict[str, int]
    max_capacity: int
    handling_cost_per_unit: float
    loading_eta_minutes: float
    local_risk: float = Field(ge=0.0, le=1.0)
    active: bool = True


class Vehicle(BaseModel):
    id: str
    name: str
    vehicle_type: str
    lat: float
    lon: float
    capacity: int
    speed_kmh: float
    cost_per_km: float
    terrain_rating: float = Field(
        ge=0.0,
        le=1.0,
        description="Higher values mean better resilience to flooded/damaged routes.",
    )
    status: Literal["available", "dispatched", "maintenance", "broken_down"] = "available"


class Shelter(BaseModel):
    id: str
    name: str
    area: str
    lat: float
    lon: float
    population: int
    vulnerability_risk: float = Field(ge=0.0, le=1.0)
    priority: PriorityLevel = PriorityLevel.HIGH
    active_demand: dict[str, int] = Field(default_factory=dict)


class HazardZone(BaseModel):
    id: str
    name: str
    lat: float
    lon: float
    radius_km: float
    severity: float = Field(ge=0.0, le=1.0)


class ReliefJobCreate(BaseModel):
    job_id: str | None = Field(default=None, min_length=3, max_length=64)
    shelter_id: str
    supply_type: SupplyType
    quantity: int = Field(gt=0, le=10000)
    priority: PriorityLevel = PriorityLevel.HIGH
    risk_threshold: float | None = Field(default=None, ge=0.0, le=1.0)
    route_hazard_multiplier: float = Field(default=1.0, ge=0.0, le=3.0)
    max_perishable_eta_minutes: float | None = Field(default=None, gt=0.0, le=600.0)


class ReliefJob(BaseModel):
    id: str = Field(default_factory=lambda: f"job-{uuid4().hex[:10]}")
    shelter_id: str
    supply_type: SupplyType
    quantity: int
    priority: PriorityLevel = PriorityLevel.HIGH
    risk_threshold: float = Field(default=0.65, ge=0.0, le=1.0)
    route_hazard_multiplier: float = 1.0
    max_perishable_eta_minutes: float = 60.0
    status: JobStatus = JobStatus.PENDING
    created_at: str = Field(
        default_factory=lambda: datetime.now(timezone.utc).isoformat()
    )


class WarehouseBid(BaseModel):
    job_id: str
    warehouse_id: str
    warehouse_name: str
    eligible: bool
    reason: str | None = None
    cost: float = 0.0
    eta_minutes: float = 0.0
    risk: float = Field(default=0.0, ge=0.0, le=1.0)
    capacity: int = 0


class VehicleBid(BaseModel):
    job_id: str
    vehicle_id: str
    vehicle_name: str
    vehicle_type: str
    warehouse_id: str | None = None
    eligible: bool
    reason: str | None = None
    cost: float = 0.0
    eta_minutes: float = 0.0
    risk: float = Field(default=0.0, ge=0.0, le=1.0)
    capacity: int = 0
    distance_km: float = 0.0
    weather_hazard_score: float = 0.0
    route_geometry: list[list[float]] = Field(default_factory=list)
    route_fallback: bool = False


class CombinedBid(BaseModel):
    combination_id: str
    job_id: str
    warehouse_id: str
    warehouse_name: str
    vehicle_id: str
    vehicle_name: str
    vehicle_type: str
    total_cost: float
    total_eta_minutes: float
    route_risk: float = Field(ge=0.0, le=1.0)
    effective_capacity: int
    score: float = Field(description="Lower score is better (weighted normalized cost/ETA/risk/capacity).")
    distance_km: float
    route_geometry: list[list[float]] = Field(default_factory=list)
    route_fallback: bool = False
    weather_hazard_score: float = 0.0


class SkepticReview(BaseModel):
    review_id: str = Field(default_factory=lambda: f"rev-{uuid4().hex[:10]}")
    job_id: str
    combination_id: str
    warehouse_id: str
    vehicle_id: str
    route_risk: float
    risk_threshold: float
    vetoed: bool
    reason_code: str = "APPROVED"
    evidence: dict[str, Any] = Field(default_factory=dict)
    explanation: str = ""
    source: Literal["gemini", "fallback"] = "fallback"
    reason: str
    reviewed_at: str = Field(
        default_factory=lambda: datetime.now(timezone.utc).isoformat()
    )


class AuctionResult(BaseModel):
    job_id: str
    status: JobStatus
    awarded_combination: CombinedBid | None = None
    warehouse_bids: list[WarehouseBid] = Field(default_factory=list)
    vehicle_bids: list[VehicleBid] = Field(default_factory=list)
    ranked_combinations: list[CombinedBid] = Field(default_factory=list)
    skeptic_reviews: list[SkepticReview] = Field(default_factory=list)
    replan_count: int = 0
    replan_time_ms: float | None = None
    summary: str = ""
    completed_at: str = Field(
        default_factory=lambda: datetime.now(timezone.utc).isoformat()
    )


class RoadFloodChaosRequest(BaseModel):
    lat: float = Field(ge=-90.0, le=90.0)
    lng: float = Field(
        ge=-180.0,
        le=180.0,
        validation_alias=AliasChoices("lng", "lon"),
    )
    radius_km: float = Field(
        gt=0.0,
        le=50.0,
        validation_alias=AliasChoices("radius_km", "radius"),
    )
    severity: float = Field(ge=0.0, le=1.0)
    name: str | None = None


class WarehouseDepletedChaosRequest(BaseModel):
    supply_type: SupplyType | None = None


class WeatherAssessment(BaseModel):
    location_id: str
    lat: float
    lon: float
    rainfall_mm: float
    wind_speed_kmh: float
    temperature_c: float
    weather_hazard_score: float = Field(ge=0.0, le=1.0)
    from_cache: bool = False
    fallback: bool = False
    assessed_at: str = Field(
        default_factory=lambda: datetime.now(timezone.utc).isoformat()
    )


class RouteLeg(BaseModel):
    job_id: str
    warehouse_id: str
    vehicle_id: str | None = None
    shelter_id: str
    leg_type: Literal["pickup_to_shelter", "vehicle_to_pickup"] = "pickup_to_shelter"
    distance_km: float
    duration_minutes: float
    geometry: list[list[float]] = Field(
        default_factory=list,
        description="Polyline coordinates as [[lat, lon], ...]",
    )
    from_cache: bool = False
    fallback: bool = False
    created_at: str = Field(
        default_factory=lambda: datetime.now(timezone.utc).isoformat()
    )


class TimelineEvent(BaseModel):
    event_id: str
    job_id: str
    sequence: int
    event_type: str
    agent: str
    timestamp: str
    why: str
    payload: dict[str, Any] = Field(default_factory=dict)


class IntakeRequest(BaseModel):
    text: str = Field(min_length=3, max_length=1000)
    risk_threshold: float | None = Field(default=None, ge=0.0, le=1.0)


class IntakeParsedJob(BaseModel):
    shelter_id: str
    supply_type: SupplyType
    quantity: int = Field(gt=0, le=10000)
    people_count: int | None = None
    priority: PriorityLevel = PriorityLevel.HIGH
    parser_mode: Literal["gemini", "regex_fallback"] = "regex_fallback"
    source: Literal["gemini", "fallback"] = "fallback"
    rationale: str = ""


class IntakeResponse(BaseModel):
    parsed: IntakeParsedJob
    auction: AuctionResult


class BenchmarkRequest(BaseModel):
    num_jobs: int = Field(default=6, ge=1, le=20)
    chaos_probability: float = Field(default=0.35, ge=0.0, le=1.0)
    seed: int = Field(default=42)


class BenchmarkMetrics(BaseModel):
    strategy: Literal["swarm", "naive_nearest"]
    total_jobs: int
    awarded_jobs: int
    failed_jobs: int
    chaos_events_triggered: int
    average_dispatch_time_ms: float
    average_replan_time_ms: float
    safe_route_percentage: float
    failure_rate: float
    average_delivery_eta_minutes: float


class BenchmarkResult(BaseModel):
    benchmark_id: str = Field(default_factory=lambda: f"bench-{uuid4().hex[:10]}")
    num_jobs: int
    chaos_probability: float
    seed: int
    swarm: BenchmarkMetrics
    naive: BenchmarkMetrics
    created_at: str = Field(
        default_factory=lambda: datetime.now(timezone.utc).isoformat()
    )


class DriverMessage(BaseModel):
    message_id: str = Field(default_factory=lambda: f"msg-{uuid4().hex[:10]}")
    vehicle_id: str
    job_id: str | None = None
    direction: Literal["outbound", "inbound"]
    channel: Literal["sms_simulator", "telegram"] = "sms_simulator"
    text: str
    status: Literal["pending", "accepted", "declined", "timed_out", "reported"] = "pending"
    lat: float | None = None
    lng: float | None = None
    created_at: str = Field(
        default_factory=lambda: datetime.now(timezone.utc).isoformat()
    )


class SimInboxRequest(BaseModel):
    message: str = Field(min_length=1, max_length=500)
    lat: float | None = Field(default=None, ge=-90.0, le=90.0)
    lng: float | None = Field(
        default=None,
        ge=-180.0,
        le=180.0,
        validation_alias=AliasChoices("lng", "lon"),
    )


class SimInboxResponse(BaseModel):
    vehicle_id: str
    action: Literal["accepted", "declined", "blocked_road_chaos", "ignored"]
    job_id: str | None = None
    message: str
    reauction: AuctionResult | None = None
    chaos_result: ChaosInjectionResult | None = None


class DemoRunRequest(BaseModel):
    step_delay_seconds: float = Field(default=0.25, ge=0.0, le=5.0)


class DemoRunResult(BaseModel):
    status: Literal["completed"] = "completed"
    job_id: str
    veto_demo_job_id: str
    initial_award: AuctionResult
    chaos_result: ChaosInjectionResult
    veto_job_result: AuctionResult
    events_emitted: int


class ChaosInjectionResult(BaseModel):
    chaos_type: Literal["road_flood", "vehicle_breakdown", "warehouse_depleted"]
    target_id: str
    details: dict[str, Any] = Field(default_factory=dict)
    affected_job_ids: list[str] = Field(default_factory=list)
    reauctions: list[AuctionResult] = Field(default_factory=list)
    replan_times_ms: dict[str, float] = Field(default_factory=dict)


class AuctionEvent(BaseModel):
    event_id: str = Field(default_factory=lambda: f"evt-{uuid4().hex[:10]}")
    job_id: str
    sequence: int
    event_type: str
    agent: str
    timestamp: str = Field(
        default_factory=lambda: datetime.now(timezone.utc).isoformat()
    )
    payload: dict[str, Any] = Field(default_factory=dict)
