"""Validate live configuration without implicit success-shaped defaults."""
from __future__ import annotations

import math
from pathlib import Path

import yaml


CONFIG = Path(__file__).resolve().parents[2] / "config" / "live.yaml"


def settings() -> dict:
    with CONFIG.open(encoding="utf-8") as handle:
        config = yaml.safe_load(handle)
    if not isinstance(config, dict):
        raise ValueError("Live configuration must be a mapping")
    for key in ("live_win_prob_enabled", "visibility_enabled", "base_threat_enabled"):
        if not isinstance(config.get(key), bool):
            raise ValueError(f"{key} must be a boolean")
    for key, lower, upper in (("poll_interval_seconds", 1, 300), ("stale_after_seconds", 1, 3600),
                              ("stale_cs_weight", 0, 1), ("inhibitor_duration_seconds", 1, 3600),
                              ("nexus_turret_respawn_seconds", 1, 3600),
                              ("critical_nexus_turrets", 1, 2), ("critical_defenders_dead", 1, 5),
                              ("critical_attackers_alive", 1, 5), ("carry_item_gold_threshold", 1, 30000)):
        value = config.get(key)
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or not lower <= value <= upper:
            raise ValueError(f"{key} must be between {lower} and {upper}")
        if key in ("critical_nexus_turrets", "critical_defenders_dead", "critical_attackers_alive") and not isinstance(value, int):
            raise ValueError(f"{key} must be an integer")
    return config
