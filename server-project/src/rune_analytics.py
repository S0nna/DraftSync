"""Patch-isolated observational rune analytics over the backfilled participant index."""
from __future__ import annotations

import json
import math
import threading
from collections import Counter, defaultdict
from functools import lru_cache
from pathlib import Path
from typing import Any

import duckdb

ROOT = Path(__file__).resolve().parents[1]
INDEX = ROOT / "data" / "processed" / "rune_analytics.duckdb"
ARCHETYPES = ROOT / "config" / "lane_archetypes.json"
ROLES = {"TOP", "JUNGLE", "MIDDLE", "BOTTOM", "UTILITY"}
SHARDS = {5001: "Scaling Health", 5005: "Attack Speed", 5007: "Ability Haste",
          5008: "Adaptive Force", 5010: "Move Speed", 5011: "Health",
          5013: "Tenacity and Slow Resist"}
_slots = threading.BoundedSemaphore(2)


class RuneInputError(ValueError):
    pass


def wilson_lower(wins: int, n: int) -> float:
    if not n:
        raise ValueError("Wilson interval requires observations")
    z = 1.959963984540054
    rate = wins / n
    return (rate + z * z / (2 * n) - z * math.sqrt(rate * (1 - rate) / n + z * z / (4 * n * n))) / (1 + z * z / n)


def _stats(wins: int, n: int, denominator: int) -> dict[str, Any]:
    return {"wins": wins, "n": n, "win_rate": wins / n, "pick_rate": n / denominator}


def _name(rune_id: int, runes: dict) -> dict[str, Any]:
    entry = runes.get(str(rune_id), {})
    return {"id": rune_id, "name": entry.get("name", SHARDS.get(rune_id, f"Unknown rune ({rune_id})")),
            "icon": entry.get("icon")}


def _ranked(rows: list[dict], key, denominator: int, runes: dict) -> list[dict]:
    counts: dict[Any, list[int]] = defaultdict(lambda: [0, 0])
    for row in rows:
        value = key(row)
        if value is not None:
            counts[value][0] += 1
            counts[value][1] += int(row["won"])
    return [{**_name(value, runes), **_stats(wins, n, denominator)}
            for value, (n, wins) in sorted(counts.items(), key=lambda item: (-item[1][0], item[0]))]


def _matchups(primary: list[dict], secondary: list[dict], champions: dict,
              archetypes: dict, role: str, version: str, floor: int = 25,
              limit_champions: bool = True, smoothed: bool = True) -> dict[str, list[dict]]:
    def buckets(rows: list[dict], dimension: str):
        counts: dict[str, list[int]] = defaultdict(lambda: [0, 0])
        for row in rows:
            enemy = champions.get(str(row["enemy_id"]))
            if not enemy:
                continue
            if dimension == "champion":
                keys = [str(row["enemy_id"])]
            elif dimension == "archetype":
                label = archetypes.get(role, {}).get(enemy["name"])
                keys = [label] if label else []
            else:
                keys = [tag for tag in enemy["tags"] if tag in
                        {"Fighter", "Tank", "Mage", "Assassin", "Marksman", "Support"}]
            for key in set(keys):
                counts[key][0] += 1
                counts[key][1] += int(row["won"])
        return counts

    def compare(dimension: str) -> list[dict]:
        a, b = buckets(primary, dimension), buckets(secondary, dimension)
        result = []
        for key in a.keys() & b.keys():
            primary_n, primary_wins = a[key]
            secondary_n, secondary_wins = b[key]
            if min(primary_n, secondary_n) < floor:
                continue
            primary_raw, secondary_raw = primary_wins / primary_n, secondary_wins / secondary_n
            primary_wr = (primary_wins + 6) / (primary_n + 12) if smoothed else primary_raw
            secondary_wr = (secondary_wins + 6) / (secondary_n + 12) if smoothed else secondary_raw
            enemy = champions.get(key) if dimension == "champion" else None
            result.append({"name": enemy["name"] if enemy else key,
                           "champion_id": int(key) if enemy else None,
                           "icon": f"{CDN}/{version}/img/champion/{enemy['image']}.png" if enemy else None,
                           "primary_wr": primary_wr, "secondary_wr": secondary_wr,
                           "primary_raw_wr": primary_raw, "secondary_raw_wr": secondary_raw,
                           "delta": secondary_wr - primary_wr,
                           "primary_n": primary_n, "secondary_n": secondary_n,
                           "low_sample": min(primary_n, secondary_n) < 100})
        return sorted(result, key=lambda row: (-row["delta"], row["name"]))

    champion_rows = [row for row in compare("champion") if row["delta"] > 0]
    return {"top_5_champs": champion_rows[:5] if limit_champions else champion_rows,
            "archetypes": compare("archetype"), "classes": compare("class")}


CDN = "https://ddragon.leagueoflegends.com/cdn"


def _setup(rows: list[dict], cohort_size: int, runes: dict) -> dict:
    first = rows[0]
    denominator = len(rows)
    wins = sum(int(row["won"]) for row in rows)
    primary = [_ranked(rows, lambda r, i=i: r["perk_ids"][i] if len(r["perk_ids"]) > i else None,
                       denominator, runes) for i in range(1, 4)]
    paths = _ranked(rows, lambda r: r["sub_style"], denominator, runes)
    selected_path = paths[0]["id"] if paths else None
    path_rows = [r for r in rows if r["sub_style"] == selected_path]
    pairs = Counter(tuple(sorted(r["perk_ids"][4:6])) for r in path_rows if len(r["perk_ids"]) == 6)
    selected_pair = min(pairs, key=lambda pair: (-pairs[pair], pair)) if pairs else ()
    secondary = [_ranked(path_rows, lambda r, rune=rune: rune if rune in r["perk_ids"][4:6] else None,
                         denominator, runes)[0] for rune in selected_pair]
    secondary_by_path = []
    for path in paths:
        subset = [r for r in rows if r["sub_style"] == path["id"]]
        options = []
        for rune in sorted({rune for row in subset for rune in row["perk_ids"][4:6]}):
            options.extend(_ranked(subset, lambda r, rune=rune: rune if rune in r["perk_ids"][4:6] else None,
                                   denominator, runes))
        options.sort(key=lambda r: (-r["n"], r["id"]))
        pair_counts: dict[tuple[int, ...], list[int]] = defaultdict(lambda: [0, 0])
        for row in subset:
            if len(row["perk_ids"]) == 6:
                pair = tuple(sorted(row["perk_ids"][4:6]))
                pair_counts[pair][0] += 1
                pair_counts[pair][1] += int(row["won"])
        page_pairs = [{"runes": [_name(rune, runes) for rune in pair], **_stats(wins, n, denominator)}
                      for pair, (n, wins) in sorted(pair_counts.items(), key=lambda item: (-item[1][0], item[0]))]
        secondary_by_path.append({"path": path, "runes": options, "pairs": page_pairs})
    shards = [_ranked(rows, lambda r, i=i: r["stat_perks"][i] if len(r["stat_perks"]) > i else None,
                      denominator, runes) for i in range(3)]
    return {"keystone": _name(first["keystone_id"], runes), "primary_path": _name(first["primary_style"], runes),
            **_stats(wins, denominator, cohort_size), "wilson_lower": wilson_lower(wins, denominator),
            "primary_minor_slots": primary, "secondary_paths": paths,
            "selected_secondary_path": paths[0] if paths else None,
            "selected_secondary_runes": secondary,
            "selected_secondary_pair": secondary_by_path[0]["pairs"][0] if secondary_by_path and secondary_by_path[0]["pairs"] else None,
            "secondary_runes_by_path": secondary_by_path, "shards": shards}


def analyze(rows: list[dict], champions: dict, runes: dict, archetypes: dict,
            role: str, version: str) -> dict:
    grouped: dict[int, list[dict]] = defaultdict(list)
    for row in rows:
        grouped[row["keystone_id"]].append(row)
    if not grouped:
        return {"primary": None, "secondary": [], "n": 0}
    primary_id = min(grouped, key=lambda key: (-len(grouped[key]), key))
    primary_rows = grouped[primary_id]
    primary = _setup(primary_rows, len(rows), runes)
    alternatives = []
    for key, candidate in grouped.items():
        if key == primary_id:
            continue
        n = len(candidate)
        low_confidence = n < 200
        if n / len(rows) < .03 or n < (50 if len(rows) < 200 / .03 else 200):
            continue
        setup = _setup(candidate, len(rows), runes)
        comparisons = _matchups(primary_rows, candidate, champions, archetypes, role, version)
        qualifying = [row for row in _matchups(primary_rows, candidate, champions, archetypes, role, version,
                                               floor=30, limit_champions=False, smoothed=False)["top_5_champs"]
                      if row["delta"] >= .01]
        if setup["wilson_lower"] < primary["win_rate"] - .015 and len(qualifying) < 3:
            continue
        strongest = next((items[0] for items in (comparisons["top_5_champs"], comparisons["archetypes"],
                                                   comparisons["classes"]) if items and items[0]["delta"] > 0), None)
        guidance = (f"Observed advantage against {strongest['name']} (+{strongest['delta'] * 100:.1f} percentage points)."
                    if strongest else "No positive matchup advantage meets the displayed sample floor.")
        alternatives.append({**setup, "low_confidence": low_confidence,
                             "guidance": guidance, "matchups": comparisons})
    alternatives.sort(key=lambda item: (-item["wilson_lower"], item["keystone"]["id"]))
    return {"primary": primary, "secondary": alternatives[:2], "n": len(rows)}


@lru_cache(maxsize=256)
def _cached(index: str, index_mtime: int, archetype_mtime: int,
            champion: str, role: str, patch: str) -> dict:
    del index_mtime, archetype_mtime
    with _slots:
        db = duckdb.connect(index, read_only=True, config={"threads": 2, "memory_limit": "1GB"})
        try:
            metadata = db.execute("SELECT version, champions, runes FROM metadata WHERE patch = ?", [patch]).fetchone()
            if not metadata:
                raise RuneInputError(f"No rune index for patch {patch}")
            version, champion_json, rune_json = metadata
            champions, runes = json.loads(champion_json), json.loads(rune_json)
            champion_id = next((int(key) for key, value in champions.items()
                                if value["name"].casefold() == champion.casefold()), None)
            if champion_id is None:
                raise RuneInputError(f"Unknown champion for patch {patch}: {champion}")
            cursor = db.execute("SELECT * FROM players WHERE patch = ? AND champion_id = ? AND role = ?",
                                [patch, champion_id, role])
            names = [column[0] for column in cursor.description]
            rows = [dict(zip(names, row)) for row in cursor.fetchall()]
        finally:
            db.close()
    archetypes = json.loads(ARCHETYPES.read_text(encoding="utf-8"))
    return {"champion": champions[str(champion_id)]["name"], "role": role, "patch": patch,
            "data_dragon_version": version, **analyze(rows, champions, runes, archetypes, role, version)}


def rune_analytics(champion: str, role: str, patch: str) -> dict:
    role = {"MID": "MIDDLE", "BOT": "BOTTOM", "ADC": "BOTTOM", "SUPPORT": "UTILITY"}.get(role.upper(), role.upper())
    if not champion.strip() or role not in ROLES or not patch.strip():
        raise RuneInputError("Champion, valid role and major.minor patch are required")
    if not INDEX.is_file():
        raise FileNotFoundError("Rune analytics index is missing; run src/build_rune_index.py")
    return _cached(str(INDEX), INDEX.stat().st_mtime_ns, ARCHETYPES.stat().st_mtime_ns,
                   champion.strip(), role, patch.strip())
