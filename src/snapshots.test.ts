import { describe, expect, it } from "vitest";
import { extractSnapshots } from "../collector/snapshots.mjs";

function fixture() {
  const participants = Array.from({ length: 10 }, (_, index) => ({
    participantId: index + 1,
    championId: index + 10,
    teamId: index < 5 ? 100 : 200,
    win: index < 5,
    teamPosition: "MIDDLE",
    puuid: "private-player-id",
  }));
  const participantFrames = Object.fromEntries(participants.map(({ participantId }) => [
    participantId, {
      totalGold: 1000, currentGold: 200, level: 2, xp: 300,
      minionsKilled: 10, jungleMinionsKilled: 0,
    },
  ]));
  return {
    match: { metadata: { matchId: "NA1_123" }, info: { queueId: 420, gameVersion: "16.20.1", participants } },
    timeline: { metadata: { matchId: "NA1_123" }, info: { frames: [
      { timestamp: 60000, participantFrames, events: [
        { type: "ITEM_PURCHASED", timestamp: 50000, participantId: 1, itemId: 3001, puuid: "private-player-id" },
        { type: "ITEM_UNDO", timestamp: 55000, participantId: 1, beforeId: 3001, afterId: 0 },
      ] },
    ] } },
  };
}

describe("Riot timeline snapshot extraction", () => {
  it("extracts chronological game state and decisions without player identifiers", () => {
    const { match, timeline } = fixture();
    const [snapshot] = extractSnapshots(match, timeline);
    expect(snapshot.patch).toBe("16.20");
    expect(snapshot.players).toHaveLength(10);
    expect(snapshot.participants[0]).toMatchObject({ participantId: 1, championId: 10, win: true });
    expect(snapshot.events).toEqual([
      { type: "ITEM_PURCHASED", timestamp: 50000, participantId: 1, itemId: 3001 },
      { type: "ITEM_UNDO", timestamp: 55000, participantId: 1, beforeId: 3001, afterId: 0 },
    ]);
    expect(JSON.stringify(snapshot)).not.toContain("private-player-id");
  });

  it("rejects mismatched matches and future events", () => {
    const { match, timeline } = fixture();
    timeline.metadata.matchId = "NA1_456";
    expect(() => extractSnapshots(match, timeline)).toThrow(/IDs/);
    timeline.metadata.matchId = "NA1_123";
    timeline.info.frames[0].events[0].timestamp = 60001;
    expect(() => extractSnapshots(match, timeline)).toThrow(/after its frame/);
  });

  it("rejects missing participant data and non-ranked matches", () => {
    const { match, timeline } = fixture();
    match.info.queueId = 450;
    expect(() => extractSnapshots(match, timeline)).toThrow(/420/);
    match.info.queueId = 420;
    delete (timeline.info.frames[0].participantFrames as Record<string, unknown>)["1"];
    expect(() => extractSnapshots(match, timeline)).toThrow(/participant state/);
  });

  it("rejects inconsistent team outcomes", () => {
    const { match, timeline } = fixture();
    match.info.participants[0].win = false;
    expect(() => extractSnapshots(match, timeline)).toThrow(/team outcomes/);
  });
});
