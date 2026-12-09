"""Tests for the scripted POST /demo/run endpoint."""

from __future__ import annotations

from fastapi.testclient import TestClient


def test_demo_run_executes_award_chaos_reauction_and_veto(app) -> None:
    with TestClient(app) as client:
        resp = client.post("/demo/run", json={"step_delay_seconds": 0.0})
        assert resp.status_code == 200
        data = resp.json()

        assert data["status"] == "completed"
        assert data["job_id"] == "demo-job-secbad"
        assert data["veto_demo_job_id"] == "demo-job-musi-veto"
        assert data["initial_award"]["status"] == "awarded"

        # Chaos flood triggered automatic re-auction on the first demo job
        assert data["chaos_result"]["chaos_type"] == "road_flood"
        assert "demo-job-secbad" in data["chaos_result"]["affected_job_ids"]
        assert data["chaos_result"]["reauctions"][0]["replan_count"] == 1

        # Second demo job triggered at least one Skeptic veto before resilient award
        veto_job = data["veto_job_result"]
        assert veto_job["status"] == "awarded"
        assert any(r["vetoed"] for r in veto_job["skeptic_reviews"])
        assert any(not r["vetoed"] for r in veto_job["skeptic_reviews"])
        assert data["events_emitted"] > 20

        # Repeat after reset must remain identical without session collisions
        assert client.post("/reset").status_code == 200
        resp2 = client.post("/demo/run", json={"step_delay_seconds": 0.0})
        assert resp2.status_code == 200
        assert resp2.json()["events_emitted"] == data["events_emitted"]
