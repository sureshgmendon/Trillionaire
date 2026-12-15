"use client";

import React, { useState, useEffect } from "react";
import {
  AlertTriangle,
  Bell,
  CheckCircle,
  Clock,
  ExternalLink,
  FileDown,
  Key,
  Lock,
  Radio,
  RefreshCw,
  Save,
  Send,
  Server,
  Shield,
  Sliders,
  Wifi,
  X,
  Zap,
} from "lucide-react";
import {
  DataFeederType,
  PipelineMilestones,
  RuntimeSettings,
  SentinelSummary,
  TradingMode,
  UpdateSettingsPayload,
} from "@/types/telemetry";
import { getApiBaseUrl } from "@/hooks/useTrillionaireStream";
import { StrategySettingsModal } from "@/components/StrategySettingsModal";

interface SettingsControlModalProps {
  isOpen: boolean;
  onClose: () => void;
  onSettingsSaved?: () => void;
  initialTab?: "execution" | "rules" | "broker" | "alerts";
  milestones?: PipelineMilestones | null;
  sentinelSummary?: SentinelSummary | null;
  tokenExpired?: boolean;
}

export const SettingsControlModal: React.FC<SettingsControlModalProps> = ({
  isOpen,
  onClose,
  onSettingsSaved,
  initialTab,
  milestones,
  sentinelSummary,
  tokenExpired = false,
}) => {
  const [loading, setLoading] = useState(false);
  const [saving, setSaving] = useState(false);
  const [downloadingDiag, setDownloadingDiag] = useState(false);
  const [currentSettings, setCurrentSettings] = useState<RuntimeSettings | null>(null);
  const [toastMsg, setToastMsg] = useState<{ type: "success" | "error"; text: string } | null>(null);

  // Form State
  const [tradingMode, setTradingMode] = useState<TradingMode>("PAPER");
  const [dataFeeder, setDataFeeder] = useState<DataFeederType>("ZERODHA_KITE");
  const [capitalTier, setCapitalTier] = useState<string>("TIER_0_PAPER");
  const [allocatedCapital, setAllocatedCapital] = useState<string>("500000");
  const [riskPerTradePct, setRiskPerTradePct] = useState<string>("0.35");
  const [minTradePrice, setMinTradePrice] = useState<string>("750");
  const [maxTradePrice, setMaxTradePrice] = useState<string>("100000");
  const [minDailyAdrRupees, setMinDailyAdrRupees] = useState<string>("10");
  const [maxDailyTrades, setMaxDailyTrades] = useState<string>("20");
  const [maxOpenPositions, setMaxOpenPositions] = useState<string>("5");
  const [maxPositionValueInr, setMaxPositionValueInr] = useState<string>("150000");
  const [minEntryConfidencePct, setMinEntryConfidencePct] = useState<string>("60");
  const [highConfidenceThresholdPct, setHighConfidenceThresholdPct] = useState<string>("80");
  const [enforceTop20Watchlist, setEnforceTop20Watchlist] = useState(false);
  const [enableProfitLock, setEnableProfitLock] = useState(true);
  const [whatsappPhone, setWhatsappPhone] = useState("");
  const [whatsappProvider, setWhatsappProvider] = useState<"callmebot" | "meta_cloud">("callmebot");
  const [whatsappApiKey, setWhatsappApiKey] = useState("");
  const [whatsappAlertsEnabled, setWhatsappAlertsEnabled] = useState(false);
  const [testingWhatsapp, setTestingWhatsapp] = useState(false);
  const [kiteApiKey, setKiteApiKey] = useState("");
  const [kiteApiSecret, setKiteApiSecret] = useState("");
  const [kiteUserId, setKiteUserId] = useState("");
  const [kitePassword, setKitePassword] = useState("");
  const [kiteTotpSecret, setKiteTotpSecret] = useState("");
  const [geminiApiKey, setGeminiApiKey] = useState("");
  const [telegramBotToken, setTelegramBotToken] = useState("");
  const [telegramChatId, setTelegramChatId] = useState("");
  const [enableTrendStrategy, setEnableTrendStrategy] = useState(true);
  const [enableMeanReversionStrategy, setEnableMeanReversionStrategy] = useState(true);
  const [enableRvolBreakoutStrategy, setEnableRvolBreakoutStrategy] = useState(true);
  const [enableGapFillStrategy, setEnableGapFillStrategy] = useState(true);
  const [enableProfitTradeManager, setEnableProfitTradeManager] = useState(true);
  const [enablePartialBooking, setEnablePartialBooking] = useState(true);
  const [enableLunchVolumeFilter, setEnableLunchVolumeFilter] = useState(true);
  const [enableVisionFilter, setEnableVisionFilter] = useState(true);
  const [enableNifty50Scalp, setEnableNifty50Scalp] = useState(true);
  const [enableEarlyTrendExit, setEnableEarlyTrendExit] = useState(false);
  const [entryStartTimeIst, setEntryStartTimeIst] = useState<"09:25" | "09:30">("09:25");

  const [activeTab, setActiveTab] = useState<"execution" | "rules" | "broker" | "alerts">(initialTab || "execution");
  const [confirmLiveMode, setConfirmLiveMode] = useState(false);
  const [strategyModalOpen, setStrategyModalOpen] = useState(false);

  const apiUrl = getApiBaseUrl();
  const adminKey = process.env.NEXT_PUBLIC_ADMIN_KEY || "trillionaire-local-admin-123";

  useEffect(() => {
    if (initialTab) {
      setActiveTab(initialTab);
    }
  }, [initialTab, isOpen]);

  // Fetch current runtime settings on modal open
  useEffect(() => {
    if (!isOpen) return;

    const fetchSettings = async () => {
      setLoading(true);
      try {
        const res = await fetch(`${apiUrl}/api/v1/settings`, {
          headers: { "X-API-Key": adminKey },
        });
        if (res.ok) {
          const data: RuntimeSettings = await res.json();
          setCurrentSettings(data);
          setTradingMode(data.trading_mode);
          setDataFeeder("ZERODHA_KITE");
          setCapitalTier(data.active_capital_tier);
          setAllocatedCapital(String(data.allocated_capital ?? 500000));
          setRiskPerTradePct(String(data.risk_per_trade_pct ?? 0.35));
          setMinTradePrice(String(data.min_stock_price ?? data.min_trade_price ?? 750));
          setMaxTradePrice(String(data.max_stock_price ?? data.max_trade_price ?? 100000));
          setMinDailyAdrRupees(String(data.min_daily_adr_rupees ?? data.min_daily_adr ?? 10));
          setMaxDailyTrades(String(data.max_daily_trades ?? 20));
          setMaxOpenPositions(String(data.max_open_positions ?? data.max_positions ?? 5));
          setMaxPositionValueInr(String(data.max_position_value_inr ?? data.max_single_trade_notional ?? 150000));
          const minConf = data.min_entry_confidence ?? 0.6;
          setMinEntryConfidencePct(String(Math.round((minConf <= 1 ? minConf * 100 : minConf) * 10) / 10));
          const highConf = data.high_confidence_threshold ?? 0.8;
          setHighConfidenceThresholdPct(String(Math.round((highConf <= 1 ? highConf * 100 : highConf) * 10) / 10));
          setEnforceTop20Watchlist(data.enforce_top20_watchlist ?? false);
          setEnableProfitLock(data.enable_profit_lock ?? true);
          setKiteUserId(data.kite_user_id || "");
          setEnableTrendStrategy(data.enable_trend_momentum ?? data.enable_trend_strategy ?? true);
          setEnableMeanReversionStrategy(data.enable_mean_reversion ?? data.enable_mean_reversion_strategy ?? true);
          setEnableRvolBreakoutStrategy(data.enable_high_rvol_breakout ?? data.enable_rvol_breakout_strategy ?? true);
          setEnableGapFillStrategy(data.enable_morning_gap_fill ?? data.enable_gap_fill_strategy ?? true);
          setEnableProfitTradeManager(data.enable_profit_only_watcher ?? data.enable_profit_trade_manager ?? true);
          setEnablePartialBooking(data.enable_partial_booking ?? true);
          setEnableLunchVolumeFilter(data.enable_lunch_volume_filter ?? true);
          setEnableVisionFilter(data.enable_vision_filter ?? true);
          setEnableNifty50Scalp(data.enable_nifty50_scalp ?? true);
          setEnableEarlyTrendExit(data.enable_early_trend_exit ?? false);
          setEntryStartTimeIst(data.entry_start_time_ist === "09:30" ? "09:30" : "09:25");
          setWhatsappPhone(data.whatsapp_phone || "");
          setWhatsappProvider(data.whatsapp_provider === "meta_cloud" ? "meta_cloud" : "callmebot");
          setWhatsappAlertsEnabled(Boolean(data.whatsapp_alerts_enabled));
        } else {
          setToastMsg({ type: "error", text: "Failed to load settings from engine API" });
        }
      } catch (e: any) {
        setToastMsg({ type: "error", text: `Connection error: ${e.message}` });
      } finally {
        setLoading(false);
      }
    };

    fetchSettings();
  }, [isOpen, apiUrl, adminKey]);

  if (!isOpen) return null;

  const handleSave = async () => {
    if (tradingMode === "LIVE" && currentSettings?.trading_mode !== "LIVE" && !confirmLiveMode) {
      setConfirmLiveMode(true);
      return;
    }

    setSaving(true);
    setToastMsg(null);

    const payload: UpdateSettingsPayload = {
      trading_mode: tradingMode,
      data_feeder: dataFeeder,
      active_capital_tier: capitalTier,
      enable_profit_lock: enableProfitLock,
      enforce_top20_watchlist: enforceTop20Watchlist,
      enable_trend_strategy: enableTrendStrategy,
      enable_trend_momentum: enableTrendStrategy,
      enable_mean_reversion_strategy: enableMeanReversionStrategy,
      enable_mean_reversion: enableMeanReversionStrategy,
      enable_rvol_breakout_strategy: enableRvolBreakoutStrategy,
      enable_high_rvol_breakout: enableRvolBreakoutStrategy,
      enable_gap_fill_strategy: enableGapFillStrategy,
      enable_morning_gap_fill: enableGapFillStrategy,
      enable_profit_trade_manager: enableProfitTradeManager,
      enable_profit_only_watcher: enableProfitTradeManager,
      enable_partial_booking: enablePartialBooking,
      enable_lunch_volume_filter: enableLunchVolumeFilter,
      enable_vision_filter: enableVisionFilter,
      enable_nifty50_scalp: enableNifty50Scalp,
      enable_early_trend_exit: enableEarlyTrendExit,
      entry_start_time_ist: entryStartTimeIst,
      whatsapp_phone: whatsappPhone.trim(),
      whatsapp_provider: whatsappProvider,
      whatsapp_alerts_enabled: whatsappAlertsEnabled,
    };

    const parsedCapital = parseFloat(allocatedCapital);
    if (!Number.isNaN(parsedCapital) && parsedCapital > 0) {
      payload.allocated_capital = parsedCapital;
    }
    const parsedRiskPct = parseFloat(riskPerTradePct);
    if (!Number.isNaN(parsedRiskPct) && parsedRiskPct > 0) {
      payload.risk_per_trade_pct = parsedRiskPct;
    }
    const parsedMinPrice = parseFloat(minTradePrice);
    if (!Number.isNaN(parsedMinPrice) && parsedMinPrice >= 0) {
      payload.min_stock_price = parsedMinPrice;
      payload.min_trade_price = parsedMinPrice;
    }
    const parsedMaxPrice = parseFloat(maxTradePrice);
    if (!Number.isNaN(parsedMaxPrice) && parsedMaxPrice > 0) {
      payload.max_stock_price = parsedMaxPrice;
      payload.max_trade_price = parsedMaxPrice;
    }
    const parsedMinAdr = parseFloat(minDailyAdrRupees);
    if (!Number.isNaN(parsedMinAdr) && parsedMinAdr >= 0) {
      payload.min_daily_adr_rupees = parsedMinAdr;
      payload.min_daily_adr = parsedMinAdr;
    }
    const parsedMaxDaily = parseInt(maxDailyTrades, 10);
    if (!Number.isNaN(parsedMaxDaily) && parsedMaxDaily >= 0) {
      payload.max_daily_trades = parsedMaxDaily;
    }
    const parsedMaxOpen = parseInt(maxOpenPositions, 10);
    if (!Number.isNaN(parsedMaxOpen) && parsedMaxOpen >= 1) {
      payload.max_open_positions = parsedMaxOpen;
      payload.max_positions = parsedMaxOpen;
    }
    const parsedMaxVal = parseFloat(maxPositionValueInr);
    if (!Number.isNaN(parsedMaxVal) && parsedMaxVal > 0) {
      payload.max_position_value_inr = parsedMaxVal;
      payload.max_single_trade_notional = parsedMaxVal;
    }
    const parsedMinConf = parseFloat(minEntryConfidencePct);
    if (!Number.isNaN(parsedMinConf) && parsedMinConf >= 0) {
      payload.min_entry_confidence = parsedMinConf > 1 ? parsedMinConf / 100 : parsedMinConf;
    }
    const parsedHighConf = parseFloat(highConfidenceThresholdPct);
    if (!Number.isNaN(parsedHighConf) && parsedHighConf >= 0) {
      payload.high_confidence_threshold = parsedHighConf > 1 ? parsedHighConf / 100 : parsedHighConf;
    }
    if (whatsappApiKey.trim()) payload.whatsapp_api_key = whatsappApiKey.trim();

    if (kiteApiKey.trim()) payload.kite_api_key = kiteApiKey.trim();
    if (kiteApiSecret.trim()) payload.kite_api_secret = kiteApiSecret.trim();
    if (kiteUserId.trim()) payload.kite_user_id = kiteUserId.trim();
    if (kitePassword.trim()) payload.kite_password = kitePassword.trim();
    if (kiteTotpSecret.trim()) payload.kite_totp_secret = kiteTotpSecret.trim();
    if (geminiApiKey.trim()) payload.gemini_api_key = geminiApiKey.trim();
    if (telegramBotToken.trim()) payload.telegram_bot_token = telegramBotToken.trim();
    if (telegramChatId.trim()) payload.telegram_chat_id = telegramChatId.trim();

    try {
      const res = await fetch(`${apiUrl}/api/v1/settings`, {
        method: "POST",
        headers: {
          "Content-Type": "application/json",
          "X-API-Key": adminKey,
        },
        body: JSON.stringify(payload),
      });

      if (res.ok) {
        const data = await res.json();
        setCurrentSettings(data.settings);
        setToastMsg({ type: "success", text: "Live rules & settings applied immediately!" });
        // Clear sensitive input fields after save
        setKiteApiKey("");
        setKiteApiSecret("");
        setKitePassword("");
        setKiteTotpSecret("");
        setGeminiApiKey("");
        setTelegramBotToken("");
        setWhatsappApiKey("");
        setConfirmLiveMode(false);
        if (onSettingsSaved) onSettingsSaved();
        setTimeout(() => setToastMsg(null), 4000);
      } else {
        const err = await res.json();
        setToastMsg({ type: "error", text: err.detail || "Failed to persist settings" });
      }
    } catch (e: any) {
      setToastMsg({ type: "error", text: `Save error: ${e.message}` });
    } finally {
      setSaving(false);
    }
  };

  const handleTestWhatsapp = async () => {
    setTestingWhatsapp(true);
    setToastMsg(null);
    try {
      const res = await fetch(`${apiUrl}/api/v1/watchdog/test-whatsapp`, {
        method: "POST",
        headers: {
          "Content-Type": "application/json",
          "X-API-Key": adminKey,
        },
        body: JSON.stringify({
          phone: whatsappPhone.trim() || undefined,
          provider: whatsappProvider,
          api_key: whatsappApiKey.trim() || undefined,
        }),
      });
      const data = await res.json().catch(() => ({}));
      if (res.ok && data.ok) {
        setToastMsg({ type: "success", text: "Test WhatsApp alert sent! Check your phone." });
      } else {
        setToastMsg({
          type: "error",
          text: data.detail || data.error || "WhatsApp test failed — verify Phone & API Key.",
        });
      }
    } catch (e: any) {
      setToastMsg({ type: "error", text: `WhatsApp test error: ${e.message}` });
    } finally {
      setTestingWhatsapp(false);
    }
  };

  const handleDownloadDiagnostics = async () => {
    setDownloadingDiag(true);
    try {
      const res = await fetch(`${apiUrl}/api/v1/diagnostics/bundle?format=text`, {
        headers: {
          "X-API-Key": adminKey,
          Accept: "text/plain",
        },
      });
      if (!res.ok) {
        const errText = await res.text().catch(() => res.statusText);
        setToastMsg({ type: "error", text: `Diagnostics error (${res.status}): ${errText}` });
        return;
      }

      const textBody = await res.text();
      const cdHeader = res.headers.get("Content-Disposition") || "";
      const match = cdHeader.match(/filename="?([^"]+)"?/i);
      let filename = match?.[1];
      if (!filename) {
        const parts = new Intl.DateTimeFormat("en-GB", {
          timeZone: "Asia/Kolkata",
          year: "numeric",
          month: "2-digit",
          day: "2-digit",
          hour: "2-digit",
          minute: "2-digit",
          hour12: false,
        }).formatToParts(new Date());
        const map = Object.fromEntries(parts.map((p) => [p.type, p.value]));
        filename = `trillionaire_diagnostics_${map.year}-${map.month}-${map.day}_${map.hour}${map.minute}.txt`;
      }

      const blob = new Blob([textBody], { type: "text/plain;charset=utf-8" });
      const url = URL.createObjectURL(blob);
      const anchor = document.createElement("a");
      anchor.href = url;
      anchor.download = filename;
      document.body.appendChild(anchor);
      anchor.click();
      anchor.remove();
      URL.revokeObjectURL(url);

      setToastMsg({ type: "success", text: `Downloaded ${filename}` });
      setTimeout(() => setToastMsg(null), 4000);
    } catch (e: any) {
      setToastMsg({ type: "error", text: `Download error: ${e.message}` });
    } finally {
      setDownloadingDiag(false);
    }
  };

  return (
    <div className="fixed inset-x-0 bottom-0 top-[var(--top-bar-height,62px)] z-[55] flex items-center justify-center p-4 bg-slate-950/80 backdrop-blur-sm select-none">
      <div className="bg-cockpit-card border border-cockpit-borderBright rounded-xl w-full max-w-6xl h-[86vh] max-h-[86vh] flex flex-col shadow-2xl shadow-cockpit-blue/10 overflow-hidden animate-in fade-in zoom-in-95 duration-150">
        {/* Header */}
        <div className="h-14 shrink-0 px-6 border-b border-cockpit-border flex items-center justify-between bg-cockpit-surface/80">
          <div className="flex items-center space-x-2.5">
            <div className="h-8 w-8 rounded-lg bg-cockpit-blue/10 border border-cockpit-blue/30 flex items-center justify-center">
              <Sliders className="h-4 w-4 text-cockpit-blue" />
            </div>
            <div>
              <h2 className="text-sm font-bold text-white tracking-wide">SETTINGS & CREDENTIALS</h2>
              <p className="text-[11px] text-cockpit-muted">Runtime Mode, Sizing Tier & Broker Secrets</p>
            </div>
          </div>
          <div className="flex items-center space-x-2">
            <button
              type="button"
              onClick={() => setStrategyModalOpen(true)}
              className="px-3 py-1.5 rounded-lg bg-cyan-500/15 hover:bg-cyan-500/25 border border-cyan-500/40 text-cyan-200 text-xs font-bold flex items-center space-x-1.5 transition"
            >
              <Sliders className="h-3.5 w-3.5" />
              <span>Strategy Settings</span>
            </button>
            <button
              onClick={onClose}
              className="p-1.5 rounded-lg text-cockpit-muted hover:text-white hover:bg-cockpit-hover transition"
            >
              <X className="h-5 w-5" />
            </button>
          </div>
        </div>

        {/* Tab Navigation */}
        <div className="shrink-0 flex flex-wrap border-b border-cockpit-border bg-cockpit-surface/40 px-6">
          <button
            onClick={() => setActiveTab("execution")}
            className={`py-2.5 px-4 text-xs font-medium border-b-2 transition flex items-center space-x-1.5 ${
              activeTab === "execution"
                ? "border-cockpit-blue text-cockpit-blue font-bold"
                : "border-transparent text-cockpit-muted hover:text-white"
            }`}
          >
            <Server className="h-3.5 w-3.5" />
            <span>Execution & Capital</span>
          </button>

          <button
            onClick={() => setActiveTab("rules")}
            className={`py-2.5 px-4 text-xs font-medium border-b-2 transition flex items-center space-x-1.5 ${
              activeTab === "rules"
                ? "border-emerald-400 text-emerald-300 font-bold"
                : "border-transparent text-cockpit-muted hover:text-white"
            }`}
          >
            <Shield className="h-3.5 w-3.5" />
            <span>Rules & Strategies</span>
          </button>

          <button
            onClick={() => setActiveTab("broker")}
            className={`py-2.5 px-4 text-xs font-medium border-b-2 transition flex items-center space-x-1.5 ${
              activeTab === "broker"
                ? "border-cockpit-blue text-cockpit-blue font-bold"
                : "border-transparent text-cockpit-muted hover:text-white"
            }`}
          >
            <Radio className="h-3.5 w-3.5" />
            <span>Feeder & Broker</span>
            {currentSettings?.has_kite_key ? (
              <span className="h-1.5 w-1.5 rounded-full bg-cockpit-green" />
            ) : null}
          </button>

          <button
            onClick={() => setActiveTab("alerts")}
            className={`py-2.5 px-4 text-xs font-medium border-b-2 transition flex items-center space-x-1.5 ${
              activeTab === "alerts"
                ? "border-cockpit-blue text-cockpit-blue font-bold"
                : "border-transparent text-cockpit-muted hover:text-white"
            }`}
          >
            <Zap className="h-3.5 w-3.5" />
            <span>Sentinel & Telegram</span>
            {currentSettings?.has_gemini_key && (
              <span className="h-1.5 w-1.5 rounded-full bg-cockpit-green" />
            )}
          </button>
        </div>

        {/* Modal Body */}
        <div className="flex-1 min-h-0 overflow-y-auto p-6 space-y-5 text-xs font-mono">
          {loading ? (
            <div className="h-64 flex flex-col items-center justify-center space-y-3 text-cockpit-muted">
              <RefreshCw className="h-6 w-6 animate-spin text-cockpit-blue" />
              <span>Loading runtime settings...</span>
            </div>
          ) : (
            <>
              {/* Tab 1: Execution & Capital */}
              {activeTab === "execution" && (
                <div className="space-y-5">
                  {/* Trading Mode */}
                  <div>
                    <label className="text-[11px] font-bold text-cockpit-muted uppercase tracking-wider block mb-2">
                      Trading Mode
                    </label>
                    <div className="grid grid-cols-3 gap-3">
                      {(["REPLAY", "PAPER", "LIVE"] as TradingMode[]).map((mode) => (
                        <button
                          key={mode}
                          type="button"
                          onClick={() => setTradingMode(mode)}
                          className={`p-3 rounded-lg border text-left transition flex flex-col justify-between ${
                            tradingMode === mode
                              ? mode === "LIVE"
                                ? "bg-cockpit-green/10 border-cockpit-green text-cockpit-green shadow-md shadow-cockpit-green/10"
                                : mode === "REPLAY"
                                ? "bg-cockpit-purple/10 border-cockpit-purple text-cockpit-purple shadow-md shadow-cockpit-purple/10"
                                : "bg-cockpit-blue/10 border-cockpit-blue text-cockpit-blue shadow-md shadow-cockpit-blue/10"
                              : "bg-cockpit-surface border-cockpit-border text-cockpit-muted hover:border-cockpit-borderBright"
                          }`}
                        >
                          <div className="font-bold text-xs uppercase mb-1">{mode}</div>
                          <div className="text-[10px] opacity-80 font-sans leading-tight">
                            {mode === "REPLAY"
                              ? "Offline historical tick replayer"
                              : mode === "PAPER"
                              ? "Live NSE ticks, virtual money"
                              : "Real Zerodha broker orders"}
                          </div>
                        </button>
                      ))}
                    </div>

                    {tradingMode === "LIVE" && (
                      <div className="mt-3 p-3 rounded-lg bg-cockpit-amber/10 border border-cockpit-amber/40 text-cockpit-amber text-[11px] leading-relaxed flex items-start space-x-2">
                        <AlertTriangle className="h-4 w-4 shrink-0 mt-0.5" />
                        <div>
                          <b>CAUTION: LIVE BROKER EXECUTION SELECTED.</b> Orders will be submitted directly to
                          Zerodha Kite Connect as real MIS trades subject to statutory charges and market risks.
                        </div>
                      </div>
                    )}
                  </div>

                  {/* Capital Tier */}
                  <div>
                    <label className="text-[11px] font-bold text-cockpit-muted uppercase tracking-wider block mb-2">
                      Active Capital Tier (Risk Sizing)
                    </label>
                    <div className="grid grid-cols-2 gap-3">
                      {[
                        { id: "TIER_0_PAPER", name: "TIER 0 (PAPER)", cap: "₹5,00,000 Virtual", pos: `${maxOpenPositions || 5} Open (${maxDailyTrades === "0" ? "∞" : maxDailyTrades || 20}/Day)` },
                        { id: "TIER_1_MICRO", name: "TIER 1 (MICRO)", cap: "₹1,00,000 Live", pos: "Max 2 Pos" },
                        { id: "TIER_2_GROWTH", name: "TIER 2 (GROWTH)", cap: "₹5,00,000 Live", pos: "Max 3 Pos" },
                        { id: "TIER_3_SCALE", name: "TIER 3 (SCALE)", cap: "₹10,00,000 Live", pos: "Max 4 Pos" },
                      ].map((tier) => (
                        <button
                          key={tier.id}
                          type="button"
                          onClick={() => setCapitalTier(tier.id)}
                          className={`p-3 rounded-lg border text-left transition flex items-center justify-between ${
                            capitalTier === tier.id
                              ? "bg-cockpit-blue/10 border-cockpit-blue text-white shadow-md shadow-cockpit-blue/10"
                              : "bg-cockpit-surface border-cockpit-border text-cockpit-muted hover:border-cockpit-borderBright"
                          }`}
                        >
                          <div>
                            <div className="font-bold text-xs">{tier.name}</div>
                            <div className="text-[10px] text-cockpit-blue">{tier.cap}</div>
                          </div>
                          <span className="text-[10px] text-cockpit-muted font-mono">{tier.pos}</span>
                        </button>
                      ))}
                    </div>

                    {/* Allocated Capital & Risk-per-Trade Persistence */}
                    <div className="grid grid-cols-2 gap-3 mt-3">
                      <div className="bg-cockpit-surface border border-cockpit-border rounded-lg p-3">
                        <label className="block text-[10px] font-bold text-cockpit-muted uppercase mb-1">
                          Allocated Capital (₹)
                        </label>
                        <input
                          type="number"
                          min="1000"
                          step="1000"
                          value={allocatedCapital}
                          onChange={(e) => setAllocatedCapital(e.target.value)}
                          className="w-full px-2.5 py-1.5 rounded bg-cockpit-bg border border-cockpit-border text-white text-xs font-mono focus:outline-none focus:border-cockpit-blue"
                        />
                      </div>
                      <div className="bg-cockpit-surface border border-cockpit-border rounded-lg p-3">
                        <label className="block text-[10px] font-bold text-cockpit-muted uppercase mb-1">
                          Risk Per Trade (%)
                        </label>
                        <input
                          type="number"
                          min="0.05"
                          max="5.0"
                          step="0.05"
                          value={riskPerTradePct}
                          onChange={(e) => setRiskPerTradePct(e.target.value)}
                          className="w-full px-2.5 py-1.5 rounded bg-cockpit-bg border border-cockpit-border text-white text-xs font-mono focus:outline-none focus:border-cockpit-blue"
                        />
                      </div>
                      <div className="bg-cockpit-surface border border-cockpit-border rounded-lg p-3">
                        <label className="block text-[10px] font-bold text-cockpit-muted uppercase mb-1">
                          Min Stock Price (₹)
                        </label>
                        <input
                          type="number"
                          min="0"
                          step="50"
                          value={minTradePrice}
                          onChange={(e) => setMinTradePrice(e.target.value)}
                          className="w-full px-2.5 py-1.5 rounded bg-cockpit-bg border border-cockpit-border text-white text-xs font-mono focus:outline-none focus:border-cockpit-blue"
                        />
                      </div>
                      <div className="bg-cockpit-surface border border-cockpit-border rounded-lg p-3">
                        <label className="block text-[10px] font-bold text-cockpit-muted uppercase mb-1">
                          Max Stock Price (₹)
                        </label>
                        <input
                          type="number"
                          min="100"
                          step="100"
                          value={maxTradePrice}
                          onChange={(e) => setMaxTradePrice(e.target.value)}
                          className="w-full px-2.5 py-1.5 rounded bg-cockpit-bg border border-cockpit-border text-white text-xs font-mono focus:outline-none focus:border-cockpit-blue"
                        />
                      </div>
                      <div className="bg-cockpit-surface border border-cockpit-border rounded-lg p-3">
                        <label className="block text-[10px] font-bold text-cockpit-muted uppercase mb-1">
                          Min Daily Swing / ADR (₹)
                        </label>
                        <input
                          type="number"
                          min="0"
                          step="1"
                          value={minDailyAdrRupees}
                          onChange={(e) => setMinDailyAdrRupees(e.target.value)}
                          className="w-full px-2.5 py-1.5 rounded bg-cockpit-bg border border-cockpit-border text-white text-xs font-mono focus:outline-none focus:border-cockpit-blue"
                        />
                      </div>
                      <button
                        type="button"
                        onClick={() => setActiveTab("rules")}
                        className="bg-emerald-500/10 hover:bg-emerald-500/20 border border-emerald-500/40 rounded-lg p-3 text-left transition flex flex-col justify-center"
                      >
                        <span className="text-[11px] font-bold text-emerald-300">Open Live Rules & Strategies →</span>
                        <span className="text-[10px] text-slate-300 font-sans mt-0.5">
                          Trade limits, confidence %, 5 strategies, safety boosters & WhatsApp alerts
                        </span>
                      </button>
                    </div>
                  </div>
                </div>
              )}

              {/* Tab 2: Live Rules & Strategies Control Center */}
              {activeTab === "rules" && (
                <div className="space-y-5">
                  {/* Trade Limits & Price Controls */}
                  <div className="bg-slate-950/70 border border-cockpit-border rounded-xl p-4 space-y-3">
                    <div className="flex items-center justify-between">
                      <label className="text-[11px] font-bold text-cockpit-muted uppercase tracking-wider">
                        Trade Limits, Price Band & Confidence Rules
                      </label>
                      <span className="text-[10px] text-emerald-400 font-mono">Saved to runtime_rules.json • Live Hot-Reload</span>
                    </div>

                    <div className="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-3 gap-3">
                      <div className="bg-cockpit-surface border border-cockpit-border rounded-lg p-3">
                        <label className="block text-[10px] font-bold text-white uppercase mb-0.5">
                          Max Trades Per Day
                        </label>
                        <p className="text-[10px] text-slate-400 font-sans mb-2">
                          Daily new entry cap (set 0 for unlimited).
                        </p>
                        <input
                          type="number"
                          min="0"
                          step="1"
                          value={maxDailyTrades}
                          onChange={(e) => setMaxDailyTrades(e.target.value)}
                          className="w-full px-2.5 py-1.5 rounded bg-cockpit-bg border border-cockpit-border text-white text-xs font-mono focus:outline-none focus:border-cockpit-blue"
                        />
                      </div>

                      <div className="bg-cockpit-surface border border-cockpit-border rounded-lg p-3">
                        <label className="block text-[10px] font-bold text-white uppercase mb-0.5">
                          Max Open Trades at Once
                        </label>
                        <p className="text-[10px] text-slate-400 font-sans mb-2">
                          Maximum simultaneous active positions.
                        </p>
                        <input
                          type="number"
                          min="1"
                          step="1"
                          value={maxOpenPositions}
                          onChange={(e) => setMaxOpenPositions(e.target.value)}
                          className="w-full px-2.5 py-1.5 rounded bg-cockpit-bg border border-cockpit-border text-white text-xs font-mono focus:outline-none focus:border-cockpit-blue"
                        />
                      </div>

                      <div className="bg-cockpit-surface border border-cockpit-border rounded-lg p-3">
                        <label className="block text-[10px] font-bold text-white uppercase mb-0.5">
                          Max Position Value (₹)
                        </label>
                        <p className="text-[10px] text-slate-400 font-sans mb-2">
                          Maximum rupee notional size per single trade.
                        </p>
                        <input
                          type="number"
                          min="5000"
                          step="5000"
                          value={maxPositionValueInr}
                          onChange={(e) => setMaxPositionValueInr(e.target.value)}
                          className="w-full px-2.5 py-1.5 rounded bg-cockpit-bg border border-cockpit-border text-white text-xs font-mono focus:outline-none focus:border-cockpit-blue"
                        />
                      </div>

                      <div className="bg-cockpit-surface border border-cockpit-border rounded-lg p-3">
                        <label className="block text-[10px] font-bold text-white uppercase mb-0.5">
                          Min Stock Price (₹)
                        </label>
                        <p className="text-[10px] text-slate-400 font-sans mb-2">
                          Lowest stock price allowed (default ₹750).
                        </p>
                        <input
                          type="number"
                          min="0"
                          step="50"
                          value={minTradePrice}
                          onChange={(e) => setMinTradePrice(e.target.value)}
                          className="w-full px-2.5 py-1.5 rounded bg-cockpit-bg border border-cockpit-border text-white text-xs font-mono focus:outline-none focus:border-cockpit-blue"
                        />
                      </div>

                      <div className="bg-cockpit-surface border border-cockpit-border rounded-lg p-3">
                        <label className="block text-[10px] font-bold text-white uppercase mb-0.5">
                          Max Stock Price (₹)
                        </label>
                        <p className="text-[10px] text-slate-400 font-sans mb-2">
                          Highest stock price allowed (default ₹1,00,000).
                        </p>
                        <input
                          type="number"
                          min="100"
                          step="500"
                          value={maxTradePrice}
                          onChange={(e) => setMaxTradePrice(e.target.value)}
                          className="w-full px-2.5 py-1.5 rounded bg-cockpit-bg border border-cockpit-border text-white text-xs font-mono focus:outline-none focus:border-cockpit-blue"
                        />
                      </div>

                      <div className="bg-cockpit-surface border border-cockpit-border rounded-lg p-3">
                        <label className="block text-[10px] font-bold text-white uppercase mb-0.5">
                          Minimum Daily Movement (₹)
                        </label>
                        <p className="text-[10px] text-slate-400 font-sans mb-2">
                          Minimum 14-day Average Daily Range (ADR).
                        </p>
                        <input
                          type="number"
                          min="0"
                          step="1"
                          value={minDailyAdrRupees}
                          onChange={(e) => setMinDailyAdrRupees(e.target.value)}
                          className="w-full px-2.5 py-1.5 rounded bg-cockpit-bg border border-cockpit-border text-white text-xs font-mono focus:outline-none focus:border-cockpit-blue"
                        />
                      </div>

                      <div className="bg-cockpit-surface border border-cockpit-border rounded-lg p-3">
                        <label className="block text-[10px] font-bold text-white uppercase mb-0.5">
                          Risk Per Trade (%)
                        </label>
                        <p className="text-[10px] text-slate-400 font-sans mb-2">
                          Capital % risked per 1R Stop-Loss (default 0.35%).
                        </p>
                        <input
                          type="number"
                          min="0.05"
                          max="5.0"
                          step="0.05"
                          value={riskPerTradePct}
                          onChange={(e) => setRiskPerTradePct(e.target.value)}
                          className="w-full px-2.5 py-1.5 rounded bg-cockpit-bg border border-cockpit-border text-white text-xs font-mono focus:outline-none focus:border-cockpit-blue"
                        />
                      </div>

                      <div className="bg-cockpit-surface border border-cockpit-border rounded-lg p-3">
                        <label className="block text-[10px] font-bold text-white uppercase mb-0.5">
                          Minimum Entry Confidence (%)
                        </label>
                        <p className="text-[10px] text-slate-400 font-sans mb-2">
                          Blocks new trades scoring below this % (default 60%).
                        </p>
                        <input
                          type="number"
                          min="0"
                          max="100"
                          step="5"
                          value={minEntryConfidencePct}
                          onChange={(e) => setMinEntryConfidencePct(e.target.value)}
                          className="w-full px-2.5 py-1.5 rounded bg-cockpit-bg border border-cockpit-border text-white text-xs font-mono focus:outline-none focus:border-cockpit-blue"
                        />
                      </div>

                      <div className="bg-cockpit-surface border border-cockpit-border rounded-lg p-3">
                        <label className="block text-[10px] font-bold text-white uppercase mb-0.5">
                          High-Confidence Ride Threshold (%)
                        </label>
                        <p className="text-[10px] text-slate-400 font-sans mb-2">
                          Trades ≥ this % skip early exits &amp; ride full Target (default 80%).
                        </p>
                        <input
                          type="number"
                          min="50"
                          max="100"
                          step="5"
                          value={highConfidenceThresholdPct}
                          onChange={(e) => setHighConfidenceThresholdPct(e.target.value)}
                          className="w-full px-2.5 py-1.5 rounded bg-cockpit-bg border border-cockpit-border text-white text-xs font-mono focus:outline-none focus:border-cockpit-blue"
                        />
                      </div>
                    </div>
                  </div>

                  {/* 5 Trading Strategies (Enable / Disable) */}
                  <div className="bg-slate-950/70 border border-cockpit-border rounded-xl p-4 space-y-3">
                    <div className="flex items-center justify-between">
                      <label className="text-[11px] font-bold text-cockpit-muted uppercase tracking-wider">
                        5 Trading Strategies (ON / OFF)
                      </label>
                      <span className="text-[10px] text-cyan-400 font-mono">Instant Candle-Close Effect</span>
                    </div>
                    <div className="space-y-2">
                      {[
                        {
                          key: "enable_trend_momentum",
                          label: "Trend Momentum",
                          desc: "Joins strong 5-minute opening range breakouts aligned with sector momentum.",
                          val: enableTrendStrategy,
                          setter: setEnableTrendStrategy,
                        },
                        {
                          key: "enable_mean_reversion",
                          label: "Mean Reversion",
                          desc: "Fades overextended intraday stretches back toward VWAP on low-ADX stocks.",
                          val: enableMeanReversionStrategy,
                          setter: setEnableMeanReversionStrategy,
                        },
                        {
                          key: "enable_high_rvol_breakout",
                          label: "High-Volume Breakout",
                          desc: "Captures institutional volume surges (RVOL >= 2.0) breaking key intraday levels.",
                          val: enableRvolBreakoutStrategy,
                          setter: setEnableRvolBreakoutStrategy,
                        },
                        {
                          key: "enable_morning_gap_fill",
                          label: "Morning Gap-Fill",
                          desc: "Trades morning opening gaps (09:30–11:00 IST) reverting toward prior close.",
                          val: enableGapFillStrategy,
                          setter: setEnableGapFillStrategy,
                        },
                        {
                          key: "enable_nifty50_scalp",
                          label: "Quick Scalp",
                          desc: "Fast 1-minute pullback scalps on liquid NIFTY 50 leaders with 30m+1h MACD agreement.",
                          val: enableNifty50Scalp,
                          setter: setEnableNifty50Scalp,
                        },
                      ].map((item) => (
                        <div
                          key={item.key}
                          className="p-2.5 rounded-lg bg-cockpit-surface border border-cockpit-border flex items-center justify-between gap-3"
                        >
                          <div className="min-w-0">
                            <div className="text-xs font-bold text-white">{item.label}</div>
                            <div className="text-[11px] text-slate-400 font-sans leading-snug">
                              {item.desc}
                            </div>
                          </div>
                          <button
                            type="button"
                            onClick={() => item.setter(!item.val)}
                            aria-pressed={item.val}
                            className={`px-3 py-1 rounded-full text-[11px] font-bold border shrink-0 transition ${
                              item.val
                                ? "bg-emerald-500/20 text-emerald-300 border-emerald-500/50"
                                : "bg-slate-800 text-slate-400 border-slate-700"
                            }`}
                          >
                            {item.val ? "ON" : "OFF"}
                          </button>
                        </div>
                      ))}
                    </div>
                  </div>

                  {/* 5 Safety Boosters + Guardrails */}
                  <div className="bg-slate-950/70 border border-cockpit-border rounded-xl p-4 space-y-3">
                    <div className="flex items-center justify-between">
                      <label className="text-[11px] font-bold text-cockpit-muted uppercase tracking-wider">
                        5 Safety Boosters &amp; Session Guardrails
                      </label>
                      <span className="text-[10px] text-cyan-400 font-mono">Live Hot-Reload</span>
                    </div>

                    <div className="p-2.5 rounded-lg bg-cockpit-surface border border-cockpit-border flex items-center justify-between gap-3">
                      <div className="min-w-0">
                        <div className="text-xs font-bold text-white">Opening Bell Start Time (IST)</div>
                        <div className="text-[11px] text-slate-400 font-sans">
                          Sets earliest morning time (09:25 or 09:30 IST) when new intraday entries can fire.
                        </div>
                      </div>
                      <div className="flex items-center space-x-1.5 shrink-0">
                        {(["09:25", "09:30"] as const).map((tVal) => (
                          <button
                            key={tVal}
                            type="button"
                            onClick={() => setEntryStartTimeIst(tVal)}
                            className={`px-2.5 py-1 rounded text-[11px] font-bold border transition ${
                              entryStartTimeIst === tVal
                                ? "bg-cockpit-blue/20 text-cockpit-blue border-cockpit-blue"
                                : "bg-cockpit-bg text-cockpit-muted border-cockpit-border hover:text-white"
                            }`}
                          >
                            {tVal} IST
                          </button>
                        ))}
                      </div>
                    </div>

                    <div className="space-y-2">
                      {[
                        {
                          key: "enable_profit_only_watcher",
                          label: "Profit-Only Watcher",
                          desc: "On winning standard trades: steps SL halfway at 50% to TP and extends TP +1R when momentum surges.",
                          val: enableProfitTradeManager,
                          setter: setEnableProfitTradeManager,
                        },
                        {
                          key: "enable_partial_booking",
                          label: "50% Partial Booking",
                          desc: "Books half of shares at +1R profit on standard trades (< High Confidence) and moves SL to breakeven.",
                          val: enablePartialBooking,
                          setter: setEnablePartialBooking,
                        },
                        {
                          key: "enable_early_trend_exit",
                          label: "Early Trend Exit",
                          desc: "Exits standard positions early on M5 close if stock crosses back across VWAP and sector flips against trade.",
                          val: enableEarlyTrendExit,
                          setter: setEnableEarlyTrendExit,
                        },
                        {
                          key: "enable_lunch_volume_filter",
                          label: "Lunch Volume Filter",
                          desc: "Blocks new entries during choppy lunch hours (11:45–13:15 IST) unless relative volume is RVOL >= 2.0.",
                          val: enableLunchVolumeFilter,
                          setter: setEnableLunchVolumeFilter,
                        },
                        {
                          key: "enable_vision_filter",
                          label: "AI Chart Trap Check",
                          desc: "Uses Gemini Vision on M5 candlestick PNGs before entry to veto obvious double-top or exhaustion traps.",
                          val: enableVisionFilter,
                          setter: setEnableVisionFilter,
                        },
                        {
                          key: "enable_profit_lock",
                          label: "Portfolio +₹5,000 Profit-Lock",
                          desc: "Arms daily profit lock at +₹5,000 (+1.0%) to protect gains on standard positions (80%+ trades exempt).",
                          val: enableProfitLock,
                          setter: setEnableProfitLock,
                        },
                        {
                          key: "enforce_top20_watchlist",
                          label: "Restrict to Top-20 Nifty 50 Watchlist",
                          desc: "When OFF (default), scans all 64+ stocks in your price band; turn ON to scan only Top 20 Nifty 50 stocks.",
                          val: enforceTop20Watchlist,
                          setter: setEnforceTop20Watchlist,
                        },
                      ].map((item) => (
                        <div
                          key={item.key}
                          className="p-2.5 rounded-lg bg-cockpit-surface border border-cockpit-border flex items-center justify-between gap-3"
                        >
                          <div className="min-w-0">
                            <div className="text-xs font-bold text-white">{item.label}</div>
                            <div className="text-[11px] text-slate-400 font-sans leading-snug">
                              {item.desc}
                            </div>
                          </div>
                          <button
                            type="button"
                            onClick={() => item.setter(!item.val)}
                            aria-pressed={item.val}
                            className={`px-3 py-1 rounded-full text-[11px] font-bold border shrink-0 transition ${
                              item.val
                                ? "bg-emerald-500/20 text-emerald-300 border-emerald-500/50"
                                : "bg-slate-800 text-slate-400 border-slate-700"
                            }`}
                          >
                            {item.val ? "ON" : "OFF"}
                          </button>
                        </div>
                      ))}
                    </div>
                  </div>

                  {/* Admin WhatsApp Alerts */}
                  <div className="bg-slate-950/70 border border-emerald-500/30 rounded-xl p-4 space-y-3">
                    <div className="flex items-center justify-between">
                      <div className="flex items-center space-x-2">
                        <Bell className="h-4 w-4 text-emerald-400" />
                        <label className="text-[11px] font-bold text-white uppercase tracking-wider">
                          Admin WhatsApp Alerts (24/7 Base Bible Watchdog)
                        </label>
                      </div>
                      <button
                        type="button"
                        onClick={() => setWhatsappAlertsEnabled(!whatsappAlertsEnabled)}
                        aria-pressed={whatsappAlertsEnabled}
                        className={`px-3 py-1 rounded-full text-[11px] font-bold border transition ${
                          whatsappAlertsEnabled
                            ? "bg-emerald-500/20 text-emerald-300 border-emerald-500/50"
                            : "bg-slate-800 text-slate-400 border-slate-700"
                        }`}
                      >
                        {whatsappAlertsEnabled ? "ENABLED" : "DISABLED"}
                      </button>
                    </div>
                    <p className="text-[11px] text-slate-400 font-sans">
                      Receive instant plain-English WhatsApp alerts whenever the Watchdog detects a Base Bible rule violation.
                    </p>

                    <div className="grid grid-cols-1 sm:grid-cols-3 gap-3">
                      <div className="bg-cockpit-surface border border-cockpit-border rounded-lg p-3">
                        <label className="block text-[10px] font-bold text-cockpit-muted uppercase mb-1">
                          WhatsApp Phone (+91...)
                        </label>
                        <input
                          type="text"
                          placeholder="+9198XXXXXXXX"
                          value={whatsappPhone}
                          onChange={(e) => setWhatsappPhone(e.target.value)}
                          className="w-full px-2.5 py-1.5 rounded bg-cockpit-bg border border-cockpit-border text-white text-xs font-mono focus:outline-none focus:border-emerald-400"
                        />
                      </div>

                      <div className="bg-cockpit-surface border border-cockpit-border rounded-lg p-3">
                        <label className="block text-[10px] font-bold text-cockpit-muted uppercase mb-1">
                          Provider
                        </label>
                        <select
                          value={whatsappProvider}
                          onChange={(e) => setWhatsappProvider(e.target.value as "callmebot" | "meta_cloud")}
                          className="w-full px-2.5 py-1.5 rounded bg-cockpit-bg border border-cockpit-border text-white text-xs font-mono focus:outline-none focus:border-emerald-400"
                        >
                          <option value="callmebot">CallMeBot (Free API)</option>
                          <option value="meta_cloud">Meta WhatsApp Cloud API</option>
                        </select>
                      </div>

                      <div className="bg-cockpit-surface border border-cockpit-border rounded-lg p-3">
                        <label className="block text-[10px] font-bold text-cockpit-muted uppercase mb-1">
                          API Key {currentSettings?.has_whatsapp_key ? `(${currentSettings.whatsapp_api_key_masked})` : ""}
                        </label>
                        <input
                          type="password"
                          placeholder={currentSettings?.has_whatsapp_key ? "Stored (enter to replace)" : "CallMeBot / Meta Token"}
                          value={whatsappApiKey}
                          onChange={(e) => setWhatsappApiKey(e.target.value)}
                          className="w-full px-2.5 py-1.5 rounded bg-cockpit-bg border border-cockpit-border text-white text-xs font-mono focus:outline-none focus:border-emerald-400"
                        />
                      </div>
                    </div>

                    <div className="flex justify-end">
                      <button
                        type="button"
                        disabled={testingWhatsapp}
                        onClick={handleTestWhatsapp}
                        className="px-3.5 py-1.5 rounded-lg bg-emerald-500/20 hover:bg-emerald-500/30 border border-emerald-500/50 text-emerald-300 text-xs font-bold flex items-center space-x-1.5 transition disabled:opacity-50"
                      >
                        {testingWhatsapp ? (
                          <RefreshCw className="h-3.5 w-3.5 animate-spin" />
                        ) : (
                          <Send className="h-3.5 w-3.5" />
                        )}
                        <span>Test WhatsApp Alert</span>
                      </button>
                    </div>
                  </div>
                </div>
              )}

              {/* Tab 3: Market Data Feeder & Zerodha Kite Connect */}
              {activeTab === "broker" && (
                <div className="space-y-4">
                  {/* Market Data Feeder Card: Strictly Zerodha Kite Connect */}
                  <div className="bg-cockpit-surface/80 border border-cockpit-borderBright p-4 rounded-xl space-y-3">
                    <div className="flex items-center justify-between">
                      <div className="flex items-center space-x-2">
                        <Radio className="h-4 w-4 text-amber-400" />
                        <span className="text-xs font-bold text-white tracking-wide">MARKET DATA FEEDER</span>
                      </div>
                      <span className="text-[10px] font-mono px-2 py-0.5 rounded bg-amber-500/10 border border-amber-500/40 text-amber-400 uppercase font-semibold">
                        Kite Connect WebSocket
                      </span>
                    </div>

                    <div className="p-3 rounded-lg border bg-amber-500/10 border-amber-500/60 shadow-lg shadow-amber-500/10">
                      <div className="flex items-center justify-between mb-1.5">
                        <div className="flex items-center space-x-1.5 font-bold text-xs text-white">
                          <Key className="h-3.5 w-3.5 text-amber-400" />
                          <span>Zerodha Kite Connect</span>
                        </div>
                        <span className="text-[10px] px-1.5 py-0.5 rounded bg-amber-500/20 text-amber-400 border border-amber-500/40 font-mono font-bold">
                          Sole Market Feeder
                        </span>
                      </div>
                      <p className="text-[11px] text-cockpit-muted leading-relaxed">
                        Official Zerodha KiteTicker WebSocket streaming real-time LTPs, quotes, and market depth for all 100 universe stocks and parent sector indices.
                      </p>
                    </div>
                  </div>

                  

        {/* 1-Click Browser OAuth Login */}
        <div
          className={`p-3.5 rounded-lg border flex flex-col sm:flex-row sm:items-center justify-between gap-3 mb-3 ${
            tokenExpired || currentSettings?.token_expired
              ? "bg-rose-950/50 border-rose-500/70 shadow-lg shadow-rose-500/15"
              : "bg-gradient-to-r from-cyan-950/40 via-blue-950/30 to-slate-900/60 border-cyan-500/30"
          }`}
        >
          <div>
            <div
              className={`flex items-center gap-1.5 text-xs font-semibold ${
                tokenExpired || currentSettings?.token_expired ? "text-rose-300" : "text-cyan-300"
              }`}
            >
              <Key
                className={`h-3.5 w-3.5 ${
                  tokenExpired || currentSettings?.token_expired ? "text-rose-400 animate-pulse" : "text-cyan-400"
                }`}
              />
              <span>
                {tokenExpired || currentSettings?.token_expired
                  ? "TOKEN EXPIRED — 1-Click Zerodha Re-Login Required"
                  : "1-Click Zerodha Kite Connect OAuth Login"}
              </span>
            </div>
            <div className="text-[11px] text-slate-300 mt-0.5">
              {tokenExpired || currentSettings?.token_expired
                ? "Your Kite access token expired or was invalidated (TokenException/403). Click Re-Login to resume live orders and WebSocket ticks."
                : "Instantly authenticate your live Kite session in your browser. Auto-exchanges token and arms Zerodha streaming."}
            </div>
          </div>
          <a
            href={`${apiUrl}/api/v1/kite/login`}
            target="_blank"
            rel="noopener noreferrer"
            className={`flex-shrink-0 inline-flex items-center justify-center space-x-1.5 px-3 py-1.5 rounded text-xs font-bold transition shadow-sm ${
              tokenExpired || currentSettings?.token_expired
                ? "bg-rose-500 hover:bg-rose-400 text-white animate-pulse"
                : "bg-cyan-600 hover:bg-cyan-500 text-slate-950"
            }`}
          >
            <span>{tokenExpired || currentSettings?.token_expired ? "Re-Login with Kite" : "Login with Kite"}</span>
            <ExternalLink className="h-3.5 w-3.5" />
          </a>
        </div>

        {/* Saved Kite Account Profile Selector */}

        <div className="p-3 rounded-lg bg-slate-900/80 border border-slate-700/80 flex flex-col sm:flex-row sm:items-center justify-between gap-2 mb-3">

          <div>

            <div className="text-xs font-semibold text-emerald-400">

              SAVED KITE ACCOUNT PROFILES (.env Vault)

            </div>

            <div className="text-[11px] text-slate-400">

              {currentSettings?.has_kite_key

                ? `Active in Vault: ${currentSettings.kite_user_id || "Not Set"} (${currentSettings.kite_api_key_masked || "****"}) — Leave secret boxes blank to keep saved credentials`

                : "No Kite profile saved yet — enter credentials below"}

            </div>

          </div>

          <select

            value={currentSettings?.has_kite_key ? "saved_default" : "new"}

            onChange={(e) => {

              if (e.target.value === "saved_default") {

                setDataFeeder("ZERODHA_KITE");

              }

            }}

            className="bg-slate-950 border border-slate-700 rounded px-2.5 py-1.5 text-xs text-slate-200 focus:outline-none focus:border-cyan-500"

          >

            {currentSettings?.has_kite_key && (

              <option value="saved_default">

                ✓ Kite ({currentSettings.kite_user_id || "Saved"}) • {currentSettings.kite_api_key_masked || "****"} [Active]

              </option>

            )}

            <option value="new">+ Enter / Overwrite Kite Credentials</option>

          </select>

        </div>


                  <div className="text-[11px] text-cockpit-muted leading-relaxed bg-cockpit-surface border border-cockpit-border p-3 rounded-lg flex items-center justify-between">
                    <span>
                      Zerodha Kite Connect credentials stored securely in <code className="text-cockpit-blue">.env</code>.
                    </span>
                    <span className="text-[10px] px-2 py-0.5 rounded bg-cockpit-surface border border-cockpit-border text-amber-400 uppercase font-mono">
                      Active Feeder
                    </span>
                  </div>

                  {/* KITE_API_KEY */}
                  <div>
                    <div className="flex items-center justify-between mb-1.5">
                      <label className="text-[11px] font-bold text-cockpit-text">KITE_API_KEY</label>
                      {currentSettings?.has_kite_key && (
                        <span className="text-[10px] text-cockpit-green flex items-center space-x-1">
                          <CheckCircle className="h-3 w-3" />
                          <span>Configured ({currentSettings.kite_api_key_masked})</span>
                        </span>
                      )}
                    </div>
                    <input
                      type="text"
                      value={kiteApiKey}
                      onChange={(e) => setKiteApiKey(e.target.value)}
                      placeholder={currentSettings?.has_kite_key ? "•••• Leave blank to keep current" : "Enter Zerodha API Key"}
                      className="w-full bg-cockpit-surface border border-cockpit-border rounded-lg px-3 py-2 text-xs text-white focus:outline-none focus:border-cockpit-blue transition"
                    />
                  </div>

                  {/* KITE_API_SECRET */}
                  <div>
                    <div className="flex items-center justify-between mb-1.5">
                      <label className="text-[11px] font-bold text-cockpit-text">KITE_API_SECRET</label>
                      {currentSettings?.has_kite_secret && (
                        <span className="text-[10px] text-cockpit-green flex items-center space-x-1">
                          <CheckCircle className="h-3 w-3" />
                          <span>Configured</span>
                        </span>
                      )}
                    </div>
                    <input
                      type="password"
                      value={kiteApiSecret}
                      onChange={(e) => setKiteApiSecret(e.target.value)}
                      placeholder={currentSettings?.has_kite_secret ? "•••• Leave blank to keep current" : "Enter API Secret"}
                      className="w-full bg-cockpit-surface border border-cockpit-border rounded-lg px-3 py-2 text-xs text-white focus:outline-none focus:border-cockpit-blue transition"
                    />
                  </div>

                  {/* KITE_USER_ID & PASSWORD */}
                  <div className="grid grid-cols-2 gap-3">
                    <div>
                      <label className="text-[11px] font-bold text-cockpit-text block mb-1.5">KITE_USER_ID</label>
                      <input
                        type="text"
                        value={kiteUserId}
                        onChange={(e) => setKiteUserId(e.target.value)}
                        placeholder="e.g. AB1234"
                        className="w-full bg-cockpit-surface border border-cockpit-border rounded-lg px-3 py-2 text-xs text-white focus:outline-none focus:border-cockpit-blue transition"
                      />
                    </div>
                    <div>
                      <div className="flex items-center justify-between mb-1.5">
                        <label className="text-[11px] font-bold text-cockpit-text">KITE_PASSWORD</label>
                        {currentSettings?.has_kite_password && (
                          <span className="text-[10px] text-cockpit-green flex items-center space-x-1">
                            <CheckCircle className="h-3 w-3" />
                            <span>Saved</span>
                          </span>
                        )}
                      </div>
                      <input
                        type="password"
                        value={kitePassword}
                        onChange={(e) => setKitePassword(e.target.value)}
                        placeholder={currentSettings?.has_kite_password ? "•••• Leave blank" : "Password"}
                        className="w-full bg-cockpit-surface border border-cockpit-border rounded-lg px-3 py-2 text-xs text-white focus:outline-none focus:border-cockpit-blue transition"
                      />
                    </div>
                  </div>

                  {/* KITE_TOTP_SECRET */}
                  <div>
                    <div className="flex items-center justify-between mb-1.5">
                      <label className="text-[11px] font-bold text-cockpit-text">
                        KITE_TOTP_SECRET (Headless 2FA Auto-Login)
                      </label>
                      {currentSettings?.has_totp_secret && (
                        <span className="text-[10px] text-cockpit-green flex items-center space-x-1">
                          <CheckCircle className="h-3 w-3" />
                          <span>Configured</span>
                        </span>
                      )}
                    </div>
                    <input
                      type="text"
                      value={kiteTotpSecret}
                      onChange={(e) => setKiteTotpSecret(e.target.value)}
                      placeholder={currentSettings?.has_totp_secret ? "•••• Leave blank to keep current" : "Base32 Secret String (e.g. JBSWY3DPEHPK3PXP)"}
                      className="w-full bg-cockpit-surface border border-cockpit-border rounded-lg px-3 py-2 text-xs text-white focus:outline-none focus:border-cockpit-blue transition"
                    />
                  </div>

                  {/* Engine Pipeline Readiness (5 Milestones) Card */}
                  <div className="bg-slate-950/80 border border-slate-800 rounded-xl p-4 space-y-3 mt-4">
                    <div className="flex items-center justify-between">
                      <div className="flex items-center space-x-2">
                        <Shield className="h-4 w-4 text-cyan-400" />
                        <span className="text-xs font-bold text-white uppercase tracking-wider">
                          Engine Pipeline Readiness ({milestones?.total_count ?? 6} Milestones)
                        </span>
                      </div>
                      {milestones && (
                        <span className="text-[10px] font-mono px-2 py-0.5 rounded bg-cyan-500/10 border border-cyan-500/40 text-cyan-400 font-bold">
                          {milestones.summary_label}
                        </span>
                      )}
                    </div>

                    <div className="space-y-2">
                      {milestones?.milestones?.map((m) => (
                        <div
                          key={m.id}
                          className="flex items-start justify-between p-2.5 rounded-lg bg-slate-900/60 border border-slate-800/80"
                        >
                          <div className="flex items-start space-x-2.5">
                            {m.status === "passed" ? (
                              <CheckCircle className="h-4 w-4 text-emerald-400 flex-shrink-0 mt-0.5" />
                            ) : m.status === "error" ? (
                              <AlertTriangle className="h-4 w-4 text-rose-400 flex-shrink-0 mt-0.5" />
                            ) : m.status === "warning" ? (
                              <AlertTriangle className="h-4 w-4 text-amber-400 flex-shrink-0 mt-0.5" />
                            ) : (
                              <Clock className="h-4 w-4 text-slate-400 flex-shrink-0 mt-0.5" />
                            )}
                            <div>
                              <div className="text-xs font-semibold text-slate-200">{m.label}</div>
                              <div className="text-[11px] text-slate-400 mt-0.5">{m.detail}</div>
                            </div>
                          </div>
                          <span
                            className={`text-[10px] font-mono font-bold px-1.5 py-0.5 rounded uppercase flex-shrink-0 ml-2 ${
                              m.status === "passed"
                                ? "bg-emerald-500/20 text-emerald-400 border border-emerald-500/40"
                                : m.status === "error"
                                ? "bg-rose-500/20 text-rose-400 border border-rose-500/40"
                                : m.status === "warning"
                                ? "bg-amber-500/20 text-amber-400 border border-amber-500/40"
                                : "bg-slate-700/40 text-slate-400 border border-slate-600/40"
                            }`}
                          >
                            {m.status}
                          </span>
                        </div>
                      ))}
                    </div>
                  </div>
                </div>
              )}

              {/* Tab 3: Alerts & Sentinel */}
              {activeTab === "alerts" && (
                <div className="space-y-4">
                  {/* GEMINI_API_KEY */}
                  <div>
                    <div className="flex items-center justify-between mb-1.5">
                      <label className="text-[11px] font-bold text-cockpit-text">
                        GEMINI_API_KEY (Pre-Market News NLP Triage)
                      </label>
                      {currentSettings?.has_gemini_key && (
                        <span className="text-[10px] text-cockpit-green flex items-center space-x-1">
                          <CheckCircle className="h-3 w-3" />
                          <span>Configured</span>
                        </span>
                      )}
                    </div>
                    <input
                      type="password"
                      value={geminiApiKey}
                      onChange={(e) => setGeminiApiKey(e.target.value)}
                      placeholder={currentSettings?.has_gemini_key ? "•••• Leave blank to keep current" : "AIzaSy..."}
                      className="w-full bg-cockpit-surface border border-cockpit-border rounded-lg px-3 py-2 text-xs text-white focus:outline-none focus:border-cockpit-blue transition"
                    />
                  </div>

                  {/* TELEGRAM_BOT_TOKEN & CHAT_ID */}
                  <div className="grid grid-cols-2 gap-3">
                    <div>
                      <div className="flex items-center justify-between mb-1.5">
                        <label className="text-[11px] font-bold text-cockpit-text">TELEGRAM_BOT_TOKEN</label>
                        {currentSettings?.has_telegram && (
                          <span className="text-[10px] text-cockpit-green flex items-center space-x-1">
                            <CheckCircle className="h-3 w-3" />
                            <span>Configured</span>
                          </span>
                        )}
                      </div>
                      <input
                        type="password"
                        value={telegramBotToken}
                        onChange={(e) => setTelegramBotToken(e.target.value)}
                        placeholder="123456789:ABCdef..."
                        className="w-full bg-cockpit-surface border border-cockpit-border rounded-lg px-3 py-2 text-xs text-white focus:outline-none focus:border-cockpit-blue transition"
                      />
                    </div>
                    <div>
                      <label className="text-[11px] font-bold text-cockpit-text block mb-1.5">TELEGRAM_CHAT_ID</label>
                      <input
                        type="text"
                        value={telegramChatId}
                        onChange={(e) => setTelegramChatId(e.target.value)}
                        placeholder="e.g. 987654321"
                        className="w-full bg-cockpit-surface border border-cockpit-border rounded-lg px-3 py-2 text-xs text-white focus:outline-none focus:border-cockpit-blue transition"
                      />
                    </div>
                  </div>

                  {/* Gemini Sentinel Brief & Overnight Market Cues Card */}
                  {sentinelSummary && (
                    <div className="bg-slate-950/80 border border-purple-500/30 rounded-xl p-4 space-y-3 mt-4">
                      <div className="flex items-center justify-between">
                        <div className="flex items-center space-x-2">
                          <Zap className="h-4 w-4 text-purple-400" />
                          <span className="text-xs font-bold text-white uppercase tracking-wider">
                            Gemini Sentinel Brief & Overnight Market Cues
                          </span>
                        </div>
                        <span className="text-[10px] font-mono text-purple-400">
                          {sentinelSummary.high_risk_count} Flagged Stocks
                        </span>
                      </div>
                      <div className="p-3 rounded-lg bg-purple-950/20 border border-purple-500/20 text-xs text-slate-200 leading-relaxed font-sans">
                        {sentinelSummary.gemini_brief}
                      </div>
                      {sentinelSummary.headlines && sentinelSummary.headlines.length > 0 && (
                        <div className="space-y-1.5 mt-2">
                          <div className="text-[11px] font-bold text-slate-400 uppercase tracking-wide">
                            Recent Headlines ({sentinelSummary.headlines.length})
                          </div>
                          <div className="max-h-36 overflow-y-auto space-y-1 pr-1 font-mono text-[11px]">
                            {sentinelSummary.headlines.map((h, i) => (
                              <div
                                key={i}
                                className="flex items-center justify-between p-1.5 rounded bg-slate-900 border border-slate-800 text-slate-300"
                              >
                                <span className="truncate mr-2">• {h.title}</span>
                                <span className="text-[10px] text-slate-500 flex-shrink-0">
                                  {h.source} | {h.time}
                                </span>
                              </div>
                            ))}
                          </div>
                        </div>
                      )}
                    </div>
                  )}
                </div>
              )}
            </>
          )}

          {/* Toast / Feedback */}
          {toastMsg && (
            <div
              className={`p-3 rounded-lg border text-xs flex items-center space-x-2 ${
                toastMsg.type === "success"
                  ? "bg-cockpit-green/10 border-cockpit-green text-cockpit-green"
                  : "bg-cockpit-red/10 border-cockpit-red text-cockpit-red"
              }`}
            >
              {toastMsg.type === "success" ? <CheckCircle className="h-4 w-4" /> : <AlertTriangle className="h-4 w-4" />}
              <span>{toastMsg.text}</span>
            </div>
          )}

          {/* Confirm LIVE Mode Confirmation Dialog */}
          {confirmLiveMode && (
            <div className="p-4 rounded-lg bg-cockpit-red/10 border border-cockpit-red text-cockpit-red space-y-2">
              <div className="font-bold flex items-center space-x-2">
                <AlertTriangle className="h-4 w-4" />
                <span>CONFIRM LIVE TRADING ACTIVATION</span>
              </div>
              <p className="text-[11px] text-cockpit-text leading-relaxed">
                You are about to switch the Trillionaire Engine to <b>LIVE REAL-MONEY TRADING</b>. Real orders
                will be executed on your Zerodha account. Are you sure you wish to apply this setting?
              </p>
              <div className="flex space-x-2 pt-1">
                <button
                  type="button"
                  onClick={() => setConfirmLiveMode(false)}
                  className="px-3 py-1.5 rounded bg-cockpit-surface border border-cockpit-border text-white text-[11px]"
                >
                  Cancel
                </button>
                <button
                  type="button"
                  onClick={handleSave}
                  className="px-3 py-1.5 rounded bg-cockpit-red text-white font-bold text-[11px]"
                >
                  Yes, Activate LIVE Mode
                </button>
              </div>
            </div>
          )}
        </div>

        {/* Footer Actions */}
        <div className="shrink-0 min-h-16 px-6 py-2.5 border-t border-cockpit-border bg-cockpit-surface/80 flex flex-wrap items-center justify-between gap-2">
          <div className="flex items-center space-x-3">
            <div className="text-[11px] text-cockpit-muted flex items-center space-x-1.5">
              <Shield className="h-3.5 w-3.5 text-cockpit-blue" />
              <span className="hidden sm:inline">Admin Key Protected (X-API-Key)</span>
            </div>
            <button
              type="button"
              disabled={downloadingDiag}
              onClick={handleDownloadDiagnostics}
              title="Download server health, milestones, funnel metrics & redacted logs without SSH"
              className="px-2.5 py-1.5 rounded-md bg-cockpit-card hover:bg-cockpit-hover border border-cockpit-border text-[11px] font-mono text-cockpit-muted hover:text-white transition flex items-center space-x-1.5 disabled:opacity-50"
            >
              {downloadingDiag ? (
                <RefreshCw className="h-3.5 w-3.5 animate-spin text-cockpit-blue" />
              ) : (
                <FileDown className="h-3.5 w-3.5 text-cockpit-blue" />
              )}
              <span>Download Health Report</span>
            </button>
          </div>

          <div className="flex items-center space-x-3">
            <button
              type="button"
              onClick={onClose}
              className="px-4 py-2 text-xs font-medium text-cockpit-muted hover:text-white transition"
            >
              Cancel
            </button>
            <button
              type="button"
              disabled={saving || loading}
              onClick={handleSave}
              className="px-5 py-2 rounded-lg bg-cockpit-blue hover:bg-cockpit-blue/80 text-white font-bold text-xs tracking-wider transition flex items-center space-x-2 shadow-lg shadow-cockpit-blue/20"
            >
              {saving ? <RefreshCw className="h-4 w-4 animate-spin" /> : <Save className="h-4 w-4" />}
              <span>Save &amp; Apply Live</span>
            </button>
          </div>
        </div>
      </div>
      <StrategySettingsModal
        isOpen={strategyModalOpen}
        onClose={() => setStrategyModalOpen(false)}
        onSettingsSaved={onSettingsSaved}
      />
    </div>
  );
};
