"""Shared, bounded DuckDB queries for the explorer CLI and API."""
from __future__ import annotations

import datetime
import decimal
import json
import math
import threading
from pathlib import Path
from typing import Any

import duckdb
import polars as pl

if __package__:
    from .predict import score_match_wpa
else:
    from predict import score_match_wpa


ROOT = Path(__file__).resolve().parents[1]
PROCESSED = ROOT / "data" / "processed"
FRAMES = PROCESSED / "frames.parquet"
INDEX = PROCESSED / "matches_index.parquet"
EVENTS = PROCESSED / "item_wpa_events.parquet"
MAX_SQL_ROWS = 500
_query_slots = threading.BoundedSemaphore(2)
_inference_slot = threading.BoundedSemaphore(1)
ROLE_ALIASES = {"MID": "MIDDLE", "BOT": "BOTTOM", "ADC": "BOTTOM", "SUPPORT": "UTILITY"}
MIN_ITEM_GAMES = 50
MIN_ITEM_PICK_RATE = 0.01


class ExplorerInputError(ValueError):
    pass


def _literal(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def _connect() -> duckdb.DuckDBPyConnection:
    frame_files = sorted(FRAMES.glob("part-*.parquet"))
    participants = INDEX.parent / "participants_index.parquet"
    if not frame_files or not INDEX.is_file() or not EVENTS.is_file() or not participants.is_file():
        raise FileNotFoundError("Explorer indexes or processed frames are missing; run src/build_indexes.py")
    paths = [str(path.resolve()) for path in [*frame_files, INDEX, EVENTS, participants]]
    connection = duckdb.connect(config={
        "threads": 2,
        "memory_limit": "1GB",
        "autoload_known_extensions": "false",
        "autoinstall_known_extensions": "false",
        "allow_unsigned_extensions": "false",
        "python_enable_replacements": "false",
    })
    try:
        connection.execute("SET allowed_paths = ?", [paths])
        connection.execute("SET enable_external_access = false")
        connection.execute(
            "CREATE VIEW frames AS SELECT * FROM read_parquet(["
            + ", ".join(_literal(path) for path in paths[:-3]) + "])"
        )
        connection.execute(
            f"CREATE VIEW matches_index AS SELECT * FROM read_parquet({_literal(paths[-3])})"
        )
        connection.execute(
            f"CREATE VIEW item_wpa_events AS SELECT * FROM read_parquet({_literal(paths[-2])})"
        )
        connection.execute(
            f"CREATE VIEW participants_index AS SELECT * FROM read_parquet({_literal(paths[-1])})"
        )
        for name in ("frames", "matches_index", "item_wpa_events", "participants_index"):
            connection.execute(f'CREATE VIEW "{name}.parquet" AS SELECT * FROM {name}')
        return connection
    except Exception:
        connection.close()
        raise


def _json_value(value: Any) -> Any:
    if value is None or isinstance(value, (str, bool, int)):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, decimal.Decimal):
        return float(value)
    if isinstance(value, (datetime.date, datetime.time, datetime.datetime)):
        return value.isoformat()
    if isinstance(value, bytes):
        return value.hex()
    if isinstance(value, (list, tuple)):
        return [_json_value(item) for item in value]
    if isinstance(value, dict):
        return {str(key): _json_value(item) for key, item in value.items()}
    return str(value)


def _result(cursor: duckdb.DuckDBPyConnection, limit: int | None = None) -> dict[str, Any]:
    columns = [column[0] for column in cursor.description]
    values = cursor.fetchmany(limit + 1) if limit is not None else cursor.fetchall()
    truncated = limit is not None and len(values) > limit
    if truncated:
        values = values[:limit]
    rows = [[_json_value(value) for value in row] for row in values]
    return {"columns": columns, "rows": rows, "truncated": truncated}


def _dict_rows(cursor: duckdb.DuckDBPyConnection) -> list[dict[str, Any]]:
    result = _result(cursor)
    return [dict(zip(result["columns"], row)) for row in result["rows"]]


def query_sql(query: str) -> dict[str, Any]:
    if not query.strip():
        raise ExplorerInputError("SQL query must not be empty")
    with _query_slots:
        connection = _connect()
        try:
            statements = connection.extract_statements(query)
            if len(statements) != 1 or statements[0].type != duckdb.StatementType.SELECT:
                raise ExplorerInputError("Only one read-only SELECT or WITH query is allowed")
            return _result(connection.execute(query), MAX_SQL_ROWS)
        except duckdb.Error as exc:
            raise ExplorerInputError(str(exc)) from exc
        finally:
            connection.close()


def _role(role: str) -> str:
    value = role.upper()
    return ROLE_ALIASES.get(value, value)


def enemy_jungle_matchups(patch: str, role: str, enemy: str) -> dict[str, tuple[int, int]]:
    with _query_slots:
        connection = _connect()
        try:
            rows = connection.execute(
                """SELECT p.champion, count(*) AS games,
                          sum(CAST(p.won AS INTEGER)) AS wins
                   FROM participants_index p
                   JOIN participants_index e ON p.match_id = e.match_id AND p.team_id <> e.team_id
                   WHERE p.game_version = ? AND p.role = ? AND p.role_unique AND p.won IS NOT NULL
                     AND e.game_version = ? AND e.role = 'JUNGLE' AND e.role_unique
                     AND lower(e.champion) = lower(?)
                   GROUP BY p.champion""",
                [patch, role, patch, enemy],
            ).fetchall()
            return {champion: (int(games), int(wins)) for champion, games, wins in rows}
        finally:
            connection.close()


def _player_conditions(champion, vs_champion, same_lane, role, keystone, alias="p"):
    conditions = []
    parameters: list[Any] = []
    for column, value in (("champion", champion), ("role", _role(role) if role else None), ("keystone", keystone)):
        if value:
            conditions.append(f"lower({alias}.{column}) = lower(?)")
            parameters.append(value)
    if same_lane and not vs_champion:
        raise ExplorerInputError("same_lane requires an enemy champion")
    if vs_champion:
        lane = (f" AND enemy.role = {alias}.role AND {alias}.role IN ('TOP','JUNGLE','MIDDLE','BOTTOM','UTILITY')"
                f" AND {alias}.role_unique AND enemy.role_unique") if same_lane else ""
        conditions.append(
            f"EXISTS (SELECT 1 FROM participants_index enemy "
            f"WHERE enemy.match_id = {alias}.match_id AND enemy.team_id <> {alias}.team_id "
            f"AND lower(enemy.champion) = lower(?){lane})"
        )
        parameters.append(vs_champion)
    return conditions, parameters


def _match_conditions(champion=None, vs_champion=None, same_lane=False, role=None, keystone=None,
                      region=None, patch=None, min_duration=None):
    conditions, parameters = [], []
    for column, value in (("region", region), ("game_version", patch)):
        if value:
            conditions.append(f"lower(m.{column}) = lower(?)")
            parameters.append(value)
    if min_duration is not None:
        conditions.append("m.duration_minutes >= ?")
        parameters.append(min_duration)
    player, values = _player_conditions(champion, vs_champion, same_lane, role, keystone)
    if player:
        conditions.append("m.match_id IN (SELECT p.match_id FROM participants_index p WHERE " + " AND ".join(player) + ")")
        parameters.extend(values)
    return (" WHERE " + " AND ".join(conditions) if conditions else ""), parameters


def overview(champion=None, vs_champion=None, keystone=None) -> dict[str, Any]:
    with _query_slots:
        connection = _connect()
        try:
            where, parameters = _match_conditions(champion=champion, vs_champion=vs_champion, keystone=keystone)
            totals = _dict_rows(connection.execute(
                "SELECT COUNT(*) AS total_matches, COALESCE(SUM(frame_count), 0) AS total_frames, "
                "COUNT(*) FILTER (WHERE blue_win) AS blue_wins, "
                "COUNT(*) FILTER (WHERE NOT blue_win) AS red_wins FROM matches_index m" + where, parameters
            ))[0]
            patches = _dict_rows(connection.execute(
                "SELECT game_version AS patch, COUNT(*) AS matches FROM matches_index m" + where +
                " GROUP BY game_version ORDER BY matches DESC, patch", parameters
            ))
            schemas = {
                name: _dict_rows(connection.execute(f"DESCRIBE {name}"))
                for name in ("frames", "matches_index", "participants_index", "item_wpa_events")
            }
            champions = [r[0] for r in connection.execute(
                "SELECT DISTINCT p.champion FROM participants_index p "
                "WHERE p.champion IS NOT NULL ORDER BY 1").fetchall()]
            counts = connection.execute(
                "SELECT count(*), count(*) FILTER (WHERE p.keystone IS NOT NULL), "
                "count(*) FILTER (WHERE p.keystone IS NOT NULL OR p.primary_tree IS NOT NULL "
                "OR p.secondary_tree IS NOT NULL OR len(p.sub_runes) > 0 OR len(p.stat_shards) > 0) "
                "FROM participants_index p").fetchone()
            observed_runes = [r[0] for r in connection.execute(
                "SELECT DISTINCT rune FROM participants_index p, "
                "UNNEST(list_concat([p.keystone, p.primary_tree, p.secondary_tree], p.sub_runes)) AS r(rune) "
                "WHERE rune IS NOT NULL ORDER BY 1").fetchall()] if counts[2] else []
            win_rate = None
            if champion or vs_champion or keystone:
                player, values = _player_conditions(champion, vs_champion, False, None, keystone)
                win_rate = connection.execute(
                    "SELECT avg(CAST(p.won AS DOUBLE)) FROM participants_index p WHERE " + " AND ".join(player), values
                ).fetchone()[0]
            catalog = json.loads((ROOT / "config" / "runes.json").read_text(encoding="utf-8"))
            rune_catalog = sorted({v["name"] for v in catalog.values()})
            keystone_catalog = sorted({v["name"] for v in catalog.values() if v["is_keystone"]})
            sub_rune_catalog = sorted({v["name"] for v in catalog.values()
                                       if not v["is_keystone"] and v["tree"] != "Stat Shards" and v["name"] != v["tree"]})
            return {**totals, "win_rate": win_rate, "patches": patches, "schemas": schemas,
                    "champions": champions, "runes": observed_runes, "rune_catalog": rune_catalog,
                    "keystone_catalog": keystone_catalog, "sub_rune_catalog": sub_rune_catalog,
                    "rune_coverage": {"players": counts[0], "with_keystone": counts[1], "with_runes": counts[2]}}
        finally:
            connection.close()


def matches(region: str | None, patch: str | None, min_duration: float | None,
            limit: int, offset: int, *, champion=None, vs_champion=None, same_lane=False,
            role=None, keystone=None) -> dict[str, Any]:
    where, parameters = _match_conditions(champion, vs_champion, same_lane, role, keystone, region, patch, min_duration)
    with _query_slots:
        connection = _connect()
        try:
            total = connection.execute(
                "SELECT COUNT(*) FROM matches_index m" + where, parameters
            ).fetchone()[0]
            rows = _dict_rows(connection.execute(
                "SELECT m.* FROM matches_index m" + where
                + " ORDER BY match_id LIMIT ? OFFSET ?", [*parameters, limit, offset]
            ))
            return {"total": total, "limit": limit, "offset": offset, "matches": rows}
        finally:
            connection.close()


def items(role: str | None, patch: str | None, min_games: int,
          sort: str = "wpa_delta", limit: int = 200, *, champion=None, vs_champion=None,
          same_lane=False, order=None, keystone=None, rune=None,
          min_pick_rate: float = 0.0) -> dict[str, Any]:
    sort_columns = {"wpa_delta": "avg_wpa_delta", "win_rate": "win_rate", "purchases": "purchases",
                    "avg_completion_minute": "avg_completion_minute"}
    if sort not in sort_columns:
        raise ExplorerInputError(f"Unknown sort: {sort}")
    if not math.isfinite(min_pick_rate) or not 0 <= min_pick_rate <= 1:
        raise ExplorerInputError("min_pick_rate must be between 0 and 1")
    conditions = []
    parameters: list[Any] = []
    for column, value in (("role", _role(role) if role else None), ("game_version", patch),
                          ("champion", champion), ("keystone", keystone), ("item_slot_order", order)):
        if value:
            conditions.append(f"lower({column}) = lower(?)")
            parameters.append(value)
    if order and order not in ("1", "2", "3", "4+"):
        raise ExplorerInputError("order must be 1, 2, 3 or 4+")
    if same_lane and not vs_champion:
        raise ExplorerInputError("same_lane requires an enemy champion")
    if vs_champion:
        if same_lane:
            conditions.append("lower(lane_opponent) = lower(?)")
        else:
            conditions.append("list_contains(list_transform(enemy_champions, lambda x: lower(x)), lower(?))")
        parameters.append(vs_champion)
    if rune:
        conditions.append("list_contains(list_transform(sub_runes, lambda x: lower(x)), lower(?))")
        parameters.append(rune)
    where = " WHERE " + " AND ".join(conditions) if conditions else ""
    sql = (
        "WITH filtered AS (SELECT * FROM item_wpa_events" + where + "), "
        "cohort AS (SELECT COUNT(DISTINCT match_id) AS cohort_games FROM filtered), "
        "item_stats AS ("
        "SELECT item_id, item_name, COUNT(*) AS purchases, "
        "COUNT(DISTINCT match_id) AS games, AVG(wpa_delta) AS avg_wpa_delta, "
        "AVG(minute) AS avg_completion_minute, AVG(CAST(purchaser_win AS DOUBLE)) AS win_rate "
        "FROM filtered GROUP BY item_id, item_name "
        "HAVING COUNT(DISTINCT match_id) >= ?) "
        "SELECT item_stats.*, cohort.cohort_games, "
        "item_stats.games::DOUBLE / NULLIF(cohort.cohort_games, 0) AS pick_rate "
        "FROM item_stats CROSS JOIN cohort "
        "WHERE ? = 0 OR item_stats.games >= cohort.cohort_games * ? "
        f"ORDER BY {sort_columns[sort]} DESC, item_id LIMIT ?"
    )
    with _query_slots:
        connection = _connect()
        try:
            return {"items": _dict_rows(connection.execute(
                sql, [*parameters, min_games, min_pick_rate, min_pick_rate, limit]))}
        finally:
            connection.close()


def item_suggestions(champion: str, role: str, patch: str, opponent: str | None, order: str,
                     minute: float | None, gold_diff: float | None, min_games: int = 50) -> dict[str, Any]:
    """Compare same-patch purchases, with small-sample shrinkage and explicit cohorts."""
    if order not in ("1", "2", "3", "4+"):
        raise ExplorerInputError("order must be 1, 2, 3 or 4+")
    if not all(value.strip() for value in (champion, role, patch)):
        raise ExplorerInputError("champion, role and patch are required")
    if opponent is not None and not opponent.strip():
        raise ExplorerInputError("lane opponent must not be empty")
    if (minute is None) != (gold_diff is None):
        raise ExplorerInputError("minute and gold difference must be provided together")
    if minute is not None and (not math.isfinite(minute) or not math.isfinite(gold_diff) or minute < 0):
        raise ExplorerInputError("minute and gold difference must be finite, and minute must be non-negative")
    if min_games < 1:
        raise ExplorerInputError("minimum games must be positive")
    sql = """
        WITH candidates AS (
            SELECT * FROM item_wpa_events
            WHERE lower(champion) = lower(?) AND lower(role) = lower(?)
              AND (lower(game_version) = lower(?) OR lower(game_version) LIKE lower(?) || '.%')
              AND item_slot_order = ?
              AND purchaser_win IS NOT NULL
        ), cohort AS (SELECT count(DISTINCT match_id) AS cohort_games FROM candidates)
        SELECT e.item_id, e.item_name,
            c.cohort_games,
            count(DISTINCT e.match_id) AS games,
            count(DISTINCT e.match_id) FILTER (WHERE e.purchaser_win) AS wins,
            count(DISTINCT e.match_id) FILTER (WHERE lower(e.lane_opponent) = lower(?)) AS matchup_games,
            count(DISTINCT e.match_id) FILTER (WHERE lower(e.lane_opponent) = lower(?) AND e.purchaser_win) AS matchup_wins,
            count(DISTINCT e.match_id) FILTER (WHERE abs(e.minute - ?) <= 5
                AND abs((CASE WHEN e.team_id = 100 THEN f.gold_diff ELSE -f.gold_diff END) - ?) <= 3000) AS state_games,
            count(DISTINCT e.match_id) FILTER (WHERE abs(e.minute - ?) <= 5
                AND abs((CASE WHEN e.team_id = 100 THEN f.gold_diff ELSE -f.gold_diff END) - ?) <= 3000
                AND e.purchaser_win) AS state_wins
        FROM candidates e CROSS JOIN cohort c
        LEFT JOIN frames f ON e.match_id = f.match_id AND e.timestamp_ms = f.timestamp_ms
        GROUP BY e.item_id, e.item_name, c.cohort_games
        HAVING count(DISTINCT e.match_id) >= ?
           AND count(DISTINCT e.match_id) >= c.cohort_games * ?
    """
    with _query_slots:
        connection = _connect()
        try:
            rows = _dict_rows(connection.execute(sql, [champion, _role(role), patch, patch, order, opponent, opponent,
                                                       minute, gold_diff, minute, gold_diff,
                                                       max(min_games, MIN_ITEM_GAMES), MIN_ITEM_PICK_RATE]))
        finally:
            connection.close()
    weights = {"overall": 0.3, "matchup": 0.6, "state": 0.1} if order in ("1", "2") else {
        "overall": 0.35, "matchup": 0.1, "state": 0.55}
    for row in rows:
        row["pick_rate"] = row["games"] / row["cohort_games"]
        cohorts = (("overall", row["games"], row["wins"]),
                   ("matchup", row["matchup_games"], row["matchup_wins"]),
                   ("state", row["state_games"], row["state_wins"]))
        # Empty or small cohorts contribute less, rather than masquerading as strong evidence.
        effective = [(weights[name] * n / (n + 20), (wins + 10) / (n + 20)) for name, n, wins in cohorts]
        total = sum(weight for weight, _ in effective)
        row["score"] = sum(weight * rate for weight, rate in effective) / total
    rows.sort(key=lambda row: (-row["score"], -row["games"], row["item_id"]))
    return {"items": rows[:20], "weights": weights, "state_window": {"minute": 5, "gold": 3000},
            "filtering": {"minimum_games": max(min_games, MIN_ITEM_GAMES),
                          "minimum_pick_rate": MIN_ITEM_PICK_RATE},
            "note": "Observed match wins, smoothed toward 50%; cohorts overlap. Context-based, not causal."}


def rune_breakdown(champion=None, vs_champion=None, role=None, patch=None, min_games=30, same_lane=False, keystone=None):
    player, parameters = _player_conditions(champion, vs_champion, same_lane, role, keystone)
    if patch:
        player.append("lower(p.game_version) = lower(?)")
        parameters.append(patch)
    where = " WHERE " + " AND ".join(player) if player else ""
    base = (
        "WITH players AS (SELECT p.match_id, p.keystone, p.secondary_tree, p.sub_runes, p.won, p.gold15 "
        "FROM participants_index p" + where + ") "
    )
    with _query_slots:
        connection = _connect()
        try:
            counts = connection.execute(base + "SELECT count(*), count(*) FILTER (WHERE keystone IS NOT NULL) FROM players",
                                        parameters).fetchone()
            results = {}
            for kind, source, column in (
                ("keystones", "players", "keystone"),
                ("secondary_trees", "players", "secondary_tree"),
                ("sub_runes", "players, UNNEST(sub_runes) AS t(rune)", "rune"),
            ):
                results[kind] = _dict_rows(connection.execute(
                    base + f"SELECT {column} AS name, count(*) AS samples, count(DISTINCT match_id) AS games, "
                    "avg(CAST(won AS DOUBLE)) AS win_rate, avg(gold15) AS avg_gold_diff_15m "
                    f"FROM {source} WHERE {column} IS NOT NULL GROUP BY {column} "
                    "HAVING count(DISTINCT match_id) >= ? ORDER BY samples DESC, name",
                    [*parameters, min_games]))
            return {**results, "sample_players": counts[0], "players_with_keystone": counts[1]}
        finally:
            connection.close()


def match_timeline(match_id: str) -> dict[str, Any] | None:
    with _query_slots:
        connection = _connect()
        try:
            match_rows = _dict_rows(connection.execute(
                "SELECT * FROM matches_index WHERE match_id = ?", [match_id]
            ))
            if not match_rows:
                return None
            metadata = match_rows[0]
            rune_catalog = json.loads((ROOT / "config" / "runes.json").read_text(encoding="utf-8"))
            for player in metadata["roster"]:
                player["stat_shard_names"] = [
                    rune_catalog.get(str(shard), {}).get("name", f"Unknown shard ({shard})")
                    for shard in player["stat_shards"]
                ]
            source = (FRAMES / metadata["source_file"]).resolve()
            if source.parent != FRAMES.resolve() or not source.is_file():
                raise RuntimeError(f"Invalid frame partition in match index: {metadata['source_file']}")
            table = connection.execute(
                "SELECT * FROM read_parquet(?) WHERE match_id = ? ORDER BY timestamp_ms",
                [str(source), match_id],
            ).to_arrow_table()
            frame = pl.from_arrow(table)
            if frame.height != metadata["frame_count"]:
                raise RuntimeError("The match index is stale; rebuild it with src/build_indexes.py")
            events = _dict_rows(connection.execute(
                "SELECT * FROM item_wpa_events WHERE match_id = ? "
                "ORDER BY timestamp_ms, team_id, participant_id, item_id", [match_id]
            ))
        finally:
            connection.close()
    with _inference_slot:
        scored = score_match_wpa(frame)
    events_by_timestamp: dict[int, list[dict[str, Any]]] = {}
    for event in events:
        events_by_timestamp.setdefault(event["timestamp_ms"], []).append(event)
    timeline = [
        {
            "minute": row["minute"],
            "timestamp_ms": row["timestamp_ms"],
            "gold_diff": row["gold_diff"],
            "blue_win_prob": row["win_prob"],
            "wpa_delta": row["wpa_delta"],
            "item_completions": events_by_timestamp.get(row["timestamp_ms"], []),
        }
        for row in scored.iter_rows(named=True)
    ]
    return {"match": metadata, "timeline": timeline, "item_purchases": events}


def predict(frame: dict[str, Any]) -> float:
    if __package__:
        from .predict import predict_win_prob
    else:
        from predict import predict_win_prob
    with _inference_slot:
        return predict_win_prob(frame)


def drivers(frame: dict[str, Any]) -> list[dict[str, Any]]:
    if __package__:
        from .predict import feature_drivers
    else:
        from predict import feature_drivers
    with _inference_slot:
        return feature_drivers(frame)


def wpa_delta(previous: dict[str, Any], current: dict[str, Any]) -> float:
    if __package__:
        from .predict import compute_wpa_delta
    else:
        from predict import compute_wpa_delta
    with _inference_slot:
        return compute_wpa_delta(previous, current)
