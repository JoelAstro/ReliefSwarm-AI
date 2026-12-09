# Relief Bazaar — Multi-Agent Disaster Relief System (Hyderabad)

**Relief Bazaar** is a multi-agent disaster relief dispatch backend and interactive control-room dashboard for Hyderabad built with **FastAPI**, **Google ADK**, **SQLite**, **WebSockets**, **React + Vite + Leaflet**, and **OpenStreetMap**.

## Architecture

```mermaid
flowchart LR
    User["Operator / Free-Text Intake"] --> Intake["IntakeAgent (Gemini / Regex)"]
    Intake --> Coord["CoordinatorAgent (Contract Net)"]
    Coord -->|CFP_BROADCAST| WH["4x WarehouseAgents"]
    Coord -->|CFP_BROADCAST| Weather["WeatherAgent (Open-Meteo + 30m SQLite Cache)"]
    Coord -->|CFP_BROADCAST| Route["RouteAgent (OSRM + 24h SQLite Cache / Haversine)"]
    WH --> Veh["8x VehicleAgents"]
    Weather --> Veh
    Route --> Veh
    Veh -->|Ranked Bids| Coord
    Coord -->|AWARD_PROPOSED| Skeptic["SkepticAgent (5 Safety Checks + Gemini/Template)"]
    Skeptic -->|SKEPTIC_VETO| Coord
    Skeptic -->|SKEPTIC_APPROVED| Award["SQLite Award + WebSocket Stream + Field Dispatch"]
    Chaos["ChaosAgent (Flood / Breakdown / Depletion)"] -->|CHAOS_INJECTED| Coord
    Field["Telegram Bot / SMS Simulator"] -->|Decline / Timeout / Blocked| Coord
```

### How Relief Bazaar Differs from a Fixed Pipeline

Traditional dispatch systems use a rigid pipeline (`find nearest warehouse -> find nearest truck -> assign`), which ignores route hazards, vehicle flood resilience, perishable transit time, and mid-dispatch disruptions. **Relief Bazaar** models emergency logistics as a competitive **Contract Net Protocol (CNP)** marketplace:

- **Decentralized Bidding**: 4 Warehouse agents and 8 Vehicle agents compute independent bids (`cost`, `ETA`, `risk`, `capacity`) using real weather and road routing data.
- **Adversarial Safety Auditing**: `SkepticAgent` has independent veto authority over route risk, perishable/medical transit delays, double-booking, capacity deficits, and hazard-zone geometry intersections—explaining every verdict with structured evidence.
- **Self-Healing Re-Auctions**: When `ChaosAgent` (road flood, vehicle breakdown, warehouse depletion) or a field driver (decline, timeout, blocked road) disrupts an active dispatch, `CoordinatorAgent` automatically revokes the award, releases locked inventory and vehicles, and re-auctions the job in milliseconds.

---

## Synthetic Simulation Data vs. Real APIs

> **Simulation Notice:** All **4 warehouses**, **8 vehicles**, **6 shelters**, and **3 baseline hazard zones** around Hyderabad are **synthetic simulation data** seeded into SQLite ([`app/seed.py`](app/seed.py)).
>
> **Where real integrations plug in:**
> - **Weather**: Already calls the public **Open-Meteo API** (`api.open-meteo.com`) with 30-minute SQLite TTL caching and offline fallback.
> - **Road Routing**: Already calls the public **OSRM API** (`router.project-osrm.org`) with 24-hour SQLite TTL caching and Haversine fallback.
> - **Language & Reasoning**: Uses **Gemini** (`gemini-2.5-flash`) when `GOOGLE_API_KEY` is set, with deterministic regex/template fallbacks.
> - **Driver Field Comms**: Uses **Telegram** (`python-telegram-bot`) when `TELEGRAM_BOT_TOKEN` is set, or the built-in SMS simulator (`/sim/inbox`, `/sim/outbox`).
> - **Warehouse ERP & Fleet GPS**: Replace `get_seed_warehouses()` / `get_seed_vehicles()` and `db.py` queries with live warehouse WMS inventory feeds and vehicle telematics streams.

---

## Setup & Run (Windows PowerShell)

### 1. Backend

```powershell
# Create & activate virtual environment
python -m venv .venv
.\.venv\Scripts\Activate.ps1

# Install dependencies
.\.venv\Scripts\python.exe -m pip install -r requirements.txt

# Optional: copy .env.example to .env and configure GOOGLE_API_KEY / TELEGRAM_BOT_TOKEN
Copy-Item .env.example .env

# Start FastAPI backend
.\.venv\Scripts\python.exe -m uvicorn app.main:app --reload --host 127.0.0.1 --port 8000
```

### 2. Frontend Control Room

```powershell
cd frontend
npm install
$env:VITE_API_URL="http://127.0.0.1:8000"
npm run dev
```

Open the Vite URL (default `http://127.0.0.1:5173`).

---

## API Reference Summary

- **State & Auctions**: `GET /health`, `GET /warehouses`, `GET /vehicles`, `GET /shelters`, `GET /hazards`, `POST /jobs`, `GET /jobs`, `GET /jobs/{job_id}`, `GET /jobs/{job_id}/reviews`, `GET /jobs/{job_id}/timeline`, `GET /events`, `POST /reset`
- **Weather & Routing**: `GET /weather/{shelter_id}`, `GET /routes/{job_id}`
- **Natural-Language Intake**: `POST /intake`
- **Chaos & Re-Auction**: `POST /chaos/road-flood`, `POST /chaos/vehicle-breakdown/{vehicle_id}`, `POST /chaos/warehouse-depleted/{warehouse_id}`
- **Benchmarking**: `POST /benchmark`, `GET /benchmark/latest`
- **Driver Simulator**: `POST /sim/inbox/{vehicle_id}`, `GET /sim/outbox/{vehicle_id}`
- **Live Demo**: `POST /demo/run`
- **WebSockets**: `WS /ws/events`, `WS /ws/events/{job_id}`

---

## Running Tests

```powershell
.\.venv\Scripts\python.exe -m pytest -v
```

---

## Deployment (Docker & Render)

- **Docker**:
  ```powershell
  docker build -t relief-bazaar-api .
  docker run -p 8000:8000 -e GOOGLE_API_KEY=... relief-bazaar-api
  ```
- **Render**: Use the included [`render.yaml`](render.yaml) blueprint for the Docker backend (`relief-bazaar-api`) and static React dashboard (`relief-bazaar-dashboard`).

---

## Limitations

- Single-node SQLite persistence and ADK `InMemorySessionService` are designed for single-process deployment and local simulation rather than multi-worker horizontal scaling.
- Public OSRM and Open-Meteo endpoints have rate limits; SQLite TTL caching (`30m` weather, `24h` routes) and deterministic fallbacks prevent runtime failures offline.
- Vehicle-to-warehouse deadhead legs use Haversine distance while warehouse-to-shelter delivery legs query OSRM.
- All Hyderabad depots, fleet vehicles, shelters, and inventories are synthetic.
