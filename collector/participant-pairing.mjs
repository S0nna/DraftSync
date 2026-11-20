import { createHash } from "node:crypto";

export function participantDigest(puuid) {
  if (typeof puuid !== "string" || !puuid) throw new Error("Match participant is missing a PUUID.");
  return createHash("sha256").update("draftsync-participant-pairing:").update(puuid).digest("hex");
}

export function validateParticipantPairing(details, timeline) {
  const summary = details?.info?.participants;
  const players = timeline?.info?.participants;
  if (!Array.isArray(summary) || summary.length !== 10 || !Array.isArray(players) || players.length !== 10) {
    throw new Error("Cannot pair match and timeline participants: participant lists are missing or incomplete.");
  }
  const byId = new Map(summary.map((player) => [player.participantId, player.participantDigest]));
  if (byId.size !== 10 || new Set(byId.values()).size !== 10 ||
      [...byId.values()].some((digest) => typeof digest !== "string" || !/^[a-f0-9]{64}$/.test(digest))) {
    throw new Error("Cannot pair match and timeline participants: summary identity checkpoint is missing or invalid.");
  }
  const seen = new Set();
  for (const player of players) {
    if (!Number.isSafeInteger(player.participantId) || seen.has(player.participantId) ||
        byId.get(player.participantId) !== participantDigest(player.puuid)) {
      throw new Error("Match and timeline participant identities do not match.");
    }
    seen.add(player.participantId);
  }
}
