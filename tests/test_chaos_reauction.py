"""Tests for ChaosAgent and automatic Coordinator re-auction flows."""

from __future__ import annotations

import concurrent.futures

from fastapi.testclient import TestClient

from app.models import ReliefJobCreate


def test_chaos_road_flood_revokes_and_reauctions_over_websocket(app) -> None:
    with TestClient(app) as client:
        # 1. Run initial auction for Secunderabad shelter
        job_resp = client.post(
            "/jobs",
            json=ReliefJobCreate(
                job_id="job-chaos-flood-1",
                shelter_id="sh-secbad",
                supply_type="medical",
                quantity=200,
                priority="high",
                risk_threshold=0.65,
            ).model_dump(mode="json"),
        )
        assert job_resp.status_code == 201
        initial = job_resp.json()
        assert initial["status"] == "awarded"
        orig_award = initial["awarded_combination"]

        warehouses = {w["id"]: w for w in client.get("/warehouses").json()}
        shelters = {s["id"]: s for s in client.get("/shelters").json()}
        wh = warehouses[orig_award["warehouse_id"]]
        sh = shelters["sh-secbad"]

        # Midpoint along the awarded warehouse -> shelter delivery corridor
        mid_lat = (wh["lat"] + sh["lat"]) / 2.0
        mid_lng = (wh["lon"] + sh["lon"]) / 2.0

        # 2. First verify an unrelated distant flood does NOT affect this job
        distant_resp = client.post(
            "/chaos/road-flood",
            json={
                "lat": 17.2000,
                "lng": 78.2200,
                "radius_km": 1.5,
                "severity": 0.90,
                "name": "Distant Outer Flood",
            },
        )
        assert distant_resp.status_code == 200
        assert distant_resp.json()["affected_job_ids"] == []

        # 3. Connect WebSocket for this job and inject a flood right on the awarded route
        with client.websocket_connect("/ws/events/job-chaos-flood-1") as ws:
            with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
                fut = pool.submit(
                    lambda: client.post(
                        "/chaos/road-flood",
                        json={
                            "lat": mid_lat,
                            "lng": mid_lng,
                            "radius_km": 6.0,
                            "severity": 0.98,
                            "name": "Secunderabad Corridor Flash Flood",
                        },
                    )
                )
                ws_events = []
                while True:
                    msg = ws.receive_json()
                    ws_events.append(msg)
                    if msg["event_type"] in {"AUCTION_AWARDED", "AUCTION_FAILED"}:
                        break
                chaos_resp = fut.result(timeout=15)

        assert chaos_resp.status_code == 200
        chaos_data = chaos_resp.json()
        assert chaos_data["chaos_type"] == "road_flood"
        assert chaos_data["affected_job_ids"] == ["job-chaos-flood-1"]
        assert chaos_data["replan_times_ms"]["job-chaos-flood-1"] > 0

        reauction = chaos_data["reauctions"][0]
        assert reauction["job_id"] == "job-chaos-flood-1"
        assert reauction["replan_count"] == 1
        assert reauction["replan_time_ms"] > 0
        assert reauction["status"] == "awarded"
        assert reauction["awarded_combination"]["route_risk"] <= 0.65

        ws_types = [e["event_type"] for e in ws_events]
        assert ws_types[0] == "CHAOS_INJECTED"
        assert ws_types[1] == "AWARD_REVOKED"
        assert ws_types[2] == "REAUCTION_STARTED"
        assert "CFP_BROADCAST" in ws_types
        assert ws_types[-1] == "AUCTION_AWARDED"


def test_chaos_vehicle_breakdown_releases_stock_and_picks_new_vehicle(app) -> None:
    with TestClient(app) as client:
        warehouses_initial = {
            w["id"]: w["inventory"]["food_water"]
            for w in client.get("/warehouses").json()
        }

        job_resp = client.post(
            "/jobs",
            json={
                "job_id": "job-chaos-veh-1",
                "shelter_id": "sh-madhapur",
                "supply_type": "food_water",
                "quantity": 400,
                "priority": "high",
            },
        )
        assert job_resp.status_code == 201
        orig_award = job_resp.json()["awarded_combination"]
        broken_vehicle_id = orig_award["vehicle_id"]
        orig_wh_id = orig_award["warehouse_id"]

        chaos_resp = client.post(f"/chaos/vehicle-breakdown/{broken_vehicle_id}")
        assert chaos_resp.status_code == 200
        chaos_data = chaos_resp.json()

        assert chaos_data["chaos_type"] == "vehicle_breakdown"
        assert chaos_data["target_id"] == broken_vehicle_id
        assert chaos_data["affected_job_ids"] == ["job-chaos-veh-1"]
        assert chaos_data["replan_times_ms"]["job-chaos-veh-1"] > 0

        reauction = chaos_data["reauctions"][0]
        assert reauction["status"] == "awarded"
        assert reauction["replan_count"] == 1
        assert reauction["replan_time_ms"] > 0
        new_award = reauction["awarded_combination"]
        assert new_award["vehicle_id"] != broken_vehicle_id

        # Broken vehicle must stay broken_down; no double-deduction of warehouse inventory
        vehicles_after = {v["id"]: v for v in client.get("/vehicles").json()}
        assert vehicles_after[broken_vehicle_id]["status"] == "broken_down"
        assert vehicles_after[new_award["vehicle_id"]]["status"] == "dispatched"

        warehouses_after = {
            w["id"]: w["inventory"]["food_water"]
            for w in client.get("/warehouses").json()
        }
        if new_award["warehouse_id"] == orig_wh_id:
            assert warehouses_after[orig_wh_id] == warehouses_initial[orig_wh_id] - 400
        else:
            assert warehouses_after[orig_wh_id] == warehouses_initial[orig_wh_id]
            assert (
                warehouses_after[new_award["warehouse_id"]]
                == warehouses_initial[new_award["warehouse_id"]] - 400
            )

        events = client.get("/events?job_id=job-chaos-veh-1").json()
        event_types = [e["event_type"] for e in events]
        assert "CHAOS_INJECTED" in event_types
        assert "AWARD_REVOKED" in event_types
        assert "REAUCTION_STARTED" in event_types
        assert event_types[-1] == "AUCTION_AWARDED"
        assert [e["sequence"] for e in events] == list(range(1, len(events) + 1))

        assert client.post("/chaos/vehicle-breakdown/veh-unknown").status_code == 404


def test_chaos_warehouse_depleted_releases_vehicle_and_reroutes(app) -> None:
    with TestClient(app) as client:
        job_resp = client.post(
            "/jobs",
            json={
                "job_id": "job-chaos-wh-1",
                "shelter_id": "sh-lbnagar",
                "supply_type": "shelter_kits",
                "quantity": 350,
                "priority": "medium",
            },
        )
        assert job_resp.status_code == 201
        orig_award = job_resp.json()["awarded_combination"]
        depleted_wh_id = orig_award["warehouse_id"]
        orig_vehicle_id = orig_award["vehicle_id"]

        chaos_resp = client.post(
            f"/chaos/warehouse-depleted/{depleted_wh_id}",
            json={"supply_type": "shelter_kits"},
        )
        assert chaos_resp.status_code == 200
        chaos_data = chaos_resp.json()

        assert chaos_data["chaos_type"] == "warehouse_depleted"
        assert chaos_data["target_id"] == depleted_wh_id
        assert chaos_data["affected_job_ids"] == ["job-chaos-wh-1"]
        assert chaos_data["replan_times_ms"]["job-chaos-wh-1"] > 0

        reauction = chaos_data["reauctions"][0]
        assert reauction["status"] == "awarded"
        assert reauction["replan_count"] == 1
        assert reauction["replan_time_ms"] > 0
        new_award = reauction["awarded_combination"]
        assert new_award["warehouse_id"] != depleted_wh_id

        # Depleted warehouse stays at 0 stock (not restored on revocation)
        warehouses_after = {w["id"]: w for w in client.get("/warehouses").json()}
        assert warehouses_after[depleted_wh_id]["inventory"]["shelter_kits"] == 0

        # Original vehicle was released cleanly (available or re-awarded to the new route)
        vehicles_after = {v["id"]: v for v in client.get("/vehicles").json()}
        if new_award["vehicle_id"] == orig_vehicle_id:
            assert vehicles_after[orig_vehicle_id]["status"] == "dispatched"
        else:
            assert vehicles_after[orig_vehicle_id]["status"] == "available"
            assert vehicles_after[new_award["vehicle_id"]]["status"] == "dispatched"

        events = client.get("/events?job_id=job-chaos-wh-1").json()
        event_types = [e["event_type"] for e in events]
        assert "CHAOS_INJECTED" in event_types
        assert "AWARD_REVOKED" in event_types
        assert "REAUCTION_STARTED" in event_types
        assert event_types[-1] == "AUCTION_AWARDED"

        assert client.post("/chaos/warehouse-depleted/wh-unknown").status_code == 404
