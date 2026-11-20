import { describe, expect, it } from "vitest";
import { eligibleItemEvidence } from "./buildEvidence";
import type { ItemObservations } from "./buildEvidence";

const observation = (overrides: Partial<ItemObservations> = {}): ItemObservations => ({
  itemId: 1,
  currentGames: 100,
  currentWins: 60,
  previousGames: 200,
  previousWins: 100,
  previousPatchUnchanged: false,
  ...overrides,
});

describe("build evidence thresholds", () => {
  it("accepts exactly 300 observations, 100 current observations, and 1% pick rate", () => {
    const [result] = eligibleItemEvidence([observation()], 10000, 20000);
    expect(result.pickRate).toBe(0.01);
    expect(result.previousPatchWeight).toBe(0.5);
    expect(result.smoothedWinRate).toBeCloseTo((60 + 0.5 * 100 + 6) / (100 + 0.5 * 200 + 12));
  });

  it("rejects each threshold independently", () => {
    expect(eligibleItemEvidence([observation({ currentGames: 99, currentWins: 50 })], 10000, 20000)).toEqual([]);
    expect(eligibleItemEvidence([observation({ previousGames: 199 })], 10000, 19000)).toEqual([]);
    expect(eligibleItemEvidence([observation()], 10000, 20001)).toEqual([]);
  });

  it("weights verified unchanged data fully and uncertain data by half", () => {
    const [verified] = eligibleItemEvidence([observation({ previousPatchUnchanged: true })], 100, 200);
    const [uncertain] = eligibleItemEvidence([observation()], 100, 200);
    expect(verified.previousPatchWeight).toBe(1);
    expect(verified.smoothedWinRate).toBeCloseTo((60 + 100 + 6) / (300 + 12));
    expect(uncertain.previousPatchWeight).toBe(0.5);
  });

  it("rejects impossible data and duplicate items", () => {
    expect(() => eligibleItemEvidence([observation({ currentWins: 101 })], 100, 200)).toThrow(RangeError);
    expect(() => eligibleItemEvidence([observation(), observation()], 100, 200)).toThrow(RangeError);
    expect(() => eligibleItemEvidence([observation()], 99, 200)).toThrow(RangeError);
    expect(() => eligibleItemEvidence([], -1, 200)).toThrow(RangeError);
  });
});
