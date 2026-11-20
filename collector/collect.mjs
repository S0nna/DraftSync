import { LolApi, Constants } from "twisted";
import { gzipSync, gunzipSync } from "node:zlib";
import { mkdirSync, existsSync, readFileSync, renameSync, writeFileSync, openSync, fsyncSync, closeSync, unlinkSync } from "node:fs";
import { join, resolve } from "node:path";
import { setTimeout as sleep } from "node:timers/promises";
import { isDeepStrictEqual } from "node:util";
import { extractSnapshots } from "./snapshots.mjs";
import { openCollectorStore, reserveRequest, transaction } from "./store.mjs";
import { participantDigest, validateParticipantPairing } from "./participant-pairing.mjs";
import { matchPlatformForId, matchPlatforms, seedPlatforms } from "./platforms.mjs";

const seedPlatformNames = Object.keys(seedPlatforms);
const matchPlatformNames = Object.keys(matchPlatforms);
const platformNames = seedPlatformNames;
const queue = Constants.Queues.RANKED_SOLO_5x5;
const tiers = ["EMERALD", "DIAMOND", "MASTER", "GRANDMASTER", "CHALLENGER"];
const divisions = ["I", "II", "III", "IV"];
const directory = resolve(process.env.DRAFTSYNC_COLLECTOR_DIR || "collector-data");
process.umask(0o077);
const maxMatches = Number(process.env.COLLECTOR_MAX_MATCHES || "100");
const maxSeconds = Number(process.env.COLLECTOR_MAX_SECONDS || "3600");
const continuous = process.env.COLLECTOR_CONTINUOUS === "1";
const authStatus = join(directory, "auth-failure.json");
if (!Number.isSafeInteger(maxMatches) || maxMatches < 1 || maxMatches > 10000 ||
    !Number.isSafeInteger(maxSeconds) || maxSeconds < 1 || maxSeconds > 172800) {
  throw new Error("COLLECTOR_MAX_MATCHES must be 1–10000 and COLLECTOR_MAX_SECONDS 1–172800.");
}
if (!process.env.RIOT_API_KEY?.trim()) {
  throw new Error("Set RIOT_API_KEY in the process environment before starting the collector.");
}
const store = openCollectorStore(directory);
const { db } = store;
const api = new LolApi({ key: process.env.RIOT_API_KEY, rateLimitRetry: false });
let stopped = false;
let completed = 0;
let requests = 0;
let acceptedPatches;
const deadline = Date.now() + maxSeconds * 1000;
const stop = () => { stopped = true; };
process.on("SIGINT", stop);
process.on("SIGTERM", stop);

async function request(action) {
  for (let attempt = 0; attempt <= 5; attempt++) {
    while (true) {
      if (stopped || Date.now() >= deadline) throw new Error("Collector stopped at its time limit or by request.");
      const delay = reserveRequest(db, Date.now());
      if (!delay) break;
      await sleep(Math.min(delay, 1000));
    }
    requests++;
    try {
      const response = (await action()).response;
      if (existsSync(authStatus)) unlinkSync(authStatus);
      return response;
    } catch (error) {
      const status = error?.status;
      if (status === 401 || status === 403) {
        const temporary = `${authStatus}.tmp`;
        writeFileSync(temporary, JSON.stringify({ status, at: new Date().toISOString() }), { mode: 0o600 });
        renameSync(temporary, authStatus);
        throw new Error(`Riot rejected the API key (HTTP ${status}); verify the key and project permissions.`);
      }
      if (status !== 429 || attempt === 5) throw new Error(`Riot request failed${status ? ` (HTTP ${status})` : " (network or client error)"}.`);
      const retryAfter = Number(error?.rateLimits?.RetryAfter);
      const delay = Math.max(2 ** attempt, Number.isFinite(retryAfter) ? retryAfter : 0);
      console.warn(`Riot rate limited the collector; retrying in ${delay} seconds.`);
      const retryAt = Date.now() + delay * 1000;
      while (!stopped && Date.now() < deadline && Date.now() < retryAt) {
        await sleep(Math.min(1000, retryAt - Date.now(), deadline - Date.now()));
      }
    }
  }
  throw new Error("Riot request retry limit exceeded.");
}

function initLadders() {
  const insert = db.prepare("INSERT OR IGNORE INTO ladders(platform,tier,division) VALUES (?,?,?)");
  transaction(db, () => {
    for (const platform of seedPlatformNames) {
      for (const tier of tiers) {
        for (const division of tier === "EMERALD" || tier === "DIAMOND" ? divisions : ["I"]) {
          insert.run(platform, tier, division);
        }
      }
    }
  });
}

async function nextLadder() {
  const selection = selectPlatformRow("ladders", "ladder_platform");
  const row = selection?.row;
  if (!row) return false;
  if (row.done) row.page = 1;
  let entries;
  if (row.tier === "EMERALD" || row.tier === "DIAMOND") {
    entries = await request(() => api.League.entries(queue, row.tier, row.division, row.platform, row.page));
  } else {
    const method = { MASTER: "getMasterLeagueByQueue", GRANDMASTER: "getGrandMasterLeagueByQueue", CHALLENGER: "getChallengerLeaguesByQueue" }[row.tier];
    const response = await request(() => api.League[method](queue, row.platform));
    entries = response?.entries;
  }
  if (!Array.isArray(entries)) throw new Error("Riot returned an invalid league entry list.");
  if (entries.some((entry) => typeof entry.puuid !== "string" || !entry.puuid)) {
    throw new Error("Riot returned a league entry without a PUUID; cannot safely continue.");
  }
  transaction(db, () => {
    const insert = db.prepare("INSERT INTO seeds(platform,puuid,tier) VALUES (?,?,?) ON CONFLICT(platform,puuid) DO UPDATE SET tier=excluded.tier");
    for (const entry of entries) if (!entry.inactive) insert.run(row.platform, entry.puuid, row.tier);
    const done = !entries.length || !["EMERALD", "DIAMOND"].includes(row.tier);
    db.prepare("UPDATE ladders SET page=?,done=?,next_due=? WHERE platform=? AND tier=? AND division=?")
      .run(row.page + 1, Number(done), Date.now() + (done ? 86400000 : 1), row.platform, row.tier, row.division);
    advancePlatform("ladder_platform", selection.index);
  });
  console.log(`Discovered ${entries.length} ladder entries: ${row.platform} ${row.tier} ${row.division} page ${row.page}.`);
  return true;
}

async function nextSeed() {
  const selection = selectPlatformRow("seeds", "seed_platform");
  const seed = selection?.row;
  if (!seed) return false;
  const matches = await request(() => api.MatchV5.list(seed.puuid, seedPlatforms[seed.platform], { queue: 420, start: 0, count: 20 }));
  const invalidIds = Array.isArray(matches) ? matches.filter((id) => !matchPlatformForId(id)) : [];
  if (!Array.isArray(matches) || invalidIds.length) {
    const invalidTypes = Array.isArray(matches) ? [...new Set(invalidIds.map((id) => typeof id))].join(",") : typeof matches;
    const invalidPrefixes = [...new Set(invalidIds.filter((id) => typeof id === "string")
      .map((id) => id.split("_")[0]))].slice(0, 5).join(",") || "none";
    const retryAt = Date.now() + 21600000;
    transaction(db, () => {
      db.prepare("UPDATE seeds SET next_due=? WHERE platform=? AND puuid=?")
        .run(retryAt, seed.platform, seed.puuid);
      advancePlatform("seed_platform", selection.index);
      if (selection.tierIndex !== undefined) {
        db.prepare("INSERT INTO collector_state(key,value) VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value")
          .run(`seed_tier_${seed.platform}`, (selection.tierIndex + 1) % tiers.length);
      }
    });
    console.error(`Deferred ${seed.platform} ${seed.tier} seed: invalid Riot match-ID list (response=${Array.isArray(matches) ? "array" : typeof matches}, invalidTypes=${invalidTypes || "none"}, invalidPrefixes=${invalidPrefixes}); retry in 6 hours.`);
    return true;
  }
  transaction(db, () => {
    const insert = db.prepare("INSERT OR IGNORE INTO matches(match_id,platform,seed_tier) VALUES (?,?,?)");
    for (const id of matches) insert.run(id, matchPlatformForId(id), seed.tier);
    db.prepare("UPDATE seeds SET done=1,next_due=? WHERE platform=? AND puuid=?").run(Date.now() + 21600000, seed.platform, seed.puuid);
    advancePlatform("seed_platform", selection.index);
    if (selection.tierIndex !== undefined) {
      db.prepare("INSERT INTO collector_state(key,value) VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value")
        .run(`seed_tier_${seed.platform}`, (selection.tierIndex + 1) % tiers.length);
    }
  });
  return true;
}

function selectPlatformRow(table, cursor) {
  const start = db.prepare("SELECT value FROM collector_state WHERE key=?").get(cursor)?.value || 0;
  const order = table === "ladders" ? "next_due, page, tier, division" : "next_due, rowid";
  const tierFilter = table === "seeds" ? " AND tier=?" : "";
  const query = db.prepare(`SELECT * FROM ${table} WHERE platform=? AND next_due<=? AND (done=0 OR ?=1)${tierFilter} ORDER BY ${order} LIMIT 1`);
  const platformList = table === "matches" ? matchPlatformNames : seedPlatformNames;
  for (let offset = 0; offset < platformList.length; offset++) {
    const index = (start + offset) % platformList.length;
    const platform = platformList[index];
    if (table === "seeds") {
      const tierStart = db.prepare("SELECT value FROM collector_state WHERE key=?").get(`seed_tier_${platform}`)?.value || 0;
      for (let tierOffset = 0; tierOffset < tiers.length; tierOffset++) {
        const tierIndex = (tierStart + tierOffset) % tiers.length;
        const row = query.get(platform, Date.now(), Number(continuous), tiers[tierIndex]);
        if (row) return { row, index, tierIndex };
      }
    } else {
      const row = query.get(platform, Date.now(), Number(continuous));
      if (row) return { row, index };
    }
  }
  return null;
}

function advancePlatform(cursor, index, platformList = seedPlatformNames) {
  db.prepare("INSERT INTO collector_state(key,value) VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value")
    .run(cursor, (index + 1) % platformList.length);
}

function sanitizedDetails(match, id) {
  if (match?.metadata?.matchId !== id || !Array.isArray(match?.info?.participants)) throw new Error("Invalid Riot match details.");
  return {
    metadata: { matchId: id },
    info: {
      queueId: match.info.queueId,
      gameVersion: match.info.gameVersion,
      participants: match.info.participants.map((player) => ({
        participantId: player.participantId, championId: player.championId,
        teamId: player.teamId, win: player.win, teamPosition: player.teamPosition,
        participantDigest: participantDigest(player.puuid),
        finalItems: Array.from({ length: 7 }, (_, index) => player[`item${index}`] ?? 0),
      })),
    },
  };
}

async function loadPatches() {
  const response = await fetch("https://ddragon.leagueoflegends.com/api/versions.json", {
    signal: AbortSignal.timeout(30000),
  });
  if (!response.ok) throw new Error(`Data Dragon versions request failed (HTTP ${response.status}).`);
  const versions = await response.json();
  if (!Array.isArray(versions) || !versions.length ||
      versions.some((version) => typeof version !== "string") ||
      !/^\d+\.\d+\.\d+$/.test(versions[0])) {
    throw new Error("Data Dragon returned an invalid version list.");
  }
  const patches = [...new Set(versions.filter((version) => /^\d+\.\d+\.\d+$/.test(version))
    .map((version) => version.split(".").slice(0, 2).join(".")))];
  if (patches.length < 2) throw new Error("Data Dragon did not provide two distinct patches.");
  return new Set(patches.slice(0, 2));
}

async function nextMatch() {
  let match;
  if (continuous) {
    const start = db.prepare("SELECT value FROM collector_state WHERE key='match_platform'").get()?.value || 0;
    const query = db.prepare("SELECT * FROM matches WHERE platform=? AND status IN ('pending','details') ORDER BY rowid LIMIT 1");
    for (let offset = 0; offset < matchPlatformNames.length; offset++) {
      const index = (start + offset) % matchPlatformNames.length;
      match = query.get(matchPlatformNames[index]);
      if (match) {
        advancePlatform("match_platform", index, matchPlatformNames);
        break;
      }
    }
  } else {
    match = db.prepare("SELECT * FROM matches WHERE status IN ('pending','details') ORDER BY rowid LIMIT 1").get();
  }
  if (!match) return false;
  const output = join(directory, "snapshots", `${match.match_id}.ndjson.gz`);
  if (existsSync(output)) {
    if (match.status !== "details" || !match.details) {
      throw new Error(`Cannot recover ${match.match_id}: the saved details checkpoint is missing.`);
    }
    const data = gunzipSync(readFileSync(output)).toString("utf8").trim();
    const rows = data.split("\n").map((line) => JSON.parse(line));
    const frames = rows.map((row) => ({
      timestamp: row.timestamp,
      participantFrames: Object.fromEntries((Array.isArray(row.players) ? row.players : []).map((player) => [player.participantId, player])),
      events: row.events,
    }));
    const savedDetails = JSON.parse(match.details);
    const hasIdentityCheckpoint = savedDetails.info.participants.every((player) =>
      typeof player.participantDigest === "string" && /^[a-f0-9]{64}$/.test(player.participantDigest));
    if (rows[0]?.pairingVerified === true && !hasIdentityCheckpoint) {
      throw new Error(`Cannot recover ${match.match_id}: participant pairing checkpoint is missing.`);
    }
    const expected = extractSnapshots(savedDetails, {
      metadata: { matchId: match.match_id }, info: { frames },
    }).map((snapshot) => ({ ...snapshot, sourcePlatform: match.platform, seedTier: match.seed_tier,
      ...(rows[0]?.pairingVerified === true ? { pairingVerified: true } : {}) }));
    if (!isDeepStrictEqual(rows, expected)) {
      throw new Error(`Cannot recover ${match.match_id}: snapshot content does not match the saved checkpoint.`);
    }
    db.prepare("UPDATE matches SET status='complete',details=NULL,error=NULL WHERE match_id=?").run(match.match_id);
    completed++;
    return true;
  }
  let details;
  if (match.status === "pending") {
    details = sanitizedDetails(await request(() => api.MatchV5.get(match.match_id, matchPlatforms[match.platform])), match.match_id);
    if (details.info.queueId !== 420) {
      db.prepare("UPDATE matches SET status='excluded',error=? WHERE match_id=?").run("Not queue 420", match.match_id);
      return true;
    }
    if (typeof details.info.gameVersion !== "string" || !/^\d+\.\d+(?:\.|$)/.test(details.info.gameVersion)) {
      throw new Error("Riot match details are missing a valid game version.");
    }
    const patch = details.info.gameVersion.split(".").slice(0, 2).join(".");
    if (!acceptedPatches.has(patch)) {
      db.prepare("UPDATE matches SET status='excluded',error=? WHERE match_id=?").run(`Patch ${patch} is outside the two-patch window`, match.match_id);
      return true;
    }
    db.prepare("UPDATE matches SET status='details',details=? WHERE match_id=?").run(JSON.stringify(details), match.match_id);
  } else {
    details = JSON.parse(match.details);
    const patch = details.info.gameVersion.split(".").slice(0, 2).join(".");
    if (!acceptedPatches.has(patch)) {
      db.prepare("UPDATE matches SET status='excluded',details=NULL,error=? WHERE match_id=?").run(`Patch ${patch} is outside the two-patch window`, match.match_id);
      return true;
    }
  }
  const participants = details.info.participants;
  if (participants.length === 10 &&
      [100, 200].every((team) => participants.filter((player) => player.teamId === team).length === 5) &&
      participants.every((player) => player.win === false)) {
    const reason = "Both teams have no winning participants; outcome unavailable.";
    for (const player of participants) delete player.participantDigest;
    db.prepare("UPDATE matches SET status='quarantined',details=?,error=? WHERE match_id=?")
      .run(JSON.stringify(details), reason, match.match_id);
    console.warn(`Quarantined ${match.match_id}: ${reason}`);
    return true;
  }
  const timeline = await request(() => api.MatchV5.timeline(match.match_id, matchPlatforms[match.platform]));
  validateParticipantPairing(details, timeline);
  const snapshots = extractSnapshots(details, timeline).map((snapshot) => ({
    ...snapshot, sourcePlatform: match.platform, seedTier: match.seed_tier, pairingVerified: true,
  }));
  mkdirSync(join(directory, "snapshots"), { recursive: true });
  const temporary = `${output}.tmp`;
  writeFileSync(temporary, gzipSync(`${snapshots.map((snapshot) => JSON.stringify(snapshot)).join("\n")}\n`), { mode: 0o600 });
  const file = openSync(temporary, "r+");
  try { fsyncSync(file); } finally { closeSync(file); }
  renameSync(temporary, output);
  db.prepare("UPDATE matches SET status='complete',details=NULL,error=NULL WHERE match_id=?").run(match.match_id);
  completed++;
  console.log(`Saved ${match.match_id}: ${snapshots.length} frames; ${completed} matches this run.`);
  return true;
}

try {
  acceptedPatches = await loadPatches();
  initLadders();
  for (const match of db.prepare("SELECT match_id FROM matches WHERE status='complete'").iterate()) {
    if (!existsSync(join(directory, "snapshots", `${match.match_id}.ndjson.gz`))) {
      throw new Error(`Completed snapshot file is missing for ${match.match_id}; restore it from backup before continuing.`);
    }
  }
  console.log(`Collecting patches ${[...acceptedPatches].join(" and ")}.`);
  console.log("Using a global budget of 45 requests per 120 seconds; do not run the desktop importer concurrently.");
  while (!stopped && Date.now() < deadline && completed < maxMatches) {
    if (continuous) {
      const queued = db.prepare("SELECT COUNT(*) AS count FROM matches WHERE status IN ('pending','details')").get().count;
      let worked = false;
      if (queued < 200) {
        worked = await nextLadder() || worked;
        worked = await nextSeed() || worked;
      }
      for (let i = 0; i < 5 && !stopped && Date.now() < deadline && completed < maxMatches; i++) {
        if (!await nextMatch()) break;
        worked = true;
      }
      if (!worked) await sleep(1000);
      continue;
    }
    if (await nextMatch()) continue;
    if (await nextSeed()) continue;
    if (await nextLadder()) continue;
    console.log("All discovered ladder entries have been processed.");
    break;
  }
  console.log(`Collector finished: ${completed} matches saved, ${requests} Riot requests this run.`);
} catch (error) {
  if (stopped || Date.now() >= deadline) {
    console.log(`Collector stopped safely: ${completed} matches saved, ${requests} Riot requests this run.`);
  } else {
    console.error(`Collector failed: ${error.message}`);
    process.exitCode = 1;
  }
} finally {
  store.close();
}
