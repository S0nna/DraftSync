"""Inference helpers for patch-aware, role-specific champion draft suggestions."""
from __future__ import annotations

import json
import math
import random
import re
from functools import lru_cache
from pathlib import Path
from typing import Any

import joblib
import numpy as np

if __package__:
    from . import explorer_data
else:
    import explorer_data

ROOT = Path(__file__).resolve().parents[1]
MODEL_DIR = ROOT / "models" / "draft_suggestions" / "v1"
MODEL_PATH = MODEL_DIR / "model.joblib"
ARCHETYPES_PATH = ROOT / "config" / "lane_archetypes.json"
ROLES = ("TOP", "JUNGLE", "MIDDLE", "BOTTOM", "UTILITY")
ROLE_ALIASES = {
    "MID": "MIDDLE", "BOT": "BOTTOM", "ADC": "BOTTOM",
    "SUPPORT": "UTILITY", "SUP": "UTILITY",
}
ARCHETYPE_LABELS = (
    "All-In / Burst", "Frontline / Tank", "Poke / Ranged Harass",
    "Scaling / Farm Lane", "Sustained Duelist / Skirmisher",
)
ALLY_SLOTS = 4
ENEMY_SLOTS = 5
MIN_CANDIDATE_GAMES = 200
MIN_ROLE_PICK_RATE = 0.005
LOW_SAMPLE_GAMES = 1000
LOW_SAMPLE_PICK_RATE = 0.01
MODEL_WEIGHT = 0.10
BASELINE_WEIGHT = 0.25
LANE_WEIGHT = 1.0
JUNGLE_WEIGHT = 0.50
CATEGORICAL_FEATURES = (
    "patch", "role", "candidate_archetype", "candidate",
    *(f"ally_{index}" for index in range(1, ALLY_SLOTS + 1)),
    *(f"enemy_{index}" for index in range(1, ENEMY_SLOTS + 1)),
)
NUMERIC_FEATURES = (
    "candidate_baseline_delta", "candidate_baseline_log_n", "role_baseline_log_n",
    "matchup_prior_delta", "matchup_exact_log_n", "matchup_archetype_delta",
    "matchup_archetype_log_n", "matchup_exact_confidence", "candidate_is_mapped",
    *(f"ally_archetype_{index}" for index in range(len(ARCHETYPE_LABELS))),
    *(f"enemy_archetype_{index}" for index in range(len(ARCHETYPE_LABELS))),
)
FEATURE_NAMES = CATEGORICAL_FEATURES + NUMERIC_FEATURES


class DraftInputError(ValueError):
    """Raised when a draft request cannot be scored by the selected model."""


def canonical_role(value: str) -> str:
    role = ROLE_ALIASES.get(value.strip().upper(), value.strip().upper())
    if role not in ROLES:
        raise DraftInputError(f"Unknown role: {value}")
    return role


def canonical_patch(value: str) -> str:
    match = re.fullmatch(r"\s*(\d+)\.(\d+)(?:\.\d+)?\s*", value)
    if not match:
        raise DraftInputError(f"Invalid patch: {value}; expected major.minor")
    return f"{int(match.group(1))}.{int(match.group(2))}"


def _add_count(counts: dict[tuple, list[int]], key: tuple, won: bool) -> None:
    value = counts.setdefault(key, [0, 0])
    value[0] += 1
    value[1] += int(won)


def _get_count(counts: dict[tuple, list[int]], key: tuple,
               excluded: dict[tuple, list[int]] | None = None) -> tuple[int, int]:
    value = counts.get(key, (0, 0))
    removed = (excluded or {}).get(key, (0, 0))
    return max(0, int(value[0]) - int(removed[0])), max(0, int(value[1]) - int(removed[1]))


def _archetype(archetypes: dict, role: str, champion: str) -> str | None:
    return archetypes.get(role, {}).get(champion)


def _baseline(bundle: dict, patch: str, role: str, candidate: str,
              excluded: dict[str, dict[tuple, list[int]]] | None = None) -> dict[str, float | int]:
    excluded = excluded or {}
    baseline_n, baseline_wins = _get_count(
        bundle["priors"]["baseline"], (patch, role, candidate), excluded.get("baseline")
    )
    role_n, role_wins = _get_count(
        bundle["priors"]["role"], (patch, role), excluded.get("role")
    )
    role_rate = role_wins / role_n if role_n else 0.5
    smoothed = (baseline_wins + 12.0 * role_rate) / (baseline_n + 12.0)
    return {
        "n": baseline_n,
        "role_n": role_n,
        "rate": smoothed,
        "role_rate": role_rate,
        "delta": smoothed - role_rate,
    }


def _matchup_stats(bundle: dict, patch: str, role: str, candidate: str,
                   enemy: str, baseline_rate: float,
                   excluded: dict[str, dict[tuple, list[int]]] | None = None) -> dict[str, float | int | str | None]:
    excluded = excluded or {}
    exact_n, exact_wins = _get_count(
        bundle["priors"]["exact"], (patch, role, candidate, enemy), excluded.get("exact")
    )
    own_arch = _archetype(bundle["archetypes"], role, candidate)
    enemy_arch = _archetype(bundle["archetypes"], role, enemy)
    arch_n = arch_wins = 0
    if own_arch and enemy_arch:
        arch_n, arch_wins = _get_count(
            bundle["priors"]["archetype"], (patch, role, own_arch, enemy_arch),
            excluded.get("archetype"),
        )

    exact_confidence = exact_n / (exact_n + 20.0)
    exact_rate = ((exact_wins + 20.0 * baseline_rate) / (exact_n + 20.0)
                  if exact_n else baseline_rate)
    exact_delta = exact_rate - baseline_rate
    arch_rate = ((arch_wins + 40.0 * baseline_rate) / (arch_n + 40.0)
                 if arch_n else baseline_rate)
    arch_delta = arch_rate - baseline_rate
    blended_delta = exact_confidence * exact_delta + (1.0 - exact_confidence) * 0.35 * arch_delta
    return {
        "against": enemy,
        "candidate_archetype": own_arch,
        "enemy_archetype": enemy_arch,
        "exact_n": exact_n,
        "exact_raw_rate": exact_wins / exact_n if exact_n else None,
        "exact_rate": exact_rate if exact_n else None,
        "exact_delta": exact_delta,
        "archetype_n": arch_n,
        "archetype_rate": arch_rate if arch_n else None,
        "archetype_delta": arch_delta,
        "blended_delta": blended_delta,
        "exact_confidence": exact_confidence,
    }


def _feature_values(bundle: dict, patch: str, role: str, candidate: str,
                    allies: list[str], enemies: list[str],
                    excluded: dict[str, dict[tuple, list[int]]] | None = None) -> list[float]:
    baseline = _baseline(bundle, patch, role, candidate, excluded)
    matchup_rows = [
        _matchup_stats(bundle, patch, role, candidate, enemy, float(baseline["rate"]), excluded)
        for enemy in enemies
    ]
    matchup_delta = (sum(float(row["blended_delta"]) for row in matchup_rows) / len(matchup_rows)
                     if matchup_rows else 0.0)
    exact_n = (sum(int(row["exact_n"]) for row in matchup_rows) / len(matchup_rows)
               if matchup_rows else 0.0)
    exact_confidence = (sum(float(row["exact_confidence"]) for row in matchup_rows) / len(matchup_rows)
                        if matchup_rows else 0.0)
    mapped_arch_rows = [row for row in matchup_rows if row["candidate_archetype"] and row["enemy_archetype"]]
    arch_delta = (sum(float(row["archetype_delta"]) for row in mapped_arch_rows) / len(mapped_arch_rows)
                  if mapped_arch_rows else 0.0)
    arch_n = (sum(int(row["archetype_n"]) for row in mapped_arch_rows) / len(mapped_arch_rows)
              if mapped_arch_rows else 0.0)
    candidate_arch = _archetype(bundle["archetypes"], role, candidate)

    categories = [patch, role, candidate_arch or "", candidate]
    categories.extend(sorted(allies)[:ALLY_SLOTS])
    categories.extend([""] * (ALLY_SLOTS - min(len(allies), ALLY_SLOTS)))
    categories.extend(sorted(enemies)[:ENEMY_SLOTS])
    categories.extend([""] * (ENEMY_SLOTS - min(len(enemies), ENEMY_SLOTS)))
    category_values = [
        float(bundle["category_maps"][name].get(value, 0))
        for name, value in zip(CATEGORICAL_FEATURES, categories)
    ]

    ally_arch_counts = {label: 0 for label in ARCHETYPE_LABELS}
    enemy_arch_counts = {label: 0 for label in ARCHETYPE_LABELS}
    for champion in allies:
        label = _archetype(bundle["archetypes"], role, champion)
        if label in ally_arch_counts:
            ally_arch_counts[label] += 1
    for champion in enemies:
        label = _archetype(bundle["archetypes"], role, champion)
        if label in enemy_arch_counts:
            enemy_arch_counts[label] += 1

    values = [
        float(baseline["delta"]), math.log1p(int(baseline["n"])),
        math.log1p(int(baseline["role_n"])), matchup_delta, math.log1p(exact_n),
        arch_delta, math.log1p(arch_n), exact_confidence,
        float(candidate_arch is not None),
        *(float(ally_arch_counts[label]) for label in ARCHETYPE_LABELS),
        *(float(enemy_arch_counts[label]) for label in ARCHETYPE_LABELS),
    ]
    return category_values + values


def _matrix_row(bundle: dict, patch: str, role: str, candidate: str,
                allies: list[str], enemies: list[str],
                excluded: dict[str, dict[tuple, list[int]]] | None = None) -> list[float]:
    return _feature_values(bundle, patch, role, candidate, allies, enemies, excluded)


@lru_cache(maxsize=4)
def _load_bundle(path: str, modified_ns: int) -> dict:
    del modified_ns
    return joblib.load(path)


def draft_options(model_path: Path = MODEL_PATH) -> dict[str, Any]:
    if not model_path.is_file():
        raise FileNotFoundError(f"Draft suggestion model is missing: {model_path}")
    bundle = _load_bundle(str(model_path), model_path.stat().st_mtime_ns)
    return {
        "model_version": bundle["version"],
        "roles": list(ROLES),
        "patches": bundle["patches"],
        "champions": sorted(bundle["name_map"].values(), key=str.casefold),
    }


def _resolve_names(values: list[str], name_map: dict[str, str], label: str) -> list[str]:
    resolved = []
    for value in values:
        if not isinstance(value, str) or not value.strip():
            raise DraftInputError(f"{label} champion names must be non-empty strings")
        name = name_map.get(value.strip().casefold())
        if name is None:
            raise DraftInputError(f"Unknown {label.lower()} champion: {value}")
        resolved.append(name)
    if len({name.casefold() for name in resolved}) != len(resolved):
        raise DraftInputError(f"{label} champions must not contain duplicates")
    return resolved


def _resolve_role_slots(slots: dict[str, str] | None, names: list[str],
                        name_map: dict[str, str], label: str) -> dict[str, str]:
    if slots is None:
        return {}
    resolved: dict[str, str] = {}
    for role, champion in slots.items():
        role = canonical_role(role)
        if role in resolved:
            raise DraftInputError(f"{label} roles must not contain duplicates")
        resolved[role] = _resolve_names([champion], name_map, label)[0]
    if len(set(resolved.values())) != len(resolved) or set(resolved.values()) != set(names):
        raise DraftInputError(f"{label} role slots must match the selected champions exactly")
    return resolved


def _jungle_stats(enemy: str, counts: tuple[int, int], baseline_rate: float) -> dict[str, Any]:
    games, wins = counts
    rate = (wins + 20.0 * baseline_rate) / (games + 20.0)
    delta = rate - baseline_rate
    return {
        "against": enemy, "n": games,
        "raw_win_rate": wins / games if games else None,
        "win_rate": rate if games else None,
        "delta": delta,
        "blended_delta": delta * games / (games + 20.0),
    }


def recommend(role: str, allied_champions: list[str], enemy_champions: list[str],
              patch: str | None = None, limit: int = 10,
              model_path: Path = MODEL_PATH, *,
              allied_roles: dict[str, str] | None = None,
              enemy_roles: dict[str, str] | None = None,
              banned_champions: list[str] | None = None,
              personal_pool: list[str] | None = None) -> dict[str, Any]:
    if not model_path.is_file():
        raise FileNotFoundError(f"Draft suggestion model is missing: {model_path}")
    bundle = _load_bundle(str(model_path), model_path.stat().st_mtime_ns)
    role = canonical_role(role)
    available_patches = bundle["patches"]
    selected_patch = canonical_patch(patch) if patch else available_patches[-1]
    if selected_patch not in available_patches:
        raise DraftInputError(
            f"No draft model data for patch {selected_patch}; available patches: {', '.join(available_patches)}"
        )
    if len(allied_champions) > ALLY_SLOTS or len(enemy_champions) > ENEMY_SLOTS:
        raise DraftInputError("A draft can include at most four allied and five enemy champions")
    name_map = bundle["name_map"]
    allies = _resolve_names(allied_champions, name_map, "Allied")
    enemies = _resolve_names(enemy_champions, name_map, "Enemy")
    bans = _resolve_names(banned_champions or [], name_map, "Banned")
    if {name.casefold() for name in allies} & {name.casefold() for name in enemies}:
        raise DraftInputError("A champion cannot be both allied and enemy")
    if set(bans) & set(allies + enemies):
        raise DraftInputError("A banned champion cannot also be picked")
    ally_slots = _resolve_role_slots(allied_roles, allies, name_map, "Allied")
    enemy_slots = _resolve_role_slots(enemy_roles, enemies, name_map, "Enemy")
    if role in ally_slots:
        raise DraftInputError("The target role must not contain an allied champion")

    pool = bundle["champions_by_role"].get(role, [])
    drafted = {name.casefold() for name in allies + enemies + bans}
    undrafted = [name for name in pool if name.casefold() not in drafted]
    baselines = {name: _baseline(bundle, selected_patch, role, name) for name in undrafted}
    role_pick_rates = {
        name: int(baseline["n"]) / int(baseline["role_n"]) if baseline["role_n"] else 0.0
        for name, baseline in baselines.items()
    }
    candidates = [
        name for name in undrafted
        if int(baselines[name]["n"]) >= MIN_CANDIDATE_GAMES
        and role_pick_rates[name] >= MIN_ROLE_PICK_RATE
    ]
    result: dict[str, Any] = {
        "model_version": bundle["version"],
        "role": role,
        "patch": selected_patch,
        "confidence_note": (
            "Heuristic based on candidate-role, direct lane, archetype and enemy-jungler sample sizes; "
            "not a confidence interval."
        ),
        "score_note": (
            "Heuristic draft/matchup score, not a win probability. Lane and jungle matchup deltas "
            "are weighted above baseline and model components. Jungle data uses the full indexed "
            "dataset and may overlap model evaluation matches."
        ),
        "filtering": {
            "minimum_candidate_role_games": MIN_CANDIDATE_GAMES,
            "minimum_role_pick_rate": MIN_ROLE_PICK_RATE,
            "undrafted_candidates": len(undrafted),
            "filtered_candidates": len(undrafted) - len(candidates),
            "eligible_candidates": len(candidates),
        },
        "recommendations": [],
    }
    if personal_pool is not None:
        selected = _resolve_names(personal_pool, name_map, "Pool")
        unavailable = []
        for name in selected:
            baseline = _baseline(bundle, selected_patch, role, name)
            games = int(baseline["n"])
            pick_rate = games / int(baseline["role_n"]) if baseline["role_n"] else 0.0
            if name.casefold() in drafted:
                reason = "picked or banned"
            elif name not in candidates:
                reason = "below sample or pick-rate floor"
            else:
                continue
            unavailable.append({"champion": name, "reason": reason, "games": games, "pick_rate": pick_rate})
        result["personal_pool"] = {"unavailable": unavailable, "recommendations": []}
    if not candidates:
        return result

    lane_enemy = enemy_slots.get(role)
    jungle_enemy = enemy_slots.get("JUNGLE") if role != "JUNGLE" else None
    jungle_counts = (
        explorer_data.enemy_jungle_matchups(selected_patch, role, jungle_enemy)
        if jungle_enemy else {}
    )
    matrix = np.asarray([
        _matrix_row(bundle, selected_patch, role, candidate, allies, enemies)
        for candidate in candidates
    ], dtype=np.float32)
    raw_probabilities = bundle["model"].predict_proba(matrix)[:, 1]
    if bundle["calibration_method"] == "isotonic":
        probabilities = bundle["calibrator"].predict(raw_probabilities)
    else:
        probabilities = bundle["calibrator"].predict_proba(
            raw_probabilities.reshape(-1, 1)
        )[:, 1]
    probabilities = np.clip(probabilities, 0.0, 1.0)
    recommendations = []
    for candidate, probability in zip(candidates, probabilities):
        baseline = baselines[candidate]
        context = [
            _matchup_stats(bundle, selected_patch, role, candidate, enemy, float(baseline["rate"]))
            for enemy in enemies
        ]
        lane = next((row for row in context if row["against"] == lane_enemy), None)
        jungle = (
            _jungle_stats(jungle_enemy, jungle_counts.get(candidate, (0, 0)), float(baseline["rate"]))
            if jungle_enemy else None
        )
        components = {
            "model": MODEL_WEIGHT * (float(probability) - 0.5),
            "baseline": BASELINE_WEIGHT * float(baseline["delta"]),
            "lane": LANE_WEIGHT * float(lane["blended_delta"]) if lane else 0.0,
            "jungle": JUNGLE_WEIGHT * float(jungle["blended_delta"]) if jungle else 0.0,
        }
        exact_n = sum(int(row["exact_n"]) for row in context)
        arch_rows = [row for row in context if row["candidate_archetype"] and row["enemy_archetype"]]
        arch_n = sum(int(row["archetype_n"]) for row in arch_rows)
        effective_n = (
            int(baseline["n"])
            + (int(lane["exact_n"]) + 0.35 * int(lane["archetype_n"]) if lane else 0)
            + (0.5 * int(jungle["n"]) if jungle else 0)
        )
        confidence = 1.0 - math.exp(-effective_n / 250.0)
        recommendations.append({
            "champion": candidate,
            "score": 100.0 * sum(components.values()),
            "model_probability": float(probability),
            "baseline_win_rate": float(baseline["rate"]),
            "score_components": {name: 100.0 * value for name, value in components.items()},
            "sample_size_confidence": float(confidence),
            "role_pick_rate": role_pick_rates[candidate],
            "low_sample": (
                int(baseline["n"]) < LOW_SAMPLE_GAMES
                or role_pick_rates[candidate] < LOW_SAMPLE_PICK_RATE
            ),
            "sample_sizes": {
                "candidate_role_baseline": int(baseline["n"]),
                "role_baseline": int(baseline["role_n"]),
                "exact_matchups": exact_n,
                "archetype_matchups": arch_n,
            },
            "matchup_context": {
                "candidate_archetype": _archetype(bundle["archetypes"], role, candidate),
                "prior_delta": float(sum(float(row["blended_delta"]) for row in context) / len(context))
                if context else 0.0,
                "lane": lane,
                "jungle": jungle,
                "exact": [{
                    "against": row["against"], "n": int(row["exact_n"]),
                    "raw_win_rate": row["exact_raw_rate"],
                    "win_rate": row["exact_rate"],
                    "delta": float(row["exact_delta"]),
                } for row in context],
                "archetypes": [{
                    "candidate": row["candidate_archetype"],
                    "against": row["enemy_archetype"],
                    "n": int(row["archetype_n"]),
                    "win_rate": row["archetype_rate"],
                    "delta": float(row["archetype_delta"]),
                } for row in context if row["candidate_archetype"] and row["enemy_archetype"]],
            },
        })

    def rank_key(row: dict[str, Any]) -> tuple[float, float, int, float]:
        return (
            -row["score"], -row["sample_size_confidence"],
            -row["sample_sizes"]["candidate_role_baseline"], -row["baseline_win_rate"],
        )

    random.Random(0).shuffle(recommendations)
    recommendations.sort(key=rank_key)
    previous_key = None
    rank = 0
    for index, row in enumerate(recommendations):
        key = rank_key(row)
        if key != previous_key:
            rank = index + 1
        row["rank"] = rank
        previous_key = key
    if personal_pool is not None:
        selected_set = set(selected)
        personal = []
        previous_key = None
        rank = 0
        for row in recommendations:
            if row["champion"] not in selected_set:
                continue
            key = rank_key(row)
            if key != previous_key:
                rank = len(personal) + 1
            personal.append({**row, "rank": rank})
            previous_key = key
        result["personal_pool"]["recommendations"] = personal
    result["recommendations"] = recommendations[:max(1, int(limit))]
    return result


def load_archetypes(path: Path = ARCHETYPES_PATH) -> dict:
    with path.open(encoding="utf-8") as handle:
        value = json.load(handle)
    if not isinstance(value, dict):
        raise ValueError(f"Archetype mapping must be a role-keyed object: {path}")
    for role, champions in value.items():
        if role not in ROLES or not isinstance(champions, dict):
            raise ValueError(f"Invalid archetype mapping for role {role!r}")
        if any(not isinstance(champion, str) or not isinstance(label, str)
               for champion, label in champions.items()):
            raise ValueError(f"Archetype mapping for {role} must contain champion and label strings")
    return value
