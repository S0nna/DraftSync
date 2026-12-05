#!/usr/bin/env python3
"""Train the separate live-observable model from read-only processed partitions."""
from __future__ import annotations

import argparse
import json
import math
import os
import tempfile
from pathlib import Path

os.environ.setdefault("POLARS_MAX_THREADS", "2")
os.environ.setdefault("OMP_NUM_THREADS", "2")

import joblib
import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np
import polars as pl
import requests
from lightgbm import LGBMClassifier
from sklearn.calibration import calibration_curve
from sklearn.isotonic import IsotonicRegression

from ..train_model import _calibration_report, _metrics, _settings, _split_by_match
from .features import FEATURE_COLUMNS, WINDOWS, item_summary


ROOT = Path(__file__).resolve().parents[2]
MODEL_DIR = ROOT / "models" / "live_realtime"


def build_catalog(patch: str, legendary: dict) -> dict:
    response = requests.get(f"https://ddragon.leagueoflegends.com/cdn/{patch}/data/en_US/item.json", timeout=30)
    response.raise_for_status()
    payload = response.json()
    if payload.get("version") != patch or not isinstance(payload.get("data"), dict):
        raise ValueError("Data Dragon returned an invalid item catalog")
    data = payload["data"]
    for item_id, item in legendary.items():
        if item_id not in data or data[item_id].get("gold", {}).get("total") != item["total_gold"]:
            raise ValueError(f"Data Dragon patch {patch} disagrees with the historical legendary catalog: {item_id}")
    catalog = {}
    for item_id, item in data.items():
        gold = item.get("gold") or {}
        tags = set(item.get("tags") or [])
        eligible = (gold.get("purchasable") is True and item.get("maps", {}).get("11") is not False
                    and not item.get("consumed") and not ({"Consumable", "Trinket"} & tags))
        total = gold.get("total", 0)
        if isinstance(total, bool) or not isinstance(total, int) or total < 0:
            raise ValueError(f"Invalid Data Dragon gold for item {item_id}")
        is_legendary = item_id in legendary
        if is_legendary and not eligible:
            raise ValueError(f"Legendary item {item_id} is not eligible in Data Dragon")
        catalog[item_id] = {"name": item.get("name", ""), "total_gold": total if eligible else 0,
                            "legendary": is_legendary}
    return {"patch": patch, "items": catalog}


def sampled_part(frame: pl.DataFrame, offset: int, stride: int, catalog: dict) -> pl.DataFrame:
    """Derive deltas from all prior frames before sampling model rows."""
    indexed = frame.with_row_index("_index", offset=offset)
    selected = indexed.filter((pl.col("_index") % stride == 0) | (pl.col("minute") == 0))
    if selected.is_empty():
        return selected
    past = indexed.select("match_id", "minute", "kills_diff", "tower_diff").sort(["match_id", "minute"])
    selected = selected.sort(["match_id", "minute"])
    for window in WINDOWS:
        prior = past.rename({"minute": "_prior_minute", "kills_diff": "_prior_kills", "tower_diff": "_prior_tower"})
        selected = (
            selected.with_columns((pl.col("minute") - window + 0.25).alias("_cutoff"))
            .join_asof(prior, left_on="_cutoff", right_on="_prior_minute", by="match_id",
                       strategy="backward", check_sortedness=False)
            .with_columns(
                (pl.col("kills_diff") - pl.col("_prior_kills")).fill_null(0).alias(f"kills_diff_delta_{window}m"),
                (pl.col("tower_diff") - pl.col("_prior_tower")).fill_null(0).alias(f"tower_diff_delta_{window}m"),
            )
            .drop("_cutoff", "_prior_minute", "_prior_kills", "_prior_tower")
        )
    item_values = [item_summary(players or [], catalog)[0] for players in selected.get_column("players").to_list()]
    derived = pl.DataFrame(
        [{key: value[key] for key in ("component_gold_diff", "total_item_gold_diff", "max_carry_item_gold_diff")}
         for value in item_values]
    )
    return pl.concat([selected, derived], how="horizontal").select("match_id", "blue_win", *FEATURE_COLUMNS)


def train(input_dir: Path, output_dir: Path, patch: str, max_rows: int) -> dict:
    if output_dir.exists():
        raise FileExistsError(f"Refusing to overwrite existing live model directory: {output_dir}")
    parts = sorted(input_dir.glob("part-*.parquet"))
    if not parts:
        raise FileNotFoundError(f"No processed partitions in {input_dir}")
    scan = pl.scan_parquet(parts)
    totals = scan.select(pl.len().alias("rows"), pl.col("match_id").n_unique().alias("matches")).collect()
    row_count, match_count = totals.row(0)
    if max_rows <= match_count:
        raise ValueError("max_rows must exceed the number of matches")
    stride = 1 if row_count <= max_rows else max(1, math.ceil(row_count / (max_rows - match_count)))
    legendary = json.loads((ROOT / "config" / "legendary_items.json").read_text(encoding="utf-8"))
    catalog = build_catalog(patch, legendary)
    derived = {"component_gold_diff", "total_item_gold_diff", "max_carry_item_gold_diff"}
    derived.update(f"{name}_delta_{window}m" for name in ("kills_diff", "tower_diff") for window in WINDOWS)
    read_columns = ["match_id", "blue_win", "players"] + [name for name in FEATURE_COLUMNS if name not in derived]
    sampled = []
    seen_matches: set[str] = set()
    offset = 0
    for part in parts:
        frame = pl.read_parquet(part, columns=read_columns)
        match_ids = set(frame.get_column("match_id").unique().to_list())
        if seen_matches.intersection(match_ids):
            raise ValueError(f"Match spans multiple partitions: {part}")
        seen_matches.update(match_ids)
        sample = sampled_part(frame, offset, stride, catalog["items"])
        if not sample.is_empty():
            sampled.append(sample)
        offset += frame.height
        if len(sampled) % 50 == 0:
            print(f"Processed {len(sampled)} partitions", flush=True)
    frame = pl.concat(sampled)
    if frame.get_column("match_id").n_unique() != match_count:
        raise ValueError("Sampling did not retain every match; cannot reproduce the historical split")
    _, config = _settings()
    model_config = config["model"]
    train_frame, validation, test = _split_by_match(frame, model_config)
    x_train = train_frame.select(FEATURE_COLUMNS).to_numpy().astype(np.float32, copy=False)
    x_validation = validation.select(FEATURE_COLUMNS).to_numpy().astype(np.float32, copy=False)
    x_test = test.select(FEATURE_COLUMNS).to_numpy().astype(np.float32, copy=False)
    y_train = train_frame.get_column("blue_win").cast(pl.UInt8).to_numpy()
    y_validation = validation.get_column("blue_win").cast(pl.UInt8).to_numpy()
    y_test = test.get_column("blue_win").cast(pl.UInt8).to_numpy()
    if len(np.unique(y_train)) != 2 or len(np.unique(y_validation)) != 2:
        raise ValueError("Training and validation splits must each contain both outcomes")
    options = dict(model_config.get("lightgbm", {}))
    options["n_jobs"] = min(2, max(1, int(options.get("n_jobs", 2))))
    options["random_state"] = int(model_config.get("random_state", 42))
    model = LGBMClassifier(**options)
    model.fit(x_train, y_train)
    calibrator = IsotonicRegression(out_of_bounds="clip").fit(model.predict_proba(x_validation)[:, 1], y_validation)
    raw = model.predict_proba(x_test)[:, 1]
    calibrated = np.clip(calibrator.predict(raw), 0, 1)
    bucket_metrics, phase_metrics = _calibration_report(test.get_column("minute").to_numpy(), y_test, calibrated)
    report = {
        "rows": {"total_sampled": frame.height, "train": train_frame.height, "validation": validation.height, "test": test.height},
        "matches": {"total": match_count, "train": train_frame.get_column("match_id").n_unique(),
                    "validation": validation.get_column("match_id").n_unique(), "test": test.get_column("match_id").n_unique()},
        "sampling_stride": stride, "feature_count": len(FEATURE_COLUMNS), "item_patch": patch,
        "calibration_method": "isotonic", "test_uncalibrated": _metrics(y_test, raw),
        "test_calibrated": _metrics(y_test, calibrated), "test_minute_buckets": bucket_metrics,
        "test_game_phases": phase_metrics,
        "limitations": "Historical full-visibility evaluation does not establish calibration for fog-limited live observations.",
    }
    output_dir.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".live-realtime-", dir=output_dir.parent) as temp:
        stage = Path(temp)
        joblib.dump(model, stage / "lightgbm_model.joblib")
        joblib.dump(calibrator, stage / "calibrator.joblib")
        (stage / "calibrator_method.txt").write_text("isotonic\n", encoding="utf-8")
        (stage / "feature_columns.json").write_text(json.dumps(FEATURE_COLUMNS, indent=2), encoding="utf-8")
        (stage / "item_catalog.json").write_text(json.dumps(catalog, indent=2, ensure_ascii=False), encoding="utf-8")
        (stage / "evaluation.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
        fraction, mean = calibration_curve(y_test, calibrated, n_bins=10, strategy="quantile")
        plt.figure(figsize=(7, 6))
        plt.plot(mean, fraction, marker="o", label="Live model, calibrated")
        plt.plot([0, 1], [0, 1], linestyle="--", color="gray", label="Perfect calibration")
        plt.xlabel("Mean predicted win probability")
        plt.ylabel("Observed blue-win frequency")
        plt.title("Historical held-out test calibration")
        plt.legend()
        plt.tight_layout()
        plt.savefig(stage / "calibration_curve.png", dpi=150)
        plt.close()
        pl.DataFrame({"feature": FEATURE_COLUMNS, "importance": model.feature_importances_.tolist()}).sort(
            "importance", descending=True
        ).write_csv(stage / "feature_importance.csv")
        os.rename(stage, output_dir)
    return report


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    paths, config = _settings()
    parser.add_argument("--input-dir", type=Path, default=Path(paths["processed_dir"]).expanduser())
    parser.add_argument("--output-dir", type=Path, default=MODEL_DIR)
    parser.add_argument("--patch", default="16.23.1")
    parser.add_argument("--max-rows", type=int, default=int(config["model"].get("max_train_rows", 400000)))
    args = parser.parse_args()
    print(json.dumps(train(args.input_dir, args.output_dir, args.patch, args.max_rows), indent=2))


if __name__ == "__main__":
    main()
