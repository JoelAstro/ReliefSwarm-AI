"""Unit and integration tests for smart SkepticAgent checks, IntakeAgent, and timeline."""

from __future__ import annotations

import json

from fastapi.testclient import TestClient
from google.adk.runners import Runner
from google.adk.sessions import InMemorySessionService
from google.genai import types
import pytest

from app.agents.coordinator import AuctionOrchestrator
from app.config import settings
from app.db import ReliefDatabase
from app.models import (
    CombinedBid,
    PriorityLevel,
    ReliefJob,
    ReliefJobCreate,
    SupplyType,
)


async def _run_single_skeptic_check(
    orchestrator: AuctionOrchestrator,
    *,
    job: ReliefJob,
    proposal: CombinedBid,
    risk_threshold: float = 0.65,
    max_perishable_eta_minutes: float = 60.0,
) -> dict:
    session_service = InMemorySessionService()
    session_id = f"skeptic_unit_{job.id}"
    await session_service.create_session(
        app_name=settings.app_name,
        user_id="tester",
        session_id=session_id,
        state={
            "job": job.model_dump(mode="json"),
            "proposed_combination": proposal.model_dump(mode="json"),
            "risk_threshold": risk_threshold,
            "max_perishable_eta_minutes": max_perishable_eta_minutes,
            "skeptic_reviews": [],
        },
    )
    runner = Runner(
        agent=orchestrator.skeptic_agent,
        app_name=settings.app_name,
        session_service=session_service,
    )
    async for _ in runner.run_async(
        user_id="tester",
        session_id=session_id,
        new_message=types.Content(role="user", parts=[types.Part(text="audit")]),
    ):
        pass
    s = await session_service.get_session(
        app_name=settings.app_name, user_id="tester", session_id=session_id
    )
    return s.state["last_skeptic_review"]


@pytest.mark.asyncio
async def test_skeptic_all_five_checks_and_gemini_explanation(
    db: ReliefDatabase, orchestrator: AuctionOrchestrator
) -> None:
    # Mock Gemini explanation generator
    orchestrator.skeptic_agent.gemini_explainer = (
        lambda prompt: "Gemini Audit: Dispatch verdict verified against numeric evidence."
    )

    # 1. Perishable ETA exceeded
    job_perish = ReliefJob(
        id="job-sk-perish",
        shelter_id="sh-secbad",
        supply_type=SupplyType.MEDICAL,
        quantity=100,
        priority=PriorityLevel.HIGH,
        max_perishable_eta_minutes=25.0,
    )
    await db.create_job(job_perish)
    rev_perish = await _run_single_skeptic_check(
        orchestrator,
        job=job_perish,
        proposal=CombinedBid(
            combination_id="wh-uppal__veh-2",
            job_id=job_perish.id,
            warehouse_id="wh-uppal",
            warehouse_name="Uppal Logistics Hub",
            vehicle_id="veh-2",
            vehicle_name="Rapid Medical Van Bravo",
            vehicle_type="medical_van",
            total_cost=300.0,
            total_eta_minutes=48.0,
            route_risk=0.10,
            effective_capacity=1200,
            score=0.1,
            distance_km=12.0,
        ),
        max_perishable_eta_minutes=25.0,
    )
    assert rev_perish["vetoed"] is True
    assert rev_perish["reason_code"] == "PERISHABLE_ETA_EXCEEDED"
    assert rev_perish["evidence"]["total_eta_minutes"] == 48.0
    assert rev_perish["source"] == "gemini"
    assert "Gemini Audit" in rev_perish["explanation"]

    # 2. Vehicle double-booking
    await db.set_vehicle_status("veh-4", "dispatched")
    job_db = ReliefJob(
        id="job-sk-double",
        shelter_id="sh-madhapur",
        supply_type=SupplyType.SHELTER_KITS,
        quantity=100,
    )
    await db.create_job(job_db)
    rev_double = await _run_single_skeptic_check(
        orchestrator,
        job=job_db,
        proposal=CombinedBid(
            combination_id="wh-gachibowli__veh-4",
            job_id=job_db.id,
            warehouse_id="wh-gachibowli",
            warehouse_name="Gachibowli Tech Supply Center",
            vehicle_id="veh-4",
            vehicle_name="Medium Cargo Carrier Delta",
            vehicle_type="cargo_van",
            total_cost=250.0,
            total_eta_minutes=18.0,
            route_risk=0.10,
            effective_capacity=3000,
            score=0.1,
            distance_km=5.0,
        ),
    )
    assert rev_double["vetoed"] is True
    assert rev_double["reason_code"] == "VEHICLE_DOUBLE_BOOKED"
    assert rev_double["evidence"]["vehicle_status"] == "dispatched"

    # 3. Vehicle capacity below shelter demand (veh-8 cap=800 < sh-oldcity demand=1200)
    # Also test Gemini failure falling back to deterministic template
    def failing_gemini(_prompt: str) -> str:
        raise RuntimeError("Gemini quota exceeded")

    orchestrator.skeptic_agent.gemini_explainer = failing_gemini

    job_cap = ReliefJob(
        id="job-sk-cap",
        shelter_id="sh-oldcity",
        supply_type=SupplyType.FOOD_WATER,
        quantity=400,
    )
    await db.create_job(job_cap)
    rev_cap = await _run_single_skeptic_check(
        orchestrator,
        job=job_cap,
        proposal=CombinedBid(
            combination_id="wh-uppal__veh-8",
            job_id=job_cap.id,
            warehouse_id="wh-uppal",
            warehouse_name="Uppal Logistics Hub",
            vehicle_id="veh-8",
            vehicle_name="Light Express Courier Hotel",
            vehicle_type="express_van",
            total_cost=200.0,
            total_eta_minutes=20.0,
            route_risk=0.20,
            effective_capacity=800,
            score=0.1,
            distance_km=10.0,
        ),
    )
    assert rev_cap["vetoed"] is True
    assert rev_cap["reason_code"] == "CAPACITY_BELOW_DEMAND"
    assert rev_cap["evidence"]["required_demand"] == 1200
    assert rev_cap["source"] == "fallback"
    assert "capacity (800)" in rev_cap["explanation"]

    # 4. Route geometry intersecting hazard zone
    job_geom = ReliefJob(
        id="job-sk-geom",
        shelter_id="sh-secbad",
        supply_type=SupplyType.SHELTER_KITS,
        quantity=100,
    )
    await db.create_job(job_geom)
    rev_geom = await _run_single_skeptic_check(
        orchestrator,
        job=job_geom,
        proposal=CombinedBid(
            combination_id="wh-kukatpally__veh-2",
            job_id=job_geom.id,
            warehouse_id="wh-kukatpally",
            warehouse_name="Kukatpally Relief Depot",
            vehicle_id="veh-2",
            vehicle_name="Rapid Medical Van Bravo",
            vehicle_type="medical_van",
            total_cost=200.0,
            total_eta_minutes=22.0,
            route_risk=0.30,
            effective_capacity=1200,
            score=0.1,
            distance_km=10.0,
            route_geometry=[
                [17.4849, 78.4138],
                [17.3900, 78.5150],  # Direct hit on hz-musi-flood center
                [17.4435, 78.4970],
            ],
        ),
    )
    assert rev_geom["vetoed"] is True
    assert rev_geom["reason_code"] == "HAZARD_ZONE_INTERSECTION"
    assert rev_geom["evidence"]["polyline_exposure"] >= 0.9

    # 5. Route risk exceeded
    job_risk = ReliefJob(
        id="job-sk-risk",
        shelter_id="sh-madhapur",
        supply_type=SupplyType.SHELTER_KITS,
        quantity=100,
    )
    await db.create_job(job_risk)
    rev_risk = await _run_single_skeptic_check(
        orchestrator,
        job=job_risk,
        proposal=CombinedBid(
            combination_id="wh-gachibowli__veh-6",
            job_id=job_risk.id,
            warehouse_id="wh-gachibowli",
            warehouse_name="Gachibowli Tech Supply Center",
            vehicle_id="veh-6",
            vehicle_name="High-Speed Utility Van Foxtrot",
            vehicle_type="utility_van",
            total_cost=200.0,
            total_eta_minutes=20.0,
            route_risk=0.78,
            effective_capacity=1500,
            score=0.1,
            distance_km=8.0,
        ),
        risk_threshold=0.65,
    )
    assert rev_risk["vetoed"] is True
    assert rev_risk["reason_code"] == "ROUTE_RISK_EXCEEDED"


@pytest.mark.asyncio
async def test_intake_agent_with_mocked_gemini_and_regex_fallback(
    orchestrator: AuctionOrchestrator,
) -> None:
    # 1. Mocked Gemini JSON response
    orchestrator.intake_agent.gemini_caller = lambda _prompt: json.dumps(
        {
            "shelter_id": "sh-oldcity",
            "supply_type": "food_water",
            "quantity": 400,
            "people_count": 200,
            "priority": "high",
            "rationale": "200 families at Charminar require urgent food and water.",
        }
    )
    gemini_parsed = await orchestrator.intake_agent.parse_text(
        "200 families at Charminar camp need water and rice, urgent"
    )
    assert gemini_parsed.parser_mode == "gemini"
    assert gemini_parsed.source == "gemini"
    assert gemini_parsed.shelter_id == "sh-oldcity"
    assert gemini_parsed.supply_type == SupplyType.FOOD_WATER
    assert gemini_parsed.quantity == 400
    assert gemini_parsed.priority == PriorityLevel.HIGH

    # 2. Gemini returns malformed text -> automatic regex fallback
    orchestrator.intake_agent.gemini_caller = lambda _prompt: "not valid json"
    fallback_parsed = await orchestrator.intake_agent.parse_text(
        "200 families at Charminar camp need water and rice, urgent"
    )
    assert fallback_parsed.parser_mode == "regex_fallback"
    assert fallback_parsed.source == "fallback"
    assert fallback_parsed.shelter_id == "sh-oldcity"
    assert fallback_parsed.supply_type == SupplyType.FOOD_WATER
    assert fallback_parsed.people_count == 200
    assert fallback_parsed.quantity == 400
    assert fallback_parsed.priority == PriorityLevel.HIGH

    # 3. Hinglish & typo-heavy fallback parsing
    hinglish_parsed = await orchestrator.intake_agent.parse_text(
        "Amberpet Musi camp mein 150 parivar ke liye paani aur khana jaldi bhejo"
    )
    assert hinglish_parsed.shelter_id == "sh-musi-east"
    assert hinglish_parsed.supply_type == SupplyType.FOOD_WATER
    assert hinglish_parsed.quantity == 300
    assert hinglish_parsed.priority == PriorityLevel.HIGH

    typo_parsed = await orchestrator.intake_agent.parse_text(
        "urgnt medcal suplies neded at secunderabd camp for 120 peple"
    )
    assert typo_parsed.shelter_id == "sh-secbad"
    assert typo_parsed.supply_type == SupplyType.MEDICAL
    assert typo_parsed.quantity == 120
    assert typo_parsed.priority == PriorityLevel.HIGH


def test_intake_and_timeline_endpoints(app) -> None:
    with TestClient(app) as client:
        resp = client.post(
            "/intake",
            json={
                "text": "200 families at Charminar camp need water and rice, urgent",
                "risk_threshold": 0.65,
            },
        )
        assert resp.status_code == 201
        data = resp.json()
        assert data["parsed"]["shelter_id"] == "sh-oldcity"
        assert data["parsed"]["supply_type"] == "food_water"
        assert data["auction"]["status"] == "awarded"

        job_id = data["auction"]["job_id"]
        tl_resp = client.get(f"/jobs/{job_id}/timeline")
        assert tl_resp.status_code == 200
        timeline = tl_resp.json()
        assert len(timeline) >= 10
        assert [item["sequence"] for item in timeline] == list(range(1, len(timeline) + 1))
        assert all(isinstance(item["why"], str) and len(item["why"]) > 10 for item in timeline)

        assert client.get("/jobs/job-missing/timeline").status_code == 404


@pytest.mark.asyncio
async def test_gemini_client_retries_on_429_and_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from types import SimpleNamespace
    from app.gemini_client import generate_gemini_text

    monkeypatch.setenv("GOOGLE_API_KEY", "test-dummy-key")
    monkeypatch.setenv("GEMINI_MODEL", "gemini-2.5-flash")

    attempts = 0

    class FakeModels:
        def generate_content(self, **_kwargs):
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                raise RuntimeError("429 RESOURCE_EXHAUSTED")
            if attempts == 2:
                raise TimeoutError("Request timed out")
            return SimpleNamespace(text="Recovered after retry")

    class FakeClient:
        def __init__(self, **_kwargs):
            self.models = FakeModels()

    monkeypatch.setattr("google.genai.Client", FakeClient)

    text, err = await generate_gemini_text(
        "test prompt", caller_name="test_retry", max_attempts=3, timeout_seconds=5.0
    )
    assert err is None
    assert text == "Recovered after retry"
    assert attempts == 3
