"""Inference for the dedicated live-observable model."""
from __future__ import annotations

import json
from functools import lru_cache
from pathlib import Path

import joblib
import polars as pl

from .features import FEATURE_COLUMNS


MODEL_DIR = Path(__file__).resolve().parents[2] / "models" / "live_realtime"


@lru_cache(maxsize=1)
def artifacts() -> tuple:
    paths = [MODEL_DIR / name for name in ("lightgbm_model.joblib", "calibrator.joblib",
                                            "feature_columns.json", "item_catalog.json")]
    missing = [str(path) for path in paths if not path.is_file()]
    if missing:
        raise FileNotFoundError("Live model artifacts are missing; train the live model: " + ", ".join(missing))
    columns = json.loads(paths[2].read_text(encoding="utf-8"))
    if columns != FEATURE_COLUMNS:
        raise ValueError("Live model features do not match the live feature implementation")
    catalog = json.loads(paths[3].read_text(encoding="utf-8"))
    if not isinstance(catalog.get("items"), dict) or not catalog.get("patch"):
        raise ValueError("Live item catalog is invalid")
    return joblib.load(paths[0]), joblib.load(paths[1]), catalog


def score(frame: dict) -> tuple[float, list[dict]]:
    model, calibrator, _ = artifacts()
    missing = [name for name in FEATURE_COLUMNS if name not in frame]
    if missing:
        raise ValueError("Missing live model features: " + ", ".join(missing))
    values = pl.DataFrame([frame], strict=False).select(FEATURE_COLUMNS).to_numpy()
    raw = model.predict_proba(values)[:, 1]
    probability = float(max(0.0, min(1.0, calibrator.predict(raw)[0])))
    contributions = model.booster_.predict(values, pred_contrib=True, num_threads=2)[0][:-1]
    ranked = sorted(zip(FEATURE_COLUMNS, contributions), key=lambda pair: abs(pair[1]), reverse=True)
    drivers = [{"feature": name, "value": frame[name], "raw_log_odds_contribution": float(value)}
               for name, value in ranked[:5]]
    return probability, drivers
