import { createHash } from "node:crypto";
import { writeFileSync } from "node:fs";
import { fileURLToPath, pathToFileURL } from "node:url";
import { resolve } from "node:path";
import { legendaryCanonicalizer } from "./legendary-builds.mjs";

const supportIds = [3869, 3870, 3871, 3876, 3877];
const bootIds = new Set([1001, 2422, 3006, 3008, 3009, 3010, 3013, 3020, 3047,
  3111, 3117, 3158, 3168, 3170, 3171, 3172, 3173, 3174, 3175, 3176]);

export function buildPatchCatalog(client, items, version, sources) {
  for (const id of [3003, 3041, 3089]) {
    if (client[`Items/${id}`]?.epicness !== 5) throw new Error(`Unexpected client tier for ${id} in ${version}.`);
  }
  for (const id of [1011, 1031]) {
    if (client[`Items/${id}`]?.epicness !== 4) throw new Error(`Unexpected component tier for ${id} in ${version}.`);
  }
  const rawIds = new Set();
  for (const [idString, item] of Object.entries(items)) {
    if (item.maps?.["11"] !== true) continue;
    const id = Number(idString);
    const entry = client[`Items/${id}`];
    if (!entry || entry.itemID !== id) throw new Error(`Missing client item ${id} in ${version}.`);
    if (entry.epicness === 5 && !bootIds.has(id) && !(item.tags || []).includes("Boots") && !item.consumed) {
      rawIds.add(id);
    }
  }
  if (!rawIds.has(3041)) throw new Error(`Mejai's Soulstealer is missing in ${version}.`);
  const canonicalize = legendaryCanonicalizer(items, rawIds);
  const legendaryIds = new Set();
  const aliases = {};
  for (const id of rawIds) {
    const canonical = canonicalize(id);
    if (!Number.isSafeInteger(canonical) || !rawIds.has(canonical)) {
      throw new Error(`Unresolved Legendary transformation ${id} in ${version}.`);
    }
    legendaryIds.add(canonical);
    if (canonical !== id) aliases[id] = canonical;
  }
  for (const [idString] of Object.entries(items)) {
    const id = Number(idString);
    const canonical = canonicalize(id);
    if (canonical !== undefined && canonical !== null && canonical !== id && legendaryIds.has(canonical)) aliases[id] = canonical;
  }
  const supportItemUpgrades = supportIds.map((id) => {
    const entry = client[`Items/${id}`];
    if (!entry || !items[id] || items[id].maps?.["11"] !== true || !Number.isInteger(entry.epicness)) {
      throw new Error(`Missing support item tier for ${id} in ${version}.`);
    }
    return { id, name: items[id].name, epicness: entry.epicness,
      category: rawIds.has(id) ? "Legendary" : "Support item upgrade" };
  });
  return { dataDragonVersion: version, sources,
    legendary: [...legendaryIds].sort((a, b) => a - b).map((id) => ({ id, name: items[id].name })),
    aliases, supportItemUpgrades, knownItemIds: Object.keys(items).map(Number).sort((a, b) => a - b),
    consumableIds: Object.entries(items).filter(([, item]) =>
      item.consumed || (item.tags || []).includes("Consumable")).map(([id]) => Number(id)).sort((a, b) => a - b),
    trinketIds: Object.entries(items).filter(([, item]) => (item.tags || []).includes("Trinket"))
      .map(([id]) => Number(id)).sort((a, b) => a - b),
    stackLimits: Object.fromEntries(Object.entries(items).filter(([, item]) => Number.isSafeInteger(item.stacks) && item.stacks > 1)
      .map(([id, item]) => [id, item.stacks])) };
}

async function fetchJson(url) {
  const response = await fetch(url, { signal: AbortSignal.timeout(60000) });
  if (!response.ok) throw new Error(`Static item source failed: ${url} HTTP ${response.status}`);
  const text = await response.text();
  return { data: JSON.parse(text), sha256: createHash("sha256").update(text).digest("hex") };
}

async function main() {
  if (process.argv.length !== 2) throw new Error("This generator takes no arguments.");
  const versionsUrl = "https://ddragon.leagueoflegends.com/api/versions.json";
  const versions = (await fetchJson(versionsUrl)).data;
  if (!Array.isArray(versions)) throw new Error("Invalid Data Dragon version list.");
  const patches = new Map();
  for (const version of versions) {
    if (typeof version !== "string" || !/^\d+\.\d+\.\d+$/.test(version)) continue;
    const patch = version.split(".").slice(0, 2).join(".");
    if (!patches.has(patch)) patches.set(patch, version);
    if (patches.size === 2) break;
  }
  if (patches.size !== 2) throw new Error("Two distinct patches are required.");
  const output = { schemaVersion: 1, generatedAt: new Date().toISOString(),
    tierRule: "Client ItemData epicness 5, with Summoner's Rift map flag; boots and consumables excluded.",
    patches: {} };
  for (const [patch, version] of patches) {
    const clientUrl = `https://raw.communitydragon.org/${patch}/game/items.cdtb.bin.json`;
    const dragonUrl = `https://ddragon.leagueoflegends.com/cdn/${version}/data/en_US/item.json`;
    const [client, dragon] = await Promise.all([fetchJson(clientUrl), fetchJson(dragonUrl)]);
    if (!dragon.data?.data || !client.data || typeof client.data !== "object") throw new Error(`Invalid metadata for ${patch}.`);
    output.patches[patch] = buildPatchCatalog(client.data, dragon.data.data, version,
      { client: { url: clientUrl, sha256: client.sha256 }, dataDragon: { url: dragonUrl, sha256: dragon.sha256 } });
  }
  const target = fileURLToPath(new URL("./legendary-allowlist.json", import.meta.url));
  writeFileSync(target, `${JSON.stringify(output, null, 2)}\n`, "utf8");
  console.log(`Generated ${target} for ${[...patches.keys()].join(", ")}.`);
}

if (process.argv[1] && import.meta.url === pathToFileURL(resolve(process.argv[1])).href) {
  main().catch((error) => { console.error(`Allowlist generation failed: ${error.message}`); process.exitCode = 1; });
}
