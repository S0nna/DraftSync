import { backup, DatabaseSync } from "node:sqlite";
import { existsSync, mkdtempSync, rmSync, writeFileSync, renameSync } from "node:fs";
import { dirname, join, resolve } from "node:path";
import { spawnSync } from "node:child_process";

process.umask(0o077);
const directory = resolve(process.env.DRAFTSYNC_COLLECTOR_DIR || "collector-data");
const output = resolve(process.argv[2] || "collector-backup.tar.gz");
const staging = mkdtempSync(join(dirname(output), ".draftsync-backup-"));
const temporary = join(staging, "backup.tar.gz");
let source;
let snapshot;
try {
  source = new DatabaseSync(join(directory, "collector.sqlite"), { readOnly: true });
  await backup(source, join(staging, "collector.sqlite"));
  source.close();
  source = undefined;
  snapshot = new DatabaseSync(join(staging, "collector.sqlite"), { readOnly: true });
  const check = snapshot.prepare("PRAGMA integrity_check").get();
  if (check.integrity_check !== "ok") throw new Error("SQLite backup integrity check failed.");
  const matches = snapshot.prepare("SELECT match_id FROM matches WHERE status='complete' ORDER BY match_id").all();
  snapshot.close();
  snapshot = undefined;
  const paths = matches.map(({ match_id }) => {
    if (!/^[A-Z0-9]+_[0-9]+$/.test(match_id)) throw new Error("Invalid match ID in backup index.");
    const path = `snapshots/${match_id}.ndjson.gz`;
    if (!existsSync(join(directory, path))) throw new Error(`Missing completed snapshot ${match_id}.`);
    return path;
  });
  const manifest = join(staging, "manifest.txt");
  writeFileSync(manifest, paths.length ? `${paths.join("\n")}\n` : "", { mode: 0o600 });
  const result = spawnSync("tar", ["-czf", temporary, "-C", staging, "collector.sqlite",
    "-C", directory, "-T", manifest], { encoding: "utf8" });
  if (result.error || result.status !== 0) throw new Error(`Backup archive failed: ${result.error?.message || result.stderr}`);
  renameSync(temporary, output);
  console.log(`Created verified-index backup with ${paths.length} completed snapshots.`);
} finally {
  if (snapshot) snapshot.close();
  if (source) source.close();
  rmSync(staging, { recursive: true, force: true });
}
