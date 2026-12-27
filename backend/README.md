# Krikbuzz Live

FastAPI cricket match centre with a React live dashboard, durable ball history,
scorecards, and live WebSocket subscriptions.

## Run locally

```powershell
cd backend
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
Copy-Item .env.example .env
# Set JWT_SECRET; GEMINI_API_KEY is optional for grounded AI enhancements.
uvicorn app.main:app --reload
```

The demo match is created on startup if it is missing. Existing database rows
are upgraded additively; sequence history is retained. SQLite simulator
leadership uses an operating-system lock file beside the database, so only one
simulator generates deliveries even if multiple API processes share that file.
Chat moderation uses a pinned local ONNX model and does not consume Gemini
quota. The model is fetched once on first startup and cached at
`MODERATION_MODEL_CACHE_DIR`; mount a persistent volume there for deployments.

## React match centre

In a separate terminal, from the repository root:

```powershell
cd frontend
Copy-Item .env.example .env
npm.cmd install
npm.cmd run dev
```

Vite serves the app at `http://localhost:5173`. The default backend URL is
`http://localhost:8001`; configure `VITE_API_BASE_URL` and
`VITE_WS_BASE_URL` in `frontend/.env` if needed. The WebSocket URL defaults
from the HTTP URL (`http` becomes `ws`, and `https` becomes `wss`). Only public
service URLs belong in frontend configuration. Gemini keys, JWT signing
secrets, and database credentials remain backend-only.

Run frontend checks from `frontend`:

```powershell
npm.cmd run typecheck
npm.cmd run lint
npm.cmd test
npm.cmd run build
```

## APIs

- `GET /api/health`
- `POST /api/auth/signup`
- `POST /api/auth/login`
- `GET /api/matches`
- `GET /api/matches/{id}/balls?since=0`
- `GET /api/matches/{id}/scoreboard`
- `POST /api/matches/{id}/simulate` (admin only)
- `POST /api/matches/{id}/predictions` (JWT)
- `GET /api/matches/{id}/leaderboard`
- `POST /api/matches/{id}/chat` (JWT)
- `GET /api/matches/{id}/chat`
- `POST /api/matches/{id}/ask`
- `WS /ws?matchId=demo&since=0`

Ball replay returns stored deliveries in ascending sequence order. WebSocket
messages use `type: "ball"` and carry the same `seq` as the HTTP history. Keep
the highest sequence actually processed by the client and pass it as `since`
when reconnecting; clients should discard any sequence they have already
processed.

### Request and response contracts

- Signup takes `{"email":"...","password":"...","name":"..."}` and returns
  `{"token":"...","user":{"id":1,"email":"...","name":"...","role":"fan"}}`
  with HTTP 201. Login takes `{"email":"...","password":"..."}` and returns
  the same shape. Send the token as `Authorization: Bearer <token>` on
  prediction and chat-post requests.
- `GET /api/health` returns `{"status":"ok"}`. `GET /api/matches` returns
  matches with `id`, team names, innings/live state, and scoreboard.
- `GET /api/matches/{id}/balls?since=0` returns `{"balls":[...]}` in ascending
  match-wide `seq`. Ball objects include cycle/innings/over/ball position,
  runs, batter runs/name, extras, wicket/legal flags, and timestamp.
  `GET /api/matches/{id}/scoreboard` returns match/team names, innings score,
  wickets, formatted overs, legal balls, run rate, extras, striker slots,
  latest delivery, status, and `lastSeq`.
- `POST /api/matches/{id}/simulate` has no request body and requires an admin
  JWT; it returns the committed delivery event.

- Predictions accept `{"innings":1,"over":1,"bucket":"0-5"}`; supported
  buckets are `0-5`, `6-10`, and `11+`. The server binds a prediction to the
  authenticated fan and current match cycle. A fan may predict once per
  cycle/innings/over. `201` returns the stored prediction; `409` means the
  over is not eligible, has started, or already has that fan's prediction.
  Any delivery, including an illegal delivery, starts and locks the over.
- `GET /api/matches/{id}/leaderboard` returns
  `{"matchId":"demo","cycle":1,"leaderboard":[{"userId":1,"name":"Fan","points":10}]}`.
  Pending predictions appear with zero points. Points are totaled in the
  current cycle.
-   Chat posting accepts `{"text":"..."}` (1–500 characters) and returns the
  stored message. The legacy `{"message":"..."}` field remains accepted for
  backward compatibility; if both fields are supplied, they must match.
  Maximum: five posts per user in a rolling ten-second window.
  `429` is rate limiting, `422` is invalid/abusive content, and `503` means
  local moderation could not be completed; model outages fail closed. History
  returns `{"messages":[...]}`; `limit` is 1–100 (default 50), and `before` is
  an optional exclusive message ID.
- Ask accepts `{"question":"Who is the top scorer?"}` and returns
  `{"answer":"..."}`. Questions are limited to 500 characters and ten per
  client IP per minute. Supported stored-data topics are score, wickets, run
  rate, fours/sixes, recent deliveries, and top scorers. Unsupported and
  prompt-injection-style questions receive `422`. Answers are deterministic
  database calculations; Gemini receives only the question and its verified
  answer, and its response is accepted only if it exactly matches that answer.
  `X-Answer-Source` reports `gemini` only when Gemini returns the exact verified
  answer; otherwise it reports `scorebook`. The response JSON remains unchanged.

Prediction scoring uses over total runs, including extras: 10 points for the
exact bucket, 3 for an adjacent bucket, and 0 otherwise. Settlement runs once
when six legal deliveries complete the over or the innings ends. If an innings
ends before the over is complete (10 wickets or innings limit), the partial
over's recorded runs, including extras, determine the bucket. Settlement and
the persisted leaderboard event share the delivery transaction.

### WebSocket events

Ball events preserve the existing `type: "ball"` and match-wide `seq`
contract. Additional match-scoped event types are:

```json
{"type":"chat","eventId":12,"matchId":"demo","id":9,"userId":1,"name":"Fan","message":"Good innings","createdAt":"..."}
{"type":"leaderboard","eventId":13,"matchId":"demo","cycle":1,"innings":1,"over":1,"leaderboard":[{"userId":1,"name":"Fan","points":10}]}
{"type":"commentary","eventId":14,"matchId":"demo","cycle":1,"innings":1,"seq":20,"text":"Four for Mumbai batter 1.","source":"gemini"}
{"type":"innings_summary","eventId":15,"matchId":"demo","cycle":1,"innings":1,"highlights":["...","...","..."]}
```

Non-ball `eventId` values do not advance the ball replay cursor. Chat history is
available over HTTP. Realtime side events are stored in the outbox and sent to
currently connected subscribers.

Commentary `source` is `gemini`, `fallback`, or `unknown` for records created
before provenance tracking was added. The UI updates a delivery card by its
cycle/innings/sequence key when delayed commentary arrives.

## Simulator and scoring

The demo worker generates dot balls, runs, boundaries, sixes, wickets, wides,
and no-balls. Each transaction locks the match row, allocates `last_seq + 1`,
inserts the delivery, updates match state, and commits before the broadcaster
can observe the row. The worker schedules deliveries against a steady
three-second maximum cadence rather than sleeping three seconds after each
delivery. It runs without connected WebSocket clients. `(match_id, seq)` has a
database uniqueness constraint.

`Ball.runs` is the delivery's total, `batter_runs` is credited to the batter,
and `extras` is the extras portion. Wides and no-balls add one extra run and
do not advance `legal_balls`; six legal deliveries complete an over. A
20-over or 10-wicket innings ends automatically. The next delivery starts
innings two; after innings two, the next delivery starts a new match cycle.
Sequence numbers remain match-wide and do not reset between innings, cycles,
or server restarts.

Scorecards are calculated from stored deliveries for the current cycle and
innings. Run rate is total runs multiplied by six divided by legal balls only.
Overs are represented as completed overs and remaining legal balls (for
example, `9.4`). The demo stores synthetic, stable batter identities
(`<team> batter 1`, etc.) and tracks batter runs/strike rotation; these are not
real player rosters.

## WebSocket delivery and reconnect replay

Each application process polls the database for committed deliveries and
offers each event to independent, bounded queues for that process's connected
clients. A slow client cannot hold up other clients; an overflowing connection
is closed with `1013` and should reconnect from its last received sequence.

For replay, the handler takes a per-match subscription barrier **before** it
queries stored history and keeps it until it has sent the replay and registered
the client. The event poller takes the same barrier before dispatching live
events. If a delivery commits after the replay query, it remains visible to a
subsequent poll; if it was already fetched by the poller, its sequence is
deduplicated against the client's replay watermark. This prevents a
database-query/registration gap without holding a database transaction open
while sending. The guarantee covers workers sharing the same database; each
worker polls independently, so it does not depend on process-local fan-out.

For PostgreSQL, a session advisory lock elects one simulator leader. The
leader uses the same PostgreSQL connection for its delivery transactions, so
losing the lock connection also prevents further deliveries. SQLite uses a
cross-process operating-system lock file beside the database; the OS releases
the lock if the simulator process exits unexpectedly. Row locking and the
unique sequence constraint are the final sequence-integrity safeguards.

## Tests

From `backend`:

```powershell
.\.venv\Scripts\python.exe -m pytest -q
```

Tests cover API behavior, persistence, legal/illegal deliveries, scorecard
math, innings/cycle transitions, concurrent subscribers, replay/live handoff,
subscription isolation, sequence continuity after restart, and upgrades from
the Phase 1 SQLite schema. Product feature tests cover prediction locking,
race handling and scoring, chat limits/moderation/persistence, grounded Q&A,
restart commentary recovery, bounded AI concurrency, historical backfill,
simulator cadence, queue priority, benchmark timestamp/filter behavior, and
Gemini transport handling. External AI calls use mocked transports.

The current suite collects 57 tests. `python -m compileall -q app tests scripts`
succeeded, and the synchronous subset passed (20 passed, 37 async
tests deselected). Full-suite and focused async pytest runs produced no output
for over ten minutes in this Windows sandbox and were stopped; no full-suite
pass is claimed. The sandbox has previously stalled while initializing
Windows asyncio socket pairs, so API and WebSocket integration remain
unverified here. A separate isolated simulator-worker run persisted 20
deliveries at a three-second cadence: intervals ranged from 2.986 to 3.016
seconds (median 2.999 seconds).

## 50-client load test

Start the API in one terminal with the real three-second simulator cadence.
Set `ENABLE_PERF_TRACE=true` to include per-ball poll, enqueue, send, and
receipt stage timings in the report:

```powershell
cd backend
$env:DEMO_INTERVAL_SECONDS = "3"
$env:ENABLE_PERF_TRACE = "true"
uvicorn app.main:app
```

In another terminal:

```powershell
.\.venv\Scripts\python.exe scripts\load_test_websockets.py --clients 50 --balls 20
```

The script takes an initial cursor for subscription, waits until all clients
are connected and settled, then captures a new live baseline. Any events at or
below that baseline are explicitly ignored as replay, not counted as new live
delivery latency. It measures the server's UTC `createdAt` to client receipt
without capping or filtering latency values. With performance tracing enabled,
the report also separates persistence-to-poll, poll-to-enqueue,
enqueue-to-send, and send-to-receipt time. `withinOneSecond` requires all
clients, exactly the expected sequence window, zero errors/missing/duplicate/
out-of-order/unexpected deliveries, non-negative latency, and max latency
below 1,000 ms. Run it against an otherwise idle instance; other writers
change the expected sequence window.

The supplied pre-AI local baseline was 1,000/1,000 deliveries with zero
missing/duplicate/out-of-order events or client errors; p50 96.562 ms, p95
192.265 ms, p99 282.614 ms, max 284.634 ms, `withinOneSecond: true`.
The latest reported local regression was also 1,000/1,000 with no delivery
ordering/count errors, but p50 11,794.155 ms, p95 41,343.993 ms, p99
44,453.193 ms, max 48,204.882 ms, `withinOneSecond: false`. These are supplied
local results, not production results. The latest user-reported local run
delivered 1,000/1,000 events to 50 clients, with zero missing, duplicate, or
out-of-order deliveries and max latency 176.586 ms
(`withinOneSecond: true`). This is not a production deployment result.

### Regression diagnosis and mitigation

The inspected implementation created unbounded per-ball/backfill AI tasks,
repeated historical commentary scans in the event poller, used a new Gemini
HTTP client per request, and kept AI side events in the same FIFO as balls.
Poller database reads also held the per-match hub lock. These are confirmed
contention and queueing hazards in the hot path. The old benchmark also chose
its sequence baseline before clients connected, so events replayed during
connection setup could be counted as live latency. The exact contribution of
each mechanism to the supplied 48-second maximum needs the new stage trace and
a local rerun; it is not inferred from code inspection.

Mitigations are the durable two-worker AI queue with live-job priority,
ten-job historical batches, reused connection-limited Gemini client,
ball-priority bounded WebSocket queues, DB reads outside the hub lock,
incremental indexes, and the post-connect benchmark watermark. The current
sandbox cannot establish the API localhost connection or finish async tests,
so the earlier post-fix acceptance attempt was blocked. The latest user-reported
local benchmark is below one second; run the documented benchmark in the
deployment environment before treating production capacity as verified.

## Production and scale

Set `DATABASE_URL` to PostgreSQL and use a production `JWT_SECRET`. The
PostgreSQL advisory lock prevents multiple app workers from simulating the
same demo match. The database poller is intentionally simple and is not a
100,000-fan architecture.

For 100,000 concurrent fans, deploy horizontally scaled WebSocket gateways,
move event distribution to Redis Streams/Kafka or an equivalent durable
stream, retain PostgreSQL as the source of truth, and use a stream consumer
group or dedicated leader for simulation. Add backpressure and per-client
limits, connection draining, authentication/rate limits, observability, load
balancing, and capacity tests against the expected fan-out and reconnect
bursts. Do not poll PostgreSQL once per connected client.

## AI grounding and usage log

Configure `GEMINI_API_KEY` and `GEMINI_MODEL` for optional Gemini features; the
default model is `gemini-3.1-flash-lite`. Each committed delivery transaction
also writes a unique durable AI job. Two workers claim jobs from the indexed
database queue;
live jobs outrank historical recovery jobs. Historical commentary is enqueued
in batches of ten and recovered with deterministic verified fallbacks instead
of spending Gemini quota. Live background generations use a process-local
token bucket (two-request burst, then one request per 15 seconds) to bound
provider usage. Only two AI jobs can execute concurrently. Workers process
jobs after commit; live ball broadcasts do not wait for them.
Commentary has request timeouts and transient retries, is persisted by
`(match, cycle, innings, seq)`, and accepts only exact lines built from the
verified delivery; deterministic delivery-based text is the fallback.
Unfinished jobs are reclaimed after a worker lease expires. Startup backfills
persisted deliveries without completed commentary, including blank legacy
rows, so a restart during model generation does not permanently skip that
delivery. One reusable, connection-limited HTTP client serves Gemini calls.
The Google
`generateContent` REST request uses the configured model and API key; automated
transport tests validate the request/response path with a mocked HTTP
transport. No authenticated live Gemini request is claimed by those tests.
Innings summaries use persisted totals, legal balls, boundaries, extras, and
batter runs; only three exact fact-derived highlights can be stored. AI model
work does not delay delivery persistence or ball broadcast. The
transactional AI-job insert adds a small database write to each delivery.

The local chat moderator is `minuva/MiniLMv2-toxic-jigsaw-lite-onnx` at pinned
revision `82158a0b785a545700601d6a72634528f2b917c2` (Apache-2.0). Its
22,863,427-byte quantized ONNX file produces independent `toxic` and
`severe_toxic` scores; either score at or above 0.50 rejects a message. The
threshold was checked against a small targeted set, not broadly calibrated.
The app loads the model once at startup and performs CPU inference in a
two-worker executor with eight queued slots and a one-second timeout.
Obfuscated-text normalization is applied before scoring. Unsupported
non-Latin alphabetic text, inference errors, overload, or timeout fail closed
with HTTP 503; no rejected or unmoderated content is persisted or broadcast.
The model cache is configured with `MODERATION_MODEL_CACHE_DIR`. On first
startup the pinned model files download into that cache; a persistent Railway
volume avoids repeat downloads. The model weights are not committed.

A local Windows measurement showed 1,369 ms cached model loading and a
48.25 MB working-set increase (58.02 MB before, 106.26 MB after). All six safe
examples and seven abusive, threatening, profane, or obfuscated examples
matched expected decisions; inference measured 12.40 ms p50, 25.92 ms p95,
and 26.84 ms maximum (0.1970 CPU seconds total). These figures are local
observations, not Railway guarantees. The Apache-2.0 Toxic-BERT alternative
has six classification labels, about 438 MB of weights, and 110M parameters,
so the smaller MiniLM model was selected for CPU/RAM constraints. No GPU is
required; reserve at least 512 MB RAM for the Railway service and measure the
deployed image before lowering its memory limit.

Chat does not use Gemini. If local moderation is unavailable, the API returns
`503` and the message is neither stored nor broadcast; deterministic
commentary fallbacks never approve chat. Ask-the-match computes a
verified answer from database rows, sends only that answer plus the supported
question to Gemini, and accepts only an exact copy of the precomputed answer.
A model failure or hallucinated rewrite falls back to the deterministic answer.
Automated tests mock all external AI calls. Never commit API keys, JWT secrets,
or database credentials.

Feature status: prediction, leaderboard, local chat moderation, commentary,
grounded Q&A, and innings-summary backend paths are implemented. Gemini is an
optional enhancement and needs a valid key/model; local moderation and
deterministic score answers do not require it. Synthetic player identities
and process-local Ask rate limiting are documented limitations.

## Verified local benchmark

Previously verified local WebSocket results (not production deployment
results), with 50 concurrent clients and 20 balls: 1,000/1,000 deliveries
received; zero missing, duplicate, or out-of-order deliveries; zero client
errors; p50 96.562 ms, p95 192.265 ms, p99 282.614 ms, maximum 284.634 ms;
`withinOneSecond: true`. These are the supplied Phase 1/2 local results. A
post-feature run was attempted but could not be completed in this sandbox:
Python `socket.socketpair()` hung and the local API health check could not
connect. No post-feature benchmark result is claimed.

## Current limitations

- SQLite is supported only in single-process local development.
- Player names are synthetic placeholders, not real rosters; bowling figures,
  targets, and match-result rules are not implemented.
- Demo outcomes are weighted random events, not a physical ball simulator.
- Every app process polls stored events; high fan-out needs a broker/stream.
- The simulator currently runs in the API process, guarded by a PostgreSQL
  advisory leader lock in production.
- Admin provisioning and production authentication/authorization policies
  remain deployment work.
- Ask rate limiting is process-local and requires shared storage for a
  multi-worker deployment. Chat fails closed when its local model is
  unavailable; non-Latin alphabetic messages currently receive HTTP 503.

## Security

Never commit `.env`, tokens, or credentials. Signup always creates a fan; do
not expose an admin role through signup.
