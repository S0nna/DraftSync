export const MIN_TWO_PATCH_OBSERVATIONS = 300;
export const MIN_CURRENT_PATCH_OBSERVATIONS = 100;
export const MIN_PICK_RATE = 0.01;

export interface ItemObservations {
  itemId: number;
  currentGames: number;
  currentWins: number;
  previousGames: number;
  previousWins: number;
  previousPatchUnchanged: boolean;
}

export interface ItemEvidence {
  itemId: number;
  currentGames: number;
  previousGames: number;
  pickRate: number;
  previousPatchWeight: number;
  smoothedWinRate: number;
}

export function eligibleItemEvidence(
  items: ItemObservations[],
  currentDecisionCount: number,
  previousDecisionCount: number,
): ItemEvidence[] {
  if (!Number.isSafeInteger(currentDecisionCount) || currentDecisionCount < 0 ||
      !Number.isSafeInteger(previousDecisionCount) || previousDecisionCount < 0) {
    throw new RangeError("Decision counts must be non-negative integers.");
  }
  const totalDecisions = currentDecisionCount + previousDecisionCount;
  const ids = new Set<number>();
  return items.flatMap((item) => {
    const { itemId, currentGames, currentWins, previousGames, previousWins } = item;
    if (!Number.isSafeInteger(itemId) || itemId <= 0 || ids.has(itemId) ||
        ![currentGames, currentWins, previousGames, previousWins].every(
          (count) => Number.isSafeInteger(count) && count >= 0,
        ) ||
        currentWins > currentGames || previousWins > previousGames ||
        currentGames > currentDecisionCount || previousGames > previousDecisionCount) {
      throw new RangeError("Item observations must have unique item IDs and valid counts.");
    }
    ids.add(itemId);
    const pickRate = totalDecisions ? (currentGames + previousGames) / totalDecisions : 0;
    if (currentGames < MIN_CURRENT_PATCH_OBSERVATIONS ||
        currentGames + previousGames < MIN_TWO_PATCH_OBSERVATIONS ||
        pickRate < MIN_PICK_RATE) return [];
    const previousPatchWeight = item.previousPatchUnchanged ? 1 : 0.5;
    const weightedGames = currentGames + previousPatchWeight * previousGames;
    const weightedWins = currentWins + previousPatchWeight * previousWins;
    return [{
      itemId,
      currentGames,
      previousGames,
      pickRate,
      previousPatchWeight,
      smoothedWinRate: (weightedWins + 6) / (weightedGames + 12),
    }];
  });
}
