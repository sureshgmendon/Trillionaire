/**
 * Trillionaire Cockpit - Telemetry & Domain Types
 * Matches backend Pydantic v2 schemas and EventBus telemetry envelopes.
 */

export type TradingMode = "PAPER" | "LIVE" | "REPLAY";

export type DataFeederType = "ZERODHA_KITE";

export type ClusterRegime =
  | "TREND_MOMENTUM"
  | "MEAN_REVERSION"
  | "HIGH_RVOL_BREAKOUT";

export type SentinelStatus = "NORMAL" | "CAUTION_HALF_SIZE" | "DO_NOT_TRADE";

export type Side = "BUY" | "SELL";

export type OrderType = "LIMIT" | "SL_LIMIT";

export type TimeframeCode = "M1" | "M3" | "M5" | "M15";

export type OrderStatus =
  | "PENDING_NEW"
  | "OPEN"
  | "TRIGGER PENDING"
  | "PARTIALLY_FILLED"
  | "FILLED"
  | "CANCELLED"
  | "REJECTED";

export interface Tick {
  instrument_token: number;
  tradingsymbol: string;
  timestamp_ist: string;
  ltp: number;
  volume: number;
  bid: number;
  ask: number;
  oi: number;
}

export interface Candle {
  tradingsymbol: string;
  timeframe: string;
  timestamp_ist: string;
  open: number;
  high: number;
  low: number;
  close: number;
  volume: number;
  vwap: number;
  ema_200: number;
  atr_14: number;
  rvol: number;
  cpr?: {
    tc: number;
    pivot: number;
    bc: number;
  };
}

export interface StockProfile {
  tradingsymbol: string;
  instrument_token: number;
  parent_index: string;
  index_token: number;
  cluster_regime: ClusterRegime;
  beta_5y: number;
  adr_pct: number;
  adr_points?: number;
  today_range?: number;
  swing_used_pct?: number;
  atr_multiplier_sl: number;
  atr_multiplier_tp: number;
  min_rvol_threshold: number;
  oos_sharpe: number;
  oos_profit_factor: number;
  is_active: boolean;
  sentinel?: SentinelTag;
}

export interface SentinelTag {
  tradingsymbol: string;
  status: SentinelStatus;
  reason: string;
  risk_multiplier: number;
  updated_at_ist: string;
}

export interface StrategyClueItem {
  id: string;
  label: string;
  enabled: boolean;
  points: number;
  passed?: boolean;
  awarded?: number;
}

export interface PairTradingPairConfig {
  id: string;
  sector: string;
  sym_a: string;
  sym_b: string;
  enabled: boolean;
}

export interface ConfidenceBreakdown {
  base?: number;
  ema20_slope?: number;
  ema20_cpr?: number;
  ema200_align?: number;
  cpr_width?: number;
  volume_sector?: number;
  clues?: StrategyClueItem[];
  total?: number;
  tier?: string;
}

export interface Signal {
  signal_id: string;
  tradingsymbol: string;
  parent_index: string;
  side: Side;
  entry_price: number;
  stop_loss: number;
  target_price: number;
  confidence: number;
  strategy_name: string;
  pair_id?: string | null;
  generated_at_ist: string;
  metadata?: Record<string, any>;
}

export interface Order {
  order_id: string;
  broker_order_id?: string;
  signal_id?: string;
  tradingsymbol: string;
  side: Side;
  product: string;
  order_type: OrderType;
  quantity: number;
  filled_quantity: number;
  limit_price?: number;
  trigger_price?: number;
  average_fill_price?: number;
  status: OrderStatus;
  exit_reason?: string;
  rejection_reason?: string;
  sl_price?: number;
  target_price?: number;
  is_exit?: boolean;
  strategy_name?: string | null;
  confidence?: number | null;
  confidence_breakdown?: ConfidenceBreakdown | null;
  entry_confidence?: number | null;
  entry_confidence_breakdown?: ConfidenceBreakdown | null;
  parent_order_id?: string;
  trade_group_id?: string;
  client_order_tag?: string;
  created_at_ist: string;
  executed_at_ist?: string | null;
  cancelled_at_ist?: string | null;
  updated_at_ist?: string | null;
}

export interface Position {
  tradingsymbol: string;
  side: Side;
  quantity: number;
  average_entry_price: number;
  ltp: number;
  unrealized_pnl: number;
  realized_pnl: number;
  stop_loss: number;
  initial_sl_price?: number;
  target_price: number;
  original_target_price?: number;
  partial_booked?: boolean;
  halfway_sl_stepped?: boolean;
  profit_locked_at_tp?: boolean;
  entry_time?: string;
  entry_order_id?: string;
  strategy_name?: string | null;
  sl_order_id?: string;
  tp_order_id?: string;
  confidence?: number | null;
  confidence_breakdown?: ConfidenceBreakdown | null;
  entry_confidence?: number | null;
  entry_confidence_breakdown?: ConfidenceBreakdown | null;
}

export interface ClosedTrade {
  order_id: string;
  symbol: string;
  product: string;
  side: Side;
  filled_qty: number;
  entry_price: number;
  sl_price: number;
  target_price: number;
  actual_exit_price: number;
  realized_pnl: number;
  pnl_pct: number;
  exit_reason: string;
  strategy_name?: string | null;
  confidence?: number | null;
  confidence_breakdown?: ConfidenceBreakdown | null;
  entry_confidence?: number | null;
  entry_confidence_breakdown?: ConfidenceBreakdown | null;
  is_partial?: boolean;
  entry_time: string;
  exit_time: string;
}

export interface AnomalyAlert {
  symbol: string;
  kind: "INSTITUTIONAL_SURGE" | "FLASH_VOLATILITY_FREEZE" | string;
  message: string;
  timestamp_ist: string;
  metrics?: Record<string, any>;
}

export interface RiskAlert {
  symbol: string;
  level: "WARNING" | "CRITICAL" | "CIRCUIT_BREAKER" | "INFO";
  message: string;
  timestamp_ist: string;
}

export interface FunnelMetrics {
  candles_evaluated: number;
  passed_stock_rule: number;
  passed_sector_filter: number;
  blocked_by_market_filter?: number;
  blocked_by_lunch_filter?: number;
  blocked_by_vision_filter?: number;
  signals_emitted: number;
}

export type FunnelStage = "ALL" | "EVAL" | "STOCK" | "SECTOR" | "SIGNAL";

export interface FunnelLog {
  id: string;
  date_ist: string;
  timestamp_ist: string;
  full_timestamp_ist?: string;
  symbol: string;
  parent_index: string;
  regime: string;
  stage: "EVAL" | "STOCK" | "SECTOR" | "SIGNAL" | string;
  passed: boolean;
  close: number;
  vwap: number | null;
  ema200: number | null;
  rvol: number;
  adr_points?: number;
  today_range?: number;
  swing_used_pct?: number;
  reason: string;
}

export interface PipelineMilestoneItem {
  id: string;
  label: string;
  status: "passed" | "waiting" | "warning" | "error";
  detail: string;
}

export interface PipelineMilestones {
  summary_label: string;
  passed_count: number;
  total_count: number;
  milestones: PipelineMilestoneItem[];
  holiday?: string | null;
  trading_paused: boolean;
  timestamp_ist: string;
}

export interface SentinelHeadline {
  title: string;
  summary: string;
  source: string;
  time: string;
  category: string;
  url?: string;
}

export interface SentinelSummary {
  updated_at_ist: string;
  gemini_brief: string;
  headlines: SentinelHeadline[];
  high_risk_count: number;
  high_risk_stocks: {
    symbol: string;
    status: string;
    risk_multiplier: number;
    reason: string;
  }[];
}

export interface EngineStatus {
  mode: TradingMode;
  data_feeder?: DataFeederType;
  is_running: boolean;
  is_booted: boolean;
  trading_paused?: boolean;
  capital_tier: string;
  allocated_capital: number;
  paper_balance?: number;
  risk_per_trade_pct?: number;
  daily_mtm: number;
  realized_pnl: number;
  unrealized_pnl: number;
  circuit_breaker_tripped: boolean;
  profit_floor_armed: boolean;
  token_expired?: boolean;
  ticker_reconnecting?: boolean;
  open_positions_count: number;
  closed_trades_count?: number;
  enable_nifty50_scalp?: boolean;
  active_stocks_count: number;
  milestones?: PipelineMilestones;
  funnel_metrics?: FunnelMetrics;
  timestamp_ist: string;
}

export interface RuntimeSettings {
  has_kite_key: boolean;
  kite_api_key_masked: string;
  kite_user_id: string;
  has_kite_secret: boolean;
  has_kite_password: boolean;
  has_totp_secret: boolean;
  has_gemini_key: boolean;
  has_telegram: boolean;
  trading_mode: TradingMode;
  data_feeder: DataFeederType;
  active_capital_tier: string;
  allocated_capital: number;
  risk_per_trade_pct?: number;
  min_stock_price?: number;
  max_stock_price?: number;
  min_trade_price?: number;
  max_trade_price?: number;
  min_daily_adr_rupees?: number;
  min_daily_adr?: number;
  max_daily_trades?: number;
  max_open_positions?: number;
  max_positions?: number;
  max_scalp_positions?: number;
  max_position_value_inr?: number;
  max_single_trade_notional?: number;
  min_entry_confidence?: number;
  high_confidence_threshold?: number;
  enforce_top20_watchlist?: boolean;
  enable_profit_lock?: boolean;
  profit_lock_arm_pct?: number;
  token_expired?: boolean;
  available_capital_tiers: string[];
  enable_trend_strategy?: boolean;
  enable_trend_momentum?: boolean;
  enable_mean_reversion_strategy?: boolean;
  enable_mean_reversion?: boolean;
  enable_rvol_breakout_strategy?: boolean;
  enable_high_rvol_breakout?: boolean;
  enable_gap_fill_strategy?: boolean;
  enable_morning_gap_fill?: boolean;
  enable_profit_trade_manager?: boolean;
  enable_profit_only_watcher?: boolean;
  enable_partial_booking?: boolean;
  enable_lunch_volume_filter?: boolean;
  enable_vision_filter?: boolean;
  enable_nifty50_scalp?: boolean;
  enable_early_trend_exit?: boolean;
  entry_start_time_ist?: string;
  enable_pair_trading_strategy?: boolean;
  enable_deep_stock_forecast?: boolean;
  deep_stock_live_symbols?: string[];
  pair_max_open_pairs?: number;
  pair_gap_trigger_std?: number;
  pair_profit_target_pct?: number;
  pair_stop_loss_pct?: number;
  pair_trading_pairs?: PairTradingPairConfig[];
  trend_min_adx?: number;
  mean_reversion_vwap_std?: number;
  rvol_min_multiplier?: number;
  gap_fill_min_pct?: number;
  gap_fill_max_pct?: number;
  strategy_clue_configs?: Record<string, StrategyClueItem[]>;
  whatsapp_phone?: string;
  whatsapp_provider?: string;
  has_whatsapp_key?: boolean;
  whatsapp_api_key_masked?: string;
  whatsapp_alerts_enabled?: boolean;
  engine_running: boolean;
  engine_booted: boolean;
  timestamp_ist: string;
}

export interface UpdateSettingsPayload {
  kite_api_key?: string;
  kite_api_secret?: string;
  kite_user_id?: string;
  kite_password?: string;
  kite_totp_secret?: string;
  gemini_api_key?: string;
  telegram_bot_token?: string;
  telegram_chat_id?: string;
  trading_mode?: TradingMode;
  data_feeder?: DataFeederType;
  active_capital_tier?: string;
  allocated_capital?: number;
  risk_per_trade_pct?: number;
  min_stock_price?: number;
  max_stock_price?: number;
  min_trade_price?: number;
  max_trade_price?: number;
  min_daily_adr_rupees?: number;
  min_daily_adr?: number;
  max_daily_trades?: number;
  max_open_positions?: number;
  max_positions?: number;
  max_scalp_positions?: number;
  max_position_value_inr?: number;
  max_single_trade_notional?: number;
  min_entry_confidence?: number;
  high_confidence_threshold?: number;
  enforce_top20_watchlist?: boolean;
  enable_profit_lock?: boolean;
  enable_trend_strategy?: boolean;
  enable_trend_momentum?: boolean;
  enable_mean_reversion_strategy?: boolean;
  enable_mean_reversion?: boolean;
  enable_rvol_breakout_strategy?: boolean;
  enable_high_rvol_breakout?: boolean;
  enable_gap_fill_strategy?: boolean;
  enable_morning_gap_fill?: boolean;
  enable_profit_trade_manager?: boolean;
  enable_profit_only_watcher?: boolean;
  enable_partial_booking?: boolean;
  enable_lunch_volume_filter?: boolean;
  enable_vision_filter?: boolean;
  enable_nifty50_scalp?: boolean;
  enable_early_trend_exit?: boolean;
  entry_start_time_ist?: string;
  enable_pair_trading_strategy?: boolean;
  enable_deep_stock_forecast?: boolean;
  deep_stock_live_symbols?: string[];
  pair_max_open_pairs?: number;
  pair_gap_trigger_std?: number;
  pair_profit_target_pct?: number;
  pair_stop_loss_pct?: number;
  pair_trading_pairs?: PairTradingPairConfig[];
  trend_min_adx?: number;
  mean_reversion_vwap_std?: number;
  rvol_min_multiplier?: number;
  gap_fill_min_pct?: number;
  gap_fill_max_pct?: number;
  strategy_clue_configs?: Record<string, StrategyClueItem[]>;
  whatsapp_phone?: string;
  whatsapp_provider?: string;
  whatsapp_api_key?: string;
  whatsapp_alerts_enabled?: boolean;
}

export interface SystemVersionInfo {
  boot_commit: string;
  latest_commit: string;
  update_available: boolean;
  checked_at_ist: string;
}

export interface SwingMetrics {
  adr_points: number;
  today_range: number;
  swing_used_pct: number;
}

export interface SnapshotPayload {
  status: Partial<EngineStatus>;
  open_positions?: Position[];
  closed_trades?: ClosedTrade[];
  sentinel_tags?: Record<string, SentinelTag>;
  swing_metrics?: Record<string, SwingMetrics>;
  latest_ticks: Record<string, Tick>;
  latest_candles: Record<string, Candle>;
  recent_signals: Signal[];
  recent_orders: Order[];
  recent_risk_alerts: RiskAlert[];
  recent_anomalies: AnomalyAlert[];
  recent_funnel_logs?: FunnelLog[];
}

export type TelemetryEnvelope =
  | { type: "TICK"; timestamp_ist: string; payload: Tick }
  | { type: "CANDLE"; timestamp_ist: string; payload: Candle }
  | { type: "SIGNAL"; timestamp_ist: string; payload: Signal }
  | { type: "ORDER"; timestamp_ist: string; payload: Order }
  | { type: "EXIT"; timestamp_ist: string; payload: Order }
  | { type: "ANOMALY"; timestamp_ist: string; payload: AnomalyAlert }
  | { type: "RISK"; timestamp_ist: string; payload: RiskAlert }
  | { type: "FUNNEL_LOG"; timestamp_ist: string; payload: FunnelLog }
  | { type: "POSITION_UPDATED"; timestamp_ist: string; payload: Position }
  | { type: "SNAPSHOT"; timestamp_ist: string; payload: SnapshotPayload };
