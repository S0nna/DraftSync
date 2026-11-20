export type Role = "TOP" | "JUNGLE" | "MIDDLE" | "BOTTOM" | "UTILITY";
export type Tier = "S" | "A" | "B" | "C";

export interface Champion {
  id: string;
  name: string;
  title: string;
  tags: string[];
  iconPath: string;
}

export interface DataDragonSync {
  version: string;
  champions: Champion[];
  fromCache: boolean;
  warning: string | null;
}

export interface PoolEntry {
  championId: string;
  role: Role;
  tier: Tier;
  weight: number;
}

export interface DraftTeam {
  myTeam: DraftPlayer[];
  theirTeam: DraftPlayer[];
  bans: number[];
  phase: string | null;
  assignedRole: Role | null;
}

export interface ClientSnapshot {
  gameflowPhase: string;
  draft: DraftTeam | null;
}

export interface DraftPlayer {
  cellId: number;
  championId: number | null;
  status: "empty" | "hover" | "locked" | "selected";
  isLocalPlayer: boolean;
}

export interface ChampionBaseline {
  championId: string;
  games: number;
  wins: number;
  winRate: number;
}

export interface PairStat {
  championId: string;
  otherChampionId: string;
  games: number;
  wins: number;
  delta: number;
}

export interface AnalyticsSnapshot {
  patch: string | null;
  matchesAnalyzed: number;
  baselines: ChampionBaseline[];
  matchups: PairStat[];
  synergies: PairStat[];
}

export interface CacheSummary {
  patch: string | null;
  previousPatch: string | null;
  matchCount: number;
  championCount: number;
}

export interface IngestResult {
  patch: string;
  discovered: number;
  ingested: number;
  skipped: number;
  excluded: number;
}

export interface RecommendationInput {
  championId: string;
  allyIds: number[];
  enemyIds: number[];
  stats: Pick<AnalyticsSnapshot, "matchups" | "synergies">;
  poolWeight: number;
  tags: string[];
  allyTags: string[][];
}
