# Krikbuzz Live

Real-time AI-powered cricket match centre built with **FastAPI**, **SQLAlchemy**, **WebSockets**, **React + TypeScript + Vite**, and a local **MiniLMv2 ONNX** chat moderation model.

See [ARCHITECTURE.md](./ARCHITECTURE.md) for system architecture, sequence/replay guarantees, prediction settlement, and scaling design.

## Key Features

- **Real-time match engine & simulation modes**: Configurable `SIMULATION_MODE=challenge` (fixed 3s cadence for challenge benchmarks) or `SIMULATION_MODE=realistic` (12–18s normal deliveries, 15–20s boundaries, 20–30s wickets, 25s over breaks, 45s innings breaks) with single-leader election (PostgreSQL advisory lock / SQLite file lock) and server-authoritative `nextDeliveryAt` timestamps.
- **Durable ball history & WebSocket replay**: Monotonic per-match `seq` cursors, gap repair, and bounded priority queues so live balls are never starved by AI side-events.
- **Upcoming-over predictions & leaderboard**: Fans can predict the upcoming over (`K+1`) while over `K` is in progress and during breaks; predictions lock atomically before the first delivery (including wides/no-balls) of the target over and settle `10 / 3 / 0`.
- **Persistent live fan chat with local AI moderation**:
  - Local CPU inference using `minuva/MiniLMv2-toxic-jigsaw-lite-onnx` (~22.86 MB quantized ONNX, pinned revision, loaded once).
  - Fail-closed behavior: HTTP `422` for abusive messages (never persisted or broadcast), HTTP `429` for rate limiting (5 attempts / 10s), HTTP `503` if moderation is unavailable.
  - Zero dependency on Gemini quota for chat moderation.
- **AI commentary, Ask-the-Match & innings summaries**:
  - Durable background `AIJob` queue with 2 bounded workers and priority for live deliveries.
  - Significant cricket events (wickets, boundaries, and innings summaries) are prioritized for generative AI; routine deliveries use deterministic verified fallback directly.
  - Configurable persistent daily provider budgets (`AI_DAILY_TOTAL_BUDGET=100`, `AI_DAILY_BACKGROUND_BUDGET=70`, reserving 30 requests/day for interactive Ask-the-Match, summaries, and retries), shared across all models of a provider and persisted in `ai_provider_usage` across restarts.
  - Optional Groq + Gemini failover with provider-specific circuit breakers and rate-limit header persistence, plus deterministic verified fallback (never mislabeled as LLM output).

## Local Development

### Backend (`backend/`)

```powershell
cd backend
python -m venv .venv
.\.venv\Scripts\activate
pip install -r requirements.txt
copy .env.example .env
uvicorn app.main:app --reload --port 8001
```

Run backend tests:

```powershell
cd backend
.\.venv\Scripts\python.exe -m pytest
```

### Frontend (`frontend/`)

```powershell
cd frontend
npm install
npm run dev
```

Run frontend checks:

```powershell
cd frontend
npm run test
npm run typecheck
npm run lint
npm run build
```

## Verified Benchmark & Test Results

- **Latest backend test suite**: `65 passed in 12.44s` (`pytest`).
- **Latest frontend checks**: `7 passed` (`vitest`), `tsc --noEmit`, `eslint .`, and `vite build` all passed.
- **Previous local-only 50-client / 20-ball WebSocket benchmark** (port `8001` with live Groq + local ONNX moderation, run prior to the daily-budget persistence update):
  - Connected clients: `50` (`0` client errors)
  - Expected / received deliveries: `1,000 / 1,000`
  - Missing / duplicate / out-of-order: `0 / 0 / 0`
  - Latency: `p50 = 73.736 ms`, `p95 = 117.102 ms`, `p99 = 139.585 ms`, `max = 140.586 ms`, `withinOneSecond = true`
  - Simulator cadence: `~3.0s` per delivery
- **Production performance (Railway + Vercel)**: Not yet measured; must be verified after deployment.

## Generative Commentary & Quota Design

- **Why not a large local LLM?** Even small 0.5B–1.5B quantized local generative models require 300 MB–1+ GB RAM and 0.5–3s+ CPU inference per delivery, risking container OOM and CPU contention with the 3s simulator and ONNX moderation on modest cloud tiers.
- **Current production-safe design**: `app/services/ai.py` routes between Groq (OpenAI-compatible) and Gemini using `AI_PROVIDER` (`groq,gemini`), with persistent per-provider daily budgets (`AI_DAILY_TOTAL_BUDGET=100`, `AI_DAILY_BACKGROUND_BUDGET=70`), significant-event prioritization (wickets and boundaries), and deterministic verified fallback (`source = "fallback"`) when external providers are unavailable or rate-limited.

## Production Deployment (Railway + Vercel)

### 1. Backend on Railway (with Railway PostgreSQL)

- **Root Directory**: `backend`
- **Python version**: Pinned to `3.11.8` (`backend/.python-version` and `backend/runtime.txt`) for compatibility with `numpy==1.26.4` and `onnxruntime==1.20.1`.
- **Start command**: Configured in `backend/railway.toml` (`uvicorn app.main:app --host 0.0.0.0 --port $PORT`, single process so one simulator leader runs via PostgreSQL advisory lock).
- **Persistent Volume**: Mount a volume (e.g. `/data/moderation-cache`) and set `MODERATION_MODEL_CACHE_DIR=/data/moderation-cache` so the ONNX model is cached across deploys.
- **Required Environment Variables**:
  - `DATABASE_URL`: Railway PostgreSQL connection string (`postgresql+psycopg://...` or `postgresql://...`)
  - `JWT_SECRET`: Strong random secret
  - `CORS_ORIGINS`: Your Vercel production URL (e.g. `https://krikbuzz-live.vercel.app`)
  - `ENABLE_SIMULATOR`: `true` (on the leader service; `false` on any additional read-only replicas)
  - `AI_PROVIDER`: Ordered provider list (default `groq,gemini`; supports `groq,gemini`, `gemini,groq`, `groq`, `gemini`, or `none`)
  - `AI_DAILY_TOTAL_BUDGET`: Daily per-provider request cap across all models (default `100`)
  - `AI_DAILY_BACKGROUND_BUDGET`: Daily background commentary cap (default `70`, reserving `30` requests/day for interactive Ask-the-Match, summaries, and retries)
  - `GROQ_API_KEY`: Optional Groq API key for low-latency OpenAI-compatible commentary/Q&A generation
  - `GROQ_MODEL`: Preferred Groq model (default `auto` for account discovery, e.g. `allam-2-7b` or `qwen/qwen3.8-27b`)
  - `GEMINI_API_KEY`: Optional Gemini API key (system fails over between configured providers and uses deterministic verified fallback when unavailable)

### 2. Frontend on Vercel

- **Root Directory**: `frontend`
- **SPA Routing**: Configured in `frontend/vercel.json`.
- **Environment Variables**:
  - `VITE_API_BASE_URL`: `https://<your-railway-backend-domain>`
  - `VITE_WS_BASE_URL`: `wss://<your-railway-backend-domain>`
