import { readFileSync } from "node:fs";
import { join, resolve } from "node:path";
import { pathToFileURL } from "node:url";
import { DatabaseSync } from "node:sqlite";
import { gunzipSync } from "node:zlib";

const elixirs = new Set([2138, 2139, 2140]);

export function reconstructInventory(events, participantId) {
  const items = new Map();
  const invalidRemovalItems = [];
  let unknownUndos = 0;
  let immediateElixirUses = 0;
  const add = (id) => items.set(id, (items.get(id) || 0) + 1);
  const remove = (id) => {
    const count = items.get(id) || 0;
    if (!count) { invalidRemovalItems.push(id); return; }
    if (count === 1) items.delete(id);
    else items.set(id, count - 1);
  };
  const playerEvents = events.filter((event) => event.participantId === participantId);
  for (let index = 0; index < playerEvents.length; index++) {
    const event = playerEvents[index];
    const next = playerEvents[index + 1];
    if (event.type === "ITEM_DESTROYED" && elixirs.has(event.itemId) && Number.isSafeInteger(event.timestamp) &&
        next?.type === "ITEM_PURCHASED" && next.itemId === event.itemId &&
        next.timestamp === event.timestamp) {
      immediateElixirUses++;
      index++;
      continue;
    }
    if (event.type === "ITEM_PURCHASED" && event.itemId > 0) add(event.itemId);
    if ((event.type === "ITEM_SOLD" || event.type === "ITEM_DESTROYED") && event.itemId > 0) remove(event.itemId);
    if (event.type === "ITEM_UNDO") {
      if (!event.beforeId && !event.afterId) unknownUndos++;
      if (event.beforeId > 0) remove(event.beforeId);
      if (event.afterId > 0) add(event.afterId);
    }
  }
  return { items: [...items].flatMap(([id, count]) => Array(count).fill(id)).sort((a, b) => a - b),
    invalidRemovals: invalidRemovalItems.length, invalidRemovalItems, unknownUndos, immediateElixirUses };
}

export function inventoryDifference(expected, observed) {
  const counts = new Map();
  for (const id of expected) counts.set(id, (counts.get(id) || 0) + 1);
  for (const id of observed) counts.set(id, (counts.get(id) || 0) - 1);
  return {
    missing: [...counts].flatMap(([id, count]) => Array(Math.max(0, count)).fill(id)).sort((a, b) => a - b),
    extra: [...counts].flatMap(([id, count]) => Array(Math.max(0, -count)).fill(id)).sort((a, b) => a - b),
  };
}

function main() {
  const directory = resolve(process.env.DRAFTSYNC_COLLECTOR_DIR || "collector-data");
  const db = new DatabaseSync(join(directory, "collector.sqlite"), { readOnly: true });
  let matches;
  try { matches = db.prepare("SELECT match_id FROM matches WHERE status='complete' ORDER BY match_id").all(); }
  finally { db.close(); }
  const result = { generatedAt: new Date().toISOString(), completedMatches: matches.length,
    matchesWithFinalItems: 0, matchesWithoutFinalItems: 0, participants: 0, exactMatches: 0,
    participantsWithInvalidRemovals: 0, participantsWithUnknownUndos: 0, immediateElixirUses: 0, byPatch: {},
    missingFinalItemCounts: {}, extraReconstructedItemCounts: {}, invalidRemovalItemCounts: {} };
  const tally = (counts, ids) => {
    for (const id of ids) counts[id] = (counts[id] || 0) + 1;
  };
  for (const { match_id } of matches) {
    if (!/^[A-Z0-9]+_[0-9]+$/.test(match_id)) throw new Error("Invalid match ID.");
    const rows = gunzipSync(readFileSync(join(directory, "snapshots", `${match_id}.ndjson.gz`)))
      .toString("utf8").trim().split("\n").map((line) => JSON.parse(line));
    const first = rows[0];
    if (first?.matchId !== match_id || first.schemaVersion !== 1 || first.participants?.length !== 10 ||
        rows.some((row) => row.matchId !== match_id || row.patch !== first.patch)) {
      throw new Error(`Invalid snapshot output for ${match_id}.`);
    }
    const annotated = first.participants.filter((player) => Array.isArray(player.finalItems));
    if (!annotated.length) { result.matchesWithoutFinalItems++; continue; }
    if (annotated.length !== 10 || annotated.some((player) => player.finalItems.length !== 7 ||
      player.finalItems.some((id) => !Number.isSafeInteger(id) || id < 0))) {
      throw new Error(`Invalid final inventories for ${match_id}.`);
    }
    result.matchesWithFinalItems++;
    const patch = result.byPatch[first.patch] ||= { matches: 0, participants: 0, exactMatches: 0 };
    patch.matches++;
    const events = rows.flatMap((row) => row.events);
    for (const player of annotated) {
      const observed = reconstructInventory(events, player.participantId);
      const expected = player.finalItems.filter((item) => item > 0).sort((a, b) => a - b);
      const { missing, extra } = inventoryDifference(expected, observed.items);
      const exact = missing.length === 0 && extra.length === 0;
      result.participants++; patch.participants++;
      if (exact) { result.exactMatches++; patch.exactMatches++; }
      if (observed.invalidRemovals) result.participantsWithInvalidRemovals++;
      if (observed.unknownUndos) result.participantsWithUnknownUndos++;
      result.immediateElixirUses += observed.immediateElixirUses;
      tally(result.missingFinalItemCounts, missing);
      tally(result.extraReconstructedItemCounts, extra);
      tally(result.invalidRemovalItemCounts, observed.invalidRemovalItems);
    }
  }
  console.log(JSON.stringify({ ...result, limitations: [
    "Final item IDs are post-game validation labels, never purchase-time model features.",
    "A final-inventory match does not prove intermediate inventory reconstruction or item classification is correct.",
    "Same-timestamp elixir destruction followed by purchase is treated as an immediate use; this rule requires further validation.",
    "Timeline events may omit automatic transformations or represent stacks and undo operations in ways this simple reconstruction does not handle.",
  ] }, null, 2));
}

if (process.argv[1] && import.meta.url === pathToFileURL(resolve(process.argv[1])).href) {
  try { main(); } catch (error) { console.error(`Inventory audit failed: ${error.message}`); process.exitCode = 1; }
}
