# Relief Bazaar — 3-Minute Pitch & Judge Q&A

## One-Slide Architecture Summary

```mermaid
flowchart LR
    Intake["IntakeAgent (Gemini / Regex)\nPOST /intake"] --> Coord["CoordinatorAgent\nContract Net Protocol"]
    Coord -->|CFP_BROADCAST| WH["4x WarehouseAgents\n(Inventory, Cost, ETA)"]
    Coord -->|Assess| Weather["WeatherAgent\nOpen-Meteo + 30m SQLite Cache"]
    Coord -->|Route| Route["RouteAgent\nOSRM + 24h SQLite Cache / Haversine"]
    WH --> Veh["8x VehicleAgents\n(Distance, Risk, Capacity)"]
    Weather --> Veh
    Route --> Veh
    Veh -->|Ranked Bids| Coord
    Coord -->|AWARD_PROPOSED| Skeptic["SkepticAgent\n5 Safety Checks + Gemini Explanation"]
    Skeptic -->|SKEPTIC_VETO| Coord
    Skeptic -->|SKEPTIC_APPROVED| State["SQLite + WS /ws/events + Field Bot/SMS"]
    Chaos["ChaosAgent\nFlood / Breakdown / Depleted"] -->|CHAOS_INJECTED| Coord
```

---

## 3-Minute Live Demo Script

### 0:00 – 0:30 | Hook & Map Overview
- Show the **Relief Bazaar // Hyderabad Control Room** (`http://127.0.0.1:5173/`).
- Point out the `WS: CONNECTED` pill, **4 Hyderabad warehouses** (`W`), **8 status-colored vehicles** (`1`–`8`), **6 shelters** (`S`), and translucent red flood hazard zones (Musi River, Hussain Sagar, South Corridor).
- Explain: *"Instead of a brittle nearest-truck pipeline, Relief Bazaar runs a live Contract Net auction across autonomous Google ADK agents, audited by an adversarial Skeptic."*

### 0:30 – 1:15 | Natural-Language Intake & Live Bidding
- In **Dispatch Request**, keep the **Free-Text Intake** tab active with `"200 families at Charminar camp need water and rice, urgent"` (or type a Hinglish request) and click **Submit Intake** (`POST /intake`).
- Watch **Live Bid Feed** stream `AUCTION_STARTED`, `CFP_BROADCAST`, warehouse/weather/vehicle bids, `BIDS_EVALUATED`, `SKEPTIC_APPROVED`, and `AUCTION_AWARDED` over `/ws/events`, drawing the cyan OSRM road polyline on the map.

### 1:15 – 2:00 | Skeptic Veto in Action
- Switch to **Structured Form**, select `Amberpet Musi Relief Camp (sh-musi-east)`, `food_water`, `900`, `critical`, and click **Broadcast Relief Job** (`POST /jobs`).
- Point to **Skeptic Verdict** & **Live Bid Feed**: standard trucks crossing the Musi flood corridor are vetoed (`SKEPTIC_VETO` with structured `reason_code`, numeric `evidence`, and explanation), and the Coordinator automatically awards a flood-resilient amphibious or all-terrain vehicle.

### 2:00 – 2:40 | Live Chaos & Self-Healing Re-Auction
- In **Chaos Injection**, click **Flood a road (click map)** and click directly on the active cyan route polyline (`POST /chaos/road-flood`).
- Show `CHAOS_INJECTED` -> `AWARD_REVOKED` -> `REAUCTION_STARTED` -> new `AUCTION_AWARDED` in the Bid Feed, with the map polyline rerouting live and recording `replan_time_ms`.
- Scrub the **Replay Timeline** slider (`GET /jobs/{job_id}/timeline`) to step backwards through `AWARD_REVOKED` (red route) and read the plain-language **`why`** explanation.

### 2:40 – 3:00 | Quantitative Benchmark
- Click **Run benchmark** (`POST /benchmark`) to compare **Swarm** vs. **Naive Nearest** on isolated SQLite copies, highlighting higher `Safe Routes (%)` under flood hazards.

---

## 10 Likely Judge Questions & Code-Backed Answers

1. **How is this different from a standard routing/dispatch script?**
   It implements the **Contract Net Protocol** across independent Google ADK `BaseAgent` subclasses (`CoordinatorAgent`, `WarehouseAgent`, `VehicleAgent`, `WeatherAgent`, `RouteAgent`, `SkepticAgent`, `ChaosAgent`, `IntakeAgent`) with adversarial vetoing and live revocation/re-auction, rather than a one-shot greedy nearest lookup.
2. **Do LLMs calculate distances, costs, or risk scores?**
   No. All arithmetic (`haversine_km`, OSRM distances/ETAs, `compute_vehicle_route_risk`, `compute_weather_hazard_score`, normalized scoring) is deterministic Python code. Gemini is used strictly for natural-language parsing (`IntakeAgent`) and human-readable explanations (`SkepticAgent`).
3. **What happens if the internet, Open-Meteo, OSRM, or Gemini goes down during a disaster?**
   Open-Meteo responses are cached in SQLite (`api_cache`) for 30 minutes and OSRM routes for 24 hours. When unreachable or unconfigured, `WeatherAgent` falls back to mild baseline weather, `RouteAgent` falls back to Haversine (`fallback=true`), `IntakeAgent` falls back to a regex/fuzzy Hinglish+typo parser, and `SkepticAgent` falls back to deterministic explanation templates.
4. **How does `SkepticAgent` prevent unsafe or invalid dispatches?**
   It performs 5 ordered checks: `VEHICLE_DOUBLE_BOOKED`, `CAPACITY_BELOW_DEMAND`, `PERISHABLE_ETA_EXCEEDED`, `HAZARD_ZONE_INTERSECTION`, and `ROUTE_RISK_EXCEEDED`, returning a structured `reason_code`, numeric `evidence`, and `explanation`.
5. **Can two simultaneous requests double-book the same vehicle?**
   No. `AuctionOrchestrator` serializes auctions and chaos re-auctions with an `asyncio.Lock`, checks live SQLite vehicle status (`available`), and `SkepticAgent` re-verifies availability before `apply_award`.
6. **What happens when chaos hits an already-awarded delivery?**
   `ChaosAgent` mutates SQLite state (`hazard_zones`, `broken_down`, or zeroed inventory), identifies affected `awarded` jobs, and `CoordinatorAgent` releases locked stock/vehicles (without restoring broken vehicles or depleted supplies), emits `CHAOS_INJECTED`, `AWARD_REVOKED`, and `REAUCTION_STARTED`, and measures `replan_time_ms`.
7. **How does the field driver interface work without Telegram credentials?**
   When `TELEGRAM_BOT_TOKEN` is unset, `FieldDispatchService` activates the built-in SMS simulator (`GET /sim/outbox/{vehicle_id}`, `POST /sim/inbox/{vehicle_id}`), supporting Accept (`1`), Decline (`2` -> re-auction), reply timeout (`DRIVER_REPLY_TIMEOUT_SECONDS` -> re-auction), and `"blocked"` location reports (`road_flood` chaos).
8. **How do you ensure a fair comparison in `/benchmark`?**
   `run_benchmark` generates a deterministic workload using `random.Random(seed)` and runs the exact same jobs and chaos events on two fresh, isolated temporary SQLite databases (`swarm_bench.db` and `naive_bench.db`) without touching operational state.
9. **Are the warehouses, vehicles, and shelters real?**
   They use real Hyderabad coordinates and areas, while inventories, vehicle capacities, and shelter demands are synthetic simulation data in `app/seed.py`. Real WMS/GPS feeds plug directly into `ReliefDatabase`.
10. **How is the API secured for public demos?**
    CORS origins are restricted via `CORS_ORIGINS`, `.env` and `.db` files are git-ignored, and mutating admin endpoints (`POST /reset`, `/chaos/*`, `/demo/run`) support constant-time `X-Admin-Token` authentication when `ADMIN_TOKEN` is configured.
