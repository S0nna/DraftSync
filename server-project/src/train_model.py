#!/usr/bin/env python3
"""Train group-split win-probability models and save calibration/evaluation outputs."""
from __future__ import annotations

import argparse
import json
import math
import shutil
from pathlib import Path
from typing import Any

import joblib
import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np
import polars as pl
import yaml
from lightgbm import LGBMClassifier
from sklearn.calibration import IsotonicRegression, calibration_curve
from sklearn.impute import SimpleImputer
from sklearn.linear_model import LogisticRegression
from sklearn.metrics import (
    accuracy_score,
    brier_score_loss,
    log_loss,
    roc_auc_score,
)
from sklearn.model_selection import GroupShuffleSplit
from sklearn.pipeline import make_pipeline
from sklearn.preprocessing import StandardScaler


ROOT = Path(__file__).resolve().parents[1]
NUMERIC_TYPES = {
    pl.Int8, pl.Int16, pl.Int32, pl.Int64,
    pl.UInt8, pl.UInt16, pl.UInt32, pl.UInt64,
    pl.Float32, pl.Float64,
}


def _settings() -> tuple[dict[str, Any], dict[str, Any]]:
    with (ROOT / "config" / "paths.yaml").open(encoding="utf-8") as handle:
        paths = yaml.safe_load(handle)
    with (ROOT / "config" / "features.yaml").open(encoding="utf-8") as handle:
        features = yaml.safe_load(handle)
    return paths, features


def _minute_interactions(values: np.ndarray, columns: list[str]) -> np.ndarray:
    minute_index = columns.index("minute")
    minute = values[:, minute_index : minute_index + 1]
    other_indices = [index for index, name in enumerate(columns) if name != "minute"]
    interactions = values[:, other_indices] * minute
    squared = minute * minute
    return np.column_stack((values, interactions, squared))


def _metrics(y_true: np.ndarray, probabilities: np.ndarray) -> dict[str, float | int | None]:
    result: dict[str, float | int | None] = {
        "rows": int(len(y_true)),
        "log_loss": float(log_loss(y_true, probabilities, labels=[0, 1])),
        "brier_score": float(brier_score_loss(y_true, probabilities)),
        "accuracy": float(accuracy_score(y_true, probabilities >= 0.5)),
        "roc_auc": None,
    }
    if len(np.unique(y_true)) == 2:
        result["roc_auc"] = float(roc_auc_score(y_true, probabilities))
    return result


def _bucket(minute: float) -> str | None:
    if 5 <= minute < 10:
        return "5m"
    if 10 <= minute < 15:
        return "10m"
    if 15 <= minute < 20:
        return "15m"
    if 20 <= minute < 25:
        return "20m"
    if 25 <= minute < 30:
        return "25m"
    if minute >= 30:
        return "30m+"
    return None


def _calibration_report(
    minute: np.ndarray,
    y_true: np.ndarray,
    probabilities: np.ndarray,
) -> tuple[dict[str, Any], dict[str, Any]]:
    buckets: dict[str, Any] = {}
    for label in ("5m", "10m", "15m", "20m", "25m", "30m+"):
        indices = np.array([_bucket(value) == label for value in minute])
        buckets[label] = (
            _metrics(y_true[indices], probabilities[indices])
            if indices.any()
            else {"rows": 0, "log_loss": None, "brier_score": None, "accuracy": None, "roc_auc": None}
        )
    phases = {}
    for label, lower, upper in (("early_5_14m", 5, 15), ("mid_15_24m", 15, 25), ("late_25m_plus", 25, math.inf)):
        indices = (minute >= lower) & (minute < upper)
        phases[label] = (
            _metrics(y_true[indices], probabilities[indices])
            if indices.any()
            else {"rows": 0, "log_loss": None, "brier_score": None, "accuracy": None, "roc_auc": None}
        )
    return buckets, phases


def _split_by_match(frame: pl.DataFrame, config: dict[str, Any]) -> tuple[pl.DataFrame, pl.DataFrame, pl.DataFrame]:
    match_ids = frame.get_column("match_id").unique().sort().to_list()
    if len(match_ids) < 10:
        raise ValueError(f"Need at least 10 unique matches for grouped train/validation/test splits; got {len(match_ids)}")
    test_size = float(config.get("test_size", 0.1))
    validation_size = float(config.get("validation_size", 0.1))
    if test_size <= 0 or validation_size <= 0 or test_size + validation_size >= 1:
        raise ValueError("test_size and validation_size must be positive and sum to less than one")

    match_array = np.asarray(match_ids, dtype=object)
    test_splitter = GroupShuffleSplit(
        n_splits=1,
        test_size=test_size,
        random_state=int(config.get("random_state", 42)),
    )
    train_validation_idx, test_idx = next(
        test_splitter.split(match_array, groups=match_array)
    )
    remaining = match_array[train_validation_idx]
    relative_validation_size = validation_size / (1.0 - test_size)
    validation_splitter = GroupShuffleSplit(
        n_splits=1,
        test_size=relative_validation_size,
        random_state=int(config.get("random_state", 42)) + 1,
    )
    train_idx, validation_idx = next(
        validation_splitter.split(remaining, groups=remaining)
    )
    train_ids = remaining[train_idx].tolist()
    validation_ids = remaining[validation_idx].tolist()
    test_ids = match_array[test_idx].tolist()
    return (
        frame.filter(pl.col("match_id").is_in(train_ids)),
        frame.filter(pl.col("match_id").is_in(validation_ids)),
        frame.filter(pl.col("match_id").is_in(test_ids)),
    )


def _calibrate(
    y_validation: np.ndarray,
    raw_probabilities: np.ndarray,
) -> tuple[Any, str]:
    if len(np.unique(y_validation)) < 2:
        raise ValueError("Validation split must contain both winner classes for calibration")
    if len(y_validation) >= 10_000:
        calibrator = IsotonicRegression(out_of_bounds="clip")
        calibrator.fit(raw_probabilities, y_validation)
        return calibrator, "isotonic"
    calibrator = LogisticRegression(C=1.0, solver="lbfgs", random_state=42)
    calibrator.fit(raw_probabilities.reshape(-1, 1), y_validation)
    return calibrator, "sigmoid"


def _calibrated(
    calibrator: Any,
    probabilities: np.ndarray,
    method: str,
) -> np.ndarray:
    if method == "isotonic":
        calibrated = calibrator.predict(probabilities)
    else:
        calibrated = calibrator.predict_proba(probabilities.reshape(-1, 1))[:, 1]
    return np.clip(calibrated, 0.0, 1.0)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input-dir")
    parser.add_argument("--output-dir")
    parser.add_argument("--max-rows", type=int)
    args = parser.parse_args()
    paths, full_config = _settings()
    model_config = full_config.get("model", {})
    target_column = str(full_config.get("target", "blue_win"))
    input_dir = Path(args.input_dir or paths["processed_dir"]).expanduser()
    output_dir = Path(args.output_dir or paths["models_dir"]).expanduser()
    source = str(input_dir / "*.parquet")
    schema = pl.scan_parquet(source).collect_schema()
    if "match_id" not in schema or target_column not in schema:
        raise ValueError(f"Processed data must include match_id and configured target {target_column!r}")
    feature_columns = [
        name
        for name, dtype in schema.items()
        if dtype in NUMERIC_TYPES and name not in {target_column, "timestamp_ms"}
    ]
    if "minute" not in feature_columns:
        raise ValueError("Processed data must include numeric minute for calibration and interactions")
    selected_columns = ["match_id", target_column, *feature_columns]
    lazy = pl.scan_parquet(source).select(selected_columns)
    row_count = int(lazy.select(pl.len()).collect().item())
    max_rows = args.max_rows or int(model_config.get("max_train_rows", 400_000))
    if max_rows < 10:
        raise ValueError("--max-rows must be at least 10")
    match_count = int(lazy.select(pl.col("match_id").n_unique()).collect().item())
    if max_rows <= match_count:
        raise ValueError(
            f"--max-rows ({max_rows}) must exceed the {match_count} unique matches "
            "to retain at least one frame per match"
        )
    stride = (
        1
        if row_count <= max_rows
        else max(1, math.ceil(row_count / (max_rows - match_count)))
    )
    frame = (
        lazy.with_row_index("_row_index")
        .filter((pl.col("_row_index") % stride == 0) | (pl.col("minute") == 0))
        .drop("_row_index")
        .collect(engine="streaming")
    )
    if frame.is_empty():
        raise ValueError("No rows remain after deterministic training-row sampling")
    train, validation, test = _split_by_match(frame, model_config)
    columns = feature_columns
    x_train = train.select(columns).to_numpy().astype(np.float32, copy=False)
    x_validation = validation.select(columns).to_numpy().astype(np.float32, copy=False)
    x_test = test.select(columns).to_numpy().astype(np.float32, copy=False)
    y_train = train.get_column(target_column).cast(pl.UInt8).to_numpy()
    y_validation = validation.get_column(target_column).cast(pl.UInt8).to_numpy()
    y_test = test.get_column(target_column).cast(pl.UInt8).to_numpy()
    minute_test = test.get_column("minute").to_numpy()

    baseline = make_pipeline(
        SimpleImputer(strategy="median", keep_empty_features=True),
        StandardScaler(),
        LogisticRegression(max_iter=500, solver="lbfgs", random_state=42),
    )
    baseline.fit(
        _minute_interactions(x_train, columns),
        y_train,
    )

    lgbm_config = dict(model_config.get("lightgbm", {}))
    lgbm_config.setdefault("n_jobs", 4)
    lgbm_config["n_jobs"] = min(4, max(1, int(lgbm_config["n_jobs"])))
    lgbm_config.setdefault("random_state", int(model_config.get("random_state", 42)))
    model = LGBMClassifier(**lgbm_config)
    model.fit(x_train, y_train)
    validation_raw = model.predict_proba(x_validation)[:, 1]
    calibrator, calibration_method = _calibrate(y_validation, validation_raw)
    test_raw = model.predict_proba(x_test)[:, 1]
    test_calibrated = _calibrated(calibrator, test_raw, calibration_method)

    bucket_metrics, phase_metrics = _calibration_report(
        minute_test, y_test, test_calibrated
    )
    report = {
        "rows": {"total_sampled": frame.height, "train": train.height, "validation": validation.height, "test": test.height},
        "matches": {
            "total": frame.get_column("match_id").n_unique(),
            "train": train.get_column("match_id").n_unique(),
            "validation": validation.get_column("match_id").n_unique(),
            "test": test.get_column("match_id").n_unique(),
        },
        "sampling_stride": stride,
        "feature_count": len(columns),
        "calibration_method": calibration_method,
        "lightgbm_test_uncalibrated": _metrics(y_test, test_raw),
        "lightgbm_test_calibrated": _metrics(y_test, test_calibrated),
        "logistic_baseline_test": _metrics(
            y_test,
            baseline.predict_proba(_minute_interactions(x_test, columns))[:, 1],
        ),
        "test_minute_buckets": bucket_metrics,
        "test_game_phases": phase_metrics,
    }
    output_dir.mkdir(parents=True, exist_ok=True)
    joblib.dump(model, output_dir / "lightgbm_model.joblib")
    joblib.dump(calibrator, output_dir / "calibrator.joblib")
    joblib.dump(baseline, output_dir / "logistic_baseline.joblib")
    (output_dir / "calibrator_method.txt").write_text(calibration_method + "\n", encoding="utf-8")
    (output_dir / "feature_columns.json").write_text(json.dumps(columns, indent=2), encoding="utf-8")
    (output_dir / "active_features.yaml").write_text(
        yaml.safe_dump(full_config, sort_keys=False),
        encoding="utf-8",
    )
    item_catalog = ROOT / "config" / "legendary_items.json"
    if item_catalog.is_file():
        shutil.copy2(item_catalog, output_dir / "legendary_items.json")
    with (output_dir / "evaluation.json").open("w", encoding="utf-8") as handle:
        json.dump(report, handle, indent=2)

    fraction_positive, mean_predicted = calibration_curve(
        y_test,
        test_calibrated,
        n_bins=10,
        strategy="quantile",
    )
    plt.figure(figsize=(7, 6))
    plt.plot(mean_predicted, fraction_positive, marker="o", label="LightGBM calibrated")
    plt.plot([0, 1], [0, 1], linestyle="--", color="gray", label="Perfect calibration")
    plt.xlabel("Mean predicted win probability")
    plt.ylabel("Observed blue-win frequency")
    plt.title("Held-out Test Calibration")
    plt.legend()
    plt.tight_layout()
    plt.savefig(output_dir / "calibration_curve.png", dpi=150)
    plt.close()

    importance = pl.DataFrame(
        {
            "feature": columns,
            "importance": model.feature_importances_.tolist(),
        }
    ).sort("importance", descending=True)
    importance.write_csv(output_dir / "feature_importance.csv")
    print(json.dumps(report, indent=2))
    print(f"Saved models and evaluation outputs to {output_dir}")


if __name__ == "__main__":
    main()
