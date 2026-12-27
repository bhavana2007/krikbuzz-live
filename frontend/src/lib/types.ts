export type User = {
  id: number;
  email: string;
  name: string;
  role: string;
};

export type AuthResponse = {
  token: string;
  user: User;
};

export type BallEvent = {
  type: "ball";
  matchId: string;
  seq: number;
  cycle: number;
  innings: number;
  over: number;
  ball: number;
  runs: number;
  batterRuns: number;
  extras: number;
  wicket: boolean;
  isWicket?: boolean;
  legal: boolean;
  isLegal?: boolean;
  extrasType: string | null;
  batterName: string | null;
  createdAt: string;
};

export type Scoreboard = {
  matchId: string;
  teamA: string;
  teamB: string;
  innings: number;
  runs: number;
  wickets: number;
  overs: string;
  legalBalls: number;
  runRate: number;
  extras: number;
  striker: string | null;
  nonStriker: string | null;
  lastDelivery: BallEvent | null;
  status: "live" | "innings_break" | "completed" | string;
  phase?: "live" | "over_break" | "innings_break" | "completed" | string;
  currentOver?: number;
  predictionTarget?: { innings: number; over: number; open: boolean } | null;
  nextDeliveryAt?: string | null;
  simulationMode?: "challenge" | "realistic" | string;
  lastSeq: number;
};

export type LeaderboardEntry = {
  userId: number;
  name: string;
  points: number;
};

export type LeaderboardResponse = {
  matchId: string;
  cycle: number;
  leaderboard: LeaderboardEntry[];
};

export type ChatMessage = {
  type?: "chat";
  matchId: string;
  id: number;
  userId: number;
  name: string;
  message: string;
  createdAt: string;
  eventId?: number;
};

export type CommentaryEvent = {
  type: "commentary";
  matchId: string;
  cycle: number;
  innings: number;
  seq: number;
  text: string;
  source?: "gemini" | "groq" | "fallback" | "unknown";
  eventId?: number;
};

export type SummaryEvent = {
  type: "innings_summary";
  matchId: string;
  cycle: number;
  innings: number;
  highlights: string[];
  eventId?: number;
};

export type LeaderboardEvent = LeaderboardResponse & {
  type: "leaderboard";
  innings: number;
  over: number;
  eventId?: number;
};

export type LiveEvent =
  | BallEvent
  | CommentaryEvent
  | SummaryEvent
  | LeaderboardEvent
  | ChatMessage
  | { type: string; [key: string]: unknown };

export type Prediction = {
  id: number;
  matchId: string;
  cycle: number;
  innings: number;
  over: number;
  bucket: "0-5" | "6-10" | "11+";
  points: number | null;
};

export type PredictionReceipt = Prediction & {
  baselinePoints: number;
  settledPoints: number | null;
};

export type ConnectionStatus =
  | "connecting"
  | "live"
  | "reconnecting"
  | "offline";
