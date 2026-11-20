import { test } from "node:test";
import assert from "node:assert/strict";
import { evaluateItem, firstCompletedPurchases } from "../analysis.mjs";
import { legendaryCanonicalizer } from "../legendary-builds.mjs";

test("first-item proxy ignores boots, undoes reverted purchases, and counts sentinel events", () => {
  const items = {
    100: { maps: { 11: true }, gold: { purchasable: true, total: 2200 }, tags: [], from: ["10"] },
    200: { maps: { 11: true }, gold: { purchasable: true, total: 2500 }, tags: [], from: ["10"] },
    300: { maps: { 11: true }, gold: { purchasable: true, total: 2000 }, tags: ["Boots"], from: ["10"] },
  };
  const rows = [{
    participants: [{ participantId: 1 }, { participantId: 2 }],
    events: [
      { type: "ITEM_PURCHASED", participantId: 0, itemId: 100, timestamp: 0 },
      { type: "ITEM_PURCHASED", participantId: 1, itemId: 300, timestamp: 1 },
      { type: "ITEM_PURCHASED", participantId: 1, itemId: 100, timestamp: 2 },
      { type: "ITEM_UNDO", participantId: 1, beforeId: 100, timestamp: 3 },
      { type: "ITEM_PURCHASED", participantId: 1, itemId: 200, timestamp: 4 },
    ],
  }];
  const result = firstCompletedPurchases(rows, legendaryCanonicalizer(items, new Set([100, 200])));
  assert.equal(result.choices.get(1).itemId, 200);
  assert.equal(result.choices.get(2), undefined);
  assert.equal(result.sentinelPurchases, 1);
});

test("evidence requires all three boundaries and applies conservative previous-patch weighting", () => {
  const current = { games: 100, wins: 60 };
  const previous = { games: 200, wins: 80 };
  const result = evaluateItem(current, previous, 30000);
  assert.equal(result.eligible, true);
  assert.equal(result.pickRate, 0.01);
  assert.equal(result.smoothedWeightedWinRate, 106 / 212);
  assert.equal(evaluateItem({ games: 99, wins: 50 }, previous, 29900).eligible, false);
  assert.equal(evaluateItem(current, { games: 199, wins: 80 }, 29900).eligible, false);
  assert.equal(evaluateItem(current, previous, 30001).eligible, false);
});
