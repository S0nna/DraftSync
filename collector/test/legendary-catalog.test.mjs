import { test } from "node:test";
import assert from "node:assert/strict";
import { buildPatchCatalog } from "../generate-legendary-allowlist.mjs";
import { catalogForPatch } from "../legendary-catalog.mjs";

test("generates canonical client-tier items, rejects boots, and records support tiers", () => {
  const tiers = { 1011: 4, 1031: 4, 3003: 5, 3040: 5, 3041: 5, 3089: 5, 3172: 5,
    3869: 5, 3870: 5, 3871: 5, 3876: 5, 3877: 4, 9998: 5 };
  const client = Object.fromEntries(Object.entries(tiers).map(([id, epicness]) =>
    [`Items/${id}`, { itemID: Number(id), epicness }]));
  const items = Object.fromEntries(Object.keys(tiers).map((id) =>
    [id, { name: `Item ${id}`, maps: { 11: true }, tags: [] }]));
  items[3040].specialRecipe = 3003;
  items[9998].tags = ["Boots"];
  const patch = buildPatchCatalog(client, items, "16.23.1", {});
  const lookup = catalogForPatch({ patches: { "16.23": patch } }, "16.23");
  assert.equal(lookup.canonicalize(3041), 3041);
  assert.equal(lookup.canonicalize(3040), 3003);
  assert.equal(lookup.canonicalize(3172), null);
  assert.equal(lookup.canonicalize(9998), null);
  assert.equal(lookup.canonicalize(1011), null);
  assert.equal(lookup.canonicalize(123456), undefined);
  assert.equal(patch.supportItemUpgrades.find((item) => item.id === 3877).category, "Support item upgrade");
  assert.equal(patch.supportItemUpgrades.find((item) => item.id === 3869).category, "Legendary");
  client["Items/3089"].epicness = 4;
  assert.throws(() => buildPatchCatalog(client, items, "16.23.1", {}), /Unexpected client tier/);
});
