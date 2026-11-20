import { test } from "node:test";
import assert from "node:assert/strict";
import { participantDigest, validateParticipantPairing } from "../participant-pairing.mjs";

test("pairs timeline participants by PUUID and ID rather than array position", () => {
  const players = Array.from({ length: 10 }, (_, index) => ({ participantId: index + 1, puuid: `player-${index}` }));
  const details = { info: { participants: players.map((player) =>
    ({ participantId: player.participantId, participantDigest: participantDigest(player.puuid) })) } };
  const timeline = { info: { participants: [...players].reverse() } };
  assert.doesNotThrow(() => validateParticipantPairing(details, timeline));
  timeline.info.participants[0] = { ...timeline.info.participants[0], puuid: "wrong-player" };
  assert.throws(() => validateParticipantPairing(details, timeline), /identities do not match/);
  delete details.info.participants[0].participantDigest;
  assert.throws(() => validateParticipantPairing(details, timeline), /checkpoint is missing or invalid/);
});
