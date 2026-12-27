import { cleanup, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { AuthContext } from "../auth/context";
import { MatchCentre } from "./MatchCentre";
import { api } from "../lib/api";
import type { Scoreboard } from "../lib/types";

class MockWebSocket {
  static instances: MockWebSocket[] = [];
  onopen: (() => void) | null = null;
  onmessage: ((event: MessageEvent) => void) | null = null;
  onclose: (() => void) | null = null;
  onerror: (() => void) | null = null;
  constructor() {
    MockWebSocket.instances.push(this);
    setTimeout(() => this.onopen?.(), 0);
  }
  close() {
    return undefined;
  }
}

function makeScoreboard(overrides: Partial<Scoreboard> = {}): Scoreboard {
  return {
    matchId: "demo",
    teamA: "Mumbai",
    teamB: "Chennai",
    innings: 1,
    runs: 64,
    wickets: 2,
    overs: "10.3",
    legalBalls: 63,
    runRate: 6.1,
    extras: 2,
    striker: "Mumbai batter 3",
    nonStriker: "Mumbai batter 4",
    lastDelivery: {
      type: "ball",
      matchId: "demo",
      seq: 63,
      cycle: 1,
      innings: 1,
      over: 11,
      ball: 3,
      runs: 1,
      batterRuns: 1,
      extras: 0,
      wicket: false,
      legal: true,
      extrasType: null,
      batterName: "Mumbai batter 3",
      createdAt: "2026-12-27T08:00:00Z",
    },
    status: "live",
    phase: "live",
    currentOver: 11,
    predictionTarget: { innings: 1, over: 12, open: true },
    nextDeliveryAt: "2026-12-27T08:00:03Z",
    simulationMode: "challenge",
    lastSeq: 63,
    ...overrides,
  };
}

function renderMatchCentre() {
  return render(
    <AuthContext.Provider
      value={{
        auth: {
          token: "test-jwt",
          user: { id: 7, email: "fan@example.com", name: "Test Fan", role: "fan" },
        },
        busy: false,
        signIn: vi.fn(),
        signUp: vi.fn(),
        signOut: vi.fn(),
      }}
    >
      <MemoryRouter initialEntries={["/match/demo"]}>
        <Routes>
          <Route path="/match/:matchId" element={<MatchCentre />} />
        </Routes>
      </MemoryRouter>
    </AuthContext.Provider>,
  );
}

describe("MatchCentre upcoming-over predictions", () => {
  beforeEach(() => {
    localStorage.clear();
    MockWebSocket.instances = [];
    vi.stubGlobal("WebSocket", MockWebSocket);
    vi.spyOn(api, "balls").mockResolvedValue({ balls: [] });
    vi.spyOn(api, "leaderboard").mockResolvedValue({
      matchId: "demo",
      cycle: 1,
      leaderboard: [],
    });
    vi.spyOn(api, "chatHistory").mockResolvedValue({ messages: [] });
  });

  afterEach(() => {
    cleanup();
    vi.restoreAllMocks();
    vi.unstubAllGlobals();
  });

  it("opens over 13 immediately after over 12 starts while keeping over 12 pending", async () => {
    const user = userEvent.setup();
    const sbSpy = vi
      .spyOn(api, "scoreboard")
      .mockResolvedValueOnce(makeScoreboard())
      .mockResolvedValueOnce(
        makeScoreboard({
          overs: "11.1",
          legalBalls: 67,
          currentOver: 12,
          predictionTarget: { innings: 1, over: 13, open: true },
          lastSeq: 67,
        }),
      );
    vi.spyOn(api, "predict").mockResolvedValue({
      id: 1,
      matchId: "demo",
      cycle: 1,
      innings: 1,
      over: 12,
      bucket: "6-10",
      points: null,
    });

    renderMatchCentre();
    expect(await screen.findByText("Inn 1 · Over 12")).toBeInTheDocument();
    const sixToTen = screen.getByRole("button", { name: /6–10/i });
    expect(sixToTen).toBeEnabled();

    await user.click(sixToTen);
    expect(await screen.findByText("Your call: 6-10 runs")).toBeInTheDocument();

    // Simulate WebSocket ball for Over 12.1 arriving while prediction tab is open.
    const ws = MockWebSocket.instances[0];
    ws.onmessage?.(
      new MessageEvent("message", {
        data: JSON.stringify({
          type: "ball",
          matchId: "demo",
          seq: 64,
          cycle: 1,
          innings: 1,
          over: 12,
          ball: 1,
          runs: 1,
          batterRuns: 1,
          extras: 0,
          wicket: false,
          legal: true,
          extrasType: null,
          batterName: "Mumbai batter 3",
          createdAt: "2026-12-27T08:00:03Z",
        }),
      }),
    );

    await waitFor(() => {
      expect(sbSpy).toHaveBeenCalledTimes(2);
    });
    expect(await screen.findByText("Inn 1 · Over 13")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: /6–10/i })).toBeEnabled();
    expect(screen.getByText(/Inn 1 · Over 12: 6-10 runs/i)).toBeInTheDocument();
    expect(screen.getByText(/Pending settlement/i)).toBeInTheDocument();
  });

  it("preserves pending over 12 call and enables over 13 after browser refresh", async () => {
    localStorage.setItem(
      "krikbuzz-prediction:7:demo:1:1:12",
      JSON.stringify({
        id: 1,
        matchId: "demo",
        cycle: 1,
        innings: 1,
        over: 12,
        bucket: "6-10",
        baselinePoints: 0,
        settledPoints: null,
      }),
    );
    vi.spyOn(api, "scoreboard").mockResolvedValue(
      makeScoreboard({
        overs: "11.2",
        legalBalls: 68,
        currentOver: 12,
        predictionTarget: { innings: 1, over: 13, open: true },
        lastSeq: 68,
      }),
    );

    renderMatchCentre();
    expect(await screen.findByText("Inn 1 · Over 13")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: /0–5/i })).toBeEnabled();
    expect(screen.getByText(/Inn 1 · Over 12: 6-10 runs/i)).toBeInTheDocument();
  });

  it("locks prediction buttons when backend predictionTarget is null", async () => {
    vi.spyOn(api, "scoreboard").mockResolvedValue(
      makeScoreboard({
        innings: 2,
        overs: "19.2",
        legalBalls: 116,
        currentOver: 20,
        predictionTarget: null,
      }),
    );

    renderMatchCentre();
    expect(await screen.findByText("LOCKED")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: /0–5/i })).toBeDisabled();
  });
});
