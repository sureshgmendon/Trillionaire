"use client";

import React, { useState, useMemo, useEffect } from "react";
import {
  Activity,
  AlertTriangle,
  Check,
  ChevronDown,
  ChevronRight,
  ListOrdered,
  Maximize2,
  Minimize2,
  Pencil,
  PieChart,
  RefreshCw,
  Search,
  ShieldCheck,
  X,
} from "lucide-react";
import { isIstCutoffWindow } from "@/lib/istTime";
import { computeOpenPositionMetrics } from "@/lib/pnl";
import { DownloadReportsControl } from "@/components/DownloadReportsControl";
import { getApiBaseUrl } from "@/hooks/useTrillionaireStream";
import {
  AnomalyAlert,
  ClosedTrade,
  ConfidenceBreakdown,
  Order,
  Position,
  RiskAlert,
  Signal,
  Tick,
} from "@/types/telemetry";

export interface PositionsAndOrdersTabsProps {
  positions: Position[];
  orders: Order[];
  closedTrades?: ClosedTrade[];
  ticks?: Record<string, Tick>;
  selectedSymbol?: string;
  onSelectSymbol?: (symbol: string) => void;
  liveRealizedPnl?: number;
  liveUnrealizedPnl?: number;
  liveDailyMtm?: number;
  onExitPosition?: (symbol: string) => Promise<{ success: boolean; message?: string }>;
  onCancelOrder?: (orderId: string) => Promise<{ success: boolean; message?: string }>;
  onModifyOrder?: (
    orderId: string,
    params: { trigger_price?: number; limit_price?: number }
  ) => Promise<{ success: boolean; message?: string }>;
  signals?: Signal[];
  anomalies?: AnomalyAlert[];
  riskAlerts?: RiskAlert[];
}

interface ReportRow {
  key: string;
  product: string;
  instrument: string;
  strategyName?: string | null;
  side: string;
  qty: number;
  avg: number;
  ltp: number;
  pnl: number;
  chgPct: number;
  isOpen: boolean;
  slPrice?: number;
  targetPrice?: number;
  exitReason?: string;
  rawExitReason?: string;
  entryReason?: string | null;
  adr?: number | null;
  initialStopLoss?: number | null;
  entryTimeIso?: string;
  exitTimeIso?: string;
  confidence?: number | null;
  confidenceBreakdown?: ConfidenceBreakdown | null;
  entryConfidence?: number | null;
  entryConfidenceBreakdown?: ConfidenceBreakdown | null;
  timeIst: string;
  sortTimeMs: number;
}

function formatStrategyPlainEnglish(strategyName?: string | null): string {
  const norm = (strategyName || "").trim().toUpperCase();
  switch (norm) {
    case "NIFTY50_SCALP":
    case "QUICK_SCALP":
      return "Quick Scalp — spotted early momentum alignment";
    case "TREND_MOMENTUM":
      return "Trend Momentum — price was trending steadily with its sector";
    case "MEAN_REVERSION":
      return "Mean Reversion — price was bouncing back from an extreme move";
    case "HIGH_RVOL_BREAKOUT":
      return "RVOL Breakout — sudden heavy volume surge";
    case "MORNING_GAP_FILL":
      return "Gap Fill — morning gap was snapping back";
    case "PAIR_TRADING":
      return "Pair Trading — twin-leg relative value divergence";
    case "DEEP_STOCK_FORECAST":
      return "Deep Stock Forecast — multi-factor AI forecast alignment";
    default:
      return norm
        ? `${norm.replace(/_/g, " ").toLowerCase().replace(/\b\w/g, (c) => c.toUpperCase())} — matched entry setup`
        : "Matched entry setup";
  }
}

function buildClosedTradeExplanation(item: ReportRow) {
  const sideLabel = item.side === "SELL" || item.qty < 0 ? "SELL" : "BUY";
  const isShort = sideLabel === "SELL";
  const entryPrice = item.avg;
  const exitPrice = item.ltp;
  const targetPrice = item.targetPrice ?? 0;
  const slPrice = item.initialStopLoss ?? item.slPrice ?? 0;

  // 1. Why entered
  const strategyText = formatStrategyPlainEnglish(item.strategyName);
  const rawConf = item.entryConfidence ?? item.confidence;
  const confPct =
    rawConf !== null && rawConf !== undefined
      ? Math.round(rawConf <= 1 ? rawConf * 100 : rawConf)
      : null;
  const cleanedEntryReason = item.entryReason
    ? item.entryReason.replace(/_/g, " ").replace(/\s+/g, " ").trim()
    : "";
  const whyEntered = [
    `Opened ${sideLabel} via ${strategyText}.`,
    confPct !== null ? `Started at ${confPct}% confidence.` : "",
    cleanedEntryReason ? `Signal note: ${cleanedEntryReason}.` : "",
  ]
    .filter(Boolean)
    .join(" ");

  // 2. Why target planned
  let whyTarget = "No fixed profit target recorded for this trade.";
  if (targetPrice > 0 && entryPrice > 0) {
    const targetDist = Math.abs(targetPrice - entryPrice);
    const targetPct = (targetDist / entryPrice) * 100;
    const isTwentyPtCap =
      Math.abs(targetDist - 20) <= 0.5 || (item.adr !== undefined && item.adr !== null && item.adr > 50 && targetDist <= 20.5);
    whyTarget = `₹${targetDist.toFixed(2)} away (${targetPct.toFixed(2)}%) — scaled to the stock's normal daily swing/breathing room so the goal stays realistic inside the day and worthwhile after charges.${
      isTwentyPtCap ? " Capped at 20 pts for big movers." : ""
    }`;
  }

  // 3. Why SL planned & actual exit
  const slDist = slPrice > 0 && entryPrice > 0 ? Math.abs(entryPrice - slPrice) : 0;
  const plannedSlText =
    slPrice > 0 && entryPrice > 0
      ? `₹${slDist.toFixed(2)} room — safety stop placed to give normal breathing room while limiting loss on a single trade.`
      : "Safety stop was managed dynamically.";

  const rawCode = (item.rawExitReason || item.exitReason || "").trim().toUpperCase();
  const exitedInPriceProfit = isShort ? exitPrice < entryPrice : exitPrice > entryPrice;
  const adverseMove = isShort ? exitPrice - entryPrice : entryPrice - exitPrice;

  let actualExitText = `Closed at ₹${exitPrice.toFixed(2)}.`;
  if (rawCode.includes("TARGET_HIT")) {
    actualExitText = "Price reached the planned profit goal.";
  } else if (rawCode.includes("PROFIT_LOCK")) {
    actualExitText = "Locked in a small profit early before price could reverse.";
  } else if (rawCode.includes("EARLY_TREND_EXIT")) {
    actualExitText = "Exited early because the trend weakened before reaching the safety stop.";
  } else if (rawCode.includes("CONFIDENCE_STOP")) {
    actualExitText = "Exited early because live confidence dropped below the safety level.";
  } else if (rawCode.includes("PARTIAL_BOOK")) {
    actualExitText = "Booked partial profit at the first milestone.";
  } else if (
    rawCode.includes("EOD") ||
    rawCode.includes("FLATTEN_ALL") ||
    rawCode.includes("SQUARE_OFF")
  ) {
    actualExitText = "Automatically closed at the end-of-day cutoff.";
  } else if (rawCode.includes("MANUAL")) {
    actualExitText = "Manually closed by the operator.";
  } else if (
    rawCode.includes("SL_HIT") ||
    rawCode.includes("STOP_LOSS") ||
    rawCode.includes("BREAKEVEN") ||
    rawCode === "SL" ||
    rawCode.startsWith("SL_") ||
    rawCode.startsWith("SL-")
  ) {
    if (exitedInPriceProfit) {
      actualExitText =
        "Safety stop moved up to protect the trade, though small fees affected final net result.";
    } else if (slDist > 0 && adverseMove >= 0 && adverseMove < slDist * 0.7) {
      actualExitText =
        "Momentum slowed and the trade manager tightened the safety stop early.";
    } else {
      actualExitText =
        "Price dropped to the safety stop, closing the trade to cap the loss.";
    }
  }

  // Timing & duration
  const entryMs = item.entryTimeIso ? new Date(item.entryTimeIso).getTime() : NaN;
  const exitMs = item.exitTimeIso ? new Date(item.exitTimeIso).getTime() : NaN;
  const durationMin =
    Number.isFinite(entryMs) && Number.isFinite(exitMs) && exitMs >= entryMs
      ? Math.max(1, Math.round((exitMs - entryMs) / 60000))
      : null;

  return {
    whyEntered,
    whyTarget,
    plannedSlText,
    actualExitText,
    durationMin,
    entryTimeStr: item.entryTimeIso ? formatIstTime(item.entryTimeIso) : item.timeIst,
    exitTimeStr: item.exitTimeIso ? formatIstTime(item.exitTimeIso) : null,
  };
}

function getStrategyBadge(strategyName?: string | null): { label: string; cls: string } | null {
  if (!strategyName) return null;
  const norm = strategyName.trim().toUpperCase();
  if (!norm) return null;
  switch (norm) {
    case "TREND_MOMENTUM":
      return { label: "TREND", cls: "bg-sky-500/20 text-sky-300 border-sky-500/40" };
    case "MEAN_REVERSION":
      return { label: "MEAN-REV", cls: "bg-violet-500/20 text-violet-300 border-violet-500/40" };
    case "HIGH_RVOL_BREAKOUT":
      return { label: "RVOL-BRK", cls: "bg-amber-500/20 text-amber-300 border-amber-500/40" };
    case "MORNING_GAP_FILL":
      return { label: "GAP-FILL", cls: "bg-teal-500/20 text-teal-300 border-teal-500/40" };
    case "NIFTY50_SCALP":
      return { label: "QUICK SCALP", cls: "bg-fuchsia-500/20 text-fuchsia-300 border-fuchsia-500/40" };
    default:
      return { label: norm.replace(/_/g, "-"), cls: "bg-slate-700/60 text-slate-200 border-slate-600/60" };
  }
}

function formatIstTime(iso?: string): string {
  if (!iso) return "--:--:--";
  const dt = new Date(iso);
  if (Number.isNaN(dt.getTime())) return "--:--:--";
  return dt.toLocaleTimeString("en-IN", {
    timeZone: "Asia/Kolkata",
    hour12: false,
    hour: "2-digit",
    minute: "2-digit",
    second: "2-digit",
  });
}

function getOrderDisplayTimestamp(ord: Order): string {
  if (ord.status === "CANCELLED") {
    return ord.cancelled_at_ist || ord.updated_at_ist || ord.created_at_ist;
  }
  if (ord.is_exit && ord.status === "FILLED") {
    return ord.executed_at_ist || ord.updated_at_ist || ord.created_at_ist;
  }
  return ord.executed_at_ist || ord.created_at_ist;
}

function getLegRole(ord: Order): { label: "EXIT" | "CANCELLED" | "ENTRY"; rank: number } {
  if (!ord.is_exit && ord.status !== "CANCELLED") {
    return { label: "ENTRY", rank: 0 };
  }
  if (ord.status === "CANCELLED") {
    return { label: "CANCELLED", rank: 1 };
  }
  return { label: "EXIT", rank: 1 };
}

interface StockExecutedGroup {
  symbol: string;
  earliestMs: number;
  totalEntryQty: number;
  weightedAvgEntry: number;
  legs: Order[];
}

function groupExecutedOrdersByStock(orders: Order[]): StockExecutedGroup[] {
  const bySymbol = new Map<string, Order[]>();
  for (const ord of orders) {
    const sym = ord.tradingsymbol || "UNKNOWN";
    const bucket = bySymbol.get(sym) || [];
    bucket.push(ord);
    bySymbol.set(sym, bucket);
  }

  const groups: StockExecutedGroup[] = [];
  for (const [symbol, rawLegs] of Array.from(bySymbol.entries())) {
    const legs = rawLegs.slice().sort((a, b) => {
      const rankDiff = getLegRole(a).rank - getLegRole(b).rank;
      if (rankDiff !== 0) return rankDiff;
      const tsA = new Date(getOrderDisplayTimestamp(a)).getTime() || 0;
      const tsB = new Date(getOrderDisplayTimestamp(b)).getTime() || 0;
      if (tsA !== tsB) return tsA - tsB;
      // Exact timestamp tie within post-entry bucket: EXIT before CANCELLED
      if (a.status === "CANCELLED" && b.status !== "CANCELLED") return 1;
      if (b.status === "CANCELLED" && a.status !== "CANCELLED") return -1;
      return 0;
    });

    const earliestMs = Math.min(
      ...legs.map((l) => new Date(l.created_at_ist).getTime() || 0)
    );
    const entryLegs = legs.filter((l) => !l.is_exit && l.status === "FILLED");
    let totalEntryQty = 0;
    let totalNotional = 0;
    for (const el of entryLegs) {
      const q = el.filled_quantity || el.quantity || 0;
      const p = el.average_fill_price ?? el.limit_price ?? 0;
      totalEntryQty += q;
      totalNotional += q * p;
    }
    const weightedAvgEntry = totalEntryQty > 0 ? totalNotional / totalEntryQty : 0;

    groups.push({
      symbol,
      earliestMs,
      totalEntryQty,
      weightedAvgEntry,
      legs,
    });
  }

  // Order stock blocks by each stock's earliest order timestamp ascending
  return groups.sort((a, b) => a.earliestMs - b.earliestMs);
}

function resolveExitReasonLabel(rawReason?: string | null, netPnl?: number | null): string {
  const reason = (rawReason || "").trim();
  if (!reason) return "";
  const upper = reason.toUpperCase();
  if (upper === "PROFIT_LOCK" || upper.includes("PROFIT_LOCK")) {
    return "PROFIT_LOCK";
  }
  const isStopLossExit =
    upper.includes("SL_HIT") ||
    upper.includes("STOP_LOSS") ||
    upper.includes("BREAKEVEN") ||
    upper === "SL" ||
    upper === "SL-L" ||
    upper === "SL-M" ||
    upper.startsWith("SL_") ||
    upper.startsWith("SL-");
  if (isStopLossExit) {
    return netPnl !== undefined && netPnl !== null && netPnl > 0 ? "PROFIT_LOCK" : "SL_HIT";
  }
  return reason;
}

function getExitReasonBadgeClass(reason: string): string {
  switch (reason) {
    case "TARGET_HIT":
    case "PROFIT_LOCK":
      return "bg-emerald-500/20 text-emerald-300 border-emerald-500/40";
    case "PARTIAL_BOOK_1R":
      return "bg-teal-500/20 text-teal-300 border-teal-500/40";
    case "SL_HIT":
      return "bg-rose-500/20 text-rose-300 border-rose-500/40";
    case "FLATTEN_ALL":
      return "bg-amber-500/20 text-amber-300 border-amber-500/40";
    case "MANUAL_EXIT":
      return "bg-cyan-500/20 text-cyan-300 border-cyan-500/40";
    case "EOD_SQUARE_OFF":
      return "bg-indigo-500/20 text-indigo-300 border-indigo-500/40";
    default:
      return "bg-slate-700/40 text-slate-300 border-slate-600/40";
  }
}

const ConfidencePill: React.FC<{
  id: string;
  confidence?: number | null;
  entryConfidence?: number | null;
  isLivePosition?: boolean;
  breakdown?: ConfidenceBreakdown | null;
  openPopoverId: string | null;
  setOpenPopoverId: React.Dispatch<React.SetStateAction<string | null>>;
}> = ({
  id,
  confidence,
  entryConfidence,
  isLivePosition = false,
  breakdown,
  openPopoverId,
  setOpenPopoverId,
}) => {
  const liveRaw = confidence ?? entryConfidence;
  if (liveRaw === undefined || liveRaw === null) return null;
  const entryRaw = entryConfidence ?? liveRaw;
  const livePct = Math.round(liveRaw <= 1 ? liveRaw * 100 : liveRaw);
  const entryPct = Math.round(entryRaw <= 1 ? entryRaw * 100 : entryRaw);
  const liveTier = livePct >= 80 ? "HIGH" : livePct >= 50 ? "STD" : "WEAK";
  const isHigh = liveTier === "HIGH";
  const isWeak = liveTier === "WEAK";
  const isOpen = openPopoverId === id;
  const showDual = entryPct !== livePct;
  const pillLabel = showDual
    ? isLivePosition
      ? `Entry ${entryPct}% → Live ${livePct}%`
      : `Entry ${entryPct}% → ${livePct}%`
    : `${livePct}% ${liveTier}`;

  return (
    <span
      data-conf-popover-id={id}
      className="relative inline-flex items-center"
    >
      <button
        type="button"
        aria-expanded={isOpen}
        aria-haspopup="dialog"
        onClick={(e) => {
          e.stopPropagation();
          setOpenPopoverId((prev) => (prev === id ? null : id));
        }}
        title="Tap or click to inspect 5-factor conviction breakdown"
        className={`px-1.5 py-0.2 rounded text-[9px] font-bold tracking-tight border transition cursor-pointer touch-manipulation ${
          isHigh
            ? "bg-emerald-500/20 text-emerald-300 border-emerald-500/40"
            : isWeak
            ? "bg-rose-500/20 text-amber-300 border-rose-500/40"
            : "bg-cyan-500/20 text-cyan-300 border-cyan-500/40"
        } ${isOpen ? "ring-1 ring-white/40" : ""}`}
      >
        {pillLabel}
      </button>

      {isOpen && (
        <div
          role="dialog"
          aria-label="Conviction Breakdown"
          onClick={(e) => e.stopPropagation()}
          onPointerDown={(e) => e.stopPropagation()}
          onTouchStart={(e) => e.stopPropagation()}
          className="absolute left-0 top-full mt-1.5 z-50 w-64 rounded-lg bg-slate-950 border border-slate-700 shadow-2xl p-2.5 text-[10px] font-mono text-slate-200 whitespace-normal"
        >
          <div className="flex items-center justify-between gap-2 border-b border-slate-800 pb-1.5 mb-1.5">
            <div className="flex flex-col min-w-0">
              <div className="flex items-center space-x-2">
                <span className="text-[9px] text-slate-400 uppercase">Entry Score:</span>
                <span className="font-bold text-white">{entryPct}%</span>
                <span className="text-slate-600">|</span>
                <span className="text-[9px] text-slate-400 uppercase">Live Score:</span>
                <span
                  className={`font-bold ${
                    isHigh ? "text-emerald-300" : isWeak ? "text-amber-300" : "text-cyan-300"
                  }`}
                >
                  {livePct}% {liveTier}
                </span>
              </div>
            </div>
            <button
              type="button"
              aria-label="Close confidence breakdown"
              onClick={(e) => {
                e.stopPropagation();
                setOpenPopoverId(null);
              }}
              className="p-1 -mr-1 rounded text-slate-400 hover:text-white hover:bg-slate-800 transition touch-manipulation flex-shrink-0"
            >
              <X className="h-3.5 w-3.5" />
            </button>
          </div>
          {breakdown && Array.isArray(breakdown.clues) && breakdown.clues.length > 0 ? (
            <div className="space-y-1 text-[10px] max-h-56 overflow-y-auto pr-1">
              {breakdown.clues.map((c) => (
                <div key={c.id} className="flex justify-between gap-2">
                  <span className={c.enabled ? "text-slate-300 truncate" : "text-slate-600 line-through truncate"}>
                    {c.label}
                  </span>
                  <span className={c.awarded && c.awarded > 0 ? "text-emerald-300 font-semibold shrink-0" : "text-slate-500 shrink-0"}>
                    +{c.awarded ?? 0}/{c.points}
                  </span>
                </div>
              ))}
            </div>
          ) : breakdown ? (
            <div className="space-y-1 text-[10px]">
              <div className="flex justify-between">
                <span className="text-slate-400">Base (30m+1H MACD)</span>
                <span className="text-white font-semibold">+{breakdown.base ?? 50}%</span>
              </div>
              <div className="flex justify-between">
                <span className="text-slate-400">EMA 20 Slope (3-bar)</span>
                <span className="text-emerald-300">+{breakdown.ema20_slope ?? 0}%</span>
              </div>
              <div className="flex justify-between">
                <span className="text-slate-400">EMA 20 vs CPR</span>
                <span className="text-emerald-300">+{breakdown.ema20_cpr ?? 0}%</span>
              </div>
              <div className="flex justify-between">
                <span className="text-slate-400">EMA 200 Alignment</span>
                <span className="text-emerald-300">+{breakdown.ema200_align ?? 0}%</span>
              </div>
              <div className="flex justify-between">
                <span className="text-slate-400">CPR Width</span>
                <span className="text-emerald-300">+{breakdown.cpr_width ?? 0}%</span>
              </div>
              <div className="flex justify-between">
                <span className="text-slate-400">RVOL & Sector</span>
                <span className="text-emerald-300">+{breakdown.volume_sector ?? 0}%</span>
              </div>
            </div>
          ) : (
            <div className="text-slate-400 text-[10px]">
              Entry {entryPct}% → Live {livePct}% ({isHigh ? "Full target runner enabled" : isWeak ? "Weakened — standard protections active" : "Standard 1R partial + trailing"}).
            </div>
          )}
        </div>
      )}
    </span>
  );
};

export const PositionsAndOrdersTabs: React.FC<PositionsAndOrdersTabsProps> = ({
  positions = [],
  orders = [],
  closedTrades = [],
  ticks = {},
  selectedSymbol,
  onSelectSymbol,
  liveRealizedPnl: propRealizedPnl,
  liveUnrealizedPnl: propUnrealizedPnl,
  liveDailyMtm: propDailyMtm,
  onExitPosition,
  onCancelOrder,
  onModifyOrder,
}) => {
  const [activeTab, setActiveTab] = useState<"OPEN" | "EXECUTED" | "REPORT" | "RULE_AUDIT">("OPEN");
  const [executedSearch, setExecutedSearch] = useState("");
  const [hideAutoCancelledOco, setHideAutoCancelledOco] = useState(true);
  const [reportSearch, setReportSearch] = useState("");
  const [ruleAuditData, setRuleAuditData] = useState<{
    summary: { total_rules: number; passing_rules?: number; passed: number; failed: number };
    rules: Array<{
      rule_id: string;
      code: string;
      name?: string;
      display_code?: string;
      legacy_code?: string | null;
      category: string;
      title: string;
      description: string;
      status: "PASS" | "FAIL";
      violation_count: number;
      last_violation?: string | null;
      last_violation_ist?: string | null;
    }>;
    violations: Array<{
      id: string;
      timestamp_ist: string;
      rule_id: string;
      severity: string;
      symbol: string;
      message: string;
    }>;
  } | null>(null);
  const [loadingAudit, setLoadingAudit] = useState(false);
  const [collapsedStocks, setCollapsedStocks] = useState<Record<string, boolean>>({});
  const [exitingSymbols, setExitingSymbols] = useState<Record<string, boolean>>({});
  const [cancellingOrders, setCancellingOrders] = useState<Record<string, boolean>>({});
  const [editingOrderId, setEditingOrderId] = useState<string | null>(null);
  const [editPriceInput, setEditPriceInput] = useState<string>("");
  const [modifyingOrders, setModifyingOrders] = useState<Record<string, boolean>>({});
  const [openConfPopoverId, setOpenConfPopoverId] = useState<string | null>(null);
  const [expandedClosedTradeId, setExpandedClosedTradeId] = useState<string | null>(null);
  const [isExpanded, setIsExpanded] = useState(false);
  const [istCutoffActive, setIstCutoffActive] = useState(false);

  useEffect(() => {
    const sync = () => setIstCutoffActive(isIstCutoffWindow());
    sync();
    const timer = setInterval(sync, 15000);
    return () => clearInterval(timer);
  }, []);

  const fetchRuleAudit = React.useCallback(async () => {
    setLoadingAudit(true);
    try {
      const res = await fetch(`${getApiBaseUrl()}/api/v1/watchdog/violations?limit=150`);
      if (res.ok) {
        const data = await res.json();
        const rawRules = Array.isArray(data.rules) ? data.rules : [];
        const uniqueRulesMap = new Map<string, (typeof rawRules)[number]>();
        for (const r of rawRules) {
          const rid = String(r?.rule_id || r?.code || r?.name || "").trim();
          if (rid && !uniqueRulesMap.has(rid)) {
            uniqueRulesMap.set(rid, r);
          }
        }
        const uniqueRules = Array.from(uniqueRulesMap.values());
        setRuleAuditData({
          summary: data.summary || {
            total_rules: uniqueRules.length,
            passing_rules: uniqueRules.length,
            passed: uniqueRules.length,
            failed: 0,
          },
          rules: uniqueRules,
          violations: Array.isArray(data.violations) ? data.violations : [],
        });
      }
    } catch {
      // ignore transient network errors
    } finally {
      setLoadingAudit(false);
    }
  }, []);

  useEffect(() => {
    fetchRuleAudit();
    const timer = setInterval(fetchRuleAudit, 15000);
    return () => clearInterval(timer);
  }, [fetchRuleAudit, activeTab]);

  useEffect(() => {
    if (!openConfPopoverId) return;

    const handleOutsideEvent = (e: Event) => {
      const target = e.target;
      if (target instanceof Element) {
        const container = target.closest("[data-conf-popover-id]");
        if (container && container.getAttribute("data-conf-popover-id") === openConfPopoverId) {
          return;
        }
      }
      setOpenConfPopoverId(null);
    };

    const handleEscape = (e: KeyboardEvent) => {
      if (e.key === "Escape") {
        setOpenConfPopoverId(null);
      }
    };

    document.addEventListener("pointerdown", handleOutsideEvent, true);
    document.addEventListener("touchstart", handleOutsideEvent, true);
    document.addEventListener("mousedown", handleOutsideEvent, true);
    document.addEventListener("keydown", handleEscape, true);
    return () => {
      document.removeEventListener("pointerdown", handleOutsideEvent, true);
      document.removeEventListener("touchstart", handleOutsideEvent, true);
      document.removeEventListener("mousedown", handleOutsideEvent, true);
      document.removeEventListener("keydown", handleEscape, true);
    };
  }, [openConfPopoverId]);

  useEffect(() => {
    if (!isExpanded) return;
    const handleKeyDown = (e: KeyboardEvent) => {
      if (e.key === "Escape") {
        if (openConfPopoverId) return;
        setIsExpanded(false);
      }
    };
    window.addEventListener("keydown", handleKeyDown);
    return () => window.removeEventListener("keydown", handleKeyDown);
  }, [isExpanded, openConfPopoverId]);

  // ---------------------------------------------------------------------------
  // Tab 1: OPEN (Pending Orders Only: OPEN, TRIGGER PENDING, PENDING_NEW)
  // ---------------------------------------------------------------------------
  const pendingOrders = useMemo(() => {
    return orders
      .filter(
        (o) =>
          o.status === "OPEN" ||
          o.status === "TRIGGER PENDING" ||
          o.status === "PENDING_NEW"
      )
      .slice()
      .sort(
        (a, b) =>
          new Date(b.created_at_ist).getTime() - new Date(a.created_at_ist).getTime()
      );
  }, [orders]);

  const handleCancelOrder = async (orderId: string) => {
    if (!onCancelOrder) return;
    setCancellingOrders((prev) => ({ ...prev, [orderId]: true }));
    try {
      await onCancelOrder(orderId);
    } finally {
      setCancellingOrders((prev) => ({ ...prev, [orderId]: false }));
    }
  };

  const handleSaveModifyOrder = async (ord: Order) => {
    if (!onModifyOrder) return;
    const parsed = parseFloat(editPriceInput);
    if (Number.isNaN(parsed) || parsed <= 0) return;
    setModifyingOrders((prev) => ({ ...prev, [ord.order_id]: true }));
    try {
      const isTrigger = ord.order_type === "SL_LIMIT" || ord.status === "TRIGGER PENDING";
      await onModifyOrder(
        ord.order_id,
        isTrigger ? { trigger_price: parsed } : { limit_price: parsed }
      );
      setEditingOrderId(null);
      setEditPriceInput("");
    } finally {
      setModifyingOrders((prev) => ({ ...prev, [ord.order_id]: false }));
    }
  };

  // ---------------------------------------------------------------------------
  // Tab 2: EXECUTED (Grouped 3-Leg Trade Pairs: Exit + Cancelled + Entry)
  // ---------------------------------------------------------------------------
  const executedOrders = useMemo(() => {
    return orders
      .filter(
        (o) =>
          o.status === "FILLED" ||
          o.status === "CANCELLED" ||
          o.status === "REJECTED"
      )
      .slice()
      .sort(
        (a, b) =>
          new Date(b.created_at_ist).getTime() - new Date(a.created_at_ist).getTime()
      );
  }, [orders]);

  const filteredExecutedOrders = useMemo(() => {
    let base = executedOrders;
    if (hideAutoCancelledOco) {
      base = base.filter((o) => !(o.status === "CANCELLED" && o.is_exit));
    }
    if (!executedSearch.trim()) return base;
    const q = executedSearch.toLowerCase().trim();
    return base.filter(
      (o) =>
        o.tradingsymbol.toLowerCase().includes(q) ||
        o.side.toLowerCase().includes(q) ||
        o.product.toLowerCase().includes(q) ||
        o.status.toLowerCase().includes(q) ||
        (o.exit_reason && o.exit_reason.toLowerCase().includes(q)) ||
        (o.rejection_reason && o.rejection_reason.toLowerCase().includes(q))
    );
  }, [executedOrders, executedSearch, hideAutoCancelledOco]);

  const groupedExecutedTrades = useMemo(
    () => groupExecutedOrdersByStock(filteredExecutedOrders),
    [filteredExecutedOrders]
  );

  // ---------------------------------------------------------------------------
  // Tab 3: P&L REPORT (Live Running Positions + Immutable Closed Trades Ledger)
  // ---------------------------------------------------------------------------
  const handleExitPosition = async (symbol: string) => {
    if (!onExitPosition) return;
    setExitingSymbols((prev) => ({ ...prev, [symbol]: true }));
    try {
      await onExitPosition(symbol);
    } finally {
      setExitingSymbols((prev) => ({ ...prev, [symbol]: false }));
    }
  };

  const reportItems: ReportRow[] = useMemo(() => {
    const rows: ReportRow[] = [];
    const filledEntryByOrderId = new Map<string, Order>();
    const filledEntryBySymbol = new Map<string, Order>();
    for (const o of orders) {
      if (!o.is_exit && o.status === "FILLED") {
        filledEntryByOrderId.set(o.order_id, o);
        if (o.trade_group_id) filledEntryByOrderId.set(o.trade_group_id, o);
        if (!filledEntryBySymbol.has(o.tradingsymbol)) {
          filledEntryBySymbol.set(o.tradingsymbol, o);
        }
      }
    }

    // 1. Live running open positions (Qty != 0) updated dynamically on every tick
    for (const pos of positions) {
      if (Math.abs(pos.quantity ?? 0) === 0) continue;
      const metrics = computeOpenPositionMetrics(pos, ticks);
      const matchedEntry =
        (pos.entry_order_id ? filledEntryByOrderId.get(pos.entry_order_id) : undefined) ||
        filledEntryBySymbol.get(metrics.sym);
      const timeIso = pos.entry_time || matchedEntry?.created_at_ist;

      rows.push({
        key: `open-${metrics.sym}`,
        product: "MIS",
        instrument: metrics.sym,
        strategyName: pos.strategy_name,
        side: pos.side,
        qty: metrics.netQty,
        avg: metrics.avgPrice,
        ltp: metrics.liveLtp,
        pnl: metrics.unrealizedPnl,
        chgPct: metrics.pctChange,
        isOpen: true,
        slPrice: pos.stop_loss,
        targetPrice: pos.target_price,
        confidence: pos.confidence ?? matchedEntry?.confidence ?? null,
        confidenceBreakdown: pos.confidence_breakdown ?? matchedEntry?.confidence_breakdown ?? null,
        entryConfidence: pos.entry_confidence ?? matchedEntry?.entry_confidence ?? matchedEntry?.confidence ?? pos.confidence ?? null,
        entryConfidenceBreakdown: pos.entry_confidence_breakdown ?? matchedEntry?.entry_confidence_breakdown ?? null,
        timeIst: formatIstTime(timeIso),
        sortTimeMs: timeIso ? new Date(timeIso).getTime() : Date.now(),
      });
    }

    // 2. Closed trades ledger with actual executed quantity sorted newest exit first
    const sortedClosed = closedTrades
      .slice()
      .sort((a, b) => new Date(b.exit_time).getTime() - new Date(a.exit_time).getTime());

    for (const ct of sortedClosed) {
      const closedPnl = (ct as any).net_pnl ?? (ct as any).pnl ?? ct.realized_pnl ?? 0;
      const rawQty = Math.abs(ct.filled_qty || (ct as any).quantity || 0);
      const signedQty = ct.side === "SELL" ? -rawQty : rawQty;
      const matchedEntry =
        filledEntryByOrderId.get(ct.order_id) || filledEntryBySymbol.get(ct.symbol);
      const timeIso = ct.entry_time || matchedEntry?.created_at_ist || ct.exit_time;
      const displayReason = resolveExitReasonLabel(ct.exit_reason, closedPnl);
      rows.push({
        key: `closed-${ct.order_id}-${ct.exit_time}`,
        product: ct.product || "MIS",
        instrument: ct.symbol,
        strategyName: ct.strategy_name,
        side: ct.side,
        qty: signedQty,
        avg: Math.round(ct.entry_price * 100) / 100,
        ltp: Math.round(ct.actual_exit_price * 100) / 100,
        pnl: Math.round(closedPnl * 100) / 100,
        chgPct: Math.round(ct.pnl_pct * 100) / 100,
        isOpen: false,
        slPrice: ct.sl_price,
        targetPrice: ct.target_price,
        exitReason: displayReason,
        rawExitReason: ct.exit_reason,
        entryReason: (ct as any).entry_reason ?? (matchedEntry as any)?.entry_reason ?? null,
        adr: (ct as any).adr ?? null,
        initialStopLoss: (ct as any).initial_stop_loss ?? ct.sl_price,
        entryTimeIso: ct.entry_time || matchedEntry?.created_at_ist,
        exitTimeIso: ct.exit_time,
        confidence: ct.confidence ?? matchedEntry?.confidence ?? null,
        confidenceBreakdown: ct.confidence_breakdown ?? matchedEntry?.confidence_breakdown ?? null,
        entryConfidence: ct.entry_confidence ?? matchedEntry?.entry_confidence ?? matchedEntry?.confidence ?? ct.confidence ?? null,
        entryConfidenceBreakdown: ct.entry_confidence_breakdown ?? matchedEntry?.entry_confidence_breakdown ?? null,
        timeIst: formatIstTime(timeIso),
        sortTimeMs: new Date(ct.exit_time).getTime(),
      });
    }

    return rows;
  }, [positions, closedTrades, ticks, orders]);

  const filteredReportItems = useMemo(() => {
    if (!reportSearch.trim()) return reportItems;
    const q = reportSearch.toLowerCase().trim();
    return reportItems.filter(
      (item) =>
        item.instrument.toLowerCase().includes(q) ||
        item.product.toLowerCase().includes(q) ||
        (item.strategyName && item.strategyName.toLowerCase().includes(q)) ||
        (item.exitReason && item.exitReason.toLowerCase().includes(q))
    );
  }, [reportItems, reportSearch]);

  const openReportItems = useMemo(
    () => filteredReportItems.filter((i) => i.isOpen),
    [filteredReportItems]
  );

  const closedReportItems = useMemo(
    () => filteredReportItems.filter((i) => !i.isOpen),
    [filteredReportItems]
  );

  const totalReportRealized = useMemo(() => {
    if (!reportSearch.trim() && propRealizedPnl !== undefined) {
      return propRealizedPnl;
    }
    return (
      Math.round(
        filteredReportItems
          .filter((i) => !i.isOpen)
          .reduce((acc, item) => acc + item.pnl, 0) * 100
      ) / 100
    );
  }, [filteredReportItems, reportSearch, propRealizedPnl]);

  const totalReportUnrealized = useMemo(() => {
    if (!reportSearch.trim() && propUnrealizedPnl !== undefined) {
      return propUnrealizedPnl;
    }
    return (
      Math.round(
        filteredReportItems
          .filter((i) => i.isOpen)
          .reduce((acc, item) => acc + item.pnl, 0) * 100
      ) / 100
    );
  }, [filteredReportItems, reportSearch, propUnrealizedPnl]);

  const totalReportPnl = useMemo(() => {
    if (!reportSearch.trim() && propDailyMtm !== undefined) {
      return propDailyMtm;
    }
    return (
      Math.round(filteredReportItems.reduce((acc, item) => acc + item.pnl, 0) * 100) /
      100
    );
  }, [filteredReportItems, reportSearch, propDailyMtm]);

  const maxAbsPnl = useMemo(() => {
    if (reportItems.length === 0) return 1;
    return Math.max(...reportItems.map((i) => Math.abs(i.pnl)), 1);
  }, [reportItems]);

  const dedupedAuditRules = useMemo(() => {
    const raw = ruleAuditData?.rules ?? [];
    const byRuleId = new Map<string, (typeof raw)[number]>();
    for (const r of raw) {
      const ruleId = String(r.rule_id || r.code || r.name || "").trim();
      if (ruleId && !byRuleId.has(ruleId)) {
        byRuleId.set(ruleId, r);
      }
    }
    return Array.from(byRuleId.values());
  }, [ruleAuditData]);

  const groupedAuditCategories = useMemo(() => {
    const preferredOrder = [
      "Base Bible",
      "Conviction & Sizing",
      "SL & Profit Protection",
      "Sector & Risk Guard",
      "Sentinel & Filters",
      "Execution & Discipline",
    ];
    const buckets = new Map<string, { label: string; items: typeof dedupedAuditRules }>();
    for (const cat of preferredOrder) {
      buckets.set(cat.toUpperCase(), { label: cat, items: [] });
    }
    for (const rule of dedupedAuditRules) {
      const rawLabel = (rule.category || "General").trim() || "General";
      const catKey = rawLabel.toUpperCase();
      if (!buckets.has(catKey)) {
        buckets.set(catKey, { label: rawLabel, items: [] });
      }
      buckets.get(catKey)!.items.push(rule);
    }
    const dedupedCategories = new Map<
      string,
      { category: string; items: typeof dedupedAuditRules; passing: number; total: number }
    >();
    for (const [catKey, { label, items }] of Array.from(buckets.entries())) {
      if (items.length === 0 || dedupedCategories.has(catKey)) continue;
      const passing = items.filter((r) => r.status === "PASS").length;
      dedupedCategories.set(catKey, {
        category: label,
        items,
        passing,
        total: items.length,
      });
    }
    return Array.from(dedupedCategories.values());
  }, [dedupedAuditRules]);

  const auditTotalCount =
    dedupedAuditRules.length > 0 ? dedupedAuditRules.length : (ruleAuditData?.summary?.total_rules ?? 30);
  const auditPassingCount =
    dedupedAuditRules.length > 0
      ? dedupedAuditRules.filter((r) => r.status === "PASS").length
      : (ruleAuditData?.summary?.passing_rules ?? ruleAuditData?.summary?.passed ?? auditTotalCount);
  const auditFailedCount = Math.max(0, auditTotalCount - auditPassingCount);

  const dedupedAuditViolations = useMemo(() => {
    const raw = ruleAuditData?.violations ?? [];
    const seen = new Set<string>();
    const out: typeof raw = [];
    for (const v of raw) {
      const key = `${v.timestamp_ist}|${v.rule_id}|${v.symbol}`;
      if (!seen.has(key)) {
        seen.add(key);
        out.push(v);
      }
    }
    return out;
  }, [ruleAuditData]);

  return (
    <div
      className={
        isExpanded
          ? "fixed inset-x-0 bottom-0 top-[62px] h-[calc(100vh-62px)] max-h-[calc(100vh-62px)] z-50 flex flex-col overflow-hidden bg-slate-950 p-4 select-none"
          : "h-full flex flex-col bg-cockpit-card rounded-xl border border-cockpit-border overflow-hidden select-none"
      }
    >
      {/* Zerodha Kite-Style 3-Tab Header Navigation */}
      <div className="h-11 shrink-0 border-b border-cockpit-border px-3 flex items-center justify-between gap-2">
        <div className="flex items-center space-x-1">
          {/* Tab 1: Open ({pendingCount}) */}
          <button
            type="button"
            onClick={() => setActiveTab("OPEN")}
            className={`px-3 py-1.5 rounded-lg text-xs font-mono font-medium flex items-center space-x-1.5 transition ${
              activeTab === "OPEN"
                ? "bg-cockpit-surface text-white border border-cockpit-borderBright shadow-sm"
                : "text-cockpit-muted hover:text-white"
            }`}
          >
            <Activity className="h-3.5 w-3.5 text-blue-400" />
            <span>Open ({pendingOrders.length})</span>
          </button>

          {/* Tab 2: Executed ({executedCount}) */}
          <button
            type="button"
            onClick={() => setActiveTab("EXECUTED")}
            className={`px-3 py-1.5 rounded-lg text-xs font-mono font-medium flex items-center space-x-1.5 transition ${
              activeTab === "EXECUTED"
                ? "bg-cockpit-surface text-white border border-cockpit-borderBright shadow-sm"
                : "text-cockpit-muted hover:text-white"
            }`}
          >
            <ListOrdered className="h-3.5 w-3.5 text-purple-400" />
            <span>Executed ({executedOrders.length})</span>
          </button>

          {/* Tab 3: P&L Report ({totalPositionsCount}) */}
          <button
            type="button"
            onClick={() => setActiveTab("REPORT")}
            className={`px-3 py-1.5 rounded-lg text-xs font-mono font-medium flex items-center space-x-1.5 transition ${
              activeTab === "REPORT"
                ? "bg-cockpit-surface text-white border border-cockpit-borderBright shadow-sm"
                : "text-cockpit-muted hover:text-white"
            }`}
          >
            <PieChart className="h-3.5 w-3.5 text-emerald-400" />
            <span>P&amp;L Report ({reportItems.length})</span>
          </button>

          {/* Tab 4: Rule Audit (Schema-Driven Master Rules) */}
          <button
            type="button"
            onClick={() => setActiveTab("RULE_AUDIT")}
            className={`px-3 py-1.5 rounded-lg text-xs font-mono font-medium flex items-center space-x-1.5 transition ${
              activeTab === "RULE_AUDIT"
                ? "bg-cockpit-surface text-white border border-cockpit-borderBright shadow-sm"
                : "text-cockpit-muted hover:text-white"
            }`}
          >
            <ShieldCheck
              className={`h-3.5 w-3.5 ${
                auditFailedCount > 0 ? "text-rose-400" : "text-cyan-400"
              }`}
            />
            <span>
              Rule Audit ({auditPassingCount}/{auditTotalCount})
            </span>
          </button>
        </div>

        {/* Search, XLSX Reports & Full-Screen Expand Controls */}
        <div className="flex items-center space-x-2">
          {activeTab === "EXECUTED" && (
            <>
              <button
                type="button"
                onClick={() => setHideAutoCancelledOco((v) => !v)}
                aria-pressed={hideAutoCancelledOco}
                title="Hide routine auto-cancelled OCO stop-loss/target exit legs"
                className={`px-2 py-0.5 rounded text-[10px] font-mono font-semibold border transition ${
                  hideAutoCancelledOco
                    ? "bg-emerald-500/15 text-emerald-300 border-emerald-500/40"
                    : "bg-cockpit-surface text-cockpit-muted border-cockpit-border hover:text-white"
                }`}
              >
                {hideAutoCancelledOco ? "Hide Auto-Cancelled OCO: ON" : "Hide Auto-Cancelled OCO: OFF"}
              </button>
              <div className="relative">
              <Search className="h-3 w-3 absolute left-2 top-2 text-cockpit-muted" />
              <input
                type="text"
                placeholder="Search executed..."
                value={executedSearch}
                onChange={(e) => setExecutedSearch(e.target.value)}
                className="pl-7 pr-6 py-0.5 text-xs bg-cockpit-surface border border-cockpit-border rounded text-white placeholder-cockpit-muted/60 focus:outline-none focus:border-cockpit-borderBright w-36 sm:w-44"
              />
              {executedSearch && (
                <button
                  type="button"
                  onClick={() => setExecutedSearch("")}
                  className="absolute right-1.5 top-1.5 text-cockpit-muted hover:text-white"
                >
                  <X className="h-3 w-3" />
                </button>
              )}
            </div>
            </>
          )}

          {activeTab === "REPORT" && (
            <>
              <div className="relative">
                <Search className="h-3 w-3 absolute left-2 top-2 text-cockpit-muted" />
                <input
                  type="text"
                  placeholder="Search P&L..."
                  value={reportSearch}
                  onChange={(e) => setReportSearch(e.target.value)}
                  className="pl-7 pr-6 py-0.5 text-xs bg-cockpit-surface border border-cockpit-border rounded text-white placeholder-cockpit-muted/60 focus:outline-none focus:border-cockpit-borderBright w-28 sm:w-36"
                />
                {reportSearch && (
                  <button
                    type="button"
                    onClick={() => setReportSearch("")}
                    className="absolute right-1.5 top-1.5 text-cockpit-muted hover:text-white"
                  >
                    <X className="h-3 w-3" />
                  </button>
                )}
              </div>
              <div className="hidden xl:block">
                <DownloadReportsControl compact />
              </div>
            </>
          )}

          <button
            type="button"
            onClick={() => setIsExpanded((prev) => !prev)}
            title={isExpanded ? "Exit Full-Screen View (Esc)" : "Expand Full-Screen View"}
            className="px-2 py-1 rounded bg-cockpit-surface hover:bg-cockpit-hover border border-cockpit-border text-cockpit-muted hover:text-white text-xs font-mono flex items-center space-x-1 transition"
          >
            {isExpanded ? (
              <>
                <Minimize2 className="h-3.5 w-3.5 text-cyan-400" />
                <span>Close (Esc)</span>
              </>
            ) : (
              <>
                <Maximize2 className="h-3.5 w-3.5 text-cyan-400" />
                <span className="hidden sm:inline">Expand</span>
              </>
            )}
          </button>
        </div>
      </div>

      {/* TAB 1: OPEN / PENDING ORDERS ONLY */}
      {activeTab === "OPEN" && (
        <div className="flex-1 min-h-0 overflow-y-auto">
          {pendingOrders.length === 0 ? (
            <div className="h-full flex flex-col items-center justify-center text-cockpit-muted text-xs font-mono space-y-1 px-4 text-center">
              <Activity className="h-6 w-6 text-cockpit-muted/40 mb-1" />
              <span>
                {istCutoffActive
                  ? "No new intraday entries after 14:30 IST (auto square-off at 15:10 IST)"
                  : "No open or trigger-pending orders."}
              </span>
              <span className="text-[10px]">
                Active filled positions are tracked live under P&L Report.
              </span>
            </div>
          ) : (
            <table className="w-full text-left text-xs font-mono">
              <thead className="sticky top-0 z-10 bg-slate-950/95 backdrop-blur border-b border-cockpit-border text-[10px] text-cockpit-muted uppercase">
                <tr>
                  <th className="py-2 px-3">Time</th>
                  <th className="py-2 px-2">Type</th>
                  <th className="py-2 px-3">Instrument</th>
                  <th className="py-2 px-2">Product</th>
                  <th className="py-2 px-2 text-right">Qty.</th>
                  <th className="py-2 px-2 text-right">LTP</th>
                  <th className="py-2 px-2 text-right">Price</th>
                  <th className="py-2 px-3 text-right">Status</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-cockpit-border/40">
                {pendingOrders.map((ord) => {
                  const sym = ord.tradingsymbol;
                  const isBuy = ord.side === "BUY";
                  const liveLtp = ticks[sym]?.ltp ?? ord.limit_price ?? ord.trigger_price ?? 0;
                  const displayPrice = ord.trigger_price ?? ord.limit_price ?? 0;
                  const isTriggerPending = ord.status === "TRIGGER PENDING";
                  const isTpPending = !!ord.is_exit && ord.order_type === "LIMIT" && ord.status === "OPEN";
                  const isCancelling = !!cancellingOrders[ord.order_id];
                  const isModifying = !!modifyingOrders[ord.order_id];
                  const isEditingThis = editingOrderId === ord.order_id;
                  const statusLabel = isTpPending ? "LIMIT PENDING" : ord.status;

                  const isSelected = selectedSymbol === sym;

                  return (
                    <tr
                      key={`pending-${ord.order_id}`}
                      onClick={() => onSelectSymbol?.(sym)}
                      className={`cursor-pointer transition ${
                        isSelected
                          ? "bg-cockpit-blue/15 border-l-2 border-cockpit-blue"
                          : "hover:bg-cockpit-surface/60"
                      }`}
                    >
                      <td className="py-2.5 px-3 text-cockpit-muted whitespace-nowrap">
                        {formatIstTime(ord.created_at_ist)}
                      </td>
                      <td className="py-2.5 px-2">
                        <span
                          className={`px-2 py-0.5 rounded text-[10px] font-bold ${
                            isBuy
                              ? "bg-blue-500/20 text-blue-400 border border-blue-500/40"
                              : "bg-rose-500/20 text-rose-400 border border-rose-500/40"
                          }`}
                        >
                          {ord.side}
                        </span>
                      </td>
                      <td className="py-2.5 px-3 font-bold text-white whitespace-nowrap">
                        <div className="inline-flex items-center space-x-1.5">
                          <span>{sym}</span>
                          <span className="text-[9px] px-1 py-0.2 rounded bg-cockpit-surface border border-cockpit-border text-cockpit-muted font-normal">
                            {ord.order_type === "SL_LIMIT" ? "SL-L" : isTpPending ? "TP-LIM" : ord.order_type}
                          </span>
                          <ConfidencePill
                            id={`open-${ord.order_id}`}
                            confidence={ord.confidence}
                            entryConfidence={ord.entry_confidence}
                            breakdown={ord.confidence_breakdown}
                            openPopoverId={openConfPopoverId}
                            setOpenPopoverId={setOpenConfPopoverId}
                          />
                        </div>
                      </td>
                      <td className="py-2.5 px-2">
                        <span className="px-1.5 py-0.5 rounded text-[10px] font-semibold bg-purple-500/20 text-purple-300 border border-purple-500/40">
                          {ord.product || "MIS"}
                        </span>
                      </td>
                      <td className="py-2.5 px-2 text-right font-medium text-white tabular-nums">
                        {ord.filled_quantity}/{ord.quantity}
                      </td>
                      <td className="py-2.5 px-2 text-right font-bold text-white tabular-nums">
                        ₹{liveLtp.toFixed(2)}
                      </td>
                      <td className="py-2.5 px-2 text-right text-slate-300 tabular-nums">
                        {isEditingThis ? (
                          <div
                            className="inline-flex items-center space-x-1"
                            onClick={(e) => e.stopPropagation()}
                          >
                            <input
                              type="number"
                              step="0.05"
                              value={editPriceInput}
                              onChange={(e) => setEditPriceInput(e.target.value)}
                              className="w-20 px-1.5 py-0.5 rounded bg-slate-900 border border-cyan-500 text-white text-[11px] font-mono text-right focus:outline-none"
                            />
                            <button
                              type="button"
                              disabled={isModifying}
                              onClick={() => handleSaveModifyOrder(ord)}
                              title="Save Price"
                              className="p-1 rounded bg-emerald-500/20 hover:bg-emerald-500/35 text-emerald-300 border border-emerald-500/40"
                            >
                              <Check className="h-3 w-3" />
                            </button>
                            <button
                              type="button"
                              onClick={() => {
                                setEditingOrderId(null);
                                setEditPriceInput("");
                              }}
                              title="Discard"
                              className="p-1 rounded bg-slate-700/40 hover:bg-slate-700 text-slate-300 border border-slate-600/40"
                            >
                              <X className="h-3 w-3" />
                            </button>
                          </div>
                        ) : (
                          <span>₹{displayPrice.toFixed(2)}</span>
                        )}
                      </td>
                      <td className="py-2.5 px-3 text-right">
                        <div className="flex items-center justify-end space-x-1.5">
                          <span
                            className={`px-2 py-0.5 rounded text-[10px] font-semibold uppercase ${
                              isTriggerPending
                                ? "bg-amber-500/20 text-amber-300 border border-amber-500/40"
                                : isTpPending
                                ? "bg-emerald-500/15 text-emerald-300 border border-emerald-500/40"
                                : "bg-blue-500/20 text-blue-400 border border-blue-500/40"
                            }`}
                          >
                            {statusLabel}
                          </span>
                          {onModifyOrder && !isEditingThis && (
                            <button
                              type="button"
                              onClick={(e) => {
                                e.stopPropagation();
                                setEditingOrderId(ord.order_id);
                                setEditPriceInput(displayPrice.toFixed(2));
                              }}
                              title="Modify Trigger / Limit Price"
                              className="px-1.5 py-0.5 rounded text-[10px] font-bold border bg-cyan-500/15 hover:bg-cyan-500/30 text-cyan-300 border-cyan-500/40 transition inline-flex items-center space-x-0.5"
                            >
                              <Pencil className="h-2.5 w-2.5" />
                              <span>Modify</span>
                            </button>
                          )}
                          {onCancelOrder && (
                            <button
                              type="button"
                              onClick={(e) => {
                                e.stopPropagation();
                                handleCancelOrder(ord.order_id);
                              }}
                              disabled={isCancelling}
                              className="px-2 py-0.5 rounded text-[10px] font-bold border bg-rose-500/15 hover:bg-rose-500/30 text-rose-300 border-rose-500/40 transition"
                            >
                              {isCancelling ? "..." : "Cancel"}
                            </button>
                          )}
                        </div>
                      </td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          )}
        </div>
      )}

      {/* TAB 2: EXECUTED ORDERS (COMPLETE / CANCELLED / REJECTED) */}
      {activeTab === "EXECUTED" && (
        <div className="flex-1 min-h-0 overflow-y-auto">
          {filteredExecutedOrders.length === 0 ? (
            <div className="h-full flex items-center justify-center text-cockpit-muted text-xs font-mono">
              <span>
                {executedSearch
                  ? "No executed orders matching query."
                  : "No completed, cancelled, or rejected orders recorded yet."}
              </span>
            </div>
          ) : (
            <table className="w-full text-left text-xs font-mono">
              <thead className="sticky top-0 z-10 bg-slate-950/95 backdrop-blur border-b border-cockpit-border text-[10px] text-cockpit-muted uppercase">
                <tr>
                  <th className="py-2 px-3">Time</th>
                  <th className="py-2 px-2">Type</th>
                  <th className="py-2 px-3">Instrument</th>
                  <th className="py-2 px-2">Product</th>
                  <th className="py-2 px-2 text-right">Qty.</th>
                  <th className="py-2 px-2 text-right">Avg. price</th>
                  <th className="py-2 px-3 text-right">Status</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-cockpit-border/30">
                {groupedExecutedTrades.map((grp, groupIdx) => {
                  const isEven = groupIdx % 2 === 0;
                  const groupBg = isEven
                    ? "bg-slate-900/60 border-l-2 border-l-cyan-500/60"
                    : "bg-slate-800/35 border-l-2 border-l-indigo-500/50";
                  const isCollapsed = !!collapsedStocks[grp.symbol];
                  const isGroupSelected = selectedSymbol === grp.symbol;

                  return (
                    <React.Fragment key={`stock-grp-${grp.symbol}`}>
                      {/* Compact Stock Group Header Row */}
                      <tr
                        onClick={() => {
                          setCollapsedStocks((prev) => ({
                            ...prev,
                            [grp.symbol]: !prev[grp.symbol],
                          }));
                          onSelectSymbol?.(grp.symbol);
                        }}
                        className={`cursor-pointer transition ${groupBg} ${
                          groupIdx > 0 ? "border-t-2 border-slate-700/80" : ""
                        } ${isGroupSelected ? "ring-1 ring-inset ring-cockpit-blue/40" : "hover:brightness-110"}`}
                      >
                        <td colSpan={7} className="py-1.5 px-3">
                          <div className="flex flex-wrap items-center justify-between gap-2 text-[11px]">
                            <div className="flex items-center space-x-2">
                              {isCollapsed ? (
                                <ChevronRight className="h-3.5 w-3.5 text-cockpit-muted" />
                              ) : (
                                <ChevronDown className="h-3.5 w-3.5 text-cyan-400" />
                              )}
                              <span className="font-bold text-white tracking-wide">
                                {grp.symbol} <span className="text-[10px] text-cockpit-muted font-normal">NSE</span>
                              </span>
                              <span className="px-1.5 py-0.2 rounded bg-cockpit-surface border border-cockpit-border text-[10px] text-cyan-300 font-semibold">
                                {grp.legs.length} {grp.legs.length === 1 ? "order" : "orders"}
                              </span>
                            </div>

                            <div className="flex items-center space-x-3 text-[10px] text-slate-300">
                              <span>
                                Entry Qty: <b className="text-white tabular-nums">{grp.totalEntryQty}</b>
                              </span>
                              <span>
                                Weighted Avg Entry:{" "}
                                <b className="text-emerald-300 tabular-nums">
                                  ₹{grp.weightedAvgEntry.toFixed(2)}
                                </b>
                              </span>
                            </div>
                          </div>
                        </td>
                      </tr>

                      {/* Stacked Order Group Rows (Top: Cancelled -> Middle: Exit -> Bottom: Entry) */}
                      {!isCollapsed &&
                        grp.legs.map((ord) => {
                          const isBuy = ord.side === "BUY";
                          const execPrice =
                            ord.average_fill_price ?? ord.limit_price ?? ord.trigger_price ?? 0;
                          const isComplete = ord.status === "FILLED";
                          const isRejected = ord.status === "REJECTED";
                          const rawReason = ord.rejection_reason || ord.exit_reason;
                          let matchedExitPnl: number | null = null;
                          if (isComplete && ord.is_exit) {
                            const matchedCt = closedTrades.find(
                              (ct) =>
                                ct.order_id === ord.order_id ||
                                (ct.symbol === ord.tradingsymbol &&
                                  ((ord.parent_order_id && ord.parent_order_id === ct.order_id) ||
                                    (Math.abs(ct.actual_exit_price - execPrice) < 0.1 &&
                                      ct.filled_qty === (ord.filled_quantity || ord.quantity))))
                            );
                            if (matchedCt) {
                              matchedExitPnl =
                                (matchedCt as any).net_pnl ??
                                (matchedCt as any).pnl ??
                                matchedCt.realized_pnl ??
                                0;
                            } else if (grp.weightedAvgEntry > 0 && execPrice > 0) {
                              // SELL exit on BUY trade gains when execPrice > weightedAvgEntry; BUY exit on SELL trade gains when execPrice < weightedAvgEntry
                              matchedExitPnl =
                                ord.side === "SELL"
                                  ? execPrice - grp.weightedAvgEntry
                                  : grp.weightedAvgEntry - execPrice;
                            }
                          }
                          const reasonBadge =
                            isComplete && ord.is_exit && rawReason
                              ? resolveExitReasonLabel(rawReason, matchedExitPnl)
                              : rawReason;
                          const role = getLegRole(ord);
                          const isSelected = selectedSymbol === ord.tradingsymbol;

                          return (
                            <tr
                              key={ord.order_id}
                              onClick={() => onSelectSymbol?.(ord.tradingsymbol)}
                              className={`cursor-pointer transition ${
                                isSelected
                                  ? "bg-cockpit-blue/15 border-l-2 border-cockpit-blue"
                                  : `${groupBg} hover:bg-cockpit-surface/70`
                              }`}
                            >
                              <td className="py-2 px-3 text-cockpit-muted whitespace-nowrap">
                                {formatIstTime(getOrderDisplayTimestamp(ord))}
                              </td>
                              <td className="py-2 px-2">
                                <div className="inline-flex items-center space-x-1">
                                  <span
                                    className={`px-2 py-0.5 rounded text-[10px] font-bold ${
                                      isBuy
                                        ? "bg-blue-500/20 text-blue-400 border border-blue-500/40"
                                        : "bg-rose-500/20 text-rose-400 border border-rose-500/40"
                                    }`}
                                  >
                                    {ord.side}
                                  </span>
                                  <span
                                    className={`px-1 py-0.2 rounded text-[8px] font-bold uppercase ${
                                      role.label === "EXIT"
                                        ? "bg-emerald-500/15 text-emerald-300"
                                        : role.label === "CANCELLED"
                                        ? "bg-slate-700/60 text-slate-400"
                                        : "bg-cyan-500/15 text-cyan-300"
                                    }`}
                                  >
                                    {role.label === "ENTRY" ? `${ord.side} ENTRY` : role.label}
                                  </span>
                                </div>
                              </td>
                              <td className="py-2 px-3 font-bold text-white whitespace-nowrap">
                                <div className="inline-flex items-center space-x-1.5">
                                  <span>{ord.tradingsymbol}</span>
                                  <span className="text-[9px] px-1 py-0.2 rounded bg-cockpit-surface border border-cockpit-border text-cockpit-muted font-normal">
                                    {ord.order_type === "SL_LIMIT" ? "SL-L" : "NSE"}
                                  </span>
                                  <ConfidencePill
                                    id={`exec-${ord.order_id}`}
                                    confidence={ord.confidence}
                                    entryConfidence={ord.entry_confidence}
                                    breakdown={ord.confidence_breakdown}
                                    openPopoverId={openConfPopoverId}
                                    setOpenPopoverId={setOpenConfPopoverId}
                                  />
                                </div>
                              </td>
                              <td className="py-2 px-2">
                                <span className="px-1.5 py-0.5 rounded text-[10px] font-semibold bg-purple-500/20 text-purple-300 border border-purple-500/40">
                                  {ord.product || "MIS"}
                                </span>
                              </td>
                              <td className="py-2 px-2 text-right font-medium text-white tabular-nums">
                                {ord.filled_quantity}/{ord.quantity}
                              </td>
                              <td className="py-2 px-2 text-right font-medium text-white tabular-nums">
                                ₹{execPrice.toFixed(2)}
                              </td>
                              <td className="py-2 px-3 text-right">
                                <div className="inline-flex items-center space-x-1.5">
                                  {reasonBadge && (
                                    <span
                                      title={reasonBadge}
                                      className={`px-1.5 py-0.5 rounded text-[9px] font-semibold border max-w-[160px] truncate ${
                                        isRejected
                                          ? "bg-rose-500/10 text-rose-300 border-rose-500/30"
                                          : getExitReasonBadgeClass(reasonBadge)
                                      }`}
                                    >
                                      {reasonBadge}
                                    </span>
                                  )}
                                  <span
                                    title={ord.rejection_reason || ord.exit_reason || ord.status}
                                    className={`px-2 py-0.5 rounded text-[10px] font-semibold uppercase ${
                                      isComplete
                                        ? "bg-emerald-500/20 text-emerald-400 border border-emerald-500/40"
                                        : isRejected
                                        ? "bg-rose-500/20 text-rose-400 border border-rose-500/40"
                                        : "bg-slate-700/40 text-slate-400 border border-slate-600/40"
                                    }`}
                                  >
                                    {isComplete ? "COMPLETE" : ord.status}
                                  </span>
                                </div>
                              </td>
                            </tr>
                          );
                        })}
                    </React.Fragment>
                  );
                })}
              </tbody>
            </table>
          )}
        </div>
      )}

      {/* TAB 3: P&L REPORT (Live Running Positions + Closed Trades Ledger & Bar Chart) */}
      {activeTab === "REPORT" && (
        <div className="flex-1 min-h-0 flex flex-col overflow-hidden">
          <div className="flex-1 min-h-0 overflow-auto">
            <table className="w-full text-left text-xs font-mono">
              <thead className="sticky top-0 z-10 bg-slate-950/95 backdrop-blur border-b border-cockpit-border text-[10px] text-cockpit-muted uppercase">
                <tr>
                  <th className="py-2 px-2">Product</th>
                  <th className="py-2 px-2">Instruments</th>
                  <th className="py-2 px-1.5 text-center">Side</th>
                  <th className="py-2 px-2">Time</th>
                  <th className="py-2 px-1.5 text-right">Qty</th>
                  <th className="py-2 px-1.5 text-right">LTP</th>
                  <th className="py-2 px-1.5 text-right">Entry</th>
                  <th className="py-2 px-1.5 text-right">Target</th>
                  <th className="py-2 px-1.5 text-right">PTP</th>
                  <th className="py-2 px-1.5 text-right">SL</th>
                  <th className="py-2 px-1.5 text-right">SLEP</th>
                  <th className="py-2 px-2 text-center min-w-[140px]">PL BAR</th>
                  <th className="py-2 px-2 text-right">PL</th>
                  <th className="py-2 px-2 text-right">CHG</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-cockpit-border/40 align-top">
                {filteredReportItems.length === 0 ? (
                  <tr>
                    <td colSpan={14} className="py-12 px-4 text-center text-cockpit-muted text-xs font-mono">
                      {reportSearch
                        ? "No positions matching query."
                        : "No live or closed positions recorded today."}
                    </td>
                  </tr>
                ) : (
                  (() => {
                    const renderReportRow = (item: ReportRow) => {
                      const isProfit = item.pnl >= 0;
                      const isLong = item.qty > 0;
                      const isShort = item.qty < 0;
                      const isExiting = !!exitingSymbols[item.instrument];

                      const ptpVal =
                        item.targetPrice !== undefined && item.targetPrice > 0 && item.avg > 0
                          ? Math.abs(item.targetPrice - item.avg)
                          : null;
                      const slepVal =
                        item.slPrice !== undefined && item.slPrice > 0 && item.avg > 0
                          ? Math.abs(item.avg - item.slPrice)
                          : null;

                      // Progress toward Target when in profit (green), or toward SL when in loss (red)
                      let barWidthPct = 0;
                      if (isProfit) {
                        const targetDist =
                          item.targetPrice && item.targetPrice > 0
                            ? Math.abs(item.targetPrice - item.avg)
                            : 0;
                        const move = isShort ? item.avg - item.ltp : item.ltp - item.avg;
                        if (targetDist > 0 && item.pnl > 0) {
                          barWidthPct = Math.min(100, Math.max(4, (Math.max(0, move) / targetDist) * 100));
                        } else if (maxAbsPnl > 0 && item.pnl > 0) {
                          barWidthPct = Math.min(100, (Math.abs(item.pnl) / maxAbsPnl) * 100);
                        }
                      } else {
                        const slDist =
                          item.slPrice && item.slPrice > 0 ? Math.abs(item.avg - item.slPrice) : 0;
                        const adverseMove = isShort ? item.ltp - item.avg : item.avg - item.ltp;
                        if (slDist > 0) {
                          barWidthPct = Math.min(100, Math.max(4, (Math.max(0, adverseMove) / slDist) * 100));
                        } else if (maxAbsPnl > 0) {
                          barWidthPct = Math.min(100, (Math.abs(item.pnl) / maxAbsPnl) * 100);
                        }
                      }
                      const isSelected = selectedSymbol === item.instrument;
                      const isRowExpanded = !item.isOpen && expandedClosedTradeId === item.key;
                      const explanation = isRowExpanded ? buildClosedTradeExplanation(item) : null;

                      return (
                        <React.Fragment key={item.key}>
                          <tr
                            onClick={() => {
                              onSelectSymbol?.(item.instrument);
                              if (!item.isOpen) {
                                setExpandedClosedTradeId((prev) =>
                                  prev === item.key ? null : item.key
                                );
                              }
                            }}
                            title={
                              !item.isOpen
                                ? "Click to show plain-English entry, target & stop-loss explanation"
                                : undefined
                            }
                            className={`cursor-pointer transition ${
                              isSelected
                                ? "bg-cockpit-blue/15 border-l-2 border-cockpit-blue"
                                : "hover:bg-cockpit-surface/60"
                            }`}
                          >
                            <td className="py-1.5 px-2">
                              <span className="px-1.5 py-0.5 rounded text-[10px] font-semibold bg-purple-500/20 text-purple-300 border border-purple-500/40">
                                {item.product}
                              </span>
                            </td>
                            <td className="py-1.5 px-2 whitespace-nowrap">
                              <div className="flex items-center space-x-1.5">
                                {!item.isOpen && (
                                  <span
                                    aria-hidden="true"
                                    className="text-slate-400 text-[10px] w-3 inline-block shrink-0"
                                  >
                                    {isRowExpanded ? "▾" : "▸"}
                                  </span>
                                )}
                                <span className="font-bold text-white">{item.instrument}</span>
                              {(() => {
                                const badge = getStrategyBadge(item.strategyName);
                                if (!badge) return null;
                                return (
                                  <span
                                    className={`px-1.5 py-0.2 rounded text-[9px] font-bold tracking-tight border ${badge.cls}`}
                                  >
                                    {badge.label}
                                  </span>
                                );
                              })()}
                              <ConfidencePill
                                id={`rep-${item.key}`}
                                confidence={item.confidence}
                                entryConfidence={item.entryConfidence}
                                isLivePosition={item.isOpen}
                                breakdown={item.confidenceBreakdown}
                                openPopoverId={openConfPopoverId}
                                setOpenPopoverId={setOpenConfPopoverId}
                              />
                              {!item.isOpen && item.exitReason && (
                                <span
                                  title={
                                    item.slPrice !== undefined && item.targetPrice !== undefined
                                      ? `SL ₹${item.slPrice.toFixed(2)} | Target ₹${item.targetPrice.toFixed(2)}`
                                      : item.exitReason
                                  }
                                  className={`px-1.5 py-0.2 rounded text-[9px] font-semibold border ${getExitReasonBadgeClass(
                                    item.exitReason
                                  )}`}
                                >
                                  {item.exitReason}
                                </span>
                              )}
                            </div>
                          </td>
                          <td className="py-1.5 px-1.5 text-center whitespace-nowrap">
                            <span
                              className={`px-1.5 py-0.5 rounded text-[10px] font-bold border ${
                                item.side === "SELL" || item.qty < 0
                                  ? "bg-rose-500/20 text-rose-300 border-rose-500/40"
                                  : "bg-emerald-500/20 text-emerald-300 border-emerald-500/40"
                              }`}
                            >
                              {item.side === "SELL" || item.qty < 0 ? "SELL" : "BUY"}
                            </span>
                          </td>
                          <td className="py-1.5 px-2 font-mono tabular-nums text-slate-400 whitespace-nowrap">
                            {item.timeIst}
                          </td>
                          <td
                            className={`py-1.5 px-1.5 text-right font-medium tabular-nums ${
                              !item.isOpen
                                ? "text-slate-500"
                                : isLong
                                ? "text-blue-400 font-bold"
                                : isShort
                                ? "text-rose-400 font-bold"
                                : "text-cockpit-muted"
                            }`}
                          >
                            {(() => {
                              const dispQty =
                                (item.side === "SELL" && item.qty > 0) ? -item.qty : item.qty;
                              return !item.isOpen && dispQty > 0 ? `+${dispQty}` : dispQty;
                            })()}
                          </td>
                          {/* LTP (subtle slate style) */}
                          <td className="py-1.5 px-1.5 text-right text-slate-300 font-mono tabular-nums">
                            ₹{item.ltp.toFixed(2)}
                          </td>
                          {/* ENTRY (bright white bold highlight) */}
                          <td className="py-1.5 px-1.5 text-right text-white font-semibold font-mono tabular-nums">
                            ₹{item.avg.toFixed(2)}
                          </td>
                          {/* TARGET */}
                          <td className="py-1.5 px-1.5 text-right text-cyan-400 font-mono tabular-nums">
                            {item.targetPrice !== undefined && item.targetPrice > 0
                              ? `₹${item.targetPrice.toFixed(2)}`
                              : "—"}
                          </td>
                          {/* PTP (Static Profit Target Points from Entry; shaded cyan) */}
                          <td className="py-1.5 px-1.5 text-right text-cyan-400/65 font-mono tabular-nums">
                            {ptpVal !== null ? `₹${ptpVal.toFixed(2)}` : "—"}
                          </td>
                          {/* SL (brighter high-contrast rose) */}
                          <td className="py-1.5 px-1.5 text-right text-rose-400 font-semibold font-mono tabular-nums">
                            {item.slPrice !== undefined && item.slPrice > 0
                              ? `₹${item.slPrice.toFixed(2)}`
                              : "—"}
                          </td>
                          {/* SLEP (Static Stop-Loss Exit Points from Entry; shaded rose) */}
                          <td className="py-1.5 px-1.5 text-right text-rose-400/65 font-mono tabular-nums">
                            {slepVal !== null ? `₹${slepVal.toFixed(2)}` : "—"}
                          </td>
                          {/* Inline Zero-Centered Horizontal PL BAR (SL <- 0 -> Target) */}
                          <td className="py-1.5 px-2 min-w-[140px]">
                            <div
                              title={
                                isProfit
                                  ? `Progress toward Target (${barWidthPct.toFixed(0)}%) | +₹${item.pnl.toFixed(2)}`
                                  : `Drawdown toward SL (${barWidthPct.toFixed(0)}%) | -₹${Math.abs(item.pnl).toFixed(2)}`
                              }
                              className="w-full min-w-[140px] mx-auto grid grid-cols-2 gap-0 h-3 bg-cockpit-surface rounded border border-cockpit-border/50 overflow-hidden"
                            >
                              <div className="relative flex justify-end items-center border-r border-cockpit-border/80 pr-0.5">
                                {!isProfit && (
                                  <div
                                    style={{ width: `${barWidthPct}%` }}
                                    className="h-full bg-gradient-to-l from-rose-500 to-rose-600/80 rounded-l"
                                  />
                                )}
                              </div>
                              <div className="relative flex justify-start items-center pl-0.5">
                                {isProfit && (
                                  <div
                                    style={{ width: `${barWidthPct}%` }}
                                    className="h-full bg-gradient-to-r from-emerald-500 to-emerald-400 rounded-r"
                                  />
                                )}
                              </div>
                            </div>
                          </td>
                          {/* PL */}
                          <td
                            className={`py-1.5 px-2 text-right font-bold font-mono tabular-nums ${
                              isProfit ? "text-emerald-400" : "text-rose-400"
                            }`}
                          >
                            {isProfit ? "+" : "-"}₹{Math.abs(item.pnl).toFixed(2)}
                          </td>
                          {/* CHG (+ Exit button on open rows) */}
                          <td className="py-1.5 px-2 text-right tabular-nums">
                            <div className="inline-flex items-center space-x-2">
                              <span
                                className={`text-xs font-semibold ${
                                  item.chgPct >= 0 ? "text-emerald-400/70" : "text-rose-400/70"
                                }`}
                              >
                                {item.chgPct >= 0 ? "+" : ""}
                                {item.chgPct.toFixed(2)}%
                              </span>
                              {item.isOpen && onExitPosition && (
                                <button
                                  type="button"
                                  onClick={(e) => {
                                    e.stopPropagation();
                                    handleExitPosition(item.instrument);
                                  }}
                                  disabled={isExiting}
                                  className={`px-2 py-0.5 rounded text-[10px] font-bold border transition ${
                                    isExiting
                                      ? "bg-rose-500/10 text-rose-500 border-rose-500/30 cursor-not-allowed"
                                      : "bg-rose-500/20 hover:bg-rose-500/30 text-rose-300 border-rose-500/50"
                                  }`}
                                >
                                  {isExiting ? "..." : "Exit"}
                                </button>
                              )}
                              </div>
                            </td>
                          </tr>
                          {isRowExpanded && explanation && (
                            <tr className="bg-slate-900/75 border-b border-slate-800">
                              <td colSpan={14} className="px-4 py-3 font-sans text-xs text-slate-200">
                                <div className="flex flex-wrap items-center justify-between gap-2 pb-2 mb-2 border-b border-slate-800/80 text-[11px] text-slate-400">
                                  <div className="flex flex-wrap items-center gap-x-3 gap-y-1">
                                    <span className="font-semibold text-white">
                                      {item.instrument} Trade Story
                                    </span>
                                    <span>
                                      {explanation.entryTimeStr}
                                      {explanation.exitTimeStr ? ` → ${explanation.exitTimeStr}` : ""}
                                    </span>
                                    {explanation.durationMin !== null && (
                                      <span className="px-1.5 py-0.5 rounded bg-slate-800 text-slate-300 text-[10px]">
                                        {explanation.durationMin} min
                                      </span>
                                    )}
                                  </div>
                                  <div className="font-mono font-bold">
                                    Net P&L after charges:{" "}
                                    <span className={isProfit ? "text-emerald-400" : "text-rose-400"}>
                                      {isProfit ? "+" : "-"}₹{Math.abs(item.pnl).toFixed(2)}
                                    </span>
                                  </div>
                                </div>
                                <div className="space-y-1.5 leading-relaxed">
                                  <div>
                                    <span className="font-semibold text-sky-300">Why entered: </span>
                                    <span>{explanation.whyEntered}</span>
                                  </div>
                                  <div>
                                    <span className="font-semibold text-cyan-300">
                                      Why target planned at{" "}
                                      {item.targetPrice && item.targetPrice > 0
                                        ? `₹${item.targetPrice.toFixed(2)}`
                                        : "—"}
                                      :{" "}
                                    </span>
                                    <span>{explanation.whyTarget}</span>
                                  </div>
                                  <div>
                                    <span className="font-semibold text-rose-300">
                                      Why SL planned at{" "}
                                      {item.slPrice && item.slPrice > 0
                                        ? `₹${item.slPrice.toFixed(2)}`
                                        : "—"}
                                      {" & "}actual exit at ₹{item.ltp.toFixed(2)}:{" "}
                                    </span>
                                    <span>
                                      {explanation.plannedSlText} {explanation.actualExitText}
                                    </span>
                                  </div>
                                </div>
                              </td>
                            </tr>
                          )}
                        </React.Fragment>
                      );
                    };

                    return (
                      <>
                        {/* 1. Currently Running (Open) Positions */}
                        {openReportItems.map(renderReportRow)}

                        {/* 2. Thick Horizontal Separator Bar Between Running & Completed Trades */}
                        <tr aria-hidden="true">
                          <td colSpan={14} className="p-0 border-t-4 border-slate-700/90 bg-slate-950/90">
                            <div className="px-3 py-1 flex items-center justify-between text-[10px] uppercase tracking-wider font-semibold text-slate-400">
                              <span>Completed Trades ({closedReportItems.length})</span>
                            </div>
                          </td>
                        </tr>

                        {/* 3. Completed (Closed) Trades */}
                        {closedReportItems.map(renderReportRow)}
                      </>
                    );
                  })()
                )}
              </tbody>

              {/* Clean Single-Line Sticky Footer Aligned Under the PL Column */}
              <tfoot className="sticky bottom-0 z-20 bg-slate-950/95 backdrop-blur border-t border-slate-700 shadow-[0_-4px_14px_rgba(0,0,0,0.5)]">
                <tr className="whitespace-nowrap">
                  <td colSpan={11} className="py-2 px-2">
                    <div className="inline-flex items-center gap-x-2 px-2 py-0.5 rounded bg-cockpit-card border border-cockpit-border text-[10px] font-mono font-medium text-cockpit-muted">
                      <span>
                        Realized:{" "}
                        <span
                          className={`tabular-nums font-semibold ${
                            totalReportRealized >= 0 ? "text-emerald-400" : "text-rose-400"
                          }`}
                        >
                          {totalReportRealized >= 0 ? "+" : "-"}₹
                          {Math.abs(totalReportRealized).toLocaleString("en-IN", {
                            minimumFractionDigits: 2,
                            maximumFractionDigits: 2,
                          })}
                        </span>
                      </span>
                      <span className="opacity-40">|</span>
                      <span>
                        Unrealized:{" "}
                        <span
                          className={`tabular-nums font-semibold ${
                            totalReportUnrealized >= 0 ? "text-emerald-400" : "text-rose-400"
                          }`}
                        >
                          {totalReportUnrealized >= 0 ? "+" : "-"}₹
                          {Math.abs(totalReportUnrealized).toLocaleString("en-IN", {
                            minimumFractionDigits: 2,
                            maximumFractionDigits: 2,
                          })}
                        </span>
                      </span>
                    </div>
                  </td>
                  <td className="py-2 px-2 text-right text-white uppercase text-[11px] font-bold tracking-wider">
                    TOTAL
                  </td>
                  <td
                    className={`py-2 px-2 text-right text-sm font-mono tabular-nums font-bold ${
                      totalReportPnl >= 0 ? "text-emerald-400" : "text-rose-400"
                    }`}
                  >
                    {totalReportPnl >= 0 ? "+" : "-"}₹
                    {Math.abs(totalReportPnl).toLocaleString("en-IN", {
                      minimumFractionDigits: 2,
                      maximumFractionDigits: 2,
                    })}
                  </td>
                  <td className="py-2 px-2 text-right" />
                </tr>
              </tfoot>
            </table>
          </div>
        </div>
      )}

      {/* TAB 4: RULE AUDIT (Schema-Driven Master Rules Status + Category Banners + Violation Log) */}
      {activeTab === "RULE_AUDIT" && (
        <div className="flex-1 min-h-0 flex flex-col overflow-hidden">
          <div className="shrink-0 px-3 py-2 border-b border-cockpit-border bg-slate-950/80 flex flex-wrap items-center justify-between gap-2 text-xs font-mono">
            <div className="flex items-center space-x-2">
              <ShieldCheck
                className={`h-4 w-4 ${
                  auditFailedCount > 0 ? "text-rose-400" : "text-emerald-400"
                }`}
              />
              <span className="font-bold text-white">{auditTotalCount}-Rule Master Freeze Audit</span>
              <span
                className={`px-2 py-0.5 rounded text-[10px] font-bold border ${
                  auditFailedCount > 0
                    ? "bg-rose-500/20 text-rose-300 border-rose-500/40"
                    : "bg-emerald-500/20 text-emerald-300 border-emerald-500/40"
                }`}
              >
                {auditPassingCount}/{auditTotalCount} PASSING
              </span>
              {auditFailedCount > 0 && (
                <span className="px-2 py-0.5 rounded text-[10px] font-bold bg-rose-500/20 text-rose-300 border border-rose-500/40">
                  {auditFailedCount} FAILED
                </span>
              )}
            </div>
            <button
              type="button"
              onClick={fetchRuleAudit}
              disabled={loadingAudit}
              className="px-2.5 py-1 rounded bg-cockpit-surface hover:bg-cockpit-hover border border-cockpit-border text-[11px] text-cockpit-muted hover:text-white flex items-center space-x-1 transition"
            >
              <RefreshCw className={`h-3 w-3 ${loadingAudit ? "animate-spin" : ""}`} />
              <span>Refresh</span>
            </button>
          </div>

          <div className="flex-1 min-h-0 h-full overflow-y-auto p-2 space-y-4">
            <table className="w-full text-left text-xs font-mono">
              <thead className="sticky top-0 z-10 bg-slate-950/95 backdrop-blur border-b border-cockpit-border text-[10px] text-cockpit-muted uppercase">
                <tr>
                  <th className="py-2 px-2">Code</th>
                  <th className="py-2 px-2">Rule</th>
                  <th className="py-2 px-2 text-center">Status</th>
                  <th className="py-2 px-2">Details</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-cockpit-border/40">
                {groupedAuditCategories.map((grp) => (
                  <React.Fragment key={grp.category}>
                    <tr className="bg-slate-900/90 border-y border-slate-700/80">
                      <td colSpan={4} className="py-1.5 px-2.5">
                        <div className="flex items-center justify-between gap-2">
                          <span className="text-[11px] font-bold uppercase tracking-wider text-cyan-300">
                            {grp.category} — {grp.total} {grp.total === 1 ? "Rule" : "Rules"}
                          </span>
                          <span
                            className={`px-2 py-0.5 rounded text-[10px] font-bold border ${
                              grp.passing === grp.total
                                ? "bg-emerald-500/15 text-emerald-300 border-emerald-500/40"
                                : "bg-rose-500/15 text-rose-300 border-rose-500/40"
                            }`}
                          >
                            {grp.passing}/{grp.total} PASS
                          </span>
                        </div>
                      </td>
                    </tr>
                    {grp.items.map((r) => (
                      <tr key={r.rule_id || r.code} className="hover:bg-cockpit-surface/50">
                        <td className="py-1.5 px-2 font-bold text-cyan-300 whitespace-nowrap">
                          {r.display_code || r.code}
                        </td>
                        <td className="py-1.5 px-2 text-white font-semibold">{r.title}</td>
                        <td className="py-1.5 px-2 text-center whitespace-nowrap">
                          <span
                            className={`px-2 py-0.5 rounded text-[10px] font-bold border ${
                              r.status === "PASS"
                                ? "bg-emerald-500/20 text-emerald-300 border-emerald-500/40"
                                : "bg-rose-500/20 text-rose-300 border-rose-500/40"
                            }`}
                          >
                            {r.status}
                          </span>
                        </td>
                        <td className="py-1.5 px-2 text-[11px] font-sans text-slate-300">
                          {r.last_violation ? (
                            <span className="text-rose-300">{r.last_violation}</span>
                          ) : (
                            r.description
                          )}
                        </td>
                      </tr>
                    ))}
                  </React.Fragment>
                ))}
              </tbody>
            </table>

            {dedupedAuditViolations.length > 0 && (
              <div className="border border-rose-500/30 rounded-lg bg-rose-950/20 p-3 space-y-2">
                <div className="flex items-center space-x-2 text-xs font-mono font-bold text-rose-300">
                  <AlertTriangle className="h-4 w-4" />
                  <span>Chronological Rule-Break Log ({dedupedAuditViolations.length})</span>
                </div>
                <div className="space-y-1.5 text-[11px] font-mono">
                  {dedupedAuditViolations.map((v) => (
                    <div
                      key={v.id}
                      className="p-2 rounded bg-slate-950/70 border border-rose-500/20 flex flex-wrap items-center justify-between gap-2"
                    >
                      <div className="flex items-center space-x-2">
                        <span className="text-slate-400">
                          {new Date(v.timestamp_ist).toLocaleTimeString("en-IN", {
                            timeZone: "Asia/Kolkata",
                            hour12: false,
                          })}{" "}
                          IST
                        </span>
                        <span className="px-1.5 py-0.5 rounded bg-rose-500/20 text-rose-300 border border-rose-500/40 font-bold">
                          {v.rule_id}
                        </span>
                        <span className="font-bold text-white">{v.symbol}</span>
                      </div>
                      <span className="text-slate-200 font-sans">{v.message}</span>
                    </div>
                  ))}
                </div>
              </div>
            )}
          </div>
        </div>
      )}
    </div>
  );
};
