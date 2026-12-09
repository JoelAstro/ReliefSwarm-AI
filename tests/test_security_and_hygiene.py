"""Security, CORS, admin token protection, and SQLite persistence tests."""

from __future__ import annotations

from pathlib import Path

from fastapi.testclient import TestClient

from app.main import create_app


def test_admin_token_protects_reset_chaos_and_demo(tmp_path: Path) -> None:
    secured_app = create_app(
        db_path=str(tmp_path / "secured.db"),
        admin_token="super-secret-admin-token",
        cors_origins=["http://127.0.0.1:5173", "https://demo.example.com"],
    )
    with TestClient(secured_app) as client:
        # Public endpoints remain accessible without admin token
        assert client.get("/health").status_code == 200
        job_resp = client.post(
            "/jobs",
            json={
                "job_id": "job-sec-1",
                "shelter_id": "sh-secbad",
                "supply_type": "medical",
                "quantity": 100,
            },
        )
        assert job_resp.status_code == 201

        # Protected endpoints reject missing or wrong X-Admin-Token
        protected_calls = [
            ("POST", "/reset", None),
            (
                "POST",
                "/chaos/road-flood",
                {"lat": 17.4, "lng": 78.5, "radius_km": 2.0, "severity": 0.8},
            ),
            ("POST", "/chaos/vehicle-breakdown/veh-1", None),
            ("POST", "/chaos/warehouse-depleted/wh-uppal", None),
            ("POST", "/demo/run", {"step_delay_seconds": 0.0}),
        ]
        for method, path, body in protected_calls:
            r_missing = client.request(method, path, json=body)
            assert r_missing.status_code == 401
            r_wrong = client.request(
                method,
                path,
                json=body,
                headers={"X-Admin-Token": "wrong-token"},
            )
            assert r_wrong.status_code == 401

        # Valid token succeeds
        headers = {"X-Admin-Token": "super-secret-admin-token"}
        assert client.post("/reset", headers=headers).status_code == 200
        assert (
            client.post(
                "/chaos/road-flood",
                json={"lat": 17.4, "lng": 78.5, "radius_km": 2.0, "severity": 0.8},
                headers=headers,
            ).status_code
            == 200
        )
        assert (
            client.post("/chaos/vehicle-breakdown/veh-8", headers=headers).status_code
            == 200
        )
        assert (
            client.post("/chaos/warehouse-depleted/wh-uppal", headers=headers).status_code
            == 200
        )
        assert (
            client.post(
                "/demo/run", json={"step_delay_seconds": 0.0}, headers=headers
            ).status_code
            == 200
        )


def test_cors_origins_configurable(tmp_path: Path) -> None:
    app = create_app(
        db_path=str(tmp_path / "cors.db"),
        cors_origins=["https://allowed-ui.example.com"],
    )
    with TestClient(app) as client:
        allowed = client.get(
            "/health", headers={"Origin": "https://allowed-ui.example.com"}
        )
        assert allowed.status_code == 200
        assert (
            allowed.headers.get("access-control-allow-origin")
            == "https://allowed-ui.example.com"
        )

        disallowed = client.get(
            "/health", headers={"Origin": "https://evil.example.com"}
        )
        assert disallowed.status_code == 200
        assert disallowed.headers.get("access-control-allow-origin") is None


def test_sqlite_state_persists_across_app_restarts(tmp_path: Path) -> None:
    db_file = str(tmp_path / "volume" / "relief_state.db")

    app1 = create_app(db_path=db_file, driver_reply_timeout_seconds=0.0)
    with TestClient(app1) as c1:
        r = c1.post(
            "/jobs",
            json={
                "job_id": "job-persist-1",
                "shelter_id": "sh-madhapur",
                "supply_type": "food_water",
                "quantity": 250,
            },
        )
        assert r.status_code == 201
        awarded_veh = r.json()["awarded_combination"]["vehicle_id"]

    # Simulate container/server restart reading from the same mounted SQLite path
    app2 = create_app(db_path=db_file, driver_reply_timeout_seconds=0.0)
    with TestClient(app2) as c2:
        fetched = c2.get("/jobs/job-persist-1")
        assert fetched.status_code == 200
        assert fetched.json()["awarded_combination"]["vehicle_id"] == awarded_veh
        vehicles = {v["id"]: v for v in c2.get("/vehicles").json()}
        assert vehicles[awarded_veh]["status"] == "dispatched"
