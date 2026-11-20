import { describe, expect, it } from "vitest";
import { recommendBans, recommendationBreakdown, scoreRecommendation, smoothWinRate } from "./analytics";

describe("smoothWinRate", () => {
  it("shrinks small samples toward the 50% prior", () => {
    expect(smoothWinRate(1, 1)).toBeCloseTo(0.5384615);
  });

  it("preserves the prior when there are no games", () => {
    expect(smoothWinRate(0, 0)).toBe(0.5);
  });

  it("rejects impossible win counts", () => {
    expect(() => smoothWinRate(3, 2)).toThrow(RangeError);
  });
});

describe("scoreRecommendation", () => {
  it("combines pair deltas, composition coverage, and the personal pool weight", () => {
    const score = scoreRecommendation({
      championId: "1",
      allyIds: [2],
      enemyIds: [3],
      stats: {
        matchups: [{ championId: "1", otherChampionId: "3", games: 12, wins: 8, delta: 0.1 }],
        synergies: [{ championId: "1", otherChampionId: "2", games: 12, wins: 7, delta: 0.08 }],
      },
      poolWeight: 1.2,
      tags: ["Tank"],
      allyTags: [[]],
    });

    expect(score).toBeCloseTo(0.1 * 0.5 * 0.55 + 0.08 * 0.5 * 0.3 + 0.05 + 0.02);
  });

  describe("draft intelligence", () => {
    it("makes pool preference a positive contribution even with an unfavorable matchup", () => {
      const input = {
        championId: "1",
        allyIds: [],
        enemyIds: [3],
        stats: {
          matchups: [{ championId: "1", otherChampionId: "3", games: 12, wins: 3, delta: -0.1 }],
          synergies: [],
        },
        poolWeight: 1.35,
        tags: [],
        allyTags: [],
      };
      const breakdown = recommendationBreakdown(input);
      expect(breakdown.pool).toBeCloseTo(0.035);
      expect(breakdown.total).toBeGreaterThan(scoreRecommendation({ ...input, poolWeight: 1 }));
      expect(breakdown.matchup + breakdown.synergy + breakdown.composition + breakdown.pool).toBeCloseTo(breakdown.total);
    });

    it("ranks threats to the pool using confidence-weighted matchup deltas and exclusions", () => {
      const matchups = [
        { championId: "1", otherChampionId: "3", games: 12, wins: 3, delta: -0.1 },
        { championId: "3", otherChampionId: "2", games: 12, wins: 9, delta: 0.2 },
        { championId: "1", otherChampionId: "4", games: 12, wins: 7, delta: 0.1 },
        { championId: "1", otherChampionId: "5", games: 1, wins: 0, delta: -0.2 },
      ];
      const results = recommendBans(matchups, ["1", "2", "1"], [5]);
      expect(results).toHaveLength(1);
      expect(results[0]).toMatchObject({ championId: "3", games: 24, poolMatchups: 2 });
      expect(results[0].score).toBeCloseTo(0.075);
      expect(recommendBans(matchups, [], [])).toEqual([]);
      expect(recommendBans(matchups, ["1", "2"], [3, 5])).toEqual([]);
    });
  });

  it("inverts a matchup delta when the stored row is in the opposite direction", () => {
    const score = scoreRecommendation({
      championId: "1",
      allyIds: [],
      enemyIds: [3],
      stats: {
        matchups: [{ championId: "3", otherChampionId: "1", games: 12, wins: 8, delta: 0.1 }],
        synergies: [],
      },
      poolWeight: 1,
      tags: [],
      allyTags: [],
    });

    expect(score).toBeCloseTo(-0.0275);
  });

  it("keeps a synergy delta positive when the stored pair is reversed", () => {
    const score = scoreRecommendation({
      championId: "1",
      allyIds: [3],
      enemyIds: [],
      stats: {
        matchups: [],
        synergies: [{ championId: "3", otherChampionId: "1", games: 12, wins: 8, delta: 0.1 }],
      },
      poolWeight: 1,
      tags: [],
      allyTags: [],
    });

    expect(score).toBeCloseTo(0.015);
  });
});
