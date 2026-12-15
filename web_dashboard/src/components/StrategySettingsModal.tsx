"use client";

import React, { useEffect, useMemo, useState } from "react";
import { CheckCircle, Plus, Save, Sliders, X, Zap } from "lucide-react";
import {
  PairTradingPairConfig,
  RuntimeSettings,
  StrategyClueItem,
  UpdateSettingsPayload,
} from "@/types/telemetry";
import { getApiBaseUrl } from "@/hooks/useTrillionaireStream";

type StrategyTabId =
  | "PAIR_TRADING"
  | "TREND_MOMENTUM"
  | "MEAN_REVERSION"
  | "HIGH_RVOL_BREAKOUT"
  | "MORNING_GAP_FILL"
  | "NIFTY50_SCALP"
  | "DEEP_STOCK_FORECAST";

interface StrategySettingsModalProps {
  isOpen: boolean;
  onClose: () => void;
  onSettingsSaved?: () => void;
}

const DEFAULT_PAIRS: PairTradingPairConfig[] = [
  { id: "HDFCBANK_ICICIBANK", sector: "Banking & Finance", sym_a: "HDFCBANK", sym_b: "ICICIBANK", enabled: true },
  { id: "AXISBANK_SBIN", sector: "Banking & Finance", sym_a: "AXISBANK", sym_b: "SBIN", enabled: true },
  { id: "KOTAKBANK_AUBANK", sector: "Banking & Finance", sym_a: "KOTAKBANK", sym_b: "AUBANK", enabled: true },
  { id: "BAJFINANCE_BAJAJFINSV", sector: "Banking & Finance", sym_a: "BAJFINANCE", sym_b: "BAJAJFINSV", enabled: true },
  { id: "TCS_INFY", sector: "IT Services", sym_a: "TCS", sym_b: "INFY", enabled: true },
  { id: "HCLTECH_WIPRO", sector: "IT Services", sym_a: "HCLTECH", sym_b: "WIPRO", enabled: true },
  { id: "COFORGE_MPHASIS", sector: "IT Services", sym_a: "COFORGE", sym_b: "MPHASIS", enabled: true },
  { id: "LTM_LTTS", sector: "IT Services", sym_a: "LTM", sym_b: "LTTS", enabled: true },
  { id: "SUNPHARMA_CIPLA", sector: "Pharma & Healthcare", sym_a: "SUNPHARMA", sym_b: "CIPLA", enabled: true },
  { id: "DRREDDY_LUPIN", sector: "Pharma & Healthcare", sym_a: "DRREDDY", sym_b: "LUPIN", enabled: true },
  { id: "AUROPHARMA_ZYDUSLIFE", sector: "Pharma & Healthcare", sym_a: "AUROPHARMA", sym_b: "ZYDUSLIFE", enabled: true },
  { id: "TORNTPHARM_ALKEM", sector: "Pharma & Healthcare", sym_a: "TORNTPHARM", sym_b: "ALKEM", enabled: true },
  { id: "MM_MARUTI", sector: "Auto, Metals & Energy", sym_a: "M&M", sym_b: "MARUTI", enabled: true },
  { id: "HEROMOTOCO_TVSMOTOR", sector: "Auto, Metals & Energy", sym_a: "HEROMOTOCO", sym_b: "TVSMOTOR", enabled: true },
  { id: "JSWSTEEL_JINDALSTEL", sector: "Auto, Metals & Energy", sym_a: "JSWSTEEL", sym_b: "JINDALSTEL", enabled: true },
  { id: "RELIANCE_ONGC", sector: "Auto, Metals & Energy", sym_a: "RELIANCE", sym_b: "ONGC", enabled: true },
];

const DEFAULT_CLUES: Record<string, StrategyClueItem[]> = {
  PAIR_TRADING: [
    { id: "gap_stretch_size", label: "Gap Stretch Size (>= Trigger)", enabled: true, points: 10 },
    { id: "twin_bond_strength", label: "6-Month Twin Bond Strength", enabled: true, points: 10 },
    { id: "snap_back_turn", label: "5m Snap-Back Turn", enabled: true, points: 10 },
    { id: "laggard_mtf_macd", label: "Laggard 30m+1h MACD Alignment", enabled: true, points: 10 },
    { id: "leader_exhaustion", label: "Leader Exhaustion Check", enabled: true, points: 10 },
    { id: "calm_parent_sector", label: "Calm Parent Sector", enabled: true, points: 10 },
    { id: "balanced_twin_volume", label: "Balanced Volume on Both Twins", enabled: true, points: 10 },
    { id: "laggard_cpr_ema20", label: "Laggard CPR & EMA 20 Support", enabled: true, points: 10 },
    { id: "active_window", label: "Active Window 09:30-14:30 IST", enabled: true, points: 10 },
    { id: "both_twins_adr", label: "Both Twins Daily Range >= Rs.10", enabled: true, points: 10 },
  ],
  TREND_MOMENTUM: [
    { id: "morning_range_breakout", label: "Morning Range Breakout", enabled: true, points: 10 },
    { id: "mtf_macd_align", label: "30m+1h MACD Alignment", enabled: true, points: 10 },
    { id: "parent_sector_strength", label: "Parent Sector Strength", enabled: true, points: 10 },
    { id: "steep_ema20_slope", label: "Steep EMA 20 Slope", enabled: true, points: 10 },
    { id: "ema200_align", label: "Above/Below EMA 200", enabled: true, points: 10 },
    { id: "vwap_confirmation", label: "VWAP Side Confirmation", enabled: true, points: 10 },
    { id: "volume_expansion", label: "Volume Expansion (>= 1.3x)", enabled: true, points: 10 },
    { id: "thin_daily_cpr", label: "Thin Daily CPR (< 0.25%)", enabled: true, points: 10 },
    { id: "ema20_past_cpr", label: "Clean EMA 20 Break Past CPR", enabled: true, points: 10 },
    { id: "nifty50_align", label: "Broad Nifty 50 Alignment", enabled: true, points: 10 },
  ],
  MEAN_REVERSION: [
    { id: "vwap_stretch", label: "VWAP Stretch Distance (>= 1.5x)", enabled: true, points: 10 },
    { id: "exhaustion_rejection", label: "Exhaustion Candle Rejection", enabled: true, points: 10 },
    { id: "calm_parent_sector", label: "Calm Parent Sector", enabled: true, points: 10 },
    { id: "rsi_extreme", label: "RSI Extreme (< 30 / > 70)", enabled: true, points: 10 },
    { id: "fading_volume_climax", label: "Fading Volume Climax", enabled: true, points: 10 },
    { id: "cpr_pivot_support", label: "CPR Pivot Support/Ceiling", enabled: true, points: 10 },
    { id: "mtf_macd_turn", label: "30m+1h MACD Turning Back", enabled: true, points: 10 },
    { id: "broad_market_calm", label: "Broad Market Calmness", enabled: true, points: 10 },
    { id: "reversal_bar_close", label: "Clean Reversal Bar Close", enabled: true, points: 10 },
    { id: "remaining_breathing_room", label: "Remaining Daily Breathing Room (>= 40%)", enabled: true, points: 10 },
  ],
  HIGH_RVOL_BREAKOUT: [
    { id: "rvol_surge", label: "Relative Volume Surge (>= 2.0x)", enabled: true, points: 10 },
    { id: "morning_range_break", label: "Morning Range Break", enabled: true, points: 10 },
    { id: "sector_outperformance", label: "Sector Outperformance (>= 0.4%)", enabled: true, points: 10 },
    { id: "tight_morning_consolidation", label: "Tight Morning Consolidation", enabled: true, points: 10 },
    { id: "vwap_hold", label: "VWAP Hold", enabled: true, points: 10 },
    { id: "clean_break_cpr", label: "Clean Break Past CPR", enabled: true, points: 10 },
    { id: "mtf_macd_surge", label: "30m+1h MACD Surge", enabled: true, points: 10 },
    { id: "nifty50_support", label: "Broad Nifty 50 Support", enabled: true, points: 10 },
    { id: "full_bar_breakout", label: "Clean Full-Bar Breakout Close", enabled: true, points: 10 },
    { id: "remaining_breathing_room", label: "Remaining Daily Breathing Room (>= 35%)", enabled: true, points: 10 },
  ],
  MORNING_GAP_FILL: [
    { id: "clean_gap_size", label: "Clean Gap Size (1.0%-2.5%)", enabled: true, points: 10 },
    { id: "first_15m_stall", label: "First 15-Min Stall", enabled: true, points: 10 },
    { id: "vwap_reclaim_break", label: "VWAP Reclaim/Breakdown", enabled: true, points: 10 },
    { id: "no_news_shock", label: "No Major Earnings/News Shock", enabled: true, points: 10 },
    { id: "mtf_macd_turn_close", label: "30m+1h MACD Turning Toward Close", enabled: true, points: 10 },
    { id: "calm_parent_sector", label: "Calm Parent Sector", enabled: true, points: 10 },
    { id: "exhaustion_rejection", label: "Exhaustion Candle Rejection", enabled: true, points: 10 },
    { id: "clear_cpr_path", label: "Clear CPR Pivot Path", enabled: true, points: 10 },
    { id: "fading_opening_volume", label: "Fading Opening Volume", enabled: true, points: 10 },
    { id: "broad_market_calm", label: "Broad Market Calmness", enabled: true, points: 10 },
  ],
  DEEP_STOCK_FORECAST: [
    { id: "seasonal_peer_rank", label: "5-Year Seasonal & Peer-Rank Strength", enabled: true, points: 10 },
    { id: "global_macro_align", label: "US & Global Macro Cue Alignment", enabled: true, points: 10 },
    { id: "filing_ownership_match", label: "Official Filing / Shareholding / News Match", enabled: true, points: 10 },
    { id: "forecast_breathing_room", label: "Forecast Range Breathing Room (>= Rs.10)", enabled: true, points: 10 },
    { id: "near_forecast_oi_wall", label: "Entry Near Predicted Low/High & Option OI Wall", enabled: true, points: 10 },
    { id: "mtf_macd_turn", label: "30m + 1h MACD Momentum Turn", enabled: true, points: 10 },
    { id: "vwap_cpr_agreement", label: "VWAP & CPR Pivot Agreement", enabled: true, points: 10 },
    { id: "calm_sector_vix", label: "Calm Parent Sector, Nifty 50 & India VIX", enabled: true, points: 10 },
    { id: "volume_delivery_fiidii", label: "Healthy Volume, Delivery % & FII/DII Flow", enabled: true, points: 10 },
    { id: "forecast_hit_streak", label: "Saved AI Forecast Hit-Rate Streak (>= 60%)", enabled: true, points: 10 },
  ],
};

const STRATEGY_META: Record<
  StrategyTabId,
  { tabLabel: string; title: string; description: string }
> = {
  PAIR_TRADING: {
    tabLabel: "Pair Trading",
    title: "Pair Trading (Market-Neutral Twin Spreads)",
    description:
      "Buys the lagging twin and shorts the leading twin simultaneously when their same-sector spread stretches and curls back.",
  },
  TREND_MOMENTUM: {
    tabLabel: "Trend Momentum",
    title: "Trend Momentum",
    description:
      "Joins strong 5-minute opening range breakouts aligned with parent sector momentum and multi-timeframe MACD.",
  },
  MEAN_REVERSION: {
    tabLabel: "Mean Reversion",
    title: "Mean Reversion",
    description:
      "Fades overextended intraday stretches back toward VWAP on calm, low-ADX stocks with remaining daily room.",
  },
  HIGH_RVOL_BREAKOUT: {
    tabLabel: "High-Volume Breakout",
    title: "High-Volume Breakout",
    description:
      "Captures institutional volume surges (RVOL >= 2.0x) breaking tight morning consolidations and key CPR levels.",
  },
  MORNING_GAP_FILL: {
    tabLabel: "Morning Gap-Fill",
    title: "Morning Gap-Fill",
    description:
      "Trades morning opening gaps (09:30-11:00 IST) reverting back toward the prior day's closing price.",
  },
  NIFTY50_SCALP: {
    tabLabel: "Quick Scalp",
    title: "Quick Scalp (1m)",
    description:
      "Fast 1-minute pullback scalps on liquid NIFTY 50 leaders using the 5-factor 30m/1h MACD + EMA/CPR conviction engine.",
  },
  DEEP_STOCK_FORECAST: {
    tabLabel: "Deep Stock Forecast",
    title: "Deep Stock Forecast (5-Year AI Lab)",
    description:
      "Opt-in single-stock strategy combining 5-year DNA, official NSE filings/OI walls, global macro cues, and 10-day rolling forecasts.",
  },
};

const TABS_ORDER: StrategyTabId[] = [
  "PAIR_TRADING",
  "TREND_MOMENTUM",
  "MEAN_REVERSION",
  "HIGH_RVOL_BREAKOUT",
  "MORNING_GAP_FILL",
  "NIFTY50_SCALP",
  "DEEP_STOCK_FORECAST",
];

export const StrategySettingsModal: React.FC<StrategySettingsModalProps> = ({
  isOpen,
  onClose,
  onSettingsSaved,
}) => {
  const [activeTab, setActiveTab] = useState<StrategyTabId>("PAIR_TRADING");
  const [loading, setLoading] = useState(false);
  const [saving, setSaving] = useState(false);
  const [toast, setToast] = useState<{ type: "success" | "error"; text: string } | null>(null);

  // Strategy switches
  const [enablePairTrading, setEnablePairTrading] = useState(true);
  const [enableTrend, setEnableTrend] = useState(true);
  const [enableMeanRev, setEnableMeanRev] = useState(true);
  const [enableRvol, setEnableRvol] = useState(true);
  const [enableGapFill, setEnableGapFill] = useState(true);
  const [enableScalp, setEnableScalp] = useState(true);
  const [enableDeepForecast, setEnableDeepForecast] = useState(false);

  // Pair Trading params
  const [pairMaxOpen, setPairMaxOpen] = useState("2");
  const [pairGapTrigger, setPairGapTrigger] = useState("1.2");
  const [pairTargetPct, setPairTargetPct] = useState("1.5");
  const [pairStopPct, setPairStopPct] = useState("1.0");
  const [pairs, setPairs] = useState<PairTradingPairConfig[]>(DEFAULT_PAIRS);
  const [newPairSector, setNewPairSector] = useState("Banking & Finance");
  const [newPairSymA, setNewPairSymA] = useState("");
  const [newPairSymB, setNewPairSymB] = useState("");

  // Strategy-specific params
  const [trendMinAdx, setTrendMinAdx] = useState("20");
  const [meanRevVwapStd, setMeanRevVwapStd] = useState("1.5");
  const [rvolMinMult, setRvolMinMult] = useState("2.0");
  const [gapMinPct, setGapMinPct] = useState("1.0");
  const [gapMaxPct, setGapMaxPct] = useState("2.5");
  const [maxScalpPositions, setMaxScalpPositions] = useState("2");
  const [entryStartTimeIst, setEntryStartTimeIst] = useState("09:25");

  // Customizable 10-clue configs
  const [clueConfigs, setClueConfigs] = useState<Record<string, StrategyClueItem[]>>(DEFAULT_CLUES);

  const apiUrl = getApiBaseUrl();
  const adminKey = process.env.NEXT_PUBLIC_ADMIN_KEY || "trillionaire-local-admin-123";

  useEffect(() => {
    if (!isOpen) return;
    let cancelled = false;
    const load = async () => {
      setLoading(true);
      try {
        const res = await fetch(`${apiUrl}/api/v1/settings`, {
          headers: { "X-API-Key": adminKey },
        });
        if (!res.ok) throw new Error("Failed to load strategy settings");
        const data: RuntimeSettings = await res.json();
        if (cancelled) return;
        setEnablePairTrading(data.enable_pair_trading_strategy ?? true);
        setEnableTrend(data.enable_trend_strategy ?? true);
        setEnableMeanRev(data.enable_mean_reversion_strategy ?? true);
        setEnableRvol(data.enable_rvol_breakout_strategy ?? true);
        setEnableGapFill(data.enable_gap_fill_strategy ?? true);
        setEnableScalp(data.enable_nifty50_scalp ?? true);
        setEnableDeepForecast(data.enable_deep_stock_forecast ?? false);

        setPairMaxOpen(String(data.pair_max_open_pairs ?? 2));
        setPairGapTrigger(String(data.pair_gap_trigger_std ?? 1.2));
        setPairTargetPct(String(data.pair_profit_target_pct ?? 1.5));
        setPairStopPct(String(data.pair_stop_loss_pct ?? 1.0));
        if (Array.isArray(data.pair_trading_pairs) && data.pair_trading_pairs.length > 0) {
          setPairs(data.pair_trading_pairs);
        }

        setTrendMinAdx(String(data.trend_min_adx ?? 20));
        setMeanRevVwapStd(String(data.mean_reversion_vwap_std ?? 1.5));
        setRvolMinMult(String(data.rvol_min_multiplier ?? 2.0));
        setGapMinPct(String(data.gap_fill_min_pct ?? 1.0));
        setGapMaxPct(String(data.gap_fill_max_pct ?? 2.5));
        setMaxScalpPositions(String(data.max_scalp_positions ?? 2));
        setEntryStartTimeIst(data.entry_start_time_ist || "09:25");

        if (data.strategy_clue_configs && Object.keys(data.strategy_clue_configs).length > 0) {
          setClueConfigs({ ...DEFAULT_CLUES, ...data.strategy_clue_configs });
        }
      } catch (err) {
        if (!cancelled) {
          setToast({ type: "error", text: err instanceof Error ? err.message : "Failed to load settings" });
        }
      } finally {
        if (!cancelled) setLoading(false);
      }
    };
    load();
    return () => {
      cancelled = true;
    };
  }, [isOpen, apiUrl, adminKey]);

  const pairsBySector = useMemo(() => {
    const map = new Map<string, PairTradingPairConfig[]>();
    for (const p of pairs) {
      const sec = p.sector || "Other";
      if (!map.has(sec)) map.set(sec, []);
      map.get(sec)!.push(p);
    }
    return Array.from(map.entries());
  }, [pairs]);

  if (!isOpen) return null;

  const isStrategyEnabled = (id: StrategyTabId): boolean => {
    switch (id) {
      case "PAIR_TRADING":
        return enablePairTrading;
      case "TREND_MOMENTUM":
        return enableTrend;
      case "MEAN_REVERSION":
        return enableMeanRev;
      case "HIGH_RVOL_BREAKOUT":
        return enableRvol;
      case "MORNING_GAP_FILL":
        return enableGapFill;
      case "NIFTY50_SCALP":
        return enableScalp;
      case "DEEP_STOCK_FORECAST":
        return enableDeepForecast;
    }
  };

  const toggleStrategy = (id: StrategyTabId) => {
    switch (id) {
      case "PAIR_TRADING":
        setEnablePairTrading((v) => !v);
        break;
      case "TREND_MOMENTUM":
        setEnableTrend((v) => !v);
        break;
      case "MEAN_REVERSION":
        setEnableMeanRev((v) => !v);
        break;
      case "HIGH_RVOL_BREAKOUT":
        setEnableRvol((v) => !v);
        break;
      case "MORNING_GAP_FILL":
        setEnableGapFill((v) => !v);
        break;
      case "NIFTY50_SCALP":
        setEnableScalp((v) => !v);
        break;
      case "DEEP_STOCK_FORECAST":
        setEnableDeepForecast((v) => !v);
        break;
    }
  };

  const updateClue = (strategyId: string, clueId: string, patch: Partial<StrategyClueItem>) => {
    setClueConfigs((prev) => {
      const list = prev[strategyId] || DEFAULT_CLUES[strategyId] || [];
      return {
        ...prev,
        [strategyId]: list.map((c) => (c.id === clueId ? { ...c, ...patch } : c)),
      };
    });
  };

  const handleAddPair = () => {
    const a = newPairSymA.trim().toUpperCase();
    const b = newPairSymB.trim().toUpperCase();
    if (!a || !b || a === b) return;
    const id = `${a.replace(/[^A-Z0-9]/g, "")}_${b.replace(/[^A-Z0-9]/g, "")}`;
    if (pairs.some((p) => p.id === id)) return;
    setPairs((prev) => [
      ...prev,
      { id, sector: newPairSector.trim() || "Custom", sym_a: a, sym_b: b, enabled: true },
    ]);
    setNewPairSymA("");
    setNewPairSymB("");
  };

  const handleSave = async () => {
    setSaving(true);
    setToast(null);
    try {
      const payload: UpdateSettingsPayload = {
        enable_pair_trading_strategy: enablePairTrading,
        enable_trend_strategy: enableTrend,
        enable_mean_reversion_strategy: enableMeanRev,
        enable_rvol_breakout_strategy: enableRvol,
        enable_gap_fill_strategy: enableGapFill,
        enable_nifty50_scalp: enableScalp,
        enable_deep_stock_forecast: enableDeepForecast,
        pair_max_open_pairs: Math.max(1, parseInt(pairMaxOpen, 10) || 2),
        pair_gap_trigger_std: Math.max(0.1, parseFloat(pairGapTrigger) || 1.2),
        pair_profit_target_pct: Math.max(0.1, parseFloat(pairTargetPct) || 1.5),
        pair_stop_loss_pct: Math.max(0.1, parseFloat(pairStopPct) || 1.0),
        pair_trading_pairs: pairs,
        trend_min_adx: Math.max(0, parseFloat(trendMinAdx) || 20),
        mean_reversion_vwap_std: Math.max(0.1, parseFloat(meanRevVwapStd) || 1.5),
        rvol_min_multiplier: Math.max(0.5, parseFloat(rvolMinMult) || 2.0),
        gap_fill_min_pct: Math.max(0.1, parseFloat(gapMinPct) || 1.0),
        gap_fill_max_pct: Math.max(0.2, parseFloat(gapMaxPct) || 2.5),
        max_scalp_positions: Math.max(0, parseInt(maxScalpPositions, 10) || 2),
        entry_start_time_ist: entryStartTimeIst,
        strategy_clue_configs: clueConfigs,
      };
      const res = await fetch(`${apiUrl}/api/v1/settings`, {
        method: "POST",
        headers: {
          "Content-Type": "application/json",
          "X-API-Key": adminKey,
        },
        body: JSON.stringify(payload),
      });
      if (!res.ok) {
        const errBody = await res.json().catch(() => ({}));
        throw new Error(errBody.detail || "Failed to save strategy settings");
      }
      setToast({ type: "success", text: "Strategy settings & 10-clue weights saved live!" });
      onSettingsSaved?.();
    } catch (err) {
      setToast({ type: "error", text: err instanceof Error ? err.message : "Save failed" });
    } finally {
      setSaving(false);
    }
  };

  const renderClueBuilder = (strategyId: string) => {
    const list = clueConfigs[strategyId] || DEFAULT_CLUES[strategyId] || [];
    const totalPts = list.reduce((acc, c) => acc + (c.enabled ? Number(c.points || 0) : 0), 0);
    return (
      <div className="mt-5 rounded-xl border border-slate-800 bg-slate-900/60 p-4">
        <div className="flex items-center justify-between gap-3 mb-3">
          <div>
            <h4 className="text-xs font-bold uppercase tracking-wider text-slate-200">
              10-Clue Confidence Builder
            </h4>
            <p className="text-[11px] text-slate-400">
              Requires Live Score &gt;= 60 to enter, exits at &lt; 40 (CONFIDENCE_STOP), and rides to Target at &gt;= 80.
            </p>
          </div>
          <span
            className={`px-3 py-1 rounded-full text-xs font-mono font-bold border ${
              totalPts === 100
                ? "bg-emerald-500/15 text-emerald-300 border-emerald-500/40"
                : "bg-amber-500/15 text-amber-300 border-amber-500/40"
            }`}
          >
            Total: {totalPts} / 100 pts
          </span>
        </div>
        <div className="grid grid-cols-1 md:grid-cols-2 gap-2.5">
          {list.map((clue, idx) => (
            <div
              key={clue.id}
              className={`flex items-center justify-between gap-3 rounded-lg border px-3 py-2 ${
                clue.enabled
                  ? "border-slate-700/80 bg-slate-950/60"
                  : "border-slate-800/60 bg-slate-950/30 opacity-60"
              }`}
            >
              <div className="flex items-center gap-2.5 min-w-0">
                <input
                  type="checkbox"
                  checked={clue.enabled}
                  onChange={(e) => updateClue(strategyId, clue.id, { enabled: e.target.checked })}
                  className="h-4 w-4 accent-cyan-500 rounded cursor-pointer shrink-0"
                />
                <span className="text-xs text-slate-200 truncate">
                  {idx + 1}. {clue.label}
                </span>
              </div>
              <div className="flex items-center gap-1.5 shrink-0">
                <input
                  type="number"
                  min={0}
                  max={100}
                  value={clue.points}
                  onChange={(e) =>
                    updateClue(strategyId, clue.id, {
                      points: Math.max(0, Math.min(100, parseInt(e.target.value, 10) || 0)),
                    })
                  }
                  className="w-16 rounded border border-slate-700 bg-slate-900 px-2 py-1 text-right text-xs font-mono text-white focus:border-cyan-500 focus:outline-none"
                />
                <span className="text-[10px] text-slate-400 font-mono">pts</span>
              </div>
            </div>
          ))}
        </div>
      </div>
    );
  };

  const meta = STRATEGY_META[activeTab];
  const enabledNow = isStrategyEnabled(activeTab);

  return (
    <div className="fixed inset-x-0 bottom-0 top-[var(--top-bar-height,62px)] z-[60] flex items-center justify-center p-4 bg-slate-950/85 backdrop-blur-sm">
      <div className="w-full max-w-6xl h-[86vh] max-h-[86vh] flex flex-col overflow-hidden rounded-2xl border border-slate-700/80 bg-slate-950 shadow-2xl">
        {/* Header */}
        <div className="shrink-0 flex items-center justify-between px-6 py-4 border-b border-slate-800 bg-slate-900/80">
          <div className="flex items-center gap-3">
            <div className="p-2 rounded-lg bg-cyan-500/15 border border-cyan-500/30 text-cyan-300">
              <Sliders className="h-5 w-5" />
            </div>
            <div>
              <h2 className="text-base font-bold text-white tracking-wide">Strategy Settings</h2>
              <p className="text-xs text-slate-400">
                Configure all 6 strategies, twin pair watchlists, and customizable 10-clue confidence weights.
              </p>
            </div>
          </div>
          <button
            type="button"
            onClick={onClose}
            aria-label="Close Strategy Settings"
            className="p-2 rounded-lg text-slate-400 hover:text-white hover:bg-slate-800 transition"
          >
            <X className="h-5 w-5" />
          </button>
        </div>

        {/* Strategy Tabs */}
        <div className="shrink-0 flex items-center gap-1.5 px-6 py-2.5 border-b border-slate-800 bg-slate-900/40 overflow-x-auto">
          {TABS_ORDER.map((tabId) => {
            const active = activeTab === tabId;
            const on = isStrategyEnabled(tabId);
            return (
              <button
                key={tabId}
                type="button"
                onClick={() => setActiveTab(tabId)}
                className={`flex items-center gap-2 px-3.5 py-2 rounded-lg text-xs font-semibold whitespace-nowrap transition border ${
                  active
                    ? "bg-cyan-500/20 text-cyan-200 border-cyan-500/50"
                    : "bg-slate-900/60 text-slate-400 border-slate-800 hover:text-slate-200 hover:border-slate-700"
                }`}
              >
                <span
                  className={`h-2 w-2 rounded-full ${on ? "bg-emerald-400" : "bg-slate-600"}`}
                />
                <span>{STRATEGY_META[tabId].tabLabel}</span>
              </button>
            );
          })}
        </div>

        {/* Scrollable Body */}
        <div className="flex-1 min-h-0 overflow-y-auto p-6 space-y-5">
          {toast && (
            <div
              className={`flex items-center gap-2 px-4 py-2.5 rounded-lg text-xs border ${
                toast.type === "success"
                  ? "bg-emerald-500/15 text-emerald-200 border-emerald-500/40"
                  : "bg-rose-500/15 text-rose-200 border-rose-500/40"
              }`}
            >
              <CheckCircle className="h-4 w-4 shrink-0" />
              <span>{toast.text}</span>
            </div>
          )}

          {loading ? (
            <div className="py-12 text-center text-sm text-slate-400">Loading strategy configuration...</div>
          ) : (
            <>
              {/* Top ON/OFF Banner */}
              <div className="flex items-center justify-between gap-4 rounded-xl border border-slate-800 bg-slate-900/70 p-4">
                <div>
                  <h3 className="text-sm font-bold text-white">{meta.title}</h3>
                  <p className="text-xs text-slate-400 mt-0.5">{meta.description}</p>
                </div>
                <button
                  type="button"
                  onClick={() => toggleStrategy(activeTab)}
                  className={`px-4 py-2 rounded-lg text-xs font-bold border transition shrink-0 ${
                    enabledNow
                      ? "bg-emerald-500/20 text-emerald-300 border-emerald-500/50"
                      : "bg-slate-800 text-slate-400 border-slate-700"
                  }`}
                >
                  {enabledNow ? "ENABLED (ON)" : "DISABLED (OFF)"}
                </button>
              </div>

              {/* PAIR TRADING */}
              {activeTab === "PAIR_TRADING" && (
                <>
                  <div className="grid grid-cols-2 md:grid-cols-4 gap-3">
                    <label className="block rounded-xl border border-slate-800 bg-slate-900/50 p-3">
                      <span className="text-[11px] text-slate-400 block mb-1">Max Open Pairs</span>
                      <input
                        type="number"
                        min={1}
                        max={10}
                        value={pairMaxOpen}
                        onChange={(e) => setPairMaxOpen(e.target.value)}
                        className="w-full rounded border border-slate-700 bg-slate-950 px-2.5 py-1.5 text-sm font-mono text-white"
                      />
                    </label>
                    <label className="block rounded-xl border border-slate-800 bg-slate-900/50 p-3">
                      <span className="text-[11px] text-slate-400 block mb-1">Gap Stretch Trigger (Std)</span>
                      <input
                        type="number"
                        step="0.1"
                        min={0.5}
                        max={5}
                        value={pairGapTrigger}
                        onChange={(e) => setPairGapTrigger(e.target.value)}
                        className="w-full rounded border border-slate-700 bg-slate-950 px-2.5 py-1.5 text-sm font-mono text-white"
                      />
                    </label>
                    <label className="block rounded-xl border border-slate-800 bg-slate-900/50 p-3">
                      <span className="text-[11px] text-slate-400 block mb-1">Combined Profit Target %</span>
                      <input
                        type="number"
                        step="0.1"
                        min={0.2}
                        max={10}
                        value={pairTargetPct}
                        onChange={(e) => setPairTargetPct(e.target.value)}
                        className="w-full rounded border border-slate-700 bg-slate-950 px-2.5 py-1.5 text-sm font-mono text-white"
                      />
                    </label>
                    <label className="block rounded-xl border border-slate-800 bg-slate-900/50 p-3">
                      <span className="text-[11px] text-slate-400 block mb-1">Combined Stop-Loss %</span>
                      <input
                        type="number"
                        step="0.1"
                        min={0.2}
                        max={10}
                        value={pairStopPct}
                        onChange={(e) => setPairStopPct(e.target.value)}
                        className="w-full rounded border border-slate-700 bg-slate-950 px-2.5 py-1.5 text-sm font-mono text-white"
                      />
                    </label>
                  </div>

                  {/* Twin Pairs Watchlist */}
                  <div className="rounded-xl border border-slate-800 bg-slate-900/60 p-4 space-y-4">
                    <div className="flex flex-wrap items-center justify-between gap-3">
                      <div>
                        <h4 className="text-xs font-bold uppercase tracking-wider text-slate-200">
                          Twin Pairs Watchlist ({pairs.filter((p) => p.enabled).length}/{pairs.length} Active)
                        </h4>
                        <p className="text-[11px] text-slate-400">
                          Each active pair shares 1 slot, Rs.750-Rs.7,000 LTP filter, and 0.35% risk split 50/50.
                        </p>
                      </div>
                      <div className="flex items-center gap-2">
                        <input
                          type="text"
                          placeholder="Sector"
                          value={newPairSector}
                          onChange={(e) => setNewPairSector(e.target.value)}
                          className="w-36 rounded border border-slate-700 bg-slate-950 px-2.5 py-1 text-xs text-white"
                        />
                        <input
                          type="text"
                          placeholder="Stock A"
                          value={newPairSymA}
                          onChange={(e) => setNewPairSymA(e.target.value)}
                          className="w-24 rounded border border-slate-700 bg-slate-950 px-2.5 py-1 text-xs font-mono text-white uppercase"
                        />
                        <input
                          type="text"
                          placeholder="Stock B"
                          value={newPairSymB}
                          onChange={(e) => setNewPairSymB(e.target.value)}
                          className="w-24 rounded border border-slate-700 bg-slate-950 px-2.5 py-1 text-xs font-mono text-white uppercase"
                        />
                        <button
                          type="button"
                          onClick={handleAddPair}
                          className="inline-flex items-center gap-1 px-3 py-1 rounded bg-cyan-500/20 text-cyan-200 border border-cyan-500/40 text-xs font-semibold hover:bg-cyan-500/30"
                        >
                          <Plus className="h-3.5 w-3.5" /> Add Pair
                        </button>
                      </div>
                    </div>

                    <div className="grid grid-cols-1 md:grid-cols-2 gap-3">
                      {pairsBySector.map(([sector, items]) => (
                        <div key={sector} className="rounded-lg border border-slate-800 bg-slate-950/60 p-3">
                          <div className="text-[11px] font-bold uppercase tracking-wider text-cyan-300 mb-2">
                            {sector}
                          </div>
                          <div className="space-y-1.5">
                            {items.map((pair) => (
                              <label
                                key={pair.id}
                                className="flex items-center justify-between gap-2 px-2.5 py-1.5 rounded bg-slate-900/70 border border-slate-800/80 cursor-pointer"
                              >
                                <span className="text-xs font-mono text-slate-200">
                                  {pair.sym_a} + {pair.sym_b}
                                </span>
                                <input
                                  type="checkbox"
                                  checked={pair.enabled}
                                  onChange={(e) =>
                                    setPairs((prev) =>
                                      prev.map((x) =>
                                        x.id === pair.id ? { ...x, enabled: e.target.checked } : x
                                      )
                                    )
                                  }
                                  className="h-4 w-4 accent-emerald-500 cursor-pointer"
                                />
                              </label>
                            ))}
                          </div>
                        </div>
                      ))}
                    </div>
                  </div>

                  {renderClueBuilder("PAIR_TRADING")}
                </>
              )}

              {/* TREND MOMENTUM */}
              {activeTab === "TREND_MOMENTUM" && (
                <>
                  <div className="grid grid-cols-1 md:grid-cols-3 gap-3">
                    <label className="block rounded-xl border border-slate-800 bg-slate-900/50 p-3">
                      <span className="text-[11px] text-slate-400 block mb-1">Minimum Trend ADX</span>
                      <input
                        type="number"
                        step="1"
                        min={5}
                        max={60}
                        value={trendMinAdx}
                        onChange={(e) => setTrendMinAdx(e.target.value)}
                        className="w-full rounded border border-slate-700 bg-slate-950 px-2.5 py-1.5 text-sm font-mono text-white"
                      />
                    </label>
                  </div>
                  {renderClueBuilder("TREND_MOMENTUM")}
                </>
              )}

              {/* MEAN REVERSION */}
              {activeTab === "MEAN_REVERSION" && (
                <>
                  <div className="grid grid-cols-1 md:grid-cols-3 gap-3">
                    <label className="block rounded-xl border border-slate-800 bg-slate-900/50 p-3">
                      <span className="text-[11px] text-slate-400 block mb-1">VWAP Stretch Distance (Std-Dev)</span>
                      <input
                        type="number"
                        step="0.1"
                        min={0.5}
                        max={5}
                        value={meanRevVwapStd}
                        onChange={(e) => setMeanRevVwapStd(e.target.value)}
                        className="w-full rounded border border-slate-700 bg-slate-950 px-2.5 py-1.5 text-sm font-mono text-white"
                      />
                    </label>
                  </div>
                  {renderClueBuilder("MEAN_REVERSION")}
                </>
              )}

              {/* HIGH RVOL BREAKOUT */}
              {activeTab === "HIGH_RVOL_BREAKOUT" && (
                <>
                  <div className="grid grid-cols-1 md:grid-cols-3 gap-3">
                    <label className="block rounded-xl border border-slate-800 bg-slate-900/50 p-3">
                      <span className="text-[11px] text-slate-400 block mb-1">Minimum RVOL Multiplier</span>
                      <input
                        type="number"
                        step="0.1"
                        min={1.0}
                        max={10}
                        value={rvolMinMult}
                        onChange={(e) => setRvolMinMult(e.target.value)}
                        className="w-full rounded border border-slate-700 bg-slate-950 px-2.5 py-1.5 text-sm font-mono text-white"
                      />
                    </label>
                  </div>
                  {renderClueBuilder("HIGH_RVOL_BREAKOUT")}
                </>
              )}

              {/* MORNING GAP FILL */}
              {activeTab === "MORNING_GAP_FILL" && (
                <>
                  <div className="grid grid-cols-1 md:grid-cols-3 gap-3">
                    <label className="block rounded-xl border border-slate-800 bg-slate-900/50 p-3">
                      <span className="text-[11px] text-slate-400 block mb-1">Minimum Gap Size (%)</span>
                      <input
                        type="number"
                        step="0.1"
                        min={0.2}
                        max={10}
                        value={gapMinPct}
                        onChange={(e) => setGapMinPct(e.target.value)}
                        className="w-full rounded border border-slate-700 bg-slate-950 px-2.5 py-1.5 text-sm font-mono text-white"
                      />
                    </label>
                    <label className="block rounded-xl border border-slate-800 bg-slate-900/50 p-3">
                      <span className="text-[11px] text-slate-400 block mb-1">Maximum Gap Size (%)</span>
                      <input
                        type="number"
                        step="0.1"
                        min={0.5}
                        max={15}
                        value={gapMaxPct}
                        onChange={(e) => setGapMaxPct(e.target.value)}
                        className="w-full rounded border border-slate-700 bg-slate-950 px-2.5 py-1.5 text-sm font-mono text-white"
                      />
                    </label>
                  </div>
                  {renderClueBuilder("MORNING_GAP_FILL")}
                </>
              )}

              {/* DEEP STOCK FORECAST */}
              {activeTab === "DEEP_STOCK_FORECAST" && (
                <>
                  <div className="rounded-xl border border-slate-800 bg-slate-900/60 p-4 text-xs text-slate-300">
                    Deep Stock Forecast defaults to <strong>OFF</strong> and trades only symbols researched in{" "}
                    <strong>Deep Stock Lab</strong> and enabled for Live Paper/Live trading.
                  </div>
                  {renderClueBuilder("DEEP_STOCK_FORECAST")}
                </>
              )}

              {/* QUICK SCALP */}
              {activeTab === "NIFTY50_SCALP" && (
                <div className="rounded-xl border border-slate-800 bg-slate-900/60 p-4 space-y-4">
                  <div className="flex items-center gap-2 text-cyan-300 text-xs font-bold uppercase">
                    <Zap className="h-4 w-4" />
                    <span>Quick Scalp Execution Parameters</span>
                  </div>
                  <p className="text-xs text-slate-400">
                    Quick Scalp retains its existing 5-factor 30m/1h MACD + EMA 20/200 + CPR conviction engine unchanged.
                  </p>
                  <div className="grid grid-cols-1 md:grid-cols-2 gap-3">
                    <label className="block rounded-xl border border-slate-800 bg-slate-950/60 p-3">
                      <span className="text-[11px] text-slate-400 block mb-1">Max Concurrent Scalp Slots</span>
                      <input
                        type="number"
                        min={0}
                        max={10}
                        value={maxScalpPositions}
                        onChange={(e) => setMaxScalpPositions(e.target.value)}
                        className="w-full rounded border border-slate-700 bg-slate-900 px-2.5 py-1.5 text-sm font-mono text-white"
                      />
                    </label>
                    <label className="block rounded-xl border border-slate-800 bg-slate-950/60 p-3">
                      <span className="text-[11px] text-slate-400 block mb-1">Session Entry Start (IST)</span>
                      <select
                        value={entryStartTimeIst}
                        onChange={(e) => setEntryStartTimeIst(e.target.value)}
                        className="w-full rounded border border-slate-700 bg-slate-900 px-2.5 py-1.5 text-sm font-mono text-white"
                      >
                        <option value="09:25">09:25 IST</option>
                        <option value="09:30">09:30 IST</option>
                      </select>
                    </label>
                  </div>
                </div>
              )}
            </>
          )}
        </div>

        {/* Footer */}
        <div className="shrink-0 flex items-center justify-end gap-3 px-6 py-4 border-t border-slate-800 bg-slate-900/80">
          <button
            type="button"
            onClick={onClose}
            className="px-4 py-2 rounded-lg text-xs font-semibold text-slate-300 border border-slate-700 hover:bg-slate-800 transition"
          >
            Close
          </button>
          <button
            type="button"
            disabled={saving}
            onClick={handleSave}
            className="inline-flex items-center gap-2 px-5 py-2 rounded-lg text-xs font-bold bg-cyan-500 text-slate-950 hover:bg-cyan-400 disabled:opacity-50 transition"
          >
            <Save className="h-4 w-4" />
            <span>{saving ? "Saving..." : "Save & Apply Live"}</span>
          </button>
        </div>
      </div>
    </div>
  );
};
