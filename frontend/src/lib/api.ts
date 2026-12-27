import type {
  AuthResponse,
  BallEvent,
  ChatMessage,
  LeaderboardResponse,
  Prediction,
  Scoreboard,
} from "./types";

const configuredApi = import.meta.env.VITE_API_BASE_URL?.trim();
export const API_BASE_URL = (configuredApi || "http://localhost:8001").replace(
  /\/+$/,
  "",
);
const configuredSocket = import.meta.env.VITE_WS_BASE_URL?.trim();
export const WS_BASE_URL = (
  configuredSocket ||
  API_BASE_URL.replace(/^http:/, "ws:").replace(/^https:/, "wss:")
).replace(/\/+$/, "");

export class ApiError extends Error {
  constructor(
    message: string,
    readonly status: number,
  ) {
    super(message);
    this.name = "ApiError";
  }
}

async function request<T>(
  path: string,
  options: RequestInit = {},
  token?: string,
  onResponse?: (response: Response) => void,
): Promise<T> {
  const headers = new Headers(options.headers);
  if (options.body) headers.set("Content-Type", "application/json");
  if (token) headers.set("Authorization", `Bearer ${token}`);

  let response: Response;
  try {
    response = await fetch(`${API_BASE_URL}${path}`, { ...options, headers });
  } catch {
    throw new ApiError("Could not reach the match server. Check your connection.", 0);
  }
  if (!response.ok) {
    let message = `Request failed (${response.status}).`;
    try {
      const body: unknown = await response.json();
      if (
        typeof body === "object" &&
        body !== null &&
        "detail" in body &&
        typeof body.detail === "string"
      ) {
        message = body.detail;
      }
    } catch {
      // The response body may not contain JSON.
    }
    throw new ApiError(message, response.status);
  }
  onResponse?.(response);
  return (await response.json()) as T;
}

export const api = {
  scoreboard: (matchId: string) =>
    request<Scoreboard>(`/api/matches/${encodeURIComponent(matchId)}/scoreboard`),
  balls: (matchId: string, since: number) =>
    request<{ balls: BallEvent[] }>(
      `/api/matches/${encodeURIComponent(matchId)}/balls?since=${since}`,
    ),
  leaderboard: (matchId: string) =>
    request<LeaderboardResponse>(
      `/api/matches/${encodeURIComponent(matchId)}/leaderboard`,
    ),
  chatHistory: (matchId: string) =>
    request<{ messages: ChatMessage[] }>(
      `/api/matches/${encodeURIComponent(matchId)}/chat?limit=50`,
    ),
  signup: (email: string, password: string, name: string) =>
    request<AuthResponse>("/api/auth/signup", {
      method: "POST",
      body: JSON.stringify({ email, password, name }),
    }),
  login: (email: string, password: string) =>
    request<AuthResponse>("/api/auth/login", {
      method: "POST",
      body: JSON.stringify({ email, password }),
    }),
  predict: (
    matchId: string,
    token: string,
    innings: number,
    over: number,
    bucket: Prediction["bucket"],
  ) =>
    request<Prediction>(
      `/api/matches/${encodeURIComponent(matchId)}/predictions`,
      {
        method: "POST",
        body: JSON.stringify({ innings, over, bucket }),
      },
      token,
    ),
  postChat: (matchId: string, token: string, text: string) =>
    request<ChatMessage>(
      `/api/matches/${encodeURIComponent(matchId)}/chat`,
      { method: "POST", body: JSON.stringify({ text }) },
      token,
    ),
  ask: async (matchId: string, question: string) => {
    let source: "gemini" | "groq" | "scorebook" | "unknown" = "unknown";
    const result = await request<{ answer: string }>(
      `/api/matches/${encodeURIComponent(matchId)}/ask`,
      { method: "POST", body: JSON.stringify({ question }) },
      undefined,
      (response) => {
        const header = response.headers.get("X-Answer-Source");
        if (header === "gemini" || header === "groq" || header === "scorebook") source = header;
      },
    );
    return { ...result, source };
  },
};

export function createMatchSocketUrl(matchId: string, since: number): string {
  const url = new URL(`${WS_BASE_URL}/ws`);
  url.searchParams.set("matchId", matchId);
  url.searchParams.set("since", String(since));
  return url.toString();
}

export async function readErrorMessage(error: unknown): Promise<string> {
  if (error instanceof Error) return error.message;
  return "Something went wrong. Please try again.";
}
