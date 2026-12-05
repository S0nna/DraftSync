import { readFileSync } from "node:fs";
import { runInNewContext } from "node:vm";
import { strict as assert } from "node:assert";
import { test } from "node:test";

const source = readFileSync(new URL("../src/champion-icons.js", import.meta.url), "utf8");

function resolver(fetch) {
  return runInNewContext(`${source}\nDataDragonIcons`, {fetch, encodeURIComponent});
}

test("resolves display names and IDs using the matching patch catalog", async () => {
  const calls = [];
  const icons = resolver(async url => {
    calls.push(url);
    if (url.endsWith("versions.json")) return {ok:true, json:async () => ["16.23.1", "16.22.1"]};
    return {ok:true, json:async () => ({data:{
      MonkeyKing:{name:"Wukong", id:"MonkeyKing", image:{full:"MonkeyKing.png"}},
      Renata:{name:"Renata Glasc", id:"Renata", image:{full:"Renata.png"}},
      Chogath:{name:"Cho'Gath", id:"Chogath", image:{full:"Chogath.png"}},
    }})};
  });
  const catalog = await icons.load("16.22");
  assert.match(icons.url(catalog, "champion", "Wukong"), /16\.22\.1\/img\/champion\/MonkeyKing\.png$/);
  assert.match(icons.url(catalog, "champion", "Renata Glasc"), /Renata\.png$/);
  assert.match(icons.url(catalog, "champion", "Cho'Gath"), /Chogath\.png$/);
  assert.match(icons.url(catalog, "champion", "MonkeyKing"), /MonkeyKing\.png$/);
  assert.equal(icons.url(catalog, "champion", "Unknown"), null);
  assert.equal(await icons.load("16.22"), catalog);
  assert.equal(calls.length, 2);
  assert.match(icons.url(await icons.load("16.23"), "item", 1234), /16\.23\.1\/img\/item\/1234\.png$/);
});

test("reports failed metadata and allows retry", async () => {
  let attempts = 0;
  const icons = resolver(async url => {
    if (url.endsWith("versions.json")) return {ok:true, json:async () => ["16.23.1"]};
    if (++attempts === 1) return {ok:false, status:503};
    return {ok:true, json:async () => ({data:{}})};
  });
  await assert.rejects(icons.load("16.23"), /champions: 503/);
  assert.equal((await icons.load("16.23")).version, "16.23.1");
  await assert.rejects(icons.load("16.22"), /patch 16.22 is unavailable/);
});
