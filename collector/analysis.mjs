import { DatabaseSync } from "node:sqlite";
import { readFileSync } from "node:fs";
import { join, resolve } from "node:path";
import { pathToFileURL } from "node:url";
import { gunzipSync } from "node:zlib";
import { replayLegendaryBuilds } from "./legendary-builds.mjs";
import { catalogForPatch, loadLegendaryCatalog } from "./legendary-catalog.mjs";

const roles = new Set(["TOP", "JUNGLE", "MIDDLE", "BOTTOM", "UTILITY"]);

export function observedPurchases(rows) {
  const candidates = new Map(rows[0].participants.map((player) => [player.participantId, []]));
  let sentinelPurchases = 0;
  let unknownUndos = 0;
  for (let frameIndex = 0; frameIndex < rows.length; frameIndex++) {
    const row = rows[frameIndex];
    for (const event of row.events) {
      if (event.type === "ITEM_PURCHASED") {
        const player = candidates.get(event.participantId);
        if (!player) { sentinelPurchases++; continue; }
        player.push({ itemId: event.itemId, timestamp: event.timestamp, frameIndex, undone: false,
          hasPreviousFrame: frameIndex > 0 && rows[frameIndex - 1].timestamp < event.timestamp });
      } else if (event.type === "ITEM_UNDO") {
        const player = candidates.get(event.participantId);
        if (!player) continue;
        if (!event.beforeId && !event.afterId) unknownUndos++;
        if (event.beforeId) {
          const previous = player.findLast((purchase) => purchase.itemId === event.beforeId && !purchase.undone);
          if (previous) previous.undone = true;
        }
      }
    }
  }
  return {
    choices: new Map([...candidates].map(([id, purchases]) => [id, purchases.filter((purchase) => !purchase.undone)])),
    sentinelPurchases, unknownUndos,
  };
}

export function isCompletedPurchaseCandidate(item) {
  return Boolean(item?.maps?.["11"] && item.gold?.purchasable && item.gold.total >= 2000 &&
    item.gold.base !== 0 && item.from?.length && !item.consumed && !item.hideFromAll &&
    !(item.tags || []).includes("Boots") && !(item.tags || []).includes("Consumable"));
}

export function completedPurchases(rows, canonicalize, options) {
  const replay = replayLegendaryBuilds(rows, canonicalize, options);
  return {
    choices: new Map([...replay.players].map(([id, player]) => [id, player.purchases])),
    unresolvedParticipants: new Set([...replay.players].filter(([, player]) =>
      player.unresolvedUndos || player.unknownItemIds.length).map(([id]) => id)),
    sentinelPurchases: replay.sentinelPurchases,
  };
}

export function firstCompletedPurchases(rows, canonicalize, options) {
  const result = completedPurchases(rows, canonicalize, options);
  return { ...result, choices: new Map([...result.choices].map(([id, purchases]) => [id, purchases[0]])) };
}

function wilson(wins, games) {
  const z = 1.96;
  const p = wins / games;
  const divisor = 1 + z * z / games;
  const center = (p + z * z / (2 * games)) / divisor;
  const margin = z * Math.sqrt(p * (1 - p) / games + z * z / (4 * games * games)) / divisor;
  return [center - margin, center + margin];
}

export function evaluateItem(current, previous, decisionCount) {
  const pickRate = decisionCount ? (current.games + previous.games) / decisionCount : 0;
  const weightedGames = current.games + 0.5 * previous.games;
  const weightedWins = current.wins + 0.5 * previous.wins;
  return {
    currentGames: current.games, currentWins: current.wins,
    previousGames: previous.games, previousWins: previous.wins, pickRate,
    eligible: current.games >= 100 && current.games + previous.games >= 300 && pickRate >= 0.01,
    currentWinRate: current.games ? current.wins / current.games : null,
    currentWilson95: current.games ? wilson(current.wins, current.games) : null,
    smoothedWeightedWinRate: weightedGames ? (weightedWins + 6) / (weightedGames + 12) : null,
  };
}

export async function officialJson(url) {
  const response = await fetch(url, { signal: AbortSignal.timeout(30000) });
  if (!response.ok) throw new Error(`Data Dragon request failed: HTTP ${response.status}`);
  return response.json();
}

async function main() {
  const versions = await officialJson("https://ddragon.leagueoflegends.com/api/versions.json");
  if (!Array.isArray(versions) || !/^\d+\.\d+\.\d+$/.test(versions[0])) throw new Error("Invalid Data Dragon versions.");
  const patchVersions = new Map();
  for (const version of versions) {
    if (typeof version !== "string" || !/^\d+\.\d+\.\d+$/.test(version)) continue;
    const patch = version.split(".").slice(0, 2).join(".");
    if (!patchVersions.has(patch)) patchVersions.set(patch, version);
  }
  const [current, previous] = [...patchVersions.keys()];
  if (!previous) throw new Error("Two distinct Data Dragon patches are required.");
  const catalog = loadLegendaryCatalog();
  for (const patch of [current, previous]) catalogForPatch(catalog, patch);
  const directory = resolve(process.env.DRAFTSYNC_COLLECTOR_DIR || "collector-data");
  const db = new DatabaseSync(join(directory, "collector.sqlite"), { readOnly: true });
  let matches;
  let statuses;
  try {
    db.exec("BEGIN");
    matches = db.prepare("SELECT match_id,platform,seed_tier FROM matches WHERE status='complete' ORDER BY match_id").all();
    statuses = db.prepare("SELECT status,COUNT(*) AS count FROM matches GROUP BY status ORDER BY status").all();
    db.exec("COMMIT");
  } finally { db.close(); }
  const metadata = new Map();
  const summary = { matches: matches.length, frames: 0, participants: 0, unknownRoles: 0,
    shortGamesUnder15Minutes: 0, sentinelPurchases: 0, firstCompletedPurchases: 0,
    firstPurchasesWithoutPreviousFrame: 0, missingFirstCompletedPurchase: 0, unresolvedItemHistories: 0,
    skippedOutsideCurrentPatches: 0, byPatch: {}, byRegion: {}, bySeedTier: {} };
  const cohorts = new Map();
  for (const match of matches) {
    if (!/^[A-Z0-9]+_[0-9]+$/.test(match.match_id)) throw new Error("Invalid match ID in index.");
    const text = gunzipSync(readFileSync(join(directory, "snapshots", `${match.match_id}.ndjson.gz`))).toString("utf8").trim();
    const rows = text.split("\n").map((line) => JSON.parse(line));
    const first = rows[0];
    if (!first || first.matchId !== match.match_id || first.schemaVersion !== 1 ||
        !Array.isArray(first.participants) || first.participants.length !== 10 ||
        rows.some((row) => row.matchId !== match.match_id || row.patch !== first.patch)) {
      throw new Error(`Invalid snapshot output for ${match.match_id}.`);
    }
    if (![current, previous].includes(first.patch)) { summary.skippedOutsideCurrentPatches++; continue; }
    if (!metadata.has(first.patch)) {
      const version = patchVersions.get(first.patch);
      if (!version) throw new Error(`No Data Dragon version for patch ${first.patch}.`);
      const champions = await officialJson(`https://ddragon.leagueoflegends.com/cdn/${version}/data/en_US/champion.json`);
      if (!champions.data) throw new Error(`Missing Data Dragon metadata for ${first.patch}.`);
      const patchCatalog = catalogForPatch(catalog, first.patch);
      metadata.set(first.patch, { catalog: patchCatalog, items: Object.fromEntries(
        patchCatalog.legendary.map((item) => [item.id, item])), champions: Object.fromEntries(
        Object.values(champions.data).map((champion) => [Number(champion.key), champion.name]),
      ) });
    }
    const patchData = metadata.get(first.patch);
    const { choices, sentinelPurchases, unresolvedParticipants } =
      firstCompletedPurchases(rows, patchData.catalog.canonicalize, patchData.catalog);
    summary.frames += rows.length;
    summary.participants += first.participants.length;
    summary.sentinelPurchases += sentinelPurchases;
    if (rows.at(-1).timestamp < 900000) summary.shortGamesUnder15Minutes++;
    for (const [group, key] of [[summary.byPatch, first.patch], [summary.byRegion, match.platform], [summary.bySeedTier, match.seed_tier]]) {
      group[key] = (group[key] || 0) + 1;
    }
    for (const player of first.participants) {
      if (!roles.has(player.role)) { summary.unknownRoles++; continue; }
      const key = `${player.championId}:${player.role}`;
      if (!cohorts.has(key)) cohorts.set(key, { championId: player.championId, champion: patchData.champions[player.championId] || `ID ${player.championId}`, role: player.role, patches: {} });
      const cohort = cohorts.get(key);
      const stats = cohort.patches[first.patch] ||= { games: 0, wins: 0, decisions: 0, items: {} };
      stats.games++;
      stats.wins += Number(player.win);
      if (unresolvedParticipants.has(player.participantId)) { summary.unresolvedItemHistories++; continue; }
      const choice = choices.get(player.participantId);
      if (!choice) { summary.missingFirstCompletedPurchase++; continue; }
      summary.firstCompletedPurchases++;
      if (!choice.hasPreviousFrame) summary.firstPurchasesWithoutPreviousFrame++;
      stats.decisions++;
      const item = stats.items[choice.itemId] ||= { itemId: choice.itemId, name: patchData.items[String(choice.itemId)].name, games: 0, wins: 0 };
      item.games++;
      item.wins += Number(player.win);
    }
  }
  let eligibleItems = 0;
  let cohortsWithAlternative = 0;
  const assessed = [...cohorts.values()].map((cohort) => {
    const c = cohort.patches[current] || { games: 0, wins: 0, decisions: 0, items: {} };
    const p = cohort.patches[previous] || { games: 0, wins: 0, decisions: 0, items: {} };
    const decisions = c.decisions + p.decisions;
    const itemIds = new Set([...Object.keys(c.items), ...Object.keys(p.items)]);
    const items = [...itemIds].map((id) => {
      const ci = c.items[id] || { games: 0, wins: 0 };
      const pi = p.items[id] || { games: 0, wins: 0 };
      const evidence = evaluateItem(ci, pi, decisions);
      if (evidence.eligible) eligibleItems++;
      return { itemId: Number(id), name: c.items[id]?.name || p.items[id]?.name,
        ...evidence };
    }).sort((a, b) => b.currentGames - a.currentGames || b.previousGames - a.previousGames);
    const eligible = items.filter((item) => item.eligible);
    if (eligible.length >= 2) cohortsWithAlternative++;
    return { champion: cohort.champion, championId: cohort.championId, role: cohort.role,
      currentGames: c.games, previousGames: p.games, currentDecisions: c.decisions,
      previousDecisions: p.decisions, currentWins: c.wins, previousWins: p.wins, items };
  }).sort((a, b) => b.currentGames - a.currentGames || b.previousGames - a.previousGames);
  const output = {
    generatedAt: new Date().toISOString(), patches: { current, previous }, statuses, summary,
    evidence: { cohorts: assessed.length, eligibleItems, cohortsWithAtLeastTwoEligibleItems: cohortsWithAlternative,
      threshold: "At least 300 first-item observations in the two patches, 100 current-patch observations, and 1% of comparable first-item decisions.",
      cohortsByChampionAndRole: assessed },
    limitations: [
      "First item uses a patch-specific client-tier catalog; the interpretation and completeness of that catalog and undo reconstruction are not independently validated.",
      "Only players who purchased a qualifying item are in the decision denominator. First item and raw win rates are confounded by game state and survival time; they are not causal or model-adjusted.",
      "Wilson intervals are descriptive, do not correct for selecting items or shared match dependence, and are not a significance test. Smoothed rates use a 50% prior with strength 12 and half-weight previous-patch observations; patch changes remain unverified.",
      "Seed tier is current rank at discovery, not every participant's rank. The sample is not random.",
      "No previous-patch gameplay-change verification or model training has been performed.",
    ],
  };
  console.log(JSON.stringify(output, null, 2));
}

if (process.argv[1] && import.meta.url === pathToFileURL(resolve(process.argv[1])).href) {
  main().catch((error) => { console.error(`Analysis failed: ${error.message}`); process.exitCode = 1; });
}
