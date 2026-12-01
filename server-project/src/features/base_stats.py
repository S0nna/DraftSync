"""Team and role-specific player statistic differentials."""
from __future__ import annotations

import polars as pl


ROLES = ("top", "jungle", "mid", "bot", "support")
STATS = (
    "total_gold",
    "xp",
    "level",
    "kills",
    "assists",
    "minions_killed",
    "jungle_minions_killed",
)
OUTPUTS = {
    f"{role}_{stat}_diff": pl.Float64
    for role in ROLES
    for stat in STATS
}
OUTPUTS.update({f"{stat}_diff": pl.Float64 for stat in STATS})
OUTPUTS["gold_diff"] = pl.Float64
OUTPUTS["cs_diff"] = pl.Float64
OUTPUTS.update({f"{role}_cs_diff": pl.Float64 for role in ROLES})
ROLE_ALIASES = {
    "MIDDLE": "mid",
    "MID": "mid",
    "BOTTOM": "bot",
    "ADC": "bot",
    "UTILITY": "support",
    "SUPPORT": "support",
}


def _summary(players: list[dict]) -> dict[str, float]:
    if isinstance(players, pl.Series):
        players = players.to_list()
    totals = {
        team: {stat: 0.0 for stat in STATS}
        for team in (100, 200)
    }
    role_totals = {
        (team, role): {stat: 0.0 for stat in STATS}
        for team in (100, 200)
        for role in ROLES
    }
    for player in players or []:
        team = player.get("team_id")
        if team not in totals:
            continue
        role_name = str(player.get("role", "")).upper()
        role = ROLE_ALIASES.get(role_name, role_name.lower())
        for stat in STATS:
            value = float(player.get(stat) or 0)
            totals[team][stat] += value
            if (team, role) in role_totals:
                role_totals[(team, role)][stat] += value

    result = {
        f"{stat}_diff": totals[100][stat] - totals[200][stat]
        for stat in STATS
    }
    result["gold_diff"] = result["total_gold_diff"]
    result["cs_diff"] = (
        totals[100]["minions_killed"] + totals[100]["jungle_minions_killed"]
        - totals[200]["minions_killed"] - totals[200]["jungle_minions_killed"]
    )
    for role in ROLES:
        for stat in STATS:
            result[f"{role}_{stat}_diff"] = (
                role_totals[(100, role)][stat] - role_totals[(200, role)][stat]
            )
        result[f"{role}_cs_diff"] = (
            role_totals[(100, role)]["minions_killed"]
            + role_totals[(100, role)]["jungle_minions_killed"]
            - role_totals[(200, role)]["minions_killed"]
            - role_totals[(200, role)]["jungle_minions_killed"]
        )
    return result


def extract(df: pl.DataFrame) -> pl.DataFrame:
    if "players" not in df.columns:
        raise ValueError("base_stats requires the standardized 'players' column")
    struct = pl.col("players").map_elements(
        _summary,
        return_dtype=pl.Struct(OUTPUTS),
        skip_nulls=False,
    )
    return df.with_columns(struct.alias("_base_stats")).unnest("_base_stats")
