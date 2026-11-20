import { convertFileSrc } from "@tauri-apps/api/core";
import {
  Activity,
  ArrowDownToLine,
  BookOpen,
  ChevronDown,
  CircleHelp,
  Crosshair,
  Database,
  Gauge,
  Layers3,
  LoaderCircle,
  RefreshCw,
  Search,
  Shield,
  Swords,
  X,
} from "lucide-react";
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { recommendBans, recommendationBreakdown } from "./analytics";
import { makeDraftSlots, recommendationIds, updateDraft } from "./draft";
import type { DraftSlot } from "./draft";
import {
  getAnalytics,
  getCacheSummary,
  getClientSnapshot,
  ingestMatches,
  syncDataDragon,
} from "./lib/tauri";
import type {
  AnalyticsSnapshot,
  CacheSummary,
  Champion,
  DataDragonSync,
  DraftTeam,
  PoolEntry,
  Role,
  Tier,
} from "./types";

type Page = "draft" | "pool" | "analytics" | "settings";

const roles: Role[] = ["TOP", "JUNGLE", "MIDDLE", "BOTTOM", "UTILITY"];
const tiers: Tier[] = ["S", "A", "B", "C"];
const tierWeight: Record<Tier, number> = { S: 1.35, A: 1.15, B: 1, C: 0.8 };
const roleName: Record<Role, string> = {
  TOP: "Top",
  JUNGLE: "Jungle",
  MIDDLE: "Mid",
  BOTTOM: "Bottom",
  UTILITY: "Support",
};
const defaultAnalytics: AnalyticsSnapshot = {
  patch: null,
  matchesAnalyzed: 0,
  baselines: [],
  matchups: [],
  synergies: [],
};
const defaultCache: CacheSummary = { patch: null, previousPatch: null, matchCount: 0, championCount: 0 };

function readStorage<T>(key: string, fallback: T): T {
  try {
    const stored = localStorage.getItem(key);
    return stored ? (JSON.parse(stored) as T) : fallback;
  } catch {
    return fallback;
  }
}

function ChampionPortrait({
  champion,
  size = "normal",
}: {
  champion?: Champion;
  size?: "normal" | "small";
}) {
  if (!champion) {
    return <span className={`portrait portrait-empty ${size}`}><Crosshair size={16} /></span>;
  }
  return (
    <img
      className={`portrait ${size}`}
      src={convertFileSrc(champion.iconPath)}
      alt=""
      title={champion.name}
    />
  );
}

function App() {
  const [page, setPage] = useState<Page>("draft");
  const [champions, setChampions] = useState<Champion[]>([]);
  const [analytics, setAnalytics] = useState<AnalyticsSnapshot>(defaultAnalytics);
  const [cache, setCache] = useState<CacheSummary>(defaultCache);
  const [draft, setDraft] = useState<DraftTeam | null>(() => readStorage("draftsync.activeDraft", null));
  const [gameflowPhase, setGameflowPhase] = useState<string | null>(null);
  const [sessionVisible, setSessionVisible] = useState(false);
  const [draftError, setDraftError] = useState("");
  const [loading, setLoading] = useState(true);
  const [syncWarning, setSyncWarning] = useState("");
  const [pool, setPool] = useState<PoolEntry[]>(() => readStorage("draftsync.pool", []));
  const [settings, setSettings] = useState(() =>
    readStorage("draftsync.settings", { puuid: "", region: "americas", matchCount: 50 }),
  );
  const [manualAllies, setManualAllies] = useState<number[]>([]);
  const [manualEnemies, setManualEnemies] = useState<number[]>([]);
  const [manualRole, setManualRole] = useState<Role>("MIDDLE");
  const [search, setSearch] = useState("");
  const [poolSelection, setPoolSelection] = useState("");
  const [poolRole, setPoolRole] = useState<Role>("MIDDLE");
  const [busy, setBusy] = useState(false);
  const [notice, setNotice] = useState("");
  const [error, setError] = useState("");
  const draftRequest = useRef(0);
  const appliedDraftRequest = useRef(0);
  const hadDraft = useRef(false);
  const role = draft?.assignedRole ?? manualRole;

  const refreshDraft = useCallback(async () => {
    const request = ++draftRequest.current;
    try {
      const state = await getClientSnapshot();
      if (request <= appliedDraftRequest.current) return;
      appliedDraftRequest.current = request;
      setDraft((previous) => updateDraft(previous, state));
      setGameflowPhase(state.gameflowPhase);
      setSessionVisible(state.draft !== null);
      setDraftError("");
    } catch (reason) {
      if (request <= appliedDraftRequest.current) return;
      appliedDraftRequest.current = request;
      setSessionVisible(false);
      setDraftError(String(reason));
    }
  }, []);

  const refreshData = useCallback(async () => {
    const [stats, summary] = await Promise.all([getAnalytics(), getCacheSummary()]);
    setAnalytics(stats);
    setCache(summary);
  }, []);

  useEffect(() => {
    let active = true;
    const bootstrap = async () => {
      try {
        const sync: DataDragonSync = await syncDataDragon();
        if (!active) return;
        setChampions(sync.champions);
        setSyncWarning(sync.warning ?? "");
        await refreshData();
      } catch (reason) {
        if (active) setError(String(reason));
      } finally {
        if (active) setLoading(false);
      }
    };
    void bootstrap();
    void refreshDraft();
    const timer = window.setInterval(() => void refreshDraft(), 2000);
    return () => {
      active = false;
      appliedDraftRequest.current = ++draftRequest.current;
      window.clearInterval(timer);
    };
  }, [refreshData, refreshDraft]);

  useEffect(() => {
    localStorage.setItem("draftsync.pool", JSON.stringify(pool));
  }, [pool]);

  useEffect(() => {
    localStorage.setItem("draftsync.settings", JSON.stringify(settings));
  }, [settings]);

  useEffect(() => {
    if (draft) localStorage.setItem("draftsync.activeDraft", JSON.stringify(draft));
    else localStorage.removeItem("draftsync.activeDraft");
  }, [draft]);

  useEffect(() => {
    if (hadDraft.current && !draft) {
      setManualAllies([]);
      setManualEnemies([]);
    }
    hadDraft.current = draft !== null;
  }, [draft]);

  const liveDraft = gameflowPhase === "ChampSelect" && sessionVisible && !draftError;
  const retainingDraft = Boolean(draft && !liveDraft);
  const championById = useMemo(
    () => new Map(champions.map((champion) => [champion.id, champion])),
    [champions],
  );
  const allySlots = useMemo(
    () => makeDraftSlots(draft?.myTeam ?? [], manualAllies),
    [draft?.myTeam, manualAllies],
  );
  const enemySlots = useMemo(
    () => makeDraftSlots(draft?.theirTeam ?? [], manualEnemies),
    [draft?.theirTeam, manualEnemies],
  );
  const alliedIds = useMemo(() => recommendationIds(allySlots, true), [allySlots]);
  const enemyIds = useMemo(() => recommendationIds(enemySlots, false), [enemySlots]);
  const scoringAllies = useMemo(
    () => recommendationIds(allySlots.filter((slot) => !slot.isLocalPlayer), false),
    [allySlots],
  );
  const allyTags = useMemo(
    () => scoringAllies.map((id) => championById.get(String(id))?.tags ?? []),
    [championById, scoringAllies],
  );
  const recommendations = useMemo(() => {
    const existing = new Set([...alliedIds, ...enemyIds, ...(draft?.bans ?? [])]);
    return champions
      .filter((champion) => !existing.has(Number(champion.id)))
      .map((champion) => {
        const entry = pool.find((item) => item.championId === champion.id && item.role === role);
        const breakdown = recommendationBreakdown({
          championId: champion.id,
          allyIds: scoringAllies,
          enemyIds,
          stats: analytics,
          poolWeight: entry?.weight ?? 1,
          tags: champion.tags,
          allyTags,
        });
        return { champion, score: breakdown.total, breakdown, entry };
      })
      .sort((left, right) => right.score - left.score)
      .slice(0, 5);
  }, [alliedIds, allyTags, analytics, champions, draft?.bans, enemyIds, pool, role, scoringAllies]);

  const banRecommendations = useMemo(() => {
    const rolePool = pool.filter((entry) => entry.role === role).map((entry) => entry.championId);
    const occupied = [
      ...allySlots.flatMap((slot) => slot.championId === null ? [] : [slot.championId]),
      ...enemySlots.flatMap((slot) => slot.championId === null ? [] : [slot.championId]),
      ...(draft?.bans ?? []),
    ];
    return recommendBans(analytics.matchups, rolePool, occupied)
      .filter((entry) => championById.has(entry.championId))
      .slice(0, 5);
  }, [analytics.matchups, allySlots, championById, draft?.bans, enemySlots, pool, role]);

  const filteredChampions = useMemo(() => {
    const query = search.trim().toLowerCase();
    return champions.filter((champion) => !query || champion.name.toLowerCase().includes(query));
  }, [champions, search]);

  const runSync = async () => {
    setBusy(true);
    setError("");
    try {
      const result = await syncDataDragon();
      setChampions(result.champions);
      setSyncWarning(result.warning ?? "");
      await refreshData();
      setNotice(`Data Dragon ${result.version} is up to date.`);
    } catch (reason) {
      setError(String(reason));
    } finally {
      setBusy(false);
    }
  };

  const runIngest = async () => {
    if (!settings.puuid.trim()) {
      setError("Enter a PUUID to collect match history.");
      return;
    }
    setBusy(true);
    setError("");
    setNotice("");
    try {
      const result = await ingestMatches(
        settings.puuid.trim(),
        settings.region,
        settings.matchCount,
      );
      await refreshData();
      setNotice(
        `${result.ingested} matches added for patch ${result.patch}; ${result.skipped} already stored and ${result.excluded} outside the current patch.`,
      );
    } catch (reason) {
      setError(String(reason));
    } finally {
      setBusy(false);
    }
  };

  const addPoolEntry = () => {
    if (!poolSelection || pool.some((entry) => entry.championId === poolSelection && entry.role === poolRole)) {
      return;
    }
    setPool((current) => [
      ...current,
      { championId: poolSelection, role: poolRole, tier: "A", weight: tierWeight.A },
    ]);
    setPoolSelection("");
  };

  const changeTier = (championId: string, entryRole: Role, tier: Tier) => {
    setPool((current) =>
      current.map((entry) =>
        entry.championId === championId && entry.role === entryRole
          ? { ...entry, tier, weight: tierWeight[tier] }
          : entry,
      ),
    );
  };

  const addManualPick = (team: "allies" | "enemies", championId: string) => {
    if (!championId) return;
    const numericId = Number(championId);
    if (team === "allies") setManualAllies((current) => [...new Set([...current, numericId])]);
    else setManualEnemies((current) => [...new Set([...current, numericId])]);
  };

  const nav = [
    { id: "draft" as const, label: "Draft room", icon: Swords },
    { id: "pool" as const, label: "Champion pool", icon: Layers3 },
    { id: "analytics" as const, label: "Analytics", icon: Activity },
    { id: "settings" as const, label: "Data & settings", icon: Database },
  ];

  if (loading) {
    return (
      <div className="loading-screen">
        <div className="brand-mark"><Swords size={19} /></div>
        <LoaderCircle className="spin" size={20} />
        <span>Preparing your draft workspace</span>
      </div>
    );
  }

  return (
    <div className="app-shell">
      <aside className="sidebar">
        <div className="brand">
          <div className="brand-mark"><Swords size={19} /></div>
          <div><strong>DraftSync</strong><span>COMPANION</span></div>
        </div>
        <div className="side-label">WORKSPACE</div>
        <nav className="nav-list" aria-label="Main navigation">
          {nav.map(({ id, label, icon: Icon }) => (
            <button
              className={`nav-item ${page === id ? "active" : ""}`}
              key={id}
              onClick={() => setPage(id)}
            >
              <Icon size={17} strokeWidth={1.8} />
              <span>{label}</span>
              {page === id && <span className="nav-indicator" />}
            </button>
          ))}
        </nav>
        <div className="sidebar-spacer" />
        <div className={`client-card ${gameflowPhase && !draftError ? "connected" : ""}`}>
          <span className="status-dot" />
          <div>
            <strong>{draftError ? "Client unavailable" : liveDraft ? "Champion Select" : retainingDraft ? "Draft retained" : "League Client"}</strong>
            <span>{draftError ? "Last draft kept" : gameflowPhase ?? "Connecting to client"}</span>
          </div>
          <button className="icon-button" aria-label="Refresh client" onClick={() => void refreshDraft()}>
            <RefreshCw size={14} />
          </button>
        </div>
        <div className="sidebar-foot"><Shield size={13} /> Private by design</div>
      </aside>

      <main className="main-panel">
        <header className="topbar">
          <div className="breadcrumb"><span>DraftSync</span><span className="slash">/</span><strong>{nav.find((item) => item.id === page)?.label}</strong></div>
          <div className="topbar-right">
            <span className="patch-chip"><span className="green-dot" /> Patch {cache.patch ?? "—"}</span>
            <button className="icon-button sync-button" aria-label="Sync Data Dragon" onClick={() => void runSync()} disabled={busy}>
              <RefreshCw size={15} className={busy ? "spin" : ""} />
            </button>
            <div className="avatar">DS</div>
          </div>
        </header>

        <section className="content">
          {(error || syncWarning || notice) && (
            <div className={`notice ${error ? "notice-error" : syncWarning ? "notice-warning" : "notice-success"}`}>
              <span>{error || syncWarning || notice}</span>
              <button className="icon-button" aria-label="Dismiss message" onClick={() => { setError(""); setSyncWarning(""); setNotice(""); }}><X size={15} /></button>
            </div>
          )}

          {page === "draft" && (
            <>
              <div className="page-heading">
                <div>
                  <div className="eyebrow"><span className="eyebrow-line" /> LIVE DRAFT WORKSPACE</div>
                  <h1>Draft room<span className="title-period">.</span></h1>
                  <p>Build a stronger draft with your pool and patch-aware matchup data.</p>
                </div>
                <div className="heading-status"><span className={`status-dot ${gameflowPhase && !draftError ? "" : "muted"}`} />{liveDraft ? "Client connected" : retainingDraft ? "Draft retained" : "Manual planning"}</div>
              </div>

              {draftError && <div className="inline-hint"><CircleHelp size={15} />{draftError}</div>}

              <div className="draft-toolbar">
                <div className="role-picker"><span>{draft?.assignedRole ? "YOUR ROLE · DETECTED" : "YOUR ROLE · MANUAL"}</span><label><Crosshair size={15} /><select aria-label="Your role" value={role} disabled={draft?.assignedRole != null} onChange={(event) => setManualRole(event.target.value as Role)}>{roles.map((item) => <option key={item} value={item}>{roleName[item]}</option>)}</select><ChevronDown size={14} /></label></div>
                <div className="draft-queue"><span className="queue-icon"><Gauge size={16} /></span><div><strong>Ranked Solo / Duo</strong><span>Queue 420 · Patch isolated</span></div></div>
                <button className="secondary-button" onClick={() => void refreshDraft()}><RefreshCw size={14} /> Refresh client</button>
              </div>

              <div className="draft-grid">
                <section className="panel draft-panel">
                  <div className="panel-heading">
                    <div><span className="section-kicker">01 / DRAFT STATE</span><h2>Team composition</h2></div>
                    <span className={`live-pill ${liveDraft ? "live" : ""}`}><span />{liveDraft ? "LIVE" : retainingDraft ? "RETAINED" : "MANUAL"}</span>
                  </div>
                  <div className="team-columns">
                    <TeamColumn
                      title="YOUR TEAM"
                      slots={allySlots}
                      champions={championById}
                      selected={champions}
                      onAdd={(value) => addManualPick("allies", value)}
                      onRemove={(id) => setManualAllies((current) => current.filter((value) => value !== id))}
                      tone="ally"
                    />
                    <TeamColumn
                      title="OPPONENTS"
                      slots={enemySlots}
                      champions={championById}
                      selected={champions}
                      onAdd={(value) => addManualPick("enemies", value)}
                      onRemove={(id) => setManualEnemies((current) => current.filter((value) => value !== id))}
                      tone="enemy"
                    />
                  </div>
                  <div className="draft-card-foot">
                    <div><span className="bans-glyph">×</span><span>Bans tracked</span><strong>{draft?.bans.length ?? 0}</strong></div>
                    <span className="foot-separator" />
                    <div><span className="phase-icon"><Activity size={13} /></span><span>{liveDraft ? "Draft phase" : "Game phase"}</span><strong>{liveDraft ? draft?.phase ?? "Champion Select" : gameflowPhase ?? "Planning"}</strong></div>
                  </div>
                </section>

                <section className="panel recommendation-panel">
                  <div className="panel-heading">
                    <div><span className="section-kicker">02 / YOUR NEXT PICK</span><h2>Recommended picks</h2></div>
                    <span className="recommendation-count">{recommendations.length} options</span>
                  </div>
                  {recommendations.length === 0 ? (
                    <div className="empty-state"><Crosshair size={22} /><span>Champion data is syncing…</span></div>
                  ) : (
                    <div className="recommendation-list">
                      {recommendations.map(({ champion, score, breakdown, entry }, index) => (
                        <div className="recommendation-row" key={champion.id}>
                          <span className="rank-number">{String(index + 1).padStart(2, "0")}</span>
                          <ChampionPortrait champion={champion} />
                          <div className="recommendation-name"><strong>{champion.name}</strong><span>{entry ? `${entry.tier} tier · In your pool` : champion.tags.slice(0, 2).join(" · ")}</span><span>Matchup {(breakdown.matchup * 100).toFixed(1)} · Synergy {(breakdown.synergy * 100).toFixed(1)} · Classes {(breakdown.composition * 100).toFixed(1)} · Pool {(breakdown.pool * 100).toFixed(1)}</span></div>
                          <div className="score-wrap"><strong>{Math.round(score * 100)}</strong><span>SCORE</span></div>
                        </div>
                      ))}
                    </div>
                  )}
                  <div className="panel-footer"><Shield size={13} /> Relative score, not win probability. Class coverage uses broad Data Dragon tags.</div>
                </section>
              </div>

              <div className="bottom-grid">
                <section className="panel insight-panel">
                  <div className="panel-heading"><div><span className="section-kicker">YOUR LOCAL DATA</span><h2>Draft intelligence</h2></div><BookOpen size={17} className="subtle-icon" /></div>
                  <div className="insight-stats">
                    <div><strong>{cache.matchCount.toLocaleString()}</strong><span>Matches cached</span></div>
                    <div><strong>{analytics.matchesAnalyzed.toLocaleString()}</strong><span>On this patch</span></div>
                    <div><strong>{cache.championCount || champions.length}</strong><span>Champions synced</span></div>
                  </div>
                </section>
                <section className="panel insight-panel">
                  <div className="panel-heading"><div><span className="section-kicker">THREATS TO YOUR {roleName[role].toUpperCase()} POOL</span><h2>Suggested bans</h2></div><Shield size={17} className="subtle-icon" /></div>
                  {banRecommendations.length ? (
                    <div className="ban-list">
                      {banRecommendations.map((item) => {
                        const champion = championById.get(item.championId);
                        return <div className="ban-row" key={item.championId}><ChampionPortrait champion={champion} size="small" /><span>{champion?.name}</span><span>{item.games} games · {item.poolMatchups} pool matchups</span><strong>+{(item.score * 100).toFixed(1)}</strong></div>;
                      })}
                    </div>
                  ) : <p className="ban-empty">{pool.some((entry) => entry.role === role) ? "No unfavorable pool matchups in your current-patch cache. Import more matches to improve coverage." : `Add champions to your ${roleName[role]} pool to see evidence-based ban suggestions.`}</p>}
                  <div className="ban-explanation">Ranks cached lane-matchup disadvantages for your pool. Scores are confidence-weighted, not win rates.</div>
                </section>
              </div>
              <section className="panel composition-panel">
                <div className="panel-heading"><div><span className="section-kicker">DRAFT COMPARISON</span><h2>Team class coverage</h2></div></div>
                <div className="composition-columns">
                  {[{ label: "YOUR TEAM", ids: allySlots.flatMap((slot) => slot.championId === null ? [] : [slot.championId]) }, { label: "OPPONENTS", ids: enemyIds }].map(({ label, ids }) => {
                    const counts = new Map<string, number>();
                    ids.forEach((id) => championById.get(String(id))?.tags.forEach((tag) => counts.set(tag, (counts.get(tag) ?? 0) + 1)));
                    return <div key={label}><span className="section-kicker">{label} · {ids.length} VISIBLE</span><div className="class-tags">{counts.size ? [...counts].sort((a, b) => b[1] - a[1] || a[0].localeCompare(b[0])).map(([tag, count]) => <span key={tag}>{tag} {count}</span>) : <span>No visible champions</span>}</div></div>;
                  })}
                </div>
                <p className="ban-explanation">Broad official champion class tags, not measured damage or crowd control. Use them as a starting point for balancing your draft.</p>
              </section>
            </>
          )}

          {page === "pool" && (
            <>
              <div className="page-heading">
                <div><div className="eyebrow"><span className="eyebrow-line" /> PERSONAL CHAMPION POOL</div><h1>Champion pool<span className="title-period">.</span></h1><p>Shape draft recommendations around the champions you play best.</p></div>
                <span className="pool-total">{pool.length} PICKS SAVED</span>
              </div>
              <section className="panel pool-add-panel">
                <div className="panel-heading"><div><span className="section-kicker">BUILD YOUR ROSTER</span><h2>Add a champion</h2></div><Layers3 size={18} className="subtle-icon" /></div>
                <label className="pool-search"><Search size={14} /><input value={search} onChange={(event) => setSearch(event.target.value)} placeholder="Filter champion list" /></label>
                <div className="pool-add-form">
                  <label className="field-control"><span>CHAMPION</span><select value={poolSelection} onChange={(event) => setPoolSelection(event.target.value)}><option value="">Choose champion</option>{filteredChampions.map((champion) => <option value={champion.id} key={champion.id}>{champion.name}</option>)}</select></label>
                  <label className="field-control"><span>ROLE</span><select value={poolRole} onChange={(event) => setPoolRole(event.target.value as Role)}>{roles.map((item) => <option key={item} value={item}>{roleName[item]}</option>)}</select></label>
                  <button className="primary-button" disabled={!poolSelection} onClick={addPoolEntry}>Add to pool <span>+</span></button>
                </div>
              </section>
              {roles.map((item) => {
                const entries = pool.filter((entry) => entry.role === item);
                return (
                  <section className="panel pool-role-panel" key={item}>
                    <div className="pool-role-heading"><div className="role-symbol">{item.slice(0, 1)}</div><div><h2>{roleName[item]}</h2><span>{entries.length} champions</span></div></div>
                    {entries.length === 0 ? <div className="pool-empty">Add your comfort picks for {roleName[item]}.</div> : (
                      <div className="pool-champions">
                        {entries.map((entry) => {
                          const champion = championById.get(entry.championId);
                          return (
                            <div className="pool-champion" key={`${entry.championId}-${entry.role}`}>
                              <ChampionPortrait champion={champion} />
                              <span>{champion?.name ?? entry.championId}</span>
                              <select aria-label={`${champion?.name ?? "Champion"} tier`} value={entry.tier} onChange={(event) => changeTier(entry.championId, entry.role, event.target.value as Tier)}>{tiers.map((tier) => <option value={tier} key={tier}>{tier} tier</option>)}</select>
                              <button className="icon-button remove-button" aria-label={`Remove ${champion?.name ?? "champion"}`} onClick={() => setPool((current) => current.filter((value) => value !== entry))}><X size={15} /></button>
                            </div>
                          );
                        })}
                      </div>
                    )}
                  </section>
                );
              })}
            </>
          )}

          {page === "analytics" && (
            <>
              <div className="page-heading">
                <div><div className="eyebrow"><span className="eyebrow-line" /> PATCH-ISOLATED MATCH DATA</div><h1>Analytics<span className="title-period">.</span></h1><p>Locally aggregated matchups and synergies, smoothed to reduce small-sample noise.</p></div>
                <button className="secondary-button" onClick={() => void refreshData()}><RefreshCw size={14} /> Refresh data</button>
              </div>
              <div className="analytics-summary">
                <MetricCard label="CURRENT PATCH" value={analytics.patch ?? cache.patch ?? "—"} detail="Major.minor isolation" />
                <MetricCard label="MATCHES ANALYZED" value={analytics.matchesAnalyzed.toLocaleString()} detail="Ranked solo / duo only" />
                <MetricCard label="MATCHUP PAIRS" value={analytics.matchups.length.toLocaleString()} detail="Role-matched opponents" />
                <MetricCard label="SYNERGY PAIRS" value={analytics.synergies.length.toLocaleString()} detail="Allied champions" />
              </div>
              <div className="analytics-grid">
                <PairTable title="Matchup edges" kicker="LANE MATCHUPS" rows={analytics.matchups} champions={championById} />
                <PairTable title="Team synergies" kicker="ALLIED PAIRS" rows={analytics.synergies} champions={championById} />
              </div>
              {analytics.matchesAnalyzed === 0 && <div className="inline-hint analytics-hint"><CircleHelp size={15} />No current-patch matches are cached yet. Add your PUUID in Data &amp; settings to begin.</div>}
            </>
          )}

          {page === "settings" && (
            <>
              <div className="page-heading"><div><div className="eyebrow"><span className="eyebrow-line" /> LOCAL-FIRST CONFIGURATION</div><h1>Data &amp; settings<span className="title-period">.</span></h1><p>Manage your Riot match history and official patch assets on this device.</p></div></div>
              <div className="settings-grid">
                <section className="panel settings-panel">
                  <div className="panel-heading"><div><span className="section-kicker">RIOT MATCH-V5</span><h2>Import ranked matches</h2></div><Database size={18} className="subtle-icon" /></div>
                  <p className="settings-copy">Use your PUUID to collect ranked solo/duo match data from the official Riot API. Your personal key is read by the native app and is never exposed to the UI.</p>
                  <label className="field-control"><span>PLAYER PUUID</span><input value={settings.puuid} onChange={(event) => setSettings({ ...settings, puuid: event.target.value })} placeholder="Paste your PUUID" autoComplete="off" /></label>
                  <div className="settings-fields">
                    <label className="field-control"><span>MATCH-V5 REGION</span><select value={settings.region} onChange={(event) => setSettings({ ...settings, region: event.target.value })}><option value="americas">Americas</option><option value="europe">Europe</option><option value="asia">Asia</option><option value="sea">Southeast Asia</option></select></label>
                    <label className="field-control"><span>MAX MATCH IDS</span><select value={settings.matchCount} onChange={(event) => setSettings({ ...settings, matchCount: Number(event.target.value) })}><option value={20}>20</option><option value={50}>50</option><option value={100}>100</option></select></label>
                  </div>
                  <div className="compliance-note"><Shield size={15} /><span>Queue 420 only. Match IDs are deduplicated locally; data stays on this device.</span></div>
                  <button className="primary-button full-button" onClick={() => void runIngest()} disabled={busy || !settings.puuid.trim()}>{busy ? <><LoaderCircle size={15} className="spin" /> Collecting…</> : <><ArrowDownToLine size={15} /> Collect match history</>}</button>
                </section>
                <div className="settings-side">
                  <section className="panel data-status-panel">
                    <div className="panel-heading"><div><span className="section-kicker">LOCAL CACHE</span><h2>This device</h2></div><span className="cache-icon"><Database size={15} /></span></div>
                    <div className="status-row"><span>Current patch</span><strong>{cache.patch ?? "Not synced"}</strong></div>
                    <div className="status-row"><span>Previous patch</span><strong>{cache.previousPatch ?? "Not available"}</strong></div>
                    <div className="status-row"><span>Cached matches</span><strong>{cache.matchCount.toLocaleString()}</strong></div>
                    <div className="status-row"><span>Champion assets</span><strong>{cache.championCount.toLocaleString()}</strong></div>
                    <button className="secondary-button full-button" onClick={() => void runSync()} disabled={busy}><RefreshCw size={14} /> Sync Data Dragon</button>
                  </section>
                  <section className="panel privacy-panel"><Shield size={17} /><div><strong>Read-only by design</strong><p>DraftSync only reads your League Client session. It cannot pick, ban, or accept a queue for you.</p></div></section>
                </div>
              </div>
            </>
          )}
        </section>
      </main>
    </div>
  );
}

function TeamColumn({
  title,
  slots,
  champions,
  selected,
  onAdd,
  onRemove,
  tone,
}: {
  title: string;
  slots: DraftSlot[];
  champions: Map<string, Champion>;
  selected: Champion[];
  onAdd: (value: string) => void;
  onRemove: (id: number) => void;
  tone: "ally" | "enemy";
}) {
  const occupied = new Set(slots.flatMap((slot) => slot.championId === null ? [] : [slot.championId]));
  const options = selected.filter((champion) => !occupied.has(Number(champion.id)));
  return (
    <div className="team-column">
      <div className={`team-title ${tone}`}><span />{title}<span className="team-count">{occupied.size}/5</span></div>
      <div className="team-slots">
        {slots.map((slot) => {
          if (slot.championId === null) {
            return <div className="team-slot empty" key={slot.key}><span className="empty-mark">+</span><span>{slot.isLocalPlayer ? "Your pick" : "Open pick"}</span></div>;
          }
          const id = slot.championId;
          const champion = champions.get(String(id));
          const status = slot.status === "hover" ? "Hover" : slot.status === "locked" ? "Locked" : slot.status === "manual" ? "Manual" : "Selected";
          return <div className="team-slot filled" key={slot.key}><ChampionPortrait champion={champion} size="small" /><span title={champion?.name ?? `Champion ${id}`}>{champion?.name ?? `Champion ${id}`}{slot.isLocalPlayer ? " (you)" : ""}</span><span className={`pick-status ${slot.status}`}>{status}</span>{slot.status === "manual" && <button className="slot-remove" aria-label={`Remove ${champion?.name ?? "manual pick"}`} onClick={() => onRemove(id)}><X size={12} /></button>}</div>;
        })}
      </div>
      <select className="add-pick-select" value="" onChange={(event) => onAdd(event.target.value)} disabled={slots.every((slot) => slot.championId !== null)}>
        <option value="">+ Add a manual pick</option>
        {options.map((champion) => <option key={champion.id} value={champion.id}>{champion.name}</option>)}
      </select>
    </div>
  );
}

function MetricCard({ label, value, detail }: { label: string; value: string; detail: string }) {
  return <div className="panel metric-card"><span>{label}</span><strong>{value}</strong><small>{detail}</small></div>;
}

function PairTable({
  title,
  kicker,
  rows,
  champions,
}: {
  title: string;
  kicker: string;
  rows: AnalyticsSnapshot["matchups"];
  champions: Map<string, Champion>;
}) {
  const uniqueRows =
    kicker === "LANE MATCHUPS"
      ? rows.filter((row) => Number(row.championId) < Number(row.otherChampionId))
      : rows;
  const sorted = [...uniqueRows]
    .sort((a, b) => Math.abs(b.delta) - Math.abs(a.delta))
    .slice(0, 8);
  return (
    <section className="panel pair-table-panel">
      <div className="panel-heading"><div><span className="section-kicker">{kicker}</span><h2>{title}</h2></div><span className="table-count">{uniqueRows.length} pairs</span></div>
      {sorted.length === 0 ? <div className="table-empty"><Activity size={20} /><span>Match data will appear here after importing history.</span></div> : (
        <div className="pair-rows">
          {sorted.map((row) => {
            const champion = champions.get(row.championId);
            const other = champions.get(row.otherChampionId);
            return (
              <div className="pair-row" key={`${row.championId}-${row.otherChampionId}`}>
                <ChampionPortrait champion={champion} size="small" />
                <span className="pair-name">{champion?.name ?? row.championId}</span>
                <span className="pair-separator">{kicker === "LANE MATCHUPS" ? "vs" : "+"}</span>
                <ChampionPortrait champion={other} size="small" />
                <span className="pair-name">{other?.name ?? row.otherChampionId}</span>
                <span className={`delta ${row.delta >= 0 ? "positive" : "negative"}`}>{row.delta >= 0 ? "+" : ""}{(row.delta * 100).toFixed(1)}%</span>
                <span className="pair-games">{row.games}g</span>
              </div>
            );
          })}
        </div>
      )}
      <div className="panel-footer"><Shield size={13} /> Bayesian-smoothed delta vs. expected baseline</div>
    </section>
  );
}

export default App;
