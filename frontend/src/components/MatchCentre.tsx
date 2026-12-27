import {
  Activity,
  ArrowUpRight,
  Award,
  Bot,
  Check,
  CircleHelp,
  Clock3,
  LoaderCircle,
  LockKeyhole,
  MessageCircle,
  Radio,
  RefreshCw,
  Send,
  Sparkles,
  Trophy,
  UserRound,
  WifiOff,
  Zap,
} from "lucide-react";
import {
  useCallback,
  useEffect,
  useMemo,
  useReducer,
  useRef,
  useState,
  type FormEvent,
  type ReactNode,
} from "react";
import { Link, useParams } from "react-router-dom";
import { useAuth } from "../auth/useAuth";
import { api, ApiError, createMatchSocketUrl } from "../lib/api";
import {
  ballKey,
  emptyLiveState,
  liveReducer,
  mergeChats,
} from "../lib/liveState";
import type {
  BallEvent,
  ConnectionStatus,
  LeaderboardEntry,
  Prediction,
  PredictionReceipt,
  SummaryEvent,
  LiveEvent,
} from "../lib/types";

const predictionOptions: { bucket: Prediction["bucket"]; label: string; hint: string }[] = [
  { bucket: "0-5", label: "0–5", hint: "Quiet over" },
  { bucket: "6-10", label: "6–10", hint: "Building" },
  { bucket: "11+", label: "11+", hint: "Big over" },
];

const mobileTabs = [
  { id: "commentary", label: "Live", icon: Activity },
  { id: "predictions", label: "Predict", icon: Zap },
  { id: "leaderboard", label: "Ranks", icon: Trophy },
  { id: "chat", label: "Chat", icon: MessageCircle },
  { id: "ask", label: "Ask AI", icon: Sparkles },
];

type MobileTab = (typeof mobileTabs)[number]["id"];

function readStoredPrediction(key: string): PredictionReceipt | null {
  try {
    const value: unknown = JSON.parse(localStorage.getItem(key) || "null");
    if (
      typeof value === "object" &&
      value !== null &&
      "id" in value &&
      "bucket" in value &&
      "cycle" in value &&
      "innings" in value &&
      "over" in value &&
      "baselinePoints" in value &&
      "settledPoints" in value
    ) {
      return value as PredictionReceipt;
    }
  } catch {
    localStorage.removeItem(key);
  }
  return null;
}

function predictionStorageKey(
  userId: number,
  matchId: string,
  cycle: number,
  innings: number,
  over: number,
): string {
  return `krikbuzz-prediction:${userId}:${matchId}:${cycle}:${innings}:${over}`;
}

function readRecentPredictions(
  userId: number,
  matchId: string,
  cycle: number,
  excludeInnings: number,
  excludeOver: number,
): PredictionReceipt[] {
  const prefix = `krikbuzz-prediction:${userId}:${matchId}:${cycle}:`;
  const items: PredictionReceipt[] = [];
  try {
    for (let index = 0; index < localStorage.length; index += 1) {
      const key = localStorage.key(index);
      if (!key || !key.startsWith(prefix)) continue;
      const item = readStoredPrediction(key);
      if (
        item &&
        !(item.innings === excludeInnings && item.over === excludeOver)
      ) {
        items.push(item);
      }
    }
  } catch {
    return [];
  }
  return items
    .sort((a, b) => b.innings - a.innings || b.over - a.over)
    .slice(0, 3);
}

function initials(value: string): string {
  return value
    .trim()
    .split(/\s+/)
    .slice(0, 2)
    .map((part) => part[0]?.toUpperCase() ?? "")
    .join("");
}

function formatTime(value: string): string {
  const date = parseTimestamp(value);
  if (Number.isNaN(date.getTime())) return "Just now";
  return new Intl.DateTimeFormat(undefined, {
    hour: "numeric",
    minute: "2-digit",
  }).format(date);
}

function parseTimestamp(value: string): Date {
  const withTimezone = /(?:Z|[+-]\d{2}:\d{2})$/i.test(value);
  return new Date(withTimezone ? value : `${value}Z`);
}

function formatAgo(value: string | null, now: number): string {
  if (!value) return "Waiting for the first delivery";
  const seconds = Math.max(0, Math.floor((now - parseTimestamp(value).getTime()) / 1000));
  if (!Number.isFinite(seconds)) return "Recently";
  if (seconds < 5) return "Just updated";
  if (seconds < 60) return `Updated ${seconds}s ago`;
  return `Updated ${Math.floor(seconds / 60)}m ago`;
}

function formatBall(ball: BallEvent): string {
  if (ball.wicket) return "Wicket";
  if (ball.extrasType === "wide") return "Wide · +1";
  if (ball.extrasType === "no-ball") return "No-ball · +1";
  if (ball.batterRuns === 4) return "FOUR";
  if (ball.batterRuns === 6) return "SIX";
  return `${ball.runs} ${ball.runs === 1 ? "run" : "runs"}`;
}

function statusPresentation(status: ConnectionStatus) {
  if (status === "live") return { label: "LIVE", icon: Radio };
  if (status === "offline") return { label: "OFFLINE", icon: WifiOff };
  if (status === "reconnecting") return { label: "RECONNECTING", icon: RefreshCw };
  return { label: "CONNECTING", icon: LoaderCircle };
}

export function MatchCentre() {
  const { matchId = "demo" } = useParams();
  const { auth } = useAuth();
  const [state, dispatch] = useReducer(liveReducer, emptyLiveState);
  const [loading, setLoading] = useState(true);
  const [loadError, setLoadError] = useState("");
  const [retry, setRetry] = useState(0);
  const [activeTab, setActiveTab] = useState<MobileTab>("commentary");
  const [now, setNow] = useState(Date.now());
  const [batterScores, setBatterScores] = useState<Record<string, number>>({});
  const [boundaryScores, setBoundaryScores] = useState<
    Record<string, { fours: number; sixes: number }>
  >({});
  const [prediction, setPrediction] = useState<PredictionReceipt | null>(null);
  const [recentPredictions, setRecentPredictions] = useState<PredictionReceipt[]>([]);
  const [predictionBusy, setPredictionBusy] = useState(false);
  const [predictionError, setPredictionError] = useState("");
  const [chatDraft, setChatDraft] = useState("");
  const [chatBusy, setChatBusy] = useState(false);
  const [chatError, setChatError] = useState("");
  const [question, setQuestion] = useState("");
  const [answer, setAnswer] = useState("");
  const [askError, setAskError] = useState("");
  const [askBusy, setAskBusy] = useState(false);
  const [answerSource, setAnswerSource] = useState<
    "gemini" | "groq" | "scorebook" | "unknown" | null
  >(null);
  const [nowMs, setNowMs] = useState(() => Date.now());
  const [historyVersion, setHistoryVersion] = useState(0);
  const cursorRef = useRef(0);
  const pendingBallsRef = useRef(new Map<number, BallEvent>());
  const drainingRef = useRef(false);
  const socketGenerationRef = useRef(0);
  const refreshRef = useRef<Promise<void> | null>(null);
  const refreshQueuedRef = useRef(false);
  const predictionRef = useRef(false);

  const updateScoreboard = useCallback(async () => {
    if (refreshRef.current) {
      refreshQueuedRef.current = true;
      return refreshRef.current;
    }
    const refresh = api
      .scoreboard(matchId)
      .then((scoreboard) => dispatch({ type: "scoreboard", scoreboard }))
      .catch(() => undefined)
      .finally(() => {
        if (refreshRef.current === refresh) refreshRef.current = null;
        if (refreshQueuedRef.current) {
          refreshQueuedRef.current = false;
          void updateScoreboard();
        }
      });
    refreshRef.current = refresh;
    return refresh;
  }, [matchId]);

  useEffect(() => {
    let cancelled = false;
    setLoading(true);
    setLoadError("");
    cursorRef.current = 0;
    pendingBallsRef.current.clear();
    dispatch({ type: "connection", status: "connecting" });

    async function load() {
      try {
        const [scoreboard, ballResult, leaderboard, chatResult] =
          await Promise.all([
            api.scoreboard(matchId),
            api.balls(matchId, 0),
            api.leaderboard(matchId).catch(() => null),
            api.chatHistory(matchId).catch(() => null),
          ]);
        if (cancelled) return;
        const orderedBalls = [...ballResult.balls].sort((a, b) => a.seq - b.seq);
        const latestSeq = Math.max(scoreboard.lastSeq, orderedBalls.at(-1)?.seq ?? 0);
        cursorRef.current = latestSeq;
        dispatch({
          type: "hydrate",
          scoreboard,
          balls: orderedBalls,
        });
        if (leaderboard) dispatch({ type: "event", event: { ...leaderboard, type: "leaderboard" } });
        if (chatResult) dispatch({ type: "chats", chats: chatResult.messages });

        const activeBalls = orderedBalls.filter(
          (ball) =>
            ball.cycle === (orderedBalls.at(-1)?.cycle ?? scoreboard.lastDelivery?.cycle) &&
            ball.innings === scoreboard.innings,
        );
        const scores: Record<string, number> = {};
        const boundaries: Record<string, { fours: number; sixes: number }> = {};
        for (const ball of orderedBalls) {
          const key = `${ball.cycle}:${ball.innings}`;
          boundaries[key] ??= { fours: 0, sixes: 0 };
          if (ball.batterRuns === 4) boundaries[key].fours += 1;
          if (ball.batterRuns === 6) boundaries[key].sixes += 1;
        }
        for (const ball of activeBalls) {
          if (!ball.batterName) continue;
          const key = `${ball.cycle}:${ball.innings}:${ball.batterName}`;
          scores[key] = (scores[key] ?? 0) + ball.batterRuns;
        }
        setBatterScores(scores);
        setBoundaryScores(boundaries);
        setLoading(false);
      } catch (error) {
        if (cancelled) return;
        setLoadError(
          error instanceof Error ? error.message : "Could not load this match.",
        );
        setLoading(false);
      }
    }

    void load();
    return () => {
      cancelled = true;
    };
  }, [matchId, retry]);

  useEffect(() => {
    const timer = window.setInterval(() => setNow(Date.now()), 15_000);
    return () => window.clearInterval(timer);
  }, []);

  const drainBalls = useCallback(async () => {
    if (drainingRef.current) return;
    drainingRef.current = true;
    try {
      while (pendingBallsRef.current.size > 0) {
        const nextSeq = cursorRef.current + 1;
        const next = pendingBallsRef.current.get(nextSeq);
        if (next) {
          pendingBallsRef.current.delete(nextSeq);
          dispatch({ type: "event", event: next });
          cursorRef.current = nextSeq;
          setBatterScores((current) => {
            if (!next.batterName) return current;
            const key = `${next.cycle}:${next.innings}:${next.batterName}`;
            return {
              ...current,
              [key]: (current[key] ?? 0) + next.batterRuns,
            };
          });
          setBoundaryScores((current) => {
            const key = `${next.cycle}:${next.innings}`;
            const totals = current[key] ?? { fours: 0, sixes: 0 };
            return {
              ...current,
              [key]: {
                fours: totals.fours + Number(next.batterRuns === 4),
                sixes: totals.sixes + Number(next.batterRuns === 6),
              },
            };
          });
          void updateScoreboard();
          continue;
        }
        const recovered = await api.balls(matchId, cursorRef.current);
        if (recovered.balls.length === 0) break;
        for (const ball of recovered.balls) {
          if (ball.seq > cursorRef.current) {
            pendingBallsRef.current.set(ball.seq, ball);
          }
        }
        if (!pendingBallsRef.current.has(nextSeq)) break;
      }
    } catch {
      // Leave queued deliveries intact; a later event or reconnect retries replay.
    } finally {
      drainingRef.current = false;
    }
  }, [matchId, updateScoreboard]);

  useEffect(() => {
    if (loading || loadError) return;
    let disposed = false;
    let socket: WebSocket | null = null;
    let reconnectTimer = 0;
    let attempt = 0;
    const generation = ++socketGenerationRef.current;

    const connect = () => {
      if (disposed || generation !== socketGenerationRef.current) return;
      dispatch({
        type: "connection",
        status: attempt === 0 ? "connecting" : "reconnecting",
      });
      socket = new WebSocket(createMatchSocketUrl(matchId, cursorRef.current));
      const currentSocket = socket;
      let openedAt = 0;
      currentSocket.onopen = () => {
        openedAt = Date.now();
        dispatch({ type: "connection", status: "live" });
      };
      currentSocket.onmessage = (message) => {
        let event: { type?: string; [key: string]: unknown };
        try {
          event = JSON.parse(String(message.data)) as typeof event;
        } catch {
          return;
        }
        if (event.type === "ball") {
          const ball = event as unknown as BallEvent;
          if (ball.seq > cursorRef.current) {
            pendingBallsRef.current.set(ball.seq, ball);
            void drainBalls();
          }
          return;
        }
        dispatch({ type: "event", event: event as LiveEvent });
        if (event.type === "chat") {
          setHistoryVersion((value) => value + 1);
        }
      };
      currentSocket.onclose = () => {
        if (disposed) return;
        dispatch({ type: "connection", status: "reconnecting" });
        if (openedAt && Date.now() - openedAt > 5000) attempt = 0;
        const delay = Math.min(30_000, 500 * 2 ** Math.min(attempt, 6));
        attempt += 1;
        reconnectTimer = window.setTimeout(connect, delay);
      };
      currentSocket.onerror = () => currentSocket.close();
    };

    connect();
    return () => {
      disposed = true;
      window.clearTimeout(reconnectTimer);
      socketGenerationRef.current += 1;
      if (socket) {
        socket.onopen = null;
        socket.onmessage = null;
        socket.onclose = null;
        socket.onerror = null;
        socket.close();
      }
    };
  }, [drainBalls, loadError, loading, matchId]);

  useEffect(() => {
    const nextDeliveryAt = state.scoreboard?.nextDeliveryAt;
    if (!nextDeliveryAt || !Number.isFinite(Date.parse(nextDeliveryAt))) {
      return;
    }
    setNowMs(Date.now());
    const timer = window.setInterval(() => {
      setNowMs(Date.now());
    }, 1000);
    return () => window.clearInterval(timer);
  }, [state.scoreboard?.nextDeliveryAt]);

  useEffect(() => {
    if (!auth || !state.scoreboard) {
      setPrediction(null);
      setRecentPredictions([]);
      return;
    }
    const scoreboard = state.scoreboard;
    const currentCycle =
      state.leaderboard?.cycle ?? scoreboard.lastDelivery?.cycle ?? 1;
    const targetInnings =
      scoreboard.predictionTarget?.innings ?? scoreboard.innings;
    const targetOver =
      scoreboard.predictionTarget?.over ??
      Math.floor(scoreboard.legalBalls / 6) + 1;
    const key = predictionStorageKey(
      auth.user.id,
      matchId,
      currentCycle,
      targetInnings,
      targetOver,
    );
    setPrediction(readStoredPrediction(key));
    setRecentPredictions(
      readRecentPredictions(
        auth.user.id,
        matchId,
        currentCycle,
        targetInnings,
        targetOver,
      ),
    );
    setPredictionError("");
  }, [
    auth,
    matchId,
    state.leaderboard?.cycle,
    state.scoreboard,
    state.scoreboard?.innings,
    state.scoreboard?.legalBalls,
    state.scoreboard?.predictionTarget?.innings,
    state.scoreboard?.predictionTarget?.over,
  ]);

  useEffect(() => {
    if (!auth || historyVersion === 0) return;
    let cancelled = false;
    void api
      .chatHistory(matchId)
      .then(({ messages }) => {
        if (!cancelled) dispatch({ type: "chats", chats: messages });
      })
      .catch(() => undefined);
    return () => {
      cancelled = true;
    };
  }, [auth, historyVersion, matchId]);

  const scoreboard = state.scoreboard;
  const cycle = state.leaderboard?.cycle ?? scoreboard?.lastDelivery?.cycle ?? 1;
  const currentOver =
    scoreboard?.currentOver ??
    (scoreboard ? Math.floor(scoreboard.legalBalls / 6) + 1 : 1);
  const predictionTarget = scoreboard?.predictionTarget ?? null;
  const targetInnings = predictionTarget?.innings ?? scoreboard?.innings ?? 1;
  const eligibleOver =
    predictionTarget?.over ??
    (scoreboard ? Math.floor(scoreboard.legalBalls / 6) + 1 : 1);
  const predictionOpen = Boolean(scoreboard?.predictionTarget?.open);
  const matchPhase = scoreboard?.phase ?? scoreboard?.status ?? "live";
  const nextDeliveryMs =
    scoreboard?.nextDeliveryAt && Number.isFinite(Date.parse(scoreboard.nextDeliveryAt))
      ? Date.parse(scoreboard.nextDeliveryAt)
      : null;
  const countdownSeconds =
    nextDeliveryMs !== null
      ? Math.max(0, Math.ceil((nextDeliveryMs - nowMs) / 1000))
      : null;
  const ownPoints =
    auth && state.leaderboard
      ? state.leaderboard.leaderboard.find(
          (row) => row.userId === auth.user.id,
        )?.points ?? 0
      : null;

  const currentBalls = useMemo(
    () =>
      state.balls.filter(
        (ball) =>
          ball.cycle === cycle && ball.innings === scoreboard?.innings,
      ),
    [cycle, scoreboard?.innings, state.balls],
  );
  const boundaries = useMemo(
    () => boundaryScores[`${cycle}:${scoreboard?.innings}`] ?? { fours: 0, sixes: 0 },
    [boundaryScores, cycle, scoreboard?.innings],
  );
  const status = statusPresentation(state.connection);
  const StatusIcon = status.icon;

  async function submitPrediction(bucket: Prediction["bucket"]) {
    if (
      !auth ||
      !scoreboard ||
      predictionBusy ||
      predictionRef.current ||
      !predictionOpen
    ) {
      return;
    }
    predictionRef.current = true;
    setPredictionBusy(true);
    setPredictionError("");
    try {
      let baselinePoints = ownPoints ?? 0;
      try {
        const latestLeaderboard = await api.leaderboard(matchId);
        dispatch({
          type: "event",
          event: { ...latestLeaderboard, type: "leaderboard" },
        });
        baselinePoints =
          latestLeaderboard.leaderboard.find(
            (row) => row.userId === auth.user.id,
          )?.points ?? 0;
      } catch {
        // Use the latest available total if the optional refresh fails.
      }
      const result = await api.predict(
        matchId,
        auth.token,
        targetInnings,
        eligibleOver,
        bucket,
      );
      const receipt: PredictionReceipt = {
        ...result,
        baselinePoints,
        settledPoints: result.points,
      };
      const key = predictionStorageKey(
        auth.user.id,
        matchId,
        result.cycle,
        result.innings,
        result.over,
      );
      localStorage.setItem(key, JSON.stringify(receipt));
      setPrediction(receipt);
    } catch (error) {
      if (error instanceof ApiError && error.status === 409) {
        setPredictionError(
          "This over has just locked or your prediction is already recorded. Refreshing match state…",
        );
        void updateScoreboard();
      } else {
        setPredictionError(
          error instanceof Error ? error.message : "Prediction could not be saved.",
        );
      }
    } finally {
      predictionRef.current = false;
      setPredictionBusy(false);
    }
  }

  useEffect(() => {
    if (
      !prediction ||
      prediction.settledPoints !== null ||
      !state.leaderboard
    ) {
      return;
    }
    const settledEvent = state.leaderboard;
    if (
      settledEvent.cycle !== prediction.cycle ||
      settledEvent.leaderboard.length === 0
    ) {
      return;
    }
    const settled = state.balls.some(
      (ball) =>
        ball.cycle === prediction.cycle &&
        ball.innings === prediction.innings &&
        ball.over >= prediction.over + 1,
    ) || state.summaries.some(
      (summary) =>
        summary.cycle === prediction.cycle &&
        summary.innings === prediction.innings,
    ) || (
      state.scoreboard !== null &&
      (
        settledEvent.cycle > prediction.cycle ||
        (settledEvent.cycle === prediction.cycle &&
          (state.scoreboard.innings > prediction.innings ||
            (state.scoreboard.innings === prediction.innings &&
              Math.floor(state.scoreboard.legalBalls / 6) + 1 > prediction.over) ||
            ((state.scoreboard.status === "innings_break" ||
              state.scoreboard.status === "completed") &&
              state.scoreboard.wickets >= 10)))
      )
    );
    if (!settled) return;
    const total =
      settledEvent.leaderboard.find((row) => row.userId === auth?.user.id)
        ?.points ?? 0;
    const next = {
      ...prediction,
      settledPoints: Math.max(0, total - prediction.baselinePoints),
    };
    setPrediction(next);
    if (auth) {
      localStorage.setItem(
        predictionStorageKey(
          auth.user.id,
          matchId,
          next.cycle,
          next.innings,
          next.over,
        ),
        JSON.stringify(next),
      );
    }
  }, [
    auth,
    matchId,
    prediction,
    state.balls,
    state.leaderboard,
    state.scoreboard,
    state.summaries,
  ]);

  async function submitChat(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!auth || !chatDraft.trim() || chatBusy) return;
    setChatBusy(true);
    setChatError("");
    try {
      const posted = await api.postChat(matchId, auth.token, chatDraft.trim());
      dispatch({ type: "chats", chats: [posted] });
      setChatDraft("");
    } catch (error) {
      const statusCode = error instanceof ApiError ? error.status : 0;
      const fallback =
        statusCode === 422
          ? "This message was rejected by moderation."
          : statusCode === 429
            ? "You’re sending messages too quickly. Try again shortly."
            : statusCode === 503
              ? "Chat moderation is temporarily unavailable. Your message was not posted."
              : error instanceof Error
                ? error.message
                : "Message could not be sent.";
      setChatError(fallback);
    } finally {
      setChatBusy(false);
    }
  }

  async function submitQuestion(value: string) {
    const prompt = value.trim();
    if (!prompt || askBusy) return;
    setAskBusy(true);
    setAskError("");
    setAnswer("");
    setAnswerSource(null);
    setQuestion(prompt);
    try {
      const result = await api.ask(matchId, prompt);
      setAnswer(result.answer);
      setAnswerSource(result.source);
    } catch (error) {
      const code = error instanceof ApiError ? error.status : 0;
      setAskError(
        code === 422
          ? "That question can’t be answered from the match data available."
          : code === 429
            ? "Question limit reached. Please try again in a minute."
            : error instanceof Error
              ? error.message
              : "The assistant is unavailable right now.",
      );
    } finally {
      setAskBusy(false);
    }
  }

  const filteredChat = mergeChats([], state.chats);

  if (loading) {
    return (
      <div className="page-shell">
        <Header />
        <main className="page-content">
          <div className="score-skeleton" />
          <div className="skeleton-grid"><div /><div /><div /></div>
        </main>
      </div>
    );
  }

  if (loadError || !scoreboard) {
    return (
      <div className="page-shell">
        <Header />
        <main className="page-content">
          <section className="error-state">
            <WifiOff size={28} />
            <h1>Match centre unavailable</h1>
            <p>{loadError || "Scoreboard data is not available."}</p>
            <button className="button button-primary" onClick={() => setRetry((value) => value + 1)}>
              <RefreshCw size={16} /> Try again
            </button>
          </section>
        </main>
      </div>
    );
  }

  return (
    <div className="page-shell">
      <Header />
      <main className="page-content">
        <div className="breadcrumb">
          <span>Match centre</span><span className="crumb-dot" /> <span>Demo match</span>
          <span className="updated-copy"><Clock3 size={13} /> {formatAgo(state.updatedAt, now)}</span>
        </div>

        <section className="scoreboard-card" aria-label="Live scoreboard">
          <div className="scoreboard-topline">
            <div className={`connection-pill connection-${state.connection}`} aria-live="polite">
              <StatusIcon size={13} className={state.connection === "connecting" || state.connection === "reconnecting" ? "spin" : ""} />
              {status.label}
            </div>
            <div className="match-meta"><span>LIVE MATCH CENTRE</span><span className="meta-divider">/</span><span>INNINGS {scoreboard.innings}</span></div>
            <div className="cycle-label">Cycle {cycle}</div>
          </div>
          <div className="scoreboard-main">
            <div className="team-block">
              <div className="team-badge team-badge-a">{initials(scoreboard.teamA)}</div>
              <div><span className="team-overline">TEAM A</span><h2>{scoreboard.teamA}</h2></div>
            </div>
            <div className="score-block">
              <div className="score-line"><span>{scoreboard.runs}</span><span className="score-slash">/</span><span>{scoreboard.wickets}</span></div>
              <div className="overs-line">OVERS <strong>{scoreboard.overs}</strong><span className="score-separator">·</span> RR <strong>{scoreboard.runRate.toFixed(2)}</strong></div>
            </div>
            <div className="team-block team-away">
              <div><span className="team-overline">TEAM B</span><h2>{scoreboard.teamB}</h2></div>
              <div className="team-badge team-badge-b">{initials(scoreboard.teamB)}</div>
            </div>
          </div>
          <div className="scoreboard-footer">
            <div className="innings-status"><span className={`status-dot ${matchPhase === "live" ? "status-dot-live" : ""}`} />{matchPhase.replace("_", " ")}{countdownSeconds !== null ? ` · Next ball ${countdownSeconds}s` : ""}</div>
            <div className="score-footer-stat"><span>CURRENT OVER</span><strong>Over {currentOver}</strong></div>
            <div className="score-footer-stat"><span>EXTRAS</span><strong>{scoreboard.extras}</strong></div>
            <div className="score-footer-stat"><span>BOUNDARIES</span><strong><b>{boundaries.fours}</b> <small>4s</small><i /> <b>{boundaries.sixes}</b> <small>6s</small></strong></div>
            <div className="score-footer-stat"><span>DELIVERY</span><strong>#{state.lastSeq.toLocaleString()}</strong></div>
          </div>
        </section>

        <div className="batter-strip">
          <div className="batter-heading"><Activity size={15} /> AT THE CREASE</div>
          {[scoreboard.striker, scoreboard.nonStriker].map((batter, index) => (
            <div className="batter-cell" key={`${index}-${batter ?? "empty"}`}>
              <span className={`batter-indicator ${index === 0 ? "striker-indicator" : ""}`} />
              <span className="batter-name">{batter || "Not available"}</span>
              <strong>{batter ? batterScores[`${cycle}:${scoreboard.innings}:${batter}`] ?? 0 : "—"}</strong>
              {index === 0 && batter && <small>*</small>}
            </div>
          ))}
          <span className="batter-note">Runs from stored deliveries</span>
        </div>

        <nav className="mobile-tabs" aria-label="Match features">
          {mobileTabs.map(({ id, label, icon: Icon }) => (
            <button
              aria-current={activeTab === id ? "page" : undefined}
              className={activeTab === id ? "mobile-tab active" : "mobile-tab"}
              key={id}
              onClick={() => setActiveTab(id)}
              type="button"
            >
              <Icon size={17} /><span>{label}</span>
            </button>
          ))}
        </nav>

        <div className="dashboard-grid" data-active={activeTab}>
          <section className="panel commentary-panel" data-tab="commentary">
            <PanelHeading eyebrow="THE ACTION" title="Ball-by-ball" icon={<Activity size={17} />} />
            <div className="recent-over">
              <div className="section-label"><span>RECENT DELIVERIES</span><span>Latest first</span></div>
              {currentBalls.length ? (
                <div className="ball-chips" aria-label="Recent ball outcomes">
                  {[...currentBalls].reverse().slice(0, 12).map((ball) => (
                    <span className={`ball-chip ${ball.wicket ? "chip-wicket" : ball.batterRuns === 4 || ball.batterRuns === 6 ? "chip-boundary" : ""}`} key={ball.seq} title={`Over ${ball.over}, ball ${ball.ball}`}>
                      {ball.wicket ? "W" : ball.extrasType === "wide" ? "Wd" : ball.extrasType === "no-ball" ? "Nb" : ball.runs}
                    </span>
                  ))}
                </div>
              ) : <div className="inline-empty">Deliveries will appear here as the match progresses.</div>}
            </div>
            <div className="commentary-list" aria-live="polite" aria-relevant="additions">
              {state.balls.length === 0 ? (
                <div className="empty-state"><div className="empty-icon"><Radio size={20} /></div><strong>Waiting for the first ball</strong><span>Live updates will appear here automatically.</span></div>
              ) : (
                [...state.balls].reverse().slice(0, 18).map((ball) => {
                  const generated = state.commentary[ballKey(ball)];
                  const generatedSource =
                    state.commentarySources[ballKey(ball)] ?? "unknown";
                  return (
                    <article className="delivery-row" key={ball.seq}>
                      <div className={`delivery-marker ${ball.wicket ? "marker-wicket" : ball.batterRuns === 4 || ball.batterRuns === 6 ? "marker-boundary" : ""}`}>
                        {ball.wicket ? "W" : ball.batterRuns === 4 ? "4" : ball.batterRuns === 6 ? "6" : ball.runs}
                      </div>
                      <div className="delivery-copy">
                        <div className="delivery-meta"><span>OVER {ball.over}.{ball.ball}</span><span className="delivery-dot" /><span>SEQ {ball.seq}</span>{ball.wicket && <span className="wicket-tag">WICKET</span>}</div>
                        <p>{generated || `${formatBall(ball)}${ball.batterName ? ` · ${ball.batterName}` : ""}`}</p>
                        {!generated && <small className="factual-label">VERIFIED DELIVERY</small>}
                        {generated && generatedSource === "gemini" && <small className="ai-label"><Sparkles size={11} /> GEMINI · GROUNDED COMMENTARY</small>}
                        {generated && generatedSource === "groq" && <small className="ai-label"><Sparkles size={11} /> GROQ · GROUNDED COMMENTARY</small>}
                        {generated && generatedSource === "fallback" && <small className="factual-label">DETERMINISTIC FALLBACK</small>}
                        {generated && generatedSource === "unknown" && <small className="factual-label">COMMENTARY SOURCE UNKNOWN</small>}
                      </div>
                      <span className="delivery-time">{formatTime(ball.createdAt)}</span>
                    </article>
                  );
                })
              )}
            </div>
            {state.summaries.map((summary) => <InningsSummary key={`${summary.cycle}-${summary.innings}`} summary={summary} />)}
          </section>

          <section className="panel prediction-panel" data-tab="predictions">
            <PanelHeading eyebrow="FAN PREDICTION" title="Call the over" icon={<Zap size={17} />} />
            <div className="over-target"><span>{matchPhase === "innings_break" ? "INNINGS BREAK · NEXT" : matchPhase === "over_break" ? "OVER BREAK · NEXT" : `CURRENT OVER ${currentOver} · NEXT`}</span><strong>Inn {targetInnings} · Over {eligibleOver}</strong><span className={predictionOpen ? "target-open" : "target-locked"}>{predictionOpen ? "OPEN" : "LOCKED"}</span></div>
            {prediction ? (
              <div className="prediction-receipt">
                <div className="receipt-icon"><Check size={18} /></div>
                <div className="receipt-copy"><strong>Your call: {prediction.bucket} runs</strong><span>{prediction.settledPoints === null ? "Prediction locked in · awaiting over settlement" : `Over settled · +${prediction.settledPoints} points`}</span></div>
                <LockKeyhole size={15} className="receipt-lock" />
              </div>
            ) : (
              <>
                <p className="panel-description">
                  {!auth
                    ? "Sign in to predict the next over and earn leaderboard points."
                    : predictionOpen
                      ? `How many runs will Innings ${targetInnings}, Over ${eligibleOver} bring?`
                      : matchPhase === "completed" || scoreboard?.status === "completed"
                        ? "Match completed — predictions reopen when the next cycle begins."
                        : predictionTarget === null
                          ? "Final over of the match in progress — predictions reopen for the next match cycle."
                          : "Predictions for this over are currently locked."}
                </p>
                <div className="prediction-options">
                  {predictionOptions.map((option) => (
                    <button className="prediction-option" disabled={!auth || !predictionOpen || predictionBusy} key={option.bucket} onClick={() => void submitPrediction(option.bucket)} type="button">
                      <strong>{option.label}</strong><span>{option.hint}</span>
                    </button>
                  ))}
                </div>
                {predictionError && <p className="inline-error" role="alert">{predictionError}</p>}
                {!auth && <Link className="signin-inline" to="/auth"><UserRound size={14} /> Sign in to predict <ArrowUpRight size={14} /></Link>}
                {predictionOpen && auth && <p className="fine-print"><LockKeyhole size={12} /> Locks with the first delivery of the over.</p>}
              </>
            )}
            {predictionError && prediction && <p className="inline-error" role="alert">{predictionError}</p>}
            {recentPredictions.length > 0 && (
              <div className="recent-predictions" aria-label="Previous predictions">
                <div className="section-label"><span>YOUR RECENT CALLS</span><span>Per over</span></div>
                {recentPredictions.map((item) => (
                  <div className="prediction-receipt" key={`${item.cycle}-${item.innings}-${item.over}`}>
                    <div className="receipt-icon"><Check size={16} /></div>
                    <div className="receipt-copy">
                      <strong>Inn {item.innings} · Over {item.over}: {item.bucket} runs</strong>
                      <span>{item.settledPoints === null ? "Pending settlement" : `Settled · +${item.settledPoints} pts`}</span>
                    </div>
                  </div>
                ))}
              </div>
            )}
            {ownPoints !== null && <div className="your-points"><Award size={15} /><span>Your leaderboard points</span><strong>{ownPoints}</strong></div>}
          </section>

          <section className="panel leaderboard-panel" data-tab="leaderboard">
            <PanelHeading eyebrow="FAN STANDINGS" title="Leaderboard" icon={<Trophy size={17} />} />
            <div className="leaderboard-list">
              {!state.leaderboard?.leaderboard.length ? (
                <div className="compact-empty">No predictions scored yet. Be the first to climb the table.</div>
              ) : (
                state.leaderboard.leaderboard.slice(0, 8).map((entry, index) => (
                  <LeaderboardRow entry={entry} highlighted={entry.userId === auth?.user.id} index={index} key={entry.userId} />
                ))
              )}
            </div>
            <div className="leaderboard-foot"><span>Current match cycle</span><Trophy size={13} /></div>
          </section>

          <section className="panel chat-panel" data-tab="chat">
            <PanelHeading eyebrow="THE FAN STAND" title="Live chat" icon={<MessageCircle size={17} />} />
            <div className="chat-window" aria-live="polite" aria-relevant="additions">
              {filteredChat.length === 0 ? (
                <div className="compact-empty chat-empty">No messages yet. Start the conversation.</div>
              ) : (
                filteredChat.slice(-30).map((message) => (
                  <article className={`chat-message ${message.userId === auth?.user.id ? "chat-own" : ""}`} key={message.id}>
                    <div className="chat-avatar">{initials(message.name)}</div>
                    <div className="chat-content"><div className="chat-name-line"><strong>{message.name}</strong><time>{formatTime(message.createdAt)}</time></div><p>{message.message}</p></div>
                  </article>
                ))
              )}
            </div>
            {auth ? (
              <form className="chat-form" onSubmit={(event) => void submitChat(event)}>
                <label className="sr-only" htmlFor="chat-message">Write a chat message</label>
                <textarea id="chat-message" maxLength={500} onChange={(event) => setChatDraft(event.target.value)} placeholder="Say something to the fans…" rows={2} value={chatDraft} />
                <div className="chat-form-footer"><span>{chatDraft.length}/500 · Moderated for safety</span><button aria-label="Send chat message" className="send-button" disabled={chatBusy || !chatDraft.trim()} type="submit">{chatBusy ? <LoaderCircle className="spin" size={16} /> : <Send size={16} />}</button></div>
                {chatError && <p className="inline-error" role="alert">{chatError}</p>}
              </form>
            ) : (
              <div className="chat-login"><p>Sign in to join the conversation.</p><Link className="button button-secondary button-small" to="/auth">Sign in</Link></div>
            )}
          </section>

          <AskPanel
            answer={answer}
            answerSource={answerSource}
            askBusy={askBusy}
            askError={askError}
            onAsk={(value) => void submitQuestion(value)}
            onQuestionChange={setQuestion}
            question={question}
          />
        </div>
        <footer className="page-footer"><span><span className="footer-mark">K</span> Krikbuzz Live</span><span>Real-time cricket. Right here.</span></footer>
      </main>
    </div>
  );

}

function PanelHeading({
  eyebrow,
  title,
  icon,
}: {
  eyebrow: string;
  title: string;
  icon: ReactNode;
}) {
  return (
    <div className="panel-heading">
      <div className="panel-icon">{icon}</div>
      <div><p className="eyebrow">{eyebrow}</p><h2>{title}</h2></div>
    </div>
  );
}

function LeaderboardRow({
  entry,
  highlighted,
  index,
}: {
  entry: LeaderboardEntry;
  highlighted: boolean;
  index: number;
}) {
  return (
    <div className={`leaderboard-row ${highlighted ? "leaderboard-you" : ""}`}>
      <span className={`rank-number ${index < 3 ? "rank-top" : ""}`}>{String(index + 1).padStart(2, "0")}</span>
      <span className={`rank-avatar rank-${index % 4}`}>{initials(entry.name)}</span>
      <span className="rank-name">{entry.name}{highlighted && <small>YOU</small>}</span>
      <strong className="rank-points">{entry.points}<small>pts</small></strong>
    </div>
  );
}

function InningsSummary({ summary }: { summary: SummaryEvent }) {
  return (
    <article className="innings-summary">
      <div className="summary-title"><Sparkles size={15} /><strong>INNINGS {summary.innings} · MATCH HIGHLIGHTS</strong><span>AI SUMMARY</span></div>
      <ul>{summary.highlights.map((highlight) => <li key={highlight}>{highlight}</li>)}</ul>
    </article>
  );
}

const suggestedQuestions = [
  "What's the current score?",
  "What is the run rate?",
  "How many boundaries?",
  "Who is the top scorer?",
  "What happened in the recent deliveries?",
];

function AskPanel({
  answer,
  answerSource,
  askBusy,
  askError,
  onAsk,
  onQuestionChange,
  question,
}: {
  answer: string;
  answerSource: "gemini" | "groq" | "scorebook" | "unknown" | null;
  askBusy: boolean;
  askError: string;
  onAsk: (question: string) => void;
  onQuestionChange: (question: string) => void;
  question: string;
}) {
  function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    onAsk(question);
  }
  return (
    <section className="panel ask-panel" data-tab="ask">
      <PanelHeading eyebrow="MATCH INTELLIGENCE" title="Ask the match" icon={<Bot size={17} />} />
      <p className="panel-description">Answers are grounded in this match’s stored score and deliveries.</p>
      <div className="suggested-questions">
        {suggestedQuestions.map((suggestion) => (
          <button disabled={askBusy} key={suggestion} onClick={() => { onQuestionChange(suggestion); onAsk(suggestion); }} type="button">
            {suggestion}<ArrowUpRight size={13} />
          </button>
        ))}
      </div>
      <form className="ask-form" onSubmit={submit}>
        <label className="sr-only" htmlFor="ask-question">Ask a question about this match</label>
        <input id="ask-question" maxLength={500} onChange={(event) => onQuestionChange(event.target.value)} placeholder="Ask about the innings…" value={question} />
        <button aria-label="Ask question" className="send-button" disabled={askBusy || !question.trim()} type="submit">
          {askBusy ? <LoaderCircle className="spin" size={16} /> : <Send size={16} />}
        </button>
      </form>
      {askBusy && <div className="assistant-loading"><span className="typing-dots"><i /><i /><i /></span> Checking the scorebook…</div>}
      {askError && <p className="inline-error ask-error" role="alert">{askError}</p>}
      {answer && <div className="assistant-answer"><div className="answer-bot"><Bot size={15} /></div><p>{answer}</p><span>{answerSource === "gemini" ? "GEMINI · GROUNDED IN VERIFIED MATCH DATA" : answerSource === "groq" ? "GROQ · GROUNDED IN VERIFIED MATCH DATA" : answerSource === "scorebook" ? "DETERMINISTIC SCOREBOOK ANSWER" : "VERIFIED ANSWER · SOURCE UNAVAILABLE"}</span></div>}
      <div className="grounding-note"><CircleHelp size={13} /> Unsupported questions are declined rather than guessed.</div>
    </section>
  );
}

function Header() {
  const { auth, signOut } = useAuth();
  return (
    <header className="topbar">
      <div className="topbar-inner">
        <Link aria-label="Krikbuzz Live home" className="brand" to="/match/demo"><span className="brand-mark">K</span><span className="brand-name">krikbuzz<span>live</span></span></Link>
        <div className="topbar-center"><span className="topbar-live-dot" /> LIVE MATCH CENTRE</div>
        <div className="topbar-user">
          {auth ? <><span className="header-user"><span className="header-avatar">{initials(auth.user.name)}</span><span className="header-name">{auth.user.name}</span></span><button className="button button-quiet" onClick={signOut} type="button">Sign out</button></> : <Link className="button button-secondary button-small" to="/auth"><UserRound size={15} /> Sign in</Link>}
        </div>
      </div>
    </header>
  );
}
