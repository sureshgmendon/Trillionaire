"""
Trillionaire Trading Engine - Parallel NIFTY 50 Quick Scalp (M1 VWAP Pullback)
Runs independently of the main M5 LiveStrategyRunner when settings.enable_nifty50_scalp is enabled.
"""

from datetime import datetime, time
from typing import Any, Dict, List, Optional, Tuple
import uuid
from loguru import logger

from config.settings import settings
from sentinel.orchestrator import SentinelOrchestrator
from shared.constants import IST_TZ, NIFTY50_SYMBOLS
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

SCALP_STRATEGY_NAME = "NIFTY50_SCALP"
NIFTY_INDEX_SYMBOL = "NIFTY 50"
MIN_SCALP_PRICE = 1500.0
MIN_RVOL = 1.3
COOLDOWN_SECONDS = 15 * 60
TP_PCT = 0.0028
SL_PCT = 0.0018
PULLBACK_ATR_MULT = 0.15
EMA20_ALPHA = 2.0 / 21.0

SCALP_WINDOWS: Tuple[Tuple[time, time], ...] = (
    (time(9, 30), time(11, 15)),
    (time(13, 30), time(14, 30)),
)


def is_within_scalp_window(ts: datetime) -> bool:
    """Returns True when IST wall-clock time is inside 09:30-11:15 or 13:30-14:30."""
    ist_ts = ts.astimezone(IST_TZ) if ts.tzinfo else ts
    t = ist_ts.time()
    return any(start <= t <= end for start, end in SCALP_WINDOWS)


class Nifty50Scalper:
    """Isolated M1 VWAP-pullback scalper for liquid NIFTY 50 equities (>= Rs.1500)."""

    def __init__(
        self,
        event_bus: Optional[EventBus] = None,
        sentinel_orchestrator: Optional[SentinelOrchestrator] = None,
        candle_aggregator: Optional[Any] = None,
        strategy_runner: Optional[Any] = None,
    ) -> None:
        self.bus = event_bus or bus
        self.sentinel = sentinel_orchestrator or SentinelOrchestrator()
        self.candle_aggregator = candle_aggregator
        self.strategy_runner = strategy_runner
        self.is_paused: bool = False

        self._latest_candles: Dict[Tuple[str, Timeframe], Candle] = {}
        self._latest_ticks: Dict[str, Tick] = {}
        self._m1_ema20: Dict[str, float] = {}
        self._last_signal_at: Dict[str, datetime] = {}
        self.emitted_signals: List[Signal] = []

        self.bus.subscribe(CandleCloseEvent, self.on_candle_close)
        self.bus.subscribe(TickEvent, self.on_tick)

    async def on_tick(self, event: TickEvent) -> None:
        """Caches latest LTP per symbol."""
        self._latest_ticks[event.tick.tradingsymbol] = event.tick

    async def on_candle_close(self, event: CandleCloseEvent) -> None:
        """Caches context candles and evaluates M1 scalp entries when toggled ON."""
        candle = event.candle
        sym = candle.tradingsymbol
        self._latest_candles[(sym, candle.timeframe)] = candle

        if not getattr(settings, "enable_nifty50_scalp", False):
            return

        if candle.timeframe != Timeframe.M1 or sym == NIFTY_INDEX_SYMBOL:
            return

        ema_20 = self._update_m1_ema20(sym, candle)

        if self.is_paused or sym not in NIFTY50_SYMBOLS:
            return

        ltp = self._get_latest_price(sym, candle.close)
        if ltp < MIN_SCALP_PRICE:
            return

        bar_ts = candle.timestamp_ist.astimezone(IST_TZ) if candle.timestamp_ist.tzinfo else candle.timestamp_ist
        if not is_within_scalp_window(bar_ts):
            return

        self._increment_funnel_counter("candles_evaluated")

        if self._in_cooldown(sym, bar_ts):
            await self._emit_funnel_log(candle, "EVAL", False, "M1 scalp skipped: 15m symbol cooldown active")
            return

        sentinel_tag = self.sentinel.get_effective_risk_multiplier(sym)
        if sentinel_tag.status == SentinelStatus.DO_NOT_TRADE or sentinel_tag.risk_multiplier <= 0.0:
            await self._emit_funnel_log(candle, "EVAL", False, f"M1 scalp blocked by Sentinel: {sentinel_tag.reason}")
            return

        side = self._evaluate_scalp_side(sym, candle, ema_20)
        if side is None:
            await self._emit_funnel_log(
                candle,
                "EVAL",
                True,
                f"M1 scalp evaluated (VWAP={candle.vwap:.2f}, EMA20={ema_20:.2f}, RVOL={candle.rvol:.2f})",
            )
            return

        entry = round(candle.close, 2)
        tp_delta = entry * TP_PCT
        sl_delta = entry * SL_PCT
        if side == Side.BUY:
            target_price = round(entry + tp_delta, 2)
            stop_loss = round(entry - sl_delta, 2)
        else:
            target_price = round(entry - tp_delta, 2)
            stop_loss = round(entry + sl_delta, 2)

        sig = Signal(
            signal_id=str(uuid.uuid4()),
            tradingsymbol=sym,
            parent_index=NIFTY_INDEX_SYMBOL,
            side=side,
            entry_price=entry,
            stop_loss=stop_loss,
            target_price=target_price,
            confidence=0.82,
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
            f"M1 scalp signal: {side.value} @ Rs.{entry:.2f} (SL: {stop_loss:.2f}, TP: {target_price:.2f})",
        )
        logger.info(
            f"[{SCALP_STRATEGY_NAME}] {side.value} {sym} @ {entry:.2f} | "
            f"SL={stop_loss:.2f} TP={target_price:.2f} RVOL={candle.rvol:.2f}"
        )
        await self.bus.publish(SignalEvent(signal=sig))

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
        """Maintains per-symbol streaming M1 EMA(20), bootstrapping from aggregator if present."""
        if sym not in self._m1_ema20 and self.candle_aggregator is not None and hasattr(self.candle_aggregator, "get_state"):
            agg_state = self.candle_aggregator.get_state(sym, Timeframe.M1)
            if agg_state is not None and getattr(agg_state, "ema_20", 0.0) > 0:
                self._m1_ema20[sym] = float(agg_state.ema_20)
                return self._m1_ema20[sym]

        prev = self._m1_ema20.get(sym)
        ema_val = candle.close if prev is None else (candle.close * EMA20_ALPHA) + (prev * (1.0 - EMA20_ALPHA))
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

    def _get_candle(self, sym: str, tf: Timeframe) -> Optional[Candle]:
        candle = self._latest_candles.get((sym, tf))
        if candle is not None:
            return candle
        if self.candle_aggregator is not None and hasattr(self.candle_aggregator, "get_latest_candle"):
            return self.candle_aggregator.get_latest_candle(sym, tf)
        return None

    def _evaluate_scalp_side(self, sym: str, m1: Candle, ema_20: float) -> Optional[Side]:
        """Checks NIFTY 50 VWAP, stock M5 VWAP, M1 pullback to VWAP/EMA(20), candle color, and RVOL >= 1.3."""
        if m1.rvol < MIN_RVOL or m1.atr_14 <= 0:
            return None

        nifty_candle = self._get_candle(NIFTY_INDEX_SYMBOL, Timeframe.M5) or self._get_candle(
            NIFTY_INDEX_SYMBOL, Timeframe.M1
        )
        m5_candle = self._get_candle(sym, Timeframe.M5)
        if nifty_candle is None or m5_candle is None:
            return None

        if nifty_candle.vwap <= 0 or m5_candle.vwap <= 0 or m1.vwap <= 0:
            return None

        tolerance = PULLBACK_ATR_MULT * m1.atr_14

        # BUY: Index > VWAP, Stock M5 > VWAP, M1 green pullback to VWAP or EMA(20)
        if (
            nifty_candle.close > nifty_candle.vwap
            and m5_candle.close > m5_candle.vwap
            and m1.close > m1.open
            and (
                self._pulled_back_to(m1.low, m1.close, m1.vwap, tolerance)
                or self._pulled_back_to(m1.low, m1.close, ema_20, tolerance)
            )
        ):
            return Side.BUY

        # SELL: Index < VWAP, Stock M5 < VWAP, M1 red rally into VWAP or EMA(20)
        if (
            nifty_candle.close < nifty_candle.vwap
            and m5_candle.close < m5_candle.vwap
            and m1.close < m1.open
            and (
                self._pulled_back_to(m1.high, m1.close, m1.vwap, tolerance)
                or self._pulled_back_to(m1.high, m1.close, ema_20, tolerance)
            )
        ):
            return Side.SELL

        return None

    @staticmethod
    def _pulled_back_to(wick_price: float, close_price: float, level: float, tolerance: float) -> bool:
        if level <= 0:
            return False
        return min(abs(wick_price - level), abs(close_price - level)) <= tolerance
