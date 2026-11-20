const trackedEvents = new Set([
  "ITEM_PURCHASED", "ITEM_SOLD", "ITEM_UNDO", "ITEM_DESTROYED",
  "CHAMPION_KILL", "ELITE_MONSTER_KILL", "BUILDING_KILL", "SKILL_LEVEL_UP",
]);
const numericEventFields = [
  "timestamp", "participantId", "itemId", "beforeId", "afterId",
  "killerId", "killerTeamId", "victimId", "teamId", "buildingTeam", "skillSlot",
];
const textEventFields = ["type", "monsterType", "monsterSubType", "buildingType", "laneType", "levelUpType"];

function requireInteger(value, name) {
  if (!Number.isSafeInteger(value) || value < 0) {
    throw new Error(`Invalid ${name} in Riot match data.`);
  }
  return value;
}

function patchOf(version) {
  if (typeof version !== "string" || !/^\d+\.\d+(?:\.|$)/.test(version)) {
    throw new Error("Match is missing a valid game version.");
  }
  return version.split(".").slice(0, 2).join(".");
}

export function extractSnapshots(match, timeline) {
  const info = match?.info;
  const timelineInfo = timeline?.info;
  const matchId = match?.metadata?.matchId;
  if (typeof matchId !== "string" || !matchId ||
      timeline?.metadata?.matchId !== matchId) {
    throw new Error("Match and timeline IDs are missing or do not match.");
  }
  if (info?.queueId !== 420) throw new Error("Match is not ranked solo/duo queue 420.");
  if (!Array.isArray(info.participants) || info.participants.length !== 10 ||
      !Array.isArray(timelineInfo?.frames)) {
    throw new Error("Match or timeline is missing participants or frames.");
  }
  const patch = patchOf(info.gameVersion);
  const participants = info.participants.map((player) => {
    const participantId = requireInteger(player.participantId, "participant ID");
    const championId = requireInteger(player.championId, "champion ID");
    const teamId = requireInteger(player.teamId, "team ID");
    if (participantId < 1 || participantId > 10 || championId === 0 ||
        ![100, 200].includes(teamId) || typeof player.win !== "boolean") {
      throw new Error("Match contains invalid participant or outcome data.");
    }
    const result = {
      participantId, championId, teamId, win: player.win,
      role: typeof player.teamPosition === "string" ? player.teamPosition : "",
    };
    if (player.finalItems !== undefined) {
      if (!Array.isArray(player.finalItems) || player.finalItems.length !== 7) {
        throw new Error("Match contains invalid final inventory.");
      }
      result.finalItems = player.finalItems.map((item) => requireInteger(item, "final item ID"));
    }
    return result;
  });
  if (new Set(participants.map((player) => player.participantId)).size !== 10) {
    throw new Error("Match contains duplicate participant IDs.");
  }
  const teams = [100, 200].map((id) => participants.filter((player) => player.teamId === id));
  if (teams.some((team) => team.length !== 5 || team.some((player) => player.win !== team[0].win)) ||
      teams[0][0].win === teams[1][0].win) {
    throw new Error("Match contains inconsistent team outcomes.");
  }

  const snapshots = [];
  let lastTimestamp = -1;
  for (const frame of timelineInfo.frames) {
    const timestamp = requireInteger(frame?.timestamp, "frame timestamp");
    if (timestamp <= lastTimestamp) throw new Error("Timeline frames are not ordered.");
    lastTimestamp = timestamp;
    if (!Array.isArray(frame.events) || !frame.participantFrames ||
        typeof frame.participantFrames !== "object") {
      throw new Error("Timeline frame is missing events or participant states.");
    }
    const players = participants.map(({ participantId }) => {
      const state = frame.participantFrames[String(participantId)];
      if (!state) throw new Error("Timeline frame is missing a participant state.");
      return {
        participantId,
        totalGold: requireInteger(state.totalGold, "total gold"),
        currentGold: requireInteger(state.currentGold, "current gold"),
        level: requireInteger(state.level, "level"),
        xp: requireInteger(state.xp, "experience"),
        minionsKilled: requireInteger(state.minionsKilled, "minions killed"),
        jungleMinionsKilled: requireInteger(state.jungleMinionsKilled, "jungle minions killed"),
      };
    });
    const events = frame.events.filter((event) => trackedEvents.has(event.type)).map((event) => {
      const eventTime = requireInteger(event.timestamp, "event timestamp");
      if (eventTime > timestamp) throw new Error("Timeline event occurs after its frame.");
      const result = {};
      for (const field of numericEventFields) {
        if (event[field] != null) result[field] = requireInteger(event[field], `event ${field}`);
      }
      for (const field of textEventFields) {
        if (typeof event[field] === "string") result[field] = event[field];
      }
      if (Array.isArray(event.assistingParticipantIds)) {
        result.assistingParticipantIds = event.assistingParticipantIds.map(
          (id) => requireInteger(id, "assisting participant ID"),
        );
      }
      return result;
    });
    snapshots.push({ schemaVersion: 1, matchId, patch, timestamp, participants, players, events });
  }
  if (!snapshots.length) throw new Error("Timeline contains no frames.");
  return snapshots;
}
