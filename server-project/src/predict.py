#!/usr/bin/env python3
"""Single-frame and match-batch calibrated win-probability/WPA helpers."""
from __future__ import annotations

import json
import sys
from functools import lru_cache
from pathlib import Path
from typing import Any

import joblib
import polars as pl


ROOT = Path(__file__).resolve().parents[1]
MODEL_DIR = ROOT / "models" / "live_win_prob"
SRC_DIR = ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))


@lru_cache(maxsize=1)
def _artifacts() -> tuple[Any, Any, list[str], str]:
    model_path = MODEL_DIR / "lightgbm_model.joblib"
    calibrator_path = MODEL_DIR / "calibrator.joblib"
    columns_path = MODEL_DIR / "feature_columns.json"
    method_path = MODEL_DIR / "calibrator_method.txt"
    missing = [path for path in (model_path, calibrator_path, columns_path, method_path) if not path.is_file()]
    if missing:
        raise FileNotFoundError(
            "Trained model artifacts are missing; run src/train_model.py first: "
            + ", ".join(str(path) for path in missing)
        )
    with columns_path.open(encoding="utf-8") as handle:
        columns = json.load(handle)
    method = method_path.read_text(encoding="utf-8").strip()
    return joblib.load(model_path), joblib.load(calibrator_path), columns, method


def _probabilities(frame: pl.DataFrame) -> list[float]:
    model, calibrator, columns, method = _artifacts()
    missing = [column for column in columns if column not in frame.columns]
    if missing:
        raise ValueError(
            "Input must contain the engineered model features; missing: "
            + ", ".join(missing)
        )
    raw = model.predict_proba(frame.select(columns).to_numpy())[:, 1]
    if method == "isotonic":
        calibrated = calibrator.predict(raw)
    else:
        calibrated = calibrator.predict_proba(raw.reshape(-1, 1))[:, 1]
    return [float(min(1.0, max(0.0, value))) for value in calibrated]


def predict_win_prob(frame_json: dict) -> float:
    """Return calibrated P(Blue Win) for one engineered feature row."""
    if not isinstance(frame_json, dict):
        raise TypeError("frame_json must be a dict")
    frame = pl.DataFrame([frame_json], strict=False)
    return _probabilities(frame)[0]


def feature_drivers(frame_json: dict, limit: int = 5) -> list[dict[str, Any]]:
    """Return LightGBM contributions in raw log-odds, before calibration."""
    model, _, columns, _ = _artifacts()
    frame = pl.DataFrame([frame_json], strict=False)
    missing = [column for column in columns if column not in frame.columns]
    if missing:
        raise ValueError("Input is missing model features: " + ", ".join(missing))
    contributions = model.booster_.predict(frame.select(columns).to_numpy(), pred_contrib=True)[0][:-1]
    ranked = sorted(zip(columns, contributions), key=lambda pair: abs(pair[1]), reverse=True)
    return [{"feature": name, "value": frame_json[name], "raw_log_odds_contribution": float(value)}
            for name, value in ranked[:limit]]


def compute_wpa_delta(prev_frame_json: dict, curr_frame_json: dict) -> float:
    """Return current calibrated blue-win probability minus the previous one."""
    return predict_win_prob(curr_frame_json) - predict_win_prob(prev_frame_json)


def score_match_wpa(frames_df: pl.DataFrame) -> pl.DataFrame:
    """Score ordered standardized match frames and report WPA/new legendary items."""
    if not isinstance(frames_df, pl.DataFrame):
        raise TypeError("frames_df must be a polars DataFrame")
    required = {"match_id", "timestamp_ms"}
    missing = sorted(required - set(frames_df.columns))
    if missing:
        raise ValueError(f"frames_df is missing required columns: {missing}")
    ordered = frames_df.sort(["match_id", "timestamp_ms"])
    _, _, columns, _ = _artifacts()
    if not set(columns).issubset(ordered.columns):
        from features import extract_features

        ordered = extract_features(ordered)
    probabilities = _probabilities(ordered)
    output = ordered.with_columns(pl.Series("win_prob", probabilities))
    wpa = []
    previous: dict[str, float] = {}
    for match_id, probability in zip(
        output.get_column("match_id").to_list(),
        probabilities,
    ):
        wpa.append(probability - previous.get(match_id, probability))
        previous[match_id] = probability
    output = output.with_columns(pl.Series("wpa_delta", wpa))
    if "new_blue_legendary_item_ids" in output.columns and "new_red_legendary_item_ids" in output.columns:
        new_ids = [
            [
                {"team_id": 100, "item_id": int(item_id)}
                for item_id in (blue_ids or [])
            ]
            + [
                {"team_id": 200, "item_id": int(item_id)}
                for item_id in (red_ids or [])
            ]
            for blue_ids, red_ids in zip(
                output.get_column("new_blue_legendary_item_ids").to_list(),
                output.get_column("new_red_legendary_item_ids").to_list(),
            )
        ]
    else:
        new_ids = [[] for _ in range(output.height)]
    return output.with_columns(
        pl.Series(
            "new_legendary_item_ids",
            new_ids,
            dtype=pl.List(pl.Struct({"team_id": pl.Int64, "item_id": pl.Int64})),
        )
    )
