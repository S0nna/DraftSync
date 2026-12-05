import { pathToFileURL } from "node:url";

const collector = process.argv[2];
const { extractSnapshots } = await import(pathToFileURL(`${collector}/snapshots.mjs`));
const { participantDigest, validateParticipantPairing } = await import(
  pathToFileURL(`${collector}/participant-pairing.mjs`)
);
let input = "";
for await (const chunk of process.stdin) input += chunk;
const { match, timeline } = JSON.parse(input);
const details = {
  info: {
    participants: match.info.participants.map((player) => ({
      participantId: player.participantId,
      participantDigest: participantDigest(player.puuid),
    })),
  },
};
validateParticipantPairing(details, timeline);
process.stdout.write(JSON.stringify(extractSnapshots(match, timeline)));
