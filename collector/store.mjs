import { DatabaseSync } from "node:sqlite";
import { existsSync, mkdirSync, openSync, closeSync, unlinkSync, readFileSync, writeFileSync } from "node:fs";
import { join } from "node:path";

export function openCollectorStore(directory) {
  mkdirSync(directory, { recursive: true });
  const lockPath = join(directory, "collector.lock");
  const bootId = process.platform === "linux" ? readFileSync("/proc/sys/kernel/random/boot_id", "utf8").trim() : null;
  const acquire = () => {
    const fd = openSync(lockPath, "wx", 0o600);
    try { writeFileSync(fd, JSON.stringify({ pid: process.pid, bootId })); } finally { closeSync(fd); }
  };
  try {
    acquire();
  } catch (error) {
    if (error.code !== "EEXIST") throw error;
    const recoveryPath = `${lockPath}.recovery`;
    let guard;
    try {
      guard = openSync(recoveryPath, "wx", 0o600);
    } catch (guardError) {
      if (guardError.code === "EEXIST") throw new Error(`Collector lock recovery is already in progress: ${recoveryPath}.`);
      throw guardError;
    }
    try {
      let stale = false;
      if (bootId) {
        try {
          const owner = JSON.parse(readFileSync(lockPath, "utf8"));
          if (owner && typeof owner.bootId === "string" && Number.isSafeInteger(owner.pid) && owner.pid > 0) {
            if (owner.bootId !== bootId) stale = true;
            else {
              try { process.kill(owner.pid, 0); } catch (probe) { if (probe.code === "ESRCH") stale = true; }
            }
          }
        } catch (readError) {
          if (!(readError instanceof SyntaxError) && readError.code !== "ENOENT") throw readError;
        }
      }
      if (!stale) throw new Error(`Collector lock exists: ${lockPath}. Verify no collector is running before removing it.`);
      unlinkSync(lockPath);
      acquire();
    } finally {
      closeSync(guard);
      unlinkSync(recoveryPath);
    }
  }
  try {
    const db = new DatabaseSync(join(directory, "collector.sqlite"));
    db.exec(`
      PRAGMA journal_mode = WAL;
      PRAGMA synchronous = FULL;
      CREATE TABLE IF NOT EXISTS requests (at INTEGER NOT NULL);
      CREATE TABLE IF NOT EXISTS ladders (
        platform TEXT NOT NULL, tier TEXT NOT NULL, division TEXT NOT NULL,
        page INTEGER NOT NULL DEFAULT 1, done INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY(platform, tier, division)
      );
      CREATE TABLE IF NOT EXISTS seeds (
        platform TEXT NOT NULL, puuid TEXT NOT NULL, tier TEXT NOT NULL,
        done INTEGER NOT NULL DEFAULT 0, PRIMARY KEY(platform, puuid)
      );
      CREATE TABLE IF NOT EXISTS matches (
        match_id TEXT PRIMARY KEY, platform TEXT NOT NULL, seed_tier TEXT NOT NULL,
        status TEXT NOT NULL DEFAULT 'pending', details TEXT, error TEXT
      );
      CREATE TABLE IF NOT EXISTS collector_state (key TEXT PRIMARY KEY, value INTEGER NOT NULL);
    `);
    for (const table of ["ladders", "seeds"]) {
      if (!db.prepare(`PRAGMA table_info(${table})`).all().some((column) => column.name === "next_due")) {
        db.exec(`ALTER TABLE ${table} ADD COLUMN next_due INTEGER NOT NULL DEFAULT 0`);
      }
    }
    return {
      db,
      close() {
        db.close();
        if (existsSync(lockPath)) unlinkSync(lockPath);
      },
    };
  } catch (error) {
    unlinkSync(lockPath);
    throw error;
  }
}

export function transaction(db, work) {
  db.exec("BEGIN IMMEDIATE");
  try {
    const result = work();
    db.exec("COMMIT");
    return result;
  } catch (error) {
    db.exec("ROLLBACK");
    throw error;
  }
}

export function reserveRequest(db, now, shortLimit = 15, longLimit = 45) {
  return transaction(db, () => {
    db.prepare("DELETE FROM requests WHERE at <= ?").run(now - 120000);
    const long = db.prepare("SELECT at FROM requests ORDER BY at").all().map((row) => row.at);
    const short = long.filter((at) => at > now - 1000);
    let wait = 0;
    if (short.length >= shortLimit) wait = Math.max(wait, short[short.length - shortLimit] + 1000 - now);
    if (long.length >= longLimit) wait = Math.max(wait, long[long.length - longLimit] + 120000 - now);
    if (wait > 0) return wait;
    db.prepare("INSERT INTO requests (at) VALUES (?)").run(now);
    return 0;
  });
}
