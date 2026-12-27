# Krikbuzz Live — Phase 2 architecture

```mermaid
flowchart LR
    Fans[Fans / browser clients] -->|HTTP + WS| API[FastAPI application]
    API -->|SQLAlchemy| DB[(PostgreSQL production<br/>SQLite single-process dev)]
    Sim[Simulator worker] -->|transaction: lock + sequence + ball insert| DB
    DB -->|poll committed balls| Poll[Per-process event poller]
    DB -->|durable prioritized jobs| AI[Two bounded AI workers]
    AI --> DB
    DB -->|persisted side-event outbox| Poll
    Poll --> Hub[Match-isolated hub]
    Hub --> Q1[Bounded client queue]
    Hub --> Q2[Bounded client queue]
    Q1 --> Fans
    Q2 --> Fans
```

## Components and persistence

- `app/models/entities.py` defines users, matches, balls, and existing product
  tables. Ball rows are append-only events with `(match_id, seq)` uniqueness.
- `app/services/balls.py` owns delivery generation, match state transitions,
  synthetic batter tracking, prediction settlement, serialization, and
  scorecard calculations.
- `app/api/matches.py` preserves match/history/simulation routes and adds the
  scorecard endpoint.
- `app/api/engagement.py` owns prediction, leaderboard, chat, and deterministic
  grounded question routes.
- `app/services/ai.py` wraps optional Gemini generation with timeouts/retries.
- `app/services/moderation.py` loads a pinned local ONNX toxicity classifier
  once per application and runs CPU inference through a bounded executor.
- `app/services/ai_features.py` generates persisted, fact-allowlisted
  commentary and innings highlights without blocking delivery.
- `app/services/ai_queue.py` stores work durably, runs two concurrent workers,
  prioritizes live jobs, and backfills history in bounded batches.
- `app/main.py` owns application lifecycle, simulator leadership, WebSocket
  subscriptions, the ball and side-event poller, and bounded client queues.
- `app/core/db.py` creates tables and applies additive upgrades to existing
  Phase 1 databases.

The existing Phase 1 schema is upgraded without dropping match/ball rows.
Previously stored zero-based over numbers are shifted to one-based numbering
once, when the new `ball` column is first added.
Chat, leaderboard, commentary, and summary messages use a persistent realtime
outbox. Ball `seq` remains the replay cursor; non-ball events have independent
`eventId` values and do not advance it.

## Simulator and sequence assignment

The match row is selected `FOR UPDATE`; the next sequence is the match's
persisted `last_seq + 1`. The delivery row, match counters, and sequence
watermark are committed in one transaction. A database unique constraint
rejects duplicate `(match_id, seq)` values even if a writer has a bug.

PostgreSQL uses a session advisory lock to elect a single simulator leader.
The leader's writes use the same connection that owns the lock, so a lost
leader connection also stops writes. Other application instances retry for
leadership. SQLite uses a non-blocking OS file lock beside the database so
multiple API processes sharing the same SQLite file cannot run competing
simulators; process exit automatically releases the lock.
The demo worker supports `SIMULATION_MODE=challenge` (steady three-second
cadence) and `SIMULATION_MODE=realistic` (configurable randomized delivery
pauses plus 25s over breaks and 45s innings breaks), persisting a
server-authoritative `next_delivery_at` timestamp on the `Match` row without
blocking WebSockets, API requests, or AI jobs.

Every `Ball` distinguishes:

- `runs`: total delivery runs added to the team total
- `batter_runs`: runs credited to the batter
- `extras`: extras added to the team total
- `legal`: whether the delivery advances the over
- `wicket`: whether a wicket fell
- `cycle`, `innings`, `over`, `ball`: match and delivery position

Wides and no-balls add one extra run and do not advance legal balls. A completed
innings transitions to innings two at the next delivery; after the second
innings is complete, the following delivery starts a new cycle. The global
match sequence is retained across both transitions and server restarts.

## Scorecards

The scorecard query reads the current match cycle and innings from persisted
balls. Runs and extras are summed from delivery totals, wickets are counted,
and legal balls are counted independently. Overs use `legalBalls // 6` and
`legalBalls % 6`; run rate is `runs * 6 / legalBalls` and is zero before the
first legal ball. An innings of 20 overs or 10 wickets is complete. Synthetic
batter names and batter-run totals are stored per delivery. Strike rotates on
odd batter runs and at the end of a legal over; wickets replace the striker
with the next synthetic batter. These identities are placeholders, not actual
player data.

## Predictions and settlement

Prediction writes and delivery starts lock the same match row on PostgreSQL;
the existing process-wide SQLite delivery lock also serializes local
prediction submissions and simulation. The database enforces uniqueness over
fan, match, cycle, innings, and over. `eligible_prediction_target()` computes
the upcoming over (`current_over + 1` once `current_over` has started, or
innings 2 over 1 during the final over/break of innings 1), remaining open
during breaks and locking atomically before the first delivery (including
illegal deliveries) of the target over. At six legal balls or
an innings end, one transaction totals `Ball.runs` (including extras), assigns
10/3/0 for exact/adjacent/other buckets, and writes a leaderboard outbox
event. If the innings stops mid-over, its partial over is settled using the
recorded total to that point. A null points value is the unsettled marker, so
subsequent deliveries cannot settle it twice.

## Chat, Q&A, and AI grounding

Chat rows are match-scoped and durable. Posting requires JWT, passes a rolling
five-per-ten-seconds per-user check, then receives local toxicity moderation
before a row or broadcast event is created. Moderation errors fail closed with
HTTP 503; rejected/invalid messages never enter the outbox. The HTTP history
query is match-isolated and paginated by message ID.

Ask-the-match validates and rate-limits input, refuses prompt-override patterns
and unsupported topics, then computes answers from current-cycle innings
deliveries. A supported question and its precomputed verified answer can be
sent to Gemini; only an exact copy of the precomputed answer is accepted. A
model failure or rewrite falls back to the computed answer. Score, wickets,
legal-ball run rate, fours/sixes, recent deliveries, and synthetic batter
totals are the supported facts. Batter identity is persisted on each delivery
to make the top-scorer query deterministic.

The delivery transaction writes one unique, durable AI job beside each ball
and a summary job when an innings ends; no model request runs inside that
transaction. Two async workers claim jobs from the indexed database queue.
Fresh live jobs use higher priority than historical recovery jobs. On restart,
pending jobs older than ten seconds are demoted to historical priority, so a
long outage backlog cannot delay commentary for current deliveries. Backfill
adds at most ten old missing/blank-commentary jobs per batch. Only those two
workers can generate AI commentary at once; unfinished claims are released on
graceful shutdown and reclaimed after the lease expires on a crash/restart.

Workers use only verified delivery fields, accept exact allowlisted lines, and
persist whether each commentary line came from Gemini or the deterministic
fallback. Historical recovery always uses the verified deterministic fallback
and does not consume Gemini quota. Live background generation has a small
process-local token bucket (burst of two, then one request per 15 seconds) to
bound provider usage; local chat moderation does not use Gemini. Commentary
and its realtime outbox event commit together. Summary generation
uses persisted innings facts and the same durable queue; incomplete legacy
summary rows are also backfilled. The Gemini HTTP client is reused per event
loop and caps connections. `GEMINI_API_KEY` and `GEMINI_MODEL` configure the
model (default `gemini-3.1-flash-lite`); API retries and request timeouts are bounded.
Long server-provided 429 retry windows open a bounded global generation
circuit. Gemini failures do not affect local moderation. Ask requests use
deterministic database answers when the optional Gemini enhancement is
unavailable.
Ask responses keep the `{"answer":"..."}` JSON contract and expose answer
provenance through `X-Answer-Source`.

## Local chat moderation - Phase A

Chat moderation uses `minuva/MiniLMv2-toxic-jigsaw-lite-onnx`, Apache-2.0,
revision `82158a0b785a545700601d6a72634528f2b917c2`. The selected quantized
ONNX weights are 22,863,427 bytes and have two independent sigmoid outputs,
mapped from the pinned model config to `toxic` and `severe_toxic`. Both scores
at or above 0.50 reject a message with HTTP 422. The 0.50 cutoff was checked
against a small, targeted set of safe cricket banter, profanity, threats, and
obfuscated insults; it is not a broad calibration or accuracy claim. Unicode,
common leetspeak, repeated characters, punctuation, and spaced-letter variants
are normalized and scored conservatively. Unsupported non-Latin alphabetic
text, inference errors, overload, and timeouts fail closed with HTTP 503.
Rejected or unmoderated messages are never persisted or broadcast.

The model is downloaded at its pinned revision and loaded once during app
startup, independently of the simulator and durable AI-job workers. It runs
CPU-only with ONNX sequential execution and one intra-op/inter-op thread, two
inference workers, eight additional bounded queue slots, and a one-second
inference timeout. The Hugging Face cache is controlled by
`MODERATION_MODEL_CACHE_DIR`; mount a persistent Railway volume at that path
to avoid re-downloading on deploy. Do not commit model weights. A local
Windows measurement took 1,369 ms for cached model loading, increased process
working set by 48.25 MB (58.02 MB before, 106.26 MB after), and measured
single-inference p50/p95/max latency of 12.40/25.92/26.84 ms across 13 targeted
examples (0.1970 CPU seconds total). All six safe examples and seven abusive,
threatening, profane, or obfuscated examples matched expected decisions.
These are local observations, not Railway guarantees. The small model was
preferred over Apache-2.0
`unitary/toxic-bert` (about 438 MB of weights and 110M parameters) for its
smaller CPU footprint. A Railway deployment should provide CPU access and
reserve at least 512 MB RAM for the API, model, and runtime headroom; measure
the actual service image before setting a lower memory limit.

## Performance regression diagnosis and changes

The supplied local comparison regressed from p50/p95/p99/max
96.562/192.265/282.614/284.634 ms to
11,794.155/41,343.993/44,453.193/48,204.882 ms. Both supplied runs received
1,000/1,000 deliveries with no ordering/count errors; the regression exceeded
one second. These are local results, not production measurements.

Code inspection confirmed several latency-amplifying mechanisms in the prior
path: one unbounded asyncio task was created per ball (and per backfill row),
each Gemini call created a new client and could spend up to three request
timeouts retrying, historical backfill repeatedly queried the old-ball join
from the live poll cycle, and the per-client FIFO let side events queue ahead
of live balls. The poller also awaited database reads while holding the
per-match hub lock and queried match IDs/side-event watermarks every cycle.
The benchmark captured its start sequence before the 50 clients connected, so
balls created during connection setup could be replayed and incorrectly
counted as live latency. That is a confirmed measurement flaw; without an
instrumented post-fix run, the exact share of the reported 48-second maximum
attributable to each server mechanism cannot be claimed.

The current path uses a persistent two-worker AI queue, ten-job historical
batches, a reused connection-limited Gemini client, and ball-priority bounded
WebSocket queues. Poller reads now happen outside the hub lock, match IDs are
refreshed once per second, idle matches no longer trigger repeated outbox
watermark queries, and incremental ball/outbox queries have composite indexes.
Chat and Ask database work is moved off the async request loop. With
`ENABLE_PERF_TRACE=true`, each ball reports persistence-to-poll,
poll-to-enqueue, enqueue-to-send, and send-to-receipt durations; transaction
duration is also logged.

The benchmark now waits for all clients to connect, captures a fresh live
sequence watermark, excludes only events at or below that watermark as replay,
and includes every measured live event without capping or dropping latency
values. Its pass flag requires the complete expected sequence set, zero
client errors/missing/duplicate/out-of-order/unexpected events, and max latency
below 1,000 ms.

## WebSocket fan-out and replay/live handoff

`WS /ws?matchId=demo&since=120` reads persisted rows above the client's
sequence in ascending order. The per-match async lock is the subscription
barrier:

1. The WebSocket handler acquires the match barrier.
2. It queries and sends history after `since`.
3. It registers the client with the highest replayed sequence.
4. It releases the barrier; the poller uses the same barrier to enqueue live
   events.

The database replay query happens while the barrier is held. A delivery
committed after that query is visible to the next poll. If the poller already
read an event before the subscription acquired the barrier, its later
broadcast is deduplicated against the client's sequence watermark. This
avoids the query-then-register race without holding a database transaction
open while writing to a socket. Clients should still deduplicate by `seq`.

The poller reads committed rows from shared storage, so each application
instance can fan out events to its own subscribers. Each WebSocket has an
independent bounded queue and sender task. A slow client cannot block the
poller or other clients; when its queue fills it is closed and must reconnect
from its last successfully processed sequence.

## AI Provider Routing, Budgets, and Event Prioritization

`app/services/ai.py` supports ordered primary/secondary generation providers via
`AI_PROVIDER` (default `groq,gemini`), with provider-specific circuit breakers
and rate-limit windows. To remain sustainable under a 100 requests/day provider
quota across restarts:

- `ai_provider_usage` persists per-provider, per-UTC-day counters
  (`background_requests`, `interactive_requests`, `total_requests`) and
  `rate_limited_until` timestamps across all models of that provider.
- Every actual HTTP `POST` request (including retries) consumes from the
  provider's daily budget; `x-ratelimit-remaining-requests: 0`,
  `x-ratelimit-reset-requests`, and `Retry-After` headers persist the cooldown
  window to `ai_provider_usage`.
- `AI_DAILY_BACKGROUND_BUDGET` (default `70`) caps background commentary
  requests, reserving remaining `AI_DAILY_TOTAL_BUDGET` (default `100`) capacity
  for interactive Ask-the-Match questions, innings summaries, and retries.
- `create_commentary` prioritizes significant cricket events (wickets and
  boundaries) for generative commentary and routes routine deliveries directly
  to deterministic verified fallback (`source="fallback"`).

## Restart behavior and status

Startup creates `demo` if it is absent, migrates existing tables additively,
and reconciles `matches.last_seq` upward against the largest stored delivery.
It never resets sequence values. On restart, the PostgreSQL advisory lock is
released by the old connection; one worker becomes leader. Reconnecting clients
replay rows from durable ball history. The `demo` match is continuously
restarted by incrementing `cycle`, not by deleting or renumbering history.

## Validation and runbooks

From `backend`:

```powershell
.\.venv\Scripts\python.exe -m pytest -q
uvicorn app.main:app
.\.venv\Scripts\python.exe scripts\load_test_websockets.py --clients 50 --balls 20
```

The load test reports connected clients, the live baseline sequence, ignored
replay count, expected/received deliveries, missing/duplicate/out-of-order
counts, p50/p95/p99/min/max latency, and optional per-stage timings. A passing
result must come from running the script against a live server; it is not
inferred from test coverage.

The previously verified **local-only** 50-client/20-ball results were
1,000/1,000 delivered, zero missing/duplicate/out-of-order events, zero client
errors, p50 96.562 ms, p95 192.265 ms, p99 282.614 ms, maximum 284.634 ms, and
`withinOneSecond: true`. The latest supplied local result was 1,000/1,000,
zero ordering/count errors, p50 11,794.155 ms, p95 41,343.993 ms, p99
44,453.193 ms, maximum 48,204.882 ms, and `withinOneSecond: false`. Neither is
a production deployment result. The post-fix benchmark could not be executed
in this sandbox because the local API health check could not connect.

## Phase 5 frontend data flow

`frontend/` is a separate React, TypeScript, Vite, Tailwind CSS, React Router,
and Lucide React client. `VITE_API_BASE_URL` configures HTTP; the WebSocket URL
is configured by `VITE_WS_BASE_URL` or derived from HTTP (`http` to `ws`,
`https` to `wss`). The browser loads the scoreboard, persisted balls,
leaderboard, and chat history through the existing routes, then connects to
`WS /ws` with the latest ball sequence.

The client applies ball events strictly in increasing sequence order,
deduplicates prior sequences, and repairs gaps through the existing balls
history route before advancing its replay cursor. Commentary is keyed by
`(cycle, innings, seq)`; chat, leaderboard, and innings-summary events are
processed independently and do not advance the ball cursor. Reconnects use
capped exponential backoff and resume at the last successfully applied ball.

Signup/login use the existing auth contract; the JWT is held in browser
session storage, not credentials. Match viewing remains public. Authenticated
prediction and chat requests send the bearer token. Chat is shown as posted
only after a successful API response. The backend has no prediction-history
route, so a submitted selection is retained as browser UI state. Batter totals
and boundary counts are derived from persisted deliveries; the client does not
invent missing scorecard fields. Ask answers, commentary, and innings
highlights are displayed only when returned by the backend.

On desktop, the dashboard places the live feed beside engagement panels. On
mobile, the scoreboard stays visible above feature tabs for live commentary,
predictions, leaderboard, chat, and Ask AI. Setup and validation commands are
documented in `backend/README.md`.

## Limits and next scale step

The poller is a simple per-process database consumer and the simulator still
runs inside an API process. The latest regression has not yet been remeasured
after these changes, so the one-second acceptance target remains unverified.
SQLite is single-process only. Batter identities
are synthetic rather than real roster data; bowling figures, targets, and
match results are not modelled. Random outcomes are a demo generator, not a
match simulation model. Ask rate limiting is process-local.

The latest user-reported local WebSocket benchmark delivered 1,000/1,000
events across 50 concurrent clients, with zero missing, duplicate, or
out-of-order deliveries and maximum latency 176.586 ms
(`withinOneSecond: true`). This local result is not a production deployment
measurement.

For 100,000 concurrent fans, keep PostgreSQL as the durable source of truth
but replace per-process database polling with Redis Streams, Kafka, or another
durable fan-out stream. Run multiple stateless WebSocket gateways, enforce
per-user connection and queue limits, rate-limit reconnects, and test
connection-drain and replay bursts. Keep one simulator leader (or use a
partitioned worker group), instrument end-to-end persistence-to-client
latency, and capacity-test the database, broker, gateways, and network as a
single system.
