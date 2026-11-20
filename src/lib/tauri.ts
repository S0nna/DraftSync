import { invoke } from "@tauri-apps/api/core";
import type {
  AnalyticsSnapshot,
  CacheSummary,
  ClientSnapshot,
  DataDragonSync,
  IngestResult,
} from "../types";

export const syncDataDragon = () => invoke<DataDragonSync>("sync_ddragon");
export const getAnalytics = () => invoke<AnalyticsSnapshot>("get_analytics");
export const getCacheSummary = () => invoke<CacheSummary>("get_cache_summary");
export const getClientSnapshot = () => invoke<ClientSnapshot>("get_client_snapshot");
export const ingestMatches = (puuid: string, region: string, count: number) =>
  invoke<IngestResult>("ingest_matches", { puuid, region, count });
