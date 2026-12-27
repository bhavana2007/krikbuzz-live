import { afterEach, describe, expect, it, vi } from "vitest";
import { api, createMatchSocketUrl } from "./api";

afterEach(() => {
  vi.unstubAllGlobals();
});

describe("backend API contracts", () => {
  it("posts the exact prediction body with the JWT bearer token", async () => {
    const fetchMock = vi.fn().mockResolvedValue({
      ok: true,
      json: async () => ({
        id: 4,
        matchId: "demo",
        cycle: 2,
        innings: 1,
        over: 3,
        bucket: "6-10",
        points: null,
      }),
    });
    vi.stubGlobal("fetch", fetchMock);

    await api.predict("demo", "session-token", 1, 3, "6-10");

    const [url, init] = fetchMock.mock.calls[0] as [string, RequestInit];
    expect(url).toContain("/api/matches/demo/predictions");
    expect(JSON.parse(String(init.body))).toEqual({
      innings: 1,
      over: 3,
      bucket: "6-10",
    });
    expect(new Headers(init.headers).get("Authorization")).toBe(
      "Bearer session-token",
    );
  });

  it("posts chat as text and does not use the legacy message field", async () => {
    const fetchMock = vi.fn().mockResolvedValue({
      ok: true,
      json: async () => ({ id: 7, matchId: "demo", message: "Go!", userId: 1 }),
    });
    vi.stubGlobal("fetch", fetchMock);

    await api.postChat("demo", "session-token", "Go!");

    const [, init] = fetchMock.mock.calls[0] as [string, RequestInit];
    expect(JSON.parse(String(init.body))).toEqual({ text: "Go!" });
  });

  it("asks the existing grounded question endpoint with the required shape", async () => {
    const fetchMock = vi.fn().mockResolvedValue({
      ok: true,
      headers: new Headers({ "X-Answer-Source": "scorebook" }),
      json: async () => ({ answer: "The score is 48/2 after 6.3 overs." }),
    });
    vi.stubGlobal("fetch", fetchMock);

    const result = await api.ask("demo", "What is the current score?");

    const [url, init] = fetchMock.mock.calls[0] as [string, RequestInit];
    expect(url).toContain("/api/matches/demo/ask");
    expect(JSON.parse(String(init.body))).toEqual({
      question: "What is the current score?",
    });
    expect(result.answer).toContain("48/2");
    expect(result.source).toBe("scorebook");
  });

  it("uses the independent ball replay cursor in the WebSocket URL", () => {
    const url = new URL(createMatchSocketUrl("demo", 81));
    expect(url.pathname).toBe("/ws");
    expect(url.searchParams.get("matchId")).toBe("demo");
    expect(url.searchParams.get("since")).toBe("81");
  });
});
