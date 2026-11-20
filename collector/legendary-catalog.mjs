import { readFileSync } from "node:fs";
import { fileURLToPath } from "node:url";

export function loadLegendaryCatalog() {
  const file = fileURLToPath(new URL("./legendary-allowlist.json", import.meta.url));
  const catalog = JSON.parse(readFileSync(file, "utf8"));
  if (catalog.schemaVersion !== 1 || !catalog.patches || typeof catalog.patches !== "object") {
    throw new Error("Invalid static Legendary catalog.");
  }
  return catalog;
}

export function catalogForPatch(catalog, patch) {
  const data = catalog.patches[patch];
  if (!/^\d+\.\d+$/.test(patch) || !data || typeof data.dataDragonVersion !== "string" ||
      data.dataDragonVersion.split(".").slice(0, 2).join(".") !== patch ||
      !Array.isArray(data.legendary) || !Array.isArray(data.knownItemIds) || !Array.isArray(data.consumableIds) ||
      !Array.isArray(data.trinketIds) || !data.stackLimits || typeof data.stackLimits !== "object" ||
      !data.aliases || typeof data.aliases !== "object" || !Array.isArray(data.supportItemUpgrades)) {
    throw new Error(`Missing or invalid static Legendary catalog for patch ${patch}. Regenerate the allowlist.`);
  }
  const ids = new Set(data.legendary.map((item) => item.id));
  const known = new Set(data.knownItemIds);
  const consumables = new Set(data.consumableIds);
  const trinkets = new Set(data.trinketIds);
  if (!ids.size || ids.size !== data.legendary.length || known.size !== data.knownItemIds.length ||
      consumables.size !== data.consumableIds.length || [...consumables].some((id) => !known.has(id)) ||
      trinkets.size !== data.trinketIds.length || [...trinkets].some((id) => !known.has(id)) ||
      Object.entries(data.stackLimits).some(([id, count]) => !known.has(Number(id)) || !Number.isSafeInteger(count) || count < 2) ||
      data.legendary.some((item) => !Number.isSafeInteger(item.id) || item.id <= 0 ||
        typeof item.name !== "string" || !known.has(item.id)) ||
      data.knownItemIds.some((id) => !Number.isSafeInteger(id) || id <= 0)) {
    throw new Error(`Invalid item IDs in static catalog for ${patch}.`);
  }
  for (const [source, target] of Object.entries(data.aliases)) {
    if (!known.has(Number(source)) || !ids.has(target) || ids.has(Number(source))) {
      throw new Error(`Invalid item alias in static catalog for ${patch}.`);
    }
  }
  return {
    ...data,
    ids,
    consumables,
    trinkets,
    canonicalize(id) {
      if (!known.has(id)) return undefined;
      if (ids.has(id)) return id;
      return data.aliases[id] ?? null;
    },
  };
}
