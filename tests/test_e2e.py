"""End-to-end integration test covering intake, auction, chaos flood, re-auction, Skeptic veto, and benchmark."""

from __future__ import annotations

from fastapi.testclient import TestClient


def test_full_relief_bazaar_end_to_end_story(app) -> None:
    with TestClient(app) as client:
        # 1. Free-text emergency intake -> auction -> award
        intake_resp = client.post(
            "/intake",
            json={
                "text": "250 units of medical supplies at Secunderabad Parade Ground camp, urgent",
                "risk_threshold": 0.65,
            },
        )
        assert intake_resp.status_code == 201
        intake_data = intake_resp.json()
        assert intake_data["parsed"]["shelter_id"] == "sh-secbad"
        assert intake_data["parsed"]["supply_type"] == "medical"
        assert intake_data["auction"]["status"] == "awarded"

        job_id = intake_data["auction"]["job_id"]
        first_award = intake_data["auction"]["awarded_combination"]
        assert first_award is not None

        # Verify routes were recorded for the intake job
        routes_resp = client.get(f"/routes/{job_id}")
        assert routes_resp.status_code == 200
        assert len(routes_resp.json()) >= 1

        # 2. Inject a chaos road flood right along the awarded corridor -> re-auction
        warehouses = {w["id"]: w for w in client.get("/warehouses").json()}
        shelters = {s["id"]: s for s in client.get("/shelters").json()}
        wh = warehouses[first_award["warehouse_id"]]
        sh = shelters["sh-secbad"]

        chaos_resp = client.post(
            "/chaos/road-flood",
            json={
                "lat": (wh["lat"] + sh["lat"]) / 2.0,
                "lng": (wh["lon"] + sh["lon"]) / 2.0,
                "radius_km": 6.0,
                "severity": 0.98,
                "name": "E2E Flash Flood",
            },
        )
        assert chaos_resp.status_code == 200
        chaos_data = chaos_resp.json()
        assert job_id in chaos_data["affected_job_ids"]
        reauction = chaos_data["reauctions"][0]
        assert reauction["status"] == "awarded"
        assert reauction["replan_count"] == 1
        assert reauction["replan_time_ms"] > 0

        # Verify timeline records the entire story with plain-language 'why' explanations
        tl_resp = client.get(f"/jobs/{job_id}/timeline")
        assert tl_resp.status_code == 200
        tl_types = [item["event_type"] for item in tl_resp.json()]
        assert "CHAOS_INJECTED" in tl_types
        assert "AWARD_REVOKED" in tl_types
        assert "REAUCTION_STARTED" in tl_types
        assert tl_types[-1] == "AUCTION_AWARDED"
        assert all(item["why"] for item in tl_resp.json())

        # 3. Trigger a Skeptic veto on flooded Musi River corridor before resilient award
        veto_resp = client.post(
            "/jobs",
            json={
                "job_id": "job-e2e-musi-veto",
                "shelter_id": "sh-musi-east",
                "supply_type": "food_water",
                "quantity": 900,
                "priority": "critical",
                "risk_threshold": 0.65,
            },
        )
        assert veto_resp.status_code == 201
        veto_data = veto_resp.json()
        assert veto_data["status"] == "awarded"
        vetoes = [r for r in veto_data["skeptic_reviews"] if r["vetoed"]]
        approvals = [r for r in veto_data["skeptic_reviews"] if not r["vetoed"]]
        assert len(vetoes) >= 1
        assert len(approvals) == 1
        assert vetoes[0]["reason_code"] in {
            "HAZARD_ZONE_INTERSECTION",
            "ROUTE_RISK_EXCEEDED",
        }
        assert vetoes[0]["explanation"]

        # 4. Run swarm vs. naive benchmark & verify latest persistence
        bench_resp = client.post(
            "/benchmark",
            json={"num_jobs": 4, "chaos_probability": 0.5, "seed": 77},
        )
        assert bench_resp.status_code == 200
        bench = bench_resp.json()
        assert bench["swarm"]["total_jobs"] == 4
        assert bench["naive"]["total_jobs"] == 4
        assert bench["swarm"]["safe_route_percentage"] >= bench["naive"]["safe_route_percentage"]

        latest_bench = client.get("/benchmark/latest")
        assert latest_bench.status_code == 200
        assert latest_bench.json()["benchmark_id"] == bench["benchmark_id"]
