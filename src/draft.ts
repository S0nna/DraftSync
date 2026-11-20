import type { ClientSnapshot, DraftPlayer, DraftTeam } from "./types";

const clearedPhases = new Set([
  "EndOfGame", "Lobby", "None", "Matchmaking", "ReadyCheck",
  "CheckedIntoTournament", "FailedToLaunch", "TerminatedInError",
]);

export function updateDraft(previous: DraftTeam | null, snapshot: ClientSnapshot): DraftTeam | null {
  if (clearedPhases.has(snapshot.gameflowPhase)) return null;
  if (snapshot.gameflowPhase === "GameStart" && snapshot.draft && previous) {
    const mergePlayers = (players: DraftPlayer[], oldPlayers: DraftPlayer[]) => {
      const merged = players.map((player) => {
        const old = oldPlayers.find((entry) => entry.cellId === player.cellId);
        return player.championId === null && old?.championId != null
          ? { ...player, championId: old.championId, status: old.status }
          : player;
      });
      return [...merged, ...oldPlayers.filter((old) => !players.some((player) => player.cellId === old.cellId))].slice(0, 5);
    };
    return {
      ...snapshot.draft,
      myTeam: mergePlayers(snapshot.draft.myTeam, previous.myTeam),
      theirTeam: mergePlayers(snapshot.draft.theirTeam, previous.theirTeam),
      bans: snapshot.draft.bans.length ? snapshot.draft.bans : previous.bans,
      assignedRole: snapshot.draft.assignedRole ?? previous.assignedRole,
    };
  }
  return snapshot.draft ?? previous;
}

export interface DraftSlot {
  key: string;
  championId: number | null;
  status: DraftPlayer["status"] | "manual";
  isLocalPlayer: boolean;
}

export function makeDraftSlots(players: DraftPlayer[], manualIds: number[]): DraftSlot[] {
  const slots: DraftSlot[] = players.slice(0, 5).map((player) => ({
    key: `cell-${player.cellId}`,
    championId: player.championId,
    status: player.status,
    isLocalPlayer: player.isLocalPlayer,
  }));
  while (slots.length < 5) {
    slots.push({ key: `empty-${slots.length}`, championId: null, status: "empty", isLocalPlayer: false });
  }
  const occupied = new Set(slots.flatMap((slot) => slot.championId === null ? [] : [slot.championId]));
  for (const id of manualIds) {
    if (occupied.has(id)) continue;
    const emptyIndex = slots.findIndex((slot) => slot.championId === null);
    if (emptyIndex === -1) break;
    slots[emptyIndex] = { ...slots[emptyIndex], championId: id, status: "manual" };
    occupied.add(id);
  }
  return slots;
}

export function recommendationIds(slots: DraftSlot[], excludeLocalHover: boolean): number[] {
  return slots.flatMap((slot) =>
    slot.championId !== null && !(excludeLocalHover && slot.isLocalPlayer && slot.status !== "locked")
      ? [slot.championId]
      : [],
  );
}
