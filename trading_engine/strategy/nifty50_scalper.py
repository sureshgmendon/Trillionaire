"""
Trillionaire Trading Engine - Parallel NIFTY 50 Quick Scalp (MTF MACD + 2-Bar Entry)
Runs independently of the main M5 LiveStrategyRunner when settings.enable_nifty50_scalp is enabled:
- Morning window opens at 09:18 IST after the first three 1m candles (09:15-09:18) settle cleanly,
  falling back to waiting for 09:20 IST when opening 1m direction is mixed/indecisive.
- Higher-timeframe directional bias: 1H, 2H, 4H MACD alignment confirmed by 30m MACD momentum.
- Fast 2-bar entry: 2 consecutive matching M1 candles + confirming M5 MACD crossover,
  without blocking on flat short-term EMA or uncrossed CPR levels.
- Dual-Break Early Exit: exits active positions early only when BOTH short-term EMA flattens/bends
  against the trade AND 15m MACD crosses over against the trade simultaneously (ignoring 5m noise).
- Wide Rupee Safety Seatbelt: generous hard stop underneath every position to absorb 5m volatility spikes.
"""

from collections import deque
from dataclasses import dataclass
from datetime import date, datetime, time
from typing import Any, Deque, Dict, List, Optional, Sequence, Tuple
import uuid
from loguru import logger

from config.settings import settings
from sentinel.orchestrator import SentinelOrchestrator
from shared.constants import IST_TZ, NIFTY50_SYMBOLS
from shared.enums import SentinelStatus, Side, Timeframe
from shared.schemas import Candle, Signal, Tick
from trading_engine.core.event_bus import (
    CandleCloseEvent,
    EarlyExitEvent,
    EventBus,
    FunnelLogEvent,
    SignalEvent,
    TickEvent,
    bus,
)

SCALP_STRATEGY_NAME = "NIFTY50_SCALP"
NIFTY_INDEX_SYMBOL = "NIFTY 50"
MIN_SCALP_PRICE = 1500.0
COOLDOWN_SECONDS = 15 * 60
WIDE_SEATBELT_PCT = 0.008
WIDE_SEATBELT_ATR_MULT = 3.0
WIDE_SEATBELT_TP_R = 1.8
EMA20_ALPHA = 2.0 / 21.0

RESAMPLED_INTERVALS_MIN: Tuple[int, ...] = (5, 15, 30, 60, 120, 240)

SCALP_WINDOWS: Tuple[Tuple[time, time], ...] = (
    (time(9, 18), time(11, 15)),
    (time(13, 30), time(14, 30)),
)


@dataclass(frozen=True)
class MacdSnapshot:
    """Computed MACD (12, 26, 9) state for current and prior completed bar."""
    macd: float
    signal: float
    histogram: float
    prev_macd: float
    prev_signal: float
    prev_histogram: float

    @property
    def is_bullish_aligned(self) -> bool:
        return self.macd > self.signal and self.histogram > 0

    @property
    def is_bearish_aligned(self) -> bool:
        return self.macd < self.signal and self.histogram < 0

    @property
    def crossed_bullish(self) -> bool:
        return self.macd > self.signal and self.prev_macd <= self.prev_signal

    @property
    def crossed_bearish(self) -> bool:
        return self.macd < self.signal and self.prev_macd >= self.prev_signal


def compute_macd(
    closes: Sequence[float],
    fast: int = 12,
    slow: int = 26,
    signal_period: int = 9,
) -> MacdSnapshot:
    """Computes standard EMA-based MACD(12, 26, 9) snapshot cleanly for arbitrary close history."""
    if not closes or len(closes) < 2:
        return MacdSnapshot(0.0, 0.0, 0.0, 0.0, 0.0, 0.0)

    a_fast = 2.0 / (fast + 1.0)
    a_slow = 2.0 / (slow + 1.0)
    a_sig = 2.0 / (signal_period + 1.0)

    ema_f = float(closes[0])
    ema_s = float(closes[0])
    macd_vals: List[float] = [0.0]

    for price in closes[1:]:
        px = float(price)
        ema_f = px * a_fast + ema_f * (1.0 - a_fast)
        ema_s = px * a_slow + ema_s * (1.0 - a_slow)
        macd_vals.append(ema_f - ema_s)

    sig_line = macd_vals[0]
    sig_vals: List[float] = [sig_line]
    for m_val in macd_vals[1:]:
        sig_line = m_val * a_sig + sig_line * (1.0 - a_sig)
        sig_vals.append(sig_line)

    curr_m = macd_vals[-1]
    curr_s = sig_vals[-1]
    prev_m = macd_vals[-2]
    prev_s = sig_vals[-2]
    return MacdSnapshot(
        macd=round(curr_m, 4),
        signal=round(curr_s, 4),
        histogram=round(curr_m - curr_s, 4),
        prev_macd=round(prev_m, 4),
        prev_signal=round(prev_s, 4),
        prev_histogram=round(prev_m - prev_s, 4),
    )


def is_within_scalp_window(ts: datetime) -> bool:
    """Returns True when IST wall-clock time is inside 09:18-11:15 or 13:30-14:30."""
    ist_ts = ts.astimezone(IST_TZ) if ts.tzinfo else ts
    t = ist_ts.time()
    return any(start <= t <= end for start, end in SCALP_WINDOWS)


def _bucket_start_ist(dt: datetime, interval_min: int) -> datetime:
    """Maps an IST timestamp cleanly to market-open (09:15 IST) aligned multi-minute buckets."""
    dt_ist = dt.astimezone(IST_TZ) if dt.tzinfo else dt.replace(tzinfo=IST_TZ)
    total_mins = dt_ist.hour * 60 + dt_ist.minute
    open_mins = 9 * 60 + 15
    if total_mins >= open_mins:
        b_idx = (total_mins - open_mins) // interval_min
        bucket_mins = open_mins + b_idx * interval_min
    else:
        b_idx = total_mins // interval_min
        bucket_mins = b_idx * interval_min
    return dt_ist.replace(hour=bucket_mins // 60, minute=bucket_mins % 60, second=0, microsecond=0)


class Nifty50Scalper:
    """Isolated M1 scalper using MTF MACD alignment, 2-bar entry, and Dual-Break early exit."""

    def __init__(
        self,
        event_bus: Optional[EventBus] = None,
        sentinel_orchestrator: Optional[SentinelOrchestrator] = None,
        candle_aggregator: Optional[Any] = None,
        strategy_runner: Optional[Any] = None,
        open_positions: Optional[Dict[str, Any]] = None,
    ) -> None:
        self.bus = event_bus or bus
        self.sentinel = sentinel_orchestrator or SentinelOrchestrator()
        self.candle_aggregator = candle_aggregator
        self.strategy_runner = strategy_runner
        self.open_positions: Dict[str, Any] = open_positions if open_positions is not None else {}
        self.is_paused: bool = False

        self._latest_candles: Dict[Tuple[str, Timeframe], Candle] = {}
        self._latest_ticks: Dict[str, Tick] = {}
        self._daily_adr_rupees: Dict[str, float] = {}
        self._m1_history: Dict[str, Deque[Candle]] = {}
        self._m1_ema20: Dict[str, float] = {}
        self._m1_ema20_prev: Dict[str, float] = {}
        self._opening_bars: Dict[Tuple[str, date], List[int]] = {}
        self._resampled_closes: Dict[Tuple[str, int], Deque[float]] = {}
        self._active_bucket_ts: Dict[Tuple[str, int], datetime] = {}
        self._m5_crossover_side: Dict[str, Tuple[Side, datetime]] = {}
        self._evaluated_m1_keys: set[Tuple[str, datetime]] = set()
        self._last_signal_at: Dict[str, datetime] = {}
        self._early_exit_emitted: set[Tuple[str, datetime]] = set()
        self.emitted_signals: List[Signal] = []

        self.bus.subscribe(CandleCloseEvent, self.on_candle_close)
        self.bus.subscribe(TickEvent, self.on_tick)

    def seed_timeframe_closes(self, sym: str, interval_min: int, closes: Sequence[float]) -> None:
        """Seeds closing price history for a given symbol and timeframe interval (e.g. 5, 15, 30, 60, 120, 240)."""
        buf = self._resampled_closes.setdefault((sym, interval_min), deque(maxlen=300))
        buf.clear()
        for c in closes:
            buf.append(float(c))

    def seed_daily_adr(self, symbol: str, adr_rupees: float) -> None:
        """Seeds 14-day Average Daily Range (INR) for minimum daily swing verification."""
        if adr_rupees > 0:
            self._daily_adr_rupees[symbol] = round(float(adr_rupees), 2)

    def _resolve_daily_adr_rupees(self, symbol: str, price: float, candle: Candle) -> float:
        """Resolves daily ADR (INR) from seeded warmup, CandleAggregator, strategy profile, or M1 ATR."""
        if symbol in self._daily_adr_rupees and self._daily_adr_rupees[symbol] > 0:
            return self._daily_adr_rupees[symbol]
        if self.candle_aggregator is not None and hasattr(self.candle_aggregator, "get_daily_adr_rupees"):
            agg_adr = self.candle_aggregator.get_daily_adr_rupees(symbol)
            if agg_adr and agg_adr > 0:
                return float(agg_adr)
        if self.strategy_runner is not None:
            prof = getattr(self.strategy_runner, "profiles", {}).get(symbol)
            if prof is not None and getattr(prof, "adr_pct", 0.0) > 0:
                return round(price * (float(prof.adr_pct) / 100.0), 2)
        if getattr(candle, "atr_14", 0.0) > 0:
            return round(float(candle.atr_14) * 10.0, 2)
        return 0.0

    async def on_tick(self, event: TickEvent) -> None:
        """Caches latest LTP per symbol."""
        self._latest_ticks[event.tick.tradingsymbol] = event.tick

    async def on_candle_close(self, event: CandleCloseEvent) -> None:
        """Caches multi-timeframe bars, checks Dual-Break Early Exit, and evaluates M1 scalp entries."""
        candle = event.candle
        sym = candle.tradingsymbol
        bar_ts = candle.timestamp_ist.astimezone(IST_TZ) if candle.timestamp_ist.tzinfo else candle.timestamp_ist.replace(tzinfo=IST_TZ)
        self._latest_candles[(sym, candle.timeframe)] = candle

        # Direct higher-timeframe events (M5 / M15) update their indicator streams cleanly
        if candle.timeframe in (Timeframe.M5, Timeframe.M15):
            self._append_direct_tf_close(sym, candle.timeframe.minutes, candle.close, bar_ts)
            if candle.timeframe == Timeframe.M15 and getattr(settings, "enable_nifty50_scalp", False):
                await self._maybe_dual_break_exit(sym, candle, bar_ts)
            return

        if not getattr(settings, "enable_nifty50_scalp", False):
            return

        if candle.timeframe != Timeframe.M1 or sym == NIFTY_INDEX_SYMBOL:
            return

        # Prevent duplicate evaluation / 4x funnel increments if identical M1 bar arrives more than once
        eval_key = (sym, bar_ts)
        if eval_key in self._evaluated_m1_keys:
            return
        if len(self._evaluated_m1_keys) > 25000:
            self._evaluated_m1_keys.clear()
        self._evaluated_m1_keys.add(eval_key)

        ema_20 = self._update_m1_ema20(sym, candle)
        self._m1_history.setdefault(sym, deque(maxlen=60)).append(candle)
        self._update_resampled_from_m1(sym, candle.close, bar_ts)
        self._record_opening_direction(sym, candle, bar_ts)

        # Active position monitoring: ignore 5m noise, only exit on Dual-Break (short-term EMA bend + 15m MACD flip)
        if sym in self.open_positions:
            await self._maybe_dual_break_exit(sym, candle, bar_ts)

        if self.is_paused or sym not in NIFTY50_SYMBOLS:
            return

        if not is_within_scalp_window(bar_ts):
            return

        if not self._is_opening_settled(sym, bar_ts):
            return

        self._increment_funnel_counter("candles_evaluated")

        min_price = max(float(getattr(settings, "min_trade_price", 1000.0)), MIN_SCALP_PRICE)
        ltp = self._get_latest_price(sym, candle.close)
        if ltp < min_price:
            await self._emit_funnel_log(
                candle,
                "EVAL",
                False,
                f"M1 scalp skipped: Price Rs.{ltp:.2f} below min Rs.{min_price:.2f}",
            )
            return

        min_adr = float(getattr(settings, "min_daily_adr_rupees", 10.0))
        daily_adr_rs = self._resolve_daily_adr_rupees(sym, ltp, candle)
        if daily_adr_rs < min_adr:
            await self._emit_funnel_log(
                candle,
                "EVAL",
                False,
                f"M1 scalp skipped: Daily ADR Rs.{daily_adr_rs:.2f} below min Rs.{min_adr:.2f}",
            )
            return

        if self._in_cooldown(sym, bar_ts):
            await self._emit_funnel_log(candle, "EVAL", False, "M1 scalp skipped: 15m symbol cooldown active")
            return

        sentinel_tag = self.sentinel.get_effective_risk_multiplier(sym)
        if sentinel_tag.status == SentinelStatus.DO_NOT_TRADE or sentinel_tag.risk_multiplier <= 0.0:
            await self._emit_funnel_log(candle, "EVAL", False, f"M1 scalp blocked by Sentinel: {sentinel_tag.reason}")
            return

        side = self._evaluate_scalp_side(sym, candle, bar_ts)
        if side is None:
            await self._emit_funnel_log(
                candle,
                "EVAL",
                True,
                f"M1 MTF MACD evaluated (EMA20={ema_20:.2f}, Close={candle.close:.2f})",
            )
            return

        entry = round(candle.close, 2)
        stop_loss, target_price = self._calculate_wide_seatbelt_levels(entry, side, candle.atr_14)

        sig = Signal(
            signal_id=str(uuid.uuid4()),
            tradingsymbol=sym,
            parent_index=NIFTY_INDEX_SYMBOL,
            side=side,
            entry_price=entry,
            stop_loss=stop_loss,
            target_price=target_price,
            confidence=0.84,
            strategy_name=SCALP_STRATEGY_NAME,
            generated_at_ist=bar_ts,
        )
        self._last_signal_at[sym] = bar_ts
        self.emitted_signals.append(sig)
        self._increment_funnel_counter("passed_stock_rule")
        self._increment_funnel_counter("passed_sector_filter")
        self._increment_funnel_counter("signals_emitted")
        await self._emit_funnel_log(
            candle,
            "SIGNAL",
            True,
            f"M1 scalp MTF MACD + 2-bar signal: {side.value} @ Rs.{entry:.2f} (SL: {stop_loss:.2f}, TP: {target_price:.2f})",
        )
        logger.info(
            f"[{SCALP_STRATEGY_NAME}] {side.value} {sym} @ {entry:.2f} | "
            f"WideSeatbeltSL={stop_loss:.2f} TP={target_price:.2f} RVOL={candle.rvol:.2f}"
        )
        await self.bus.publish(SignalEvent(signal=sig))

    def _calculate_wide_seatbelt_levels(self, entry: float, side: Side, atr_14: float) -> Tuple[float, float]:
        """Computes a wide rupee safety seatbelt stop-loss and proportional target."""
        atr_band = WIDE_SEATBELT_ATR_MULT * atr_14 if atr_14 > 0 else 0.0
        sl_dist = max(atr_band, entry * WIDE_SEATBELT_PCT)
        tp_dist = sl_dist * WIDE_SEATBELT_TP_R
        if side == Side.BUY:
            return round(entry - sl_dist, 2), round(entry + tp_dist, 2)
        return round(entry + sl_dist, 2), round(entry - tp_dist, 2)

    def _append_direct_tf_close(self, sym: str, interval_min: int, close_px: float, bar_ts: datetime) -> None:
        buf = self._resampled_closes.setdefault((sym, interval_min), deque(maxlen=300))
        b_ts = _bucket_start_ist(bar_ts, interval_min)
        key = (sym, interval_min)
        if self._active_bucket_ts.get(key) == b_ts and buf:
            buf[-1] = float(close_px)
        else:
            self._active_bucket_ts[key] = b_ts
            buf.append(float(close_px))

        if interval_min == 5 and len(buf) >= 2:
            self._record_m5_crossover(sym, buf, bar_ts)

    def _update_resampled_from_m1(self, sym: str, close_px: float, bar_ts: datetime) -> None:
        """Aggregates incoming M1 closes into 5m, 15m, 30m, 1H, 2H, and 4H close streams."""
        for interval_min in RESAMPLED_INTERVALS_MIN:
            b_ts = _bucket_start_ist(bar_ts, interval_min)
            key = (sym, interval_min)
            buf = self._resampled_closes.setdefault(key, deque(maxlen=300))
            if self._active_bucket_ts.get(key) == b_ts and buf:
                buf[-1] = float(close_px)
            else:
                self._active_bucket_ts[key] = b_ts
                buf.append(float(close_px))
                if interval_min == 5 and len(buf) >= 2:
                    self._record_m5_crossover(sym, buf, bar_ts)

    def _record_m5_crossover(self, sym: str, m5_closes: Sequence[float], bar_ts: datetime) -> None:
        snap = compute_macd(list(m5_closes))
        if snap.crossed_bullish:
            self._m5_crossover_side[sym] = (Side.BUY, bar_ts)
        elif snap.crossed_bearish:
            self._m5_crossover_side[sym] = (Side.SELL, bar_ts)

    def _record_opening_direction(self, sym: str, candle: Candle, bar_ts: datetime) -> None:
        """Tracks directional polarity of the first three 1m candles (09:15-09:17 IST)."""
        t = bar_ts.time()
        if time(9, 15) <= t < time(9, 18):
            direction = 1 if candle.close > candle.open else (-1 if candle.close < candle.open else 0)
            self._opening_bars.setdefault((sym, bar_ts.date()), []).append(direction)

    def _is_opening_settled(self, sym: str, bar_ts: datetime) -> bool:
        """Allows 09:18-09:19 entry only if first 3 M1 candles aligned unanimously; else waits for 09:20."""
        t = bar_ts.time()
        if t >= time(9, 20):
            return True
        if t < time(9, 18):
            return False
        dirs = self._opening_bars.get((sym, bar_ts.date()), [])
        if len(dirs) >= 3 and len(set(dirs[:3])) == 1 and dirs[0] != 0:
            return True
        return False

    def _evaluate_scalp_side(self, sym: str, m1: Candle, bar_ts: datetime) -> Optional[Side]:
        """Confirms 1H/2H/4H + 30m MACD trend bias, M5 MACD crossover, and 2 consecutive matching M1 candles."""
        m1_hist = self._m1_history.get(sym)
        if not m1_hist or len(m1_hist) < 2:
            return None

        prev_m1, curr_m1 = m1_hist[-2], m1_hist[-1]
        two_green = prev_m1.close > prev_m1.open and curr_m1.close > curr_m1.open
        two_red = prev_m1.close < prev_m1.open and curr_m1.close < curr_m1.open
        if not (two_green or two_red):
            return None

        candidate_side = Side.BUY if two_green else Side.SELL

        # 1. Higher-Timeframe MACD alignment across 1H, 2H, 4H + 30m support
        for interval_min in (30, 60, 120, 240):
            closes = self._resampled_closes.get((sym, interval_min))
            if not closes or len(closes) < 2:
                return None
            snap = compute_macd(list(closes))
            if candidate_side == Side.BUY and not snap.is_bullish_aligned:
                return None
            if candidate_side == Side.SELL and not snap.is_bearish_aligned:
                return None

        # 2. Confirming 5-minute (M5) MACD crossover
        m5_closes = self._resampled_closes.get((sym, 5))
        m5_snap = compute_macd(list(m5_closes)) if m5_closes and len(m5_closes) >= 2 else None
        cross_rec = self._m5_crossover_side.get(sym)
        recent_cross = (
            cross_rec is not None
            and cross_rec[0] == candidate_side
            and (bar_ts - cross_rec[1]).total_seconds() <= 600
        )

        if candidate_side == Side.BUY:
            m5_confirmed = (m5_snap is not None and m5_snap.crossed_bullish) or (
                recent_cross and m5_snap is not None and m5_snap.macd > m5_snap.signal
            )
            return Side.BUY if m5_confirmed else None

        m5_confirmed = (m5_snap is not None and m5_snap.crossed_bearish) or (
            recent_cross and m5_snap is not None and m5_snap.macd < m5_snap.signal
        )
        return Side.SELL if m5_confirmed else None

    async def _maybe_dual_break_exit(self, sym: str, candle: Candle, bar_ts: datetime) -> None:
        """
        Dual-Break Early Exit: exits active position early ONLY when BOTH
        (a) short-term EMA flattens/bends against the trade AND
        (b) 15m MACD crosses over against the trade simultaneously.
        """
        pos = self.open_positions.get(sym)
        if pos is None:
            return
        if (sym, bar_ts) in self._early_exit_emitted:
            return

        ema_curr = self._m1_ema20.get(sym)
        ema_prev = self._m1_ema20_prev.get(sym)
        m15_closes = self._resampled_closes.get((sym, 15))
        if ema_curr is None or ema_prev is None or not m15_closes or len(m15_closes) < 2:
            return

        m15_snap = compute_macd(list(m15_closes))
        is_long = pos.side == Side.BUY
        ema_bent_against = (ema_curr <= ema_prev) if is_long else (ema_curr >= ema_prev)
        macd_15m_crossed_against = (
            m15_snap.crossed_bearish or (m15_snap.macd < m15_snap.signal and m15_snap.prev_macd >= m15_snap.prev_signal)
        ) if is_long else (
            m15_snap.crossed_bullish or (m15_snap.macd > m15_snap.signal and m15_snap.prev_macd <= m15_snap.prev_signal)
        )

        if not (ema_bent_against and macd_15m_crossed_against):
            return

        self._early_exit_emitted.add((sym, bar_ts))
        logger.warning(
            f"[DUAL-BREAK EARLY EXIT] {sym} ({pos.side.value}): EMA20 bent ({ema_prev:.2f} -> {ema_curr:.2f}) "
            f"& 15m MACD flipped ({m15_snap.macd:.3f} vs {m15_snap.signal:.3f})"
        )
        await self._emit_funnel_log(
            candle,
            "EXIT",
            True,
            f"Dual-Break Early Exit ({pos.side.value}: short-term EMA bent + 15m MACD flipped)",
        )
        await self.bus.publish(
            EarlyExitEvent(
                symbol=sym,
                reason="DUAL_BREAK_EARLY_EXIT",
                price=float(candle.close),
                timestamp_ist=bar_ts,
            )
        )

    def _increment_funnel_counter(self, key: str) -> None:
        if self.strategy_runner is not None and hasattr(self.strategy_runner, "funnel_metrics"):
            metrics = self.strategy_runner.funnel_metrics
            if isinstance(metrics, dict):
                metrics[key] = int(metrics.get(key, 0)) + 1

    async def _emit_funnel_log(self, candle: Candle, stage: str, passed: bool, reason: str) -> None:
        bar_ist = (
            candle.timestamp_ist.astimezone(IST_TZ)
            if candle.timestamp_ist.tzinfo
            else candle.timestamp_ist.replace(tzinfo=IST_TZ)
        )
        entry: Dict[str, Any] = {
            "id": str(uuid.uuid4()),
            "date_ist": bar_ist.date().isoformat(),
            "timestamp_ist": bar_ist.strftime("%H:%M:%S"),
            "full_timestamp_ist": bar_ist.isoformat(),
            "symbol": candle.tradingsymbol,
            "parent_index": NIFTY_INDEX_SYMBOL,
            "regime": SCALP_STRATEGY_NAME,
            "stage": stage,
            "passed": bool(passed),
            "close": round(float(candle.close), 2),
            "vwap": round(float(candle.vwap), 2) if candle.vwap is not None else None,
            "ema200": round(float(candle.ema_200), 2) if candle.ema_200 is not None else None,
            "rvol": round(float(candle.rvol), 2) if candle.rvol is not None else 0.0,
            "reason": reason,
        }
        if self.strategy_runner is not None and hasattr(self.strategy_runner, "funnel_logs"):
            self.strategy_runner.funnel_logs.append(entry)
        try:
            await self.bus.publish(FunnelLogEvent(log=entry))
        except Exception:
            pass

    def _update_m1_ema20(self, sym: str, candle: Candle) -> float:
        """Maintains per-symbol streaming M1 EMA(20) and previous bar EMA(20) for slope checks."""
        if sym not in self._m1_ema20 and self.candle_aggregator is not None and hasattr(self.candle_aggregator, "get_state"):
            agg_state = self.candle_aggregator.get_state(sym, Timeframe.M1)
            agg_ema = getattr(agg_state, "ema_20", None) if agg_state is not None else None
            if agg_ema is not None and agg_ema > 0:
                val = float(agg_ema)
                self._m1_ema20_prev[sym] = val
                self._m1_ema20[sym] = val
                return val

        prev = self._m1_ema20.get(sym)
        if prev is not None:
            self._m1_ema20_prev[sym] = prev
            ema_val = (candle.close * EMA20_ALPHA) + (prev * (1.0 - EMA20_ALPHA))
        else:
            self._m1_ema20_prev[sym] = candle.close
            ema_val = candle.close
        self._m1_ema20[sym] = round(ema_val, 4)
        return self._m1_ema20[sym]

    def _get_latest_price(self, sym: str, fallback_close: float) -> float:
        tick = self._latest_ticks.get(sym)
        if tick is not None and tick.ltp > 0:
            return float(tick.ltp)
        return float(fallback_close)

    def _in_cooldown(self, sym: str, now_ts: datetime) -> bool:
        prev = self._last_signal_at.get(sym)
        if prev is None:
            return False
        prev_ist = prev.astimezone(IST_TZ) if prev.tzinfo else prev
        return (now_ts - prev_ist).total_seconds() < COOLDOWN_SECONDS
