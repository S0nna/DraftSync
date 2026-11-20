import { appendFileSync } from "node:fs";

function log(event) {
  appendFileSync(process.env.FAKE_COLLECTOR_LOG, `${event}\n`);
}

const participants = Array.from({ length: 10 }, (_, index) => ({
  participantId: index + 1,
  championId: index + 10,
  teamId: index < 5 ? 100 : 200,
  win: index < 5,
  teamPosition: "MIDDLE",
  item0: 3078,
  item6: 3340,
  puuid: `private-fixture-puuid-${index}`,
}));
const participantFrames = Object.fromEntries(participants.map(({ participantId }) => [
  participantId,
  { totalGold: 1000, currentGold: 100, level: 2, xp: 300, minionsKilled: 10, jungleMinionsKilled: 0 },
]));
const matchId = process.env.FAKE_MATCH_ID || "EUW1_123";
const seedPlatform = process.env.FAKE_SEED_PLATFORM;
const seedRegion = { NA1: "AMERICAS", EUW1: "EUROPE", KR: "ASIA" }[seedPlatform || "EUW1"];
export const Constants = { Queues: { RANKED_SOLO_5x5: "RANKED_SOLO_5x5" } };
export class LolApi {
  constructor() {
    const league = async (_queue, platform) => {
      if (process.env.FAKE_AUTH_FAILURE === "1") throw Object.assign(new Error("unauthorized"), { status: 401 });
      return { response: { entries: !seedPlatform || platform === seedPlatform ?
        [{ puuid: "fixture-seed" }] : [] } };
    };
    this.League = {
      entries: async () => ({ response: [] }),
      getChallengerLeaguesByQueue: league,
      getGrandMasterLeagueByQueue: league,
      getMasterLeagueByQueue: league,
    };
    this.MatchV5 = {
      list: async (_puuid, region) => {
        log("list"); log(`region:${region}`);
        return { response: region === seedRegion ? [matchId] : [] };
      },
      get: async (id, region) => {
        log("detail");
        log(`detail-region:${region}`);
        return { response: { metadata: { matchId: id }, info: { queueId: 420, gameVersion: "16.20.1", participants } } };
      },
      timeline: async (id, region) => {
        log("timeline");
        log(`timeline-region:${region}`);
        if (process.env.FAKE_FAIL_TIMELINE === "1") throw Object.assign(new Error("offline"), { status: 503 });
        return { response: { metadata: { matchId: id }, info: { participants: participants.map(({ participantId, puuid }) => ({ participantId, puuid })), frames: [
          { timestamp: 60000, participantFrames, events: [{ type: "ITEM_PURCHASED", timestamp: 50000, participantId: 1, itemId: 3001 }] },
        ] } } };
      },
    };
  }
}
