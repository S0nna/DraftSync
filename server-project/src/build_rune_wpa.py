"""Score existing indexed frames for observational 15-minute rune comparisons."""
from __future__ import annotations

import argparse
import hashlib
import os
import tempfile
from pathlib import Path

import duckdb
import polars as pl

if __package__:
    from . import predict
else:
    import predict

ROOT = Path(__file__).resolve().parents[1]
FRAMES = ROOT / "data" / "processed" / "frames.parquet"
OUTPUT = ROOT / "data" / "processed" / "rune_wpa.duckdb"


def frame_metrics(scored: pl.DataFrame) -> list[dict]:
    records = []
    initial = None
    for row in scored.sort(["match_id", "timestamp_ms"]).iter_rows(named=True):
        if row["minute"] < 1:
            initial = row
            continue
        if not initial or initial["match_id"] != row["match_id"] or not 15 <= row["minute"] < 16:
            continue
        blue_wpa = row["win_prob"] - initial["win_prob"]
        for player in row["players"]:
            if player["participant_id"] is None or player["team_id"] not in (100, 200):
                raise ValueError(f"Missing participant identity in {row['match_id']}")
            cs = None
            if player["minions_killed"] is not None and player["jungle_minions_killed"] is not None:
                cs = player["minions_killed"] + player["jungle_minions_killed"]
            records.append({
                "match_id": row["match_id"], "participant_id": player["participant_id"],
                "team_id": player["team_id"], "wpa": blue_wpa if player["team_id"] == 100 else -blue_wpa,
                "gold": player["total_gold"], "cs": cs, "kills": player["kills"],
                "deaths": player["deaths"],
            })
        initial = None
    return records


def build(frames: Path, output: Path, *, limit_parts: int | None = None) -> None:
    parts = sorted(frames.glob("part-*.parquet"))
    if limit_parts is not None:
        parts = parts[:limit_parts]
    if not parts:
        raise FileNotFoundError(f"No processed frame partitions in {frames}")
    output.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=".rune-wpa-", suffix=".duckdb", dir=output.parent)
    os.close(fd)
    os.unlink(temporary)
    try:
        db = duckdb.connect(temporary, config={"threads": 2, "memory_limit": "1GB"})
        try:
            db.execute("""CREATE TABLE metrics (
                match_id VARCHAR NOT NULL, participant_id BIGINT NOT NULL, team_id BIGINT NOT NULL,
                wpa DOUBLE NOT NULL, gold BIGINT, cs BIGINT, kills BIGINT, deaths BIGINT
            )""")
            model, _, _, _ = predict._artifacts()
            model.set_params(n_jobs=2)
            for index, part in enumerate(parts, 1):
                selected = pl.from_arrow(db.execute("""
                    SELECT * EXCLUDE (bucket, rn) FROM (
                        SELECT *, CASE WHEN minute < 1 THEN 0 ELSE 1 END AS bucket,
                               row_number() OVER (PARTITION BY match_id,
                                   CASE WHEN minute < 1 THEN 0 ELSE 1 END ORDER BY timestamp_ms) AS rn
                        FROM read_parquet(?) WHERE minute < 1 OR (minute >= 15 AND minute < 16)
                    ) WHERE rn = 1 ORDER BY match_id, timestamp_ms
                """, [str(part)]).to_arrow_table())
                if selected.height:
                    records = frame_metrics(predict.score_match_wpa(selected))
                    if records:
                        db.register("batch_metrics", pl.DataFrame(records).to_arrow())
                        db.execute("INSERT INTO metrics SELECT * FROM batch_metrics")
                        db.unregister("batch_metrics")
                if index % 20 == 0 or index == len(parts):
                    print(f"Scored {index}/{len(parts)} partitions", flush=True)
            db.execute("CREATE UNIQUE INDEX metric_identity ON metrics(match_id, participant_id)")
            model_hash = hashlib.sha256((predict.MODEL_DIR / "lightgbm_model.joblib").read_bytes()).hexdigest()
            db.execute("CREATE TABLE provenance (model_sha256 VARCHAR, partitions INTEGER)")
            db.execute("INSERT INTO provenance VALUES (?, ?)", [model_hash, len(parts)])
            db.execute("CHECKPOINT")
        finally:
            db.close()
        os.replace(temporary, output)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--frames", type=Path, default=FRAMES)
    parser.add_argument("--output", type=Path, default=OUTPUT)
    parser.add_argument("--limit-parts", type=int)
    args = parser.parse_args()
    if args.limit_parts is not None and (args.limit_parts < 1 or args.output == OUTPUT):
        parser.error("--limit-parts requires a positive count and a separate --output")
    build(args.frames, args.output, limit_parts=args.limit_parts)
    print(f"Built {args.output}")


if __name__ == "__main__":
    main()
