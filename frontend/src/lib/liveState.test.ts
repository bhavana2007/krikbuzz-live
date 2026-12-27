import { describe, expect, it } from "vitest";
import { emptyLiveState, ingestBall, liveReducer } from "./liveState";
import type { BallEvent, ChatMessage } from "./types";

function ball(seq: number): BallEvent {
  return {
    type: "ball",
    matchId: "demo",
    seq,
    cycle: 1,
    innings: 1,
    over: 1,
    ball: seq,
    runs: 1,
    batterRuns: 1,
    extras: 0,
    wicket: false,
    legal: true,
    extrasType: null,
    batterName: "Batter",
    createdAt: "2026-12-27T00:00:00Z",
  };
}

describe("live event state", () => {
  it("deduplicates balls and does not advance over a sequence gap", () => {
    expect(ingestBall(emptyLiveState, ball(2))).toBe(emptyLiveState);
    const first = ingestBall(emptyLiveState, ball(1));
    expect(ingestBall(first, ball(1))).toBe(first);
    expect(ingestBall(first, ball(3))).toBe(first);

    const next = ingestBall(first, ball(2));
    expect(next.lastSeq).toBe(2);
    expect(next.balls.map((item) => item.seq)).toEqual([1, 2]);
  });

  it("keeps side events independent of the ball replay cursor", () => {
    const withSideEvent = liveReducer(emptyLiveState, {
      type: "event",
      event: {
        type: "commentary",
        matchId: "demo",
        cycle: 1,
        innings: 1,
        seq: 17,
        text: "Four through the covers.",
        source: "fallback",
        eventId: 500,
      },
    });
    expect(withSideEvent.lastSeq).toBe(0);
    expect(withSideEvent.commentary["1:1:17"]).toBe("Four through the covers.");
    expect(withSideEvent.commentarySources["1:1:17"]).toBe("fallback");
  });

  it("merges chat history and realtime copies without duplicate messages", () => {
    const message: ChatMessage = {
      type: "chat",
      matchId: "demo",
      id: 8,
      userId: 2,
      name: "Fan",
      message: "Great shot!",
      createdAt: "2026-12-27T00:00:00Z",
    };
    const state = liveReducer(emptyLiveState, {
      type: "event",
      event: message,
    });
    const merged = liveReducer(state, { type: "chats", chats: [message] });
    expect(merged.chats).toHaveLength(1);
  });
});
