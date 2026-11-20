export const seedPlatforms = {
  NA1: "AMERICAS",
  EUW1: "EUROPE",
  KR: "ASIA",
};

export const matchPlatforms = {
  BR1: "AMERICAS",
  LA1: "AMERICAS",
  LA2: "AMERICAS",
  NA1: "AMERICAS",
  EUN1: "EUROPE",
  EUW1: "EUROPE",
  RU: "EUROPE",
  TR1: "EUROPE",
  JP1: "ASIA",
  KR: "ASIA",
  OC1: "SEA",
  PH2: "SEA",
  SG2: "SEA",
  TH2: "SEA",
  TW2: "SEA",
  VN: "SEA",
};

export function matchPlatformForId(id) {
  if (typeof id !== "string") return null;
  const match = /^([A-Z0-9]+)_[0-9]+$/.exec(id);
  return match && Object.hasOwn(matchPlatforms, match[1]) ? match[1] : null;
}
