"use strict";

const DataDragonIcons = (() => {
  const cdn = "https://ddragon.leagueoflegends.com/cdn";
  const catalogs = new Map();
  let versionsPromise;

  async function load(patch) {
    if (!catalogs.has(patch)) {
      const promise = (async () => {
        if (!versionsPromise) {
          versionsPromise = fetch("https://ddragon.leagueoflegends.com/api/versions.json").then(response => {
            if (!response.ok) throw new Error(`versions: ${response.status}`);
            return response.json();
          }).catch(error => { versionsPromise = null; throw error; });
        }
        const versions = await versionsPromise;
        const version = versions.find(value => value.startsWith(`${patch}.`));
        if (!version) throw new Error(`Data Dragon patch ${patch} is unavailable`);
        const response = await fetch(`${cdn}/${encodeURIComponent(version)}/data/en_US/champion.json`);
        if (!response.ok) throw new Error(`champions: ${response.status}`);
        const catalog = await response.json(), champions = {};
        for (const champion of Object.values(catalog.data)) {
          champions[champion.name] = champion.image.full;
          champions[champion.id] = champion.image.full;
        }
        return {version, champions};
      })();
      catalogs.set(patch, promise);
      promise.catch(() => { if (catalogs.get(patch) === promise) catalogs.delete(patch); });
    }
    return catalogs.get(patch);
  }

  function url(catalog, kind, value) {
    const file = kind === "item" ? `${value}.png` : catalog.champions[value];
    return file ? `${cdn}/${encodeURIComponent(catalog.version)}/img/${kind}/${encodeURIComponent(file)}` : null;
  }
  return {load, url};
})();
