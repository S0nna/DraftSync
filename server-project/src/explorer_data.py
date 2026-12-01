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
          same_lane=False, order=None, keystone=None, rune=None) -> dict[str, Any]:
    sort_columns = {"wpa_delta": "avg_wpa_delta", "win_rate": "win_rate", "purchases": "purchases",
                    "avg_completion_minute": "avg_completion_minute"}
    if sort not in sort_columns:
        raise ExplorerInputError(f"Unknown sort: {sort}")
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
        "SELECT item_id, item_name, COUNT(*) AS purchases, "
        "COUNT(DISTINCT match_id) AS games, AVG(wpa_delta) AS avg_wpa_delta, "
        "AVG(minute) AS avg_completion_minute, AVG(CAST(purchaser_win AS DOUBLE)) AS win_rate "
        "FROM item_wpa_events" + where +
        " GROUP BY item_id, item_name HAVING COUNT(DISTINCT match_id) >= ? "
        f"ORDER BY {sort_columns[sort]} DESC, item_id LIMIT ?"
    )
    with _query_slots:
        connection = _connect()
        try:
            return {"items": _dict_rows(connection.execute(sql, [*parameters, min_games, limit]))}
        finally:
            connection.close()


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


def wpa_delta(previous: dict[str, Any], current: dict[str, Any]) -> float:
    if __package__:
        from .predict import compute_wpa_delta
    else:
        from predict import compute_wpa_delta
    with _inference_slot:
        return compute_wpa_delta(previous, current)
