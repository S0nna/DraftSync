import { DatabaseSync } from "node:sqlite";
import { readFileSync } from "node:fs";
import { join, resolve } from "node:path";
import { gunzipSync } from "node:zlib";

const directory = resolve(process.env.DRAFTSYNC_COLLECTOR_DIR || "collector-data");
const db = new DatabaseSync(join(directory, "collector.sqlite"), { readOnly: true });
try {
  const statuses = db.prepare("SELECT status,COUNT(*) AS matches FROM matches GROUP BY status ORDER BY status").all();
  const coverage = db.prepare("SELECT platform,seed_tier,COUNT(*) AS matches FROM matches WHERE status='complete' GROUP BY platform,seed_tier ORDER BY platform,seed_tier").all();
  const quarantined = db.prepare("SELECT match_id,error FROM matches WHERE status='quarantined' ORDER BY match_id").all();
  const ids = db.prepare("SELECT match_id FROM matches WHERE status='complete' ORDER BY match_id LIMIT 100").all();
  const sample = { matches: ids.length, frames: 0, patches: {}, matchesUnder15Minutes: 0,
    purchaseEvents: 0, purchasesWithoutPreviousFrame: 0, unknownRoles: 0 };
  for (const { match_id } of ids) {
    if (!/^[A-Z0-9]+_[0-9]+$/.test(match_id)) throw new Error("Invalid match ID in index.");
    const data = gunzipSync(readFileSync(join(directory, "snapshots", `${match_id}.ndjson.gz`))).toString("utf8").trim();
    const rows = data.split("\n").map((line) => JSON.parse(line));
    if (!rows.length || rows.some((row) => row.matchId !== match_id || row.schemaVersion !== 1)) {
      throw new Error(`Invalid snapshot output for ${match_id}.`);
    }
    sample.unknownRoles += rows[0].participants.filter((player) =>
      !["TOP", "JUNGLE", "MIDDLE", "BOTTOM", "UTILITY"].includes(player.role)).length;
    sample.patches[rows[0].patch] = (sample.patches[rows[0].patch] || 0) + 1;
    if (rows[rows.length - 1].timestamp < 15 * 60000) sample.matchesUnder15Minutes++;
    sample.frames += rows.length;
    for (let i = 0; i < rows.length; i++) {
      for (const event of rows[i].events) {
        if (event.type !== "ITEM_PURCHASED") continue;
        sample.purchaseEvents++;
        if (i === 0 || rows[i - 1].timestamp >= event.timestamp) sample.purchasesWithoutPreviousFrame++;
      }
    }
  }
  console.log(JSON.stringify({ statuses, coverage, quarantined, sample,
    caveats: "Seed rank is not participant rank. The first 100 match IDs are not a representative sample. Previous frames are coarse pre-purchase proxies, not validated model features." }, null, 2));
} finally {
  db.close();
}
