#!/usr/bin/env python3
"""Explore Draftsync Parquet data from the terminal."""
from __future__ import annotations

import argparse
import json
import sys
from typing import Any

from rich.console import Console
from rich.table import Table

import explorer_data as data


console = Console()


def _show_table(title: str, columns: list[str], rows: list[list[Any]]) -> None:
    table = Table(title=title, show_lines=False)
    for column in columns:
        table.add_column(column, overflow="fold")
    for row in rows:
        table.add_row(*[
            json.dumps(value, ensure_ascii=False) if isinstance(value, (dict, list))
            else f"{value:.5f}" if isinstance(value, float)
            else str(value) if value is not None else "-"
            for value in row
        ])
    console.print(table)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    summary = commands.add_parser("summary")
    summary.add_argument("--champion")
    summary.add_argument("--vs")
    summary.add_argument("--keystone")
    matches = commands.add_parser("matches")
    matches.add_argument("--champion")
    matches.add_argument("--vs")
    matches.add_argument("--same-lane", action="store_true")
    matches.add_argument("--role")
    matches.add_argument("--keystone")
    matches.add_argument("--patch")
    matches.add_argument("--limit", type=int, default=20)
    match = commands.add_parser("match")
    match.add_argument("match_id")
    items = commands.add_parser("items")
    items.add_argument("--role")
    items.add_argument("--champion")
    items.add_argument("--vs")
    items.add_argument("--same-lane", action="store_true")
    items.add_argument("--order", choices=("1", "2", "3", "4+"))
    items.add_argument("--keystone")
    items.add_argument("--rune")
    items.add_argument("--patch")
    items.add_argument("--min-games", type=int, default=20)
    runes = commands.add_parser("runes")
    runes.add_argument("--champion")
    runes.add_argument("--vs")
    runes.add_argument("--same-lane", action="store_true")
    runes.add_argument("--role")
    runes.add_argument("--patch")
    runes.add_argument("--min-games", type=int, default=30)
    sql = commands.add_parser("sql")
    sql.add_argument("query")
    args = parser.parse_args()
    try:
        if args.command == "summary":
            report = data.overview(args.champion, args.vs, args.keystone)
            console.print(
                f"Matches: {report['total_matches']:,} | Frames: {report['total_frames'] or 0:,} | "
                f"Blue wins: {report['blue_wins']:,} | Red wins: {report['red_wins']:,}"
            )
            if report["win_rate"] is not None:
                console.print(f"Matched player win rate: {report['win_rate']:.2%}")
            elif report["total_matches"]:
                console.print(f"Blue win rate: {report['blue_wins'] / report['total_matches']:.2%}")
            console.print(f"Rune coverage: {report['rune_coverage']['with_keystone']:,} / {report['rune_coverage']['players']:,} players")
            _show_table("Patches", ["patch", "matches"], [
                [row["patch"], row["matches"]] for row in report["patches"]
            ])
            for name, columns in report["schemas"].items():
                _show_table(name, ["column", "type"], [
                    [column["column_name"], column["column_type"]] for column in columns
                ])
        elif args.command == "matches":
            if args.limit < 1:
                parser.error("--limit must be positive")
            result = data.matches(None, args.patch, None, min(args.limit, 500), 0,
                                  champion=args.champion, vs_champion=args.vs,
                                  same_lane=args.same_lane, role=args.role, keystone=args.keystone)
            roles = ("top", "jungle", "mid", "bot", "support")
            def draft(row, team):
                return ", ".join(
                    (row[f"{team}_{role}"] or "?") +
                    (f" ({row[f'{team}_{role}_keystone']})" if row[f"{team}_{role}_keystone"] else "")
                    for role in roles
                )
            _show_table(f"Matches ({result['total']} total)", ["match_id", "duration", "patch", "blue draft", "red draft", "winner"], [
                [row["match_id"], row["duration_minutes"], row["game_version"], draft(row, "blue"),
                 draft(row, "red"), "Blue" if row["blue_win"] else "Red"] for row in result["matches"]
            ])
        elif args.command == "match":
            result = data.match_timeline(args.match_id)
            if result is None:
                raise data.ExplorerInputError(f"Match not found: {args.match_id}")
            _show_table(args.match_id, ["minute", "gold diff", "legendary completions", "blue win prob", "WPA"], [
                [
                    row["minute"], row["gold_diff"],
                    ", ".join(f"{e['champion'] or '?'}: {e['item_name']} ({e['role']}, {'blue' if e['team_id'] == 100 else 'red'})" for e in row["item_completions"]),
                    row["blue_win_prob"], row["wpa_delta"],
                ]
                for row in result["timeline"]
            ])
        elif args.command == "items":
            if args.min_games < 1:
                parser.error("--min-games must be positive")
            result = data.items(args.role, args.patch, args.min_games, champion=args.champion,
                                vs_champion=args.vs, same_lane=args.same_lane, order=args.order,
                                keystone=args.keystone, rune=args.rune)
            keys = ["item_id", "item_name", "avg_wpa_delta", "purchases", "games", "avg_completion_minute", "win_rate"]
            _show_table("Legendary items (purchasing-team WPA)", keys, [
                [row[key] for key in keys] for row in result["items"]
            ])
        elif args.command == "runes":
            if args.min_games < 1:
                parser.error("--min-games must be positive")
            report = data.rune_breakdown(args.champion, args.vs, args.role, args.patch, args.min_games, args.same_lane)
            console.print(f"Matching players: {report['sample_players']:,} | Known keystones: {report['players_with_keystone']:,}")
            if not any(report[kind] for kind in ("keystones", "secondary_trees", "sub_runes")):
                console.print("No rune breakdowns available for the selected players and minimum games.")
                return
            keys = ["name", "samples", "games", "win_rate", "avg_gold_diff_15m"]
            for kind in ("keystones", "secondary_trees", "sub_runes"):
                _show_table(kind.replace("_", " ").title(), keys, [[row[key] for key in keys] for row in report[kind]])
        elif args.command == "sql":
            result = data.query_sql(args.query)
            _show_table("SQL results", result["columns"], result["rows"])
            if result["truncated"]:
                console.print(f"Results truncated to {data.MAX_SQL_ROWS} rows.")
    except (data.ExplorerInputError, FileNotFoundError) as exc:
        console.print(f"[red]Error:[/red] {exc}", highlight=False)
        sys.exit(1)


if __name__ == "__main__":
    main()
