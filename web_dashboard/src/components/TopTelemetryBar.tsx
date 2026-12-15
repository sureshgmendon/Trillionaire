"use client";

import React, { useState, useEffect, useRef } from "react";
import {
  Activity,
  AlertTriangle,
  CheckCircle2,
  Clock,
  FlaskConical,
  Pause,
  Play,
  Power,
  Radio,
  RefreshCw,
  Shield,
  Sliders,
  Square,
  TrendingDown,
  TrendingUp,
  Zap,
} from "lucide-react";
import { ClosedTrade, EngineStatus, FunnelStage, Position, SystemVersionInfo, Tick } from "@/types/telemetry";
import { ConnectionStatus } from "@/hooks/useTrillionaireStream";
import { getIstClockString, isIstCutoffWindow } from "@/lib/istTime";
import { computeOpenPositionMetrics } from "@/lib/pnl";
import { DeepStockLabModal } from "@/components/DeepStockLabModal";

interface TopTelemetryBarProps {
  connectionStatus: ConnectionStatus;
  status: EngineStatus | null;
  ticks?: Record<string, Tick>;
  positions?: Position[];
  closedTrades?: ClosedTrade[];
  liveUnrealizedPnl?: number;
  liveRealizedPnl?: number;
  liveDailyMtm?: number;
  onEmergencyFlatten: () => Promise<{ success: boolean; message: string }>;
  onOpenReplayModal: () => void;
  onOpenSettingsModal: (initialTab?: string) => void;
  onStartEngine: () => Promise<void>;
  onStopEngine: () => Promise<void>;
  onPauseTrading?: () => Promise<void>;
  onResumeTrading?: () => Promise<void>;
  onOpenEvaluationModal?: (stage: FunnelStage) => void;
  onRefresh: () => void;
}

export const TopTelemetryBar: React.FC<TopTelemetryBarProps> = ({
  connectionStatus,
  status,
  ticks = {},
  positions = [],
  closedTrades = [],
  liveUnrealizedPnl: propUnrealizedPnl,
  liveRealizedPnl: propRealizedPnl,
  liveDailyMtm: propDailyMtm,
  onEmergencyFlatten,
  onOpenReplayModal,
  onOpenSettingsModal,
  onStartEngine,
  onStopEngine,
  onPauseTrading,
  onResumeTrading,
  onOpenEvaluationModal,
  onRefresh,
}) => {
  const [istTime, setIstTime] = useState<string>("");
  const [cutoffActive, setCutoffActive] = useState<boolean>(false);
  const [showConfirmFlatten, setShowConfirmFlatten] = useState(false);
  const [isFlattening, setIsFlattening] = useState(false);
  const [isDeepLabOpen, setIsDeepLabOpen] = useState(false);
  const [flattenToast, setFlattenToast] = useState<string | null>(null);
  const headerRef = useRef<HTMLElement | null>(null);

  // Measure sticky TopTelemetryBar height dynamically so expanded overlays dock cleanly below it
  useEffect(() => {
    const el = headerRef.current;
    if (!el) return;

    const updateHeight = () => {
      const h = Math.ceil(el.getBoundingClientRect().height);
      if (h > 0) {
        document.documentElement.style.setProperty("--top-bar-height", `${h}px`);
      }
    };

    updateHeight();
    let observer: ResizeObserver | null = null;
    if (typeof ResizeObserver !== "undefined") {
      observer = new ResizeObserver(updateHeight);
      observer.observe(el);
    }
    window.addEventListener("resize", updateHeight);
    return () => {
      if (observer) observer.disconnect();
      window.removeEventListener("resize", updateHeight);
    };
  }, []);

  // Live IST Clock & Session Cutoff Detection
  useEffect(() => {
    const updateTime = () => {
      const now = new Date();
      setIstTime(getIstClockString(now));
      setCutoffActive(isIstCutoffWindow(now));
    };

    updateTime();
    const timer = setInterval(updateTime, 1000);
    return () => clearInterval(timer);
  }, []);

  const handleConfirmFlatten = async () => {
    setIsFlattening(true);
    const res = await onEmergencyFlatten();
    setIsFlattening(false);
    setShowConfirmFlatten(false);
    setFlattenToast(res.message);
    setTimeout(() => setFlattenToast(null), 5000);
  };

  // Shared live P&L telemetry bound directly to useTrillionaireStream (with standalone fallback)
  const fallbackUnrealizedPnl = React.useMemo(() => {
    if (!positions || positions.length === 0) return 0.0;
    let totalUnrealized = 0;
    for (const pos of positions) {
      if (Math.abs(pos.quantity ?? 0) === 0) continue;
      totalUnrealized += computeOpenPositionMetrics(pos, ticks).unrealizedPnl;
    }
    return Math.round(totalUnrealized * 100) / 100;
  }, [ticks, positions]);

  const fallbackRealizedPnl = React.useMemo(() => {
    if (closedTrades && closedTrades.length > 0) {
      return (
        Math.round(
          closedTrades.reduce(
            (acc, t) => acc + ((t as any).net_pnl ?? (t as any).pnl ?? t.realized_pnl ?? 0),
            0
          ) * 100
        ) / 100
      );
    }
    return Math.round((status?.realized_pnl ?? 0) * 100) / 100;
  }, [closedTrades, status?.realized_pnl]);

  const liveUnrealizedPnl = propUnrealizedPnl ?? fallbackUnrealizedPnl;
  const liveRealizedPnl = propRealizedPnl ?? fallbackRealizedPnl;
  const totalDailyMtm = propDailyMtm ?? Math.round((liveRealizedPnl + liveUnrealizedPnl) * 100) / 100;
  const allocatedCapital = status?.allocated_capital || 500000;
  const mtmPct = allocatedCapital > 0 ? (totalDailyMtm / allocatedCapital) * 100 : 0;
  const isProfit = totalDailyMtm >= 0;

  

  const [kiteUserId, setKiteUserId] = React.useState<string>("");
  const [systemVersion, setSystemVersion] = React.useState<SystemVersionInfo | null>(null);
  const [restartingSystem, setRestartingSystem] = React.useState<boolean>(false);

  React.useEffect(() => {
    const adminKey = process.env.NEXT_PUBLIC_ADMIN_KEY || "trillionaire-local-admin-123";
    fetch("/api/v1/settings", {
      headers: { "X-API-Key": adminKey },
    })
      .then((r) => (r.ok ? r.json() : null))
      .then((d) => {
        if (d?.kite_user_id) setKiteUserId(d.kite_user_id);
      })
      .catch(() => {});

    let cancelled = false;
    const checkVersion = () => {
      fetch("/api/v1/system/version")
        .then((r) => (r.ok ? r.json() : null))
        .then((v: SystemVersionInfo | null) => {
          if (!cancelled && v) setSystemVersion(v);
        })
        .catch(() => {});
    };

    checkVersion();
    const timer = setInterval(checkVersion, 30000);
    return () => {
      cancelled = true;
      clearInterval(timer);
    };
  }, []);

  const handleRestartToUpdate = async () => {
    if (restartingSystem) return;
    setRestartingSystem(true);
    try {
      const adminKey = process.env.NEXT_PUBLIC_ADMIN_KEY || "trillionaire-local-admin-123";
      const res = await fetch("/api/v1/system/restart", {
        method: "POST",
        headers: { "X-API-Key": adminKey },
      });
      const data = await res.json().catch(() => ({}));
      if (res.ok && (data.status === "restarted" || data.status === "restarting" || data.ok)) {
        setSystemVersion((prev) => (prev ? { ...prev, update_available: false } : prev));
        onRefresh();
      }
    } catch {
      // Ignore network hiccup during restart
    } finally {
      setRestartingSystem(false);
    }
  };


  return (
    <>
      <header
        ref={headerRef}
        className="sticky top-0 z-[60] shrink-0 py-2 min-h-[58px] leading-normal overflow-visible bg-cockpit-card border-b border-cockpit-border px-4 flex flex-wrap items-center justify-between gap-2 select-none"
      >
        {/* Brand & Connection State */}
        <div className="flex items-center space-x-3">
          <div className="flex items-center space-x-2">
            <div className="h-9 w-9 rounded-lg bg-gradient-to-br from-cockpit-blue/20 to-cockpit-purple/20 border border-cockpit-borderBright flex items-center justify-center">
              <Zap className="h-5 w-5 text-cockpit-blue animate-pulse-live" />
            </div>
            <div>
              <div className="flex items-center space-x-1.5">
                <span className="font-bold tracking-wider text-base text-white">
                  TRILLIONAIRE
                </span>
                <span className="text-[10px] font-mono px-1.5 py-0.5 rounded bg-cockpit-surface border border-cockpit-border text-cockpit-blue uppercase">
                  v0.1.0
                </span>
              </div>
              <div className="text-[11px] text-cockpit-muted flex items-center space-x-2">
                <span>NSE Algo Engine</span>
                <span>•</span>
                <div className="flex items-center space-x-1">
                  <div
                    className={`h-2 w-2 rounded-full ${
                      connectionStatus === "CONNECTED"
                        ? "bg-cockpit-green animate-ping"
                        : connectionStatus === "RECONNECTING"
                        ? "bg-cockpit-amber animate-pulse"
                        : "bg-cockpit-red"
                    }`}
                  />
                  <span
                    className={`text-[10px] font-mono uppercase font-medium ${
                      connectionStatus === "CONNECTED"
                        ? "text-cockpit-green"
                        : connectionStatus === "RECONNECTING"
                        ? "text-cockpit-amber"
                        : "text-cockpit-red"
                    }`}
                  >
                    {connectionStatus}
                  </span>
                </div>
              </div>
            </div>
          </div>
        </div>

        {/* Live IST Market Clock & Operational Mode */}
        <div className="hidden lg:flex items-center space-x-4 bg-cockpit-surface/60 border border-cockpit-border px-3 py-1.5 rounded-lg">
          <div className="flex items-center space-x-1.5 text-xs font-mono text-cockpit-text">
            <Clock className="h-3.5 w-3.5 text-cockpit-muted" />
            <span className="font-bold tracking-tight">{istTime || "--:--:--"}</span>
            <span className="text-[10px] text-cockpit-muted uppercase">IST</span>
          </div>

          <div className="h-3.5 w-px bg-cockpit-border" />

          {/* Mode Pill */}
          <div className="flex items-center space-x-1.5">
            <span className="text-[11px] text-cockpit-muted uppercase">Mode:</span>
            <span
              className={`text-xs font-mono font-semibold px-2 py-0.5 rounded border ${
                status?.mode === "LIVE"
                  ? "bg-cockpit-green/10 border-cockpit-green/40 text-cockpit-green"
                  : status?.mode === "REPLAY"
                  ? "bg-cockpit-purple/10 border-cockpit-purple/40 text-cockpit-purple"
                  : "bg-cockpit-blue/10 border-cockpit-blue/40 text-cockpit-blue"
              }`}
            >
              {status?.mode || "PAPER"}
            </span>
          </div>

          <div className="h-3.5 w-px bg-cockpit-border" />

          {/* Feeder Badge - Solely Zerodha Kite Connect with Token Expiry / Reconnect Alert */}
          {status?.token_expired ? (
            <button
              type="button"
              onClick={() => onOpenSettingsModal("broker")}
              title="Zerodha Kite daily session expired (TokenException/403). Click to open Settings & Re-Login."
              className="cursor-pointer hover:brightness-125 transition flex items-center space-x-1.5"
            >
              <AlertTriangle className="h-3.5 w-3.5 text-rose-400 animate-pulse" />
              <span className="text-xs font-mono font-bold px-2 py-0.5 rounded border bg-rose-500/20 border-rose-500/60 text-rose-300 animate-pulse">
                TOKEN EXPIRED (RE-LOGIN)
              </span>
            </button>
          ) : (
            <a
              href="/api/v1/kite/login"
              target="_blank"
              rel="noopener noreferrer"
              title="Zerodha Kite Connect WebSocket — Click to Login / Authenticate today's live session"
              className="cursor-pointer hover:brightness-125 transition flex items-center space-x-1.5"
            >
              <Radio
                className={`h-3.5 w-3.5 ${
                  status?.ticker_reconnecting ? "text-cyan-400 animate-spin" : "text-amber-400"
                }`}
              />
              <span
                className={`text-xs font-mono font-semibold px-2 py-0.5 rounded border ${
                  status?.ticker_reconnecting
                    ? "bg-cyan-500/10 border-cyan-500/40 text-cyan-300"
                    : "bg-amber-500/10 border-amber-500/40 text-amber-400"
                }`}
              >
                {status?.ticker_reconnecting
                  ? "FEED: RECONNECTING"
                  : `FEED: KITE${kiteUserId ? ` (${kiteUserId})` : ""}`}
              </span>
            </a>
          )}

          {/* 5-Milestone Pipeline Readiness Pill */}
          {status?.milestones && (
            <button
              onClick={() => onOpenSettingsModal("broker")}
              title={`Engine Pipeline Readiness: ${status.milestones.passed_count}/${status.milestones.total_count} milestones passed. Click to inspect Feeder & Broker pipeline details.`}
              className={`px-2 py-0.5 rounded border text-[11px] font-mono font-semibold transition flex items-center space-x-1.5 cursor-pointer ${
                status.milestones.passed_count === status.milestones.total_count
                  ? "bg-emerald-500/15 border-emerald-500/40 text-emerald-400 hover:bg-emerald-500/25"
                  : status.milestones.holiday
                  ? "bg-amber-500/15 border-amber-500/40 text-amber-400 hover:bg-amber-500/25"
                  : status.milestones.passed_count <= 2
                  ? "bg-rose-500/15 border-rose-500/40 text-rose-400 hover:bg-rose-500/25"
                  : "bg-cyan-500/15 border-cyan-500/40 text-cyan-400 hover:bg-cyan-500/25"
              }`}
            >
              <CheckCircle2 className="h-3 w-3" />
              <span>{status.milestones.summary_label}</span>
            </button>
          )}

          <div className="h-3.5 w-px bg-cockpit-border" />

          {/* Tier Pill */}
          <div className="flex items-center space-x-1.5">
            <Shield className="h-3.5 w-3.5 text-cockpit-blue" />
            <span className="text-xs font-mono text-cockpit-muted">
              {status?.capital_tier || "TIER_0_PAPER"}
            </span>
            {status?.enable_nifty50_scalp && (
              <span
                title="Parallel NIFTY 50 Quick Scalp (M1 VWAP Pullback) is ACTIVE"
                className="text-[10px] font-mono font-bold px-2 py-0.5 rounded bg-emerald-500/15 border border-emerald-500/40 text-emerald-300 uppercase"
              >
                SCALP: ON
              </span>
            )}
            <button
              type="button"
              onClick={() => setIsDeepLabOpen(true)}
              title="Open Single-Stock Deep Core AI Lab (5-Year Research & 10-Day Forecast)"
              className="px-2.5 py-0.5 rounded-full bg-gradient-to-r from-indigo-500/25 to-cyan-500/20 hover:from-indigo-500/40 hover:to-cyan-500/35 border border-cyan-400/50 text-cyan-200 hover:text-white transition flex items-center space-x-1.5 text-[11px] font-bold font-mono shrink-0 shadow-sm shadow-cyan-500/10"
            >
              <FlaskConical className="h-3 w-3 text-cyan-300" />
              <span>Deep Stock Lab</span>
            </button>
          </div>

          {/* Clickable Signal Funnel Counters -> Opens Trillionaire Evaluation Report Modal */}
          {status?.funnel_metrics && (
            <>
              <div className="h-3.5 w-px bg-cockpit-border" />
              <div
                className="flex items-center space-x-1 text-[11px] font-mono text-cockpit-muted"
                title="Click any stage to open Trillionaire Evaluation Report"
              >
                <button
                  type="button"
                  onClick={() => onOpenEvaluationModal?.("ALL")}
                  className="text-cockpit-blue font-semibold px-1 py-0.5 rounded hover:bg-cockpit-surface cursor-pointer transition"
                >
                  Funnel:
                </button>
                <button
                  type="button"
                  onClick={() => onOpenEvaluationModal?.("EVAL")}
                  className="px-1 py-0.5 rounded hover:bg-blue-500/15 hover:text-blue-300 cursor-pointer transition"
                >
                  {status.funnel_metrics.candles_evaluated} Eval
                </button>
                <span>→</span>
                <button
                  type="button"
                  onClick={() => onOpenEvaluationModal?.("STOCK")}
                  className="text-cyan-400 font-semibold px-1 py-0.5 rounded hover:bg-cyan-500/15 cursor-pointer transition"
                >
                  {status.funnel_metrics.passed_stock_rule} Stock
                </button>
                <span>→</span>
                <button
                  type="button"
                  onClick={() => onOpenEvaluationModal?.("SECTOR")}
                  className="text-amber-400 font-semibold px-1 py-0.5 rounded hover:bg-amber-500/15 cursor-pointer transition"
                >
                  {status.funnel_metrics.passed_sector_filter} Sector
                </button>
                <span>→</span>
                <button
                  type="button"
                  onClick={() => onOpenEvaluationModal?.("SIGNAL")}
                  className="text-cockpit-green font-bold px-1 py-0.5 rounded hover:bg-emerald-500/15 cursor-pointer transition"
                >
                  {status.funnel_metrics.signals_emitted} Sig
                </button>
              </div>
            </>
          )}
        </div>

        {/* Daily MTM PnL Telemetry */}
        <div className="flex items-center space-x-3">
          {cutoffActive && (
            <div className="hidden xl:flex items-center space-x-1.5 px-2.5 py-1 rounded bg-amber-500/15 border border-amber-500/40 text-amber-300 text-[11px] font-mono font-semibold">
              <Clock className="h-3.5 w-3.5 text-amber-400" />
              <span>NO NEW ENTRIES AFTER 14:30 IST</span>
            </div>
          )}

          <div className="text-right py-0.5 leading-tight">
            <div className="text-[10px] uppercase font-mono tracking-wider text-cockpit-muted flex items-center justify-end space-x-1 leading-normal">
              <span>Total Daily MTM</span>
              {isProfit ? (
                <TrendingUp className="h-3 w-3 text-emerald-400" />
              ) : (
                <TrendingDown className="h-3 w-3 text-rose-400" />
              )}
            </div>
            <div className="flex items-baseline justify-end space-x-2 leading-tight">
              <span
                className={`font-mono text-lg font-bold tracking-tight tabular-nums ${
                  isProfit ? "text-emerald-400" : "text-rose-400"
                }`}
              >
                {isProfit ? "+" : ""}
                ₹{totalDailyMtm.toLocaleString("en-IN", { minimumFractionDigits: 2, maximumFractionDigits: 2 })}
              </span>
              <span
                className={`text-xs font-mono font-medium tabular-nums ${
                  isProfit ? "text-emerald-400/80" : "text-rose-400/80"
                }`}
              >
                ({isProfit ? "+" : ""}
                {mtmPct.toFixed(2)}%)
              </span>
            </div>
            <div className="text-[10px] font-mono text-cockpit-muted flex items-center justify-end space-x-2 leading-normal">
              <span>
                Realized:{" "}
                <span className={`tabular-nums font-semibold ${liveRealizedPnl >= 0 ? "text-emerald-400" : "text-rose-400"}`}>
                  {liveRealizedPnl >= 0 ? "+" : ""}₹{liveRealizedPnl.toLocaleString("en-IN", { minimumFractionDigits: 2, maximumFractionDigits: 2 })}
                </span>
              </span>
              <span>•</span>
              <span>
                Unrealized:{" "}
                <span className={`tabular-nums font-semibold ${liveUnrealizedPnl >= 0 ? "text-emerald-400" : "text-rose-400"}`}>
                  {liveUnrealizedPnl >= 0 ? "+" : ""}₹{liveUnrealizedPnl.toLocaleString("en-IN", { minimumFractionDigits: 2, maximumFractionDigits: 2 })}
                </span>
              </span>
            </div>
          </div>

          {/* Circuit Breakers Badge */}
          {status?.circuit_breaker_tripped ? (
            <div className="hidden sm:flex items-center space-x-1 px-2.5 py-1 rounded bg-cockpit-red/20 border border-cockpit-red text-cockpit-red text-xs font-mono animate-pulse">
              <AlertTriangle className="h-3.5 w-3.5" />
              <span>KILL SWITCH ACTIVE</span>
            </div>
          ) : status?.profit_floor_armed ? (
            <div className="hidden sm:flex items-center space-x-1 px-2.5 py-1 rounded bg-cockpit-green/20 border border-cockpit-green text-cockpit-green text-xs font-mono">
              <Shield className="h-3.5 w-3.5" />
              <span>PROFIT FLOOR +0.6%</span>
            </div>
          ) : null}

          {/* Mobile Action Buttons (hidden on lg+ desktop where Bottom-Left Engine Controls panel handles them) */}
          <div className="flex lg:hidden items-center space-x-2">
            {/* Safe Pause / Resume Trading Toggle & Engine Start */}
            {status?.is_running ? (
              <div className="flex items-center space-x-1">
                {status?.trading_paused ? (
                  <button
                    onClick={onResumeTrading}
                    title="Resume Trading — Re-arm Strategy Scanner & Order Placement"
                    className="px-2.5 py-1.5 rounded-lg bg-emerald-500/20 hover:bg-emerald-500/30 border border-emerald-500/50 text-emerald-400 font-mono text-xs flex items-center space-x-1.5 transition"
                  >
                    <Play className="h-3.5 w-3.5 fill-current" />
                    <span className="hidden md:inline font-semibold">Resume Trading</span>
                  </button>
                ) : (
                  <button
                    onClick={onPauseTrading}
                    title="Pause Trading — Skips Entry Signals while Feeds & Ticker Stream Live"
                    className="px-2.5 py-1.5 rounded-lg bg-amber-500/20 hover:bg-amber-500/30 border border-amber-500/50 text-amber-400 font-mono text-xs flex items-center space-x-1.5 transition"
                  >
                    <Pause className="h-3.5 w-3.5 fill-current" />
                    <span className="hidden md:inline font-semibold">Pause Trading</span>
                  </button>
                )}
                <button
                  onClick={onStopEngine}
                  title="Stop Live Trading Engine"
                  className="p-1.5 rounded-lg bg-cockpit-surface hover:bg-rose-500/20 border border-cockpit-border hover:border-rose-500/40 text-cockpit-muted hover:text-rose-400 transition"
                >
                  <Square className="h-3.5 w-3.5 fill-current" />
                </button>
              </div>
            ) : (
              <button
                onClick={onStartEngine}
                title="Start Trading Engine (Warmup & Stream)"
                className="px-2.5 py-1.5 rounded-lg bg-cockpit-green/20 hover:bg-cockpit-green/30 border border-cockpit-green/50 text-cockpit-green font-mono text-xs flex items-center space-x-1.5 transition"
              >
                <Play className="h-3.5 w-3.5 fill-current" />
                <span className="hidden md:inline font-semibold">Start Engine</span>
              </button>
            )}

            {/* Settings & Credentials Modal Trigger */}
            {systemVersion?.update_available && (
              <button
                type="button"
                disabled={restartingSystem}
                onClick={handleRestartToUpdate}
                title={`New approved version ready (${systemVersion.boot_commit} -> ${systemVersion.latest_commit}). Click to Restart & Apply Live.`}
                className="px-2.5 py-1.5 rounded-lg bg-amber-500/20 hover:bg-amber-500/30 border border-amber-400/60 text-amber-200 font-mono text-xs font-semibold flex items-center space-x-1.5 transition shadow-sm shadow-amber-500/15 animate-pulse disabled:opacity-50"
              >
                <RefreshCw className={`h-3.5 w-3.5 text-amber-300 ${restartingSystem ? "animate-spin" : ""}`} />
                <span>Restart to Update</span>
              </button>
            )}

            <button
              onClick={() => onOpenSettingsModal()}
              title="Configure API Keys, Mode & Capital Tier"
              className="px-2.5 py-1.5 rounded-lg bg-cockpit-surface hover:bg-cockpit-hover border border-cockpit-border text-cockpit-text hover:text-white transition flex items-center space-x-1.5 text-xs font-medium font-mono"
            >
              <Sliders className="h-3.5 w-3.5 text-cockpit-blue" />
              <span className="hidden lg:inline">Settings & Keys</span>
            </button>

            <button
              onClick={onOpenReplayModal}
              title="Launch Historical Session Replay"
              className="p-2 rounded-lg bg-cockpit-surface hover:bg-cockpit-hover border border-cockpit-border text-cockpit-text transition flex items-center space-x-1.5 text-xs font-medium"
            >
              <Play className="h-3.5 w-3.5 text-cockpit-purple" />
              <span className="hidden md:inline">Replay</span>
            </button>

            <button
              onClick={onRefresh}
              title="Refresh Engine State"
              className="p-2 rounded-lg bg-cockpit-surface hover:bg-cockpit-hover border border-cockpit-border text-cockpit-muted hover:text-white transition"
            >
              <RefreshCw className="h-4 w-4" />
            </button>

            {/* Emergency Flatten Button */}
            <button
              onClick={() => setShowConfirmFlatten(true)}
              className="px-3 py-2 rounded-lg bg-cockpit-red/20 hover:bg-cockpit-red/30 border border-cockpit-red/60 text-cockpit-red hover:text-white transition flex items-center space-x-1.5 text-xs font-bold font-mono tracking-wider shadow-lg shadow-cockpit-red/10"
            >
              <Power className="h-4 w-4 text-cockpit-red" />
              <span>FLATTEN ALL</span>
            </button>
          </div>
        </div>
      </header>

      {/* Toast Notification */}
      {flattenToast && (
        <div className="fixed top-20 right-4 z-[70] px-4 py-2.5 rounded-lg bg-cockpit-surface border border-cockpit-borderBright text-xs font-mono text-cockpit-text shadow-xl flex items-center space-x-2 animate-bounce">
          <Activity className="h-4 w-4 text-cockpit-blue" />
          <span>{flattenToast}</span>
        </div>
      )}

      {/* Emergency Flatten Confirmation Modal */}
      {showConfirmFlatten && (
        <div className="fixed inset-0 z-[70] bg-black/80 backdrop-blur-sm flex items-center justify-center p-4">
          <div className="bg-cockpit-card border border-cockpit-red/60 rounded-xl max-w-md w-full p-6 shadow-2xl shadow-cockpit-red/20 space-y-4">
            <div className="flex items-center space-x-3 text-cockpit-red">
              <div className="h-10 w-10 rounded-full bg-cockpit-red/20 flex items-center justify-center">
                <AlertTriangle className="h-6 w-6" />
              </div>
              <div>
                <h3 className="font-bold text-lg text-white">EMERGENCY FLATTEN</h3>
                <p className="text-xs text-cockpit-muted">Confirmation Required</p>
              </div>
            </div>

            <p className="text-xs text-cockpit-text leading-relaxed">
              This action triggers an immediate market liquidation of <b>ALL open positions</b> across
              NSE equities via marketable limit orders and permanently locks the engine from generating new
              trades for the remainder of this session.
            </p>

            <div className="bg-cockpit-surface border border-cockpit-border p-3 rounded-lg text-xs font-mono space-y-1">
              <div className="flex justify-between text-cockpit-muted">
                <span>Active Positions:</span>
                <span className="text-white font-bold">{status?.open_positions_count ?? 0}</span>
              </div>
              <div className="flex justify-between text-cockpit-muted">
                <span>Current MTM:</span>
                <span className={isProfit ? "text-emerald-400" : "text-rose-400"}>
                  ₹{totalDailyMtm.toFixed(2)}
                </span>
              </div>
            </div>

            <div className="flex items-center justify-end space-x-3 pt-2">
              <button
                disabled={isFlattening}
                onClick={() => setShowConfirmFlatten(false)}
                className="px-4 py-2 text-xs font-medium text-cockpit-muted hover:text-white transition"
              >
                Cancel
              </button>
              <button
                disabled={isFlattening}
                onClick={handleConfirmFlatten}
                className="px-4 py-2 rounded-lg bg-cockpit-red hover:bg-cockpit-red/80 text-white font-bold text-xs font-mono tracking-wider transition flex items-center space-x-2"
              >
                {isFlattening ? <RefreshCw className="h-4 w-4 animate-spin" /> : <Power className="h-4 w-4" />}
                <span>CONFIRM FLATTEN</span>
              </button>
            </div>
          </div>
        </div>
      )}
      <DeepStockLabModal isOpen={isDeepLabOpen} onClose={() => setIsDeepLabOpen(false)} />
    </>
  );
};
