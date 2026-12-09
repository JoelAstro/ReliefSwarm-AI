r"""Live Gemini verification script for Relief Bazaar intake parsing and Skeptic explanations.

Usage:
    .\.venv\Scripts\python.exe scripts\live_check.py
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import sys
import tempfile

from dotenv import load_dotenv
from fastapi.testclient import TestClient

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from app.main import create_app


INTAKE_PROMPTS = [
    (
        "standard_english",
        "200 families at Charminar camp need water and rice, urgent",
    ),
    (
        "hinglish",
        "Amberpet Musi camp mein 150 parivar ke liye paani aur khana jaldi bhejo",
    ),
    (
        "typo_heavy",
        "urgnt medcal suplies neded at secunderabd camp for 120 peple",
    ),
]


def main() -> int:
    load_dotenv(PROJECT_ROOT / ".env")
    api_key = os.getenv("GOOGLE_API_KEY") or ""
    gemini_model = os.getenv("GEMINI_MODEL") or os.getenv("ADK_MODEL") or "gemini-2.5-flash"

    print(f"GOOGLE_API_KEY configured: {bool(api_key)}")
    print(f"GEMINI_MODEL: {gemini_model}")

    with tempfile.TemporaryDirectory() as tmpdir:
        app = create_app(
            db_path=str(Path(tmpdir) / "live_check.db"),
            risk_threshold=0.65,
            driver_reply_timeout_seconds=0.0,
        )
        with TestClient(app) as client:
            intake_sources: list[dict[str, str]] = []
            print("\n=== (a) POST /intake checks ===")
            for label, text in INTAKE_PROMPTS:
                resp = client.post("/intake", json={"text": text})
                resp.raise_for_status()
                body = resp.json()
                parsed = body["parsed"]
                print(f"\n[{label}] Input: {text}")
                print(json.dumps(parsed, indent=2))
                intake_sources.append(
                    {
                        "label": label,
                        "source": parsed["source"],
                        "reason": (
                            "Used live Gemini API"
                            if parsed["source"] == "gemini"
                            else (
                                "GOOGLE_API_KEY not set in environment/.env"
                                if not api_key
                                else "Gemini API call failed or returned invalid JSON"
                            )
                        ),
                    }
                )

            print("\n=== (b) Skeptic veto explanation check ===")
            client.post("/reset")
            veto_resp = client.post(
                "/jobs",
                json={
                    "job_id": "live-check-veto",
                    "shelter_id": "sh-musi-east",
                    "supply_type": "food_water",
                    "quantity": 900,
                    "priority": "critical",
                    "risk_threshold": 0.65,
                },
            )
            veto_resp.raise_for_status()
            veto_body = veto_resp.json()
            vetoes = [r for r in veto_body["skeptic_reviews"] if r["vetoed"]]
            for idx, v in enumerate(vetoes, start=1):
                print(
                    f"\n[veto #{idx}] combo={v['combination_id']} "
                    f"reason_code={v['reason_code']} source={v['source']}"
                )
                print(f"Explanation: {v['explanation']}")

            gemini_intake = sum(1 for s in intake_sources if s["source"] == "gemini")
            fallback_intake = len(intake_sources) - gemini_intake
            gemini_veto = sum(1 for v in vetoes if v["source"] == "gemini")
            fallback_veto = len(vetoes) - gemini_veto

            print("\n=== (c) Summary ===")
            print(f"Intake: {gemini_intake} gemini, {fallback_intake} fallback")
            for item in intake_sources:
                print(f"  - {item['label']}: {item['source']} ({item['reason']})")
            print(f"Skeptic vetoes: {gemini_veto} gemini, {fallback_veto} fallback")
            if not api_key:
                print(
                    "Note: All calls used deterministic fallbacks because GOOGLE_API_KEY is not set."
                )
            return 0 if (gemini_intake == len(INTAKE_PROMPTS) and gemini_veto > 0) else 1


if __name__ == "__main__":
    raise SystemExit(main())
