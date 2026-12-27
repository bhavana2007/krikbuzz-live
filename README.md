# Krikbuzz Live

Real-time AI-powered cricket match centre built with **FastAPI**, **SQLAlchemy**, **PostgreSQL / SQLite**, **WebSockets**, **React + TypeScript + Vite + Tailwind CSS**, and a local **MiniLMv2 ONNX** chat moderation model.

See [ARCHITECTURE.md](./ARCHITECTURE.md) for system architecture, sequence/replay guarantees, prediction settlement, AI routing/budgets, and scaling design.

## Live Production URLs

- **Web Application**: https://krikbuzz-live-sable-two.vercel.app/match/demo
- **Backend API Base**: https://krikbuzz-live-production-8b6ef825.up.railway.app
- **Backend API Documentation (OpenAPI / Swagger)**: https://krikbuzz-live-production-8b6ef825.up.railway.app/docs

## Non-Privileged Fan Access (Test Login & Signup)

Match viewing, live scoreboard, ball-by-ball feed, leaderboard, and Ask-the-Match are publicly accessible without signing in.

### Intentional Public Demo Fan Credentials (Non-Privileged)

A dedicated disposable fan account (`role: "fan"`, no admin access) is pre-registered in production for reviewers:
- **Email**: `demo.fan@example.com`
- **Password**: `KrikbuzzDemoFan!2027`
- **Login page**: https://krikbuzz-live-sable-two.vercel.app/auth

### Or Create Your Own Disposable Fan Account

1. Open https://krikbuzz-live-sable-two.vercel.app/auth (or click **Sign in** in the header) and create a disposable fan account (e.g. `fan_test@example.com`, password >= 8 characters, display name). All public signups receive the non-privileged `"fan"` role.
2. Or via API:
   ```bash
   curl -X POST https://krikbuzz-live-production-8b6ef825.up.railway.app/api/auth/signup \
     -H "Content-Type: application/json" \
     -d '{"email":"fan_test@example.com","password":"Password123!","name":"Demo Fan"}'
   ```
   Use the returned `token` as `Authorization: Bearer <token>` on `POST /api/matches/demo/predictions` and `POST /api/matches/demo/chat`.

## Feature Completion Status

| Feature | Status | Notes |
|---|---|---|
| Live scoreboard, ball-by-ball feed & mobile-first UI | **PASS** | Verified publicly on Vercel (`321x577` & `1280x800`) |
| Continuous `demo` match simulator (`challenge` 3s & `realistic` modes) | **PASS** | Single-leader lock (PostgreSQL advisory lock / SQLite file lock); loops across innings & cycles |
| WebSocket fan-out, disconnect/reconnect replay & dedup | **PASS** | Verified in production (`since=<seq>` replays missed balls in order without duplicates) |
| Upcoming-over predictions, atomic locking & `10/3/0` settlement | **PASS** | Open during current over & breaks; locks before first delivery (including extras) |
| Persistent live fan chat & rate limiting (5 attempts / 10s -> `429`) | **PASS** | Verified in production (`201` safe, `422` abusive, `429` rate-limited) |
| Local CPU ONNX chat moderation (`minuva/MiniLMv2-toxic-jigsaw-lite-onnx`) | **PASS** | Fail-closed (`422` / `503`), independent of external LLM quotas |
| Grounded Ask-the-Match & innings summaries | **PASS** | Verified in production (`200` + `X-Answer-Source`) |
| Multi-provider AI commentary (`groq,gemini`) + daily budgets | **PASS** | Persistent `ai_provider_usage` table (`70` background / `100` total RPD) + deterministic fallback |
| Sub-second WebSocket delivery (`< 1,000 ms` max) | **PARTIAL** | **PASS** locally (`max = 132.47 ms`); **PARTIAL** in cross-continent production (`p95 = 882.614 ms`, `max = 4397.559 ms`, `withinOneSecond = false`) |

## Local Setup & Environment Variables

### 1. Backend (`backend/`)

```powershell
cd backend
python -m venv .venv
.\.venv\Scripts\activate
pip install -r requirements.txt
copy .env.example .env
```

Edit `backend/.env` as needed (defaults in `backend/.env.example` work out-of-the-box with local SQLite and deterministic fallback):
- `DATABASE_URL`: `sqlite:///./krikbuzz.db` locally (or `postgresql+psycopg://...` / `postgresql://...` in production).
- `JWT_SECRET`: Long random secret for signing JWTs.
- `SIMULATION_MODE`: `challenge` (fixed 3s cadence) or `realistic` (12–18s normal, 15–20s boundary, 20–30s wicket, 25s over break, 45s innings break).
- `AI_PROVIDER`: `groq,gemini` (ordered failover), `groq`, `gemini`, or `none`.
- `AI_DAILY_TOTAL_BUDGET` / `AI_DAILY_BACKGROUND_BUDGET`: `100` / `70` (reserves `30` requests/day for interactive Ask-the-Match, summaries, and retries).
- `GROQ_API_KEY` / `GROQ_MODEL`: Optional Groq key and model (`auto` selects available low-latency chat models).
- `GEMINI_API_KEY` / `GEMINI_MODEL`: Optional Gemini key and model.
- `MODERATION_MODEL_CACHE_DIR`: `.cache/moderation` locally (or a persistent volume path in production).

Start the backend:

```powershell
cd backend
.\.venv\Scripts\python.exe -m uvicorn app.main:app --reload --port 8001
```

Run backend tests:

```powershell
cd backend
.\.venv\Scripts\python.exe -m pytest
```

### 2. Frontend (`frontend/`)

```powershell
cd frontend
npm install
copy .env.example .env
npm run dev
```

Set `VITE_API_BASE_URL` and `VITE_WS_BASE_URL` in `frontend/.env` (defaults to `http://localhost:8001` / `ws://localhost:8001`).

Run frontend checks:

```powershell
cd frontend
npm run test
npm run typecheck
npm run lint
npm run build
```

## Verified Test & Benchmark Results

- **Backend test suite**: **`72 passed in 31.49s`** (`pytest`).
- **Frontend checks**: **`10 passed`** (`vitest`), `tsc --noEmit`, `eslint .`, and `vite build` all passed.

### Local 50-Client / 20-Ball WebSocket Benchmark (`SIMULATION_MODE=challenge`, port `8001`)
- Connected clients: `50` (`0` client errors)
- Expected / received deliveries: `1,000 / 1,000`
- Missing / duplicate / out-of-order: `0 / 0 / 0`
- Latency: `p50 = 75.025 ms`, `p95 = 123.085 ms`, `p99 = 131.281 ms`, `max = 132.47 ms`, `withinOneSecond = true`
- Simulator cadence: `~3.0s` per delivery

### Production 50-Client / 20-Ball WebSocket Benchmark (`SIMULATION_MODE=challenge`, Railway)
- Connected clients: `50` (`0` client errors)
- Expected / received deliveries: `1,000 / 1,000`
- Missing / duplicate / out-of-order: `0 / 0 / 0`
- Latency: `p50 = 832.332 ms`, `p95 = 882.614 ms`, `p99 = 1504.704 ms`, `max = 4397.559 ms`, `withinOneSecond = false`

## Runtime AI Architecture & Provenance

- **Primary Generation Provider (Groq)**: OpenAI-compatible chat completions (`app/services/ai.py`) with model discovery (`GET /openai/v1/models`), per-provider circuit breakers, and rate-limit header persistence.
- **Secondary Generation Provider (Gemini)**: Google Generative Language API (`generateContent`) with Flash model discovery, `404` model circuit breakers, and `429` cooldown tracking.
- **Quota Management & Grounding**: `ai_provider_usage` persists daily request counts across restarts and models (`70` background commentary / `100` total RPD). Background commentary prioritizes significant events (wickets and boundaries); routine deliveries and quota-exhausted periods use **deterministic verified fallback** (`source = "fallback"`, `X-Answer-Source = "scorebook"`). Deterministic outputs are never labeled as LLM-generated.
- **Local Chat Moderation**: Runs CPU inference on `minuva/MiniLMv2-toxic-jigsaw-lite-onnx` (~22.86 MB quantized ONNX) via a bounded executor (`app/services/moderation.py`). Chat moderation never calls external LLM APIs and fails closed (`422` abusive, `503` unavailable).

## Transparent AI Usage Log (Development)

- **GitHub Copilot (VS Code)**: Used during initial scaffolding and earlier development phases for backend/frontend implementation and test authoring.
- **Google Antigravity**: Used to diagnose and fix test isolation (`conftest.py`), implement Groq multi-provider failover and persistent daily budgets, implement `challenge`/`realistic` simulation modes and upcoming-over prediction windows, run local and production verification/benchmarks, audit Git history for secrets, and finalize documentation.
- **ChatGPT**: Used for architecture review, troubleshooting, and deployment planning discussions.

## Known Limitations

- **Production WAN Latency**: Cross-continent TLS/TCP RTT (`~350 ms` HTTP RTT measured from client to Railway), client-vs-server clock offset, and `0.1s` database polling caused `p99 = 1504.704 ms` and `max = 4397.559 ms` (`withinOneSecond = false`) in the remote 50-client Railway benchmark, even though local benchmarks passed `< 133 ms`.
- **External AI Quotas**: Groq free tier is limited to `100` requests/day on the configured account and Gemini returns `429 RESOURCE_EXHAUSTED`; after daily budget exhaustion, commentary and Ask-the-Match operate via deterministic verified fallback.
- **Local Classification vs. Generative Moderation**: MiniLMv2 ONNX is a lightweight toxicity classifier rather than a full generative LLM; subtle sarcasm or domain-specific slang may require threshold tuning or a larger model.
- **Single-Instance Deployment & Retention**: Railway runs a single `uvicorn` process (`SIMULATOR_LOCK_ID` advisory lock) with in-memory WebSocket fan-out and process-local `/ask` rate limiting. In `challenge` mode (`3s` cadence), the simulator writes ~`28,800` balls/day (~`1.0M` rows over 35 days through January 31, 2027), requiring sufficient PostgreSQL storage and periodic archival/retention on free/starter tiers.

## Production Deployment (Railway + Vercel)

- **Backend (Railway)**: Root directory `backend`, Python `3.11.8` (`backend/.python-version`, `backend/runtime.txt`), start command in `backend/railway.toml`, Railway PostgreSQL (`DATABASE_URL`), persistent volume for `MODERATION_MODEL_CACHE_DIR`, `SIMULATION_MODE=challenge`, `CORS_ORIGINS=https://krikbuzz-live-sable-two.vercel.app`.
- **Frontend (Vercel)**: Root directory `frontend`, SPA rewrite in `frontend/vercel.json`, `VITE_API_BASE_URL` and `VITE_WS_BASE_URL` pointing to the Railway backend.
