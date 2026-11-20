import { test } from "node:test";
import assert from "node:assert/strict";
import { accumulateLegendaryBuild, auditFinalLegendaryItems, legendaryCanonicalizer, replayLegendaryBuilds,
  validateActiveLegendaryInventory, validateLegendaryHistory, validateSoldItemTimeline } from "../legendary-builds.mjs";

const items = {
  1001: { name: "Boots" },
  1052: { name: "Component" },
  2003: { name: "Potion" },
  2138: { name: "Elixir" },
  3340: { name: "Trinket" },
  3003: { name: "Archangel's Staff" },
  3040: { name: "Seraph's Embrace", specialRecipe: 3003 },
  3089: { name: "Rabadon's Deathcap" },
  7003: { name: "Rabadon's Deathcrown", gold: { base: 0 }, from: ["3089"] },
  3152: { name: "Rocketbelt" },
  3157: { name: "Hourglass" },
  3165: { name: "Morellonomicon" },
  3865: { name: "World Atlas" },
  3866: { name: "Runic Compass" },
  3867: { name: "Bounty of Worlds" },
  3869: { name: "Celestial Opposition" },
  3877: { name: "Bloodsong" },
  9001: { name: "Unknown transformation", specialRecipe: 9999 },
};
const canonicalize = legendaryCanonicalizer(items, new Set([3003, 3089, 3152, 3157, 3165, 3869, 3877]));

test("replays purchases chronologically, undoes purchases, and retains later sales", () => {
  const rows = [
    { timestamp: 60, participants: [{ participantId: 1 }, { participantId: 2 }], events: [] },
    { timestamp: 120, events: [
      { type: "ITEM_PURCHASED", participantId: 1, itemId: 3003, timestamp: 90 },
      { type: "ITEM_PURCHASED", participantId: 1, itemId: 1001, timestamp: 80 },
      { type: "ITEM_PURCHASED", participantId: 1, itemId: 1052, timestamp: 100 },
      { type: "ITEM_PURCHASED", participantId: 2, itemId: 3157, timestamp: 105 },
      { type: "ITEM_SOLD", participantId: 1, itemId: 3003, timestamp: 110 },
      { type: "ITEM_UNDO", participantId: 1, beforeId: 0, afterId: 3003, timestamp: 115 },
    ] },
    { timestamp: 180, events: [
      { type: "ITEM_PURCHASED", participantId: 1, itemId: 7003, timestamp: 130 },
      { type: "ITEM_PURCHASED", participantId: 1, itemId: 3152, timestamp: 140 },
      { type: "ITEM_UNDO", participantId: 1, beforeId: 3152, afterId: 1052, timestamp: 150 },
      { type: "ITEM_PURCHASED", participantId: 1, itemId: 3157, timestamp: 160 },
    ] },
  ];
  const result = replayLegendaryBuilds(rows, canonicalize);
  assert.deepEqual(result.players.get(1).purchases.map((purchase) => purchase.itemId), [3003, 3089, 3157]);
  assert.deepEqual(result.players.get(2).purchases.map((purchase) => purchase.itemId), [3157]);
  assert.equal(result.players.get(1).unresolvedUndos, 0);
  assert.equal(result.players.get(1).purchases[0].hasPreviousFrame, true);
});

test("canonicalizes stacked Tear and Ornn variants without treating components as legendaries", () => {
  assert.equal(canonicalize(3040), 3003);
  assert.equal(canonicalize(7003), 3089);
  assert.equal(canonicalize(1001), null);
  assert.equal(canonicalize(2003), null);
  assert.equal(canonicalize(9999), undefined);
  assert.equal(canonicalize(9001), undefined);
  const rows = [{ timestamp: 60, participants: [{ participantId: 1 }], events: [
    { type: "ITEM_PURCHASED", participantId: 1, itemId: 3040, timestamp: 10 },
    { type: "ITEM_UNDO", participantId: 1, beforeId: 3003, afterId: 0, timestamp: 20 },
    { type: "ITEM_PURCHASED", participantId: 1, itemId: 3089, timestamp: 30 },
  ] }];
  assert.deepEqual(replayLegendaryBuilds(rows, canonicalize).players.get(1).purchases.map((x) => x.itemId), [3089]);
});

test("does not undo a sold purchase, but can undo a sale before undoing its purchase", () => {
  const rows = [{ timestamp: 60, participants: [{ participantId: 1 }, { participantId: 2 }], events: [
    { type: "ITEM_PURCHASED", participantId: 1, itemId: 3089, timestamp: 10 },
    { type: "ITEM_SOLD", participantId: 1, itemId: 3089, timestamp: 20 },
    { type: "ITEM_UNDO", participantId: 1, beforeId: 3089, afterId: 0, timestamp: 30 },
    { type: "ITEM_PURCHASED", participantId: 2, itemId: 3157, timestamp: 10 },
    { type: "ITEM_SOLD", participantId: 2, itemId: 3157, timestamp: 20 },
    { type: "ITEM_UNDO", participantId: 2, beforeId: 0, afterId: 3157, timestamp: 30 },
    { type: "ITEM_UNDO", participantId: 2, beforeId: 3157, afterId: 0, timestamp: 40 },
  ] }];
  const { players } = replayLegendaryBuilds(rows, canonicalize);
  assert.deepEqual(players.get(1).purchases.map((purchase) => purchase.itemId), [3089]);
  assert.equal(players.get(1).unresolvedUndos, 1);
  assert.deepEqual(players.get(2).purchases, []);
  assert.equal(players.get(2).unresolvedUndos, 0);
});

test("exposes unknown undo IDs and unknown metadata rather than guessing", () => {
  const rows = [{ timestamp: 60, participants: [{ participantId: 1 }], events: [
    { type: "ITEM_PURCHASED", participantId: 1, itemId: 9999, timestamp: 10 },
    { type: "ITEM_UNDO", participantId: 1, beforeId: 0, afterId: 0, timestamp: 20 },
  ] }];
  const player = replayLegendaryBuilds(rows, canonicalize).players.get(1);
  assert.equal(player.unresolvedUndos, 1);
  assert.deepEqual(player.unknownItemIds, [9999]);
  assert.deepEqual(player.purchases, []);
});

test("aggregates each ordered position and counts repeated late items once per build", () => {
  const buckets = {};
  const build = [3003, 3089, 3152, 3157, 3165, 3157].map((itemId) => ({ itemId }));
  accumulateLegendaryBuild(buckets, build);
  assert.deepEqual(buckets, {
    "1st Item": { 3003: 1 }, "2nd Item": { 3089: 1 }, "3rd Item": { 3152: 1 },
    "4+ Items": { 3157: 1, 3165: 1 },
  });
  accumulateLegendaryBuild(buckets, build);
  assert.equal(buckets["4+ Items"][3157], 2);
});

test("checks final items against canonical purchases without treating inventory as purchase order", () => {
  const purchases = [{ itemId: 3003 }, { itemId: 3089 }];
  assert.deepEqual(auditFinalLegendaryItems(purchases, [3040, 7003, 3089, 1001, 9999, 0, 0], canonicalize),
    { retained: 3, unmatched: 1, unknown: 1 });
});

test("tracks destroyed components and both halves of an undo without deleting sold history", () => {
  const rows = [{ timestamp: 60, participants: [{ participantId: 1 }], events: [
    { type: "ITEM_PURCHASED", participantId: 1, itemId: 1052, timestamp: 1 },
    { type: "ITEM_DESTROYED", participantId: 1, itemId: 1052, timestamp: 2 },
    { type: "ITEM_PURCHASED", participantId: 1, itemId: 3003, timestamp: 3 },
    { type: "ITEM_UNDO", participantId: 1, beforeId: 3003, afterId: 1052, timestamp: 4 },
    { type: "ITEM_DESTROYED", participantId: 1, itemId: 1052, timestamp: 5 },
    { type: "ITEM_PURCHASED", participantId: 1, itemId: 3089, timestamp: 6 },
    { type: "ITEM_SOLD", participantId: 1, itemId: 3089, timestamp: 7 },
    { type: "ITEM_UNDO", participantId: 1, beforeId: 0, afterId: 3089, timestamp: 8 },
    { type: "ITEM_SOLD", participantId: 1, itemId: 3089, timestamp: 9 },
  ] }];
  const player = replayLegendaryBuilds(rows, canonicalize).players.get(1);
  assert.deepEqual(player.activeBag, []);
  assert.deepEqual(player.purchases.map(({ itemId, purchasedAt, soldAt, active }) => ({ itemId, purchasedAt, soldAt, active })),
    [{ itemId: 3089, purchasedAt: 6, soldAt: 9, active: false }]);
  assert.deepEqual(validateLegendaryHistory(player, [0, 0, 0, 0, 0, 0, 0], canonicalize), []);
});

test("reports invariant failures and does not infer a zero-ID undo", () => {
  const rows = [{ timestamp: 60, participants: [{ participantId: 1 }], events: [
    ...[3003, 3089, 3152, 3157, 3165, 3003, 3089].map((itemId, index) =>
      ({ type: "ITEM_PURCHASED", participantId: 1, itemId, timestamp: index + 1 })),
    { type: "ITEM_UNDO", participantId: 1, beforeId: 0, afterId: 0, timestamp: 9 },
  ] }];
  const player = replayLegendaryBuilds(rows, canonicalize).players.get(1);
  assert.equal(player.unresolvedUndos, 1);
  assert.deepEqual(validateLegendaryHistory(player, [0, 0, 0, 0, 0, 0, 0], canonicalize),
    ["capacityExceeded", "finalInventoryMismatch"]);
  assert.deepEqual(validateLegendaryHistory(player, undefined, canonicalize),
    ["capacityExceeded", "missingFinalInventory"]);
});

test("matches final Legendary items as a multiset and normalizes transformations", () => {
  const rows = [{ timestamp: 60, participants: [{ participantId: 1 }], events: [
    { type: "ITEM_PURCHASED", participantId: 1, itemId: 3003, timestamp: 10 },
    { type: "ITEM_UNDO", participantId: 1, beforeId: 0, afterId: 0, timestamp: 20 },
  ] }];
  const player = replayLegendaryBuilds(rows, canonicalize).players.get(1);
  assert.equal(player.unresolvedUndos, 1);
  assert.deepEqual(validateLegendaryHistory(player, [3040, 0, 0, 0, 0, 0, 0], canonicalize), []);
  assert.deepEqual(validateLegendaryHistory(player, [3040, 3003, 0, 0, 0, 0, 0], canonicalize),
    ["finalInventoryMismatch"]);
  player.purchases[0].soldAt = 1;
  assert.deepEqual(validateLegendaryHistory(player, [3040, 0, 0, 0, 0, 0, 0], canonicalize),
    ["soldBeforePurchase"]);
});

test("does not count an automatic transformed item as another purchase", () => {
  const rows = [{ timestamp: 60, participants: [{ participantId: 1 }], events: [
    { type: "ITEM_PURCHASED", participantId: 1, itemId: 3003, timestamp: 10 },
    { type: "ITEM_DESTROYED", participantId: 1, itemId: 3003, timestamp: 20 },
    { type: "ITEM_PURCHASED", participantId: 1, itemId: 3040, timestamp: 20 },
    { type: "ITEM_SOLD", participantId: 1, itemId: 3040, timestamp: 30 },
  ] }];
  const player = replayLegendaryBuilds(rows, canonicalize).players.get(1);
  assert.deepEqual(player.purchases.map(({ itemId, purchasedAt, soldAt }) => ({ itemId, purchasedAt, soldAt })),
    [{ itemId: 3003, purchasedAt: 10, soldAt: 30 }]);
  assert.equal(player.unmatchedRemovals, 0);
  assert.deepEqual(validateLegendaryHistory(player, [0, 0, 0, 0, 0, 0, 0], canonicalize), []);
});

test("reconciles an automatic support evolution without creating a Legendary purchase", () => {
  const rows = [{ timestamp: 60, participants: [{ participantId: 1 }], events: [
    { type: "ITEM_PURCHASED", participantId: 1, itemId: 3865, timestamp: 1 },
    { type: "ITEM_DESTROYED", participantId: 1, itemId: 3865, timestamp: 2 },
    { type: "ITEM_DESTROYED", participantId: 1, itemId: 3866, timestamp: 3 },
    { type: "ITEM_DESTROYED", participantId: 1, itemId: 3867, timestamp: 4 },
    { type: "ITEM_PURCHASED", participantId: 1, itemId: 3089, timestamp: 5 },
  ] }];
  const player = replayLegendaryBuilds(rows, canonicalize).players.get(1);
  assert.equal(player.unmatchedRemovals, 0);
  assert.deepEqual(player.purchases.map((item) => item.itemId), [3089]);
  assert.deepEqual(validateLegendaryHistory(player, [3869, 3089, 0, 0, 0, 0, 0], canonicalize), []);
  assert.deepEqual(validateLegendaryHistory(player, [3089, 0, 0, 0, 0, 0, 0], canonicalize),
    ["supportEvolutionUnresolved"]);
  assert.equal(player.supportUpgrades[0].itemId, null);
});

test("records and undoes a support upgrade sale without adding purchase history", () => {
  const rows = [{ timestamp: 60, participants: [{ participantId: 1 }], events: [
    { type: "ITEM_DESTROYED", participantId: 1, itemId: 3867, timestamp: 1 },
    { type: "ITEM_SOLD", participantId: 1, itemId: 3877, timestamp: 2 },
    { type: "ITEM_UNDO", participantId: 1, beforeId: 0, afterId: 3877, timestamp: 3 },
  ] }];
  const player = replayLegendaryBuilds(rows, canonicalize).players.get(1);
  assert.deepEqual(player.purchases, []);
  assert.equal(player.unmatchedLegendarySales, 0);
  assert.equal(player.unresolvedUndos, 0);
  assert.deepEqual(validateLegendaryHistory(player, [3877, 0, 0, 0, 0, 0, 0], canonicalize), []);
});

test("records an observed support upgrade purchase without duplicating its evolution", () => {
  const rows = [{ timestamp: 60, participants: [{ participantId: 1 }], events: [
    { type: "ITEM_DESTROYED", participantId: 1, itemId: 3867, timestamp: 10 },
    { type: "ITEM_PURCHASED", participantId: 1, itemId: 3869, timestamp: 10 },
  ] }];
  const player = replayLegendaryBuilds(rows, canonicalize).players.get(1);
  assert.deepEqual(player.purchases.map((item) => item.itemId), [3869]);
  assert.equal(player.activeBag.length, 1);
  assert.equal(player.supportUpgrades[0].purchaseObserved, true);
  assert.deepEqual(validateActiveLegendaryInventory(player, [3869, 0, 0, 0, 0, 0, 0], canonicalize), []);
});

test("keeps an observed non-Legendary support upgrade out of purchase buckets", () => {
  const nonLegendary = legendaryCanonicalizer(items, new Set([3089]));
  const rows = [{ timestamp: 60, participants: [{ participantId: 1 }], events: [
    { type: "ITEM_DESTROYED", participantId: 1, itemId: 3867, timestamp: 10 },
    { type: "ITEM_PURCHASED", participantId: 1, itemId: 3869, timestamp: 10 },
    { type: "ITEM_SOLD", participantId: 1, itemId: 3869, timestamp: 20 },
  ] }];
  const player = replayLegendaryBuilds(rows, nonLegendary).players.get(1);
  assert.deepEqual(player.purchases, []);
  assert.deepEqual(player.supportUpgrades.map(({ itemId, active, soldAt, purchaseObserved }) =>
    ({ itemId, active, soldAt, purchaseObserved })), [{ itemId: 3869, active: false, soldAt: 20, purchaseObserved: true }]);
  assert.equal(player.activeBag.length, 0);
});

test("undoes a separately classified support purchase without retaining it", () => {
  const nonLegendary = legendaryCanonicalizer(items, new Set([3089]));
  const rows = [{ timestamp: 60, participants: [{ participantId: 1 }], events: [
    { type: "ITEM_DESTROYED", participantId: 1, itemId: 3867, timestamp: 10 },
    { type: "ITEM_PURCHASED", participantId: 1, itemId: 3869, timestamp: 10 },
    { type: "ITEM_UNDO", participantId: 1, beforeId: 3869, afterId: 3867, timestamp: 20 },
  ] }];
  const player = replayLegendaryBuilds(rows, nonLegendary).players.get(1);
  assert.equal(player.unmatchedRemovals, 1);
  assert.equal(player.unresolvedUndos, 0);
  assert.equal(player.supportUpgrades[0].undone, true);
  assert.deepEqual(player.activeBag.map((item) => item.rawItemId), [3867]);
});

test("ignores only untracked trinket and consumable destruction without removing other items", () => {
  const rows = [{ timestamp: 60, participants: [{ participantId: 1 }], events: [
    { type: "ITEM_PURCHASED", participantId: 1, itemId: 3089, timestamp: 1 },
    { type: "ITEM_DESTROYED", participantId: 1, itemId: 2003, timestamp: 2 },
    { type: "ITEM_DESTROYED", participantId: 1, itemId: 1052, timestamp: 3 },
  ] }];
  const player = replayLegendaryBuilds(rows, canonicalize, { consumables: new Set([2003]) }).players.get(1);
  assert.equal(player.unmatchedRemovals, 1);
  assert.equal(player.activeBag[0].rawItemId, 3089);
});

test("checks simulated capacity at frame boundaries with stacks and trinkets", () => {
  const rows = [
    { timestamp: 60, participants: [{ participantId: 1 }], events: [
      ...[3003, 3089, 3152, 3157, 3165, 2003, 2003, 3340].map((itemId, index) =>
        ({ type: "ITEM_PURCHASED", participantId: 1, itemId, timestamp: index + 1 })),
    ] },
    { timestamp: 120, events: [
      { type: "ITEM_DESTROYED", participantId: 1, itemId: 2138, timestamp: 70 },
      { type: "ITEM_PURCHASED", participantId: 1, itemId: 2138, timestamp: 70 },
      { type: "ITEM_PURCHASED", participantId: 1, itemId: 1052, timestamp: 80 },
      { type: "ITEM_DESTROYED", participantId: 1, itemId: 1052, timestamp: 90 },
    ] },
  ];
  const player = replayLegendaryBuilds(rows, canonicalize, {
    stackLimits: { 2003: 5 }, trinkets: new Set([3340]),
  }).players.get(1);
  assert.equal(player.maxBagSlots, 6);
  assert.equal(player.bagCapacityExceeded, false);
  assert.equal(player.unmatchedRemovals, 0);
  assert.ok(!player.activeBag.some((entry) => entry.rawItemId === 2138));
});

test("separates active inventory reconciliation from uncertain sold-item order", () => {
  const rows = [{ timestamp: 60, participants: [{ participantId: 1 }], events: [
    { type: "ITEM_PURCHASED", participantId: 1, itemId: 3089, timestamp: 1 },
    { type: "ITEM_SOLD", participantId: 1, itemId: 3089, timestamp: 2 },
    { type: "ITEM_UNDO", participantId: 1, beforeId: 0, afterId: 0, timestamp: 3 },
  ] }];
  const player = replayLegendaryBuilds(rows, canonicalize).players.get(1);
  assert.deepEqual(validateActiveLegendaryInventory(player, [0, 0, 0, 0, 0, 0, 0], canonicalize), []);
  assert.deepEqual(validateSoldItemTimeline(player), ["unresolvedUndo"]);
});

test("checks sold-item capacity during its purchase-to-sale interval, not afterwards", () => {
  const rows = [
    { timestamp: 15, participants: [{ participantId: 1 }], events: [
      { type: "ITEM_PURCHASED", participantId: 1, itemId: 3089, timestamp: 10 },
    ] },
    { timestamp: 25, events: [
      { type: "ITEM_SOLD", participantId: 1, itemId: 3089, timestamp: 20 },
    ] },
    { timestamp: 45, events: Array.from({ length: 7 }, (_, index) =>
      ({ type: "ITEM_PURCHASED", participantId: 1, itemId: 1052, timestamp: 30 + index })) },
  ];
  const player = replayLegendaryBuilds(rows, canonicalize).players.get(1);
  assert.equal(player.bagCapacityExceeded, true);
  assert.equal(player.soldBagCapacityExceeded, false);
  assert.deepEqual(validateSoldItemTimeline(player), []);
});
