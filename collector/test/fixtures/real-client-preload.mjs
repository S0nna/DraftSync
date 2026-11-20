import { appendFileSync } from "node:fs";

const participants = Array.from({ length: 10 }, (_, index) => ({
  participantId: index + 1, championId: index + 10, teamId: index < 5 ? 100 : 200,
  win: index < 5, teamPosition: "MIDDLE", puuid: `private-fixture-puuid-${index}`,
}));
const participantFrames = Object.fromEntries(participants.map(({ participantId }) => [
  participantId,
  { totalGold: 1000, currentGold: 100, level: 2, xp: 300, minionsKilled: 10, jungleMinionsKilled: 0 },
]));
globalThis.fetch = async (input) => {
  const url = new URL(String(input));
  if (url.hostname === "ddragon.leagueoflegends.com") {
    return new Response(JSON.stringify(["16.20.1", "16.19.1"]));
  }
  appendFileSync(process.env.FAKE_COLLECTOR_LOG, `${url.hostname}${url.pathname}${url.search}\n`);
  let data;
  if (url.pathname.includes("/challengerleagues/")) data = { entries: url.hostname.startsWith("euw1.") ? [{ puuid: "fixture-seed" }] : [] };
  else if (url.pathname.includes("/entries/")) data = [];
  else if (url.pathname.endsWith("/ids")) data = ["EUW1_123"];
  else if (url.pathname.endsWith("/timeline")) data = {
    metadata: { matchId: "EUW1_123" },
    info: { participants: participants.map(({ participantId, puuid }) => ({ participantId, puuid })),
      frames: [{ timestamp: 60000, participantFrames, events: [] }] },
  };
  else if (url.pathname.endsWith("/EUW1_123")) data = {
    metadata: { matchId: "EUW1_123" },
    info: { queueId: 420, gameVersion: "16.20.1", participants },
  };
  else return new Response("unexpected test request", { status: 404 });
  return new Response(JSON.stringify(data), { status: 200, headers: { "content-type": "application/json" } });
};
