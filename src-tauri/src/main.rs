use base64::Engine;
use futures_util::stream::{self, StreamExt};
use reqwest::{Client, StatusCode};
use rusqlite::{params, Connection, OptionalExtension};
use serde::{Deserialize, Serialize};
use serde_json::Value;
use std::collections::{HashMap, HashSet};
use std::path::PathBuf;
use std::sync::Mutex;
use std::time::{Duration, Instant};
use tauri::{Manager, State};
use tokio::time::sleep;

const BAYES_PRIOR_WEIGHT: f64 = 12.0;
const RIOT_API_BASE: &str = "https://{region}.api.riotgames.com";

struct AppState {
    db: Mutex<Connection>,
    cache_dir: PathBuf,
    http: Client,
    rate_limiter: Mutex<TokenBuckets>,
}

struct TokenBuckets {
    short_tokens: f64,
    long_tokens: f64,
    last_refill: Instant,
}

#[derive(Clone, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
struct Champion {
    id: String,
    name: String,
    title: String,
    tags: Vec<String>,
    icon_path: String,
}

#[derive(Serialize)]
#[serde(rename_all = "camelCase")]
struct DataDragonSync {
    version: String,
    champions: Vec<Champion>,
    from_cache: bool,
    warning: Option<String>,
}

#[derive(Serialize)]
#[serde(rename_all = "camelCase")]
struct DraftTeam {
    my_team: Vec<DraftPlayer>,
    their_team: Vec<DraftPlayer>,
    bans: Vec<i64>,
    phase: Option<String>,
    assigned_role: Option<DraftRole>,
}

#[derive(Serialize)]
#[serde(rename_all = "camelCase")]
struct ClientSnapshot {
    gameflow_phase: String,
    draft: Option<DraftTeam>,
}

#[derive(Debug, PartialEq, Eq, Serialize)]
#[serde(rename_all = "SCREAMING_SNAKE_CASE")]
enum DraftRole {
    Top,
    Jungle,
    Middle,
    Bottom,
    Utility,
}

fn assigned_role(position: &str) -> Option<DraftRole> {
    match position.to_ascii_lowercase().as_str() {
        "top" => Some(DraftRole::Top),
        "jungle" => Some(DraftRole::Jungle),
        "middle" => Some(DraftRole::Middle),
        "bottom" => Some(DraftRole::Bottom),
        "utility" => Some(DraftRole::Utility),
        _ => None,
    }
}

#[derive(Debug, Serialize)]
#[serde(rename_all = "camelCase")]
struct DraftPlayer {
    cell_id: i64,
    champion_id: Option<i64>,
    status: &'static str,
    is_local_player: bool,
}

#[derive(Serialize)]
#[serde(rename_all = "camelCase")]
struct ChampionBaseline {
    champion_id: String,
    games: u64,
    wins: u64,
    win_rate: f64,
}

#[derive(Serialize)]
#[serde(rename_all = "camelCase")]
struct PairStat {
    champion_id: String,
    other_champion_id: String,
    games: u64,
    wins: u64,
    delta: f64,
}

#[derive(Serialize)]
#[serde(rename_all = "camelCase")]
struct AnalyticsSnapshot {
    patch: Option<String>,
    matches_analyzed: usize,
    baselines: Vec<ChampionBaseline>,
    matchups: Vec<PairStat>,
    synergies: Vec<PairStat>,
}

#[derive(Serialize)]
#[serde(rename_all = "camelCase")]
struct CacheSummary {
    patch: Option<String>,
    previous_patch: Option<String>,
    match_count: u64,
    champion_count: u64,
}

#[derive(Serialize)]
#[serde(rename_all = "camelCase")]
struct IngestResult {
    patch: String,
    discovered: usize,
    ingested: usize,
    skipped: usize,
    excluded: usize,
}

#[derive(Default)]
struct Counts {
    games: u64,
    wins: u64,
}

fn initialize_database(connection: &Connection) -> Result<(), rusqlite::Error> {
    connection.execute_batch(
        "CREATE TABLE IF NOT EXISTS metadata (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS champions (
                id TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                title TEXT NOT NULL,
                tags TEXT NOT NULL,
                icon_path TEXT NOT NULL,
                version TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS match_cache (
                match_id TEXT PRIMARY KEY,
                status TEXT NOT NULL,
                patch TEXT,
                queue INTEGER,
                payload TEXT,
                error TEXT
            );",
    )
}

fn metadata(connection: &Connection, key: &str) -> Result<Option<String>, String> {
    connection
        .query_row("SELECT value FROM metadata WHERE key = ?1", [key], |row| {
            row.get(0)
        })
        .optional()
        .map_err(|error| format!("Could not read local metadata: {error}"))
}

fn set_metadata(connection: &Connection, key: &str, value: &str) -> Result<(), String> {
    connection
        .execute(
            "INSERT INTO metadata (key, value) VALUES (?1, ?2)
             ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            params![key, value],
        )
        .map(|_| ())
        .map_err(|error| format!("Could not save local metadata: {error}"))
}

fn load_champions_from_database(connection: &Connection) -> Result<Vec<Champion>, String> {
    let mut statement = connection
        .prepare("SELECT id, name, title, tags, icon_path FROM champions ORDER BY name")
        .map_err(|error| format!("Could not load cached champions: {error}"))?;
    let rows = statement
        .query_map([], |row| {
            let tags_json: String = row.get(3)?;
            let tags = serde_json::from_str(&tags_json).map_err(|error| {
                rusqlite::Error::FromSqlConversionFailure(
                    3,
                    rusqlite::types::Type::Text,
                    Box::new(error),
                )
            })?;
            Ok(Champion {
                id: row.get(0)?,
                name: row.get(1)?,
                title: row.get(2)?,
                tags,
                icon_path: row.get(4)?,
            })
        })
        .map_err(|error| format!("Could not read cached champions: {error}"))?;
    rows.collect::<Result<Vec<_>, _>>()
        .map_err(|error| format!("Could not decode cached champions: {error}"))
}

fn patch_number(version: &str) -> Result<String, String> {
    let mut parts = version.split('.');
    let major = parts.next().unwrap_or_default();
    let minor = parts.next().unwrap_or_default();
    if major.is_empty()
        || minor.is_empty()
        || !major.chars().all(|character| character.is_ascii_digit())
        || !minor.chars().all(|character| character.is_ascii_digit())
    {
        return Err(format!("Riot returned an invalid game version: {version}"));
    }
    Ok(format!("{major}.{minor}"))
}

fn previous_distinct_patch(versions: &[String]) -> Result<Option<String>, String> {
    let first = versions
        .first()
        .ok_or_else(|| "Data Dragon did not provide a current version.".to_string())?;
    let current = patch_number(first)?;
    for version in versions.iter().skip(1) {
        let patch = patch_number(version)?;
        if patch != current {
            return Ok(Some(patch));
        }
    }
    Ok(None)
}

#[tauri::command]
async fn sync_ddragon(state: State<'_, AppState>) -> Result<DataDragonSync, String> {
    let versions_url = "https://ddragon.leagueoflegends.com/api/versions.json";
    let online_result: Result<DataDragonSync, String> = async {
        let response = state
            .http
            .get(versions_url)
            .send()
            .await
            .map_err(|error| format!("Data Dragon is unavailable: {error}"))?
            .error_for_status()
            .map_err(|error| format!("Data Dragon returned an error: {error}"))?;
        let versions: Vec<String> = response
            .json()
            .await
            .map_err(|error| format!("Could not decode Data Dragon versions: {error}"))?;
        let previous_patch = previous_distinct_patch(&versions)?;
        let version = versions
            .first()
            .ok_or_else(|| "Data Dragon did not provide a current version.".to_string())?
            .clone();

        let champion_url = format!(
            "https://ddragon.leagueoflegends.com/cdn/{version}/data/en_US/champion.json"
        );
        let response = state
            .http
            .get(&champion_url)
            .send()
            .await
            .map_err(|error| format!("Could not fetch official champion data: {error}"))?
            .error_for_status()
            .map_err(|error| format!("Data Dragon champion data returned an error: {error}"))?;
        let payload: Value = response
            .json()
            .await
            .map_err(|error| format!("Could not decode official champion data: {error}"))?;
        let data = payload
            .get("data")
            .and_then(Value::as_object)
            .ok_or_else(|| "Data Dragon champion data has an unexpected shape.".to_string())?;
        let icons_dir = state.cache_dir.join("champion-icons").join(&version);
        std::fs::create_dir_all(&icons_dir)
            .map_err(|error| format!("Could not create the champion icon cache: {error}"))?;

        let pending_icons: Vec<(String, String)> = data
            .values()
            .filter_map(|item| {
                let id = item.get("id")?.as_str()?.to_string();
                let filename = item.get("image")?.get("full")?.as_str()?.to_string();
                let path = icons_dir.join(&filename);
                (!path.exists()).then_some((id, filename))
            })
            .collect();
        let http = state.http.clone();
        let version_for_icons = version.clone();
        let icons_dir_for_tasks = icons_dir.clone();
        let icon_results = stream::iter(pending_icons.into_iter().map(move |(id, filename)| {
            let http = http.clone();
            let version = version_for_icons.clone();
            let icons_dir = icons_dir_for_tasks.clone();
            async move {
                let url = format!(
                    "https://ddragon.leagueoflegends.com/cdn/{version}/img/champion/{filename}"
                );
                let path = icons_dir.join(&filename);
                let response = http
                    .get(url)
                    .send()
                    .await
                    .map_err(|error| format!("{id}: {error}"))?
                    .error_for_status()
                    .map_err(|error| format!("{id}: {error}"))?;
                let bytes = response
                    .bytes()
                    .await
                    .map_err(|error| format!("{id}: {error}"))?;
                std::fs::write(path, bytes).map_err(|error| format!("{id}: {error}"))
            }
        }))
        .buffer_unordered(8)
        .collect::<Vec<Result<(), String>>>()
        .await;
        let icon_errors = icon_results
            .into_iter()
            .filter_map(Result::err)
            .collect::<Vec<_>>();

        let mut champions = Vec::with_capacity(data.len());
        for item in data.values() {
            let id = item
                .get("key")
                .and_then(Value::as_str)
                .ok_or_else(|| "A champion is missing its official numeric key.".to_string())?;
            let tags = item
                .get("tags")
                .and_then(Value::as_array)
                .ok_or_else(|| format!("Champion {id} is missing its tags."))?
                .iter()
                .filter_map(Value::as_str)
                .map(str::to_string)
                .collect::<Vec<_>>();
            let filename = item
                .get("image")
                .and_then(|image| image.get("full"))
                .and_then(Value::as_str)
                .ok_or_else(|| format!("Champion {id} is missing its icon filename."))?;
            champions.push(Champion {
                id: id.to_string(),
                name: item
                    .get("name")
                    .and_then(Value::as_str)
                    .unwrap_or(id)
                    .to_string(),
                title: item
                    .get("title")
                    .and_then(Value::as_str)
                    .unwrap_or_default()
                    .to_string(),
                tags,
                icon_path: icons_dir.join(filename).to_string_lossy().to_string(),
            });
        }
        champions.sort_by(|left, right| left.name.cmp(&right.name));

        let connection = state
            .db
            .lock()
            .map_err(|_| "The local database lock is unavailable.".to_string())?;
        let transaction = connection
            .unchecked_transaction()
            .map_err(|error| format!("Could not update the champion cache: {error}"))?;
        transaction
            .execute("DELETE FROM champions", [])
            .map_err(|error| format!("Could not update cached champions: {error}"))?;
        for champion in &champions {
            let tags = serde_json::to_string(&champion.tags)
                .map_err(|error| format!("Could not encode champion tags: {error}"))?;
            transaction
                .execute(
                    "INSERT INTO champions (id, name, title, tags, icon_path, version)
                     VALUES (?1, ?2, ?3, ?4, ?5, ?6)",
                    params![
                        champion.id,
                        champion.name,
                        champion.title,
                        tags,
                        champion.icon_path,
                        version
                    ],
                )
                .map_err(|error| format!("Could not cache champion {}: {error}", champion.id))?;
        }
        set_metadata(&transaction, "patch", &patch_number(&version)?)?;
        set_metadata(&transaction, "ddragon_version", &version)?;
        if let Some(ref previous) = previous_patch {
            set_metadata(&transaction, "previous_patch", previous)?;
        } else {
            transaction
                .execute("DELETE FROM metadata WHERE key = 'previous_patch'", [])
                .map_err(|error| format!("Could not update previous-patch metadata: {error}"))?;
        }
        transaction
            .commit()
            .map_err(|error| format!("Could not save the champion cache: {error}"))?;

        let mut warnings = Vec::new();
        if !icon_errors.is_empty() {
            warnings.push(format!(
                "{} champion icons could not be cached; retry Data Dragon sync to complete the cache.",
                icon_errors.len()
            ));
        }
        if previous_patch.is_none() {
            warnings.push("Data Dragon did not provide a previous distinct patch.".to_string());
        }
        let warning = if warnings.is_empty() { None } else { Some(warnings.join(" ")) };
        Ok(DataDragonSync {
            version,
            champions,
            from_cache: false,
            warning,
        })
    }
    .await;

    match online_result {
        Ok(result) => Ok(result),
        Err(network_error) => {
            let connection = state
                .db
                .lock()
                .map_err(|_| "The local database lock is unavailable.".to_string())?;
            let champions = load_champions_from_database(&connection)?;
            let version =
                metadata(&connection, "ddragon_version")?.ok_or_else(|| network_error.clone())?;
            if champions.is_empty() {
                return Err(network_error);
            }
            Ok(DataDragonSync {
                version: version.clone(),
                champions,
                from_cache: true,
                warning: Some(format!(
                    "Data Dragon is offline; using cached patch {version}. {network_error}"
                )),
            })
        }
    }
}

fn validate_match_v5_region(region: &str) -> Result<&'static str, String> {
    match region {
        "americas" => Ok("americas"),
        "europe" => Ok("europe"),
        "asia" => Ok("asia"),
        "sea" => Ok("sea"),
        _ => Err("Choose a supported Match-V5 region: americas, europe, asia, or sea.".into()),
    }
}

fn validate_puuid(puuid: &str) -> Result<(), String> {
    if puuid.is_empty()
        || puuid.len() > 128
        || !puuid.chars().all(|character| {
            character.is_ascii_alphanumeric() || character == '-' || character == '_'
        })
    {
        return Err("The PUUID contains invalid characters.".into());
    }
    Ok(())
}

async fn acquire_riot_slot(state: &AppState) -> Result<(), String> {
    loop {
        let now = Instant::now();
        let wait_for = {
            let mut requests = state
                .rate_limiter
                .lock()
                .map_err(|_| "The Riot API token bucket is unavailable.".to_string())?;
            let elapsed = now.duration_since(requests.last_refill).as_secs_f64();
            requests.short_tokens = (requests.short_tokens + elapsed * 20.0).min(20.0);
            requests.long_tokens = (requests.long_tokens + elapsed * (100.0 / 120.0)).min(100.0);
            requests.last_refill = now;
            if requests.short_tokens >= 1.0 && requests.long_tokens >= 1.0 {
                requests.short_tokens -= 1.0;
                requests.long_tokens -= 1.0;
                return Ok(());
            }
            let short_wait = (1.0 - requests.short_tokens).max(0.0) / 20.0;
            let long_wait = (1.0 - requests.long_tokens).max(0.0) / (100.0 / 120.0);
            Duration::from_secs_f64(short_wait.max(long_wait).max(0.001))
        };
        sleep(wait_for).await;
    }
}

async fn riot_json(state: &AppState, url: &str) -> Result<Value, String> {
    let api_key = std::env::var("RIOT_API_KEY").map_err(|_| {
        "RIOT_API_KEY is not set. Add it to the process environment or the ignored .env file."
            .to_string()
    })?;
    if api_key.trim().is_empty() {
        return Err("RIOT_API_KEY is empty. Add a valid Riot personal development key.".into());
    }

    let mut backoff = 1u64;
    for attempt in 0..=5 {
        acquire_riot_slot(state).await?;
        let response = state
            .http
            .get(url)
            .header("X-Riot-Token", &api_key)
            .send()
            .await
            .map_err(|error| format!("Riot API request failed: {error}"))?;
        if response.status() == StatusCode::TOO_MANY_REQUESTS {
            if attempt == 5 {
                return Err("Riot API rate limit persisted after five retries.".into());
            }
            let retry_after = response
                .headers()
                .get("Retry-After")
                .and_then(|value| value.to_str().ok())
                .and_then(|value| value.parse::<u64>().ok())
                .unwrap_or(backoff);
            sleep(Duration::from_secs(retry_after.max(backoff))).await;
            backoff = backoff.saturating_mul(2);
            continue;
        }
        if response.status() == StatusCode::UNAUTHORIZED
            || response.status() == StatusCode::FORBIDDEN
        {
            return Err(
                "Riot rejected the API key (401/403). Generate a fresh 24-hour development key and update RIOT_API_KEY.".into(),
            );
        }
        let response = response
            .error_for_status()
            .map_err(|error| format!("Riot API returned an error: {error}"))?;
        return response
            .json::<Value>()
            .await
            .map_err(|error| format!("Could not decode Riot API response: {error}"));
    }
    Err("Riot API request retries were exhausted.".into())
}

fn reserve_match(connection: &Connection, match_id: &str) -> Result<bool, String> {
    connection
        .execute(
            "INSERT OR IGNORE INTO match_cache (match_id, status) VALUES (?1, 'pending')",
            [match_id],
        )
        .map_err(|error| format!("Could not reserve match ID locally: {error}"))?;
    let status: String = connection
        .query_row(
            "SELECT status FROM match_cache WHERE match_id = ?1",
            [match_id],
            |row| row.get(0),
        )
        .map_err(|error| format!("Could not check the local match cache: {error}"))?;
    Ok(status == "pending")
}

fn save_match(
    connection: &Connection,
    match_id: &str,
    status: &str,
    patch: Option<&str>,
    queue: Option<i64>,
    payload: Option<&str>,
    error: Option<&str>,
) -> Result<(), String> {
    connection
        .execute(
            "UPDATE match_cache SET status = ?2, patch = ?3, queue = ?4, payload = ?5, error = ?6
             WHERE match_id = ?1",
            params![match_id, status, patch, queue, payload, error],
        )
        .map(|_| ())
        .map_err(|database_error| format!("Could not save match data locally: {database_error}"))
}

#[tauri::command]
async fn ingest_matches(
    state: State<'_, AppState>,
    puuid: String,
    region: String,
    count: u16,
) -> Result<IngestResult, String> {
    validate_puuid(&puuid)?;
    let region = validate_match_v5_region(&region)?;
    let count = count.clamp(1, 100);
    let base = RIOT_API_BASE.replace("{region}", region);
    let ids_url =
        format!("{base}/lol/match/v5/matches/by-puuid/{puuid}/ids?start=0&count={count}&queue=420");
    let ids_value = riot_json(&state, &ids_url).await?;
    let match_ids = ids_value
        .as_array()
        .ok_or_else(|| "Riot returned an invalid match ID list.".to_string())?
        .iter()
        .map(|value| {
            value
                .as_str()
                .map(str::to_string)
                .ok_or_else(|| "Riot returned a non-string match ID.".to_string())
        })
        .collect::<Result<Vec<_>, _>>()?;
    let patch = {
        let connection = state
            .db
            .lock()
            .map_err(|_| "The local database lock is unavailable.".to_string())?;
        metadata(&connection, "patch")?.ok_or_else(|| {
            "Sync official Data Dragon patch data before importing matches.".to_string()
        })?
    };

    let mut ingested = 0;
    let mut skipped = 0;
    let mut excluded = 0;
    for match_id in &match_ids {
        if match_id.is_empty()
            || match_id.len() > 80
            || !match_id.chars().all(|character| {
                character.is_ascii_alphanumeric() || character == '_' || character == '-'
            })
        {
            return Err("Riot returned a match ID with invalid characters.".into());
        }
        let should_fetch = {
            let connection = state
                .db
                .lock()
                .map_err(|_| "The local database lock is unavailable.".to_string())?;
            reserve_match(&connection, match_id)?
        };
        if !should_fetch {
            skipped += 1;
            continue;
        }

        let detail_url = format!("{base}/lol/match/v5/matches/{match_id}");
        let details = match riot_json(&state, &detail_url).await {
            Ok(details) => details,
            Err(error) => {
                let connection = state
                    .db
                    .lock()
                    .map_err(|_| "The local database lock is unavailable.".to_string())?;
                save_match(
                    &connection,
                    match_id,
                    "failed",
                    None,
                    None,
                    None,
                    Some(&error),
                )?;
                return Err(error);
            }
        };
        let info = details
            .get("info")
            .ok_or_else(|| format!("Riot returned incomplete details for match {match_id}."))?;
        let queue = info
            .get("queueId")
            .and_then(Value::as_i64)
            .unwrap_or_default();
        let game_version = info
            .get("gameVersion")
            .and_then(Value::as_str)
            .ok_or_else(|| format!("Match {match_id} is missing its game version."))?;
        let match_patch = patch_number(game_version)?;
        if queue != 420 || match_patch != patch {
            let connection = state
                .db
                .lock()
                .map_err(|_| "The local database lock is unavailable.".to_string())?;
            save_match(
                &connection,
                match_id,
                "excluded",
                Some(&match_patch),
                Some(queue),
                None,
                None,
            )?;
            excluded += 1;
            continue;
        }
        let payload = serde_json::to_string(&details)
            .map_err(|error| format!("Could not encode match {match_id}: {error}"))?;
        let connection = state
            .db
            .lock()
            .map_err(|_| "The local database lock is unavailable.".to_string())?;
        save_match(
            &connection,
            match_id,
            "complete",
            Some(&match_patch),
            Some(queue),
            Some(&payload),
            None,
        )?;
        ingested += 1;
    }
    Ok(IngestResult {
        patch,
        discovered: match_ids.len(),
        ingested,
        skipped,
        excluded,
    })
}

fn participant_role(participant: &Value) -> Option<String> {
    ["teamPosition", "individualPosition"]
        .iter()
        .filter_map(|field| participant.get(*field).and_then(Value::as_str))
        .map(str::to_uppercase)
        .find(|role| {
            matches!(
                role.as_str(),
                "TOP" | "JUNGLE" | "MIDDLE" | "BOTTOM" | "UTILITY"
            )
        })
}

fn smooth_rate(wins: u64, games: u64) -> f64 {
    (wins as f64 + 0.5 * BAYES_PRIOR_WEIGHT) / (games as f64 + BAYES_PRIOR_WEIGHT)
}

#[tauri::command]
fn get_analytics(state: State<'_, AppState>) -> Result<AnalyticsSnapshot, String> {
    let connection = state
        .db
        .lock()
        .map_err(|_| "The local database lock is unavailable.".to_string())?;
    let patch = metadata(&connection, "patch")?;
    let Some(ref current_patch) = patch else {
        return Ok(AnalyticsSnapshot {
            patch,
            matches_analyzed: 0,
            baselines: Vec::new(),
            matchups: Vec::new(),
            synergies: Vec::new(),
        });
    };
    let mut statement = connection
        .prepare(
            "SELECT payload FROM match_cache
             WHERE status = 'complete' AND queue = 420 AND patch = ?1",
        )
        .map_err(|error| format!("Could not read cached match data: {error}"))?;
    let payloads = statement
        .query_map([current_patch], |row| row.get::<_, String>(0))
        .map_err(|error| format!("Could not query cached match data: {error}"))?
        .collect::<Result<Vec<_>, _>>()
        .map_err(|error| format!("Could not decode cached match data: {error}"))?;

    let mut baselines: HashMap<String, Counts> = HashMap::new();
    let mut matchup_counts: HashMap<(String, String), Counts> = HashMap::new();
    let mut synergy_counts: HashMap<(String, String), Counts> = HashMap::new();
    let mut matches_analyzed = 0;
    for payload in &payloads {
        let details: Value = serde_json::from_str(payload)
            .map_err(|error| format!("A cached match is invalid: {error}"))?;
        let Some(participants) = details
            .get("info")
            .and_then(|info| info.get("participants"))
            .and_then(Value::as_array)
        else {
            continue;
        };
        matches_analyzed += 1;
        let mut teams: HashMap<i64, Vec<(&Value, String, bool)>> = HashMap::new();
        for participant in participants {
            let Some(champion_id) = participant
                .get("championId")
                .and_then(Value::as_i64)
                .filter(|id| *id > 0)
            else {
                continue;
            };
            let Some(team_id) = participant.get("teamId").and_then(Value::as_i64) else {
                continue;
            };
            let wins = participant
                .get("win")
                .and_then(Value::as_bool)
                .unwrap_or(false);
            let champion = champion_id.to_string();
            let counts = baselines.entry(champion.clone()).or_default();
            counts.games += 1;
            counts.wins += u64::from(wins);
            teams
                .entry(team_id)
                .or_default()
                .push((participant, champion, wins));
        }

        let team_ids = teams.keys().copied().collect::<Vec<_>>();
        for team in teams.values() {
            for first in 0..team.len() {
                for second in (first + 1)..team.len() {
                    let mut pair = [team[first].1.clone(), team[second].1.clone()];
                    pair.sort();
                    let counts = synergy_counts
                        .entry((pair[0].clone(), pair[1].clone()))
                        .or_default();
                    counts.games += 1;
                    counts.wins += u64::from(team[first].2);
                }
            }
        }
        if team_ids.len() >= 2 {
            for first_team_index in 0..team_ids.len() {
                for second_team_index in (first_team_index + 1)..team_ids.len() {
                    let first_team = &teams[&team_ids[first_team_index]];
                    let second_team = &teams[&team_ids[second_team_index]];
                    for first in first_team {
                        let Some(first_role) = participant_role(first.0) else {
                            continue;
                        };
                        for second in second_team {
                            if participant_role(second.0).as_deref() != Some(first_role.as_str()) {
                                continue;
                            }
                            let counts = matchup_counts
                                .entry((first.1.clone(), second.1.clone()))
                                .or_default();
                            counts.games += 1;
                            counts.wins += u64::from(first.2);
                            let reverse = matchup_counts
                                .entry((second.1.clone(), first.1.clone()))
                                .or_default();
                            reverse.games += 1;
                            reverse.wins += u64::from(second.2);
                        }
                    }
                }
            }
        }
    }

    let baselines_by_id = baselines
        .iter()
        .map(|(champion, counts)| (champion.clone(), smooth_rate(counts.wins, counts.games)))
        .collect::<HashMap<_, _>>();
    let baseline_rows = baselines
        .into_iter()
        .map(|(champion_id, counts)| ChampionBaseline {
            champion_id,
            games: counts.games,
            wins: counts.wins,
            win_rate: smooth_rate(counts.wins, counts.games),
        })
        .collect::<Vec<_>>();

    let mut matchup_rows = matchup_counts
        .into_iter()
        .map(|((champion_id, other_champion_id), counts)| {
            let baseline = baselines_by_id.get(&champion_id).copied().unwrap_or(0.5);
            let opponent = baselines_by_id
                .get(&other_champion_id)
                .copied()
                .unwrap_or(0.5);
            let expected = if baseline + opponent > 0.0 {
                baseline / (baseline + opponent)
            } else {
                0.5
            };
            PairStat {
                champion_id,
                other_champion_id,
                games: counts.games,
                wins: counts.wins,
                delta: smooth_rate(counts.wins, counts.games) - expected,
            }
        })
        .collect::<Vec<_>>();
    matchup_rows.sort_by(|left, right| {
        left.champion_id
            .cmp(&right.champion_id)
            .then(left.other_champion_id.cmp(&right.other_champion_id))
    });

    let mut synergy_rows = synergy_counts
        .into_iter()
        .map(|((champion_id, other_champion_id), counts)| {
            let first = baselines_by_id.get(&champion_id).copied().unwrap_or(0.5);
            let second = baselines_by_id
                .get(&other_champion_id)
                .copied()
                .unwrap_or(0.5);
            PairStat {
                champion_id,
                other_champion_id,
                games: counts.games,
                wins: counts.wins,
                delta: smooth_rate(counts.wins, counts.games) - ((first + second) / 2.0),
            }
        })
        .collect::<Vec<_>>();
    synergy_rows.sort_by(|left, right| {
        left.champion_id
            .cmp(&right.champion_id)
            .then(left.other_champion_id.cmp(&right.other_champion_id))
    });

    Ok(AnalyticsSnapshot {
        patch,
        matches_analyzed,
        baselines: baseline_rows,
        matchups: matchup_rows,
        synergies: synergy_rows,
    })
}

#[tauri::command]
fn get_cache_summary(state: State<'_, AppState>) -> Result<CacheSummary, String> {
    let connection = state
        .db
        .lock()
        .map_err(|_| "The local database lock is unavailable.".to_string())?;
    let match_count = connection
        .query_row(
            "SELECT COUNT(*) FROM match_cache WHERE status = 'complete'",
            [],
            |row| row.get(0),
        )
        .map_err(|error| format!("Could not count cached matches: {error}"))?;
    let champion_count = connection
        .query_row("SELECT COUNT(*) FROM champions", [], |row| row.get(0))
        .map_err(|error| format!("Could not count cached champions: {error}"))?;
    Ok(CacheSummary {
        patch: metadata(&connection, "patch")?,
        previous_patch: metadata(&connection, "previous_patch")?,
        match_count,
        champion_count,
    })
}

fn first_existing_lockfile() -> Option<PathBuf> {
    if let Ok(path) = std::env::var("LEAGUE_CLIENT_LOCKFILE") {
        let path = PathBuf::from(path);
        if path.is_file() {
            return Some(path);
        }
        return None;
    }
    [
        PathBuf::from(r"C:\Riot Games\League of Legends\lockfile"),
        PathBuf::from(r"C:\Program Files\Riot Games\League of Legends\lockfile"),
        PathBuf::from(r"C:\Program Files (x86)\Riot Games\League of Legends\lockfile"),
    ]
    .into_iter()
    .find(|path| path.is_file())
}

fn parse_lockfile(lockfile: &str) -> Result<(u16, &str), String> {
    let parts: Vec<_> = lockfile.trim().split(':').collect();
    if parts.len() != 5 {
        return Err("League Client lockfile has an unexpected format.".into());
    }
    let port = parts[2]
        .parse::<u16>()
        .map_err(|_| "League Client lockfile contains an invalid port.".to_string())?;
    if port == 0 || parts[3].is_empty() {
        return Err("League Client lockfile contains an invalid port or password.".into());
    }
    if parts[4] != "https" {
        return Err("League Client lockfile specified an unsupported protocol.".into());
    }
    Ok((port, parts[3]))
}

fn parse_draft_session(session: &Value) -> Result<DraftTeam, String> {
    let actions = session
        .get("actions")
        .and_then(Value::as_array)
        .into_iter()
        .flatten()
        .filter_map(Value::as_array)
        .flatten()
        .filter(|action| action.get("type").and_then(Value::as_str) == Some("pick"))
        .filter_map(|action| {
            Some((
                action.get("actorCellId")?.as_i64()?,
                action
                    .get("championId")
                    .and_then(Value::as_i64)
                    .filter(|id| *id > 0),
                action
                    .get("completed")
                    .and_then(Value::as_bool)
                    .unwrap_or(false),
            ))
        })
        .collect::<Vec<_>>();
    let local_cell = session.get("localPlayerCellId").and_then(Value::as_i64);
    let team = |key: &str| -> Result<Vec<DraftPlayer>, String> {
        let players = session
            .get(key)
            .and_then(Value::as_array)
            .ok_or_else(|| format!("League Client session is missing {key}."))?;
        players
            .iter()
            .map(|player| {
                let cell_id = player
                    .get("cellId")
                    .and_then(Value::as_i64)
                    .ok_or_else(|| {
                        format!("League Client session has a player without a cell ID in {key}.")
                    })?;
                let champion = player
                    .get("championId")
                    .and_then(Value::as_i64)
                    .filter(|id| *id > 0);
                let intent = player
                    .get("championPickIntent")
                    .and_then(Value::as_i64)
                    .filter(|id| *id > 0);
                let pick = actions.iter().rev().find(|action| action.0 == cell_id);
                let (champion_id, status) = match pick {
                    Some((_, action_champion, true)) => (champion.or(*action_champion), "locked"),
                    Some((_, action_champion, false)) => {
                        (action_champion.or(intent).or(champion), "hover")
                    }
                    None if champion.is_some() => (champion, "selected"),
                    None => (intent, "hover"),
                };
                Ok(DraftPlayer {
                    cell_id,
                    champion_id,
                    status: if champion_id.is_some() {
                        status
                    } else {
                        "empty"
                    },
                    is_local_player: local_cell == Some(cell_id),
                })
            })
            .collect()
    };
    let mut bans = session
        .get("bans")
        .map(|bans| {
            ["myTeamBans", "theirTeamBans"]
                .iter()
                .filter_map(|key| bans.get(*key).and_then(Value::as_array))
                .flatten()
                .filter_map(Value::as_i64)
                .filter(|champion_id| *champion_id > 0)
                .collect::<HashSet<_>>()
                .into_iter()
                .collect::<Vec<_>>()
        })
        .unwrap_or_default();
    bans.sort_unstable();
    let my_team = team("myTeam")?;
    let their_team = team("theirTeam")?;
    let assigned_role = local_cell.and_then(|cell_id| {
        session
            .get("myTeam")
            .and_then(Value::as_array)?
            .iter()
            .find(|player| player.get("cellId").and_then(Value::as_i64) == Some(cell_id))?
            .get("assignedPosition")
            .and_then(Value::as_str)
            .and_then(assigned_role)
    });
    Ok(DraftTeam {
        my_team,
        their_team,
        bans,
        assigned_role,
        phase: session
            .get("timer")
            .and_then(|timer| timer.get("phase"))
            .and_then(Value::as_str)
            .map(str::to_string),
    })
}

#[tauri::command]
async fn get_client_snapshot() -> Result<ClientSnapshot, String> {
    let lockfile_path = first_existing_lockfile().ok_or_else(|| {
        "League Client lockfile not found. Start the client or set LEAGUE_CLIENT_LOCKFILE."
            .to_string()
    })?;
    let lockfile = std::fs::read_to_string(&lockfile_path)
        .map_err(|error| format!("Could not read the League Client lockfile: {error}"))?;
    let (port, password) = parse_lockfile(&lockfile)?;
    let authorization =
        base64::engine::general_purpose::STANDARD.encode(format!("riot:{password}"));
    let client = Client::builder()
        .danger_accept_invalid_certs(true)
        .redirect(reqwest::redirect::Policy::none())
        .timeout(Duration::from_secs(8))
        .build()
        .map_err(|error| {
            format!("Could not initialize the local League Client connection: {error}")
        })?;
    let response = client
        .get(format!(
            "https://127.0.0.1:{port}/lol-gameflow/v1/gameflow-phase"
        ))
        .header("Authorization", format!("Basic {authorization}"))
        .send()
        .await
        .map_err(|error| format!("Could not connect to the local League Client: {error}"))?;
    if !response.status().is_success() {
        return Err(format!(
            "League Client returned HTTP {} while reading game flow.",
            response.status()
        ));
    }
    let gameflow_phase: String = response
        .json()
        .await
        .map_err(|error| format!("Could not decode the League Client game-flow phase: {error}"))?;
    let draft = if matches!(gameflow_phase.as_str(), "ChampSelect" | "GameStart") {
        let response = client
            .get(format!(
                "https://127.0.0.1:{port}/lol-champ-select/v1/session"
            ))
            .header("Authorization", format!("Basic {authorization}"))
            .send()
            .await
            .map_err(|error| format!("Could not read Champion Select: {error}"))?;
        if response.status() == StatusCode::NOT_FOUND {
            None
        } else {
            if !response.status().is_success() {
                return Err(format!(
                    "League Client returned HTTP {} while reading Champion Select.",
                    response.status()
                ));
            }
            let session: Value = response
                .json()
                .await
                .map_err(|error| format!("Could not decode the League Client session: {error}"))?;
            Some(parse_draft_session(&session)?)
        }
    } else {
        None
    };
    Ok(ClientSnapshot {
        gameflow_phase,
        draft,
    })
}

fn main() {
    #[cfg(debug_assertions)]
    {
        let env_path = PathBuf::from(env!("CARGO_MANIFEST_DIR"))
            .join("..")
            .join(".env");
        if env_path.is_file() {
            dotenvy::from_path(env_path).expect("Could not load the local .env file.");
        } else {
            let _ = dotenvy::dotenv();
        }
    }
    #[cfg(not(debug_assertions))]
    {
        let _ = dotenvy::dotenv();
    }
    let http = Client::builder()
        .timeout(Duration::from_secs(30))
        .build()
        .expect("Could not initialize the official API HTTP client.");
    tauri::Builder::default()
        .setup(move |app| {
            let app_data = app.path().app_data_dir()?;
            let cache_dir = app_data.join("cache");
            std::fs::create_dir_all(&cache_dir)?;
            let connection = Connection::open(app_data.join("draftsync.sqlite"))?;
            initialize_database(&connection)?;
            app.manage(AppState {
                db: Mutex::new(connection),
                cache_dir,
                http,
                rate_limiter: Mutex::new(TokenBuckets {
                    short_tokens: 20.0,
                    long_tokens: 100.0,
                    last_refill: Instant::now(),
                }),
            });
            Ok(())
        })
        .invoke_handler(tauri::generate_handler![
            sync_ddragon,
            get_analytics,
            get_cache_summary,
            get_client_snapshot,
            ingest_matches
        ])
        .run(tauri::generate_context!())
        .expect("Error while running DraftSync.");
}

#[cfg(test)]
mod tests {
    use super::{parse_draft_session, parse_lockfile, previous_distinct_patch, DraftRole};
    use serde_json::json;

    #[test]
    fn previous_patch_skips_versions_from_same_balance_patch() {
        let versions = vec![
            "16.20.2".to_string(),
            "16.20.1".to_string(),
            "16.19.1".to_string(),
        ];
        assert_eq!(
            previous_distinct_patch(&versions).unwrap().as_deref(),
            Some("16.19")
        );
        assert_eq!(previous_distinct_patch(&versions[..2]).unwrap(), None);
        assert!(previous_distinct_patch(&[]).is_err());
        assert!(previous_distinct_patch(&["16.20.1".into(), "invalid".into()]).is_err());
        assert_eq!(
            previous_distinct_patch(&["27.1.1".into(), "26.24.1".into()])
                .unwrap()
                .as_deref(),
            Some("26.24")
        );
    }

    #[test]
    fn lockfile_uses_port_password_and_protocol_in_the_correct_order() {
        assert_eq!(
            parse_lockfile("LeagueClient:12345:54321:test-password:https\n").unwrap(),
            (54321, "test-password")
        );
        assert!(parse_lockfile("LeagueClient:12345:54321:test-password:http").is_err());
        assert!(parse_lockfile("LeagueClient:12345:0:test-password:https").is_err());
        assert!(parse_lockfile("LeagueClient:12345:not-a-port:test-password:https").is_err());
        assert!(parse_lockfile("LeagueClient:12345:54321::https").is_err());
    }

    #[test]
    fn session_tracks_hovers_locked_picks_swaps_and_empty_cells() {
        let session = json!({
            "localPlayerCellId": 0,
            "myTeam": [
                {"cellId": 0, "championId": 0, "championPickIntent": 11},
                {"cellId": 1, "championId": 22, "championPickIntent": 33},
                {"cellId": 2, "championId": 0, "championPickIntent": 77},
                {"cellId": 3, "championId": 0, "championPickIntent": 0},
                {"cellId": 4, "championId": 44, "championPickIntent": 0}
            ],
            "theirTeam": [
                {"cellId": 5, "championId": 55, "championPickIntent": 0},
                {"cellId": 6, "championId": 0, "championPickIntent": 0}
            ],
            "actions": [
                [
                    {"type": "ban", "actorCellId": 0, "championId": 99, "completed": true},
                    {"type": "pick", "actorCellId": 1, "championId": 21, "completed": true},
                    {"type": "pick", "actorCellId": 2, "championId": 66, "completed": false},
                    {"type": "pick", "actorCellId": 5, "championId": 55, "completed": true}
                ]
            ],
            "bans": {"myTeamBans": [10, -1], "theirTeamBans": [20, 10]},
            "timer": {"phase": "BAN_PICK"}
        });
        let parsed = parse_draft_session(&session).unwrap();
        let players = &parsed.my_team;
        assert_eq!(
            (
                players[0].cell_id,
                players[0].champion_id,
                players[0].status
            ),
            (0, Some(11), "hover")
        );
        assert!(players[0].is_local_player);
        assert_eq!(
            (players[1].champion_id, players[1].status),
            (Some(22), "locked")
        );
        assert_eq!(
            (players[2].champion_id, players[2].status),
            (Some(66), "hover")
        );
        assert_eq!((players[3].champion_id, players[3].status), (None, "empty"));
        assert_eq!(
            (players[4].champion_id, players[4].status),
            (Some(44), "selected")
        );
        assert_eq!(
            (
                parsed.their_team[0].champion_id,
                parsed.their_team[0].status
            ),
            (Some(55), "locked")
        );
        assert_eq!(
            (
                parsed.their_team[1].champion_id,
                parsed.their_team[1].status
            ),
            (None, "empty")
        );
        assert_eq!(parsed.bans, vec![10, 20]);
        assert_eq!(parsed.phase.as_deref(), Some("BAN_PICK"));

        let serialized = serde_json::to_value(parsed).unwrap();
        assert_eq!(serialized["myTeam"][0]["championId"], 11);
        assert_eq!(serialized["myTeam"][0]["isLocalPlayer"], true);
    }

    #[test]
    fn changing_and_clearing_a_hover_updates_the_snapshot() {
        let session = |intent| {
            json!({
                "localPlayerCellId": 0,
                "myTeam": [{"cellId": 0, "championId": 0, "championPickIntent": intent}],
                "theirTeam": [],
                "actions": [[{"type": "pick", "actorCellId": 0, "championId": 0, "completed": false}]]
            })
        };
        let initial = parse_draft_session(&session(11)).unwrap();
        let changed = parse_draft_session(&session(12)).unwrap();
        let cleared = parse_draft_session(&session(0)).unwrap();
        assert_eq!(initial.my_team[0].champion_id, Some(11));
        assert_eq!(changed.my_team[0].champion_id, Some(12));
        assert_eq!(cleared.my_team[0].champion_id, None);
        assert_eq!(cleared.my_team[0].status, "empty");
    }

    #[test]
    fn malformed_sessions_are_reported() {
        assert!(parse_draft_session(&json!({"myTeam": []})).is_err());
        assert!(parse_draft_session(&json!({"myTeam": [{}], "theirTeam": []})).is_err());
    }

    #[test]
    fn local_assigned_position_maps_all_roles_and_updates() {
        let session = |position: &str| {
            json!({
                "localPlayerCellId": 2,
                "myTeam": [
                    {"cellId": 1, "assignedPosition": "top"},
                    {"cellId": 2, "assignedPosition": position}
                ],
                "theirTeam": [{"cellId": 7, "assignedPosition": "jungle"}]
            })
        };
        for (position, expected) in [
            ("top", DraftRole::Top),
            ("jungle", DraftRole::Jungle),
            ("middle", DraftRole::Middle),
            ("bottom", DraftRole::Bottom),
            ("utility", DraftRole::Utility),
            ("MIDDLE", DraftRole::Middle),
        ] {
            let result = parse_draft_session(&session(position)).unwrap();
            assert_eq!(result.assigned_role, Some(expected));
        }
        let result = parse_draft_session(&session("utility")).unwrap();
        assert_eq!(
            serde_json::to_value(result).unwrap()["assignedRole"],
            "UTILITY"
        );
        assert_eq!(
            parse_draft_session(&session("")).unwrap().assigned_role,
            None
        );
        assert_eq!(
            parse_draft_session(&session("unselected"))
                .unwrap()
                .assigned_role,
            None
        );
        assert_eq!(
            parse_draft_session(&json!({
                "localPlayerCellId": 10,
                "myTeam": [{"cellId": 1, "assignedPosition": "top"}],
                "theirTeam": [{"cellId": 10, "assignedPosition": "jungle"}]
            }))
            .unwrap()
            .assigned_role,
            None
        );
        assert_eq!(
            parse_draft_session(&json!({
                "localPlayerCellId": 1,
                "myTeam": [{"cellId": 1}],
                "theirTeam": []
            }))
            .unwrap()
            .assigned_role,
            None
        );
    }
}
