import { readFileSync } from "node:fs";
import { join, resolve } from "node:path";
import { DatabaseSync } from "node:sqlite";
import { gunzipSync } from "node:zlib";
import { accumulateLegendaryBuild, finalLegendaryDifference, replayLegendaryBuilds,
  validateActiveLegendaryInventory, validateSoldItemTimeline } from "./legendary-builds.mjs";
import { catalogForPatch, loadLegendaryCatalog } from "./legendary-catalog.mjs";

function main() {
  if (process.argv.length !== 2) throw new Error("This report uses the bundled static catalog and takes no arguments.");
  const catalog = loadLegendaryCatalog();
  const directory = resolve(process.env.DRAFTSYNC_COLLECTOR_DIR || "collector-data");
  const db = new DatabaseSync(join(directory, "collector.sqlite"), { readOnly: true });
  let matches;
  try { matches = db.prepare("SELECT match_id FROM matches WHERE status='complete' ORDER BY match_id").all(); }
  finally { db.close(); }
  const metadata = new Map();
  const result = {
    generatedAt: new Date().toISOString(),
    classification: "CommunityDragon client epicness 5 and Data Dragon Summoner's Rift map flag; independent tier validation is pending",
    completedMatchesInIndex: matches.length, matchesProcessed: 0, matchesOutsideCatalog: 0,
    participantIdentityVerifiedMatches: 0, participantIdentityUnverifiedMatches: 0,
    participants: 0, pairedParticipants: 0, activeInventoryReconciled: 0, soldTimelineConsistent: 0,
    invariantPassingHistories: 0, excludedHistories: 0,
    activeInventoryFailures: {}, soldTimelineFailures: {},
    patches: {},
  };
  for (const { match_id } of matches) {
    if (!/^[A-Z0-9]+_[0-9]+$/.test(match_id)) throw new Error("Invalid match ID.");
    const rows = gunzipSync(readFileSync(join(directory, "snapshots", `${match_id}.ndjson.gz`)))
      .toString("utf8").trim().split("\n").map((line) => JSON.parse(line));
    const first = rows[0];
    if (first?.matchId !== match_id || first.schemaVersion !== 1 || first.participants?.length !== 10 ||
        new Set(first.participants.map((player) => player.participantId)).size !== 10 ||
        rows.some((row) => row.matchId !== match_id || row.patch !== first.patch ||
          row.pairingVerified !== first.pairingVerified) ||
        (first.pairingVerified !== undefined && first.pairingVerified !== true)) {
      throw new Error(`Invalid snapshot output for ${match_id}.`);
    }
    if (!Object.hasOwn(catalog.patches, first.patch)) { result.matchesOutsideCatalog++; continue; }
    if (!metadata.has(first.patch)) metadata.set(first.patch, catalogForPatch(catalog, first.patch));
    const patchCatalog = metadata.get(first.patch);
    const patch = result.patches[first.patch] ||= {
      matches: 0, participants: 0, invariantPassingHistories: 0, excludedHistories: 0, failureCounts: {},
      pairedParticipants: 0, activeInventoryReconciled: 0, soldTimelineConsistent: 0,
      activeInventoryFailures: {}, soldTimelineFailures: {},
      passingWithUnresolvedUndos: 0, passingWithUnmatchedRemovals: 0, passingWithUnmatchedLegendarySales: 0,
      sentinelPurchases: 0, supportItemUpgrades: patchCatalog.supportItemUpgrades,
      inferredSupportUpgradeParticipants: {}, observedSupportUpgradeParticipants: {}, soldSupportUpgradeEvents: {},
      missingFinalItemCounts: {}, extraActiveItemCounts: {}, unmatchedRemovalItemCounts: {},
      buckets: { "1st Item": {}, "2nd Item": {}, "3rd Item": {}, "4+ Items": {} },
    };
    result.matchesProcessed++;
    if (first.pairingVerified) result.participantIdentityVerifiedMatches++;
    else result.participantIdentityUnverifiedMatches++;
    patch.matches++;
    const replay = replayLegendaryBuilds(rows, patchCatalog.canonicalize, patchCatalog);
    patch.sentinelPurchases += replay.sentinelPurchases;
    for (const participant of first.participants) {
      const player = replay.players.get(participant.participantId);
      for (const id of player.unmatchedRemovalIds) {
        patch.unmatchedRemovalItemCounts[id] = (patch.unmatchedRemovalItemCounts[id] || 0) + 1;
      }
      result.participants++;
      patch.participants++;
      if (participant.finalItems !== undefined) { result.pairedParticipants++; patch.pairedParticipants++; }
      const inventoryFailures = validateActiveLegendaryInventory(player, participant.finalItems, patchCatalog.canonicalize);
      const timelineFailures = validateSoldItemTimeline(player);
      if (!inventoryFailures.length) { result.activeInventoryReconciled++; patch.activeInventoryReconciled++; }
      if (!timelineFailures.length) { result.soldTimelineConsistent++; patch.soldTimelineConsistent++; }
      for (const [failures, overall, local] of [
        [inventoryFailures, result.activeInventoryFailures, patch.activeInventoryFailures],
        [timelineFailures, result.soldTimelineFailures, patch.soldTimelineFailures],
      ]) {
        for (const reason of failures) {
          overall[reason] = (overall[reason] || 0) + 1;
          local[reason] = (local[reason] || 0) + 1;
        }
      }
      if (participant.finalItems !== undefined) {
        const difference = finalLegendaryDifference(player, participant.finalItems, patchCatalog.canonicalize);
        if (difference.inferredSupportUpgrade !== null) {
          const id = difference.inferredSupportUpgrade;
          patch.inferredSupportUpgradeParticipants[id] = (patch.inferredSupportUpgradeParticipants[id] || 0) + 1;
        }
        if (inventoryFailures.includes("finalInventoryMismatch")) {
          for (const id of difference.missing) patch.missingFinalItemCounts[id] = (patch.missingFinalItemCounts[id] || 0) + 1;
          for (const id of difference.extra) patch.extraActiveItemCounts[id] = (patch.extraActiveItemCounts[id] || 0) + 1;
        }
      }
      for (const upgrade of player.supportUpgrades) {
        if (upgrade.itemId !== null && upgrade.purchaseObserved && !upgrade.undone &&
            patchCatalog.supportItemUpgrades.some((item) => item.id === upgrade.itemId && item.category === "Support item upgrade")) {
          patch.observedSupportUpgradeParticipants[upgrade.itemId] =
            (patch.observedSupportUpgradeParticipants[upgrade.itemId] || 0) + 1;
        }
        if (upgrade.itemId !== null && upgrade.soldAt !== null) {
          patch.soldSupportUpgradeEvents[upgrade.itemId] = (patch.soldSupportUpgradeEvents[upgrade.itemId] || 0) + 1;
        }
      }
      const failures = [...new Set([...inventoryFailures, ...timelineFailures])];
      if (failures.length) {
        result.excludedHistories++;
        patch.excludedHistories++;
        for (const reason of failures) {
          patch.failureCounts[reason] = (patch.failureCounts[reason] || 0) + 1;
        }
        continue;
      }
      result.invariantPassingHistories++;
      patch.invariantPassingHistories++;
      if (player.unresolvedUndos) patch.passingWithUnresolvedUndos++;
      if (player.unmatchedRemovals) patch.passingWithUnmatchedRemovals++;
      if (player.unmatchedLegendarySales) patch.passingWithUnmatchedLegendarySales++;
      if (player.purchases.some((purchase) => !patchCatalog.ids.has(purchase.itemId))) {
        throw new Error(`Non-Legendary purchase in retained history for ${match_id}.`);
      }
      accumulateLegendaryBuild(patch.buckets, player.purchases);
    }
  }
  console.log(JSON.stringify({ ...result, allRetainedItemsInStaticAllowlist: true, limitations: [
    "Inventory and sold-timeline checks are separate. Passing is not independent proof of purchase order, sold-item order, item-tier semantics, or complete bag reconstruction.",
    "Final inventories are unavailable for older snapshots. Such participants cannot be reconciled and are counted under missingFinalInventory.",
    "Paired participants have final-item labels embedded from the match summary; older snapshots lack recorded PUUID-pairing verification.",
    "Failure counts can overlap. Simulated bag capacity is a diagnostic: automatic grants and unobserved consumptions can make the reconstructed bag incomplete.",
    "A support quest upgrade can be identified from a later sale or, when uniquely attributable, the final inventory after an observed Bounty of Worlds destruction; this inference is not a purchase and is never a prediction feature.",
    "The Data Dragon map flag and CommunityDragon client tier are not independent verification of availability or classification. Static catalog sources and hashes are recorded in the catalog.",
    "Fourth and later items count at most once per item per participant. Match participants are not independent samples.",
  ] }, null, 2));
}

try { main(); } catch (error) { console.error(`Builds report failed: ${error.message}`); process.exitCode = 1; }
