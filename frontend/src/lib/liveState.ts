import type {
  BallEvent,
  ChatMessage,
  CommentaryEvent,
  LeaderboardResponse,
  LiveEvent,
  Scoreboard,
  SummaryEvent,
} from "./types";

export type LiveState = {
  scoreboard: Scoreboard | null;
  balls: BallEvent[];
  lastSeq: number;
  connection: "connecting" | "live" | "reconnecting" | "offline";
  commentary: Record<string, string>;
  commentarySources: Record<string, "gemini" | "groq" | "fallback" | "unknown">;
  summaries: SummaryEvent[];
  leaderboard: LeaderboardResponse | null;
  chats: ChatMessage[];
  updatedAt: string | null;
};

export const emptyLiveState: LiveState = {
  scoreboard: null,
  balls: [],
  lastSeq: 0,
  connection: "connecting",
  commentary: {},
  commentarySources: {},
  summaries: [],
  leaderboard: null,
  chats: [],
  updatedAt: null,
};

export function ballKey(ball: Pick<BallEvent, "cycle" | "innings" | "seq">): string {
  return `${ball.cycle}:${ball.innings}:${ball.seq}`;
}

export function ingestBall(state: LiveState, ball: BallEvent): LiveState {
  if (ball.seq <= state.lastSeq) return state;
  if (ball.seq !== state.lastSeq + 1) return state;
  const balls = [...state.balls, ball].slice(-80);
  return {
    ...state,
    balls,
    lastSeq: ball.seq,
    updatedAt: ball.createdAt,
  };
}

export type LiveAction =
  | { type: "hydrate"; scoreboard: Scoreboard; balls: BallEvent[] }
  | { type: "scoreboard"; scoreboard: Scoreboard }
  | { type: "connection"; status: LiveState["connection"] }
  | { type: "event"; event: LiveEvent }
  | { type: "chats"; chats: ChatMessage[] };

export function liveReducer(state: LiveState, action: LiveAction): LiveState {
  switch (action.type) {
    case "hydrate": {
      const ordered = [...action.balls].sort((a, b) => a.seq - b.seq);
      const start = Math.max(0, ordered.length - 80);
      return {
        ...state,
        scoreboard: action.scoreboard,
        balls: ordered.slice(start),
        lastSeq: Math.max(
          action.scoreboard.lastSeq,
          ordered.at(-1)?.seq ?? 0,
        ),
        updatedAt:
          ordered.at(-1)?.createdAt ?? action.scoreboard.lastDelivery?.createdAt ?? null,
      };
    }
    case "scoreboard":
      return { ...state, scoreboard: action.scoreboard };
    case "connection":
      return { ...state, connection: action.status };
    case "chats":
      return { ...state, chats: mergeChats(state.chats, action.chats) };
    case "event": {
      const event = action.event;
      if (event.type === "ball") return ingestBall(state, event as BallEvent);
      if (event.type === "commentary") {
        const commentary = event as CommentaryEvent;
        const key = ballKey(commentary);
        return {
          ...state,
          commentary: {
            ...state.commentary,
            [key]: commentary.text,
          },
          commentarySources: {
            ...state.commentarySources,
            [key]: commentary.source ?? "unknown",
          },
        };
      }
      if (event.type === "innings_summary") {
        const summary = event as SummaryEvent;
        const key = `${summary.cycle}:${summary.innings}`;
        if (
          state.summaries.some(
            (item) => `${item.cycle}:${item.innings}` === key,
          )
        ) {
          return state;
        }
        return { ...state, summaries: [summary, ...state.summaries] };
      }
      if (event.type === "leaderboard") {
        return { ...state, leaderboard: event as LeaderboardResponse };
      }
      if (event.type === "chat") {
        return {
          ...state,
          chats: mergeChats(state.chats, [event as ChatMessage]),
        };
      }
      return state;
    }
  }
}

export function mergeChats(
  current: ChatMessage[],
  incoming: ChatMessage[],
): ChatMessage[] {
  const messages = new Map(current.map((message) => [message.id, message]));
  for (const message of incoming) messages.set(message.id, message);
  return [...messages.values()]
    .sort((a, b) => a.id - b.id)
    .slice(-100);
}
