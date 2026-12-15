"""
Trillionaire Trading Engine - Real-Time Dual-Confirmation Strategy Runner
Orchestrates live intraday micro-strategies (TREND_MOMENTUM, MEAN_REVERSION, HIGH_RVOL_BREAKOUT).
Enforces:
1. Sentinel Pre-Market Gate: Blocks symbols flagged DO_NOT_TRADE, applies caution multipliers.
2. Anomaly Freeze Guard: Blocks MEAN_REVERSION entries during a 15-minute flash volatility freeze.
3. Dual Confirmation: Requires joint confluence between the equity and its parent sector index.
Emits SignalEvent onto the typed EventBus upon confirmation.
"""

from collections import deque
from datetime import date, datetime, time
import json
from pathlib import Path
from typing import Any, Deque, Dict, List, Optional, Tuple
import uuid
from loguru import logger

from config.settings import settings
from research_lab.backtester.strategies import (
    BaseMicroStrategy,
    get_strategy_for_regime,
)
from sentinel.news_triage.vision_filter import VisionTrapFilter
from sentinel.orchestrator import SentinelOrchestrator
from shared.constants import IST_TZ, TOP_20_NIFTY50_SYMBOLS
from shared.enums import ClusterRegime, SentinelStatus, Side, Timeframe
from shared.schemas import Candle, NewsSentinelTag, Signal, StockProfile, Tick
from trading_engine.core.event_bus import (
    CandleCloseEvent,
    EarlyExitEvent,
    EventBus,
    FunnelLogEvent,
    PositionUpdatedEvent,
    RiskAlertEvent,
    SignalEvent,
    TickEvent,
    bus,
)
from trading_engine.data.anomaly_detector import AnomalyDetector
from trading_engine.strategy.confidence import (
    ConfidenceResult,
    compute_strategy_10clue_confidence,
    compute_trade_confidence,
)

STOCK_PROFILES_DEFAULT_PATH = (
    Path(__file__).resolve().parents[2] / "research_lab" / "artifacts" / "stock_profiles.json"
)


def compute_adr_scaled_sl_tp(
    entry_price: float,
    side: Side,
    adr_rupees: float,
) -> Tuple[float, float, float, float]:
    """
    Computes strict positive Reward-to-Risk Stop-Loss & Target distances from each stock's
    daily breathing space (adr_points) and LTP (across min_trade_price - max_trade_price):
    - Stop-Loss (SL): 18% - 22% of daily breathing space (0.18 at min_trade_price -> 0.22 at max_trade_price,
      hard minimum floor Rs.6.00 to absorb normal intraday noise).
    - Target (TP): 34% - 42% of daily breathing space (0.34 at min_trade_price -> 0.42 at max_trade_price,
      hard minimum floor Rs.11.00).
    Strictly enforces tp_dist >= round(sl_dist * 1.8, 2) so PTP >= 1.8x SLEP on every trade.
    Returns (stop_loss_price, target_price, sl_rupees, tp_rupees).
    """
    px = float(entry_price)
    adr = max(0.0, float(adr_rupees or 0.0))
    if adr <= 0.0:
        adr = max(10.0, round(px * 0.015, 2))

    min_price = float(getattr(settings, "effective_min_stock_price", getattr(settings, "min_stock_price", getattr(settings, "min_trade_price", 750.0))))
    max_price = float(getattr(settings, "effective_max_stock_price", getattr(settings, "max_stock_price", getattr(settings, "max_trade_price", 100000.0))))
    price_span = max(1.0, max_price - min_price)

    # Normalize LTP across [min_trade_price .. max_trade_price] -> [0.0 .. 1.0]
    ltp_norm = min(1.0, max(0.0, (px - min_price) / price_span))

    # Stop-Loss: 18% at min_trade_price -> 22% at max_trade_price (minimum Rs.6.00)
    sl_ratio = 0.18 + 0.04 * ltp_norm
    sl_dist = round(max(6.0, adr * sl_ratio), 2)

    # Target: 34% at min_trade_price -> 42% at max_trade_price (minimum Rs.11.00)
    tp_ratio = 0.34 + 0.08 * ltp_norm
    tp_dist = round(max(11.0, adr * tp_ratio), 2)

    # Hard 20-point max profit target cap on high-ADR movers (> Rs.50 daily swing)
    if adr > 50.0 and tp_dist > 20.0:
        tp_dist = 20.0
        max_sl_for_rr = round(tp_dist / 1.8, 2)
        if sl_dist > max_sl_for_rr:
            sl_dist = max(6.0, round(round(max_sl_for_rr / 0.05) * 0.05, 2))
    else:
        # Strictly enforce TP >= 1.8 * SL
        min_tp_dist = round(sl_dist * 1.8, 2)
        if tp_dist < min_tp_dist:
            tp_dist = min_tp_dist

    tp_dist = round(round(tp_dist / 0.05) * 0.05, 2)
    sl_dist = round(round(sl_dist / 0.05) * 0.05, 2)

    if side == Side.BUY:
        sl = max(0.05, round(px - sl_dist, 2))
        tp = round(px + tp_dist, 2)
    else:
        sl = round(px + sl_dist, 2)
        tp = max(0.05, round(px - tp_dist, 2))
    return sl, tp, sl_dist, tp_dist


class LiveStrategyRunner:
    """Real-time strategy runner consuming M5 candle events and generating trade signals."""

    def __init__(
        self,
        event_bus: Optional[EventBus] = None,
        profiles: Optional[Dict[str, StockProfile] | List[StockProfile]] = None,
        sentinel_orchestrator: Optional[SentinelOrchestrator] = None,
        anomaly_detector: Optional[AnomalyDetector] = None,
        profiles_path: Path = STOCK_PROFILES_DEFAULT_PATH,
        vision_filter: Optional[VisionTrapFilter] = None,
        candle_aggregator: Optional[Any] = None,
        order_manager: Optional[Any] = None,
    ):
        self.bus = event_bus or bus
        self.sentinel = sentinel_orchestrator or SentinelOrchestrator()
        self.anomaly_detector = anomaly_detector
        self.profiles_path = profiles_path
        self.vision_filter = vision_filter or VisionTrapFilter()
        self.candle_aggregator = candle_aggregator
        self.order_manager = order_manager

        # Stock profiles: tradingsymbol -> StockProfile
        self.profiles: Dict[str, StockProfile] = {}
        if profiles:
            self._set_profiles(profiles)
        else:
            self.load_profiles_from_disk()

        # Latest closed candles: (symbol, Timeframe) -> Candle
        self._latest_candles: Dict[Tuple[str, Timeframe], Candle] = {}
        # Rolling 60 M5 candle history per symbol for Gemini Vision chart trap inspection
        self._m5_history: Dict[str, deque[Candle]] = {}
        # Previous closed candles for trend change checks
        self._prev_candles: Dict[str, Dict[str, Any]] = {}

        # Opening Range tracking: symbol -> (or_high, or_low)
        self._opening_ranges: Dict[str, Tuple[float, float]] = {}
        # Previous session closes & per-session opens for MORNING_GAP_FILL
        self._prev_closes: Dict[str, float] = {}
        self._daily_adr_rupees: Dict[str, float] = {}
        self._daily_high_low: Dict[Tuple[str, date], Tuple[float, float]] = {}
        self._session_opens: Dict[Tuple[str, date], float] = {}
        self._gap_fill_triggered: set[Tuple[str, date]] = set()
        # CPR levels: symbol -> (cpr_bottom, cpr_top)
        self._cpr_levels: Dict[str, Tuple[float, float]] = {}

        # Streaming EMA(20) tracking for symbols and indices
        self._index_ema_20: Dict[str, float] = {}
        self._stock_ema_20: Dict[str, float] = {}
        self._ema20_history: Dict[str, Deque[float]] = {}
        self._tf_closes: Dict[Tuple[str, int], Deque[float]] = {}
        self._tf_bucket_ts: Dict[Tuple[str, int], datetime] = {}

        # Latest ticks: symbol -> Tick
        self._latest_ticks: Dict[str, Tick] = {}
        # Active open positions reference (wired by TrillionaireEngine for Early Trend-Break Exit)
        self.open_positions: Dict[str, Any] = {}

        # Cache strategy instances per ClusterRegime
        self._strategies: Dict[ClusterRegime, BaseMicroStrategy] = {
            ClusterRegime.TREND_MOMENTUM: get_strategy_for_regime(ClusterRegime.TREND_MOMENTUM),
            ClusterRegime.MEAN_REVERSION: get_strategy_for_regime(ClusterRegime.MEAN_REVERSION),
            ClusterRegime.HIGH_RVOL_BREAKOUT: get_strategy_for_regime(ClusterRegime.HIGH_RVOL_BREAKOUT),
        }

        # Generated signals history
        self.emitted_signals: List[Signal] = []

        # Safe pause / resume state
        self.is_paused: bool = False

        # Real-time funnel metrics for dashboard telemetry
        self.funnel_metrics: Dict[str, int] = {
            "candles_evaluated": 0,
            "passed_stock_rule": 0,
            "passed_sector_filter": 0,
            "blocked_by_market_filter": 0,
            "blocked_by_lunch_filter": 0,
            "blocked_by_vision_filter": 0,
            "signals_emitted": 0,
        }
        # Rolling evaluation logs across EVAL / STOCK / SECTOR / SIGNAL (max 2500 records)
        self.funnel_logs: deque[Dict[str, Any]] = deque(maxlen=2500)

        # Wire up event subscriptions
        self._register_subscribers()

    def _register_subscribers(self) -> None:
        """Subscribes handler callbacks to EventBus."""
        self.bus.subscribe(CandleCloseEvent, self.on_candle_close)
        self.bus.subscribe(TickEvent, self.on_tick)

    def _set_profiles(self, profiles: Dict[str, StockProfile] | List[StockProfile]) -> None:
        if isinstance(profiles, list):
            self.profiles = {p.tradingsymbol: p for p in profiles}
        else:
            self.profiles = dict(profiles)
        logger.info(f"LiveStrategyRunner initialized with {len(self.profiles)} stock profiles")

    def load_profiles_from_disk(self, path: Optional[Path] = None) -> bool:
        """Loads stock profiles from JSON artifact."""
        target_path = path or self.profiles_path
        if not target_path.exists():
            logger.warning(f"Stock profiles file not found: {target_path}")
            return False

        try:
            with open(target_path, "r", encoding="utf-8") as f:
                data = json.load(f)
            self.profiles = {item["tradingsymbol"]: StockProfile(**item) for item in data}
            logger.info(f"Loaded {len(self.profiles)} stock profiles from {target_path}")
            return True
        except Exception as e:
            logger.error(f"Failed to load stock profiles from {target_path}: {e}")
            return False

    def seed_cpr(self, symbol: str, cpr_bottom: float, cpr_top: float) -> None:
        """Seeds daily CPR levels (Pivot, BC, TC) for an instrument."""
        self._cpr_levels[symbol] = (round(min(cpr_bottom, cpr_top), 2), round(max(cpr_bottom, cpr_top), 2))

    def seed_opening_range(self, symbol: str, or_high: float, or_low: float) -> None:
        """Seeds the 09:15-09:30 Opening Range high and low."""
        self._opening_ranges[symbol] = (round(or_high, 2), round(or_low, 2))

    def seed_prev_close(self, symbol: str, prev_close: float) -> None:
        """Seeds previous trading session close price for overnight gap evaluation."""
        if prev_close > 0:
            self._prev_closes[symbol] = round(float(prev_close), 2)

    def seed_daily_adr(self, symbol: str, adr_rupees: float) -> None:
        """Seeds 14-day Average Daily Range in INR for minimum swing gating and target scaling."""
        if adr_rupees > 0:
            self._daily_adr_rupees[symbol] = round(float(adr_rupees), 2)

    def seed_timeframe_closes(self, symbol: str, interval_min: int, closes: List[float]) -> None:
        """Seeds resampled closing prices (e.g., 30 for 30m, 60 for 1H) for live MACD confidence."""
        dq: Deque[float] = deque(maxlen=300)
        for c in closes:
            dq.append(float(c))
        self._tf_closes[(symbol, int(interval_min))] = dq

    def _update_resampled_tf_closes(self, symbol: str, bar_ts: datetime, close_px: float) -> None:
        """Maintains rolling 30m and 1H bucket closes directly from incoming bars."""
        total_mins = bar_ts.hour * 60 + bar_ts.minute
        open_mins = 9 * 60 + 15
        for interval_min in (30, 60):
            if total_mins >= open_mins:
                bucket_mins = open_mins + ((total_mins - open_mins) // interval_min) * interval_min
            else:
                bucket_mins = (total_mins // interval_min) * interval_min
            bucket_ts = bar_ts.replace(hour=bucket_mins // 60, minute=bucket_mins % 60, second=0, microsecond=0)
            key = (symbol, interval_min)
            dq = self._tf_closes.setdefault(key, deque(maxlen=300))
            last_b = self._tf_bucket_ts.get(key)
            if last_b == bucket_ts and dq:
                dq[-1] = float(close_px)
            else:
                self._tf_bucket_ts[key] = bucket_ts
                dq.append(float(close_px))

    def _resolve_macd_alignment(self, symbol: str, side: Side) -> Tuple[Optional[bool], Optional[bool]]:
        """Resolves live 30m and 1H MACD directional alignment for signal & open-position scoring."""
        from trading_engine.strategy.nifty50_scalper import compute_macd

        results: List[Optional[bool]] = []
        for interval_min in (30, 60):
            snap = None
            closes = self._tf_closes.get((symbol, interval_min))
            if closes and len(closes) >= 26:
                snap = compute_macd(list(closes))
            elif self.candle_aggregator is not None and hasattr(self.candle_aggregator, "get_macd"):
                snap = self.candle_aggregator.get_macd(symbol, interval_min)
            if snap is None:
                results.append(None)
            elif side == Side.BUY:
                results.append(bool(snap.macd > snap.signal and snap.histogram >= snap.prev_histogram))
            else:
                results.append(bool(snap.macd < snap.signal and snap.histogram <= snap.prev_histogram))
        return results[0], results[1]

    def _evaluate_strategy_10clues(
        self,
        strategy_name: str,
        symbol: str,
        side: Side,
        candle: Candle,
        cpr_range: Optional[Tuple[float, float]],
        sector_aligned: Optional[bool],
        m30_ok: Optional[bool],
        m1h_ok: Optional[bool],
    ) -> Dict[str, bool]:
        """Evaluates the 10 strategy-specific clues for customizable 10-clue scoring."""
        px = float(candle.close or 0.0)
        vwap = float(candle.vwap or px)
        rvol = float(candle.rvol or 1.0)
        ema_hist = self._ema20_history.get(symbol)
        ema_curr = float(ema_hist[-1]) if ema_hist else float(self._index_ema_20.get(symbol, 0.0) or 0.0)
        slope = 0.0
        if ema_hist and len(ema_hist) >= 2 and ema_hist[-1] > 0:
            slope = (ema_hist[-1] - ema_hist[max(0, len(ema_hist) - 4)]) / max(1, min(3, len(ema_hist) - 1)) / ema_hist[-1]
        signed_slope = slope if side == Side.BUY else -slope

        macd_both_ok = (m30_ok is not False) and (m1h_ok is not False)
        vwap_side_ok = (px >= vwap) if side == Side.BUY else (px <= vwap)
        ema200_ok = True
        if candle.ema_200 and float(candle.ema_200) > 0:
            e200 = float(candle.ema_200)
            ema200_ok = (px > e200) if side == Side.BUY else (px < e200)

        thin_cpr = True
        cpr_past_ok = True
        if cpr_range and cpr_range[0] > 0 and cpr_range[1] >= cpr_range[0] and px > 0:
            bc, tc = float(cpr_range[0]), float(cpr_range[1])
            thin_cpr = ((tc - bc) / px) * 100.0 < 0.25
            if ema_curr > 0:
                cpr_past_ok = (ema_curr > tc) if side == Side.BUY else (ema_curr < bc)

        sector_ok = bool(sector_aligned) if sector_aligned is not None else True
        vol_ok = rvol >= 1.3

        # Remaining daily breathing room check
        adr = float(getattr(self, "_daily_adr_rupees", {}).get(symbol, 0.0) or 0.0)
        d_hl = self._daily_high_low.get((symbol, candle.timestamp_ist.date()))
        room_pct = 1.0
        if adr > 0 and d_hl is not None:
            room_pct = max(0.0, 1.0 - (d_hl[0] - d_hl[1]) / adr)

        or_pair = self._opening_ranges.get(symbol)
        or_break = True
        if or_pair is not None:
            or_break = (px > or_pair[0]) if side == Side.BUY else (px < or_pair[1])

        bar_clean = (candle.close > candle.open) if side == Side.BUY else (candle.close < candle.open)

        if strategy_name == "TREND_MOMENTUM":
            return {
                "morning_range_breakout": or_break,
                "mtf_macd_align": macd_both_ok,
                "parent_sector_strength": sector_ok,
                "steep_ema20_slope": signed_slope > 0.0002 or (not ema_hist),
                "ema200_align": ema200_ok,
                "vwap_confirmation": vwap_side_ok,
                "volume_expansion": vol_ok,
                "thin_daily_cpr": thin_cpr,
                "ema20_past_cpr": cpr_past_ok,
                "nifty50_align": sector_ok,
            }
        if strategy_name == "MEAN_REVERSION":
            stretch_ok = abs(px - vwap) / max(1e-6, px) >= 0.003
            rsi_val = float(getattr(candle, "rsi", 50.0) or 50.0)
            rsi_ext = (rsi_val <= 35.0) if side == Side.BUY else (rsi_val >= 65.0)
            return {
                "vwap_stretch": stretch_ok,
                "exhaustion_rejection": bar_clean,
                "calm_parent_sector": sector_ok,
                "rsi_extreme": rsi_ext or not hasattr(candle, "rsi"),
                "fading_volume_climax": rvol <= 2.5,
                "cpr_pivot_support": cpr_past_ok,
                "mtf_macd_turn": macd_both_ok,
                "broad_market_calm": sector_ok,
                "reversal_bar_close": bar_clean,
                "remaining_breathing_room": room_pct >= 0.40,
            }
        if strategy_name == "HIGH_RVOL_BREAKOUT":
            rvol_min = float(getattr(settings, "rvol_min_multiplier", 2.0) or 2.0)
            return {
                "rvol_surge": rvol >= rvol_min,
                "morning_range_break": or_break,
                "sector_outperformance": sector_ok,
                "tight_morning_consolidation": thin_cpr,
                "vwap_hold": vwap_side_ok,
                "clean_break_cpr": cpr_past_ok,
                "mtf_macd_surge": macd_both_ok,
                "nifty50_support": sector_ok,
                "full_bar_breakout": bar_clean,
                "remaining_breathing_room": room_pct >= 0.35,
            }
        # MORNING_GAP_FILL
        return {
            "clean_gap_size": True,
            "first_15m_stall": True,
            "vwap_reclaim_break": vwap_side_ok,
            "no_news_shock": True,
            "mtf_macd_turn_close": macd_both_ok,
            "calm_parent_sector": sector_ok,
            "exhaustion_rejection": bar_clean,
            "clear_cpr_path": cpr_past_ok,
            "fading_opening_volume": rvol <= 2.5,
            "broad_market_calm": sector_ok,
        }

    def _compute_live_confidence(
        self,
        symbol: str,
        side: Side,
        candle: Candle,
        cpr_range: Optional[Tuple[float, float]],
        sector_aligned: Optional[bool],
        check_macd: bool = False,
        is_entry: bool = True,
        strategy_name: Optional[str] = None,
    ) -> ConfidenceResult:
        """Shared confidence calculator: 10-clue builder for main strategies, 5-factor for NIFTY50_SCALP."""
        m30_ok, m1h_ok = self._resolve_macd_alignment(symbol, side) if check_macd else (None, None)
        if strategy_name and strategy_name in {
            "TREND_MOMENTUM",
            "MEAN_REVERSION",
            "HIGH_RVOL_BREAKOUT",
            "MORNING_GAP_FILL",
        }:
            clue_checks = self._evaluate_strategy_10clues(
                strategy_name=strategy_name,
                symbol=symbol,
                side=side,
                candle=candle,
                cpr_range=cpr_range,
                sector_aligned=sector_aligned,
                m30_ok=m30_ok,
                m1h_ok=m1h_ok,
            )
            return compute_strategy_10clue_confidence(strategy_name, clue_checks)

        ema_hist = self._ema20_history.get(symbol)
        ema_curr = ema_hist[-1] if ema_hist else self._index_ema_20.get(symbol)
        ema_prev = ema_hist[-2] if (ema_hist and len(ema_hist) >= 2) else None
        return compute_trade_confidence(
            side=side,
            ltp=float(candle.close),
            ema20_history=ema_hist,
            ema20_curr=ema_curr,
            ema20_prev=ema_prev,
            cpr_bc=cpr_range[0] if cpr_range else None,
            cpr_tc=cpr_range[1] if cpr_range else None,
            ema200=float(candle.ema_200) if candle.ema_200 else None,
            rvol=float(candle.rvol) if candle.rvol is not None else 0.0,
            sector_aligned=sector_aligned,
            macd_30m_aligned=m30_ok,
            macd_1h_aligned=m1h_ok,
            is_entry=is_entry,
        )

    async def _refresh_open_position_confidence(self, symbol: str, candle: Candle) -> None:
        """Recalculates live confidence score for an open position on each candle close."""
        pos = self.open_positions.get(symbol) if self.open_positions else None
        if pos is None:
            return

        profile = self.profiles.get(symbol)
        parent_index = profile.parent_index if profile is not None else "NIFTY 50"
        idx_candle = self._latest_candles.get((parent_index, Timeframe.M5))
        sector_aligned: Optional[bool] = None
        if idx_candle is not None:
            idx_ref = float(idx_candle.vwap) if getattr(idx_candle, "vwap", None) else float(idx_candle.open)
            if idx_ref > 0:
                sector_aligned = (idx_candle.close >= idx_ref) if pos.side == Side.BUY else (idx_candle.close <= idx_ref)

        cpr_b = self._cpr_levels.get(symbol)
        conf_res = self._compute_live_confidence(
            symbol=symbol,
            side=pos.side,
            candle=candle,
            cpr_range=cpr_b,
            sector_aligned=sector_aligned,
            check_macd=True,
            is_entry=False,
            strategy_name=pos.strategy_name,
        )
        if pos.confidence == conf_res.confidence and pos.confidence_breakdown == conf_res.breakdown:
            return

        prev_pct = round(float(pos.confidence) * 100) if pos.confidence is not None else None
        if self.order_manager is not None and hasattr(self.order_manager, "update_position_confidence"):
            await self.order_manager.update_position_confidence(
                symbol=symbol,
                confidence=conf_res.confidence,
                breakdown=conf_res.breakdown,
                timestamp_ist=candle.timestamp_ist,
            )
        else:
            pos.confidence = conf_res.confidence
            pos.confidence_breakdown = conf_res.breakdown
            await self.bus.publish(
                PositionUpdatedEvent(symbol=symbol, position=pos, timestamp_ist=candle.timestamp_ist)
            )
        if prev_pct is not None and prev_pct != conf_res.score_pct:
            logger.info(
                f"[LIVE CONFIDENCE] {symbol} {pos.side.value}: {prev_pct}% -> {conf_res.score_pct}% ({conf_res.tier})"
            )

    def _resolve_daily_adr_rupees(
        self,
        symbol: str,
        price: float,
        profile: Optional[StockProfile] = None,
        candle: Optional[Candle] = None,
    ) -> float:
        """Resolves daily ADR (INR) from seeded 14-day warmup, StockProfile.adr_pct, or M5 ATR."""
        if symbol in self._daily_adr_rupees and self._daily_adr_rupees[symbol] > 0:
            return self._daily_adr_rupees[symbol]
        if profile is not None and getattr(profile, "adr_pct", 0.0) > 0:
            return round(price * (float(profile.adr_pct) / 100.0), 2)
        if candle is not None and getattr(candle, "atr_14", 0.0) > 0:
            return round(float(candle.atr_14) * 4.5, 2)
        return 0.0

    def seed_index_ema_20(self, index_symbol: str, ema_20: float) -> None:
        """Seeds or overrides parent sector index EMA(20)."""
        self._index_ema_20[index_symbol] = round(ema_20, 2)

    def get_latest_candle(self, symbol: str, timeframe: Timeframe = Timeframe.M5) -> Optional[Candle]:
        """Returns the most recent closed candle for a symbol and timeframe."""
        return self._latest_candles.get((symbol, timeframe))

    def get_sentinel_tag(self, symbol: str) -> NewsSentinelTag:
        """Retrieves active Sentinel risk assessment for a symbol."""
        return self.sentinel.get_effective_risk_multiplier(symbol)

    async def on_tick(self, event: TickEvent) -> None:
        """Tracks live ticks and dynamically discovers opening range levels (09:15 - 09:30 IST)."""
        tick = event.tick
        sym = tick.tradingsymbol
        self._latest_ticks[sym] = tick

        tick_ist = (
            tick.timestamp_ist.astimezone(IST_TZ)
            if tick.timestamp_ist.tzinfo
            else tick.timestamp_ist.replace(tzinfo=IST_TZ)
        )
        tick_time = tick_ist.time()
        if tick_time >= time(9, 15):
            self._session_opens.setdefault((sym, tick_ist.date()), float(tick.ltp))
            if tick.ltp > 0:
                hl_key = (sym, tick_ist.date())
                prev_hl = self._daily_high_low.get(hl_key)
                if prev_hl is None:
                    self._daily_high_low[hl_key] = (float(tick.ltp), float(tick.ltp))
                else:
                    self._daily_high_low[hl_key] = (max(prev_hl[0], float(tick.ltp)), min(prev_hl[1], float(tick.ltp)))
        # Track 09:15 - 09:30 Opening Range
        if time(9, 15) <= tick_time <= time(9, 30):
            current_or = self._opening_ranges.get(sym)
            if current_or is None:
                self._opening_ranges[sym] = (tick.ltp, tick.ltp)
            else:
                or_h = max(current_or[0], tick.ltp)
                or_l = min(current_or[1], tick.ltp)
                self._opening_ranges[sym] = (or_h, or_l)

    def _update_daily_high_low(self, sym: str, trade_date: date, high: float, low: float) -> None:
        if high <= 0 or low <= 0:
            return
        key = (sym, trade_date)
        prev = self._daily_high_low.get(key)
        if prev is None:
            self._daily_high_low[key] = (float(high), float(low))
        else:
            self._daily_high_low[key] = (max(prev[0], float(high)), min(prev[1], float(low)))

    def _compute_swing_metrics(
        self,
        sym: str,
        price: float,
        profile: Optional[StockProfile] = None,
        candle: Optional[Candle] = None,
    ) -> Dict[str, float]:
        if candle is not None:
            bar_dt = (
                candle.timestamp_ist.astimezone(IST_TZ)
                if candle.timestamp_ist.tzinfo
                else candle.timestamp_ist.replace(tzinfo=IST_TZ)
            )
            bar_date = bar_dt.date()
        else:
            bar_date = datetime.now(IST_TZ).date()

        hl = self._daily_high_low.get((sym, bar_date))
        if hl is not None:
            today_range = max(0.0, float(hl[0]) - float(hl[1]))
        elif candle is not None:
            today_range = max(0.0, float(candle.high) - float(candle.low))
        else:
            today_range = 0.0

        adr_points = self._resolve_daily_adr_rupees(sym, price, profile, candle)
        swing_used_pct = round((today_range / adr_points) * 100.0, 2) if adr_points > 0 else 0.0
        return {
            "adr_points": round(adr_points, 2),
            "today_range": round(today_range, 2),
            "swing_used_pct": swing_used_pct,
        }

    async def _record_funnel_log(
        self,
        candle: Candle,
        profile: Optional[StockProfile],
        stage: str,
        passed: bool,
        reason: str,
    ) -> Dict[str, Any]:
        """Appends a structured stage evaluation entry into rolling funnel_logs and emits FunnelLogEvent."""
        bar_ist = (
            candle.timestamp_ist.astimezone(IST_TZ)
            if candle.timestamp_ist.tzinfo
            else candle.timestamp_ist.replace(tzinfo=IST_TZ)
        )
        swing_metrics = self._compute_swing_metrics(
            candle.tradingsymbol,
            float(candle.close),
            profile,
            candle,
        )
        entry: Dict[str, Any] = {
            "id": str(uuid.uuid4()),
            "date_ist": bar_ist.date().isoformat(),
            "timestamp_ist": bar_ist.strftime("%H:%M:%S"),
            "full_timestamp_ist": bar_ist.isoformat(),
            "symbol": candle.tradingsymbol,
            "parent_index": profile.parent_index if profile else "",
            "regime": profile.cluster_regime.value if profile else "",
            "stage": stage,
            "passed": bool(passed),
            "close": round(float(candle.close), 2),
            "vwap": round(float(candle.vwap), 2) if candle.vwap is not None else None,
            "ema200": round(float(candle.ema_200), 2) if candle.ema_200 is not None else None,
            "rvol": round(float(candle.rvol), 2) if candle.rvol is not None else 0.0,
            "adr_points": swing_metrics["adr_points"],
            "today_range": swing_metrics["today_range"],
            "swing_used_pct": swing_metrics["swing_used_pct"],
            "reason": reason,
        }
        self.funnel_logs.append(entry)
        try:
            await self.bus.publish(FunnelLogEvent(log=entry))
        except Exception:
            pass
        return entry

    async def on_candle_close(self, event: CandleCloseEvent) -> Optional[Signal]:
        """
        EventBus handler for CandleCloseEvent.
        Evaluates dual-confirmation micro-strategies upon M5 candle closures.
        """
        candle = event.candle
        sym = candle.tradingsymbol
        tf = candle.timeframe

        # Cache candle
        self._latest_candles[(sym, tf)] = candle
        bar_ist_dt = (
            candle.timestamp_ist.astimezone(IST_TZ)
            if candle.timestamp_ist.tzinfo
            else candle.timestamp_ist.replace(tzinfo=IST_TZ)
        )
        self._update_daily_high_low(sym, bar_ist_dt.date(), float(candle.high), float(candle.low))

        # Maintain incremental EMA(20)
        alpha_20 = 2.0 / (20 + 1)
        if sym not in self._index_ema_20:
            self._index_ema_20[sym] = candle.vwap if candle.vwap else candle.close
        else:
            self._index_ema_20[sym] = round(candle.close * alpha_20 + self._index_ema_20[sym] * (1.0 - alpha_20), 2)
        self._ema20_history.setdefault(sym, deque(maxlen=20)).append(float(self._index_ema_20[sym]))
        self._update_resampled_tf_closes(sym, bar_ist_dt, float(candle.close))

        # Dynamically recalculate live confidence on open positions on every M1/M5 candle close
        await self._refresh_open_position_confidence(sym, candle)

        # Micro-strategies strictly evaluate on M5 interval
        if tf != Timeframe.M5:
            return None

        m5_hist = self._m5_history.setdefault(sym, deque(maxlen=60))
        m5_hist.append(candle)

        # Optional Early Trend-Break Exit on M5 close (crosses VWAP & parent sector flips against position)
        await self._maybe_trigger_early_trend_exit(sym, candle)

        # Check if trading strategy evaluation is paused
        if self.is_paused:
            logger.debug(f"[STRATEGY PAUSED] Skipping signal evaluation for {sym}")
            return None

        # Check if instrument is in tracked profiles
        profile = self.profiles.get(sym)
        if profile is None or not profile.is_active:
            return None

        # Track evaluated candles in signal funnel
        self.funnel_metrics["candles_evaluated"] += 1

        # Optional Top-20 Nifty 50 Trade Book Watchlist Gate
        if getattr(settings, "enforce_top20_watchlist", False) and sym not in TOP_20_NIFTY50_SYMBOLS:
            skip_msg = f"Skipped: {sym} not in Top-20 Nifty 50 Trade Book watchlist"
            logger.debug(f"[WATCHLIST FILTER] {skip_msg}")
            await self._record_funnel_log(candle, profile, "EVAL", False, skip_msg)
            return None

        # Price Range Gate (Rs.750 - Rs.1,00,000 by default)
        min_price = float(getattr(settings, "effective_min_stock_price", getattr(settings, "min_stock_price", getattr(settings, "min_trade_price", 750.0))))
        max_price = float(getattr(settings, "effective_max_stock_price", getattr(settings, "max_stock_price", getattr(settings, "max_trade_price", 100000.0))))
        if float(candle.close) < min_price or float(candle.close) > max_price:
            skip_msg = f"Skipped: Price Rs.{candle.close:.2f} outside [Rs.{min_price:.2f}, Rs.{max_price:.2f}]"
            logger.debug(f"[PRICE FILTER] {sym} {skip_msg}")
            await self._record_funnel_log(candle, profile, "EVAL", False, skip_msg)
            return None

        # Minimum Daily ADR (Rs.10+) & 1.5x Target Breathing-Room Gate
        min_adr = float(getattr(settings, "min_daily_adr_rupees", 10.0))
        daily_adr_rs = self._resolve_daily_adr_rupees(sym, float(candle.close), profile, candle)
        if daily_adr_rs < min_adr:
            skip_msg = f"Skipped: Daily ADR Rs.{daily_adr_rs:.2f} below min Rs.{min_adr:.2f}"
            logger.debug(f"[ADR FILTER] {sym} {skip_msg}")
            await self._record_funnel_log(candle, profile, "EVAL", False, skip_msg)
            return None

        _, _, _, est_tp_dist = compute_adr_scaled_sl_tp(float(candle.close), Side.BUY, daily_adr_rs)
        if daily_adr_rs < (1.5 * est_tp_dist):
            skip_msg = f"Skipped: Daily ADR Rs.{daily_adr_rs:.2f} < 1.5x Target Rs.{est_tp_dist:.2f}"
            logger.debug(f"[ADR ROOM FILTER] {sym} {skip_msg}")
            await self._record_funnel_log(candle, profile, "EVAL", False, skip_msg)
            return None

        # Strategy Regime Toggles (persisted in Settings & Keys)
        if profile.cluster_regime == ClusterRegime.TREND_MOMENTUM and not getattr(settings, "enable_trend_strategy", True):
            logger.debug(f"[STRATEGY TOGGLE] TREND_MOMENTUM disabled; skipping {sym}")
            await self._record_funnel_log(candle, profile, "EVAL", False, "TREND_MOMENTUM disabled in Settings")
            return None
        if profile.cluster_regime == ClusterRegime.MEAN_REVERSION and not getattr(settings, "enable_mean_reversion_strategy", True):
            logger.debug(f"[STRATEGY TOGGLE] MEAN_REVERSION disabled; skipping {sym}")
            await self._record_funnel_log(candle, profile, "EVAL", False, "MEAN_REVERSION disabled in Settings")
            return None
        if profile.cluster_regime == ClusterRegime.HIGH_RVOL_BREAKOUT and not getattr(settings, "enable_rvol_breakout_strategy", True):
            logger.debug(f"[STRATEGY TOGGLE] HIGH_RVOL_BREAKOUT disabled; skipping {sym}")
            await self._record_funnel_log(candle, profile, "EVAL", False, "HIGH_RVOL_BREAKOUT disabled in Settings")
            return None

        # 1. Gate 1: Pre-Market Sentinel Risk Assessment
        tag = self.get_sentinel_tag(sym)
        if tag.status == SentinelStatus.DO_NOT_TRADE or tag.risk_multiplier <= 0.0:
            logger.info(
                f"[GATE 1 BLOCKED] {sym} is locked out by Sentinel: {tag.status.value} - {tag.reason}"
            )
            await self._record_funnel_log(candle, profile, "EVAL", False, f"Sentinel DO_NOT_TRADE: {tag.reason}")
            return None

        # 2. Gate 2: Flash Volatility Anomaly Freeze Guard (MEAN_REVERSION only)
        if profile.cluster_regime == ClusterRegime.MEAN_REVERSION:
            if self.anomaly_detector and self.anomaly_detector.is_symbol_frozen(sym, candle.timestamp_ist):
                logger.info(
                    f"[GATE 2 BLOCKED] {sym} MEAN_REVERSION is temporarily frozen due to flash volatility"
                )
                await self._record_funnel_log(candle, profile, "EVAL", False, "Frozen by flash volatility anomaly guard")
                return None

        await self._record_funnel_log(
            candle,
            profile,
            "EVAL",
            True,
            f"Evaluated M5 bar ({profile.cluster_regime.value} | RVOL={float(candle.rvol or 0.0):.2f})",
        )

        # 2b. Daily Swing Exhaustion Guard (Block entries after >= 70% of daily ADR is already used)
        max_swing_ratio = float(getattr(settings, "max_daily_swing_used_pct", 0.70))
        swing_metrics = self._compute_swing_metrics(sym, float(candle.close), profile, candle)
        if daily_adr_rs > 0 and max_swing_ratio > 0 and (swing_metrics["today_range"] / daily_adr_rs) >= max_swing_ratio:
            exhaust_msg = (
                f"Exhausted daily swing: {swing_metrics['swing_used_pct']:.0f}% of "
                f"₹{daily_adr_rs:.0f} daily breathing space already used"
            )
            logger.debug(f"[SWING EXHAUSTED] {sym} {exhaust_msg}")
            await self._record_funnel_log(candle, profile, "STOCK", False, exhaust_msg)
            return None

        # 3. Gate 3: Dual Confirmation with Parent Sector Index
        parent_index = profile.parent_index
        idx_candle = self._latest_candles.get((parent_index, Timeframe.M5))
        if idx_candle is None:
            logger.debug(
                f"Parent index '{parent_index}' M5 candle not yet available for confirmation of {sym}"
            )
            await self._record_funnel_log(candle, profile, "STOCK", False, f"Parent index {parent_index} bar unavailable")
            return None

        # Build strategy evaluation bar payloads
        or_range = self._opening_ranges.get(sym, (candle.high, candle.low))
        cpr_range = self._cpr_levels.get(sym, (round(candle.close * 0.995, 2), round(candle.close * 1.005, 2)))

        stock_bar: Dict[str, Any] = {
            "timestamp": candle.timestamp_ist,
            "open": candle.open,
            "high": candle.high,
            "low": candle.low,
            "close": candle.close,
            "volume": candle.volume,
            "vwap": candle.vwap,
            "ema_200": candle.ema_200,
            "ema_20": candle.close,  # Streaming candle approximation
            "atr_14": candle.atr_14,
            "rvol": candle.rvol,
            "or_high": or_range[0],
            "or_low": or_range[1],
            "cpr_bottom": cpr_range[0],
            "cpr_top": cpr_range[1],
        }

        idx_ema_20 = self._index_ema_20.get(
            parent_index, idx_candle.vwap if idx_candle.vwap is not None else idx_candle.close * 0.999
        )

        index_bar: Dict[str, Any] = {
            "timestamp": idx_candle.timestamp_ist,
            "open": idx_candle.open,
            "high": idx_candle.high,
            "low": idx_candle.low,
            "close": idx_candle.close,
            "volume": idx_candle.volume,
            "vwap": idx_candle.vwap,
            "ema_200": idx_candle.ema_200,
            "ema_20": idx_ema_20,
            "atr_14": idx_candle.atr_14,
            "rvol": idx_candle.rvol,
        }

        # Select mapped micro-strategy
        strategy = self._strategies.get(profile.cluster_regime)
        if strategy is None:
            strategy = get_strategy_for_regime(profile.cluster_regime)
            self._strategies[profile.cluster_regime] = strategy

        # Track stock rule & sector filter passes for telemetry funnel
        passed_stock = False
        passed_sector = False
        c = stock_bar["close"]
        v = stock_bar.get("vwap")
        e200 = stock_bar.get("ema_200")
        oh = stock_bar.get("or_high")
        ol = stock_bar.get("or_low")

        if profile.cluster_regime == ClusterRegime.TREND_MOMENTUM:
            long_stk = oh is not None and v is not None and e200 is not None and c > oh and c > v and c > e200
            short_stk = ol is not None and v is not None and e200 is not None and c < ol and c < v and c < e200
            passed_stock = long_stk or short_stk
            if passed_stock and idx_candle.vwap is not None:
                passed_sector = (long_stk and idx_candle.close > idx_candle.vwap and idx_candle.close > idx_ema_20) or (
                    short_stk and idx_candle.close < idx_candle.vwap and idx_candle.close < idx_ema_20
                )
        elif profile.cluster_regime == ClusterRegime.MEAN_REVERSION:
            cb, ct = cpr_range
            a14 = stock_bar.get("atr_14", 5.0)
            long_stk = v is not None and c <= (v - 1.5 * a14) and c >= cb
            short_stk = v is not None and c >= (v + 1.5 * a14) and c <= ct
            passed_stock = long_stk or short_stk
            if passed_stock and idx_candle.vwap is not None and idx_candle.vwap > 0:
                passed_sector = abs(idx_candle.close - idx_candle.vwap) / idx_candle.vwap <= 0.01
        elif profile.cluster_regime == ClusterRegime.HIGH_RVOL_BREAKOUT:
            rv = stock_bar.get("rvol", 1.0)
            min_rv = profile.min_rvol_threshold
            long_stk = oh is not None and rv >= min_rv and c > oh
            short_stk = ol is not None and rv >= min_rv and c < ol
            passed_stock = long_stk or short_stk
            if passed_stock and stock_bar.get("open") and idx_candle.open:
                stk_ret = (c - stock_bar["open"]) / stock_bar["open"]
                idx_ret = (idx_candle.close - idx_candle.open) / idx_candle.open
                passed_sector = abs(stk_ret - idx_ret) >= 0.004

        if passed_stock:
            self.funnel_metrics["passed_stock_rule"] += 1
            await self._record_funnel_log(
                candle,
                profile,
                "STOCK",
                True,
                f"Stock rule passed ({profile.cluster_regime.value} | Close={c:.2f}, VWAP={v}, RVOL={float(candle.rvol or 0.0):.2f})",
            )
            await self._record_funnel_log(
                candle,
                profile,
                "SECTOR",
                bool(passed_sector),
                f"Sector {parent_index} {'confirmed' if passed_sector else 'diverged/not aligned'} "
                f"(Idx Close={idx_candle.close:.2f}, Idx VWAP={idx_candle.vwap})",
            )
        else:
            await self._record_funnel_log(
                candle,
                profile,
                "STOCK",
                False,
                f"Stock rule not met for {profile.cluster_regime.value} (Close={c:.2f}, ORH={oh}, ORL={ol})",
            )
        if passed_sector:
            self.funnel_metrics["passed_sector_filter"] += 1

        prev_bar = self._prev_candles.get(sym)
        signal = strategy.evaluate(
            stock_bar=stock_bar,
            index_bar=index_bar,
            profile=profile,
            prev_stock_bar=prev_bar,
        )

        # Fallback to 5th intraday strategy: Morning Gap-Fill (09:30 - 11:00 IST)
        bar_ist_open = (
            candle.timestamp_ist.astimezone(IST_TZ)
            if candle.timestamp_ist.tzinfo
            else candle.timestamp_ist.replace(tzinfo=IST_TZ)
        )
        if bar_ist_open.time() >= time(9, 15):
            self._session_opens.setdefault((sym, bar_ist_open.date()), float(candle.open))

        if signal is None and getattr(settings, "enable_gap_fill_strategy", True):
            signal = self._evaluate_morning_gap_fill(candle, profile, or_range)

        # Update previous bar cache
        self._prev_candles[sym] = stock_bar

        if signal is not None:
            # Scale SL/TP cleanly to each stock's daily breathing room (ADR: +Rs.3-4 -> +Rs.7-10)
            scaled_sl, scaled_tp, sl_dist, tp_dist = compute_adr_scaled_sl_tp(
                entry_price=signal.entry_price,
                side=signal.side,
                adr_rupees=daily_adr_rs,
            )
            signal.stop_loss = scaled_sl
            signal.target_price = scaled_tp
            signal.metadata["adr_rupees"] = daily_adr_rs
            signal.metadata["adr_sl_dist"] = sl_dist
            signal.metadata["adr_tp_dist"] = tp_dist

            # Compute 5-factor conviction score (50% -> 100%) across ALL strategies
            cpr_b = self._cpr_levels.get(sym)
            dir_sector_aligned = bool(passed_sector)
            if not dir_sector_aligned and idx_candle is not None:
                idx_ref = float(idx_candle.vwap) if getattr(idx_candle, "vwap", None) else float(idx_candle.open)
                if idx_ref > 0:
                    dir_sector_aligned = (idx_candle.close > idx_ref) if signal.side == Side.BUY else (idx_candle.close < idx_ref)
            conf_res = self._compute_live_confidence(
                symbol=sym,
                side=signal.side,
                candle=candle,
                cpr_range=cpr_b,
                sector_aligned=dir_sector_aligned,
                check_macd=False,
                is_entry=True,
                strategy_name=signal.strategy_name,
            )
            signal.confidence = conf_res.confidence
            signal.metadata["confidence_pct"] = conf_res.score_pct
            signal.metadata["confidence_tier"] = conf_res.tier
            signal.metadata["confidence_breakdown"] = conf_res.breakdown

            min_entry_raw = float(getattr(settings, "min_entry_confidence", 0.60))
            min_entry_conf = max(0.50, min_entry_raw / 100.0 if min_entry_raw > 1.0 else min_entry_raw)
            if float(signal.confidence) < min_entry_conf:
                msg = (
                    f"Confidence {float(signal.confidence) * 100:.0f}% below minimum entry gate "
                    f"{min_entry_conf * 100:.0f}%"
                )
                logger.info(f"[MIN CONFIDENCE BLOCKED] {sym} {signal.side.value}: {msg}")
                await self._record_funnel_log(candle, profile, "SIGNAL", False, msg)
                return None

            # Choppy-Lunch Volume Filter: Keep scanning 100 stocks, require RVOL >= 2.0 for new entries in 11:45-13:15 IST
            bar_ist = (
                candle.timestamp_ist.astimezone(IST_TZ)
                if candle.timestamp_ist.tzinfo
                else candle.timestamp_ist.replace(tzinfo=IST_TZ)
            )
            bar_t = bar_ist.time()
            if getattr(settings, "enable_lunch_volume_filter", True) and time(11, 45) <= bar_t <= time(13, 15):
                if float(candle.rvol or 0.0) < 2.0:
                    self.funnel_metrics["blocked_by_lunch_filter"] = (
                        self.funnel_metrics.get("blocked_by_lunch_filter", 0) + 1
                    )
                    msg = (
                        f"Blocked by Lunch Volume Filter (11:45-13:15 IST): RVOL={float(candle.rvol or 0.0):.2f} < 2.00"
                    )
                    logger.info(f"[LUNCH VOLUME FILTER] {sym} {signal.side.value} {msg}")
                    await self._record_funnel_log(candle, profile, "SIGNAL", False, msg)
                    return None

            # Gate 4: Broad Market (NIFTY 50) Trend Filter
            nifty_candle = self._latest_candles.get(("NIFTY 50", Timeframe.M5))
            if nifty_candle is not None and nifty_candle.vwap is not None and nifty_candle.vwap > 0:
                nifty_ema_20 = self._index_ema_20.get("NIFTY 50", nifty_candle.vwap)
                if signal.side == Side.BUY and (nifty_candle.close < nifty_candle.vwap or nifty_candle.close < nifty_ema_20):
                    self.funnel_metrics["blocked_by_market_filter"] = self.funnel_metrics.get("blocked_by_market_filter", 0) + 1
                    msg = f"Blocked by NIFTY 50 market filter (BUY while NIFTY below VWAP/EMA20)"
                    logger.info(
                        f"[MARKET FILTER BLOCKED] BUY signal on {sym} blocked: NIFTY 50 below VWAP/EMA20 "
                        f"(Close={nifty_candle.close:.2f}, VWAP={nifty_candle.vwap:.2f}, EMA20={nifty_ema_20:.2f})"
                    )
                    await self._record_funnel_log(candle, profile, "SIGNAL", False, msg)
                    return None
                elif signal.side == Side.SELL and (nifty_candle.close > nifty_candle.vwap or nifty_candle.close > nifty_ema_20):
                    self.funnel_metrics["blocked_by_market_filter"] = self.funnel_metrics.get("blocked_by_market_filter", 0) + 1
                    msg = f"Blocked by NIFTY 50 market filter (SELL while NIFTY above VWAP/EMA20)"
                    logger.info(
                        f"[MARKET FILTER BLOCKED] SELL signal on {sym} blocked: NIFTY 50 above VWAP/EMA20 "
                        f"(Close={nifty_candle.close:.2f}, VWAP={nifty_candle.vwap:.2f}, EMA20={nifty_ema_20:.2f})"
                    )
                    await self._record_funnel_log(candle, profile, "SIGNAL", False, msg)
                    return None

            # Gate 5: Pre-Order Hydrogen Vision Chart Trap Filter (only runs on confirmed signals when enabled)
            if getattr(settings, "enable_vision_filter", True):
                vision_res = await self.vision_filter.evaluate_signal(
                    signal=signal,
                    candles=list(self._m5_history.get(sym, [candle])),
                    or_levels=or_range,
                )
                signal.metadata["vision_filter"] = vision_res
                decision_label = "APPROVED" if vision_res.get("approved", True) else "VETOED"
                is_fail_open = bool(vision_res.get("fail_open", False))
                vision_msg = (
                    f"[VISION FILTER] {decision_label} {sym} {signal.side.value} "
                    f"(Conf={vision_res.get('confidence', 0.0):.2f}): {vision_res.get('reason', '')}"
                )
                if is_fail_open:
                    logger.debug(vision_msg)
                else:
                    logger.info(vision_msg)

                # Never pollute SENTINEL NEWSWIRE or RiskAlerts with fail-open / HTTP error noise
                if not vision_res.get("approved", True):
                    await self.bus.publish(
                        RiskAlertEvent(
                            symbol=sym,
                            level="WARNING",
                            message=vision_msg,
                            timestamp_ist=candle.timestamp_ist,
                        )
                    )
                    self.funnel_metrics["blocked_by_vision_filter"] = (
                        self.funnel_metrics.get("blocked_by_vision_filter", 0) + 1
                    )
                    await self._record_funnel_log(
                        candle,
                        profile,
                        "SIGNAL",
                        False,
                        f"Vision trap veto: {vision_res.get('reason', '')}",
                    )
                    return None

            self.funnel_metrics["signals_emitted"] += 1
            if not passed_stock:
                self.funnel_metrics["passed_stock_rule"] += 1
            if not passed_sector:
                self.funnel_metrics["passed_sector_filter"] += 1

            await self._record_funnel_log(
                candle,
                profile,
                "SIGNAL",
                True,
                f"Signal emitted: {signal.side.value} @ Rs.{signal.entry_price:.2f} "
                f"(SL: {signal.stop_loss:.2f}, TP: {signal.target_price:.2f})",
            )

            logger.info(
                f"[SIGNAL GENERATED] {signal.strategy_name} -> {signal.tradingsymbol} {signal.side.value} "
                f"@ {signal.entry_price} (SL: {signal.stop_loss}, TP: {signal.target_price}, Conf: {signal.confidence})"
            )
            self.emitted_signals.append(signal)
            if signal.strategy_name == "MORNING_GAP_FILL":
                self._gap_fill_triggered.add((sym, bar_ist.date()))
            # Broadcast SignalEvent on EventBus
            await self.bus.publish(SignalEvent(signal=signal))
            return signal

        return None

    def _evaluate_morning_gap_fill(
        self,
        candle: Candle,
        profile: StockProfile,
        or_range: Tuple[float, float],
    ) -> Optional[Signal]:
        """Evaluates 5th strategy (MORNING_GAP_FILL) between 09:30 and 11:00 IST on 1.0%-2.5% overnight gaps."""
        sym = candle.tradingsymbol
        bar_ist = (
            candle.timestamp_ist.astimezone(IST_TZ)
            if candle.timestamp_ist.tzinfo
            else candle.timestamp_ist.replace(tzinfo=IST_TZ)
        )
        bar_t = bar_ist.time()
        bar_d = bar_ist.date()

        if not (time(9, 30) <= bar_t <= time(11, 0)):
            return None
        if (sym, bar_d) in self._gap_fill_triggered:
            return None

        prev_close = self._prev_closes.get(sym)
        if not prev_close or prev_close <= 0:
            return None

        session_open = self._session_opens.get((sym, bar_d), float(candle.open))
        gap_pct = ((session_open - prev_close) / prev_close) * 100.0
        if not (1.0 <= abs(gap_pct) <= 2.5):
            return None

        rvol = float(candle.rvol or 0.0)
        if rvol < 1.2 or candle.vwap is None or candle.vwap <= 0:
            return None

        or_high, or_low = or_range
        atr = float(candle.atr_14) if (candle.atr_14 and candle.atr_14 > 0) else max(round(candle.close * 0.005, 2), 0.5)
        vwap_val = float(candle.vwap)

        side: Optional[Side] = None
        stop_loss = 0.0
        target_price = 0.0

        if gap_pct >= 1.0 and candle.close < or_low and candle.close < vwap_val:
            # Exhausted gap-up breaking below 09:15-09:30 OR low & VWAP -> SELL fade
            side = Side.SELL
            stop_loss = round(max(or_high, candle.close) + 1.0 * atr, 2)
            atr_target = round(candle.close - 1.8 * atr, 2)
            target_price = round(prev_close, 2) if prev_close < (candle.close - 0.5 * atr) else atr_target
            if target_price <= 0 or target_price >= candle.close:
                target_price = max(0.05, round(candle.close - 1.8 * atr, 2))
        elif gap_pct <= -1.0 and candle.close > or_high and candle.close > vwap_val:
            # Oversold gap-down reclaiming 09:15-09:30 OR high & VWAP -> BUY fill
            side = Side.BUY
            stop_loss = max(0.05, round(min(or_low, candle.close) - 1.0 * atr, 2))
            atr_target = round(candle.close + 1.8 * atr, 2)
            target_price = round(prev_close, 2) if prev_close > (candle.close + 0.5 * atr) else atr_target
            if target_price <= candle.close:
                target_price = round(candle.close + 1.8 * atr, 2)

        if side is None:
            return None

        confidence = round(min(0.92, 0.72 + max(0.0, rvol - 1.2) * 0.08), 2)
        return Signal(
            signal_id=str(uuid.uuid4()),
            tradingsymbol=sym,
            parent_index=profile.parent_index,
            side=side,
            entry_price=round(float(candle.close), 2),
            stop_loss=stop_loss,
            target_price=target_price,
            confidence=confidence,
            strategy_name="MORNING_GAP_FILL",
            generated_at_ist=candle.timestamp_ist,
            metadata={
                "strategy": "MORNING_GAP_FILL",
                "gap_pct": round(gap_pct, 2),
                "prev_close": prev_close,
                "session_open": round(session_open, 2),
                "or_high": or_high,
                "or_low": or_low,
                "rvol": round(rvol, 2),
            },
        )

    async def _maybe_trigger_early_trend_exit(self, sym: str, candle: Candle) -> None:
        """Exits an open position early on M5 close when stock crosses VWAP and parent sector flips against it."""
        if not getattr(settings, "enable_early_trend_exit", False):
            return
        pos = self.open_positions.get(sym) if self.open_positions else None
        if pos is None or getattr(pos, "strategy_name", None) == "NIFTY50_SCALP" or candle.vwap is None or candle.vwap <= 0:
            return
        high_conf_raw = float(getattr(settings, "high_confidence_threshold", 0.80))
        high_conf_thresh = high_conf_raw / 100.0 if high_conf_raw > 1.0 else high_conf_raw
        if getattr(pos, "confidence", None) is not None and float(pos.confidence) >= high_conf_thresh:
            return

        profile = self.profiles.get(sym)
        parent_index = profile.parent_index if profile is not None else "NIFTY 50"
        idx_candle = self._latest_candles.get((parent_index, Timeframe.M5))
        if idx_candle is None or idx_candle.vwap is None or idx_candle.vwap <= 0:
            return

        crossed_vwap_bearish = pos.side == Side.BUY and candle.close < candle.vwap and idx_candle.close < idx_candle.vwap
        crossed_vwap_bullish = pos.side == Side.SELL and candle.close > candle.vwap and idx_candle.close > idx_candle.vwap
        if not (crossed_vwap_bearish or crossed_vwap_bullish):
            return

        logger.warning(
            f"[EARLY TREND-BREAK EXIT] {sym} ({pos.side.value}) crossed VWAP ({candle.close:.2f} vs {candle.vwap:.2f}) "
            f"& {parent_index} flipped ({idx_candle.close:.2f} vs {idx_candle.vwap:.2f})"
        )
        await self._record_funnel_log(
            candle,
            profile,
            "EXIT",
            True,
            f"Early Trend-Break Exit triggered ({pos.side.value} crossed VWAP & {parent_index} flipped)",
        )
        await self.bus.publish(
            EarlyExitEvent(
                symbol=sym,
                reason="EARLY_TREND_EXIT",
                price=float(candle.close),
                timestamp_ist=candle.timestamp_ist,
            )
        )
