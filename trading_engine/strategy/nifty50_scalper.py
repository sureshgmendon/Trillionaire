"""
Trillionaire Trading Engine - Pure Multi-Timeframe MACD Scalp Engine (NIFTY50_SCALP)
Runs independently of the main M5 LiveStrategyRunner when settings.enable_nifty50_scalp is enabled:
- Evaluates all active universe stocks meeting min_trade_price (>= Rs.1,000) through max_trade_price (<= Rs.7,000) and min_daily_adr_rupees (>= Rs.10),
  without RVOL/volume, NIFTY 50 index alignment, EMA(200), or before-10:00 flat-EMA/CPR blockers.
- Active entry window: 09:18 IST (after first 3 unanimous M1 bars, else 09:20 IST) through 14:15 IST.
- Entry trigger: Higher-timeframe 1H/2H/4H + 30m MACD bias + 2 consecutive matching candles
  confirmed by a completed M5 bar close MACD crossover (never mid-candle flickers).
- Flat Midday CPR Filter (>= 10:00 IST): skips only when price is stuck inside daily CPR (BC <= close <= TC)
  with a flat EMA(20) slope.
- Protected at all times by ADR-scaled rupee SL/TP, profit-only trailing, and 15-min post-loss cooldown;
  never exits early on 15m MACD pullbacks (no DUAL_BREAK_EARLY_EXIT).
"""

from collections import deque
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from typing import Any, Deque, Dict, List, Optional, Sequence, Tuple
import uuid
from loguru import logger

from config.settings import settings
from sentinel.orchestrator import SentinelOrchestrator
from shared.constants import IST_TZ, TOP_20_NIFTY50_SYMBOLS
from shared.enums import SentinelStatus, Side, Timeframe
from shared.schemas import Candle, Signal, Tick
from trading_engine.core.event_bus import (
    CandleCloseEvent,
    EventBus,
    FunnelLogEvent,
    SignalEvent,
    TickEvent,
    bus,
)
from trading_engine.strategy.confidence import compute_trade_confidence
from trading_engine.strategy.live_runner import compute_adr_scaled_sl_tp

SCALP_STRATEGY_NAME = "NIFTY50_SCALP"
NIFTY_INDEX_SYMBOL = "NIFTY 50"
COOLDOWN_SECONDS = 30 * 60
EMA20_ALPHA = 2.0 / 21.0
FLAT_EMA_SLOPE_PCT = 0.0002

RESAMPLED_INTERVALS_MIN: Tuple[int, ...] = (15, 30, 60, 120, 240)

SCALP_WINDOWS: Tuple[Tuple[time, time], ...] = (
    (time(9, 18), time(14, 15)),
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
    """Returns True when IST wall-clock time is inside 09:18-14:15 IST."""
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
    """Pure MTF MACD + 2-candle + completed M5 crossover scalper without premature 15m exits."""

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
        self._daily_high_low: Dict[Tuple[str, date], Tuple[float, float]] = {}
        self._cpr_levels: Dict[str, Tuple[float, float]] = {}
        self._m1_history: Dict[str, Deque[Candle]] = {}
        self._m5_history: Dict[str, Deque[Candle]] = {}
        self._m1_ema20: Dict[str, float] = {}
        self._m1_ema20_prev: Dict[str, float] = {}
        self._m1_ema20_history: Dict[str, Deque[float]] = {}
        self._opening_bars: Dict[Tuple[str, date], List[int]] = {}
        self._resampled_closes: Dict[Tuple[str, int], Deque[float]] = {}
        self._completed_m5_closes: Dict[str, Deque[float]] = {}
        self._current_m5_bucket: Dict[str, Tuple[datetime, float]] = {}
        self._last_completed_m5_ts: Dict[str, datetime] = {}
        self._active_bucket_ts: Dict[Tuple[str, int], datetime] = {}
        self._m5_crossover_side: Dict[str, Tuple[Side, datetime]] = {}
        self._evaluated_candle_keys: set[Tuple[str, Timeframe, datetime]] = set()
        self._logged_stock_keys: set[Tuple[str, datetime]] = set()
        self._last_signal_at: Dict[str, datetime] = {}
        self._last_loss_at: Dict[str, datetime] = {}
        self._last_closed_at: Dict[str, datetime] = {}
        self._session_sides: Dict[Tuple[str, date], Side] = {}
        self.emitted_signals: List[Signal] = []

        self.bus.subscribe(CandleCloseEvent, self.on_candle_close)
        self.bus.subscribe(TickEvent, self.on_tick)

    def hydrate_from_aggregator(
        self,
        candle_aggregator: Any,
        symbols: Optional[Sequence[str]] = None,
        trade_date: Optional[date] = None,
    ) -> int:
        """Hydrates M1/M5 histories, EMA(20), opening bars, and 15m/30m/1H/2H/4H + M5 MACD series on boot."""
        if candle_aggregator is None:
            return 0
        target_syms = list(symbols) if symbols is not None else sorted(
            {sym for (sym, _) in getattr(candle_aggregator, "_resampled_closes", {}).keys()}
        )
        hydrated_count = 0
        target_date = trade_date or datetime.now(IST_TZ).date()

        for sym in target_syms:
            if sym == NIFTY_INDEX_SYMBOL or sym.startswith("NIFTY "):
                continue
            loaded_any = False

            for interval_min in (5, 15, 30, 60, 120, 240):
                closes = candle_aggregator.get_timeframe_closes(sym, interval_min)
                if closes:
                    self.seed_timeframe_closes(sym, interval_min, closes)
                    loaded_any = True

            m1_hist = getattr(candle_aggregator, "candle_history", {}).get((sym, Timeframe.M1), [])
            if m1_hist:
                buf1 = self._m1_history.setdefault(sym, deque(maxlen=60))
                buf1.clear()
                for c in m1_hist[-60:]:
                    buf1.append(c)
                    self._update_m1_ema20(sym, c)
                    c_ist = c.timestamp_ist.astimezone(IST_TZ) if c.timestamp_ist.tzinfo else c.timestamp_ist.replace(tzinfo=IST_TZ)
                    if c_ist.date() == target_date:
                        self._update_daily_high_low(sym, target_date, float(c.high), float(c.low))
                self._latest_candles[(sym, Timeframe.M1)] = m1_hist[-1]
                last_m1_ts = m1_hist[-1].timestamp_ist
                last_m1_ist = last_m1_ts.astimezone(IST_TZ) if last_m1_ts.tzinfo else last_m1_ts.replace(tzinfo=IST_TZ)
                for interval_min in RESAMPLED_INTERVALS_MIN:
                    self._active_bucket_ts[(sym, interval_min)] = _bucket_start_ist(
                        last_m1_ist - timedelta(minutes=1), interval_min
                    )
                loaded_any = True

            m5_hist = getattr(candle_aggregator, "candle_history", {}).get((sym, Timeframe.M5), [])
            if m5_hist:
                buf5 = self._m5_history.setdefault(sym, deque(maxlen=60))
                buf5.clear()
                for c in m5_hist[-60:]:
                    buf5.append(c)
                last_m5 = m5_hist[-1]
                self._latest_candles[(sym, Timeframe.M5)] = last_m5
                last_m5_ist = (
                    last_m5.timestamp_ist.astimezone(IST_TZ)
                    if last_m5.timestamp_ist.tzinfo
                    else last_m5.timestamp_ist.replace(tzinfo=IST_TZ)
                )
                b5_start = _bucket_start_ist(last_m5_ist - timedelta(minutes=5), 5)
                self._last_completed_m5_ts[sym] = b5_start
                self._current_m5_bucket[sym] = (b5_start, float(last_m5.close))
                if len(self._completed_m5_closes.get(sym, [])) >= 2:
                    self._record_m5_crossover(sym, last_m5_ist)
                loaded_any = True

            agg_state = candle_aggregator.get_state(sym, Timeframe.M1) if hasattr(candle_aggregator, "get_state") else None
            if agg_state is not None and getattr(agg_state, "ema_20", None):
                self._m1_ema20.setdefault(sym, float(agg_state.ema_20))
                self._m1_ema20_prev.setdefault(sym, float(agg_state.ema_20))

            open_dirs = getattr(candle_aggregator, "_opening_bar_dirs", {}).get((sym, target_date))
            if open_dirs:
                self._opening_bars[(sym, target_date)] = list(open_dirs)

            agg_adr = candle_aggregator.get_daily_adr_rupees(sym) if hasattr(candle_aggregator, "get_daily_adr_rupees") else None
            if agg_adr and agg_adr > 0:
                self.seed_daily_adr(sym, float(agg_adr))

            agg_hl = candle_aggregator.get_today_high_low(sym, target_date) if hasattr(candle_aggregator, "get_today_high_low") else None
            if agg_hl is not None:
                self._update_daily_high_low(sym, target_date, float(agg_hl[0]), float(agg_hl[1]))

            agg_cpr = candle_aggregator.get_daily_cpr(sym) if hasattr(candle_aggregator, "get_daily_cpr") else None
            if isinstance(agg_cpr, dict) and agg_cpr.get("bc") is not None and agg_cpr.get("tc") is not None:
                self.seed_cpr(sym, float(agg_cpr["bc"]), float(agg_cpr["tc"]))

            if loaded_any:
                hydrated_count += 1
        return hydrated_count

    def seed_timeframe_closes(self, sym: str, interval_min: int, closes: Sequence[float]) -> None:
        """Seeds closing price history for a given symbol and timeframe interval (e.g. 5, 15, 30, 60, 120, 240)."""
        target = (
            self._completed_m5_closes.setdefault(sym, deque(maxlen=300))
            if interval_min == 5
            else self._resampled_closes.setdefault((sym, interval_min), deque(maxlen=300))
        )
        target.clear()
        for c in closes:
            target.append(float(c))

    def seed_daily_adr(self, symbol: str, adr_rupees: float) -> None:
        """Seeds 14-day Average Daily Range (INR) for minimum daily swing verification."""
        if adr_rupees > 0:
            self._daily_adr_rupees[symbol] = round(float(adr_rupees), 2)

    def seed_cpr(self, symbol: str, cpr_bottom: float, cpr_top: float) -> None:
        """Seeds daily CPR zone boundaries (BC, TC) for midday chop filtering."""
        self._cpr_levels[symbol] = (
            round(min(float(cpr_bottom), float(cpr_top)), 2),
            round(max(float(cpr_bottom), float(cpr_top)), 2),
        )

    def record_closed_trade(
        self,
        trade_or_symbol: Any,
        realized_pnl: Optional[float] = None,
        exit_time: Optional[datetime] = None,
    ) -> None:
        """Enforces a 30-minute per-symbol cooldown after any closed trade and tracks session side."""
        side_val: Optional[Side] = None
        if isinstance(trade_or_symbol, str):
            sym = trade_or_symbol
            pnl_val = float(realized_pnl or 0.0)
            ex_ts = exit_time or datetime.now(IST_TZ)
        else:
            sym = getattr(trade_or_symbol, "symbol", "") or getattr(trade_or_symbol, "tradingsymbol", "")
            pnl_val = float(getattr(trade_or_symbol, "realized_pnl", 0.0) or 0.0)
            ex_ts = getattr(trade_or_symbol, "exit_time", None) or datetime.now(IST_TZ)
            raw_side = getattr(trade_or_symbol, "side", None)
            if isinstance(raw_side, Side):
                side_val = raw_side

        if not sym:
            return
        ex_ist = ex_ts.astimezone(IST_TZ) if ex_ts.tzinfo else ex_ts.replace(tzinfo=IST_TZ)
        self._last_closed_at[sym] = ex_ist
        if pnl_val < 0.0:
            self._last_loss_at[sym] = ex_ist
        if side_val is not None:
            self._session_sides.setdefault((sym, ex_ist.date()), side_val)

    def _resolve_cpr_bounds(self, symbol: str) -> Optional[Tuple[float, float]]:
        if symbol in self._cpr_levels:
            return self._cpr_levels[symbol]
        if self.candle_aggregator is not None and hasattr(self.candle_aggregator, "get_daily_cpr"):
            cpr = self.candle_aggregator.get_daily_cpr(symbol)
            if isinstance(cpr, dict) and cpr.get("bc") is not None and cpr.get("tc") is not None:
                return (round(min(float(cpr["bc"]), float(cpr["tc"])), 2), round(max(float(cpr["bc"]), float(cpr["tc"])), 2))
        if self.strategy_runner is not None:
            runner_cpr = getattr(self.strategy_runner, "_cpr_levels", {}).get(symbol)
            if runner_cpr is not None:
                return (round(min(float(runner_cpr[0]), float(runner_cpr[1])), 2), round(max(float(runner_cpr[0]), float(runner_cpr[1])), 2))
        return None

    def _is_flat_midday_cpr_chop(self, symbol: str, close_px: float, bar_ts: datetime) -> bool:
        """Before 10:00 IST allows freely; >= 10:00 IST skips only if inside daily CPR with flat EMA(20)."""
        if bar_ts.time() < time(10, 0):
            return False
        bounds = self._resolve_cpr_bounds(symbol)
        if bounds is None:
            return False
        bc, tc = bounds
        if not (bc <= close_px <= tc):
            return False
        ema_curr = self._m1_ema20.get(symbol)
        ema_prev = self._m1_ema20_prev.get(symbol)
        if ema_curr is None or ema_prev is None or ema_curr <= 0:
            return False
        slope_pct = abs(ema_curr - ema_prev) / ema_curr
        return slope_pct <= FLAT_EMA_SLOPE_PCT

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

    def _update_daily_high_low(self, sym: str, trade_date: date, high: float, low: float) -> None:
        if high <= 0 or low <= 0:
            return
        key = (sym, trade_date)
        prev = self._daily_high_low.get(key)
        if prev is None:
            self._daily_high_low[key] = (float(high), float(low))
        else:
            self._daily_high_low[key] = (max(prev[0], float(high)), min(prev[1], float(low)))

    def _compute_swing_metrics(self, sym: str, candle: Candle, price: Optional[float] = None) -> Dict[str, float]:
        bar_dt = (
            candle.timestamp_ist.astimezone(IST_TZ)
            if candle.timestamp_ist.tzinfo
            else candle.timestamp_ist.replace(tzinfo=IST_TZ)
        )
        hl = self._daily_high_low.get((sym, bar_dt.date()))
        if hl is not None:
            today_range = max(0.0, float(hl[0]) - float(hl[1]))
        else:
            today_range = max(0.0, float(candle.high) - float(candle.low))
        ref_price = float(price) if price is not None and price > 0 else float(candle.close)
        adr_points = self._resolve_daily_adr_rupees(sym, ref_price, candle)
        swing_used_pct = round((today_range / adr_points) * 100.0, 2) if adr_points > 0 else 0.0
        return {
            "adr_points": round(adr_points, 2),
            "today_range": round(today_range, 2),
            "swing_used_pct": swing_used_pct,
        }

    async def on_tick(self, event: TickEvent) -> None:
        """Caches latest LTP per symbol and updates intraday High/Low range."""
        tick = event.tick
        self._latest_ticks[tick.tradingsymbol] = tick
        if tick.ltp > 0:
            t_ist = tick.timestamp_ist.astimezone(IST_TZ) if tick.timestamp_ist.tzinfo else tick.timestamp_ist.replace(tzinfo=IST_TZ)
            self._update_daily_high_low(tick.tradingsymbol, t_ist.date(), float(tick.ltp), float(tick.ltp))

    async def on_candle_close(self, event: CandleCloseEvent) -> None:
        """Caches multi-timeframe bars and evaluates pure MTF MACD entries without 15m early exits."""
        candle = event.candle
        sym = candle.tradingsymbol
        bar_ts = candle.timestamp_ist.astimezone(IST_TZ) if candle.timestamp_ist.tzinfo else candle.timestamp_ist.replace(tzinfo=IST_TZ)
        self._latest_candles[(sym, candle.timeframe)] = candle

        # Never generate scalp trades on benchmark or sector indices directly
        is_index_symbol = sym == NIFTY_INDEX_SYMBOL or sym.startswith("NIFTY ")
        if not is_index_symbol:
            self._update_daily_high_low(sym, bar_ts.date(), float(candle.high), float(candle.low))

        # Deduplicate duplicate events at exact (symbol, timeframe, timestamp)
        eval_key = (sym, candle.timeframe, bar_ts)
        if eval_key in self._evaluated_candle_keys:
            return
        if len(self._evaluated_candle_keys) > 30000:
            self._evaluated_candle_keys.clear()
        self._evaluated_candle_keys.add(eval_key)

        if candle.timeframe == Timeframe.M15:
            self._append_direct_tf_close(sym, 15, candle.close, bar_ts)
            return

        if candle.timeframe == Timeframe.M5:
            if not is_index_symbol:
                self._m5_history.setdefault(sym, deque(maxlen=60)).append(candle)
            self._append_direct_tf_close(sym, 5, candle.close, bar_ts)
            if not getattr(settings, "enable_nifty50_scalp", False) or is_index_symbol:
                return
            await self._evaluate_entry_and_emit(sym, candle, bar_ts, count_funnel=False)
            return

        if candle.timeframe != Timeframe.M1 or is_index_symbol:
            return

        self._update_m1_ema20(sym, candle)
        self._m1_history.setdefault(sym, deque(maxlen=60)).append(candle)
        self._update_resampled_from_m1(sym, candle.close, bar_ts)
        self._record_opening_direction(sym, candle, bar_ts)

        if not getattr(settings, "enable_nifty50_scalp", False):
            return

        await self._evaluate_entry_and_emit(sym, candle, bar_ts, count_funnel=True)

    def _is_active_universe_symbol(self, sym: str) -> bool:
        """Enforces strict Top-20 Nifty 50 Trade Book watchlist when enabled and active profile check."""
        if sym == NIFTY_INDEX_SYMBOL or sym.startswith("NIFTY "):
            return False
        if getattr(settings, "enforce_top20_watchlist", False) and sym not in TOP_20_NIFTY50_SYMBOLS:
            return False
        if self.strategy_runner is not None and getattr(self.strategy_runner, "profiles", None):
            prof = self.strategy_runner.profiles.get(sym)
            return prof is not None and bool(prof.is_active)
        return True

    async def _evaluate_entry_and_emit(
        self,
        sym: str,
        candle: Candle,
        bar_ts: datetime,
        count_funnel: bool = True,
    ) -> None:
        if self.is_paused or not self._is_active_universe_symbol(sym):
            return

        if sym in self.open_positions:
            return

        if not is_within_scalp_window(bar_ts):
            return

        if not self._is_opening_settled(sym, bar_ts):
            return

        if count_funnel:
            self._increment_funnel_counter("candles_evaluated")

        min_price = float(getattr(settings, "effective_min_stock_price", getattr(settings, "min_stock_price", getattr(settings, "min_trade_price", 750.0))))
        max_price = float(getattr(settings, "effective_max_stock_price", getattr(settings, "max_stock_price", getattr(settings, "max_trade_price", 100000.0))))
        ltp = self._get_latest_price(sym, candle.close)
        if ltp < min_price or ltp > max_price:
            await self._emit_funnel_log(
                candle,
                "EVAL",
                False,
                f"M1 scalp skipped: Price Rs.{ltp:.2f} outside [Rs.{min_price:.2f}, Rs.{max_price:.2f}]",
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

        _, _, _, est_tp_dist = compute_adr_scaled_sl_tp(ltp, Side.BUY, daily_adr_rs)
        if daily_adr_rs < (1.5 * est_tp_dist):
            await self._emit_funnel_log(
                candle,
                "EVAL",
                False,
                f"M1 scalp skipped: Daily ADR Rs.{daily_adr_rs:.2f} < 1.5x Target Rs.{est_tp_dist:.2f}",
            )
            return

        if self._in_cooldown(sym, bar_ts):
            await self._emit_funnel_log(candle, "EVAL", False, "M1 scalp skipped: 30m symbol cooldown active")
            return

        sentinel_tag = self.sentinel.get_effective_risk_multiplier(sym)
        if sentinel_tag.status == SentinelStatus.DO_NOT_TRADE or sentinel_tag.risk_multiplier <= 0.0:
            await self._emit_funnel_log(candle, "EVAL", False, f"M1 scalp blocked by Sentinel: {sentinel_tag.reason}")
            return

        if self._is_flat_midday_cpr_chop(sym, candle.close, bar_ts):
            chop_msg = f"Flat midday chop inside daily CPR (Close={candle.close:.2f})"
            await self._emit_funnel_log(candle, "EVAL", False, f"M1 scalp skipped: {chop_msg}")
            if (sym, bar_ts) not in self._logged_stock_keys:
                self._remember_stock_log_key(sym, bar_ts)
                await self._emit_funnel_log(candle, "STOCK", False, chop_msg)
            return

        max_swing_ratio = float(getattr(settings, "max_daily_swing_used_pct", 0.70))
        swing_metrics = self._compute_swing_metrics(sym, candle, price=ltp)
        if daily_adr_rs > 0 and max_swing_ratio > 0 and (swing_metrics["today_range"] / daily_adr_rs) >= max_swing_ratio:
            exhaust_msg = (
                f"Exhausted daily swing: {swing_metrics['swing_used_pct']:.0f}% of "
                f"₹{daily_adr_rs:.0f} daily breathing space already used"
            )
            if count_funnel:
                await self._emit_funnel_log(
                    candle,
                    "EVAL",
                    True,
                    f"M1 MTF MACD evaluated (Swing={swing_metrics['swing_used_pct']:.0f}% of ₹{daily_adr_rs:.0f})",
                )
            if (sym, bar_ts) not in self._logged_stock_keys:
                self._remember_stock_log_key(sym, bar_ts)
                await self._emit_funnel_log(candle, "STOCK", False, exhaust_msg)
            return

        side, stock_reason = self._evaluate_scalp_side_with_reason(sym, candle, bar_ts)
        if side is None:
            if count_funnel:
                ema_val = float(self._m1_ema20.get(sym, candle.close))
                await self._emit_funnel_log(
                    candle,
                    "EVAL",
                    True,
                    f"M1 MTF MACD evaluated (EMA20={ema_val:.2f}, Close={candle.close:.2f})",
                )
            if (sym, bar_ts) not in self._logged_stock_keys:
                self._remember_stock_log_key(sym, bar_ts)
                await self._emit_funnel_log(candle, "STOCK", False, stock_reason)
            return

        prev_session_side = self._session_sides.get((sym, bar_ts.date()))
        if prev_session_side is not None and prev_session_side != side:
            flip_msg = (
                f"Blocked same-session flip-flop: {sym} already traded "
                f"{prev_session_side.value} today (cannot flip to {side.value})"
            )
            if count_funnel:
                ema_val = float(self._m1_ema20.get(sym, candle.close))
                await self._emit_funnel_log(
                    candle,
                    "EVAL",
                    True,
                    f"M1 MTF MACD evaluated (EMA20={ema_val:.2f}, Close={candle.close:.2f})",
                )
            if (sym, bar_ts) not in self._logged_stock_keys:
                self._remember_stock_log_key(sym, bar_ts)
                await self._emit_funnel_log(candle, "STOCK", False, flip_msg)
            return

        if not count_funnel:
            ema_val = float(self._m1_ema20.get(sym, candle.close))
            await self._emit_funnel_log(
                candle,
                "EVAL",
                True,
                f"M5 MTF MACD evaluated (EMA20={ema_val:.2f}, Close={candle.close:.2f})",
            )
        self._remember_stock_log_key(sym, bar_ts)
        await self._emit_funnel_log(candle, "STOCK", True, stock_reason)

        entry = round(candle.close, 2)
        stop_loss, target_price, sl_dist, tp_dist = compute_adr_scaled_sl_tp(
            entry_price=entry,
            side=side,
            adr_rupees=daily_adr_rs,
        )

        parent_idx = NIFTY_INDEX_SYMBOL
        idx_candle: Optional[Candle] = None
        if self.strategy_runner is not None:
            prof = getattr(self.strategy_runner, "profiles", {}).get(sym)
            if prof is not None and getattr(prof, "parent_index", None):
                parent_idx = prof.parent_index
            idx_candle = getattr(self.strategy_runner, "_latest_candles", {}).get((parent_idx, Timeframe.M5))
        if idx_candle is None:
            idx_candle = self._latest_candles.get((parent_idx, Timeframe.M5))

        sector_aligned: Optional[bool] = None
        if idx_candle is not None:
            idx_ref = float(idx_candle.vwap) if getattr(idx_candle, "vwap", None) else float(idx_candle.open)
            if idx_ref > 0:
                sector_aligned = (idx_candle.close >= idx_ref) if side == Side.BUY else (idx_candle.close <= idx_ref)

        cpr_bounds = self._resolve_cpr_bounds(sym)
        conf_res = compute_trade_confidence(
            side=side,
            ltp=entry,
            ema20_history=self._m1_ema20_history.get(sym),
            ema20_curr=self._m1_ema20.get(sym),
            ema20_prev=self._m1_ema20_prev.get(sym),
            cpr_bc=cpr_bounds[0] if cpr_bounds is not None else None,
            cpr_tc=cpr_bounds[1] if cpr_bounds is not None else None,
            ema200=getattr(candle, "ema_200", None),
            rvol=getattr(candle, "rvol", None),
            sector_aligned=sector_aligned,
            is_entry=True,
        )
        min_entry_raw = float(getattr(settings, "min_entry_confidence", 0.50))
        min_entry_conf = max(0.50, min_entry_raw / 100.0 if min_entry_raw > 1.0 else min_entry_raw)
        if conf_res.confidence < min_entry_conf:
            await self._emit_funnel_log(
                candle,
                "SIGNAL",
                False,
                f"Blocked by min_entry_confidence ({conf_res.score_pct}% < {min_entry_conf * 100:.0f}%)",
            )
            return
        metadata: Dict[str, Any] = {
            "strategy": SCALP_STRATEGY_NAME,
            "adr_rupees": daily_adr_rs,
            "adr_sl_dist": sl_dist,
            "adr_tp_dist": tp_dist,
            "confidence_pct": conf_res.score_pct,
            "confidence_tier": conf_res.tier,
            "confidence_breakdown": conf_res.breakdown,
        }
        if cpr_bounds is not None:
            metadata["cpr_bc"] = cpr_bounds[0]
            metadata["cpr_tc"] = cpr_bounds[1]

        sig = Signal(
            signal_id=str(uuid.uuid4()),
            tradingsymbol=sym,
            parent_index=parent_idx,
            side=side,
            entry_price=entry,
            stop_loss=stop_loss,
            target_price=target_price,
            confidence=conf_res.confidence,
            strategy_name=SCALP_STRATEGY_NAME,
            generated_at_ist=bar_ts,
            metadata=metadata,
        )
        self._last_signal_at[sym] = bar_ts
        self._session_sides.setdefault((sym, bar_ts.date()), side)
        self.emitted_signals.append(sig)
        self._increment_funnel_counter("passed_stock_rule")
        self._increment_funnel_counter("passed_sector_filter")
        self._increment_funnel_counter("signals_emitted")
        await self._emit_funnel_log(
            candle,
            "SIGNAL",
            True,
            f"MTF MACD + M5 close signal: {side.value} @ Rs.{entry:.2f} (SL: {stop_loss:.2f}, TP: {target_price:.2f})",
        )
        logger.info(
            f"[{SCALP_STRATEGY_NAME}] {side.value} {sym} @ {entry:.2f} | "
            f"ADR-SL={stop_loss:.2f} ADR-TP={target_price:.2f} (ADR=Rs.{daily_adr_rs:.2f})"
        )
        await self.bus.publish(SignalEvent(signal=sig))

    def _append_direct_tf_close(self, sym: str, interval_min: int, close_px: float, bar_ts: datetime) -> None:
        b_ts = _bucket_start_ist(bar_ts, interval_min)
        if interval_min == 5:
            buf = self._completed_m5_closes.setdefault(sym, deque(maxlen=300))
            last_ts = self._last_completed_m5_ts.get(sym)
            if last_ts == b_ts and buf:
                buf[-1] = float(close_px)
            else:
                self._last_completed_m5_ts[sym] = b_ts
                buf.append(float(close_px))
            self._current_m5_bucket[sym] = (b_ts, float(close_px))
            if len(buf) >= 2:
                self._record_m5_crossover(sym, bar_ts)
            return

        key = (sym, interval_min)
        buf = self._resampled_closes.setdefault(key, deque(maxlen=300))
        if self._active_bucket_ts.get(key) == b_ts and buf:
            buf[-1] = float(close_px)
        else:
            self._active_bucket_ts[key] = b_ts
            buf.append(float(close_px))

    def _update_resampled_from_m1(self, sym: str, close_px: float, bar_ts: datetime) -> None:
        """
        Aggregates incoming M1 closes into higher timeframes.
        Strictly finalizes M5 closes ONLY upon completed 5-minute bar boundary (never mid-candle).
        """
        b5_ts = _bucket_start_ist(bar_ts, 5)
        prev_bucket = self._current_m5_bucket.get(sym)
        if prev_bucket is not None and prev_bucket[0] < b5_ts:
            prev_ts, prev_close = prev_bucket
            if self._last_completed_m5_ts.get(sym) != prev_ts:
                buf5 = self._completed_m5_closes.setdefault(sym, deque(maxlen=300))
                buf5.append(float(prev_close))
                self._last_completed_m5_ts[sym] = prev_ts
                if len(buf5) >= 2:
                    self._record_m5_crossover(sym, prev_ts + timedelta(minutes=4))

        self._current_m5_bucket[sym] = (b5_ts, float(close_px))

        # Finalize current M5 bar cleanly on its 5th minute (e.g., 09:19 closes 09:15-09:19, 09:24 closes 09:20-09:24)
        if (bar_ts.minute % 5) == 4:
            buf5 = self._completed_m5_closes.setdefault(sym, deque(maxlen=300))
            if self._last_completed_m5_ts.get(sym) == b5_ts and buf5:
                buf5[-1] = float(close_px)
            else:
                self._last_completed_m5_ts[sym] = b5_ts
                buf5.append(float(close_px))
            if len(buf5) >= 2:
                self._record_m5_crossover(sym, bar_ts)

        for interval_min in RESAMPLED_INTERVALS_MIN:
            b_ts = _bucket_start_ist(bar_ts, interval_min)
            key = (sym, interval_min)
            buf = self._resampled_closes.setdefault(key, deque(maxlen=300))
            if self._active_bucket_ts.get(key) == b_ts and buf:
                buf[-1] = float(close_px)
            else:
                self._active_bucket_ts[key] = b_ts
                buf.append(float(close_px))

    def _record_m5_crossover(self, sym: str, completed_bar_ts: datetime) -> None:
        m5_closes = self._completed_m5_closes.get(sym)
        if not m5_closes or len(m5_closes) < 2:
            return
        snap = compute_macd(list(m5_closes))
        if snap.crossed_bullish:
            self._m5_crossover_side[sym] = (Side.BUY, completed_bar_ts)
        elif snap.crossed_bearish:
            self._m5_crossover_side[sym] = (Side.SELL, completed_bar_ts)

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

    def _remember_stock_log_key(self, sym: str, bar_ts: datetime) -> None:
        if len(self._logged_stock_keys) > 10000:
            self._logged_stock_keys.clear()
        self._logged_stock_keys.add((sym, bar_ts))

    def _evaluate_scalp_side(self, sym: str, candle: Candle, bar_ts: datetime) -> Optional[Side]:
        """Confirms 1H/2H/4H + 30m MACD bias, 2 consecutive matching candles, and completed M5 MACD crossover."""
        side, _ = self._evaluate_scalp_side_with_reason(sym, candle, bar_ts)
        return side

    def _evaluate_scalp_side_with_reason(
        self,
        sym: str,
        candle: Candle,
        bar_ts: datetime,
    ) -> Tuple[Optional[Side], str]:
        """Evaluates MTF MACD + 2-candle rule + completed M5 crossover and returns (Side | None, Stock reason)."""
        m1_hist = self._m1_history.get(sym)
        m5_hist = self._m5_history.get(sym)

        two_green_m1 = bool(m1_hist and len(m1_hist) >= 2 and m1_hist[-2].close > m1_hist[-2].open and m1_hist[-1].close > m1_hist[-1].open)
        two_red_m1 = bool(m1_hist and len(m1_hist) >= 2 and m1_hist[-2].close < m1_hist[-2].open and m1_hist[-1].close < m1_hist[-1].open)

        two_green_m5 = bool(
            candle.timeframe == Timeframe.M5
            and m5_hist
            and len(m5_hist) >= 2
            and m5_hist[-2].close > m5_hist[-2].open
            and m5_hist[-1].close > m5_hist[-1].open
        )
        two_red_m5 = bool(
            candle.timeframe == Timeframe.M5
            and m5_hist
            and len(m5_hist) >= 2
            and m5_hist[-2].close < m5_hist[-2].open
            and m5_hist[-1].close < m5_hist[-1].open
        )

        two_green = two_green_m1 or two_green_m5
        two_red = two_red_m1 or two_red_m5
        if two_green == two_red:  # Neither matched or ambiguous
            return None, "Waiting for 2 consecutive matching candles"

        candidate_side = Side.BUY if two_green else Side.SELL

        # 1. Higher-Timeframe MACD agreement: strictly require 1H and 30m alignment (without 2H/4H blockers)
        missing_tf: List[str] = []
        mixed_tf: List[str] = []
        for interval_min, tf_label in ((60, "1H"), (30, "30m")):
            closes = self._resampled_closes.get((sym, interval_min))
            if not closes or len(closes) < 2:
                missing_tf.append(tf_label)
                continue
            snap = compute_macd(list(closes))
            if candidate_side == Side.BUY and not snap.is_bullish_aligned:
                mixed_tf.append(tf_label)
            elif candidate_side == Side.SELL and not snap.is_bearish_aligned:
                mixed_tf.append(tf_label)

        if missing_tf:
            return None, f"{'/'.join(missing_tf)} MACD warming up (< 2 bars)"
        if mixed_tf:
            return None, f"{'/'.join(mixed_tf)} MACD mixed"

        # 2. Completed M5 MACD confirmation: accept already-rising/aligned M5 MACD wave OR completed M5 crossover
        m5_completed = self._completed_m5_closes.get(sym)
        if not m5_completed or len(m5_completed) < 2:
            return None, "Waiting for completed M5 bars for MACD wave"
        m5_snap = compute_macd(list(m5_completed))
        cross_rec = self._m5_crossover_side.get(sym)
        if candidate_side == Side.BUY:
            wave_rising = m5_snap.macd > m5_snap.signal and m5_snap.macd > m5_snap.prev_macd
            recent_cross = cross_rec is not None and cross_rec[0] == Side.BUY and (bar_ts - cross_rec[1]).total_seconds() <= 600 and m5_snap.macd > m5_snap.signal
            confirmed = m5_snap.crossed_bullish or wave_rising or recent_cross
        else:
            wave_falling = m5_snap.macd < m5_snap.signal and m5_snap.macd < m5_snap.prev_macd
            recent_cross = cross_rec is not None and cross_rec[0] == Side.SELL and (bar_ts - cross_rec[1]).total_seconds() <= 600 and m5_snap.macd < m5_snap.signal
            confirmed = m5_snap.crossed_bearish or wave_falling or recent_cross

        if not confirmed:
            return None, f"Waiting for completed M5 MACD crossover or rising wave ({candidate_side.value})"

        m5_hist = self._m5_history.get(sym)
        if m5_hist:
            last_m5 = m5_hist[-1]
            if candidate_side == Side.BUY and last_m5.close < last_m5.open:
                return None, "Completed M5 candle body bearish; awaiting bullish M5 confirmation"
            if candidate_side == Side.SELL and last_m5.close > last_m5.open:
                return None, "Completed M5 candle body bullish; awaiting bearish M5 confirmation"

        return candidate_side, f"Passed MTF MACD + 2-candle rule ({candidate_side.value} | 1H/30m + M5 wave aligned)"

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
        parent_idx = NIFTY_INDEX_SYMBOL
        if self.strategy_runner is not None:
            prof = getattr(self.strategy_runner, "profiles", {}).get(candle.tradingsymbol)
            if prof is not None and getattr(prof, "parent_index", None):
                parent_idx = prof.parent_index

        swing_metrics = self._compute_swing_metrics(candle.tradingsymbol, candle)
        entry: Dict[str, Any] = {
            "id": str(uuid.uuid4()),
            "date_ist": bar_ist.date().isoformat(),
            "timestamp_ist": bar_ist.strftime("%H:%M:%S"),
            "full_timestamp_ist": bar_ist.isoformat(),
            "symbol": candle.tradingsymbol,
            "parent_index": parent_idx,
            "regime": SCALP_STRATEGY_NAME,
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
        rounded = round(ema_val, 4)
        self._m1_ema20[sym] = rounded
        self._m1_ema20_history.setdefault(sym, deque(maxlen=20)).append(rounded)
        return rounded

    def _get_latest_price(self, sym: str, fallback_close: float) -> float:
        tick = self._latest_ticks.get(sym)
        if tick is not None and tick.ltp > 0:
            return float(tick.ltp)
        return float(fallback_close)

    def _in_cooldown(self, sym: str, now_ts: datetime) -> bool:
        for ts in (self._last_signal_at.get(sym), self._last_loss_at.get(sym), self._last_closed_at.get(sym)):
            if ts is None:
                continue
            prev_ist = ts.astimezone(IST_TZ) if ts.tzinfo else ts.replace(tzinfo=IST_TZ)
            if (now_ts - prev_ist).total_seconds() < COOLDOWN_SECONDS:
                return True
        return False
