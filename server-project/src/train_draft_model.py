#!/usr/bin/env python3
"""Train and evaluate the separate patch-aware champion draft suggestion model."""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import random
import re
import tempfile
from collections import Counter
from pathlib import Path
from typing import Any, Iterator

import duckdb
import joblib
import numpy as np
from lightgbm import LGBMClassifier
from sklearn.calibration import IsotonicRegression
from sklearn.linear_model import LogisticRegression
from sklearn.metrics import log_loss, roc_auc_score
import yaml

if __package__:
    from . import draft_suggestions as drafts
else:
    import draft_suggestions as drafts


ROOT = Path(__file__).resolve().parents[1]
MODEL_DIR = ROOT / "models" / "draft_suggestions" / "v1"
MATCHES_INDEX = ROOT / "data" / "processed" / "matches_index.parquet"
REQUIRED_COLUMNS = {"match_id", "game_version", "blue_win", "roster"}


def _default_index() -> Path:
    paths_file = ROOT / "config" / "paths.yaml"
    if not paths_file.is_file():
        return MATCHES_INDEX
    with paths_file.open(encoding="utf-8") as handle:
        paths = yaml.safe_load(handle) or {}
    processed = Path(paths.get("processed_dir", "data/processed/frames.parquet")).expanduser()
    return processed.parent / "matches_index.parquet"


def _schema(connection: duckdb.DuckDBPyConnection, path: Path) -> dict[str, str]:
    result = connection.execute("DESCRIBE SELECT * FROM read_parquet(?)", [str(path)]).fetchall()
    columns = {row[0]: row[1].upper() for row in result}
    missing = REQUIRED_COLUMNS - columns.keys()
    if missing:
        raise ValueError(f"Match index is missing required columns: {', '.join(sorted(missing))}")
    expected = {
        "match_id": "VARCHAR",
        "game_version": "VARCHAR",
        "blue_win": "BOOLEAN",
    }
    for column, expected_type in expected.items():
        if expected_type not in columns[column]:
            raise ValueError(
                f"Match index column {column!r} must be {expected_type}; found {columns[column]}"
            )
    roster_type = columns["roster"]
    if "STRUCT" not in roster_type or not ("[]" in roster_type or "LIST" in roster_type):
        raise ValueError(
            f"Match index column 'roster' must be a list of participant structs; found {roster_type}"
        )
    return columns


def _normalize_roster(raw: Any) -> list[dict[str, Any]]:
    if not isinstance(raw, (list, tuple)):
        return []
    roster = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        try:
            team_id = int(item.get("team_id"))
            role = drafts.canonical_role(str(item.get("role") or ""))
        except (TypeError, ValueError, drafts.DraftInputError):
            continue
        champion = item.get("champion")
        if not isinstance(champion, str) or not champion.strip():
            continue
        champion = champion.strip()
        if team_id not in (100, 200):
            continue
        roster.append({
            "participant_id": item.get("participant_id"),
            "team_id": team_id,
            "role": role,
            "champion": champion,
        })
    return roster


def _matches(connection: duckdb.DuckDBPyConnection, path: Path) -> Iterator[tuple[str, str, bool, list[dict]]]:
    cursor = connection.execute(
        """SELECT match_id, game_version, blue_win, roster
           FROM read_parquet(?)
           WHERE match_id IS NOT NULL AND game_version IS NOT NULL
             AND blue_win IS NOT NULL AND roster IS NOT NULL""",
        [str(path)],
    )
    while True:
        batch = cursor.fetchmany(512)
        if not batch:
            break
        for match_id, game_version, blue_win, raw_roster in batch:
            if not isinstance(game_version, str):
                continue
            try:
                patch = drafts.canonical_patch(game_version)
            except drafts.DraftInputError:
                continue
            roster = _normalize_roster(raw_roster)
            if roster:
                yield str(match_id), patch, bool(blue_win), roster


def _stable_split(match_ids: list[str], test_size: float,
                  validation_size: float) -> tuple[set[str], set[str], set[str]]:
    if not 0.0 < test_size < 0.5 or not 0.0 < validation_size < 0.5:
        raise ValueError("test_size and validation_size must be greater than 0 and less than 0.5")
    if test_size + validation_size >= 0.5:
        raise ValueError("test_size and validation_size must sum to less than 0.5")
    if len(match_ids) < 20:
        raise ValueError(f"Need at least 20 indexed matches with valid rosters; found {len(match_ids)}")
    ordered = sorted(
        match_ids,
        key=lambda value: hashlib.sha256(value.encode("utf-8")).digest(),
    )
    test_count = max(1, int(round(len(ordered) * test_size)))
    validation_count = max(1, int(round(len(ordered) * validation_size)))
    if len(ordered) - test_count - validation_count < 10:
        raise ValueError("Grouped split must leave at least 10 training matches")
    train_end = len(ordered) - test_count - validation_count
    validation_end = len(ordered) - test_count
    return (
        set(ordered[:train_end]),
        set(ordered[train_end:validation_end]),
        set(ordered[validation_end:]),
    )


def _unique_lane_players(roster: list[dict], team_id: int) -> dict[str, dict]:
    counts = Counter(
        player["role"] for player in roster if player["team_id"] == team_id
    )
    return {
        role: player
        for player in roster if player["team_id"] == team_id
        for role in [player["role"]]
        if counts[role] == 1
    }


def _match_prior_counts(roster: list[dict], patch: str, blue_win: bool,
                        archetypes: dict) -> dict[str, dict[tuple, list[int]]]:
    counts = {name: {} for name in ("baseline", "role", "exact", "archetype")}
    lanes = {team: _unique_lane_players(roster, team) for team in (100, 200)}
    for player in roster:
        role = player["role"]
        champion = player["champion"]
        won = blue_win == (player["team_id"] == 100)
        drafts._add_count(counts["baseline"], (patch, role, champion), won)
        drafts._add_count(counts["role"], (patch, role), won)
        enemy = lanes[200 if player["team_id"] == 100 else 100].get(role)
        if enemy is None or lanes[player["team_id"]].get(role, {}).get("champion") != champion:
            continue
        drafts._add_count(
            counts["exact"], (patch, role, champion, enemy["champion"]), won
        )
        own_arch = drafts._archetype(archetypes, role, champion)
        enemy_arch = drafts._archetype(archetypes, role, enemy["champion"])
        if own_arch and enemy_arch:
            drafts._add_count(
                counts["archetype"], (patch, role, own_arch, enemy_arch), won
            )
    return counts


def _merge_counts(target: dict, additions: dict) -> None:
    for key, value in additions.items():
        count = target.setdefault(key, [0, 0])
        count[0] += value[0]
        count[1] += value[1]


def _make_priors(path: Path, train_ids: set[str], validation_ids: set[str],
                 test_ids: set[str], archetypes: dict) -> tuple[dict, dict, dict, dict, dict, dict, dict]:
    champions_by_role: dict[str, set[str]] = {role: set() for role in drafts.ROLES}
    patches = set()
    counts = {name: {} for name in ("baseline", "role", "exact", "archetype")}
    valid_match_count = 0
    train_match_count = 0
    train_rows = validation_rows = test_rows = 0
    train_match_count = validation_match_count = test_match_count = 0

    connection = duckdb.connect(config={"threads": 2, "memory_limit": "1GB"})
    try:
        for match_id, patch, blue_win, roster in _matches(connection, path):
            patches.add(patch)
            valid_match_count += 1
            for player in roster:
                champions_by_role[player["role"]].add(player["champion"])
            is_train = match_id in train_ids
            if is_train:
                train_match_count += 1
                train_rows += len(roster)
            elif match_id in validation_ids:
                validation_match_count += 1
                validation_rows += len(roster)
                continue
            elif match_id in test_ids:
                test_match_count += 1
                test_rows += len(roster)
                continue
            else:
                continue

            match_counts = _match_prior_counts(roster, patch, blue_win, archetypes)
            for name in counts:
                _merge_counts(counts[name], match_counts[name])
    finally:
        connection.close()

    if not patches:
        raise ValueError("The match index contains no valid major.minor patches and participant rosters")
    if (train_match_count < 10 or validation_match_count < 5 or test_match_count < 5):
        raise ValueError("The grouped split must contain at least 10 train, 5 validation and 5 test matches")
    return (
        {name: dict(value) for name, value in counts.items()},
        champions_by_role,
        sorted(patches, key=lambda value: tuple(int(part) for part in value.split("."))),
        valid_match_count,
        train_rows,
        validation_rows,
        test_rows,
    )


def _sample_context(match_id: str, role: str, team_id: int, participant_id: Any,
                    allies: list[str], enemies: list[str]) -> tuple[list[str], list[str]]:
    seed_text = f"{match_id}|{role}|{team_id}|{participant_id}"
    seed = int.from_bytes(hashlib.sha256(seed_text.encode("utf-8")).digest()[:8], "big")
    rng = random.Random(seed)

    def partial(values: list[str]) -> list[str]:
        count = rng.randint(0, len(values))
        return sorted(rng.sample(values, count))

    return partial(allies), partial(enemies)


def _category_maps(patches: list[str], champions_by_role: dict, archetypes: dict) -> dict[str, dict[str, int]]:
    champions = sorted({champion for values in champions_by_role.values() for champion in values})
    archetype_values = sorted({
        label for role_values in archetypes.values() for label in role_values.values()
    })
    values = {
        "patch": patches,
        "role": list(drafts.ROLES),
        "candidate_archetype": archetype_values,
        "candidate": champions,
    }
    values.update({f"ally_{index}": champions for index in range(1, drafts.ALLY_SLOTS + 1)})
    values.update({f"enemy_{index}": champions for index in range(1, drafts.ENEMY_SLOTS + 1)})
    return {
        feature: {value: index + 1 for index, value in enumerate(options)}
        for feature, options in values.items()
    }


def _iter_examples(path: Path, train_ids: set[str], validation_ids: set[str],
                   test_ids: set[str],
                   bundle: dict) -> Iterator[tuple[str, str, int, bool, list[float]]]:
    connection = duckdb.connect(config={"threads": 2, "memory_limit": "1GB"})
    try:
        for match_id, patch, blue_win, roster in _matches(connection, path):
            if match_id not in train_ids and match_id not in validation_ids and match_id not in test_ids:
                continue
            excluded = (
                _match_prior_counts(roster, patch, blue_win, bundle["archetypes"])
                if match_id in train_ids else None
            )
            teams = {team: [player for player in roster if player["team_id"] == team]
                     for team in (100, 200)}
            for player in roster:
                role = player["role"]
                team_id = player["team_id"]
                allies = [item["champion"] for item in teams[team_id]
                          if item is not player]
                enemies = [item["champion"] for item in teams[200 if team_id == 100 else 100]]
                allies, enemies = _sample_context(
                    match_id, role, team_id, player["participant_id"], allies, enemies
                )
                row = drafts._matrix_row(
                    bundle, patch, role, player["champion"], allies, enemies, excluded
                )
                yield (
                    match_id, role, team_id, blue_win == (team_id == 100), row
                )
    finally:
        connection.close()


def _evaluation(labels: np.ndarray, probabilities: np.ndarray,
                match_ids: list[str], roles: list[str], teams: np.ndarray) -> dict:
    result: dict[str, Any] = {
        "rows": int(len(labels)),
        "log_loss": float(log_loss(labels, np.clip(probabilities, 1e-7, 1.0 - 1e-7), labels=[0, 1])),
        "roc_auc": float(roc_auc_score(labels, probabilities)) if len(np.unique(labels)) == 2 else None,
    }
    pairs: dict[tuple[str, str], dict[int, tuple[float, bool]]] = {}
    for match_id, role, team, probability, won in zip(match_ids, roles, teams, probabilities, labels):
        key = (match_id, role)
        pair = pairs.setdefault(key, {})
        if int(team) in pair:
            pair[int(team)] = (float("nan"), False)
        else:
            pair[int(team)] = (float(probability), bool(won))
    comparisons = []
    for pair in pairs.values():
        if 100 not in pair or 200 not in pair:
            continue
        blue_score, blue_won = pair[100]
        red_score, red_won = pair[200]
        if not math.isfinite(blue_score) or not math.isfinite(red_score) or blue_won == red_won:
            continue
        winner_score, loser_score = (blue_score, red_score) if blue_won else (red_score, blue_score)
        comparisons.append(1.0 if winner_score > loser_score else 0.5 if winner_score == loser_score else 0.0)
    result["top_1_accuracy"] = float(np.mean(comparisons)) if comparisons else None
    result["top_1_comparisons"] = len(comparisons)
    return result


def _fit_calibrator(labels: np.ndarray, probabilities: np.ndarray) -> tuple[Any, str]:
    if len(np.unique(labels)) != 2:
        raise ValueError("The calibration split must contain both winners and losers")
    if len(labels) >= 10_000:
        calibrator = IsotonicRegression(out_of_bounds="clip")
        calibrator.fit(probabilities, labels)
        return calibrator, "isotonic"
    calibrator = LogisticRegression(C=1.0, solver="lbfgs", random_state=42)
    calibrator.fit(probabilities.reshape(-1, 1), labels)
    return calibrator, "sigmoid"


def _calibrated(calibrator: Any, probabilities: np.ndarray, method: str) -> np.ndarray:
    if method == "isotonic":
        calibrated = calibrator.predict(probabilities)
    else:
        calibrated = calibrator.predict_proba(probabilities.reshape(-1, 1))[:, 1]
    return np.clip(calibrated, 0.0, 1.0)


def train(
    input_path: Path,
    output_dir: Path,
    version: str = "v1",
    test_size: float = 0.15,
    n_estimators: int = 30,
    archetypes_path: Path = drafts.ARCHETYPES_PATH,
    validation_size: float = 0.15,
) -> dict:
    input_path = input_path.expanduser().resolve()
    output_dir = output_dir.expanduser().resolve()
    if not input_path.is_file():
        raise FileNotFoundError(f"Indexed match Parquet not found: {input_path}")
    if not re.fullmatch(r"[A-Za-z0-9._-]+", version):
        raise ValueError("version may contain only letters, numbers, '.', '_' and '-'")
    if n_estimators < 1:
        raise ValueError("n_estimators must be positive")
    if output_dir.exists():
        raise FileExistsError(f"Model output already exists; choose a new version/path: {output_dir}")
    archetypes = drafts.load_archetypes(archetypes_path)

    connection = duckdb.connect(config={"threads": 2, "memory_limit": "1GB"})
    try:
        _schema(connection, input_path)
        match_ids = [str(row[0]) for row in connection.execute(
            "SELECT DISTINCT match_id FROM read_parquet(?) "
            "WHERE match_id IS NOT NULL AND game_version IS NOT NULL AND blue_win IS NOT NULL",
            [str(input_path)],
        ).fetchall()]
        duplicate = connection.execute(
            "SELECT match_id FROM read_parquet(?) WHERE match_id IS NOT NULL "
            "GROUP BY match_id HAVING COUNT(*) > 1 LIMIT 1",
            [str(input_path)],
        ).fetchone()
        if duplicate:
            raise ValueError(f"Match index contains duplicate match_id: {duplicate[0]}")
    finally:
        connection.close()
    train_ids, validation_ids, test_ids = _stable_split(
        match_ids, test_size, validation_size
    )
    (priors, champions_by_role, patches, valid_matches,
     expected_train_rows, expected_validation_rows, expected_test_rows) = _make_priors(
        input_path, train_ids, validation_ids, test_ids, archetypes
    )
    category_maps = _category_maps(patches, champions_by_role, archetypes)
    bundle = {
        "version": version,
        "model": None,
        "calibrator": None,
        "calibration_method": None,
        "category_maps": category_maps,
        "champions_by_role": {
            role: sorted(values, key=str.casefold)
            for role, values in champions_by_role.items()
        },
        "name_map": {
            champion.casefold(): champion
            for values in champions_by_role.values() for champion in values
        },
        "patches": patches,
        "archetypes": archetypes,
        "priors": priors,
        "feature_names": list(drafts.FEATURE_NAMES),
    }

    feature_count = len(drafts.FEATURE_NAMES)
    train_x = np.empty((expected_train_rows, feature_count), dtype=np.float32)
    train_y = np.empty(expected_train_rows, dtype=np.int8)
    validation_x = np.empty((expected_validation_rows, feature_count), dtype=np.float32)
    validation_y = np.empty(expected_validation_rows, dtype=np.int8)
    test_x = np.empty((expected_test_rows, feature_count), dtype=np.float32)
    test_y = np.empty(expected_test_rows, dtype=np.int8)
    validation_match_ids: list[str] = []
    validation_roles: list[str] = []
    validation_teams: list[int] = []
    test_match_ids: list[str] = []
    test_roles: list[str] = []
    test_teams: list[int] = []
    train_index = validation_index = test_index = 0
    for match_id, role, team_id, won, row in _iter_examples(
        input_path, train_ids, validation_ids, test_ids, bundle
    ):
        if match_id in train_ids:
            train_x[train_index] = row
            train_y[train_index] = int(won)
            train_index += 1
        elif match_id in validation_ids:
            validation_x[validation_index] = row
            validation_y[validation_index] = int(won)
            validation_match_ids.append(match_id)
            validation_roles.append(role)
            validation_teams.append(team_id)
            validation_index += 1
        else:
            test_x[test_index] = row
            test_y[test_index] = int(won)
            test_match_ids.append(match_id)
            test_roles.append(role)
            test_teams.append(team_id)
            test_index += 1
    if (train_index != expected_train_rows or validation_index != expected_validation_rows
            or test_index != expected_test_rows):
        raise ValueError(
            "Indexed participant count changed while reading the dataset "
            f"(expected train/validation/test {expected_train_rows}/{expected_validation_rows}/"
            f"{expected_test_rows}, found {train_index}/{validation_index}/{test_index})"
        )
    if any(len(np.unique(labels)) != 2 for labels in (train_y, validation_y, test_y)):
        raise ValueError("Train, validation and test splits must each contain wins and losses")

    model = LGBMClassifier(
        objective="binary",
        n_estimators=n_estimators,
        learning_rate=0.05,
        num_leaves=15,
        max_depth=4,
        min_child_samples=200,
        reg_lambda=2.0,
        colsample_bytree=0.9,
        subsample=0.85,
        subsample_freq=1,
        random_state=42,
        n_jobs=max(1, min(4, os.cpu_count() or 1)),
        verbosity=-1,
    )
    model.fit(
        train_x, train_y,
        categorical_feature=list(range(len(drafts.CATEGORICAL_FEATURES))),
    )
    bundle["model"] = model
    validation_raw = model.predict_proba(validation_x)[:, 1]
    calibrator, calibration_method = _fit_calibrator(validation_y, validation_raw)
    bundle["calibrator"] = calibrator
    bundle["calibration_method"] = calibration_method
    test_raw = model.predict_proba(test_x)[:, 1]
    test_probabilities = _calibrated(calibrator, test_raw, calibration_method)
    validation_probabilities = _calibrated(calibrator, validation_raw, calibration_method)
    test_evaluation = _evaluation(
        test_y, test_probabilities, test_match_ids, test_roles,
        np.asarray(test_teams, dtype=np.int16),
    )
    metrics = {
        "model_version": version,
        "dataset": input_path.name,
        "valid_matches": valid_matches,
        "train_matches": len(train_ids),
        "validation_matches": len(validation_ids),
        "test_matches": len(test_ids),
        "train_rows": int(train_index),
        "validation_rows": int(validation_index),
        "test_rows": int(test_index),
        "patches": patches,
        "evaluation": test_evaluation,
        "raw_test_evaluation": _evaluation(
            test_y, test_raw, test_match_ids, test_roles,
            np.asarray(test_teams, dtype=np.int16),
        ),
        "calibration": {
            "method": calibration_method,
            "validation_rows": int(validation_index),
            "validation_log_loss": float(log_loss(
                validation_y,
                np.clip(validation_probabilities, 1e-7, 1.0 - 1e-7),
                labels=[0, 1],
            )),
        },
        "split": {
            "method": "deterministic SHA-256 grouped train/validation/test split by match_id",
            "test_fraction": test_size,
            "validation_fraction": validation_size,
            "random_state": 42,
        },
    }
    metadata = {
        "model_version": version,
        "feature_names": list(drafts.FEATURE_NAMES),
        "categorical_features": list(drafts.CATEGORICAL_FEATURES),
        "numeric_features": list(drafts.NUMERIC_FEATURES),
        "patches": patches,
        "roles": list(drafts.ROLES),
        "champions_by_role": bundle["champions_by_role"],
        "curated_archetypes": archetypes,
        "prior_smoothing": {
            "candidate_baseline_games": 12,
            "exact_matchup_games": 20,
            "archetype_matchup_games": 40,
            "archetype_prior_weight": 0.35,
        },
        "prior_fit": "Patch-specific priors use training matches only; each training row excludes its own match.",
        "calibration_method": calibration_method,
    }

    output_dir.parent.mkdir(parents=True, exist_ok=True)
    temporary = Path(tempfile.mkdtemp(prefix=f".{output_dir.name}-", dir=output_dir.parent))
    try:
        joblib.dump(bundle, temporary / "model.joblib", compress=3)
        for name, value in (("metrics.json", metrics), ("metadata.json", metadata)):
            with (temporary / name).open("w", encoding="utf-8") as handle:
                json.dump(value, handle, indent=2, ensure_ascii=False, allow_nan=False)
                handle.write("\n")
        os.replace(temporary, output_dir)
    finally:
        if temporary.exists():
            for child in temporary.iterdir():
                child.unlink()
            temporary.rmdir()
    return metrics


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", type=Path, default=_default_index(),
                        help="matches_index.parquet from src/build_indexes.py")
    parser.add_argument("--output-dir", type=Path, default=MODEL_DIR)
    parser.add_argument("--version", default="v1")
    parser.add_argument("--test-size", type=float, default=0.15)
    parser.add_argument("--validation-size", type=float, default=0.15)
    parser.add_argument("--n-estimators", type=int, default=30)
    parser.add_argument("--archetypes", type=Path, default=drafts.ARCHETYPES_PATH)
    args = parser.parse_args()
    metrics = train(
        args.input, args.output_dir, args.version, args.test_size,
        args.n_estimators, args.archetypes, args.validation_size,
    )
    print(json.dumps(metrics, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
