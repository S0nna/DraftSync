#!/usr/bin/env python3
"""Fetch Data Dragon item metadata and build the legendary-item reference."""
from __future__ import annotations

import argparse
import json
import re
from pathlib import Path
from typing import Any

import requests


ROOT = Path(__file__).resolve().parents[1]
VERSIONS_URL = "https://ddragon.leagueoflegends.com/api/versions.json"
CDN = "https://ddragon.leagueoflegends.com/cdn"


def _is_ornn_upgrade(item: dict[str, Any]) -> bool:
    description = re.sub(r"<[^>]+>", " ", item.get("description", ""))
    text = " ".join((item.get("name", ""), description)).lower()
    return (
        item.get("requiredAlly") == "Ornn"
        or (item.get("depth") == 4 and ("ornn" in text or "masterwork" in text))
        or "ornn" in item.get("name", "").lower()
    )


def _is_quest_or_starter(item: dict[str, Any]) -> bool:
    name = item.get("name", "").lower()
    description = re.sub(r"<[^>]+>", " ", item.get("description", "")).lower()
    return (
        "quest" in name
        or "quest" in description
        or name in {"world atlas", "runic compass", "bounty of worlds", "watchful wardstone"}
        or "support quest" in description
    )


def filter_items(items: dict[str, dict[str, Any]]) -> dict[int, dict[str, Any]]:
    result: dict[int, dict[str, Any]] = {}
    for raw_id, item in items.items():
        try:
            item_id = int(raw_id)
        except (TypeError, ValueError):
            continue
        tags = item.get("tags") or []
        gold = item.get("gold") or {}
        if not gold.get("purchasable") or int(gold.get("total", 0) or 0) < 2000:
            continue
        if not item.get("from") or _is_ornn_upgrade(item) or _is_quest_or_starter(item):
            continue
        if {"Boots", "Consumable", "Trinket"} & set(tags):
            continue
        if item.get("maps", {}).get("11") is False:
            continue
        if any("ward" in item.get(field, "").lower() for field in ("name", "description")):
            continue

        upgrades = [items.get(str(upgrade_id), {}) for upgrade_id in item.get("into", [])]
        if any(not _is_ornn_upgrade(upgrade) for upgrade in upgrades):
            continue
        result[item_id] = {
            "name": item.get("name", ""),
            "total_gold": int(gold.get("total", 0)),
            "tags": list(tags),
            "stats": item.get("stats") or {},
        }
    return dict(sorted(result.items()))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--patch", help="Data Dragon patch version; defaults to the latest")
    parser.add_argument("--timeout", type=int, default=30)
    args = parser.parse_args()
    session = requests.Session()
    versions_response = session.get(VERSIONS_URL, timeout=args.timeout)
    versions_response.raise_for_status()
    versions = versions_response.json()
    version = args.patch or versions[0]
    response = session.get(
        f"{CDN}/{version}/data/en_US/item.json",
        timeout=args.timeout,
    )
    response.raise_for_status()
    item_data = response.json().get("data", {})
    catalog = filter_items(item_data)
    if not catalog:
        raise RuntimeError(f"No eligible legendary items found for Data Dragon patch {version}")
    out = ROOT / "config" / "legendary_items.json"
    out.write_text(json.dumps(catalog, indent=2, ensure_ascii=False), encoding="utf-8")
    print(f"Patch: {version}")
    print(f"Legendary items cataloged: {len(catalog)}")
    for item_id, item in list(catalog.items())[:8]:
        print(f"{item_id}: {item['name']} ({item['total_gold']} gold)")
    print(f"Saved {out}")


if __name__ == "__main__":
    main()
