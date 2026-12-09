# Deployment Guide — Relief Bazaar

## 1. Local Docker Build & Volume Persistence

```powershell
# Build backend image
docker build -t relief-bazaar-api .

# Run with persistent SQLite volume mounted at /data
docker run -d --name relief-bazaar `
  -p 8000:8000 `
  -v relief_bazaar_data:/data `
  -e RELIEF_DB_PATH=/data/relief_state.db `
  -e GOOGLE_API_KEY="your-gemini-key" `
  -e ADMIN_TOKEN="your-admin-token" `
  -e CORS_ORIGINS="http://127.0.0.1:5173,http://localhost:5173" `
  relief-bazaar-api

# Verify health endpoint
Invoke-WebRequest -UseBasicParsing http://127.0.0.1:8000/health

# Test persistence across container restarts:
# 1) Create a job via POST /jobs
# 2) docker restart relief-bazaar
# 3) GET /jobs/<job_id> still returns the persisted auction result from /data/relief_state.db
```

---

## 2. Backend Deployment on Render

1. Push this repository to GitHub/GitLab.
2. In Render Dashboard, choose **New -> Blueprint** and select this repository (`render.yaml` is detected automatically), **or** create a **Web Service (Docker)** pointing to `Dockerfile`.
3. Configure environment variables on `relief-bazaar-api`:
   - `RELIEF_DB_PATH=/data/relief_state.db` (attach a Render Persistent Disk mounted at `/data` if upgrading from free tier so SQLite persists across deploys)
   - `GEMINI_MODEL=gemini-2.5-flash`
   - `GOOGLE_API_KEY=<your-gemini-api-key>` *(optional; falls back to deterministic templates/regex if unset)*
   - `TELEGRAM_BOT_TOKEN=<your-bot-token>` *(optional; falls back to `/sim/inbox` & `/sim/outbox` if unset)*
   - `ADMIN_TOKEN=<random-secret>` *(recommended in production to protect `POST /reset`, `/chaos/*`, and `/demo/run`)*
   - `CORS_ORIGINS=https://<your-frontend-domain>,http://127.0.0.1:5173`
   - `SKEPTIC_RISK_THRESHOLD=0.65`
   - `MAX_PERISHABLE_ETA_MINUTES=60.0`
   - `DRIVER_REPLY_TIMEOUT_SECONDS=60.0`
4. Set Health Check Path to `/health`.
5. Once live, note the backend URL (e.g., `https://relief-bazaar-api.onrender.com`).

---

## 3. Frontend Deployment (Vercel or Netlify)

### Option A — Vercel

1. Import the GitHub repository in Vercel and set **Root Directory** to `frontend`.
2. Build settings:
   - **Framework Preset**: `Vite`
   - **Build Command**: `npm run build`
   - **Output Directory**: `dist`
3. Add Environment Variables:
   - `VITE_API_URL=https://relief-bazaar-api.onrender.com`
   - `VITE_ADMIN_TOKEN=<matching ADMIN_TOKEN if set on backend>` *(optional, only if demo/admin buttons are enabled from the UI)*
4. Deploy and copy your `https://<app>.vercel.app` URL into the backend's `CORS_ORIGINS`.

### Option B — Netlify

1. Connect the repository in Netlify with **Base directory** `frontend`.
2. Build settings:
   - **Build command**: `npm run build`
   - **Publish directory**: `frontend/dist`
3. Add Environment Variables:
   - `VITE_API_URL=https://relief-bazaar-api.onrender.com`
   - `VITE_ADMIN_TOKEN=<matching ADMIN_TOKEN if set on backend>` *(optional)*
4. Deploy and add your `https://<site>.netlify.app` URL to backend `CORS_ORIGINS`.
