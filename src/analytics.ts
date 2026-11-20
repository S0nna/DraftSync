import type { PairStat, RecommendationInput } from "./types";

export const BAYES_PRIOR_WEIGHT = 12;

export function smoothWinRate(
  wins: number,
  games: number,
  prior = 0.5,
  priorWeight = BAYES_PRIOR_WEIGHT,
): number {
  if (!Number.isFinite(wins) || !Number.isFinite(games) || games < 0 || wins < 0 || wins > games) {
    throw new RangeError("Wins and games must be finite values with 0 <= wins <= games.");
  }
  if (!Number.isFinite(prior) || prior < 0 || prior > 1 || !Number.isFinite(priorWeight) || priorWeight <= 0) {
    throw new RangeError("The prior must be between 0 and 1 and prior weight must be positive.");
  }
  return (wins + prior * priorWeight) / (games + priorWeight);
}

export function pairEvidence(rows: PairStat[], championId: number, otherId: number, invertReverse: boolean): { delta: number; games: number } | null {
  const direct = rows.find(
    (row) => row.championId === String(championId) && row.otherChampionId === String(otherId),
  );
  if (direct) return { delta: direct.delta * (direct.games / (direct.games + BAYES_PRIOR_WEIGHT)), games: direct.games };

  const reverse = rows.find(
    (row) => row.championId === String(otherId) && row.otherChampionId === String(championId),
  );
  if (reverse) {
    const direction = invertReverse ? -1 : 1;
    return { delta: direction * reverse.delta * (reverse.games / (reverse.games + BAYES_PRIOR_WEIGHT)), games: reverse.games };
  }
  return null;
}

export function recommendationBreakdown(input: RecommendationInput) {
  const matchup = input.enemyIds.reduce(
    (total, enemyId) =>
      total + (pairEvidence(input.stats.matchups, Number(input.championId), enemyId, true)?.delta ?? 0),
    0,
  );
  const synergy = input.allyIds.reduce(
    (total, allyId) =>
      total + (pairEvidence(input.stats.synergies, Number(input.championId), allyId, false)?.delta ?? 0),
    0,
  );
  const tags = new Set(input.tags);
  const allyTags = new Set(input.allyTags.flat());
  const physicalTags = ["Marksman", "Assassin", "Fighter"];
  const hasPhysicalDamage = physicalTags.some((tag) => allyTags.has(tag));
  const addsPhysicalDamage = physicalTags.some((tag) => tags.has(tag));
  const hasFrontline = allyTags.has("Tank") || allyTags.has("Fighter");
  const addsFrontline = tags.has("Tank") || tags.has("Fighter");
  const hasCrowdControl = allyTags.has("Tank") || allyTags.has("Support");
  const addsCrowdControl = tags.has("Tank") || tags.has("Support");
  const compositionBonus =
    (addsFrontline && !hasFrontline ? 0.035 : 0) +
    (addsCrowdControl && !hasCrowdControl ? 0.015 : 0) +
    (addsPhysicalDamage && !hasPhysicalDamage ? 0.02 : 0) +
    (tags.has("Mage") && !allyTags.has("Mage") ? 0.02 : 0);

  const matchupScore = matchup * 0.55;
  const synergyScore = synergy * 0.3;
  const poolScore = (Math.max(0.5, Math.min(input.poolWeight, 1.5)) - 1) * 0.1;
  return {
    matchup: matchupScore,
    synergy: synergyScore,
    composition: compositionBonus,
    pool: poolScore,
    total: matchupScore + synergyScore + compositionBonus + poolScore,
  };
}

export function scoreRecommendation(input: RecommendationInput): number {
  return recommendationBreakdown(input).total;
}

export interface BanRecommendation {
  championId: string;
  score: number;
  games: number;
  poolMatchups: number;
}

export function recommendBans(
  matchups: PairStat[],
  poolChampionIds: string[],
  excludedIds: number[],
): BanRecommendation[] {
  const poolIds = [...new Set(poolChampionIds)];
  const excluded = new Set(excludedIds.map(String));
  const candidates = new Set(matchups.flatMap((row) => [row.championId, row.otherChampionId]));
  return [...candidates]
    .filter((id) => !poolIds.includes(id) && !excluded.has(id))
    .flatMap((championId) => {
      const evidence = poolIds.flatMap((poolId) => {
        const row = pairEvidence(matchups, Number(poolId), Number(championId), true);
        return row ? [row] : [];
      });
      if (evidence.length === 0) return [];
      const score = -evidence.reduce((total, row) => total + row.delta, 0) / evidence.length;
      if (score <= 0) return [];
      return [{
        championId,
        score,
        games: evidence.reduce((total, row) => total + row.games, 0),
        poolMatchups: evidence.length,
      }];
    })
    .sort((a, b) => b.score - a.score || b.games - a.games || a.championId.localeCompare(b.championId));
}
