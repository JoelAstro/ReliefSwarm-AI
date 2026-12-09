# Pre-Demo Checklist & Offline Fallback Plan

## Pre-Demo Checklist

- [ ] **Environment**: Confirm `.venv` dependencies are installed (`.\.venv\Scripts\python.exe -m pytest -v` passes all tests).
- [ ] **Configuration**: Copy `.env.example` to `.env` if using `GOOGLE_API_KEY`, `GEMINI_MODEL=gemini-2.0-flash`, `TELEGRAM_BOT_TOKEN`, or `ADMIN_TOKEN`.
- [ ] **Live Check** *(if `GOOGLE_API_KEY` is set)*: Run `.\.venv\Scripts\python.exe scripts\live_check.py` to confirm Gemini parsing and explanations (`source: "gemini"`).
- [ ] **Backend Up**: Start FastAPI on port `8000` and verify `GET http://127.0.0.1:8000/health` returns `200 OK` (`4 warehouses`, `8 vehicles`, `6 shelters`).
- [ ] **Frontend Up**: Start Vite (`frontend/`) with `VITE_API_URL=http://127.0.0.1:8000` on `http://127.0.0.1:5173/`.
- [ ] **WebSocket Check**: Confirm the top-right pill reads `WS: CONNECTED` (green).
- [ ] **Clean State**: Click **Reset** (`POST /reset`) before starting the demo so all 8 vehicles are `available` and only the 3 baseline hazard zones are active.
- [ ] **Browser Viewport**: Use `1280x800` or larger so the left dispatch panel, center Leaflet map, and right Bid Feed/Skeptic/Benchmark panels are all visible simultaneously.

---

## Network Failure Fallback Plan

1. **Open-Meteo or OSRM unreachable / slow**:
   - No manual intervention required. Both `WeatherAgent` and `RouteAgent` serve cached SQLite responses (`api_cache`: 30m weather, 24h routes) or automatically fall back after `EXTERNAL_HTTP_TIMEOUT_SECONDS` (`2.5s`) to deterministic weather scores and Haversine distances (`fallback=true`).
   - **Pre-warm tip**: Run `POST /demo/run` once before going on stage while online; all OSRM polylines and Open-Meteo forecasts for the demo corridors will be cached in `relief_state.db`.
2. **Gemini API rate-limited / offline / key missing**:
   - `IntakeAgent` automatically switches to `parse_intake_with_regex` (`source: "fallback"`), which handles English, Hinglish, and common spelling typos.
   - `SkepticAgent` automatically switches to deterministic structured templates (`source: "fallback"`), preserving `reason_code` and numeric `evidence`.
3. **Map tiles blocked (offline venue Wi-Fi)**:
   - All markers (`W`, `S`, `1`–`8`), translucent red flood circles, and cyan/red route polylines still render on the dark Leaflet canvas even if OpenStreetMap tile images fail to load.
4. **Live click-demo hiccup**:
   - Click **Reset** and then **Run demo** (`POST /demo/run`) for a single-click deterministic walkthrough of award -> road flood -> re-auction -> Skeptic veto, then scrub the **Replay Timeline** slider to walk judges through each step.
