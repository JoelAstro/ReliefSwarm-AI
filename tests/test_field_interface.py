"""Tests for FieldDispatchService SMS simulator: accept, decline, timeout, and blocked road."""

from __future__ import annotations

from pathlib import Path
import time

from fastapi.testclient import TestClient

from app.main import create_app


def test_driver_accept_flow(app) -> None:
    with TestClient(app) as client:
        job_resp = client.post(
            "/jobs",
            json={
                "job_id": "job-field-accept",
                "shelter_id": "sh-secbad",
                "supply_type": "medical",
                "quantity": 180,
            },
        )
        assert job_resp.status_code == 201
        award = job_resp.json()["awarded_combination"]
        veh_id = award["vehicle_id"]

        outbox = client.get(f"/sim/outbox/{veh_id}").json()
        assert len(outbox) == 1
        msg = outbox[0]
        assert msg["status"] == "pending"
        assert award["warehouse_name"] in msg["text"]
        assert "Secunderabad" in msg["text"]
        assert "180 medical" in msg["text"]
        assert "ETA:" in msg["text"]
        assert "Reply 1 to Accept or 2 to Decline" in msg["text"]

        inbox_resp = client.post(
            f"/sim/inbox/{veh_id}", json={"message": "1"}
        )
        assert inbox_resp.status_code == 200
        assert inbox_resp.json()["action"] == "accepted"

        outbox_after = client.get(f"/sim/outbox/{veh_id}").json()
        assert outbox_after[0]["status"] == "accepted"

        events = client.get("/events?job_id=job-field-accept").json()
        event_types = [e["event_type"] for e in events]
        assert "AUCTION_AWARDED" in event_types
        assert "DRIVER_ACCEPTED" in event_types


def test_driver_decline_triggers_reauction(app) -> None:
    with TestClient(app) as client:
        job_resp = client.post(
            "/jobs",
            json={
                "job_id": "job-field-decline",
                "shelter_id": "sh-madhapur",
                "supply_type": "food_water",
                "quantity": 300,
            },
        )
        assert job_resp.status_code == 201
        orig_veh_id = job_resp.json()["awarded_combination"]["vehicle_id"]

        decline_resp = client.post(
            f"/sim/inbox/{orig_veh_id}", json={"message": "2"}
        )
        assert decline_resp.status_code == 200
        data = decline_resp.json()
        assert data["action"] == "declined"
        assert data["reauction"] is not None
        assert data["reauction"]["status"] == "awarded"
        new_veh_id = data["reauction"]["awarded_combination"]["vehicle_id"]
        assert new_veh_id != orig_veh_id

        events = client.get("/events?job_id=job-field-decline").json()
        event_types = [e["event_type"] for e in events]
        assert "DRIVER_DECLINED" in event_types
        assert "AWARD_REVOKED" in event_types
        assert "REAUCTION_STARTED" in event_types
        assert event_types[-1] == "AUCTION_AWARDED"


def test_driver_timeout_triggers_reauction(tmp_path: Path) -> None:
    fast_timeout_app = create_app(
        db_path=str(tmp_path / "timeout_field.db"),
        risk_threshold=0.65,
        driver_reply_timeout_seconds=0.2,
    )
    with TestClient(fast_timeout_app) as client:
        job_resp = client.post(
            "/jobs",
            json={
                "job_id": "job-field-timeout",
                "shelter_id": "sh-lbnagar",
                "supply_type": "shelter_kits",
                "quantity": 250,
            },
        )
        assert job_resp.status_code == 201
        orig_veh_id = job_resp.json()["awarded_combination"]["vehicle_id"]

        # Wait until timeout fires and re-auction completes
        deadline = time.time() + 5.0
        reauctioned = None
        while time.time() < deadline:
            res = client.get("/jobs/job-field-timeout").json()
            if res["replan_count"] >= 1 and res["status"] == "awarded":
                reauctioned = res
                break
            time.sleep(0.1)

        assert reauctioned is not None
        assert reauctioned["awarded_combination"]["vehicle_id"] != orig_veh_id

        events = client.get("/events?job_id=job-field-timeout").json()
        event_types = [e["event_type"] for e in events]
        assert "DRIVER_TIMEOUT" in event_types
        assert "AWARD_REVOKED" in event_types
        assert "REAUCTION_STARTED" in event_types


def test_driver_blocked_road_injects_chaos_and_reauctions(app) -> None:
    with TestClient(app) as client:
        job_resp = client.post(
            "/jobs",
            json={
                "job_id": "job-field-blocked",
                "shelter_id": "sh-secbad",
                "supply_type": "food_water",
                "quantity": 300,
            },
        )
        assert job_resp.status_code == 201
        award = job_resp.json()["awarded_combination"]
        veh_id = award["vehicle_id"]
        warehouses = {w["id"]: w for w in client.get("/warehouses").json()}
        shelters = {s["id"]: s for s in client.get("/shelters").json()}
        wh = warehouses[award["warehouse_id"]]
        sh = shelters["sh-secbad"]

        # Driver reports road blocked with coordinates along delivery corridor
        blocked_resp = client.post(
            f"/sim/inbox/{veh_id}",
            json={
                "message": "blocked",
                "lat": (wh["lat"] + sh["lat"]) / 2.0,
                "lng": (wh["lon"] + sh["lon"]) / 2.0,
            },
        )
        assert blocked_resp.status_code == 200
        body = blocked_resp.json()
        assert body["action"] == "blocked_road_chaos"
        assert body["chaos_result"]["chaos_type"] == "road_flood"
        assert "job-field-blocked" in body["chaos_result"]["affected_job_ids"]

        events = client.get("/events?job_id=job-field-blocked").json()
        event_types = [e["event_type"] for e in events]
        assert "CHAOS_INJECTED" in event_types
        assert "AWARD_REVOKED" in event_types
        assert "REAUCTION_STARTED" in event_types
