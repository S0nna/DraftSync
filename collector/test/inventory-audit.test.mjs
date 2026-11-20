import { test } from "node:test";
import assert from "node:assert/strict";
import { inventoryDifference, reconstructInventory } from "../inventory-audit.mjs";

test("reconstructs purchases, consumed components, sales, and undo events", () => {
  const events = [
    { type: "ITEM_PURCHASED", participantId: 1, itemId: 100 },
    { type: "ITEM_DESTROYED", participantId: 1, itemId: 100 },
    { type: "ITEM_PURCHASED", participantId: 1, itemId: 200 },
    { type: "ITEM_UNDO", participantId: 1, beforeId: 200, afterId: 100 },
    { type: "ITEM_PURCHASED", participantId: 1, itemId: 300 },
    { type: "ITEM_SOLD", participantId: 1, itemId: 300 },
    { type: "ITEM_PURCHASED", participantId: 2, itemId: 400 },
  ];
  assert.deepEqual(reconstructInventory(events, 1), {
    items: [100], invalidRemovals: 0, invalidRemovalItems: [], unknownUndos: 0, immediateElixirUses: 0,
  });
});

test("reports missing history and unidentifiable undo events", () => {
  const events = [
    { type: "ITEM_DESTROYED", participantId: 1, itemId: 100 },
    { type: "ITEM_UNDO", participantId: 1, beforeId: 0, afterId: 0 },
  ];
  assert.deepEqual(reconstructInventory(events, 1), {
    items: [], invalidRemovals: 1, invalidRemovalItems: [100], unknownUndos: 1, immediateElixirUses: 0,
  });
});

test("does not leave an immediately consumed elixir in the inventory", () => {
  const events = [
    { type: "ITEM_DESTROYED", participantId: 1, itemId: 2139, timestamp: 100 },
    { type: "ITEM_PURCHASED", participantId: 2, itemId: 100, timestamp: 100 },
    { type: "ITEM_PURCHASED", participantId: 1, itemId: 2139, timestamp: 100 },
    { type: "ITEM_PURCHASED", participantId: 1, itemId: 2138, timestamp: 200 },
    { type: "ITEM_DESTROYED", participantId: 1, itemId: 2140, timestamp: 300 },
    { type: "ITEM_PURCHASED", participantId: 1, itemId: 2140, timestamp: 301 },
  ];
  assert.deepEqual(reconstructInventory(events, 1), {
    items: [2138, 2140], invalidRemovals: 1, invalidRemovalItems: [2140],
    unknownUndos: 0, immediateElixirUses: 1,
  });
});

test("compares inventories as multisets, including repeated items", () => {
  assert.deepEqual(inventoryDifference([100, 100, 200], [100, 300, 300]), {
    missing: [100, 200], extra: [300, 300],
  });
  assert.deepEqual(inventoryDifference([100, 200], [200, 100]), { missing: [], extra: [] });
});
