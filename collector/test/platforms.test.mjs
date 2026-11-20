import { test } from "node:test";
import assert from "node:assert/strict";
import { matchPlatformForId, matchPlatforms, seedPlatforms } from "../platforms.mjs";

test("match IDs use their game platform for regional routing, including shared Americas routes", () => {
  assert.equal(matchPlatformForId("LA1_1763814497"), "LA1");
  assert.equal(matchPlatforms[matchPlatformForId("LA1_1763814497")], "AMERICAS");
  assert.equal(matchPlatforms[matchPlatformForId("EUW1_123")], "EUROPE");
  assert.equal(matchPlatforms[matchPlatformForId("KR_456")], "ASIA");
  assert.equal(matchPlatforms[matchPlatformForId("JP1_789")], "ASIA");
  assert.equal(seedPlatforms.NA1, "AMERICAS");
  assert.equal(matchPlatformForId("LA1_not-a-number"), null);
  assert.equal(matchPlatformForId("UNKNOWN_123"), null);
  assert.equal(matchPlatformForId(null), null);
});
