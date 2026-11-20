import { test } from "node:test";
import assert from "node:assert/strict";
import { mkdirSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join, resolve } from "node:path";
import { spawnSync } from "node:child_process";
import { pathToFileURL } from "node:url";
import { gzipSync, gunzipSync } from "node:zlib";
import { DatabaseSync } from "node:sqlite";

test("collector resumes after a timeline failure without fetching match details twice", () => {
  const dir = mkdtempSync(join(tmpdir(), "draftsync-collector-e2e-"));
  const log = join(dir, "calls.log");
  const run = (fail) => spawnSync(process.execPath, [
    "--no-warnings", "--experimental-loader", pathToFileURL(resolve("collector/test/fixtures/loader.mjs")).href,
    "--import", pathToFileURL(resolve("collector/test/fixtures/preload.mjs")).href, resolve("collector/collect.mjs"),
  ], {
    encoding: "utf8",
    timeout: 30000,
    env: { ...process.env, RIOT_API_KEY: "fixture-key", DRAFTSYNC_COLLECTOR_DIR: dir,
      COLLECTOR_MAX_MATCHES: "1", COLLECTOR_MAX_SECONDS: "30", FAKE_COLLECTOR_LOG: log,
      FAKE_FAIL_TIMELINE: fail ? "1" : "0" },
  });

  try {
    const first = run(true);
    assert.equal(first.status, 1, first.stderr);
    assert.match(first.stderr, /503/);
    const checkpointDb = new DatabaseSync(join(dir, "collector.sqlite"), { readOnly: true });
    const checkpoint = checkpointDb.prepare("SELECT details FROM matches WHERE match_id='EUW1_123'").get().details;
    checkpointDb.close();
    const second = run(false);
    assert.equal(second.status, 0, second.stderr);
    const calls = readFileSync(log, "utf8").trim().split("\n");
    assert.equal(calls.filter((call) => call === "detail").length, 1);
    assert.equal(calls.filter((call) => call === "timeline").length, 2);
    const payload = gunzipSync(readFileSync(join(dir, "snapshots", "EUW1_123.ndjson.gz"))).toString();
    assert.doesNotMatch(payload, /private-fixture-puuid/);
    const row = JSON.parse(payload.trim());
    assert.equal(row.patch, "16.20");
    assert.equal(row.events[0].itemId, 3001);
    assert.equal(row.seedTier, "CHALLENGER");
    assert.equal(row.pairingVerified, true);
    assert.deepEqual(row.participants[0].finalItems, [3078, 0, 0, 0, 0, 0, 3340]);
    const db = new DatabaseSync(join(dir, "collector.sqlite"), { readOnly: true });
    const match = db.prepare("SELECT status,details FROM matches WHERE match_id='EUW1_123'").get();
    assert.equal(match.status, "complete");
    assert.equal(match.details, null);
    db.close();
    if (process.platform === "linux") {
      const archive = join(dir, "backup.tar.gz");
      const backup = spawnSync(process.execPath, [resolve("collector/backup.mjs"), archive], {
        encoding: "utf8", timeout: 30000, env: { ...process.env, DRAFTSYNC_COLLECTOR_DIR: dir },
      });
      assert.equal(backup.status, 0, backup.stderr);
      const restored = join(dir, "restored");
      mkdirSync(restored);
      const extract = spawnSync("tar", ["-xzf", archive, "-C", restored], { encoding: "utf8", timeout: 30000 });
      assert.equal(extract.status, 0, extract.stderr);
      const restoredDb = new DatabaseSync(join(restored, "collector.sqlite"), { readOnly: true });
      assert.equal(restoredDb.prepare("PRAGMA integrity_check").get().integrity_check, "ok");
      assert.equal(restoredDb.prepare("SELECT COUNT(*) AS count FROM matches WHERE status='complete'").get().count, 1);
      restoredDb.close();
      assert.equal(gunzipSync(readFileSync(join(restored, "snapshots", "EUW1_123.ndjson.gz"))).toString(), payload);
    }
    const writableDb = new DatabaseSync(join(dir, "collector.sqlite"));
    writableDb.prepare("UPDATE matches SET status='details',details=? WHERE match_id='EUW1_123'").run(checkpoint);
    writableDb.close();
    const recovered = run(false);
    assert.equal(recovered.status, 0, recovered.stderr);
    assert.equal(readFileSync(log, "utf8").trim().split("\n").length, calls.length);
    const corrupt = { ...row, matchId: "EUW1_999" };
    writeFileSync(join(dir, "snapshots", "EUW1_123.ndjson.gz"), gzipSync(`${JSON.stringify(corrupt)}\n`));
    const reopenDb = new DatabaseSync(join(dir, "collector.sqlite"));
    reopenDb.prepare("UPDATE matches SET status='details',details=? WHERE match_id='EUW1_123'").run(checkpoint);
    reopenDb.close();
    const rejected = run(false);
    assert.equal(rejected.status, 1);
    assert.match(rejected.stderr, /snapshot content does not match/);
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
});

test("the installed Riot client uses official platform and regional endpoints", () => {
  const dir = mkdtempSync(join(tmpdir(), "draftsync-collector-client-"));
  const log = join(dir, "calls.log");
  try {
    const result = spawnSync(process.execPath, [
      "--no-warnings", "--import", pathToFileURL(resolve("collector/test/fixtures/real-client-preload.mjs")).href,
      resolve("collector/collect.mjs"),
    ], {
      encoding: "utf8", timeout: 30000,
      env: { ...process.env, RIOT_API_KEY: "fixture-key", DRAFTSYNC_COLLECTOR_DIR: dir,
        COLLECTOR_MAX_MATCHES: "1", COLLECTOR_MAX_SECONDS: "30", FAKE_COLLECTOR_LOG: log },
    });

    assert.equal(result.status, 0, `${result.stdout}\n${result.stderr}`);
    const calls = readFileSync(log, "utf8");
    assert.match(calls, /euw1\.api\.riotgames\.com\/lol\/league\/v4\/challengerleagues/);
    assert.match(calls, /europe\.api\.riotgames\.com\/lol\/match\/v5\/matches\/by-puuid\/fixture-seed\/ids/);
    assert.match(calls, /europe\.api\.riotgames\.com\/lol\/match\/v5\/matches\/EUW1_123\/timeline/);
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
});

test("collector routes cross-platform Match-V5 IDs using the ID's platform", () => {
  const dir = mkdtempSync(join(tmpdir(), "draftsync-cross-platform-"));
  const log = join(dir, "calls.log");
  const matchId = "LA1_456";
  const result = spawnSync(process.execPath, [
    "--no-warnings", "--experimental-loader", pathToFileURL(resolve("collector/test/fixtures/loader.mjs")).href,
    "--import", pathToFileURL(resolve("collector/test/fixtures/preload.mjs")).href, resolve("collector/collect.mjs"),
  ], {
    encoding: "utf8",
    timeout: 30000,
    env: { ...process.env, RIOT_API_KEY: "fixture-key", DRAFTSYNC_COLLECTOR_DIR: dir,
      COLLECTOR_MAX_MATCHES: "1", COLLECTOR_MAX_SECONDS: "30", FAKE_COLLECTOR_LOG: log,
      FAKE_SEED_PLATFORM: "NA1", FAKE_MATCH_ID: matchId },
  });

  try {
    assert.equal(result.status, 0, `${result.stdout}\n${result.stderr}`);
    const calls = readFileSync(log, "utf8");
    assert.match(calls, /region:AMERICAS/);
    assert.match(calls, /detail-region:AMERICAS/);
    assert.match(calls, /timeline-region:AMERICAS/);
    const db = new DatabaseSync(join(dir, "collector.sqlite"), { readOnly: true });
    const match = db.prepare("SELECT status,platform FROM matches WHERE match_id=?").get(matchId);
    db.close();
    assert.equal(match.status, "complete");
    assert.equal(match.platform, "LA1");
    const payload = gunzipSync(readFileSync(join(dir, "snapshots", `${matchId}.ndjson.gz`))).toString();
    assert.equal(JSON.parse(payload.trim()).sourcePlatform, "LA1");
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
});

test("authentication failure remains visible until a successful Riot request", () => {
  const dir = mkdtempSync(join(tmpdir(), "draftsync-auth-test-"));
  const args = [
    "--no-warnings", "--experimental-loader", pathToFileURL(resolve("collector/test/fixtures/loader.mjs")).href,
    "--import", pathToFileURL(resolve("collector/test/fixtures/preload.mjs")).href, resolve("collector/collect.mjs"),
  ];
  const run = (fail) => spawnSync(process.execPath, args, {
    encoding: "utf8", timeout: 30000,
    env: { ...process.env, RIOT_API_KEY: "fixture-key", DRAFTSYNC_COLLECTOR_DIR: dir,
      COLLECTOR_MAX_MATCHES: "1", COLLECTOR_MAX_SECONDS: "30",
      FAKE_COLLECTOR_LOG: join(dir, "calls.log"), FAKE_AUTH_FAILURE: fail ? "1" : "0" },
  });

  try {
    const failed = run(true);
    assert.equal(failed.status, 1);
    assert.equal(JSON.parse(readFileSync(join(dir, "auth-failure.json"), "utf8")).status, 401);
    const succeeded = run(false);
    assert.equal(succeeded.status, 0, succeeded.stderr);
    assert.throws(() => readFileSync(join(dir, "auth-failure.json")), { code: "ENOENT" });
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
});

test("continuous collection refreshes previously completed seed and ladder scans", () => {
  const dir = mkdtempSync(join(tmpdir(), "draftsync-refresh-test-"));
  const log = join(dir, "calls.log");
  const args = [
    "--no-warnings", "--experimental-loader", pathToFileURL(resolve("collector/test/fixtures/loader.mjs")).href,
    "--import", pathToFileURL(resolve("collector/test/fixtures/preload.mjs")).href, resolve("collector/collect.mjs"),
  ];
  const run = (continuous) => spawnSync(process.execPath, args, {
    encoding: "utf8", timeout: 30000,
    env: { ...process.env, RIOT_API_KEY: "fixture-key", DRAFTSYNC_COLLECTOR_DIR: dir,
      COLLECTOR_MAX_MATCHES: "1", COLLECTOR_MAX_SECONDS: continuous ? "3" : "30",
      COLLECTOR_CONTINUOUS: continuous ? "1" : "0", FAKE_COLLECTOR_LOG: log },
  });

  function testNoWinner() {
    const dir = mkdtempSync(join(tmpdir(), "draftsync-no-winner-"));
    const log = join(dir, "calls.log");
    const args = [
      "--no-warnings", "--experimental-loader", pathToFileURL(resolve("collector/test/fixtures/loader.mjs")).href,
      "--import", pathToFileURL(resolve("collector/test/fixtures/preload.mjs")).href, resolve("collector/collect.mjs"),
    ];
    const run = (fail) => spawnSync(process.execPath, args, {
      encoding: "utf8", timeout: 30000,
      env: { ...process.env, RIOT_API_KEY: "fixture-key", DRAFTSYNC_COLLECTOR_DIR: dir,
        COLLECTOR_MAX_MATCHES: "1", COLLECTOR_MAX_SECONDS: "30",
        FAKE_COLLECTOR_LOG: log, FAKE_FAIL_TIMELINE: fail ? "1" : "0" },
    });
    try {
      assert.equal(run(true).status, 1);
      const db = new DatabaseSync(join(dir, "collector.sqlite"));
      const checkpoint = JSON.parse(db.prepare("SELECT details FROM matches WHERE match_id=?").get("EUW1_123").details);
      checkpoint.info.participants.forEach((player) => { player.win = false; });
      db.prepare("UPDATE matches SET details=? WHERE match_id=?").run(JSON.stringify(checkpoint), "EUW1_123");
      db.prepare("INSERT INTO matches(match_id,platform,seed_tier) VALUES (?,?,?)").run("EUW1_456", "EUW1", "CHALLENGER");
      db.close();
      const result = run(false);
      assert.equal(result.status, 0, result.stderr);
      assert.match(result.stderr, /Quarantined EUW1_123/);
      const check = new DatabaseSync(join(dir, "collector.sqlite"), { readOnly: true });
      const bad = check.prepare("SELECT status,error,details FROM matches WHERE match_id=?").get("EUW1_123");
      assert.equal(bad.status, "quarantined");
      assert.match(bad.error, /outcome unavailable/);
      assert.ok(bad.details);
      assert.equal(check.prepare("SELECT status FROM matches WHERE match_id=?").get("EUW1_456").status, "complete");
      check.close();
      assert.equal(readFileSync(log, "utf8").trim().split("\n").filter((call) => call === "timeline").length, 2);
    } finally {
      rmSync(dir, { recursive: true, force: true });
    }
  }
  try {
    assert.equal(run(false).status, 0);
    const db = new DatabaseSync(join(dir, "collector.sqlite"));
    db.exec("UPDATE seeds SET next_due=0; UPDATE ladders SET next_due=0 WHERE done=1");
    db.close();
    const callsBefore = readFileSync(log, "utf8").trim().split("\n").filter((call) => call === "list").length;
    const refreshed = run(true);
    assert.equal(refreshed.status, 0, refreshed.stderr);
    const callsAfter = readFileSync(log, "utf8").trim().split("\n").filter((call) => call === "list").length;
    assert.ok(callsAfter > callsBefore);
    assert.match(refreshed.stdout, /Discovered/);
    const calls = readFileSync(log, "utf8");
    for (const region of ["AMERICAS", "EUROPE", "ASIA"]) assert.match(calls, new RegExp(`region:${region}`));
    const check = new DatabaseSync(join(dir, "collector.sqlite"), { readOnly: true });
    assert.equal(check.prepare("SELECT COUNT(*) AS count FROM matches WHERE status='complete'").get().count, 1);
    check.close();
    testNoWinner();
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
});
