export function legendaryCanonicalizer(items, legendaryIds) {
  if (!(legendaryIds instanceof Set)) throw new TypeError("Legendary IDs must be supplied as a Set.");
  for (const id of legendaryIds) {
    if (!Number.isSafeInteger(id) || id <= 0 || !items[String(id)]) {
      throw new Error(`Invalid legendary catalog item: ${id}.`);
    }
  }
  const cache = new Map();
  const resolve = (id, visited = new Set()) => {
    if (cache.has(id)) return cache.get(id);
    if (visited.has(id)) throw new Error(`Cyclic item transformation involving ${id}.`);
    const item = items[String(id)];
    if (!item) return undefined;
    visited.add(id);
    let source = item.specialRecipe;
    if (!Number.isSafeInteger(source) && item.gold?.base === 0 && item.from?.length === 1) {
      source = Number(item.from[0]);
    }
    if (Number.isSafeInteger(source) && source > 0) {
      const canonical = resolve(source, visited);
      if (canonical === undefined) return undefined;
      if (canonical !== null) {
        cache.set(id, canonical);
        return canonical;
      }
    }
    const canonical = legendaryIds.has(id) ? id : null;
    cache.set(id, canonical);
    return canonical;
  };
  return (id) => resolve(id);
}

const supportUpgradeIds = new Set([3869, 3870, 3871, 3876, 3877]);
const trinketIds = new Set([3340, 3363, 3364]);
const immediateElixirs = new Set([2138, 2139, 2140]);

export function replayLegendaryBuilds(rows, canonicalize,
  { consumables = new Set(), trinkets = trinketIds, stackLimits = {} } = {}) {
  if (!Array.isArray(rows) || !Array.isArray(rows[0]?.participants)) {
    throw new Error("Timeline is missing participants.");
  }
  const players = new Map(rows[0].participants.map((player) => [player.participantId, {
    purchases: [], activeBag: [], supportUpgrades: [], unresolvedUndos: 0, unknownItemIds: new Set(),
    unmatchedRemovals: 0, unmatchedRemovalIds: [], unmatchedRemovalTimes: [], unmatchedLegendarySales: 0, capacityExceeded: false,
    bagCapacityExceeded: false, maxBagSlots: 0, bagFrames: [],
  }]));
  const events = [];
  let sentinelPurchases = 0;
  for (let frameIndex = 0; frameIndex < rows.length; frameIndex++) {
    if (!Array.isArray(rows[frameIndex].events)) throw new Error("Timeline frame is missing events.");
    for (const event of rows[frameIndex].events) {
      if (!["ITEM_PURCHASED", "ITEM_SOLD", "ITEM_DESTROYED", "ITEM_UNDO"].includes(event.type)) continue;
      if (!players.has(event.participantId)) {
        if (event.type === "ITEM_PURCHASED") sentinelPurchases++;
        continue;
      }
      if (!Number.isSafeInteger(event.timestamp) || event.timestamp < 0) {
        throw new Error("Item event is missing a valid timestamp.");
      }
      events.push({ event, frameIndex, order: events.length });
    }
  }
  events.sort((a, b) => a.event.timestamp - b.event.timestamp || a.order - b.order);
  const playerEvents = new Map([...players.keys()].map((id) => [id, []]));
  for (const item of events) playerEvents.get(item.event.participantId).push(item.event);
  const immediatelyConsumed = new Set();
  for (const sequence of playerEvents.values()) {
    for (let i = 0; i + 1 < sequence.length; i++) {
      const event = sequence[i], next = sequence[i + 1];
      if (event.type === "ITEM_DESTROYED" && immediateElixirs.has(event.itemId) &&
          next.type === "ITEM_PURCHASED" && next.itemId === event.itemId && next.timestamp === event.timestamp) {
        immediatelyConsumed.add(event); immediatelyConsumed.add(next); i++;
      }
    }
  }
  const checkBagCapacity = (frameIndex) => {
    for (const state of players.values()) {
      const counts = new Map();
      for (const entry of state.activeBag) {
        if (trinkets.has(entry.rawItemId)) continue;
        counts.set(entry.rawItemId, (counts.get(entry.rawItemId) || 0) + 1);
      }
      let slots = 0;
      for (const [id, count] of counts) slots += id === 0 ? count : Math.ceil(count / (stackLimits[id] || 1));
      state.maxBagSlots = Math.max(state.maxBagSlots, slots);
      if (slots > 6) state.bagCapacityExceeded = true;
      state.bagFrames.push({ timestamp: rows[frameIndex].timestamp, slots });
    }
  };
  let lastFrameIndex;
  for (let eventIndex = 0; eventIndex < events.length; eventIndex++) {
    const { event, frameIndex } = events[eventIndex];
    if (lastFrameIndex !== undefined && lastFrameIndex !== frameIndex) {
      if (frameIndex < lastFrameIndex) throw new Error("Item events cross timeline frame chronology.");
      for (let frame = lastFrameIndex; frame < frameIndex; frame++) checkBagCapacity(frame);
    }
    lastFrameIndex = frameIndex;
    if (immediatelyConsumed.has(event)) continue;
    const player = players.get(event.participantId);
    const classify = (id) => {
      if (!Number.isSafeInteger(id) || id <= 0) throw new Error("Item event has an invalid item ID.");
      const canonical = canonicalize(id);
      if (canonical === undefined) player.unknownItemIds.add(id);
      return canonical;
    };
    const matches = (entry, id, canonical) => entry.rawItemId === id ||
      (canonical !== null && canonical !== undefined && entry.itemId === canonical);
    const removeFromBag = (id, canonical, ignoreMissing = false) => {
      const index = player.activeBag.findIndex((entry) => matches(entry, id, canonical));
      if (index < 0) {
        if (!ignoreMissing) {
          player.unmatchedRemovals++; player.unmatchedRemovalIds.push(id); player.unmatchedRemovalTimes.push(event.timestamp);
        }
      }
      else player.activeBag.splice(index, 1);
    };
    if (event.type === "ITEM_PURCHASED") {
      const itemId = classify(event.itemId);
      let separateSupportPurchase = false;
      if (supportUpgradeIds.has(event.itemId)) {
        let upgrade = player.supportUpgrades.findLast((entry) =>
          entry.active && entry.itemId === null && entry.evolvedAt === event.timestamp);
        if (itemId === null) {
          if (!upgrade) {
            upgrade = { itemId: event.itemId, evolvedAt: event.timestamp, active: true, soldAt: null };
            player.supportUpgrades.push(upgrade);
            player.activeBag.push({ rawItemId: 0, itemId: null, supportUpgrade: upgrade });
          }
          upgrade.itemId = event.itemId;
          upgrade.purchaseObserved = true;
          separateSupportPurchase = true;
        } else if (upgrade) {
          upgrade.active = false;
          upgrade.itemId = event.itemId;
          upgrade.purchaseObserved = true;
          const index = player.activeBag.findIndex((entry) => entry.supportUpgrade === upgrade);
          if (index >= 0) player.activeBag.splice(index, 1);
        }
      }
      const transformation = itemId != null && itemId !== event.itemId &&
        player.purchases.some((entry) => !entry.undone && entry.active && entry.itemId === itemId);
      if (transformation) {
        const index = player.activeBag.findIndex((entry) => entry.itemId === itemId);
        if (index >= 0) player.activeBag.splice(index, 1);
      }
      if (!separateSupportPurchase) player.activeBag.push({ rawItemId: event.itemId, itemId });
      if (itemId != null && !transformation) {
        player.purchases.push({
          itemId, rawItemId: event.itemId, timestamp: event.timestamp, purchasedAt: event.timestamp,
          soldAt: null, active: true, frameIndex, undone: false,
          hasPreviousFrame: frameIndex > 0 && rows[frameIndex - 1].timestamp < event.timestamp,
        });
      }
    } else if (event.type === "ITEM_SOLD" || event.type === "ITEM_DESTROYED") {
      const canonical = classify(event.itemId);
      const purchase = event.type === "ITEM_SOLD" && canonical != null ?
        player.purchases.find((entry) => !entry.undone && entry.active && matches(entry, event.itemId, canonical)) : null;
      const candidates = event.type === "ITEM_SOLD" && !purchase && supportUpgradeIds.has(event.itemId) ?
        player.supportUpgrades.filter((entry) => !entry.undone && entry.active && (entry.itemId === null || entry.itemId === event.itemId)) : [];
      if (candidates.length === 1) {
        const upgrade = candidates[0];
        upgrade.itemId = event.itemId;
        upgrade.active = false;
        upgrade.soldAt = event.timestamp;
        const index = player.activeBag.findIndex((entry) => entry.supportUpgrade === upgrade);
        if (index < 0) {
          player.unmatchedRemovals++; player.unmatchedRemovalIds.push(event.itemId);
          player.unmatchedRemovalTimes.push(event.timestamp);
        }
        else player.activeBag.splice(index, 1);
      } else {
        removeFromBag(event.itemId, canonical, event.type === "ITEM_DESTROYED" &&
          (trinketIds.has(event.itemId) || consumables.has(event.itemId)));
      }
      if (event.type === "ITEM_SOLD" && canonical != null && candidates.length !== 1) {
        if (purchase) { purchase.active = false; purchase.soldAt = event.timestamp; }
        else player.unmatchedLegendarySales++;
      }
      if (event.type === "ITEM_DESTROYED" && (event.itemId === 3865 || event.itemId === 3866)) {
        const next = event.itemId + 1;
        player.activeBag.push({ rawItemId: next, itemId: classify(next) });
      } else if (event.type === "ITEM_DESTROYED" && event.itemId === 3867) {
        const upgrade = { itemId: null, evolvedAt: event.timestamp, active: true, soldAt: null };
        player.supportUpgrades.push(upgrade);
        player.activeBag.push({ rawItemId: 0, itemId: null, supportUpgrade: upgrade });
      }
    } else if (event.type === "ITEM_UNDO") {
      const before = event.beforeId ?? 0;
      const after = event.afterId ?? 0;
      if (!Number.isSafeInteger(before) || before < 0 || !Number.isSafeInteger(after) || after < 0) {
        throw new Error("Item undo has an invalid item ID.");
      }
      if (!before && !after) {
        player.unresolvedUndos++;
      }
      if (before) {
        const canonical = classify(before);
        const upgrade = supportUpgradeIds.has(before) && canonical === null ?
          player.supportUpgrades.findLast((entry) => !entry.undone && entry.active &&
            entry.purchaseObserved && entry.itemId === before) : null;
        if (upgrade) {
          upgrade.active = false;
          upgrade.undone = true;
          const index = player.activeBag.findIndex((entry) => entry.supportUpgrade === upgrade);
          if (index < 0) { player.unmatchedRemovals++; player.unmatchedRemovalIds.push(before); player.unmatchedRemovalTimes.push(event.timestamp); }
          else player.activeBag.splice(index, 1);
        } else removeFromBag(before, canonical);
        if (canonical != null) {
          const previous = player.purchases.findLast((entry) => !entry.undone && entry.active && matches(entry, before, canonical));
          if (previous) previous.undone = true;
          else player.unresolvedUndos++;
        }
      }
      if (after) {
        const canonical = classify(after);
        const sale = canonical != null ?
          player.purchases.findLast((entry) => !entry.undone && !entry.active && matches(entry, after, canonical)) : null;
        const upgrade = !sale && supportUpgradeIds.has(after) ?
          player.supportUpgrades.findLast((entry) => !entry.undone && !entry.active && entry.itemId === after) : null;
        if (upgrade) {
          upgrade.active = true; upgrade.soldAt = null;
          player.activeBag.push({ rawItemId: 0, itemId: null, supportUpgrade: upgrade });
        } else {
          player.activeBag.push({ rawItemId: after, itemId: canonical });
        }
        if (canonical != null && !upgrade) {
          if (sale) { sale.active = true; sale.soldAt = null; }
          else player.unresolvedUndos++;
        }
      }
    }
    const activeUpgrades = player.supportUpgrades.filter((entry) => entry.active &&
      (entry.itemId !== null ? canonicalize(entry.itemId) != null :
        [...supportUpgradeIds].every((id) => canonicalize(id) != null))).length;
    if (player.purchases.filter((entry) => !entry.undone && entry.active).length + activeUpgrades > 6) player.capacityExceeded = true;
  }
  if (lastFrameIndex !== undefined) {
    for (let frame = lastFrameIndex; frame < rows.length; frame++) checkBagCapacity(frame);
  }
  return {
    sentinelPurchases,
    players: new Map([...players].map(([id, player]) => [id, {
      purchases: player.purchases.filter((purchase) => !purchase.undone && purchase.itemId != null),
      unresolvedUndos: player.unresolvedUndos, unknownItemIds: [...player.unknownItemIds],
      activeBag: player.activeBag, unmatchedRemovals: player.unmatchedRemovals,
      unmatchedRemovalIds: player.unmatchedRemovalIds, unmatchedRemovalTimes: player.unmatchedRemovalTimes,
      supportUpgrades: player.supportUpgrades,
      unmatchedLegendarySales: player.unmatchedLegendarySales, capacityExceeded: player.capacityExceeded,
      bagCapacityExceeded: player.bagCapacityExceeded, maxBagSlots: player.maxBagSlots,
      soldBagCapacityExceeded: player.purchases.some((purchase) => !purchase.undone && purchase.soldAt !== null &&
        player.bagFrames.some((frame) => frame.timestamp >= purchase.purchasedAt && frame.timestamp <= purchase.soldAt && frame.slots > 6)),
    }])),
  };
}

export function validateLegendaryHistory(player, finalItems, canonicalize) {
  const failures = [];
  if (player.purchases.some((entry) => entry.soldAt !== null && entry.soldAt < entry.purchasedAt)) failures.push("soldBeforePurchase");
  if (player.capacityExceeded) failures.push("capacityExceeded");
  return [...failures, ...validateActiveLegendaryInventory(player, finalItems, canonicalize)];
}

export function validateActiveLegendaryInventory(player, finalItems, canonicalize) {
  const failures = [];
  if (player.unknownItemIds.length) failures.push("unknownItemMetadata");
  if (finalItems === undefined) failures.push("missingFinalInventory");
  else {
    const difference = finalLegendaryDifference(player, finalItems, canonicalize);
    if (difference.unknown.length) failures.push("unknownFinalItemMetadata");
    if (difference.unresolvedSupport) failures.push("supportEvolutionUnresolved");
    if (difference.missing.length || difference.extra.length) failures.push("finalInventoryMismatch");
  }
  return [...new Set(failures)];
}

export function validateSoldItemTimeline(player) {
  const failures = [];
  if (player.purchases.some((entry) => entry.soldAt !== null && entry.soldAt < entry.purchasedAt)) failures.push("soldBeforePurchase");
  if (player.capacityExceeded) failures.push("legendaryCapacityExceeded");
  if (player.soldBagCapacityExceeded) failures.push("simulatedBagCapacityExceeded");
  if (player.unmatchedLegendarySales) failures.push("unmatchedLegendarySale");
  if (player.unresolvedUndos) failures.push("unresolvedUndo");
  if (player.purchases.some((entry) => entry.soldAt !== null &&
    player.unmatchedRemovalTimes.some((timestamp) => timestamp <= entry.soldAt))) failures.push("incompleteBagEvidence");
  return failures;
}

export function finalLegendaryDifference(player, finalItems, canonicalize) {
  if (!Array.isArray(finalItems) || finalItems.length !== 7 ||
      finalItems.some((id) => !Number.isSafeInteger(id) || id < 0)) throw new Error("Invalid final inventory.");
  const counts = new Map(), unknown = [];
  const availableSupport = finalItems.slice(0, 6).filter((id) => supportUpgradeIds.has(id));
  const upgrades = (player.supportUpgrades || []).filter((entry) => entry.active);
  for (const entry of [...player.purchases.filter((purchase) => purchase.active), ...upgrades]) {
    const index = availableSupport.indexOf(entry.itemId);
    if (index >= 0) availableSupport.splice(index, 1);
  }
  const pending = upgrades.filter((entry) => entry.itemId === null);
  const inferred = pending.length === 1 && availableSupport.length === 1 ? availableSupport[0] : null;
  const unresolvedSupport = pending.length > 0 && inferred === null;
  for (const id of finalItems.slice(0, 6)) {
    if (!id) continue;
    const canonical = canonicalize(id);
    if (canonical === undefined) unknown.push(id);
    else if (canonical !== null) counts.set(canonical, (counts.get(canonical) || 0) + 1);
  }
  for (const entry of player.purchases) {
    if (entry.active) counts.set(entry.itemId, (counts.get(entry.itemId) || 0) - 1);
  }
  for (const entry of upgrades) {
    const id = entry.itemId ?? inferred;
    if (id === null) continue;
    const canonical = canonicalize(id);
    if (canonical === undefined) unknown.push(id);
    else if (canonical !== null) counts.set(canonical, (counts.get(canonical) || 0) - 1);
  }
  return {
    missing: [...counts].flatMap(([id, count]) => Array(Math.max(0, count)).fill(id)),
    extra: [...counts].flatMap(([id, count]) => Array(Math.max(0, -count)).fill(id)),
    unknown, unresolvedSupport, inferredSupportUpgrade: inferred,
  };
}

export function accumulateLegendaryBuild(buckets, purchases) {
  const names = ["1st Item", "2nd Item", "3rd Item"];
  const increment = (name, id) => {
    const bucket = buckets[name] ||= {};
    bucket[id] = (bucket[id] || 0) + 1;
  };
  for (let index = 0; index < Math.min(3, purchases.length); index++) {
    increment(names[index], purchases[index].itemId);
  }
  for (const id of new Set(purchases.slice(3).map((purchase) => purchase.itemId))) {
    increment("4+ Items", id);
  }
}

export function auditFinalLegendaryItems(purchases, finalItems, canonicalize) {
  const purchased = new Map();
  for (const purchase of purchases) purchased.set(purchase.itemId, (purchased.get(purchase.itemId) || 0) + 1);
  let retained = 0, unmatched = 0, unknown = 0;
  for (const id of finalItems) {
    if (id === 0) continue;
    if (!Number.isSafeInteger(id) || id < 0) throw new Error("Invalid final item ID.");
    const itemId = canonicalize(id);
    if (itemId === undefined) { unknown++; continue; }
    if (itemId === null) continue;
    retained++;
    const available = purchased.get(itemId) || 0;
    if (available) purchased.set(itemId, available - 1);
    else unmatched++;
  }
  return { retained, unmatched, unknown };
}
