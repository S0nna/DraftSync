"""Interactive, observational rune option and matchup comparisons."""
from __future__ import annotations

import json
import threading
from collections import defaultdict
from functools import lru_cache
from pathlib import Path
from typing import Any

import duckdb

from . import rune_analytics as legacy

ROOT = Path(__file__).resolve().parents[1]
WPA_INDEX = ROOT / "data" / "processed" / "rune_wpa.duckdb"
CONTEXT = ROOT / "config" / "keystone_context.json"
_slots = threading.BoundedSemaphore(2)
SHARD_OPTIONS = ((5008, 5005, 5007), (5008, 5010, 5001), (5011, 5013, 5001))


@lru_cache(maxsize=64)
def _cohort(index: str, index_mtime: int, wpa_index: str, wpa_mtime: int,
            champion: str, role: str, patch: str) -> tuple:
    del index_mtime, wpa_mtime
    with _slots:
        db = duckdb.connect(index, read_only=True, config={"threads": 2, "memory_limit": "1GB"})
        try:
            db.execute("ATTACH ? AS wpa_index (READ_ONLY)", [wpa_index])
            metadata = db.execute("SELECT version, champions, runes FROM metadata WHERE patch = ?", [patch]).fetchone()
            if not metadata:
                raise legacy.RuneInputError(f"No rune index for patch {patch}")
            version, champions_raw, runes_raw = metadata
            champions, runes = json.loads(champions_raw), json.loads(runes_raw)
            champion_id = next((int(key) for key, value in champions.items()
                                if value["name"].casefold() == champion.casefold()), None)
            if champion_id is None:
                raise legacy.RuneInputError(f"Unknown champion for patch {patch}: {champion}")
            cursor = db.execute("""
                SELECT p.keystone_id, p.primary_style, p.sub_style, p.perk_ids, p.stat_perks,
                       p.enemy_id, m.wpa,
                       CASE WHEN m.gold IS NOT NULL AND em.gold IS NOT NULL THEN m.gold - em.gold END AS gold_diff,
                       CASE WHEN m.cs IS NOT NULL AND em.cs IS NOT NULL THEN m.cs - em.cs END AS cs_diff,
                       m.kills, m.deaths
                FROM players p
                LEFT JOIN wpa_index.metrics m
                    ON m.match_id = p.match_id AND m.participant_id = p.participant_id AND m.team_id = p.team_id
                LEFT JOIN players enemy ON enemy.match_id = p.match_id AND enemy.team_id <> p.team_id
                    AND enemy.role = p.role AND enemy.champion_id = p.enemy_id AND enemy.enemy_id = p.champion_id
                LEFT JOIN wpa_index.metrics em
                    ON em.match_id = enemy.match_id AND em.participant_id = enemy.participant_id AND em.team_id = enemy.team_id
                WHERE p.patch = ? AND p.champion_id = ? AND p.role = ?
            """, [patch, champion_id, role])
            columns = [column[0] for column in cursor.description]
            rows = [dict(zip(columns, row)) for row in cursor.fetchall()]
        finally:
            db.close()
    return champions[str(champion_id)]["name"], version, champions, runes, rows


def _metric(rows: list[dict], denominator: int) -> dict:
    values = [row["wpa"] for row in rows if row["wpa"] is not None]
    return {"n": len(rows), "wpa_n": len(values), "pick_rate": len(rows) / denominator if denominator else 0,
            "wpa": sum(values) / len(values) if values else None,
            "low_sample": len(values) < 100}


def _average(rows: list[dict], field: str) -> float | None:
    values = [row[field] for row in rows if row[field] is not None]
    return sum(values) / len(values) if values else None


def _matchups(primary: list[dict], alternative: list[dict], champions: dict, archetypes: dict,
              role: str, version: str, context: dict) -> dict:
    def buckets(rows: list[dict], kind: str) -> dict[str, list[dict]]:
        result: dict[str, list[dict]] = defaultdict(list)
        for row in rows:
            champion = champions.get(str(row["enemy_id"]))
            if not champion or row["wpa"] is None:
                continue
            if kind == "champion":
                keys = [str(row["enemy_id"])]
            elif kind == "archetype":
                key = archetypes.get(role, {}).get(champion["name"])
                keys = [key] if key else []
            else:
                keys = set(champion["tags"]) & {"Fighter", "Tank", "Mage", "Assassin", "Marksman", "Support"}
            for key in keys:
                result[key].append(row)
        return result

    def compare(kind: str) -> list[dict]:
        a, b = buckets(primary, kind), buckets(alternative, kind)
        result = []
        for key in a.keys() & b.keys():
            left, right = a[key], b[key]
            if min(len(left), len(right)) < 25:
                continue
            # Shrink each bucket's probability change toward zero with 12 prior observations.
            base = sum(row["wpa"] for row in left) / (len(left) + 12)
            candidate = sum(row["wpa"] for row in right) / (len(right) + 12)
            enemy = champions.get(key) if kind == "champion" else None
            lane_type = archetypes.get(role, {}).get(enemy["name"]) if enemy else (key if kind == "archetype" else None)
            explanation = context.get("archetypes", {}).get(lane_type) if lane_type else None
            if not explanation and context.get("mechanic") and (lane_type or kind == "class"):
                explanation = ("The lane category is contextual, not proof of an interaction. " if lane_type
                               else "Class tags do not establish trading style. ") + context["mechanic"]
            result.append({
                "name": enemy["name"] if enemy else key,
                "champion_id": int(key) if enemy else None,
                "icon": f"{legacy.CDN}/{version}/img/champion/{enemy['image']}.png" if enemy else None,
                "primary_wpa": base, "alternative_wpa": candidate, "delta": candidate - base,
                "primary_n": len(left), "alternative_n": len(right),
                "low_sample": min(len(left), len(right)) < 100,
                "gold_diff": _average(right, "gold_diff"), "cs_diff": _average(right, "cs_diff"),
                "kills": _average(right, "kills"), "deaths": _average(right, "deaths"),
                "gold_n": sum(row["gold_diff"] is not None for row in right),
                "cs_n": sum(row["cs_diff"] is not None for row in right),
                "kills_n": sum(row["kills"] is not None for row in right),
                "deaths_n": sum(row["deaths"] is not None for row in right),
                "archetype": lane_type, "explanation": explanation,
            })
        return sorted(result, key=lambda row: (-row["delta"], row["name"]))

    return {"top_5_champs": [row for row in compare("champion") if row["delta"] > 0][:5],
            "archetypes": compare("archetype"), "classes": compare("class")}


def analyze(rows: list[dict], champions: dict, runes: dict, archetypes: dict, contexts: dict,
            role: str, version: str, selection: dict) -> dict:
    if not rows:
        return {"n": 0, "primary_id": None, "selection": {}, "trees": [], "keystones": [], "groups": []}
    positions: dict[int, int] = {}
    slot_sizes: dict[tuple[int, int], int] = defaultdict(int)
    for key, metadata in runes.items():
        if "tree_id" in metadata and "slot" in metadata:
            slot_key = (metadata["tree_id"], metadata["slot"])
            positions[int(key)] = slot_sizes[slot_key]
            slot_sizes[slot_key] += 1
    counts: dict[int, int] = defaultdict(int)
    for row in rows:
        counts[row["keystone_id"]] += 1
    primary = min(counts, key=lambda key: (-counts[key], key))
    keystone = selection.get("keystone")
    if keystone is None:
        keystone = primary
    if keystone not in counts:
        raise legacy.RuneInputError("Keystone is not observed in this cohort")
    cohort = [row for row in rows if row["keystone_id"] == keystone]
    chosen_primary = selection.get("primary", [None, None, None])
    chosen_shards = selection.get("shards", [None, None, None])
    chosen_secondary = selection.get("secondary", [])
    if len(chosen_primary) != 3 or len(chosen_shards) != 3 or len(chosen_secondary) > 2:
        raise legacy.RuneInputError("Select up to three primary slots, three shards and two secondary runes")
    primary_style = cohort[0]["primary_style"]
    paths = {int(key) for key, value in runes.items()
             if value.get("tree_id") == int(key) and "slot" not in value and int(key) != primary_style}
    paths.update(row["sub_style"] for row in cohort)
    patch = ".".join(version.split(".")[:2])
    shards_by_slot = [set(values) if patch in {"16.22", "16.23"} else set() for values in SHARD_OPTIONS]
    for row in cohort:
        for i, value in enumerate(row["stat_perks"][:3]):
            shards_by_slot[i].add(value)
    path = selection.get("secondary_path")
    if path is not None and path not in paths:
        raise legacy.RuneInputError("Invalid secondary path for this keystone")
    if chosen_secondary and path is None:
        raise legacy.RuneInputError("Choose a secondary path before selecting its runes")
    for index, value in enumerate(chosen_primary):
        metadata = runes.get(str(value), {})
        if value is not None and not (
            metadata.get("tree_id") == primary_style and metadata.get("slot") == index + 1
            or any(len(r["perk_ids"]) > index + 1 and r["perk_ids"][index + 1] == value for r in cohort)
        ):
            raise legacy.RuneInputError(f"Invalid primary slot {index + 1} option")
    for index, value in enumerate(chosen_shards):
        if value is not None and value not in shards_by_slot[index]:
            raise legacy.RuneInputError(f"Invalid shard slot {index + 1} option")
    for value in chosen_secondary:
        metadata = runes.get(str(value), {})
        if not (metadata.get("tree_id") == path and metadata.get("slot", 0) > 0
                or any(r["sub_style"] == path and value in r["perk_ids"][4:6] for r in cohort)):
            raise legacy.RuneInputError("Invalid secondary rune for this path")
    if len(set(chosen_secondary)) != len(chosen_secondary):
        raise legacy.RuneInputError("Secondary rune selections must be distinct")
    if len(chosen_secondary) == 2:
        slots = [runes.get(str(value), {}).get("slot") for value in chosen_secondary]
        if None not in slots and slots[0] == slots[1]:
            raise legacy.RuneInputError("Secondary runes must come from different rows")

    def matches(row: dict, ignore: str = "") -> bool:
        if ignore != "secondary_path" and path is not None and row["sub_style"] != path:
            return False
        if ignore not in ("secondary_path", "secondary") and any(value not in row["perk_ids"][4:6] for value in chosen_secondary):
            return False
        for i, value in enumerate(chosen_primary):
            if ignore != f"primary_{i}" and value is not None and (len(row["perk_ids"]) <= i + 1 or row["perk_ids"][i + 1] != value):
                return False
        for i, value in enumerate(chosen_shards):
            if ignore != f"shard_{i}" and value is not None and (len(row["stat_perks"]) <= i or row["stat_perks"][i] != value):
                return False
        return True

    def options(group: str, universe: set[int], select) -> dict:
        base = [row for row in cohort if matches(row, group)]
        result = []
        for value in universe:
            subset = [row for row in base if select(row, value)]
            position = positions.get(value)
            if group.startswith("shard_"):
                shard_order = SHARD_OPTIONS[int(group[-1])] if patch in {"16.22", "16.23"} else ()
                position = shard_order.index(value) if value in shard_order else None
            result.append({**legacy._name(value, runes), "slot": runes.get(str(value), {}).get("slot"),
                           "position": position,
                           **_metric(subset, len(base))})
        result.sort(key=lambda item: (-item["n"], item["id"]))
        return {"key": group, "options": result, "denominator": len(base)}

    groups = []
    for i in range(3):
        universe = {int(key) for key, value in runes.items()
                    if value.get("tree_id") == primary_style and value.get("slot") == i + 1}
        universe.update(r["perk_ids"][i + 1] for r in cohort if len(r["perk_ids"]) > i + 1)
        groups.append(options(f"primary_{i}", universe,
                              lambda r, value, i=i: len(r["perk_ids"]) > i + 1 and r["perk_ids"][i + 1] == value))
    groups.append(options("secondary_path", paths, lambda r, value: r["sub_style"] == value))
    if path is not None:
        secondary_universe = {value for r in cohort if r["sub_style"] == path for value in r["perk_ids"][4:6]}
        secondary_universe.update(int(key) for key, value in runes.items()
                                  if value.get("tree_id") == path and value.get("slot", 0) > 0)
        base = [row for row in cohort if matches(row, "secondary")]
        secondary_options = []
        for value in secondary_universe:
            if value in chosen_secondary:
                others = [selected for selected in chosen_secondary if selected != value]
            else:
                slot = runes.get(str(value), {}).get("slot")
                others = [selected for selected in chosen_secondary if slot is None
                          or runes.get(str(selected), {}).get("slot") != slot][-1:]
            eligible = [row for row in base if all(selected in row["perk_ids"][4:6] for selected in others)]
            subset = [row for row in eligible if value in row["perk_ids"][4:6]]
            secondary_options.append({**legacy._name(value, runes), "slot": runes.get(str(value), {}).get("slot"),
                                      "position": positions.get(value),
                                      **_metric(subset, len(eligible))})
        secondary_options.sort(key=lambda item: (-item["n"], item["id"]))
        groups.append({"key": "secondary", "options": secondary_options, "denominator": len(base)})
    for i in range(3):
        groups.append(options(f"shard_{i}", shards_by_slot[i],
                              lambda r, value, i=i: len(r["stat_perks"]) > i and r["stat_perks"][i] == value))
    primary_rows = [row for row in rows if row["keystone_id"] == primary]
    keystones = []
    context_verified = ".".join(version.split(".")[:2]) in contexts.get("_verified_patches", [])
    for key in sorted(counts, key=lambda value: (-counts[value], value)):
        subset = [row for row in rows if row["keystone_id"] == key]
        context = contexts.get(str(key), {}) if context_verified else {}
        data = {**legacy._name(key, runes), "slot": 0, "position": positions.get(key),
                "tree_id": subset[0]["primary_style"],
                **_metric(subset, len(rows)),
                "mechanic": context.get("mechanic"), "matchups": None}
        if key != primary:
            data["matchups"] = _matchups(primary_rows, subset, champions, archetypes, role, version, context)
        keystones.append(data)
    selected_rows = [row for row in cohort if matches(row)]
    tree_ids = {int(key) for key, value in runes.items()
                if value.get("tree_id") == int(key) and "slot" not in value}
    tree_ids.update(row["primary_style"] for row in rows)
    trees = [legacy._name(tree_id, runes) for tree_id in sorted(tree_ids)]
    return {"n": len(rows), "primary_id": primary,
            "selection": {"keystone": keystone, "primary": chosen_primary, "secondary_path": path,
                          "secondary": chosen_secondary, "shards": chosen_shards},
            "selected": _metric(selected_rows, len(cohort)), "trees": trees, "keystones": keystones, "groups": groups}


def rune_matrix(champion: str, role: str, patch: str, selection: dict) -> dict:
    role = {
        "MID": "MIDDLE", "BOT": "BOTTOM", "ADC": "BOTTOM", "SUPPORT": "UTILITY"
    }.get(role.upper(), role.upper())
    if not champion.strip() or role not in legacy.ROLES or not patch.strip():
        raise legacy.RuneInputError("Champion, valid role and major.minor patch are required")
    for path in (legacy.INDEX, WPA_INDEX):
        if not path.is_file():
            raise FileNotFoundError(f"Rune matrix index missing: {path.name}")
    name, version, champions, runes, rows = _cohort(
        str(legacy.INDEX), legacy.INDEX.stat().st_mtime_ns, str(WPA_INDEX), WPA_INDEX.stat().st_mtime_ns,
        champion.strip(), role, patch.strip())
    archetypes = json.loads(legacy.ARCHETYPES.read_text(encoding="utf-8"))
    contexts = json.loads(CONTEXT.read_text(encoding="utf-8"))
    return {"champion": name, "role": role, "patch": patch, "data_dragon_version": version,
            **analyze(rows, champions, runes, archetypes, contexts, role, version, selection)}
