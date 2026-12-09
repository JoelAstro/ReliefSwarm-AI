# SPEC.md — Relief Bazaar: Multi-Agent Disaster Relief System (Hyderabad)

## 1. Concept: "Relief Bazaar"

**Relief Bazaar** is a decentralized disaster-relief dispatch backend for Hyderabad built on **FastAPI**, **Google ADK**, **SQLite**, and **WebSockets**. Instead of a rigid, centralized dispatch pipeline that hard-codes warehouse-to-vehicle assignments, Relief Bazaar operates as an open **Contract Net Protocol (CNP)** marketplace:

1. A relief need arrives (structured or natural-language intake) and the **CoordinatorAgent** broadcasts a Call For Proposals (**CFP**).
2. Autonomous **WarehouseAgents** (4 depots) and **VehicleAgents** (8 heterogeneous vehicles) independently evaluate inventory, handling cost, loading ETA, live weather/road conditions, route geometry, and corridor hazard exposure, returning competitive bids (`cost`, `eta_minutes`, `risk`, `capacity`).
3. The Coordinator ranks all feasible `(warehouse, vehicle)` pairs using priority-weighted utility scoring and submits the top candidate to the **SkepticAgent**.
4. The **SkepticAgent** acts as an independent safety auditor with veto power over unsafe routes, perishable/medical transit delays, capacity mismatches, and double-bookings—forcing the Coordinator to fall back to resilient alternatives (e.g., amphibious or all-terrain vehicles on flooded Musi corridors).
5. When dynamic **Chaos** strikes (road floods, vehicle breakdowns, warehouse depletion) or a field driver declines/reports a blockage, **ChaosAgent** and **CoordinatorAgent** automatically revoke affected awards, release locked stock/vehicles, and re-auction the job in real time.

Every state transition is persisted in SQLite and streamed live as sequenced JSON events over WebSockets.

---

## 2. Agents & Roles

| Agent | Google ADK Class | Role |
|---|---|---|
| `coordinator_agent` | `CoordinatorAgent(BaseAgent)` | Runs Contract Net auctions (`CFP_BROADCAST` -> bid collection -> scoring -> Skeptic audit -> award/revocation/re-auction). |
| `warehouse_<id>` (4 instances) | `WarehouseAgent(BaseAgent)` | Evaluates depot stock, handling cost (`handling_cost_per_unit * qty`), loading ETA, local warehouse risk, and available capacity. |
| `vehicle_<id>` (8 instances) | `VehicleAgent(BaseAgent)` | Evaluates vehicle availability, cargo capacity, road/Haversine distance & ETA, transport cost, weather hazard score, and corridor risk. |
| `skeptic_agent` | `SkepticAgent(BaseAgent)` | Audits proposed `(warehouse, vehicle)` awards against risk thresholds, perishable/medical transit limits, capacity, double-booking, and hazard intersections; issues structured vetoes (`reason_code`, `evidence`, explanation). |
| `chaos_agent` | `ChaosAgent(BaseAgent)` | Injects dynamic disruptions (`road_flood`, `vehicle_breakdown`, `warehouse_depleted`), detects impacted awarded jobs, and triggers automatic re-auctions. |
| `weather_agent` | `WeatherAgent(BaseAgent)` | Fetches Open-Meteo forecasts (with 30-min SQLite TTL cache & offline fallback) for shelters and route corridors, converting rainfall, wind, and temperature into a `[0, 1]` hazard score. |
| `route_agent` | `RouteAgent(BaseAgent)` | Queries OSRM public routing API (with 24-h SQLite TTL cache and Haversine fallback) for real road distance, duration, and polyline geometry. |
| `intake_agent` | `IntakeAgent(BaseAgent)` | Parses free-text emergency requests via Gemini (`gemini-2.5-flash`, with regex fallback) into validated `ReliefJobCreate` payloads. |

---

## 3. Scoring Formula

For every feasible `(WarehouseBid, VehicleBid)` pair where `wh.eligible == True`, `veh.eligible == True`, and `veh.warehouse_id == wh.warehouse_id`:

- `total_cost = round(wh.cost + veh.cost, 2)`
- `total_eta_minutes = round(wh.eta_minutes + veh.eta_minutes, 2)`
- `route_risk = round(min(1.0, 0.85 * veh.risk + 0.15 * wh.risk), 4)`
- `effective_capacity = min(wh.capacity, veh.capacity)`

Metrics are min-max normalized across all feasible candidates for the job (`0.0` if `max == min`), with a capacity headroom bonus:

$$\text{cap\_headroom} = \min\left(1.0,\ \frac{\text{effective\_capacity} - \text{quantity}}{\max(\text{quantity}, 1)}\right)$$

$$\text{score} = w_{\text{cost}} \cdot \text{norm\_cost} + w_{\text{eta}} \cdot \text{norm\_eta} + w_{\text{risk}} \cdot \text{norm\_risk} - w_{\text{cap}} \cdot \text{cap\_headroom}$$

Lower score wins. Priority weights $(w_{\text{cost}}, w_{\text{eta}}, w_{\text{risk}}, w_{\text{cap}})$:

| Priority | $w_{\text{cost}}$ | $w_{\text{eta}}$ | $w_{\text{risk}}$ | $w_{\text{cap}}$ |
|---|---|---|---|---|
| `critical` | `0.20` | `0.48` | `0.27` | `0.05` |
| `high` | `0.30` | `0.40` | `0.25` | `0.05` |
| `medium` | `0.35` | `0.30` | `0.30` | `0.05` |
| `low` | `0.40` | `0.25` | `0.30` | `0.05` |

---

## 4. REST Endpoints

### Core State & Auctions
- `GET /health` — Service health & database entity counts.
- `GET /warehouses` — List all 4 Hyderabad relief warehouses and current inventory.
- `GET /vehicles` — List all 8 vehicles and status (`available`, `dispatched`, `maintenance`, `broken_down`).
- `GET /shelters` — List all 6 Hyderabad shelters and remaining `active_demand`.
- `GET /hazards` — List active flood/hazard zones.
- `POST /jobs` — Create a relief job (`ReliefJobCreate`) and execute a Contract Net auction; returns `AuctionResult`.
- `GET /jobs` — List all relief jobs.
- `GET /jobs/{job_id}` — Get full `AuctionResult` for a job.
- `GET /jobs/{job_id}/reviews` — Get all `SkepticReview` audit records for a job.
- `GET /events?job_id=...` — List persisted auction/chaos events ordered by sequence.
- `POST /reset` — Reset SQLite state to initial Hyderabad synthetic seed data.

### Chaos & Re-Auction
- `POST /chaos/road-flood` — Inject a flood hazard zone (`lat`, `lng`, `radius_km`, `severity`) and re-auction impacted awarded jobs.
- `POST /chaos/vehicle-breakdown/{vehicle_id}` — Mark vehicle `broken_down` and re-auction any impacted awarded jobs.
- `POST /chaos/warehouse-depleted/{warehouse_id}` — Deplete warehouse inventory (optional `supply_type`) and re-auction impacted awarded jobs.

### Weather, Routing, Intake, Timeline, Benchmark, Field & Demo
- `GET /weather/{shelter_id}` — Latest weather assessment & hazard score for a shelter.
- `GET /routes/{job_id}` — Cached/live OSRM or Haversine fallback route geometries for a job.
- `POST /intake` — Parse free-text relief request into a structured job and start the auction.
- `GET /jobs/{job_id}/timeline` — Ordered events with plain-language `"why"` explanations for replay UI.
- `POST /benchmark` — Run swarm vs. `naive_nearest` baseline across generated jobs and chaos events.
- `GET /benchmark/latest` — Fetch the most recent benchmark comparison result.
- `POST /sim/inbox/{vehicle_id}` & `GET /sim/outbox/{vehicle_id}` — Built-in driver SMS/Telegram simulator.
- `POST /demo/run` — Execute a scripted live disaster-and-reauction demonstration scenario.

---

## 5. WebSocket Endpoints & Event Types

- `WS /ws/events` — Streams JSON events for all jobs and chaos injections.
- `WS /ws/events/{job_id}` — Streams JSON events filtered to `job_id`.

### Envelope Schema
```json
{
  "event_id": "evt-a1b2c3d4e5",
  "job_id": "job-1234567890",
  "sequence": 1,
  "event_type": "AUCTION_STARTED",
  "agent": "coordinator_agent",
  "timestamp": "2026-12-09T06:25:00+00:00",
  "payload": {}
}
```

### Event Types & Example Payloads

1. `AUCTION_STARTED`
```json
{
  "event_type": "AUCTION_STARTED",
  "agent": "coordinator_agent",
  "payload": {
    "job": {"id": "job-1", "shelter_id": "sh-musi-east", "supply_type": "food_water", "quantity": 900, "priority": "critical"},
    "warehouse_agents": ["wh-uppal", "wh-kukatpally", "wh-shamshabad", "wh-gachibowli"],
    "vehicle_agents": ["veh-1", "veh-2", "veh-3", "veh-4", "veh-5", "veh-6", "veh-7", "veh-8"],
    "risk_threshold": 0.65
  }
}
```

2. `CFP_BROADCAST`
```json
{
  "event_type": "CFP_BROADCAST",
  "agent": "coordinator_agent",
  "payload": {"job_id": "job-1", "shelter_id": "sh-musi-east", "supply_type": "food_water", "quantity": 900, "priority": "critical", "recipients": ["warehouse_wh_uppal", "vehicle_veh_1"]}
}
```

3. `WAREHOUSE_BID_SUBMITTED` / `WAREHOUSE_BID_DECLINED`
```json
{
  "event_type": "WAREHOUSE_BID_SUBMITTED",
  "agent": "warehouse_wh_uppal",
  "payload": {"job_id": "job-1", "warehouse_id": "wh-uppal", "warehouse_name": "Uppal Logistics Hub", "eligible": true, "cost": 1620.0, "eta_minutes": 17.6, "risk": 0.14, "capacity": 4500}
}
```

4. `VEHICLE_BID_SUBMITTED` / `VEHICLE_BID_DECLINED`
```json
{
  "event_type": "VEHICLE_BID_SUBMITTED",
  "agent": "vehicle_veh_7",
  "payload": {"job_id": "job-1", "vehicle_id": "veh-7", "vehicle_name": "Amphibious Rescue Truck Golf", "vehicle_type": "amphibious", "warehouse_id": "wh-uppal", "eligible": true, "cost": 405.6, "eta_minutes": 24.63, "risk": 0.4647, "capacity": 2500, "distance_km": 15.6}
}
```

5. `BIDS_EVALUATED`
```json
{
  "event_type": "BIDS_EVALUATED",
  "agent": "coordinator_agent",
  "payload": {"eligible_warehouse_bids": 4, "eligible_vehicle_bids": 24, "candidate_combinations": 24, "top_candidates": []}
}
```

6. `AWARD_PROPOSED`
```json
{
  "event_type": "AWARD_PROPOSED",
  "agent": "coordinator_agent",
  "payload": {"attempt": 1, "candidate": {"combination_id": "wh-uppal__veh-1", "total_cost": 1710.0, "total_eta_minutes": 25.1, "route_risk": 0.672}}
}
```

7. `SKEPTIC_VETO` / `SKEPTIC_APPROVED`
```json
{
  "event_type": "SKEPTIC_VETO",
  "agent": "skeptic_agent",
  "payload": {"review_id": "rev-123", "job_id": "job-1", "combination_id": "wh-uppal__veh-1", "route_risk": 0.672, "risk_threshold": 0.65, "vetoed": true, "reason_code": "ROUTE_RISK_EXCEEDED", "evidence": {"route_risk": 0.672, "risk_threshold": 0.65}, "explanation": "Vetoed wh-uppal__veh-1: route risk 0.672 exceeds the safety threshold 0.65."}
}
```

8. `AUCTION_AWARDED` / `AUCTION_FAILED`
```json
{
  "event_type": "AUCTION_AWARDED",
  "agent": "coordinator_agent",
  "payload": {"job_id": "job-1", "status": "awarded", "awarded_combination": {"combination_id": "wh-uppal__veh-7", "route_risk": 0.416}, "replan_count": 0, "replan_time_ms": null}
}
```

9. `CHAOS_INJECTED`, `AWARD_REVOKED`, `REAUCTION_STARTED`
```json
{
  "event_type": "CHAOS_INJECTED",
  "agent": "chaos_agent",
  "payload": {"chaos_type": "road_flood", "target_id": "hz-chaos-1234", "affected_job_id": "job-1"}
}
```
```json
{
  "event_type": "AWARD_REVOKED",
  "agent": "coordinator_agent",
  "payload": {"job_id": "job-1", "chaos_type": "road_flood", "released_warehouse_id": "wh-uppal", "released_vehicle_id": "veh-7", "restored_stock": true, "released_vehicle": true}
}
```
```json
{
  "event_type": "REAUCTION_STARTED",
  "agent": "coordinator_agent",
  "payload": {"job": {"id": "job-1"}, "replan_count": 1, "chaos_type": "road_flood", "chaos_target_id": "hz-chaos-1234"}
}
```

10. `WEATHER_ASSESSED`, `DRIVER_ACCEPTED`, `DRIVER_DECLINED`, `DRIVER_TIMEOUT`
```json
{
  "event_type": "WEATHER_ASSESSED",
  "agent": "weather_agent",
  "payload": {"location_id": "sh-musi-east", "rainfall_mm": 18.5, "wind_speed_kmh": 42.0, "temperature_c": 27.1, "weather_hazard_score": 0.61, "from_cache": false}
}
```

---

## 6. SQLite Database Tables

- `warehouses` — Depot metadata, JSON inventory (`food_water`, `medical`, `shelter_kits`), handling cost, loading ETA, local risk.
- `vehicles` — Fleet metadata, coordinates, capacity, speed, cost/km, `terrain_rating`, `status`.
- `shelters` — Shelter metadata, population, vulnerability risk, priority, JSON `active_demand`.
- `hazard_zones` — Static and chaos-injected circular flood/hazard corridors (`lat`, `lon`, `radius_km`, `severity`).
- `relief_jobs` — Job requests, risk threshold, hazard multiplier, perishable ETA limit, status, timestamps.
- `warehouse_bids` / `vehicle_bids` — Submitted and declined bids per job.
- `skeptic_reviews` — Safety audit verdicts (`route_risk`, `risk_threshold`, `vetoed`, `reason_code`, `evidence_json`, `explanation`).
- `auction_results` — Final or re-planned `AuctionResult` snapshots per job.
- `events` — Append-only sequenced event log indexed by `(job_id, sequence)`.
- `api_cache` — TTL-backed cache (`cache_key`, `provider`, `payload_json`, `expires_at`, `created_at`) for Open-Meteo (30 min) and OSRM (24 h).
- `weather_assessments` — Latest weather hazard snapshot per location.
- `route_records` — Persisted route legs per job (`distance_km`, `duration_minutes`, `geometry_json`, `fallback`).
- `benchmark_runs` — Persisted swarm vs. naive benchmark comparisons.
- `driver_messages` — Outbox/inbox state for Telegram and the built-in SMS simulator.
- `job_excluded_vehicles` — Vehicles excluded from re-auction for a job after driver decline or timeout.
