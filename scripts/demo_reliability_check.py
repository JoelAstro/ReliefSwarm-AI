"""Run POST /demo/run 10 times consecutively and verify 100% deterministic consistency."""

from __future__ import annotations

from pathlib import Path
import sys
import tempfile

from fastapi.testclient import TestClient
import httpx

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from app.main import create_app
from tests.conftest import _default_mock_handler


def main() -> int:
    mock_transport = httpx.MockTransport(_default_mock_handler)
    signatures: list[tuple] = []

    with tempfile.TemporaryDirectory() as tmpdir:
        app = create_app(
            db_path=str(Path(tmpdir) / "demo_reliability.db"),
            risk_threshold=0.65,
            driver_reply_timeout_seconds=0.0,
        )
        app.state.orchestrator.weather_agent.http_client_factory = (
            lambda: httpx.AsyncClient(transport=mock_transport)
        )
        app.state.orchestrator.route_agent.http_client_factory = (
            lambda: httpx.AsyncClient(transport=mock_transport)
        )

        with TestClient(app) as client:
            for i in range(1, 11):
                client.post("/reset").raise_for_status()
                resp = client.post("/demo/run", json={"step_delay_seconds": 0.0})
                resp.raise_for_status()
                d = resp.json()

                sig = (
                    d["status"],
                    d["initial_award"]["status"],
                    d["initial_award"]["awarded_combination"]["combination_id"],
                    d["chaos_result"]["affected_job_ids"],
                    d["chaos_result"]["reauctions"][0]["status"],
                    d["chaos_result"]["reauctions"][0]["awarded_combination"]["combination_id"],
                    d["veto_job_result"]["status"],
                    d["veto_job_result"]["awarded_combination"]["combination_id"],
                    [
                        (r["combination_id"], r["vetoed"], r["reason_code"])
                        for r in d["veto_job_result"]["skeptic_reviews"]
                    ],
                    d["events_emitted"],
                )
                signatures.append(sig)
                print(
                    f"Run {i:02d}/10: status={d['status']} "
                    f"init={d['initial_award']['awarded_combination']['combination_id']} -> "
                    f"reauction={d['chaos_result']['reauctions'][0]['awarded_combination']['combination_id']} | "
                    f"veto_winner={d['veto_job_result']['awarded_combination']['combination_id']} | "
                    f"events={d['events_emitted']}"
                )

    baseline = signatures[0]
    identical = sum(1 for s in signatures if s == baseline)
    print(f"\nIdentical runs: {identical} of 10")
    return 0 if identical == 10 else 1


if __name__ == "__main__":
    raise SystemExit(main())
