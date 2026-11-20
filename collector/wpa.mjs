import { createHash } from "node:crypto";
import { readFileSync } from "node:fs";
import { join, resolve } from "node:path";
import { pathToFileURL } from "node:url";
import { DatabaseSync } from "node:sqlite";
import { gunzipSync } from "node:zlib";
import { officialJson } from "./analysis.mjs";
import { catalogForPatch, loadLegendaryCatalog } from "./legendary-catalog.mjs";
import { replayLegendaryBuilds, validateActiveLegendaryInventory, validateSoldItemTimeline } from "./legendary-builds.mjs";

const roles = new Set(["TOP", "JUNGLE", "MIDDLE", "BOTTOM", "UTILITY"]);
const sigmoid = (x) => 1 / (1 + Math.exp(-Math.max(-30, Math.min(30, x))));
const probability = (weights, features) => sigmoid(weights.reduce((sum, weight, i) => sum + weight * features[i], 0));

export function splitMatch(id) {
  const bucket = createHash("sha256").update(`draftsync-wpa-v1:${id}`).digest().readUInt32BE(0) % 100;
  return bucket < 70 ? "train" : bucket < 85 ? "calibration" : "test";
}

const objectiveTypes = {
  TOWER_BUILDING: 0, INHIBITOR_BUILDING: 1, DRAGON: 2, BARON_NASHOR: 3, HORDE: 4,
};
const objectiveScales = [5, 2, 4, 2, 6, 6];
const featureNames = ["intercept", "team gold", "levels", "experience", "lane CS", "jungle CS",
  "gold-time interaction", "tower kills", "inhibitor kills", "dragon kills", "baron kills",
  "voidgrub kills", "unattributed objective kills"];

export function objectiveFeaturesByFrame(rows, participants) {
  const teams = new Map(participants.map((player) => [player.participantId, player.teamId]));
  const counts = Array(6).fill(0);
  let previousTimestamp = -1;
  return rows.map((row) => {
    if (!Number.isSafeInteger(row.timestamp) || row.timestamp <= previousTimestamp || !Array.isArray(row.events)) {
      throw new Error("Timeline frames or objective events are missing or unordered.");
    }
    for (const event of row.events) {
      const type = event.type === "BUILDING_KILL" ? event.buildingType :
        event.type === "ELITE_MONSTER_KILL" ? event.monsterType : null;
      if (!Object.hasOwn(objectiveTypes, type)) continue;
      if (!Number.isSafeInteger(event.timestamp) || event.timestamp < 0 ||
          event.timestamp > row.timestamp || event.timestamp < previousTimestamp) {
        throw new Error("Objective event is outside its timeline frame.");
      }
      const index = objectiveTypes[type];
      if (event.type === "BUILDING_KILL") {
        if (![100, 200].includes(event.teamId)) throw new Error("Building kill is missing its defending team.");
        counts[index] += event.teamId === 200 ? 1 : -1;
      } else {
        const killerTeam = event.killerId ? teams.get(event.killerId) : undefined;
        const eventTeam = [100, 200].includes(event.killerTeamId) ? event.killerTeamId : undefined;
        if (event.killerId && !killerTeam) throw new Error("Objective kill has an unknown participant.");
        if (killerTeam && eventTeam && killerTeam !== eventTeam) throw new Error("Objective killer teams disagree.");
        const team = eventTeam || killerTeam;
        if (team) counts[index] += team === 100 ? 1 : -1;
        else counts[5]++;
      }
    }
    previousTimestamp = row.timestamp;
    return counts.map((count, i) => count / objectiveScales[i]);
  });
}

export function frameFeatures(frame, participants, objectives) {
  if (!Array.isArray(objectives) || objectives.length !== objectiveScales.length ||
      objectives.some((value) => !Number.isFinite(value))) throw new Error("Missing objective features.");
  if (!Array.isArray(frame.players) || frame.players.length !== participants.length ||
      participants.some((player) => ![100, 200].includes(player.teamId))) {
    throw new Error("Frame is missing a complete team state.");
  }
  const state = new Map(frame.players.map((player) => [player.participantId, player]));
  if (state.size !== participants.length || participants.some((player) => !state.has(player.participantId))) {
    throw new Error("Frame has missing or duplicate participant states.");
  }
  const difference = (field) => participants.reduce((sum, player) => {
    const value = state.get(player.participantId)?.[field];
    if (!Number.isFinite(value)) throw new Error(`Missing frame field: ${field}.`);
    return sum + (player.teamId === 100 ? value : -value);
  }, 0);
  const gold = difference("totalGold") / 10000;
  return [1, gold, difference("level") / 20, difference("xp") / 50000,
    difference("minionsKilled") / 300, difference("jungleMinionsKilled") / 200,
    gold * Math.min(frame.timestamp / 1800000, 2), ...objectives];
}

export function fitLogistic(examples, initial, iterations = 1000, rate = 0.3) {
  if (!examples.length) throw new Error("Cannot train a model without examples.");
  const weights = [...initial];
  for (let iteration = 0; iteration < iterations; iteration++) {
    const gradient = weights.map(() => 0);
    for (const { x, y } of examples) {
      const error = probability(weights, x) - y;
      for (let i = 0; i < weights.length; i++) gradient[i] += error * x[i];
    }
    for (let i = 0; i < weights.length; i++) {
      weights[i] -= rate * (gradient[i] / examples.length + (i ? 0.0005 * weights[i] : 0));
    }
  }
  return weights;
}

function metrics(examples, predict) {
  let brier = 0, logLoss = 0;
  const bins = Array.from({ length: 10 }, () => ({ n: 0, predicted: 0, wins: 0 }));
  for (const example of examples) {
    const p = Math.max(1e-12, Math.min(1 - 1e-12, predict(example.x)));
    brier += (p - example.y) ** 2;
    logLoss -= example.y * Math.log(p) + (1 - example.y) * Math.log(1 - p);
    const bin = bins[Math.min(9, Math.floor(p * 10))];
    bin.n++; bin.predicted += p; bin.wins += example.y;
  }
  const n = examples.length;
  return {
    count: n, brier: n ? brier / n : null, logLoss: n ? logLoss / n : null,
    expectedCalibrationError: n ? bins.reduce((sum, bin) => sum + Math.abs(bin.predicted - bin.wins), 0) / n : null,
    bins: bins.map((bin) => ({ count: bin.n, meanPredicted: bin.n ? bin.predicted / bin.n : null,
      observedRate: bin.n ? bin.wins / bin.n : null })),
  };
}

export function passesQualityGate(result) {
  return result.count >= 200 && result.brier < 0.25 &&
    result.expectedCalibrationError <= 0.05 &&
    result.bins.every((bin) => bin.count < 30 || Math.abs(bin.meanPredicted - bin.observedRate) <= 0.10);
}

export function scoreWpa(current, previous, decisionCount, modelUsable) {
  const pickRate = decisionCount ? (current.n + previous.n) / decisionCount : 0;
  const eligible = current.n >= 100 && current.n + previous.n >= 300 && pickRate >= 0.01;
  const weightedN = current.n + 0.5 * previous.n;
  const wpa = modelUsable && eligible ?
    ((current.wins - current.baseline) + 0.5 * (previous.wins - previous.baseline)) / (weightedN + 12) : null;
  return { pickRate, eligible, wpa };
}

export function wpaStatus(modelUsable, itemDefinitionValidated, eligible) {
  if (!modelUsable) return "gated_calibration_pending";
  if (!itemDefinitionValidated) return "gated_item_definition_pending";
  if (!eligible) return "gated_insufficient_observations";
  return "available";
}

export function participantItemFailures(player, participant, canonicalize) {
  return {
    inventory: validateActiveLegendaryInventory(player, participant.finalItems, canonicalize),
    timeline: validateSoldItemTimeline(player),
  };
}

export function aggregatePurchases(purchases, currentPatch, predict) {
  const cohorts = new Map();
  for (const purchase of purchases) {
    if (typeof purchase.observationKey !== "string" || !purchase.observationKey) {
      throw new Error("A match-participant observation key is required.");
    }
    const position = purchase.position >= 4 ? "4+" : purchase.position;
    const key = `${purchase.championId}:${purchase.role}:${position}`;
    if (!cohorts.has(key)) cohorts.set(key, { champion: purchase.champion, championId: purchase.championId,
      role: purchase.role, position, decisions: { current: 0, previous: 0 },
      heldOutDecisions: { current: 0, previous: 0 },
      players: { current: new Set(), previous: new Set() },
      heldOutPlayers: { current: new Set(), previous: new Set() }, items: {} });
    const cohort = cohorts.get(key);
    const patch = purchase.patch === currentPatch ? "current" : "previous";
    if (!cohort.players[patch].has(purchase.observationKey)) {
      cohort.players[patch].add(purchase.observationKey);
      cohort.decisions[patch]++;
    }
    const item = cohort.items[purchase.itemId] ||= { name: purchase.item,
      counts: { current: 0, previous: 0 },
      current: { n: 0, wins: 0, baseline: 0 }, previous: { n: 0, wins: 0, baseline: 0 },
      players: { current: new Set(), previous: new Set() },
      heldOutPlayers: { current: new Set(), previous: new Set() } };
    if (!item.players[patch].has(purchase.observationKey)) {
      item.players[patch].add(purchase.observationKey);
      item.counts[patch]++;
    }
    if (!purchase.heldOut || !purchase.x || item.heldOutPlayers[patch].has(purchase.observationKey)) continue;
    if (!cohort.heldOutPlayers[patch].has(purchase.observationKey)) {
      cohort.heldOutPlayers[patch].add(purchase.observationKey);
      cohort.heldOutDecisions[patch]++;
    }
    item.heldOutPlayers[patch].add(purchase.observationKey);
    const stats = item[patch];
    stats.n++; stats.wins += purchase.win;
    const blueProbability = predict(purchase.x);
    stats.baseline += purchase.teamId === 100 ? blueProbability : 1 - blueProbability;
  }
  return cohorts;
}

export function formatCohorts(cohorts, usable, itemDefinitionValidated) {
  let eligibleItems = 0;
  let eligibleCohorts = 0;
  let publishableItems = 0;
  const results = [...cohorts.values()].map((cohort) => {
    const denominator = cohort.decisions.current + cohort.decisions.previous;
    const heldOutDenominator = cohort.heldOutDecisions.current + cohort.heldOutDecisions.previous;
    let hasEligibleItem = false;
    const items = Object.entries(cohort.items).map(([id, item]) => {
      const { current: c, previous: p } = item;
      const score = scoreWpa(c, p, heldOutDenominator, usable && itemDefinitionValidated);
      if (score.eligible) { eligibleItems++; hasEligibleItem = true; }
      if (score.wpa !== null) publishableItems++;
      return { itemId: Number(id), name: item.name,
        currentObservations: item.counts.current, previousObservations: item.counts.previous,
        heldOutCurrentObservations: c.n, heldOutPreviousObservations: p.n,
        pickRate: (item.counts.current + item.counts.previous) / denominator,
        heldOutPickRate: score.pickRate, eligible: score.eligible, wpa: score.wpa,
        wpaStatus: wpaStatus(usable, itemDefinitionValidated, score.eligible) };
    }).sort((a, b) => b.currentObservations - a.currentObservations);
    if (hasEligibleItem) eligibleCohorts++;
    return { champion: cohort.champion, championId: cohort.championId, role: cohort.role,
      position: cohort.position, decisions: cohort.decisions, heldOutDecisions: cohort.heldOutDecisions, items };
  });
  return { eligibleItems, eligibleCohorts, publishableItems, cohorts: results };
}

async function main() {
  const args = process.argv.slice(2);
  if (args.length) throw new Error("This report takes no arguments; model and participant filters are separate.");
  const versions = await officialJson("https://ddragon.leagueoflegends.com/api/versions.json");
  if (!Array.isArray(versions) || !/^\d+\.\d+\.\d+$/.test(versions[0])) throw new Error("Invalid Data Dragon versions.");
  const patchVersions = new Map();
  for (const version of versions) {
    if (typeof version !== "string" || !/^\d+\.\d+\.\d+$/.test(version)) continue;
    const patch = version.split(".").slice(0, 2).join(".");
    if (!patchVersions.has(patch)) patchVersions.set(patch, version);
  }
  const [current, previous] = [...patchVersions.keys()];
  if (!previous) throw new Error("Two distinct patches are required.");
  const catalog = loadLegendaryCatalog();
  for (const patch of [current, previous]) catalogForPatch(catalog, patch);
  const directory = resolve(process.env.DRAFTSYNC_COLLECTOR_DIR || "collector-data");
  const db = new DatabaseSync(join(directory, "collector.sqlite"), { readOnly: true });
  let matches;
  try { matches = db.prepare("SELECT match_id FROM matches WHERE status='complete' ORDER BY match_id").all(); }
  finally { db.close(); }
  const datasets = { train: [], calibration: [], test: [] };
  const purchases = [];
  const purchaseChecks = [];
  const itemMetadata = new Map();
  const coverage = { matches: 0, earlyFrameOnlyMatches: 0, unattributedObjectiveMatches: 0,
    unattributedObjectiveKills: 0, participants: 0, inventoryReconciledParticipants: 0,
    invariantPassingParticipants: 0, identityVerifiedPassingParticipants: 0,
    identityUnverifiedPassingParticipants: 0, failedActiveReconciliation: 0, failedSoldTimeline: 0,
    unknownRoles: 0, qualifyingPurchases: 0, heldOutQualifyingPurchases: 0 };
  for (const { match_id } of matches) {
    if (!/^[A-Z0-9]+_[0-9]+$/.test(match_id)) throw new Error("Invalid match ID.");
    const rows = gunzipSync(readFileSync(join(directory, "snapshots", `${match_id}.ndjson.gz`)))
      .toString("utf8").trim().split("\n").map((line) => JSON.parse(line));
    const first = rows[0];
    if (first?.matchId !== match_id || first.schemaVersion !== 1 || first.participants?.length !== 10 ||
        new Set(first.participants.map((player) => player.participantId)).size !== 10 ||
        [100, 200].some((team) => first.participants.filter((player) => player.teamId === team).length !== 5) ||
        rows.some((row) => row.matchId !== match_id || row.patch !== first.patch ||
          row.pairingVerified !== first.pairingVerified) ||
        (first.pairingVerified !== undefined && first.pairingVerified !== true)) {
      throw new Error(`Invalid snapshot output for ${match_id}.`);
    }
    if (![current, previous].includes(first.patch)) continue;
    if (!itemMetadata.has(first.patch)) {
      const version = patchVersions.get(first.patch);
      if (!version) throw new Error(`No Data Dragon version for patch ${first.patch}.`);
      const champions = await officialJson(`https://ddragon.leagueoflegends.com/cdn/${version}/data/en_US/champion.json`);
      if (!champions.data) throw new Error(`Missing Data Dragon metadata for ${first.patch}.`);
      const patchCatalog = catalogForPatch(catalog, first.patch);
      itemMetadata.set(first.patch, { catalog: patchCatalog, items: Object.fromEntries(
        patchCatalog.legendary.map((item) => [item.id, item])), champions: Object.fromEntries(
        Object.values(champions.data).map((champion) => [Number(champion.key), champion.name]),
      ) });
    }
    const metadata = itemMetadata.get(first.patch);
    const objectives = objectiveFeaturesByFrame(rows, first.participants);
    const unknownObjectives = Math.round(objectives.at(-1)[5] * objectiveScales[5]);
    if (unknownObjectives) coverage.unattributedObjectiveMatches++;
    coverage.unattributedObjectiveKills += unknownObjectives;
    const partition = splitMatch(match_id);
    let availableFrames = rows.map((row, index) => ({ row, index })).filter(({ row }) => row.timestamp >= 60000);
    if (!availableFrames.length) {
      coverage.earlyFrameOnlyMatches++;
      availableFrames = rows.map((row, index) => ({ row, index }));
    }
    const hash = createHash("sha256").update(`draftsync-frame-v1:${match_id}`).digest().readUInt32BE(0);
    const chosen = availableFrames[hash % availableFrames.length];
    const blue = first.participants.find((player) => player.teamId === 100);
    if (!blue || typeof blue.win !== "boolean") throw new Error(`Missing blue-team outcome for ${match_id}.`);
    datasets[partition].push({ x: frameFeatures(chosen.row, first.participants, objectives[chosen.index]), y: Number(blue.win) });
    coverage.matches++;
    const matchPurchases = [];
    const replay = replayLegendaryBuilds(rows, metadata.catalog.canonicalize, metadata.catalog);
    for (const player of first.participants) {
      coverage.participants++;
      const history = replay.players.get(player.participantId);
      const failures = participantItemFailures(history, player, metadata.catalog.canonicalize);
      if (failures.inventory.length) coverage.failedActiveReconciliation++;
      else coverage.inventoryReconciledParticipants++;
      if (failures.timeline.length) coverage.failedSoldTimeline++;
      if (failures.inventory.length || failures.timeline.length) continue;
      coverage.invariantPassingParticipants++;
      if (first.pairingVerified) coverage.identityVerifiedPassingParticipants++;
      else coverage.identityUnverifiedPassingParticipants++;
      if (!roles.has(player.role)) { coverage.unknownRoles++; continue; }
      const choices = history.purchases;
      for (let i = 0; i < choices.length; i++) {
        const choice = choices[i];
        const purchase = { championId: player.championId, champion: metadata.champions[player.championId] || `ID ${player.championId}`,
          role: player.role, patch: first.patch, position: i + 1, itemId: choice.itemId,
          observationKey: `${match_id}:${player.participantId}`,
          item: metadata.items[String(choice.itemId)].name, win: Number(player.win),
          teamId: player.teamId, heldOut: partition === "test",
          x: choice.hasPreviousFrame ? frameFeatures(rows[choice.frameIndex - 1], first.participants,
            objectives[choice.frameIndex - 1]) : null };
        purchases.push(purchase);
        coverage.qualifyingPurchases++;
        if (purchase.heldOut && purchase.x) {
          matchPurchases.push(purchase);
          coverage.heldOutQualifyingPurchases++;
        }
      }
    }
    if (matchPurchases.length) {
      const selected = matchPurchases[hash % matchPurchases.length];
      purchaseChecks.push({ x: selected.x, y: selected.teamId === 100 ? selected.win : 1 - selected.win });
    }
  }
  const minimumPartitionSize = 50;
  if (Object.values(datasets).some((set) => set.length < minimumPartitionSize)) {
    throw new Error(`At least ${minimumPartitionSize} matches per partition are required for this report.`);
  }
  const weights = fitLogistic(datasets.train, Array(featureNames.length).fill(0));
  const calibrationExamples = datasets.calibration.map(({ x, y }) => ({
    x: [1, weights.reduce((sum, weight, i) => sum + weight * x[i], 0)], y,
  }));
  const calibration = fitLogistic(calibrationExamples, [0, 1], 1000, 0.1);
  const predict = (x) => sigmoid(calibration[0] + calibration[1] * weights.reduce((sum, weight, i) => sum + weight * x[i], 0));
  const testMetrics = metrics(datasets.test, predict);
  const baseline = metrics(datasets.test, () => 0.5);
  const purchaseMetrics = metrics(purchaseChecks, predict);
  const usable = datasets.train.length >= 50 && datasets.calibration.length >= 50 &&
    passesQualityGate(testMetrics) && passesQualityGate(purchaseMetrics);
  const itemDefinitionValidated = false;
  const cohorts = aggregatePurchases(purchases, current, predict);
  const itemResults = formatCohorts(cohorts, usable, itemDefinitionValidated);
  console.log(JSON.stringify({ generatedAt: new Date().toISOString(), patches: { current, previous },
    modelFilter: "all current and previous patch matches with complete team timeline frames",
    itemFilter: "individual participant passes active inventory reconciliation and sold-timeline checks",
    method: "Held-out observed outcome minus calibrated prior-frame win probability, with previous patch half-weighted and shrinkage toward zero (12 observations).",
    model: { type: "logistic regression with calibration; no LLM", features: featureNames,
      weights, calibration,
      matchSplits: Object.fromEntries(Object.entries(datasets).map(([name, set]) => [name, set.length])),
      test: testMetrics, purchaseStateTest: purchaseMetrics, constantBaseline: baseline, usable,
      qualityGate: "Both held-out random-frame and one-purchase-per-match tests need at least 200 matches, Brier below 0.25, 10-bin expected calibration error at most 0.05, and no bin of 30+ matches with a calibration gap above 0.10. These are exploratory safeguards, not proof of subgroup calibration." },
    coverage, itemDefinitionValidated, ...itemResults,
    limitations: ["Experimental proxy, not a causal item effect; missing player skill, champion matchups and exact state at purchase.",
      "Predictions use the prior minute frame, not same-frame events. One deterministic frame per game is used for model training and calibration.",
      "Objective differentials count only attributable kills; unattributed monster kills are represented by a separate uncertainty feature, not assigned to a team.",
      "Item cohorts and purchase-state calibration select participants using post-game labels, which can introduce selection bias and cannot be reproduced as an online pre-purchase filter.",
      "Older snapshots with final-item labels lack a recorded PUUID-pairing verification marker; coverage reports their provenance separately.",
      "Positions 1-3 and 4+ use the patch-specific client-tier catalog; item classification and purchase order remain unvalidated.",
      "For 4+, pick rate is the fraction of players reaching a fourth candidate who purchased each item at least once; one player can contribute to multiple items, and repeated purchases of the same item count once.",
      "Pick rates use verified participants from all partitions; WPA and its thresholds use only held-out verified purchases with a prior frame. Previous-patch changes are unverified.",
      "Threshold and global calibration gates are necessary but not sufficient for reliability within every champion, item, game state, or patch."] }, null, 2));
}

if (process.argv[1] && import.meta.url === pathToFileURL(resolve(process.argv[1])).href) {
  main().catch((error) => { console.error(`WPA analysis failed: ${error.message}`); process.exitCode = 1; });
}
