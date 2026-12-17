"use client";

import React, { useEffect, useMemo, useState } from "react";
import {
  AlertCircle,
  CheckCircle2,
  ExternalLink,
  Maximize2,
  Newspaper,
  Search,
  ShieldAlert,
  TrendingDown,
  TrendingUp,
  X,
  Zap,
} from "lucide-react";
import { getApiBaseUrl } from "@/hooks/useTrillionaireStream";
import { SentinelHeadline, SentinelTag, StockProfile, Tick } from "@/types/telemetry";

interface StockDetailsPayload {
  symbol: string;
  parent_index: string;
  cluster_regime: string;
  ltp: number | null;
  prev_close: number | null;
  change_pct: number;
  open: number | null;
  high: number | null;
  low: number | null;
  week_52_high: number | null;
  week_52_low: number | null;
  volume: number;
  vwap: number | null;
  ema_200: number | null;
  atr_14: number | null;
  rvol: number | null;
  beta_5y: number | null;
  adr_pct: number | null;
  oos_profit_factor: number | null;
  oos_sharpe: number | null;
  sentinel?: SentinelTag;
  news?: (SentinelHeadline & { matched_symbol?: boolean; matched_sector?: boolean })[];
  updated_at_ist?: string;
}

interface WatchlistAndSentinelMatrixProps {
  profiles: StockProfile[];
  ticks: Record<string, Tick>;
  selectedSymbol: string;
  onSelectSymbol: (symbol: string) => void;
  onOverrideLock?: (symbol: string) => Promise<{ success: boolean }>;
  headlines?: SentinelHeadline[];
}

function formatPrice(val: number | null | undefined): string {
  if (val === null || val === undefined || Number.isNaN(val) || val <= 0) return "—";
  return `₹${val.toLocaleString("en-IN", { minimumFractionDigits: 2, maximumFractionDigits: 2 })}`;
}

export const WatchlistAndSentinelMatrix: React.FC<WatchlistAndSentinelMatrixProps> = ({
  profiles,
  ticks,
  selectedSymbol,
  onSelectSymbol,
  onOverrideLock,
  headlines = [],
}) => {
  const [searchQuery, setSearchQuery] = useState("");
  const [overridingSymbol, setOverridingSymbol] = useState<string | null>(null);
  const [isExpanded, setIsExpanded] = useState(false);
  const [details, setDetails] = useState<StockDetailsPayload | null>(null);
  const [loadingDetails, setLoadingDetails] = useState(false);

  const handleUnlock = async (e: React.MouseEvent, symbol: string) => {
    e.stopPropagation();
    if (!onOverrideLock) return;
    setOverridingSymbol(symbol);
    try {
      await onOverrideLock(symbol);
    } finally {
      setOverridingSymbol(null);
    }
  };

  // Esc key closes full-screen split modal
  useEffect(() => {
    if (!isExpanded) return;
    const onKeyDown = (e: KeyboardEvent) => {
      if (e.key === "Escape") {
        setIsExpanded(false);
      }
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [isExpanded]);

  // Fetch enriched stock OHLC, 52W range, and symbol news while modal is open
  useEffect(() => {
    if (!isExpanded || !selectedSymbol) return;
    let cancelled = false;
    const apiBase = getApiBaseUrl();

    const fetchDetails = async () => {
      setLoadingDetails(true);
      try {
        const res = await fetch(`${apiBase}/api/v1/stocks/${encodeURIComponent(selectedSymbol)}/details`);
        if (res.ok && !cancelled) {
          const payload: StockDetailsPayload = await res.json();
          setDetails(payload);
        }
      } catch {
        // Keep graceful fallback from live stream state
      } finally {
        if (!cancelled) setLoadingDetails(false);
      }
    };

    fetchDetails();
    return () => {
      cancelled = true;
    };
  }, [isExpanded, selectedSymbol]);

  const filteredProfiles = profiles.filter((p) => {
    const q = searchQuery.toLowerCase();
    return (
      p.tradingsymbol.toLowerCase().includes(q) ||
      p.parent_index.toLowerCase().includes(q) ||
      p.cluster_regime.toLowerCase().includes(q)
    );
  });

  const activeProfile = useMemo(
    () => profiles.find((p) => p.tradingsymbol === selectedSymbol) || profiles[0],
    [profiles, selectedSymbol]
  );

  const activeTick = ticks[selectedSymbol];
  const liveLtp = activeTick?.ltp || details?.ltp || 0;
  const displayNews = useMemo(() => {
    if (details?.news && details.news.length > 0) return details.news;
    const symLower = (selectedSymbol || "").toLowerCase();
    const sectorWord = (activeProfile?.parent_index || "").replace("NIFTY ", "").toLowerCase();
    return headlines
      .filter((h) => {
        const text = `${h.title} ${h.summary} ${h.category}`.toLowerCase();
        return text.includes(symLower) || (sectorWord && text.includes(sectorWord));
      })
      .concat(
        headlines.filter((h) => {
          const text = `${h.title} ${h.summary} ${h.category}`.toLowerCase();
          return !text.includes(symLower) && !(sectorWord && text.includes(sectorWord));
        })
      )
      .slice(0, 15);
  }, [details?.news, headlines, selectedSymbol, activeProfile?.parent_index]);

  const renderSentinelPill = (p: StockProfile) => {
    const sentinel = p.sentinel;
    const status = sentinel?.status || "NORMAL";
    if (status === "NORMAL" && p.is_active) {
      return (
        <span className="inline-flex items-center space-x-1 px-1.5 py-0.5 rounded text-[10px] font-medium bg-cockpit-green/10 text-cockpit-green border border-cockpit-green/20">
          <CheckCircle2 className="h-3 w-3" />
          <span>1.0x</span>
        </span>
      );
    }
    if (status === "CAUTION_HALF_SIZE") {
      return (
        <span className="inline-flex items-center space-x-1 px-1.5 py-0.5 rounded text-[10px] font-medium bg-cockpit-amber/10 text-cockpit-amber border border-cockpit-amber/20">
          <AlertCircle className="h-3 w-3" />
          <span>0.5x</span>
        </span>
      );
    }
    return (
      <span className="inline-flex items-center space-x-1 px-1.5 py-0.5 rounded text-[10px] font-bold bg-cockpit-red/10 text-cockpit-red border border-cockpit-red/30">
        <ShieldAlert className="h-3 w-3" />
        <span>LOCK</span>
      </span>
    );
  };

  const renderSwingTag = (p: StockProfile, ltp: number) => {
    const adrPts =
      p.adr_points && p.adr_points > 0
        ? p.adr_points
        : ltp > 0 && p.adr_pct > 0
        ? (ltp * p.adr_pct) / 100
        : 0;
    if (adrPts <= 0) return null;
    const usedPct = Number(p.swing_used_pct ?? 0);
    const leftPct = Math.max(0, Math.round(100 - usedPct));
    const isExhausted = usedPct >= 70;
    const isCaution = !isExhausted && usedPct >= 50;
    const colorClass = isExhausted
      ? "text-rose-400/90 font-semibold"
      : isCaution
      ? "text-amber-400"
      : "text-emerald-400";
    return (
      <div
        className={`text-[10px] font-mono tabular-nums truncate ${colorClass}`}
        title={`Daily ADR: ₹${adrPts.toFixed(2)} | Today's Range: ₹${Number(
          p.today_range ?? 0
        ).toFixed(2)} (${usedPct.toFixed(1)}% used)`}
      >
        {isExhausted
          ? `₹${Math.round(adrPts)} swing • Exhausted`
          : `₹${Math.round(adrPts)} swing • ${leftPct}% left`}
      </div>
    );
  };

  return (
    <>
      <div className="h-full flex flex-col bg-cockpit-card rounded-xl border border-cockpit-border overflow-hidden select-none">
        {/* Header & Search Filter */}
        <div className="h-11 shrink-0 border-b border-cockpit-border px-3 flex items-center justify-between gap-2">
          <div className="flex items-center space-x-1.5 min-w-0">
            <Zap className="h-4 w-4 text-cockpit-blue shrink-0" />
            <span className="font-bold text-xs uppercase tracking-wider text-white truncate">
              Watchlist
            </span>
            <span className="text-[10px] font-mono px-1.5 py-0.5 rounded bg-cockpit-surface text-cockpit-muted shrink-0">
              {profiles.length}
            </span>
          </div>

          <div className="flex items-center space-x-1.5 shrink-0">
            <div className="relative w-28 sm:w-32">
              <Search className="h-3.5 w-3.5 absolute left-2 top-2 text-cockpit-muted" />
              <input
                type="text"
                value={searchQuery}
                onChange={(e) => setSearchQuery(e.target.value)}
                placeholder="Search..."
                className="w-full pl-7 pr-2 py-1 text-xs font-mono bg-cockpit-surface border border-cockpit-border rounded text-cockpit-text placeholder-cockpit-muted focus:outline-none focus:border-cockpit-blue"
              />
            </div>
            <button
              type="button"
              onClick={() => setIsExpanded(true)}
              title="Expand Watchlist with Full Stock Details & News"
              aria-label="Expand Watchlist"
              className="p-1.5 rounded bg-cockpit-surface hover:bg-cockpit-border text-cockpit-muted hover:text-white border border-cockpit-border transition"
            >
              <Maximize2 className="h-3.5 w-3.5" />
            </button>
          </div>
        </div>

        {/* Table Content */}
        <div className="flex-1 min-h-0 overflow-y-auto">
          <table className="w-full text-left text-xs font-mono">
            <thead className="sticky top-0 z-10 bg-slate-950/95 backdrop-blur border-b border-cockpit-border text-[10px] text-cockpit-muted uppercase tracking-wider">
              <tr>
                <th className="py-2 px-3">Symbol</th>
                <th className="py-2 px-2">Regime</th>
                <th className="py-2 px-2 text-right">LTP</th>
                <th className="py-2 px-2 text-center">PF</th>
                <th className="py-2 px-3 text-center">Sentinel</th>
              </tr>
            </thead>
            <tbody className="divide-y divide-cockpit-border/40">
              {filteredProfiles.map((p) => {
                const isSelected = p.tradingsymbol === selectedSymbol;
                const tick = ticks[p.tradingsymbol];
                const ltp = tick?.ltp || 0;
                const sentinel = p.sentinel;
                const status = sentinel?.status || "NORMAL";

                return (
                  <tr
                    key={p.tradingsymbol}
                    onClick={() => onSelectSymbol(p.tradingsymbol)}
                    className={`cursor-pointer transition-colors ${
                      isSelected
                        ? "bg-cockpit-blue/15 border-l-2 border-cockpit-blue text-white"
                        : "hover:bg-cockpit-surface/70 text-cockpit-text"
                    }`}
                  >
                    {/* Symbol & Index */}
                    <td className="py-2 px-3">
                      <div className="font-bold text-xs">{p.tradingsymbol}</div>
                      <div className="text-[10px] text-cockpit-muted">{p.parent_index}</div>
                      {renderSwingTag(p, ltp)}
                    </td>

                    {/* Cluster Regime */}
                    <td className="py-2 px-2">
                      <span
                        className={`text-[9px] px-1.5 py-0.5 rounded uppercase font-semibold ${
                          p.cluster_regime === "TREND_MOMENTUM"
                            ? "bg-emerald-500/10 text-emerald-400 border border-emerald-500/20"
                            : p.cluster_regime === "MEAN_REVERSION"
                            ? "bg-cyan-500/10 text-cyan-400 border border-cyan-500/20"
                            : "bg-purple-500/10 text-purple-400 border border-purple-500/20"
                        }`}
                      >
                        {p.cluster_regime === "TREND_MOMENTUM"
                          ? "TREND"
                          : p.cluster_regime === "MEAN_REVERSION"
                          ? "MEAN-REV"
                          : "RVOL-BRK"}
                      </span>
                    </td>

                    {/* LTP */}
                    <td className="py-2 px-2 text-right font-mono font-bold">
                      {ltp > 0 ? `₹${ltp.toFixed(2)}` : "—"}
                    </td>

                    {/* OOS Profit Factor */}
                    <td className="py-2 px-2 text-center text-cockpit-muted">
                      {p.oos_profit_factor > 0 ? p.oos_profit_factor.toFixed(2) : "—"}
                    </td>

                    {/* Sentinel Status Badge with Interactive Tooltip & Override */}
                    <td className="py-2 px-3 text-center">
                      <div className="group relative inline-block">
                        {renderSentinelPill(p)}

                        {(sentinel?.reason || !p.is_active || status === "DO_NOT_TRADE") && (
                          <div className="absolute right-0 top-full pt-1 hidden group-hover:block z-50 w-60 text-left">
                            <div className="p-2.5 rounded bg-cockpit-surface border border-cockpit-borderBright text-[10px] text-cockpit-text shadow-xl space-y-1.5">
                              <div className="font-bold text-white">
                                {status === "DO_NOT_TRADE"
                                  ? "Sentinel Lockout"
                                  : !p.is_active
                                  ? "PF Threshold Lockout"
                                  : "Sentinel Triage"}
                              </div>
                              <div className="leading-snug text-cockpit-muted">
                                {sentinel?.reason ||
                                  (!p.is_active
                                    ? `Disabled: OOS Profit Factor (${p.oos_profit_factor.toFixed(2)}) below 1.0 threshold.`
                                    : "Blocked by intraday risk triage.")}
                              </div>
                              {status === "DO_NOT_TRADE" && onOverrideLock && (
                                <button
                                  type="button"
                                  onClick={(e) => handleUnlock(e, p.tradingsymbol)}
                                  disabled={overridingSymbol === p.tradingsymbol}
                                  className="w-full mt-1 px-2 py-1 rounded bg-cyan-500/20 hover:bg-cyan-500/30 border border-cyan-500/50 text-cyan-300 font-bold text-[10px] transition"
                                >
                                  {overridingSymbol === p.tradingsymbol ? "Unlocking..." : "Manual Unlock (1.0x)"}
                                </button>
                              )}
                            </div>
                          </div>
                        )}
                      </div>
                    </td>
                  </tr>
                );
              })}
            </tbody>
          </table>
        </div>
      </div>

      {/* Expanded Full-Screen Split Modal */}
      {isExpanded && (
        <div
          className="fixed inset-x-0 bottom-0 top-[62px] h-[calc(100vh-62px)] max-h-[calc(100vh-62px)] z-50 flex flex-col overflow-hidden bg-slate-950 p-4 font-mono text-cockpit-text"
          role="dialog"
          aria-modal="true"
          aria-label="Expanded Stock Watchlist & Details"
        >
          {/* Modal Header */}
          <div className="shrink-0 flex items-center justify-between pb-3 mb-3 border-b border-slate-800">
            <div className="flex items-center space-x-2.5">
              <Zap className="h-5 w-5 text-cockpit-blue" />
              <span className="text-sm font-bold text-white uppercase tracking-wider">
                Watchlist & Stock Intelligence Matrix
              </span>
              <span className="text-[11px] px-2 py-0.5 rounded bg-slate-900 border border-slate-800 text-slate-400">
                {profiles.length} Stocks
              </span>
            </div>
            <div className="flex items-center space-x-3">
              <span className="text-[11px] text-slate-500 hidden sm:inline">Press Esc to close</span>
              <button
                type="button"
                onClick={() => setIsExpanded(false)}
                aria-label="Close Expanded Watchlist"
                className="px-2.5 py-1.5 rounded-lg bg-slate-900 hover:bg-slate-800 border border-slate-700 text-slate-300 hover:text-white flex items-center space-x-1 text-xs transition"
              >
                <X className="h-4 w-4" />
                <span>Close</span>
              </button>
            </div>
          </div>

          {/* Two-Column Split Body */}
          <div className="flex-1 min-h-0 h-full flex flex-row overflow-hidden gap-4">
            {/* Left Vertical Panel: Searchable 100-stock list */}
            <div className="w-72 sm:w-80 flex-none h-full min-h-0 flex flex-col bg-slate-900/70 border border-slate-800 rounded-xl overflow-hidden">
              <div className="shrink-0 bg-slate-900/95 backdrop-blur p-2.5 border-b border-slate-800">
                <div className="relative">
                  <Search className="h-3.5 w-3.5 absolute left-2.5 top-2.5 text-slate-400" />
                  <input
                    type="text"
                    value={searchQuery}
                    onChange={(e) => setSearchQuery(e.target.value)}
                    placeholder="Filter symbol, sector, regime..."
                    className="w-full pl-8 pr-3 py-1.5 text-xs bg-slate-950 border border-slate-800 rounded-lg text-white placeholder-slate-500 focus:outline-none focus:border-cockpit-blue"
                  />
                </div>
              </div>
              <div className="flex-1 min-h-0 h-full overflow-y-auto divide-y divide-slate-800/70">
                {filteredProfiles.map((p) => {
                  const isSelected = p.tradingsymbol === selectedSymbol;
                  const tk = ticks[p.tradingsymbol];
                  const rowLtp = tk?.ltp || 0;
                  const rowPrev = (details?.symbol === p.tradingsymbol ? details?.prev_close : null) || 0;
                  const rowChg = rowLtp > 0 && rowPrev > 0 ? ((rowLtp - rowPrev) / rowPrev) * 100 : null;
                  return (
                    <button
                      type="button"
                      key={p.tradingsymbol}
                      onClick={() => onSelectSymbol(p.tradingsymbol)}
                      className={`w-full text-left px-3 py-2.5 flex items-center justify-between gap-2 transition ${
                        isSelected
                          ? "bg-cockpit-blue/15 border-l-2 border-cockpit-blue"
                          : "hover:bg-slate-800/60"
                      }`}
                    >
                      <div className="min-w-0">
                        <div className="font-bold text-xs text-white truncate">{p.tradingsymbol}</div>
                        <div className="text-[10px] text-slate-400 truncate">{p.parent_index}</div>
                        {renderSwingTag(p, rowLtp)}
                      </div>
                      <div className="flex items-center space-x-2 shrink-0">
                        <div className="text-right">
                          <div className="text-xs font-bold text-white tabular-nums">
                            {rowLtp > 0 ? `₹${rowLtp.toFixed(2)}` : "—"}
                          </div>
                          {rowChg !== null && (
                            <div
                              className={`text-[10px] tabular-nums ${
                                rowChg >= 0 ? "text-emerald-400" : "text-rose-400"
                              }`}
                            >
                              {rowChg >= 0 ? "+" : ""}
                              {rowChg.toFixed(2)}%
                            </div>
                          )}
                        </div>
                        {renderSentinelPill(p)}
                      </div>
                    </button>
                  );
                })}
              </div>
            </div>

            {/* Right Vertical Panel: Selected Stock Complete Profile + Stock News */}
            <div className="flex-1 min-h-0 h-full overflow-y-auto space-y-4 pr-1">
              {/* Top Stock Banner */}
              <div className="bg-slate-900/70 border border-slate-800 rounded-xl p-4 flex flex-wrap items-center justify-between gap-4">
                <div>
                  <div className="flex items-center space-x-2.5">
                    <h2 className="text-xl font-bold text-white">{selectedSymbol}</h2>
                    <span className="text-[11px] px-2 py-0.5 rounded bg-slate-800 border border-slate-700 text-slate-300">
                      {details?.parent_index || activeProfile?.parent_index || "NIFTY 50"}
                    </span>
                    <span className="text-[11px] px-2 py-0.5 rounded bg-cockpit-blue/15 border border-cockpit-blue/30 text-cockpit-blue font-semibold">
                      {details?.cluster_regime || activeProfile?.cluster_regime || "—"}
                    </span>
                  </div>
                  <div className="text-xs text-slate-400 mt-1 flex flex-wrap items-center gap-x-3 gap-y-1">
                    <span>OOS PF: {(details?.oos_profit_factor ?? activeProfile?.oos_profit_factor ?? 0).toFixed(2)}</span>
                    <span>•</span>
                    <span>Beta: {(details?.beta_5y ?? activeProfile?.beta_5y ?? 0).toFixed(2)}</span>
                    <span>•</span>
                    <span>ADR: {(details?.adr_pct ?? activeProfile?.adr_pct ?? 0).toFixed(2)}%</span>
                    {activeProfile && (activeProfile.adr_points ?? 0) > 0 && (
                      <>
                        <span>•</span>
                        <span>
                          Swing Used: {Number(activeProfile.today_range ?? 0).toFixed(1)} / ₹
                          {Number(activeProfile.adr_points ?? 0).toFixed(1)} (
                          {Number(activeProfile.swing_used_pct ?? 0).toFixed(0)}%)
                        </span>
                      </>
                    )}
                  </div>
                </div>

                <div className="text-right">
                  <div className="text-2xl font-bold text-white tabular-nums">
                    {formatPrice(liveLtp)}
                  </div>
                  {details?.change_pct !== undefined && details?.ltp ? (
                    <div
                      className={`text-xs font-semibold flex items-center justify-end space-x-1 tabular-nums ${
                        details.change_pct >= 0 ? "text-emerald-400" : "text-rose-400"
                      }`}
                    >
                      {details.change_pct >= 0 ? (
                        <TrendingUp className="h-3.5 w-3.5" />
                      ) : (
                        <TrendingDown className="h-3.5 w-3.5" />
                      )}
                      <span>
                        {details.change_pct >= 0 ? "+" : ""}
                        {details.change_pct.toFixed(2)}% vs Prev Close
                      </span>
                    </div>
                  ) : (
                    <div className="text-[11px] text-slate-500">
                      {loadingDetails ? "Syncing live quote..." : "Live Stream LTP"}
                    </div>
                  )}
                </div>
              </div>

              {/* Intraday & 52-Week Market Profile Grid */}
              <div className="bg-slate-900/70 border border-slate-800 rounded-xl p-4">
                <div className="text-xs font-bold uppercase tracking-wider text-slate-300 mb-3">
                  Intraday & 52-Week Market Profile
                </div>
                <div className="grid grid-cols-2 sm:grid-cols-3 lg:grid-cols-4 gap-3 text-xs">
                  {[
                    { label: "Open", value: formatPrice(details?.open) },
                    { label: "Previous Close", value: formatPrice(details?.prev_close) },
                    { label: "Today's High", value: formatPrice(details?.high) },
                    { label: "Today's Low", value: formatPrice(details?.low) },
                    { label: "52-Week High", value: formatPrice(details?.week_52_high) },
                    { label: "52-Week Low", value: formatPrice(details?.week_52_low) },
                    {
                      label: "Volume",
                      value:
                        (activeTick?.volume || details?.volume || 0) > 0
                          ? (activeTick?.volume || details?.volume || 0).toLocaleString("en-IN")
                          : "—",
                    },
                    { label: "VWAP", value: formatPrice(details?.vwap) },
                    { label: "EMA(200)", value: formatPrice(details?.ema_200) },
                    { label: "Sector Index", value: details?.parent_index || activeProfile?.parent_index || "—" },
                    { label: "Strategy Regime", value: details?.cluster_regime || activeProfile?.cluster_regime || "—" },
                    {
                      label: "Sentinel Risk",
                      value: `${((details?.sentinel?.risk_multiplier ?? activeProfile?.sentinel?.risk_multiplier ?? 1) * 1).toFixed(1)}x (${
                        details?.sentinel?.status || activeProfile?.sentinel?.status || "NORMAL"
                      })`,
                    },
                  ].map((stat) => (
                    <div key={stat.label} className="p-2.5 rounded-lg bg-slate-950/80 border border-slate-800/80">
                      <div className="text-[10px] text-slate-400 uppercase tracking-wide">{stat.label}</div>
                      <div className="text-sm font-bold text-white mt-0.5 tabular-nums truncate" title={String(stat.value)}>
                        {stat.value}
                      </div>
                    </div>
                  ))}
                </div>
              </div>

              {/* Stock News & Sentiment Feed */}
              <div className="bg-slate-900/70 border border-slate-800 rounded-xl p-4">
                <div className="flex items-center justify-between mb-3">
                  <div className="flex items-center space-x-2">
                    <Newspaper className="h-4 w-4 text-amber-400" />
                    <span className="text-xs font-bold uppercase tracking-wider text-white">
                      Stock News & Sentiment ({selectedSymbol})
                    </span>
                  </div>
                  <span className="text-[11px] text-slate-400">{displayNews.length} Headlines</span>
                </div>

                {displayNews.length === 0 ? (
                  <div className="text-xs text-slate-500 py-6 text-center font-sans">
                    No active symbol or sector news headlines available right now.
                  </div>
                ) : (
                  <div className="space-y-2.5">
                    {displayNews.map((item, idx) => (
                      <div
                        key={`${item.title}-${idx}`}
                        className="p-3 rounded-lg bg-slate-950/75 border border-slate-800 hover:border-slate-700 transition"
                      >
                        <div className="flex items-start justify-between gap-2">
                          <div className="text-xs font-bold text-white font-sans leading-snug">
                            {item.title}
                          </div>
                          {item.url && (
                            <a
                              href={item.url}
                              target="_blank"
                              rel="noopener noreferrer"
                              className="text-cockpit-blue hover:text-blue-300 shrink-0"
                              title="Open headline source"
                            >
                              <ExternalLink className="h-3.5 w-3.5" />
                            </a>
                          )}
                        </div>
                        {item.summary && (
                          <p className="text-[11px] text-slate-400 font-sans mt-1 leading-relaxed">
                            {item.summary}
                          </p>
                        )}
                        <div className="mt-2 flex items-center space-x-2 text-[10px] text-slate-500">
                          <span className="px-1.5 py-0.5 rounded bg-slate-900 border border-slate-800 text-slate-300">
                            {item.source || "Market Feed"}
                          </span>
                          <span>{item.time}</span>
                          {item.category && (
                            <span className="px-1.5 py-0.5 rounded bg-amber-500/10 text-amber-300 border border-amber-500/20">
                              {item.category}
                            </span>
                          )}
                        </div>
                      </div>
                    ))}
                  </div>
                )}
              </div>
            </div>
          </div>
        </div>
      )}
    </>
  );
};
