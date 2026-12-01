#!/usr/bin/env python3
"""Download champion and rune lookup tables from Data Dragon."""
import argparse
import json
from pathlib import Path

import requests

from sync_ddragon import CDN, VERSIONS_URL

ROOT = Path(__file__).resolve().parents[1]


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--patch", help="Data Dragon version, e.g. 16.23.1; defaults to latest")
    parser.add_argument("--timeout", type=int, default=30)
    args = parser.parse_args()
    session = requests.Session()
    response = session.get(VERSIONS_URL, timeout=args.timeout)
    response.raise_for_status()
    version = args.patch or response.json()[0]

    def fetch(name: str):
        response = session.get(f"{CDN}/{version}/data/en_US/{name}.json", timeout=args.timeout)
        response.raise_for_status()
        return response.json()

    champions = {item["key"]: item["name"] for item in fetch("champion")["data"].values()}
    runes = {}
    for tree in fetch("runesReforged"):
        runes[str(tree["id"])] = {"name": tree["name"], "tree": tree["name"], "is_keystone": False}
        for index, slot in enumerate(tree["slots"]):
            for rune in slot["runes"]:
                runes[str(rune["id"])] = {
                    "name": rune["name"], "tree": tree["name"], "is_keystone": index == 0,
                }
    for shard_id, name in {
        5001: "Scaling Health", 5005: "Attack Speed", 5007: "Ability Haste",
        5008: "Adaptive Force", 5010: "Move Speed", 5011: "Health",
        5013: "Tenacity and Slow Resist",
    }.items():
        runes[str(shard_id)] = {"name": name, "tree": "Stat Shards", "is_keystone": False}
    if not champions or not runes:
        raise RuntimeError(f"Data Dragon returned empty champion or rune metadata for {version}")
    for name, value in (("champions.json", champions), ("runes.json", runes)):
        (ROOT / "config" / name).write_text(json.dumps(value, indent=2, ensure_ascii=True) + "\n", encoding="utf-8")
    print(f"Data Dragon {version}: {len(champions)} champions, {len(runes)} runes and trees")


if __name__ == "__main__":
    main()
