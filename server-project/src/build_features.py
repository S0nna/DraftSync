#!/usr/bin/env python3
"""Run configured feature plugins over standardized interim Parquet partitions."""
from __future__ import annotations

import argparse
import os
from concurrent.futures import ProcessPoolExecutor
from multiprocessing import get_context
from pathlib import Path
from typing import Any

import polars as pl
import yaml
from tqdm import tqdm

from features import REGISTRY, extract_features


ROOT = Path(__file__).resolve().parents[1]


def _settings() -> tuple[dict[str, Any], dict[str, Any]]:
    with (ROOT / "config" / "paths.yaml").open(encoding="utf-8") as handle:
        paths = yaml.safe_load(handle)
    with (ROOT / "config" / "features.yaml").open(encoding="utf-8") as handle:
        features = yaml.safe_load(handle)
    return paths, features


def _active_features(config: dict[str, Any]) -> list[str]:
    enabled = [name for name, active in config.get("features", {}).items() if active]
    unknown = sorted(set(enabled) - set(REGISTRY))
    if unknown:
        raise ValueError(f"Configured feature plugins are not registered: {unknown}")
    if not enabled:
        raise ValueError("At least one feature plugin must be enabled")
    return enabled


def engineer(df: pl.DataFrame, enabled: list[str] | None = None) -> pl.DataFrame:
    return extract_features(df, enabled)


def _build_part(payload: tuple[str, str, list[str]]) -> tuple[str, int, int]:
    input_path, output_path, enabled = payload
    frame = pl.read_parquet(input_path)
    engineered = engineer(frame, enabled)
    engineered.write_parquet(
        output_path,
        compression="zstd",
        statistics=True,
    )
    return Path(input_path).name, engineered.height, len(engineered.columns)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input-dir")
    parser.add_argument("--output-dir")
    parser.add_argument("--limit-parts", type=int)
    parser.add_argument("--workers", type=int, default=4)
    args = parser.parse_args()
    paths, config = _settings()
    input_dir = Path(args.input_dir or paths["interim_dir"]).expanduser()
    output_dir = Path(args.output_dir or paths["processed_dir"]).expanduser()
    parts = sorted(input_dir.glob("part-*.parquet"))
    if args.limit_parts is not None:
        parts = parts[: args.limit_parts]
    if not parts:
        raise FileNotFoundError(f"No interim Parquet partitions found under {input_dir}")
    enabled = _active_features(config)
    workers = min(4, max(1, args.workers))
    output_dir.mkdir(parents=True, exist_ok=True)
    for stale in output_dir.glob("part-*.parquet"):
        stale.unlink()
    total_rows = 0
    os.environ.setdefault("POLARS_MAX_THREADS", "1")
    payloads = [
        (str(part), str(output_dir / part.name), enabled)
        for part in parts
    ]
    with ProcessPoolExecutor(
        max_workers=workers,
        mp_context=get_context("spawn"),
    ) as pool:
        for name, row_count, column_count in tqdm(
            pool.map(_build_part, payloads),
            total=len(payloads),
            desc="Building features",
            mininterval=2,
        ):
            total_rows += row_count
            print(f"{name}: {row_count:,} frames, {column_count} columns")
    print(
        f"Built {total_rows:,} rows with {enabled} across {workers} workers in {output_dir}"
    )


if __name__ == "__main__":
    main()
