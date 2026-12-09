"""Integration tests for FastAPI REST endpoints and live WebSocket JSON event streaming."""

from __future__ import annotations

from fastapi.testclient import TestClient

from app.models import ReliefJobCreate


def test_rest_endpoints_and_seed_queries(app) -> None:
    with TestClient(app) as client:
        health = client.get("/health")
        assert health.status_code == 200
        assert health.json()["summary"] == {
            "warehouses": 4,
            "vehicles_total": 8,
            "vehicles_available": 8,
            "shelters": 6,
            "jobs": 0,
        }

        assert len(client.get("/warehouses").json()) == 4
        assert len(client.get("/vehicles").json()) == 8
        assert len(client.get("/shelters").json()) == 6
        assert len(client.get("/hazards").json()) >= 3

        missing = client.post(
            "/jobs",
            json={
                "shelter_id": "sh-nonexistent",
                "supply_type": "food_water",
                "quantity": 100,
            },
        )
        assert missing.status_code == 404


def test_websocket_streams_every_contract_net_step(app) -> None:
    with TestClient(app) as client:
        with client.websocket_connect("/ws/events") as ws:
            # Trigger an auction via REST from a background call?
            # TestClient runs the ASGI portal; calling orchestrator via client.post works
            # while the websocket is open if run in a thread, or we can run POST first?
            # Wait: TestClient.post blocks on its own call while websocket is connected in
            # another thread cleanly! Let's run POST /jobs in a worker thread while reading WS.
            import concurrent.futures

            payload = ReliefJobCreate(
                shelter_id="sh-musi-east",
                supply_type="food_water",
                quantity=700,
                priority="critical",
                risk_threshold=0.65,
            ).model_dump(mode="json")

            with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
                fut = pool.submit(lambda: client.post("/jobs", json=payload))

                received_events = []
                while True:
                    msg = ws.receive_json()
                    received_events.append(msg)
                    if msg["event_type"] in {"AUCTION_AWARDED", "AUCTION_FAILED"}:
                        break

                post_resp = fut.result(timeout=15)

        assert post_resp.status_code == 201
        job_result = post_resp.json()
        job_id = job_result["job_id"]
        assert job_result["status"] == "awarded"

        event_types = [e["event_type"] for e in received_events]
        assert event_types[0] == "AUCTION_STARTED"
        assert event_types[1] == "CFP_BROADCAST"
        assert "WAREHOUSE_BID_SUBMITTED" in event_types
        assert "VEHICLE_BID_SUBMITTED" in event_types
        assert "BIDS_EVALUATED" in event_types
        assert "AWARD_PROPOSED" in event_types
        assert "SKEPTIC_VETO" in event_types
        assert "SKEPTIC_APPROVED" in event_types
        assert event_types[-1] == "AUCTION_AWARDED"
        assert all(e["job_id"] == job_id for e in received_events)

        # Verify persisted events & job result endpoints match
        persisted_events = client.get(f"/events?job_id={job_id}").json()
        assert len(persisted_events) == len(received_events)

        fetched_job = client.get(f"/jobs/{job_id}").json()
        assert fetched_job["awarded_combination"]["vehicle_id"] == job_result["awarded_combination"]["vehicle_id"]

        reviews = client.get(f"/jobs/{job_id}/reviews").json()
        assert len(reviews) >= 2
        assert any(r["vetoed"] for r in reviews)
        assert any(not r["vetoed"] for r in reviews)

        reset_resp = client.post("/reset")
        assert reset_resp.status_code == 200
        assert reset_resp.json()["summary"]["vehicles_available"] == 8


def test_job_scoped_websocket_and_duplicate_job_id(app) -> None:
    import concurrent.futures

    with TestClient(app) as client:
        target_job_id = "job-hyderabad-ws-scoped"
        with client.websocket_connect(f"/ws/events/{target_job_id}") as ws:
            payload = ReliefJobCreate(
                job_id=target_job_id,
                shelter_id="sh-secbad",
                supply_type="shelter_kits",
                quantity=200,
                priority="high",
            ).model_dump(mode="json")

            with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
                fut = pool.submit(lambda: client.post("/jobs", json=payload))
                scoped_events = []
                while True:
                    msg = ws.receive_json()
                    scoped_events.append(msg)
                    if msg["event_type"] in {"AUCTION_AWARDED", "AUCTION_FAILED"}:
                        break
                post_resp = fut.result(timeout=15)

        assert post_resp.status_code == 201
        assert post_resp.json()["job_id"] == target_job_id
        assert len(scoped_events) > 5
        assert all(e["job_id"] == target_job_id for e in scoped_events)

        dup_resp = client.post("/jobs", json=payload)
        assert dup_resp.status_code == 409
