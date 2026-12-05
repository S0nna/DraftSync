#!/usr/bin/env python3
"""Plot calibrated win probability for one locally indexed match."""
from __future__ import annotations

import argparse
from pathlib import Path

import matplotlib
import polars as pl

matplotlib.use("Agg")
import matplotlib.pyplot as plt

from predict import score_match_wpa
from on_demand_match import get_match


ROOT = Path(__file__).resolve().parents[1]
def score_frames(frames: pl.DataFrame, perspective: str) -> pl.DataFrame:
    scored = score_match_wpa(frames)
    if perspective == "red":
        scored = scored.with_columns(
            (1 - pl.col("win_prob")).alias("win_prob"),
            (-pl.col("wpa_delta")).alias("wpa_delta"),
        )
    return scored


def save_chart(scored: pl.DataFrame, perspective: str, output: Path) -> None:
    match_id = scored["match_id"][0]
    fig, ax = plt.subplots(figsize=(10, 5))
    ax.plot(scored["minute"].to_list(), (scored["win_prob"] * 100).to_list(),
            color="#2878b5" if perspective == "blue" else "#c23b3b", marker="o", markersize=3)
    ax.axhline(50, color="gray", linestyle="--", linewidth=1, label="50%")
    ax.set(title=f"{match_id} - {perspective.capitalize()} win probability",
           xlabel="Game minute", ylabel="Win probability (%)", ylim=(0, 100))
    ax.grid(alpha=0.25)
    ax.legend()
    fig.tight_layout()
    try:
        output.parent.mkdir(parents=True, exist_ok=True)
        fig.savefig(output, format="png", dpi=150)
    finally:
        plt.close(fig)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--match-id", help="Indexed match ID or unambiguous numeric ID (default: first indexed match)")
    parser.add_argument("--perspective", choices=("blue", "red"), default="blue")
    parser.add_argument("--out", type=Path, default=ROOT / "win_probability.png", help="Output PNG path")
    parser.add_argument("--no-fetch", action="store_true", help="Use indexed or cached matches only")
    parser.add_argument("--refresh", action="store_true", help="Refetch an unindexed match instead of using its cache")
    args = parser.parse_args()
    if args.out.suffix.lower() != ".png":
        parser.error("--out must be a PNG path")
    if args.no_fetch and args.refresh:
        parser.error("--no-fetch and --refresh cannot be used together")
    try:
        frames, _ = get_match(args.match_id, no_fetch=args.no_fetch, refresh=args.refresh)
        scored = score_frames(frames, args.perspective)
        save_chart(scored, args.perspective, args.out)
    except (FileNotFoundError, ValueError, RuntimeError) as exc:
        parser.error(str(exc))

    print(f"Match {scored['match_id'][0]} | {args.perspective} perspective | {scored.height} frames")
    print("Minute   Win probability   Change (percentage points)")
    for row in scored.select("minute", "win_prob", "wpa_delta").iter_rows():
        print(f"{row[0]:6.2f}   {row[1] * 100:6.1f}%          {row[2] * 100:+6.1f}")
    if scored.height > 1:
        swings = scored.slice(1).sort(pl.col("wpa_delta").abs(), descending=True)
        swing = swings.row(0, named=True)
        print(f"Largest swing: {swing['wpa_delta'] * 100:+.1f} pp at {swing['minute']:.2f} min")
    print(f"Chart saved for {scored['match_id'][0]} ({args.perspective}): {args.out.resolve()}")


if __name__ == "__main__":
    main()
