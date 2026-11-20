import { test } from "node:test";
import assert from "node:assert/strict";
import { aggregatePurchases, fitLogistic, formatCohorts, frameFeatures, objectiveFeaturesByFrame,
  participantItemFailures, passesQualityGate, scoreWpa, splitMatch, wpaStatus } from "../wpa.mjs";
import { completedPurchases } from "../analysis.mjs";
import { legendaryCanonicalizer, replayLegendaryBuilds } from "../legendary-builds.mjs";
import { extractSnapshots } from "../snapshots.mjs";

test("model learns a predictive signal without seeing match outcomes in its features", () => {
  const participants = [{ participantId: 1, teamId: 100, win: true, finalItems: [3078] }, { participantId: 2, teamId: 200, win: false }];
  const make = (blueGold) => ({ timestamp: 120000, players: [
    { participantId: 1, totalGold: blueGold, level: 2, xp: 100, minionsKilled: 5, jungleMinionsKilled: 0 },
    { participantId: 2, totalGold: 1000, level: 2, xp: 100, minionsKilled: 5, jungleMinionsKilled: 0 },
  ] });
  const objectives = Array(6).fill(0);
  const positive = frameFeatures(make(6000), participants, objectives);
  const negative = frameFeatures(make(0), participants, objectives);
  participants[0].win = false;
  participants[0].finalItems = [9999];
  assert.deepEqual(frameFeatures(make(6000), participants, objectives), positive);
  const examples = Array.from({ length: 20 }, () => [{ x: positive, y: 1 }, { x: negative, y: 0 }]).flat();
  const weights = fitLogistic(examples, Array(positive.length).fill(0));
  assert.ok(weights[1] > 0);
  assert.equal(splitMatch("EUW1_123"), splitMatch("EUW1_123"));
});

test("WPA remains hidden unless sample thresholds and model quality pass", () => {
  const current = { n: 100, wins: 60, baseline: 50 };
  const previous = { n: 200, wins: 110, baseline: 100 };
  const score = scoreWpa(current, previous, 30000, true);
  assert.equal(score.eligible, true);
  assert.equal(score.wpa, 15 / 212);
  assert.equal(scoreWpa(current, previous, 30000, false).wpa, null);
  assert.equal(scoreWpa(current, previous, 30001, true).wpa, null);
  const metrics = { count: 200, brier: 0.2, expectedCalibrationError: 0.04,
    bins: [{ count: 30, meanPredicted: 0.8, observedRate: 0.6 }] };
  assert.equal(passesQualityGate(metrics), false);
  metrics.bins[0].observedRate = 0.75;
  assert.equal(passesQualityGate(metrics), true);
});

test("item decisions retain ordered prior frames and discard undone purchases", () => {
  const items = Object.fromEntries([100, 200].map((id) => [id, {
    maps: { 11: true }, gold: { purchasable: true, total: 2500 }, tags: [], from: ["10"],
  }]));
  const participants = [{ participantId: 1 }];
  const rows = [
    { timestamp: 60000, participants, events: [] },
    { timestamp: 120000, events: [
      { type: "ITEM_PURCHASED", participantId: 1, itemId: 100, timestamp: 90000 },
      { type: "ITEM_UNDO", participantId: 1, beforeId: 100, timestamp: 100000 },
      { type: "ITEM_PURCHASED", participantId: 1, itemId: 200, timestamp: 110000 },
    ] },
  ];
  const purchases = completedPurchases(rows, legendaryCanonicalizer(items, new Set([100, 200]))).choices.get(1);
  assert.equal(purchases.length, 1);
  assert.equal(purchases[0].itemId, 200);
  assert.equal(purchases[0].frameIndex, 1);
  assert.equal(purchases[0].hasPreviousFrame, true);
});

test("keeps the first three item positions separate and pools later purchases per player", () => {
  const common = { championId: 1, champion: "Example", role: "TOP", patch: "16.23",
    observationKey: "match-1:1", item: "Item", win: 1, teamId: 100, heldOut: true, x: [] };
  const purchases = [
    { ...common, position: 1, itemId: 100 },
    { ...common, position: 2, itemId: 200 },
    { ...common, position: 3, itemId: 300 },
    { ...common, position: 4, itemId: 400 },
    { ...common, position: 5, itemId: 500 },
    { ...common, position: 6, itemId: 400 },
    { ...common, position: 4, itemId: 400, observationKey: "match-2:1", win: 0 },
  ];
  const cohorts = aggregatePurchases(purchases, "16.23", () => 0.6);
  assert.deepEqual([...cohorts.values()].map((cohort) => cohort.position), [1, 2, 3, "4+"]);
  const late = cohorts.get("1:TOP:4+");
  assert.equal(late.decisions.current, 2);
  assert.equal(late.items[400].current.n, 2);
  assert.equal(late.items[400].current.wins, 1);
  assert.equal(late.items[400].current.baseline, 1.2);
  assert.equal(late.items[500].current.n, 1);
  assert.equal(late.items[500].current.n / late.decisions.current, 0.5);
});

test("objective features use only events through each frame and preserve unknown attribution", () => {
  const participants = [{ participantId: 1, teamId: 100 }, { participantId: 6, teamId: 200 }];
  const rows = [
    { timestamp: 60000, events: [
      { type: "BUILDING_KILL", buildingType: "TOWER_BUILDING", teamId: 200, killerId: 0, timestamp: 50000 },
      { type: "ELITE_MONSTER_KILL", monsterType: "DRAGON", killerId: 6, timestamp: 55000 },
      { type: "ELITE_MONSTER_KILL", monsterType: "HORDE", killerId: 0, timestamp: 56000 },
    ] },
    { timestamp: 120000, events: [
      { type: "BUILDING_KILL", buildingType: "INHIBITOR_BUILDING", teamId: 100, timestamp: 70000 },
      { type: "ELITE_MONSTER_KILL", monsterType: "BARON_NASHOR", killerId: 0, killerTeamId: 100, timestamp: 80000 },
      { type: "ELITE_MONSTER_KILL", monsterType: "HORDE", killerId: 1, timestamp: 90000 },
    ] },
  ];
  assert.deepEqual(objectiveFeaturesByFrame(rows, participants), [
    [1 / 5, 0, -1 / 4, 0, 0, 1 / 6],
    [1 / 5, -1 / 2, -1 / 4, 1 / 2, 1 / 6, 1 / 6],
  ]);
  rows[1].events[1].killerId = 6;
  assert.throws(() => objectiveFeaturesByFrame(rows, participants), /teams disagree/);
});

test("snapshots retain Riot objective killer team for future attribution", () => {
  const participants = Array.from({ length: 10 }, (_, i) => ({
    participantId: i + 1, championId: i + 1, teamId: i < 5 ? 100 : 200, win: i < 5,
  }));
  const state = { totalGold: 1, currentGold: 1, level: 1, xp: 1, minionsKilled: 0, jungleMinionsKilled: 0 };
  const match = { metadata: { matchId: "EUW1_1" }, info: { queueId: 420, gameVersion: "16.23.1", participants } };
  const timeline = { metadata: { matchId: "EUW1_1" }, info: { frames: [{
    timestamp: 60000, participantFrames: Object.fromEntries(participants.map((p) => [p.participantId, state])),
    events: [{ type: "ELITE_MONSTER_KILL", monsterType: "DRAGON", timestamp: 50000, killerId: 0, killerTeamId: 200 }],
  }] } };
  const [snapshot] = extractSnapshots(match, timeline);
  assert.equal(snapshot.events[0].killerTeamId, 200);
  assert.equal(objectiveFeaturesByFrame([snapshot], snapshot.participants)[0][2], -0.25);
});

test("item validation is participant-level, not a match-level veto", () => {
  const participants = [{ participantId: 1, finalItems: [100, 0, 0, 0, 0, 0, 0] },
    { participantId: 2 }];
  const rows = [{ timestamp: 60000, participants, events: [
    { type: "ITEM_PURCHASED", participantId: 1, itemId: 100, timestamp: 50000 },
  ] }];
  const canonicalize = (id) => id === 100 ? 100 : null;
  const replay = replayLegendaryBuilds(rows, canonicalize);
  assert.deepEqual(participantItemFailures(replay.players.get(1), participants[0], canonicalize),
    { inventory: [], timeline: [] });
  assert.deepEqual(participantItemFailures(replay.players.get(2), participants[1], canonicalize).inventory,
    ["missingFinalInventory"]);
});

test("pick rates include all verified observations while WPA remains held-out and gated", () => {
  const common = { championId: 1, champion: "Example", role: "TOP", patch: "16.23",
    item: "Item", win: 1, teamId: 100, position: 1 };
  const purchases = [
    { ...common, itemId: 100, observationKey: "a", heldOut: false, x: [1] },
    { ...common, itemId: 100, observationKey: "b", heldOut: true, x: [1] },
    { ...common, itemId: 200, observationKey: "c", heldOut: true, x: null },
  ];
  const report = formatCohorts(aggregatePurchases(purchases, "16.23", () => 0.6), false, false);
  const cohort = report.cohorts[0], item = cohort.items.find((entry) => entry.itemId === 100);
  assert.equal(cohort.decisions.current, 3);
  assert.equal(cohort.heldOutDecisions.current, 1);
  assert.equal(item.currentObservations, 2);
  assert.equal(item.heldOutCurrentObservations, 1);
  assert.equal(item.pickRate, 2 / 3);
  assert.equal(item.wpa, null);
  assert.equal(item.wpaStatus, "gated_calibration_pending");
  assert.equal(wpaStatus(true, false, true), "gated_item_definition_pending");
  assert.equal(wpaStatus(true, true, false), "gated_insufficient_observations");
  assert.equal(wpaStatus(true, true, true), "available");
});

test("WPA publishing requires the held-out threshold and both quality gates", () => {
  const purchases = Array.from({ length: 300 }, (_, i) => ({
    championId: 1, champion: "Example", role: "TOP", patch: i < 100 ? "16.23" : "16.22",
    item: "Item", itemId: 100, position: 1, observationKey: `match-${i}`,
    win: 1, teamId: 100, heldOut: true, x: [1],
  }));
  const cohorts = aggregatePurchases(purchases, "16.23", () => 0.5);
  const unvalidated = formatCohorts(cohorts, true, false).cohorts[0].items[0];
  assert.equal(unvalidated.pickRate, 1);
  assert.equal(unvalidated.eligible, true);
  assert.equal(unvalidated.wpa, null);
  assert.equal(unvalidated.wpaStatus, "gated_item_definition_pending");
  const available = formatCohorts(cohorts, true, true).cohorts[0].items[0];
  assert.ok(available.wpa > 0);
  assert.equal(available.wpaStatus, "available");
  const insufficient = formatCohorts(aggregatePurchases(purchases.slice(0, 299), "16.23", () => 0.5),
    true, true).cohorts[0].items[0];
  assert.equal(insufficient.wpa, null);
  assert.equal(insufficient.wpaStatus, "gated_insufficient_observations");
});
