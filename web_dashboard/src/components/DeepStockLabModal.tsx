"use client";

import React, { useRef, useState } from "react";
import {
  Activity,
  BookOpen,
  Brain,
  CheckCircle,
  FlaskConical,
  Play,
  RefreshCw,
  Search,
  Upload,
  X,
} from "lucide-react";
import { getApiBaseUrl } from "@/hooks/useTrillionaireStream";

interface DeepStockLabModalProps {
  isOpen: boolean;
  onClose: () => void;
}

export const DeepStockLabModal: React.FC<DeepStockLabModalProps> = ({ isOpen, onClose }) => {
  const [symbol, setSymbol] = useState("RELIANCE");
  const [loading, setLoading] = useState(false);
  const [learning, setLearning] = useState(false);
  const [backtesting, setBacktesting] = useState(false);
  const [uploading, setUploading] = useState(false);
  const [enablingTrade, setEnablingTrade] = useState(false);
  const [bundle, setBundle] = useState<any>(null);
  const [backtestRes, setBacktestRes] = useState<any>(null);
  const [liveTradingEnabled, setLiveTradingEnabled] = useState(false);
  const [toast, setToast] = useState<{ type: "success" | "error"; text: string } | null>(null);
  const fileInputRef = useRef<HTMLInputElement | null>(null);

  const apiUrl = getApiBaseUrl();
  const adminKey = process.env.NEXT_PUBLIC_ADMIN_KEY || "trillionaire-local-admin-123";

  if (!isOpen) return null;

  const runResearch = async () => {
    const sym = symbol.trim().toUpperCase();
    if (!sym) return;
    setLoading(true);
    setToast(null);
    setBacktestRes(null);
    try {
      const res = await fetch(`${apiUrl}/api/v1/deep-lab/research`, {
        method: "POST",
        headers: { "Content-Type": "application/json", "X-API-Key": adminKey },
        body: JSON.stringify({ symbol: sym }),
      });
      if (!res.ok) {
        const err = await res.json().catch(() => ({}));
        throw new Error(err.detail || "Deep research failed");
      }
      const data = await res.json();
      setBundle(data);
      setToast({ type: "success", text: `5-Year Deep Research & 10-Day Forecast ready for ${sym}` });
    } catch (e: any) {
      setToast({ type: "error", text: e.message || "Research failed" });
    } finally {
      setLoading(false);
    }
  };

  const toggleLiveMonitor = async () => {
    if (!bundle?.symbol) return;
    const nextVal = !Boolean(bundle?.dna_profile?.live_monitor_enabled);
    try {
      const res = await fetch(`${apiUrl}/api/v1/deep-lab/${bundle.symbol}/monitor`, {
        method: "POST",
        headers: { "Content-Type": "application/json", "X-API-Key": adminKey },
        body: JSON.stringify({ live_monitor_enabled: nextVal }),
      });
      if (!res.ok) throw new Error("Failed to toggle Live Monitor");
      const data = await res.json();
      setBundle((prev: any) => ({ ...prev, dna_profile: data.dna_profile }));
      setToast({
        type: "success",
        text: `15:35 IST Live Monitor ${nextVal ? "ENABLED" : "DISABLED"} for ${bundle.symbol}`,
      });
    } catch (e: any) {
      setToast({ type: "error", text: e.message });
    }
  };

  const triggerLearnNow = async () => {
    if (!bundle?.symbol) return;
    setLearning(true);
    try {
      const res = await fetch(`${apiUrl}/api/v1/deep-lab/${bundle.symbol}/learn-now`, {
        method: "POST",
        headers: { "Content-Type": "application/json", "X-API-Key": adminKey },
        body: JSON.stringify({}),
      });
      if (!res.ok) throw new Error("Self-learning autopsy failed");
      const data = await res.json();
      setBundle(data);
      setToast({ type: "success", text: `Autopsy complete & weights recalibrated for ${bundle.symbol}` });
    } catch (e: any) {
      setToast({ type: "error", text: e.message });
    } finally {
      setLearning(false);
    }
  };

  const runBacktest = async () => {
    const sym = (bundle?.symbol || symbol).trim().toUpperCase();
    if (!sym) return;
    setBacktesting(true);
    try {
      const res = await fetch(`${apiUrl}/api/v1/deep-lab/${sym}/backtest`, {
        method: "POST",
        headers: { "Content-Type": "application/json", "X-API-Key": adminKey },
        body: JSON.stringify({ capital: 500000, risk_pct: 0.0035 }),
      });
      if (!res.ok) throw new Error("Backtest failed");
      const data = await res.json();
      setBacktestRes(data);
    } catch (e: any) {
      setToast({ type: "error", text: e.message });
    } finally {
      setBacktesting(false);
    }
  };

  const handleUploadPdf = async (e: React.ChangeEvent<HTMLInputElement>) => {
    const file = e.target.files?.[0];
    const sym = (bundle?.symbol || symbol).trim().toUpperCase();
    if (!file || !sym) return;
    setUploading(true);
    try {
      const formData = new FormData();
      formData.append("file", file);
      const res = await fetch(`${apiUrl}/api/v1/deep-lab/${sym}/upload-report`, {
        method: "POST",
        headers: { "X-API-Key": adminKey },
        body: formData,
      });
      if (!res.ok) throw new Error("PDF analysis failed");
      const data = await res.json();
      setBundle((prev: any) =>
        prev ? { ...prev, filings_summary: data.filings_summary } : prev
      );
      setToast({ type: "success", text: `Parsed ${file.name} with Gemini (${data.extracted_report?.model_used})` });
    } catch (err: any) {
      setToast({ type: "error", text: err.message });
    } finally {
      setUploading(false);
      if (fileInputRef.current) fileInputRef.current.value = "";
    }
  };

  const toggleEnableLiveTrading = async () => {
    const sym = (bundle?.symbol || symbol).trim().toUpperCase();
    if (!sym) return;
    setEnablingTrade(true);
    const nextVal = !liveTradingEnabled;
    try {
      const res = await fetch(`${apiUrl}/api/v1/settings`, {
        method: "POST",
        headers: { "Content-Type": "application/json", "X-API-Key": adminKey },
        body: JSON.stringify({
          enable_deep_stock_forecast: nextVal,
          deep_stock_live_symbols: nextVal ? [sym] : [],
        }),
      });
      if (!res.ok) throw new Error("Failed to update live trading toggle");
      setLiveTradingEnabled(nextVal);
      setToast({
        type: "success",
        text: `DEEP_STOCK_FORECAST ${nextVal ? `ENABLED for ${sym}` : "DISABLED"}`,
      });
    } catch (e: any) {
      setToast({ type: "error", text: e.message });
    } finally {
      setEnablingTrade(false);
    }
  };

  const dna = bundle?.dna_profile;
  const filings = bundle?.filings_summary;
  const forecast = bundle?.latest_forecast;
  const reports = bundle?.learning_reports || [];

  return (
    <div className="fixed inset-x-0 bottom-0 top-[var(--top-bar-height,62px)] z-[60] flex items-center justify-center p-4 bg-slate-950/85 backdrop-blur-sm">
      <div className="w-full max-w-6xl h-[88vh] max-h-[88vh] flex flex-col overflow-hidden rounded-2xl border border-slate-700/80 bg-slate-950 shadow-2xl">
        {/* Header */}
        <div className="shrink-0 flex items-center justify-between px-6 py-4 border-b border-slate-800 bg-slate-900/80">
          <div className="flex items-center gap-3">
            <div className="p-2 rounded-lg bg-violet-500/15 border border-violet-500/30 text-violet-300">
              <FlaskConical className="h-5 w-5" />
            </div>
            <div>
              <h2 className="text-base font-bold text-white tracking-wide">
                Deep Stock Lab (5-Year AI Research &amp; 10-Day Forecast)
              </h2>
              <p className="text-xs text-slate-400">
                Single-stock 5Y DNA, official NSE filings/OI walls, global macro lead-lag, 15:35 IST self-learning &amp; MIS backtester.
              </p>
            </div>
          </div>
          <button
            type="button"
            onClick={onClose}
            aria-label="Close Deep Stock Lab"
            className="p-2 rounded-lg text-slate-400 hover:text-white hover:bg-slate-800 transition"
          >
            <X className="h-5 w-5" />
          </button>
        </div>

        {/* Search & Action Bar */}
        <div className="shrink-0 flex flex-wrap items-center gap-3 px-6 py-3 border-b border-slate-800 bg-slate-900/40">
          <div className="relative flex-1 min-w-[200px] max-w-xs">
            <Search className="h-4 w-4 text-slate-400 absolute left-3 top-2.5" />
            <input
              type="text"
              value={symbol}
              onChange={(e) => setSymbol(e.target.value.toUpperCase())}
              placeholder="e.g. RELIANCE, TCS, HDFCBANK"
              className="w-full rounded-lg border border-slate-700 bg-slate-950 pl-9 pr-3 py-1.5 text-sm font-mono text-white uppercase focus:border-violet-500 focus:outline-none"
            />
          </div>
          <button
            type="button"
            disabled={loading}
            onClick={runResearch}
            className="inline-flex items-center gap-2 px-4 py-1.5 rounded-lg bg-violet-500 hover:bg-violet-400 text-slate-950 text-xs font-bold disabled:opacity-50 transition"
          >
            {loading ? <RefreshCw className="h-3.5 w-3.5 animate-spin" /> : <Brain className="h-3.5 w-3.5" />}
            <span>{loading ? "Analyzing 5Y Data..." : "Run 5-Year Deep Research"}</span>
          </button>

          <input
            ref={fileInputRef}
            type="file"
            accept=".pdf"
            onChange={handleUploadPdf}
            className="hidden"
          />
          <button
            type="button"
            disabled={uploading}
            onClick={() => fileInputRef.current?.click()}
            className="inline-flex items-center gap-1.5 px-3 py-1.5 rounded-lg border border-slate-700 bg-slate-900 hover:bg-slate-800 text-xs font-semibold text-slate-200 disabled:opacity-50 transition"
          >
            <Upload className="h-3.5 w-3.5 text-cyan-400" />
            <span>{uploading ? "Parsing PDF..." : "Upload Annual/Quarterly PDF"}</span>
          </button>

          <button
            type="button"
            disabled={backtesting}
            onClick={runBacktest}
            className="inline-flex items-center gap-1.5 px-3 py-1.5 rounded-lg border border-cyan-500/40 bg-cyan-500/15 hover:bg-cyan-500/25 text-xs font-semibold text-cyan-200 disabled:opacity-50 transition"
          >
            <Play className="h-3.5 w-3.5" />
            <span>{backtesting ? "Running MIS Backtest..." : "1-Click Paper Backtest"}</span>
          </button>

          <button
            type="button"
            disabled={enablingTrade}
            onClick={toggleEnableLiveTrading}
            className={`ml-auto px-3 py-1.5 rounded-lg text-xs font-bold border transition ${
              liveTradingEnabled
                ? "bg-emerald-500/20 text-emerald-300 border-emerald-500/50"
                : "bg-slate-800 text-slate-300 border-slate-700 hover:text-white"
            }`}
          >
            {liveTradingEnabled ? "Live Paper Trading: ON" : "Enable Live Paper Trading"}
          </button>
        </div>

        {/* Scrollable Content */}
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

          {!dna ? (
            <div className="py-16 text-center space-y-2 border border-dashed border-slate-800 rounded-xl">
              <FlaskConical className="h-8 w-8 text-violet-400 mx-auto" />
              <p className="text-sm font-semibold text-slate-200">
                Enter an NSE symbol above and click &ldquo;Run 5-Year Deep Research&rdquo;
              </p>
              <p className="text-xs text-slate-400">
                Pulls 5 years of price DNA, NSE delivery/shareholding/option OI walls, global macro cues, and a 10-day forecast.
              </p>
            </div>
          ) : (
            <>
              {/* Institutional Intelligence Strip */}
              <div className="grid grid-cols-2 md:grid-cols-6 gap-3">
                <div className="rounded-xl border border-slate-800 bg-slate-900/60 p-3">
                  <div className="text-[10px] text-slate-400 uppercase">Delivery %</div>
                  <div className="text-sm font-mono font-bold text-cyan-300 mt-0.5">
                    {filings?.delivery_pct ?? 0}%
                  </div>
                  <div className="text-[10px] text-slate-500">
                    Deals: {(filings?.bulk_block_deals || []).length}
                  </div>
                </div>
                <div className="rounded-xl border border-slate-800 bg-slate-900/60 p-3">
                  <div className="text-[10px] text-slate-400 uppercase">Promoter / Pledged</div>
                  <div className="text-sm font-mono font-bold text-white mt-0.5">
                    {filings?.shareholding?.promoter_pct ?? 0}% /{" "}
                    <span className="text-emerald-300">
                      {filings?.shareholding?.promoter_pledged_pct ?? 0}%
                    </span>
                  </div>
                  <div className="text-[10px] text-slate-500">
                    FII {filings?.shareholding?.fii_pct ?? 0}% • DII {filings?.shareholding?.dii_pct ?? 0}%
                  </div>
                </div>
                <div className="rounded-xl border border-slate-800 bg-slate-900/60 p-3">
                  <div className="text-[10px] text-slate-400 uppercase">Option OI Walls</div>
                  <div className="text-xs font-mono font-bold text-amber-300 mt-0.5">
                    {filings?.option_chain?.put_oi_wall ?? 0} – {filings?.option_chain?.call_oi_wall ?? 0}
                  </div>
                  <div className="text-[10px] text-slate-500">
                    Max Pain: ₹{filings?.option_chain?.max_pain ?? 0} • PCR {filings?.option_chain?.pcr ?? 1}
                  </div>
                </div>
                <div className="rounded-xl border border-slate-800 bg-slate-900/60 p-3">
                  <div className="text-[10px] text-slate-400 uppercase">Sector Peer Rank</div>
                  <div className="text-sm font-mono font-bold text-emerald-300 mt-0.5">
                    #{dna.peer_group_rank?.rank_in_sector ?? 1} / {dna.peer_group_rank?.total_peers ?? 1}
                  </div>
                  <div className="text-[10px] text-slate-500 truncate">{dna.sector}</div>
                </div>
                <div className="rounded-xl border border-slate-800 bg-slate-900/60 p-3">
                  <div className="text-[10px] text-slate-400 uppercase">5Y / 14D ADR</div>
                  <div className="text-sm font-mono font-bold text-white mt-0.5">
                    ₹{dna.adr_14_rupees}
                  </div>
                  <div className="text-[10px] text-slate-500">5Y Avg: ₹{dna.adr_5y_rupees}</div>
                </div>
                <div className="rounded-xl border border-slate-800 bg-slate-900/60 p-3">
                  <div className="text-[10px] text-slate-400 uppercase">Macro / India VIX</div>
                  <div className="text-sm font-mono font-bold text-violet-300 mt-0.5">
                    VIX {forecast?.india_vix ?? dna.macro_cues?.india_vix ?? 14.2}
                  </div>
                  <div className="text-[10px] text-slate-500">
                    NASDAQ corr {dna.global_macro_correlations?.["^IXIC"] ?? 0.4}
                  </div>
                </div>
              </div>

              {/* Weather-Style 10-Day Forecast Strip */}
              {forecast && (
                <div className="rounded-xl border border-slate-800 bg-slate-900/60 p-4 space-y-3">
                  <div className="flex flex-wrap items-center justify-between gap-2">
                    <div>
                      <h3 className="text-xs font-bold uppercase tracking-wider text-slate-200">
                        10-Trading-Day Weather Forecast ({bundle.symbol})
                      </h3>
                      <p className="text-[11px] text-slate-400">
                        Cumulative 10-Day Floor: ₹{forecast.cumulative_floor} • Ceiling: ₹{forecast.cumulative_ceiling} • VIX Band Multiplier: {forecast.vix_band_multiplier}x
                      </p>
                    </div>
                    <span className="px-2.5 py-1 rounded-full text-[11px] font-mono bg-violet-500/15 text-violet-300 border border-violet-500/40">
                      Hit Rate: {dna.forecast_hit_rate_pct}%
                    </span>
                  </div>
                  <div className="grid grid-cols-2 sm:grid-cols-5 gap-2.5">
                    {(forecast.days || []).map((d: any) => (
                      <div
                        key={d.day}
                        className="rounded-lg border border-slate-800 bg-slate-950/70 p-2.5 space-y-1"
                      >
                        <div className="flex items-center justify-between text-[10px] font-mono">
                          <span className="font-bold text-slate-200">
                            D{d.day} ({d.weekday})
                          </span>
                          <span
                            className={
                              d.directional_bias === "BULLISH"
                                ? "text-emerald-400 font-bold"
                                : d.directional_bias === "BEARISH"
                                ? "text-rose-400 font-bold"
                                : "text-slate-400"
                            }
                          >
                            {d.directional_bias}
                          </span>
                        </div>
                        <div className="text-xs font-mono text-white font-semibold">
                          ₹{d.predicted_low} – ₹{d.predicted_high}
                        </div>
                        <div className="text-[10px] text-slate-400 font-mono">
                          Rng ₹{d.expected_range_rupees} • {d.probability_pct}%
                        </div>
                      </div>
                    ))}
                  </div>
                </div>
              )}

              {/* Backtest Summary */}
              {backtestRes && (
                <div className="rounded-xl border border-cyan-500/30 bg-cyan-950/20 p-4">
                  <h3 className="text-xs font-bold uppercase tracking-wider text-cyan-200 mb-2">
                    Historical Forecast Backtest (Exact Zerodha MIS Charges)
                  </h3>
                  <div className="grid grid-cols-2 md:grid-cols-5 gap-3 text-xs font-mono">
                    <div>
                      <span className="text-slate-400 block">Total Trades</span>
                      <span className="text-white font-bold">{backtestRes.total_trades}</span>
                    </div>
                    <div>
                      <span className="text-slate-400 block">Win Rate</span>
                      <span className="text-emerald-300 font-bold">{backtestRes.win_rate_pct}%</span>
                    </div>
                    <div>
                      <span className="text-slate-400 block">Profit Factor</span>
                      <span className="text-white font-bold">{backtestRes.profit_factor}</span>
                    </div>
                    <div>
                      <span className="text-slate-400 block">Max Drawdown</span>
                      <span className="text-rose-300 font-bold">₹{backtestRes.max_drawdown_rupees}</span>
                    </div>
                    <div>
                      <span className="text-slate-400 block">Net Rupee Profit</span>
                      <span
                        className={`font-bold ${
                          backtestRes.net_profit_rupees >= 0 ? "text-emerald-300" : "text-rose-300"
                        }`}
                      >
                        ₹{backtestRes.net_profit_rupees}
                      </span>
                    </div>
                  </div>
                </div>
              )}

              {/* Live Monitor + Self-Learning Autopsy Timeline */}
              <div className="rounded-xl border border-slate-800 bg-slate-900/60 p-4 space-y-3">
                <div className="flex flex-wrap items-center justify-between gap-3">
                  <div className="flex items-center gap-2">
                    <BookOpen className="h-4 w-4 text-emerald-400" />
                    <div>
                      <h3 className="text-xs font-bold uppercase tracking-wider text-slate-200">
                        15:35 IST Self-Learning Autopsy Timeline
                      </h3>
                      <p className="text-[11px] text-slate-400">
                        Compares Day 1 forecast vs actual OHLCV and recalibrates global/technical/filing weights.
                      </p>
                    </div>
                  </div>
                  <div className="flex items-center gap-2">
                    <button
                      type="button"
                      onClick={toggleLiveMonitor}
                      className={`px-3 py-1.5 rounded-lg text-xs font-bold border transition ${
                        dna.live_monitor_enabled
                          ? "bg-emerald-500/20 text-emerald-300 border-emerald-500/50"
                          : "bg-slate-800 text-slate-300 border-slate-700"
                      }`}
                    >
                      Live Monitor: {dna.live_monitor_enabled ? "ON" : "OFF"}
                    </button>
                    <button
                      type="button"
                      disabled={learning}
                      onClick={triggerLearnNow}
                      className="inline-flex items-center gap-1.5 px-3 py-1.5 rounded-lg bg-emerald-500/20 hover:bg-emerald-500/30 border border-emerald-500/40 text-emerald-200 text-xs font-semibold"
                    >
                      <Activity className="h-3.5 w-3.5" />
                      <span>{learning ? "Learning..." : "Learn Now"}</span>
                    </button>
                  </div>
                </div>

                {reports.length === 0 ? (
                  <p className="text-xs text-slate-500">
                    No autopsy reports yet. Click &ldquo;Learn Now&rdquo; or enable Live Monitor for automated 15:35 IST daily updates.
                  </p>
                ) : (
                  <div className="space-y-2">
                    {reports.slice(0, 5).map((rep: any, idx: number) => (
                      <div key={idx} className="rounded-lg border border-slate-800 bg-slate-950/70 p-3 text-xs space-y-1">
                        <div className="flex justify-between font-mono text-[11px]">
                          <span className="text-cyan-300 font-bold">
                            Range Accuracy: {rep.range_accuracy_pct}%
                          </span>
                          <span className="text-slate-500">{String(rep.evaluated_at_ist || "").slice(0, 19)}</span>
                        </div>
                        <p className="text-slate-200"><strong className="text-slate-400">What Happened:</strong> {rep.what_happened}</p>
                        <p className="text-slate-300"><strong className="text-slate-400">What Went Wrong:</strong> {rep.what_went_wrong}</p>
                        <p className="text-emerald-300"><strong className="text-slate-400">What It Learned:</strong> {rep.what_it_learned}</p>
                        <p className="text-violet-300"><strong className="text-slate-400">Rules Updated:</strong> {rep.rules_updated_for_future}</p>
                      </div>
                    ))}
                  </div>
                )}
              </div>
            </>
          )}
        </div>
      </div>
    </div>
  );
};
