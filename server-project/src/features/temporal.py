"""Causal rolling changes in selected team differential features."""
from __future__ import annotations

import polars as pl


TRACKED = {
    "gold_diff": "gold_diff",
    "legendary_count_diff": "legendary_diff",
}
WINDOWS = (1, 3, 5)


def _deltas(df: pl.DataFrame) -> pl.DataFrame:
    history: dict[str, list[tuple[float, dict]]] = {}
    result = []
    for row in df.iter_rows(named=True):
        match_id = row["match_id"]
        minute = float(row.get("minute") or 0)
        earlier = history.setdefault(match_id, [])
        values = {}
        for column, output_name in TRACKED.items():
            current = float(row.get(column) or 0)
            for window in WINDOWS:
                cutoff = minute - window + 0.25
                prior = next(
                    (
                        candidate[column]
                        for prior_minute, candidate in reversed(earlier)
                        if prior_minute <= cutoff
                    ),
                    None,
                )
                values[f"{output_name}_delta_{window}m"] = (
                    current - float(prior) if prior is not None else 0.0
                )
        earlier.append((minute, row))
        result.append(values)
    schema = {
        f"{output_name}_delta_{window}m": pl.Float64
        for output_name in TRACKED.values()
        for window in WINDOWS
    }
    return pl.DataFrame(result, schema=schema, strict=False)


def extract(df: pl.DataFrame) -> pl.DataFrame:
    if "match_id" not in df.columns or "minute" not in df.columns:
        raise ValueError("temporal requires 'match_id' and 'minute' columns")
    return pl.concat([df, _deltas(df)], how="horizontal")
