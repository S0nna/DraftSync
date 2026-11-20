export interface ExtractedSnapshot {
  schemaVersion: number;
  matchId: string;
  patch: string;
  timestamp: number;
  participants: Array<{
    participantId: number;
    championId: number;
    teamId: number;
    win: boolean;
    role: string;
  }>;
  players: Array<{
    participantId: number;
    totalGold: number;
    currentGold: number;
    level: number;
    xp: number;
    minionsKilled: number;
    jungleMinionsKilled: number;
  }>;
  events: Array<Record<string, string | number | number[]>>;
}

export function extractSnapshots(match: unknown, timeline: unknown): ExtractedSnapshot[];
