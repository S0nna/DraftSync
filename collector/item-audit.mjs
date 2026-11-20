import { readFileSync } from "node:fs";
import { join, resolve } from "node:path";
import { pathToFileURL } from "node:url";
import { DatabaseSync } from "node:sqlite";
import { gunzipSync } from "node:zlib";
import { isCompletedPurchaseCandidate, observedPurchases, officialJson } from "./analysis.mjs";

function tier2BootSource(id, items) {
  const item = items[String(id)];
  if ((item?.tags || []).includes("Boots") && (item.from || []).includes("1001")) return id;
  if (item?.from?.length !== 1) return null;
  const source = Number(item.from[0]);
  const base = items[String(source)];
  return (base?.tags || []).includes("Boots") && (base.from || []).includes("1001") &&
    (base.into || []).includes(String(id)) ? source : null;
}

export function purchaseCategory(id, items) {
  const item = items[String(id)];
  if (!item) return "unknown";
  if (!item.maps?.["11"] || !item.gold?.purchasable) return "other";
  if (id === 1001) return "bootsTier1";
  if (tier2BootSource(id, items) !== null) return "bootsTier2";
  if (isCompletedPurchaseCandidate(item)) return "legendaryCandidate";
  if (!(item.tags || []).includes("Boots") && item.from?.length &&
      (item.into || []).some((target) => isCompletedPurchaseCandidate(items[target]))) return "epicCandidate";
  return "other";
}

export function finalPurchaseCategory(id, items) {
  const item = items[String(id)];
  if (!item) return null;
  const bootSource = tier2BootSource(id, items);
  if (bootSource !== null && purchaseCategory(bootSource, items) === "bootsTier2") {
    return { category: "bootsTier2", purchaseId: bootSource };
  }
  const direct = purchaseCategory(id, items);
  if (["bootsTier1", "bootsTier2", "legendaryCandidate"].includes(direct)) {
    return { category: direct, purchaseId: id };
  }
  if (Number.isSafeInteger(item.specialRecipe) &&
      purchaseCategory(item.specialRecipe, items) === "legendaryCandidate") {
    return { category: "legendaryCandidate", purchaseId: item.specialRecipe };
  }
  return null;
}

export function auditPlayer(purchases, finalItems, items) {
  const classified = purchases.map((purchase) => ({
    ...purchase, category: purchaseCategory(purchase.itemId, items),
  }));
  const firstLegendary = classified.findIndex((purchase) => purchase.category === "legendaryCandidate");
  const counts = { epicBeforeFirst: 0, epicAfterFirstIgnored: 0, bootsTier1: 0, bootsTier2: 0,
    legendaryCandidate: 0, unknown: 0 };
  const decisions = [];
  for (let index = 0; index < classified.length; index++) {
    const purchase = classified[index];
    const category = purchase.category;
    if (category === "epicCandidate") {
      if (firstLegendary === -1 || index < firstLegendary) {
        counts.epicBeforeFirst++;
        decisions.push(purchase);
      } else counts.epicAfterFirstIgnored++;
    } else if (category !== "other") {
      counts[category]++;
      decisions.push(purchase);
    }
  }
  const finalChecks = [];
  if (finalItems) {
    for (const id of finalItems.filter((itemId) => itemId > 0)) {
      const target = finalPurchaseCategory(id, items);
      if (!target) continue;
      finalChecks.push({ ...target, finalId: id,
        purchaseObserved: classified.some((purchase) => purchase.itemId === target.purchaseId ||
          (target.category === "bootsTier2" && purchase.itemId === id)) });
    }
  }
  return { counts, decisions, finalChecks };
}

async function main() {
  const versions = await officialJson("https://ddragon.leagueoflegends.com/api/versions.json");
  if (!Array.isArray(versions) || !/^\d+\.\d+\.\d+$/.test(versions[0])) {
    throw new Error("Invalid Data Dragon versions.");
  }
  const patchVersions = new Map();
  for (const version of versions) {
    if (typeof version !== "string" || !/^\d+\.\d+\.\d+$/.test(version)) continue;
    const patch = version.split(".").slice(0, 2).join(".");
    if (!patchVersions.has(patch)) patchVersions.set(patch, version);
  }
  const directory = resolve(process.env.DRAFTSYNC_COLLECTOR_DIR || "collector-data");
  const db = new DatabaseSync(join(directory, "collector.sqlite"), { readOnly: true });
  let matches;
  try { matches = db.prepare("SELECT match_id FROM matches WHERE status='complete' ORDER BY match_id").all(); }
  finally { db.close(); }
  const metadata = new Map();
  const result = {
    generatedAt: new Date().toISOString(), matches: 0, labeledMatches: 0, participants: 0,
    sentinelPurchases: 0, unidentifiableUndos: 0, patches: {},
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
    if (!metadata.has(first.patch)) {
      const version = patchVersions.get(first.patch);
      if (!version) throw new Error(`No Data Dragon version for patch ${first.patch}.`);
      const data = await officialJson(`https://ddragon.leagueoflegends.com/cdn/${version}/data/en_US/item.json`);
      if (!data.data) throw new Error(`Missing Data Dragon item metadata for ${first.patch}.`);
      metadata.set(first.patch, data.data);
    }
    const items = metadata.get(first.patch);
    const labeled = first.participants.filter((player) => Array.isArray(player.finalItems));
    if (labeled.length && (labeled.length !== 10 || labeled.some((player) => player.finalItems.length !== 7 ||
      player.finalItems.some((id) => !Number.isSafeInteger(id) || id < 0)))) {
      throw new Error(`Invalid final inventories for ${match_id}.`);
    }
    const patch = result.patches[first.patch] ||= {
      matches: 0, labeledMatches: 0,
      purchases: { epicBeforeFirst: 0, epicAfterFirstIgnored: 0, bootsTier1: 0, bootsTier2: 0,
        legendaryCandidate: 0, unknown: 0 },
      purchaseItems: {}, timing: {}, playersWithOutOfOrderDecisions: 0,
      finalItems: {}, unaccountedFinalItems: {}, otherFinalItems: {},
    };
    result.matches++; patch.matches++;
    if (labeled.length) { result.labeledMatches++; patch.labeledMatches++; }
    const observed = observedPurchases(rows);
    result.sentinelPurchases += observed.sentinelPurchases;
    result.unidentifiableUndos += observed.unknownUndos;
    for (const player of first.participants) {
      result.participants++;
      const audit = auditPlayer(observed.choices.get(player.participantId), player.finalItems, items);
      for (const [key, count] of Object.entries(audit.counts)) patch.purchases[key] += count;
      let previousTimestamp = -1;
      let outOfOrder = false;
      for (const decision of audit.decisions) {
        if (!Number.isSafeInteger(decision.timestamp) || decision.timestamp < 0) {
          throw new Error(`Invalid purchase timestamp for ${match_id}.`);
        }
        if (decision.timestamp < previousTimestamp) outOfOrder = true;
        previousTimestamp = decision.timestamp;
        const entry = patch.purchaseItems[decision.itemId] ||= {
          name: items[String(decision.itemId)]?.name ?? null, category: decision.category, count: 0,
        };
        entry.count++;
        const timing = patch.timing[decision.category] ||= { withPreviousFrame: 0, withoutPreviousFrame: 0 };
        if (decision.hasPreviousFrame) timing.withPreviousFrame++;
        else timing.withoutPreviousFrame++;
      }
      if (outOfOrder) patch.playersWithOutOfOrderDecisions++;
      for (const check of audit.finalChecks) {
        const category = patch.finalItems[check.category] ||= { finalItems: 0, purchaseObserved: 0 };
        category.finalItems++;
        if (check.purchaseObserved) category.purchaseObserved++;
        else {
          const entry = patch.unaccountedFinalItems[check.finalId] ||= {
            name: items[String(check.finalId)].name, category: check.category, count: 0,
          };
          entry.count++;
        }
      }
      if (player.finalItems) {
        for (const id of player.finalItems.filter((itemId) => itemId > 0 && !finalPurchaseCategory(itemId, items))) {
          const entry = patch.otherFinalItems[id] ||= { name: items[String(id)]?.name ?? null, count: 0 };
          entry.count++;
        }
      }
    }
  }
  console.log(JSON.stringify({ ...result, limitations: [
    "Legendary and epic categories are unvalidated Data Dragon recipe and price proxies, not official tier labels.",
    "The first-legendary boundary uses non-undone proxy purchases retrospectively; it is not a validated real-time decision state.",
    "Final-item checks apply only to labeled players still holding an identified item at game end; they do not measure purchase precision, timing, intermediate inventories, or items sold.",
    "Previous-frame counts indicate only whether a prior frame exists, not whether its state equals the state at purchase.",
    "Final labels are never used as purchase-time features. Some transforms and grants cannot be attributed from these events.",
    "Known undo IDs are matched to earlier purchases; unidentifiable undo events cannot be attributed.",
  ] }, null, 2));
}

if (process.argv[1] && import.meta.url === pathToFileURL(resolve(process.argv[1])).href) {
  main().catch((error) => { console.error(`Item audit failed: ${error.message}`); process.exitCode = 1; });
}
