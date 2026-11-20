globalThis.fetch = async (url) => {
  if (String(url) !== "https://ddragon.leagueoflegends.com/api/versions.json") {
    throw new Error("Unexpected URL");
  }
  return new Response(JSON.stringify(["16.20.2", "16.20.1", "16.19.1", "lolpatch_7.20"]));
};
