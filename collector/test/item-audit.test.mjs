import { test } from "node:test";
import assert from "node:assert/strict";
import { auditPlayer, finalPurchaseCategory, purchaseCategory } from "../item-audit.mjs";
import { observedPurchases } from "../analysis.mjs";

const items = {
  1001: { maps: { 11: true }, gold: { purchasable: true, total: 300 }, tags: ["Boots"] },
  3008: { maps: { 11: true }, gold: { purchasable: true, total: 1100 }, tags: ["Boots"], from: ["1001"], into: ["3168"] },
  3020: { maps: { 11: true }, gold: { purchasable: true, total: 1100 }, tags: ["Boots"], from: ["1001"], into: ["3175"] },
  3168: { maps: { 11: true }, gold: { purchasable: true, total: 1100 }, from: ["3008"] },
  3175: { maps: { 11: true }, gold: { purchasable: true, total: 1100 }, tags: ["Boots"], from: ["3020"] },
  3145: { maps: { 11: true }, gold: { purchasable: true, total: 1100 }, from: ["1052"], into: ["3152"] },
  3152: { maps: { 11: true }, gold: { purchasable: true, total: 2650 }, from: ["3145"] },
  3003: { maps: { 11: true }, gold: { purchasable: true, total: 2900 }, from: ["3802"] },
  3040: { maps: { 11: true }, gold: { purchasable: false, total: 2900 }, specialRecipe: 3003 },
};

test("classifies the focused purchase scope and retains uncertainty for unknown items", () => {
  assert.equal(purchaseCategory(1001, items), "bootsTier1");
  assert.equal(purchaseCategory(3020, items), "bootsTier2");
  assert.equal(purchaseCategory(3145, items), "epicCandidate");
  assert.equal(purchaseCategory(3152, items), "legendaryCandidate");
  assert.equal(purchaseCategory(9999, items), "unknown");
  assert.equal(purchaseCategory(3175, items), "bootsTier2");
  assert.equal(purchaseCategory(3168, items), "bootsTier2");
});

test("checks retained transformed items against their purchase rather than treating transforms as purchases", () => {
  assert.deepEqual(finalPurchaseCategory(3175, items), { category: "bootsTier2", purchaseId: 3020 });
  assert.deepEqual(finalPurchaseCategory(3040, items), { category: "legendaryCandidate", purchaseId: 3003 });
  const purchases = [{ itemId: 3145 }, { itemId: 3020 }, { itemId: 3003 }, { itemId: 3145 }];
  const audit = auditPlayer(purchases, [3175, 3040, 3152, 0, 0, 0, 0], items);
  assert.deepEqual(audit.counts, { epicBeforeFirst: 1, epicAfterFirstIgnored: 1,
    bootsTier1: 0, bootsTier2: 1, legendaryCandidate: 1, unknown: 0 });
  assert.deepEqual(audit.finalChecks.map((check) => check.purchaseObserved), [true, true, false]);
  const directUpgrade = auditPlayer([{ itemId: 3168 }], [3168, 0, 0, 0, 0, 0, 0], items);
  assert.equal(directUpgrade.counts.bootsTier2, 1);
  assert.equal(directUpgrade.finalChecks[0].purchaseObserved, true);
});

test("removes identifiable undone purchases and reports unknown undo IDs", () => {
  const rows = [{ timestamp: 60000, participants: [{ participantId: 1 }], events: [
    { type: "ITEM_PURCHASED", participantId: 1, itemId: 3152, timestamp: 100 },
    { type: "ITEM_UNDO", participantId: 1, beforeId: 3152, afterId: 0, timestamp: 200 },
    { type: "ITEM_PURCHASED", participantId: 1, itemId: 3145, timestamp: 300 },
    { type: "ITEM_UNDO", participantId: 1, beforeId: 0, afterId: 0, timestamp: 400 },
  ] }];
  const observed = observedPurchases(rows);
  assert.deepEqual(observed.choices.get(1).map((purchase) => purchase.itemId), [3145]);
  assert.equal(observed.unknownUndos, 1);
  assert.equal(auditPlayer(observed.choices.get(1), undefined, items).counts.epicBeforeFirst, 1);
});
