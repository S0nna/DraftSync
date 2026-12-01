#!/usr/bin/env python3
"""Inspect a few raw snapshots and record their observed structure."""
from __future__ import annotations

import argparse
import gzip
import json
from pathlib import Path
from typing import Any

import yaml


ROOT = Path(__file__).resolve().parents[1]


def _paths() -> dict[str, Any]:
    with (ROOT / "config" / "paths.yaml").open(encoding="utf-8") as handle:
        return yaml.safe_load(handle)


def _read_frames(path: Path) -> list[dict[str, Any]]:
    frames = []
    with gzip.open(path, "rt", encoding="utf-8") as handle:
        for line in handle:
            if not line.strip():
                continue
            try:
                frame = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(frame, dict):
                frames.append(frame)
    return frames


def _summarize(path: Path, label: str) -> dict[str, Any]:
    frames = _read_frames(path)
    first = frames[0] if frames else {}
    middle = frames[len(frames) // 2] if frames else {}
    last = frames[-1] if frames else {}
    participants = first.get("participants") or []
    players = first.get("players") or []
    winner_teams = sorted(
        {
            int(participant["teamId"])
            for participant in participants
            if participant.get("win") is True and participant.get("teamId") is not None
        }
    )
    event_types = sorted(
        {
            event.get("type", "unknown")
            for frame in frames
            for event in frame.get("events", [])
            if isinstance(event, dict)
        }
    )
    return {
        "sample": label,
        "file": path.name,
        "frame_count": len(frames),
        "match_id": first.get("matchId"),
        "patch": first.get("patch"),
        "timestamp_first_ms": first.get("timestamp"),
        "timestamp_middle_ms": middle.get("timestamp"),
        "timestamp_last_ms": last.get("timestamp"),
        "winner_team_ids": winner_teams,
        "blue_win": winner_teams == [100],
        "top_level_keys": sorted(first.keys()),
        "participant_keys": sorted(participants[0].keys()) if participants else [],
        "player_keys": sorted(players[0].keys()) if players else [],
        "inventory_storage": (
            "Raw frames have participant.finalItems only; live items are reconstructed "
            "from ITEM_PURCHASED/ITEM_DESTROYED/ITEM_SOLD/ITEM_UNDO events."
        ),
        "event_types": event_types,
        "frame_samples": [
            {
                "position": position,
                "timestamp_ms": frame.get("timestamp"),
                "top_level_keys": sorted(frame.keys()),
                "player_keys": sorted((frame.get("players") or [{}])[0].keys())
                if frame.get("players")
                else [],
                "event_keys": sorted((frame.get("events") or [{}])[0].keys())
                if frame.get("events")
                else [],
            }
            for position, frame in (("first", first), ("middle", middle), ("last", last))
        ],
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--samples", type=int, default=3, choices=(3, 5))
    args = parser.parse_args()
    raw_dir = Path(_paths()["raw_snapshots_dir"]).expanduser()
    files = sorted(raw_dir.glob("*.ndjson.gz"))
    if not files:
        raise FileNotFoundError(f"No .ndjson.gz files found under {raw_dir}")
    indices = sorted({0, (len(files) - 1) // 2, len(files) - 1})
    if args.samples == 5 and len(files) > 2:
        indices = sorted({0, len(files) // 4, len(files) // 2, (3 * len(files)) // 4, len(files) - 1})
    report = {
        "raw_snapshot_count": len(files),
        "samples": [
            _summarize(files[index], label)
            for index, label in zip(indices, ("first", "middle", "last") if len(indices) == 3 else ("first", "quarter", "middle", "three_quarters", "last"))
        ],
    }
    out = ROOT / "config" / "schema_report.json"
    out.write_text(json.dumps(report, indent=2), encoding="utf-8")
    print(json.dumps(report, indent=2))
    print(f"\nWrote {out}")


if __name__ == "__main__":
    main()
