import { readFileSync } from "node:fs";
import { runInNewContext } from "node:vm";
import { strict as assert } from "node:assert";
import { test } from "node:test";

const html = readFileSync(new URL("../src/chart.html", import.meta.url), "utf8");

class Element {
  constructor(tag) {
    this.tag = tag;
    this.children = [];
    this.style = {};
    this.attributes = {};
    this.listeners = {};
    this.textContent = "";
  }
  append(...children) { this.children.push(...children); }
  replaceChildren(...children) { this.children = children; }
  setAttribute(name, value) { this.attributes[name] = String(value); }
  addEventListener(name, callback) { this.listeners[name] = callback; }
}

function setup(point, player = null, iconCatalog = null) {
  const nodes = {moment: new Element("div"), chart: new Element("svg"), view: {value: player ? "1" : ""},
    goldToggle: {checked: true}, iconStatus: new Element("div")};
  const helpers = html.slice(html.indexOf("const pct ="), html.indexOf("const REGIONS ="));
  const draw = html.slice(html.indexOf("function draw()"), html.indexOf("function showTip("));
  const moment = html.slice(html.indexOf("function addIcon("), html.indexOf("function renderSwings()"));
  const context = {
    document: {createElement: tag => new Element(tag), createElementNS: (_, tag) => new Element(tag)},
    $: id => nodes[id], data: {series: [point]}, focusIndex: 0, hoverIndex: null,
    playerData: player ? {players: [player]} : null, iconCatalog,
    DataDragonIcons: {url: (_, kind, value) => `${kind}/${value}.png`},
    NS: "svg", W: 1000, H: 380, L: 55, R: 20, T: 55, B: 70,
    el(parent, tag, attrs, text) {
      const child = new Element(tag);
      for (const [name, value] of Object.entries(attrs)) child.setAttribute(name, value);
      if (text !== undefined) child.textContent = text;
      parent.append(child);
      return child;
    },
  };
  runInNewContext(`${helpers}\n${draw}\n${moment}\ndraw(); renderMoment();`, context);
  return nodes;
}

function descendants(node) {
  return [node, ...node.children.flatMap(descendants)];
}

test("frame breakdown renders current metrics, combat sides, and item names", () => {
  const nodes = setup({
    minute: 22, timestamp_ms: 1320000, blue_win_prob: .623, red_win_prob: .377, wpa_delta: .027,
    gold_diff: 3200, xp_diff: 3778, legendary_gold_diff: null, cs_diff: 14, feature_deltas: {},
    events: [
      {type: "kill", team: "blue", killer: "Jax", victim: "Karthus", victim_team: "red", label: "kill"},
      {type: "item", team: "red", champion: null, item_id: 3151, item_name: "Liandry's Torment", label: "item"},
    ],
  });
  const elements = descendants(nodes.moment);
  const texts = elements.map(element => element.textContent);
  for (const value of ["Minute 22", "+2.7 pp", "Blue 62.3%", "Red 37.7%", "+3,200", "+3,778",
    "-", "+14", "Unknown champion", "Liandry's Torment"]) assert.ok(texts.includes(value), value);
  assert.equal(elements.find(element => element.textContent === "Jax").className, "blue");
  assert.equal(elements.find(element => element.textContent === "Karthus").className, "red");
  assert.equal(elements.find(element => element.className === "probability-bar").children[0].style.width, "62.3%");
});

test("combat portraits use champion icons and keep fallbacks for missing or failed icons", () => {
  const nodes = setup({
    minute: 1, timestamp_ms: 60000, blue_win_prob: .5, red_win_prob: .5, wpa_delta: 0,
    gold_diff: 0, xp_diff: 0, legendary_gold_diff: 0, cs_diff: 0, feature_deltas: {},
    events: [
      {type: "kill", team: "blue", killer: "Jax", victim: "Karthus", victim_team: "red", label: "kill"},
      {type: "kill", team: null, killer: null, victim: "Jax", victim_team: "blue", label: "kill"},
    ],
  }, null, {});
  const rows = descendants(nodes.moment).filter(element => element.className === "combat-row");
  const first = descendants(rows[0]), portraits = first.filter(element => element.className === "portrait");
  assert.deepEqual(portraits.map(p => p.children[0].src), ["champion/Jax.png", "champion/Karthus.png"]);
  assert.ok(portraits.every(p => p.attributes["aria-hidden"] === "true"));
  const image = portraits[0].children[0];
  image.listeners.error();
  assert.equal(image.hidden, true);
  assert.equal(portraits[0].textContent, "J");
  assert.match(nodes.iconStatus.textContent, /unavailable/);
  const unknown = descendants(rows[1]).find(element => element.className === "portrait");
  assert.equal(unknown.textContent, "?");
  assert.equal(unknown.children.length, 0);
});

test("dense end-of-match markers stay within their track and overlay labels do not overlap", () => {
  const point = {
    minute: 22, timestamp_ms: 1320000, blue_win_prob: .6, red_win_prob: .4, wpa_delta: .1,
    gold_diff: 1000, xp_diff: 0, legendary_gold_diff: 0, cs_diff: 0, feature_deltas: {},
    events: Array.from({length: 12}, () => ({type: "tower", team: "red", label: "Tower", timestamp_ms: 1320000})),
  };
  const player = {participant_id: 1, team_id: 100, series: [{minute: 22, cumulative_player_wpa: .1,
    player_wpa_delta: .1, team_wpa_delta: .1, breakdown: {event: 0, economy: 0, reconciliation: .1}}]};
  const nodes = setup(point, player);
  const markers = nodes.chart.children.filter(element => element.tag === "circle" && element.attributes["data-index"]);
  assert.equal(markers.length, 12);
  assert.ok(markers.every(dot => Number(dot.attributes.cx) >= 55 && Number(dot.attributes.cx) <= 980 &&
    Number(dot.attributes.cy) > 310 && Number(dot.attributes.cy) < 350));
  assert.equal(new Set(markers.map(dot => `${dot.attributes.cx},${dot.attributes.cy}`)).size, 12);
  const gold = nodes.chart.children.find(element => element.textContent.startsWith("Gold diff overlay"));
  const wpa = nodes.chart.children.find(element => element.textContent.startsWith("Player WPA own-team"));
  assert.notEqual(gold.attributes.y, wpa.attributes.y);
});

test("review renders own-team drops and focuses the selected frame", () => {
  const nodes = {reviewList: new Element("div"), reviewSort: {value: "severity"},
    chart: {scrollIntoView: () => { nodes.scrolled = true; }}};
  const review = html.slice(html.indexOf("function renderReview()"), html.indexOf('$("reviewSort").addEventListener'));
  const context = {
    document: {createElement: tag => new Element(tag)}, $: id => nodes[id],
    data: {series: [{timestamp_ms: 0}, {timestamp_ms: 60000}]}, focusIndex: 0,
    reviewData: {swings: [{timestamp_ms: 60000, drop: -.042, before: .01, after: -.032,
      summary: "Player death recorded.", role_opponent_id: 6, relative_economy_delta: {total_gold: -500},
      attribution: {event: -.02, economy: -.01, reconciliation: -.012, fallback_gold_weighting: false},
      events: [], item_context: [], caveat: "Observational."}]},
    pp: value => `${value >= 0 ? "+" : ""}${(value * 100).toFixed(2)} pp`,
    signed: value => `${value > 0 ? "+" : ""}${value}`,
    clock: ms => String(ms),
    focus: index => { nodes.focused = index; },
  };
  runInNewContext(`${review}\nrenderReview();`, context);
  const entry = nodes.reviewList.children[0], button = entry.children[0];
  assert.match(button.textContent, /-4.20 pp/);
  assert.equal(entry.children[1].textContent, "Player death recorded.");
  assert.ok(descendants(entry).some(node => node.textContent.includes("total gold -500")));
  button.listeners.click();
  assert.equal(nodes.focused, 1);
  assert.equal(nodes.scrolled, true);
});
