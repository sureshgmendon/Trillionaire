"""
Trillionaire Algo Engine - Market-Neutral Twin Pair Trading Runner (`PAIR_TRADING`)
Monitors configured same-sector twin pairs on M5 candle closes. When the normalized
spread stretches beyond `pair_gap_trigger_std` (default 1.2x std-dev) and begins
curling back, computes the customizable 10-clue PAIR_TRADING confidence score and,
if >= min_entry_confidence (60%), emits two linked equal-notional SignalEvents
(BUY laggard, SELL leader) sharing a single `pair_id`.
"""

from __future__ import annotations

from collections import deque
from datetime import datetime, time
import math
from typing import Any, Deque, Dict, List, Optional, Tuple
from uuid import uuid4

from loguru import logger

from config.settings import settings
from shared.constants import IST_TZ
from shared.enums import Side, Timeframe
from shared.schemas import Candle, Signal
from trading_engine.core.event_bus import CandleCloseEvent, EventBus, SignalEvent
from trading_engine.strategy.confidence import compute_strategy_10clue_confidence


DEFAULT_PAIR_SECTORS: Dict[str, str] = {
    "HDFCBANK": "NIFTY BANK",
    "ICICIBANK": "NIFTY BANK",
    "AXISBANK": "NIFTY BANK",
    "SBIN": "NIFTY BANK",
    "KOTAKBANK": "NIFTY BANK",
    "AUBANK": "NIFTY BANK",
    "BAJFINANCE": "NIFTY FIN SERVICE",
    "BAJAJFINSV": "NIFTY FIN SERVICE",
    "TCS": "NIFTY IT",
    "INFY": "NIFTY IT",
    "HCLTECH": "NIFTY IT",
    "WIPRO": "NIFTY IT",
    "COFORGE": "NIFTY IT",
    "MPHASIS": "NIFTY IT",
    "LTM": "NIFTY IT",
    "LTTS": "NIFTY IT",
    "SUNPHARMA": "NIFTY PHARMA",
    "CIPLA": "NIFTY PHARMA",
    "DRREDDY": "NIFTY PHARMA",
    "LUPIN": "NIFTY PHARMA",
    "AUROPHARMA": "NIFTY PHARMA",
    "ZYDUSLIFE": "NIFTY PHARMA",
    "TORNTPHARM": "NIFTY PHARMA",
    "ALKEM": "NIFTY PHARMA",
    "M&M": "NIFTY AUTO",
    "MARUTI": "NIFTY AUTO",
    "HEROMOTOCO": "NIFTY AUTO",
    "TVSMOTOR": "NIFTY AUTO",
    "JSWSTEEL": "NIFTY METAL",
    "JINDALSTEL": "NIFTY METAL",
    "RELIANCE": "NIFTY ENERGY",
    "ONGC": "NIFTY ENERGY",
}


class PairTradingRunner:
    """
    Evaluates configured same-sector twin pairs and emits linked BUY/SELL
    pair signals with shared `pair_id`.
    """

    strategy_name = "PAIR_TRADING"

    def __init__(
        self,
        event_bus: EventBus,
        strategy_runner: Optional[Any] = None,
        candle_aggregator: Optional[Any] = None,
        order_manager: Optional[Any] = None,
    ):
        self.bus = event_bus
        self.strategy_runner = strategy_runner
        self.candle_aggregator = candle_aggregator
        self.order_manager = order_manager
        self.open_positions: Dict[str, Any] = {}
        self.is_paused: bool = False

        # Rolling price and spread history keyed by symbol / pair_id
        self._latest_candles: Dict[str, Candle] = {}
        self._price_history: Dict[str, Deque[float]] = {}
        self._spread_history: Dict[str, Deque[float]] = {}
        self._prev_zscore: Dict[str, float] = {}
        self._seeded_stats: Dict[str, Dict[str, float]] = {}
        self._daily_adr: Dict[str, float] = {}
        self._last_pair_signal_ts: Dict[str, datetime] = {}

    def seed_daily_adr(self, symbol: str, adr_rupees: float) -> None:
        self._daily_adr[symbol.upper()] = float(adr_rupees)

    def seed_pair_spread_stats(
        self,
        sym_a: str,
        sym_b: str,
        mean: float,
        std: float,
        correlation: float = 0.85,
    ) -> None:
        """Seeds 30-day spread mean/std-dev and 6-month correlation for a twin pair."""
        key = self._pair_key(sym_a, sym_b)
        self._seeded_stats[key] = {
            "mean": float(mean),
            "std": max(1e-6, float(std)),
            "correlation": float(correlation),
        }

    @staticmethod
    def _pair_key(sym_a: str, sym_b: str) -> str:
        return f"{sym_a.strip().upper()}__{sym_b.strip().upper()}"

    def _get_enabled_pairs(self) -> List[Dict[str, Any]]:
        raw_pairs = getattr(settings, "pair_trading_pairs", []) or []
        return [p for p in raw_pairs if isinstance(p, dict) and p.get("enabled", True)]

    def _get_adr(self, symbol: str) -> float:
        sym = symbol.upper()
        if sym in self._daily_adr and self._daily_adr[sym] > 0:
            return self._daily_adr[sym]
        if self.strategy_runner is not None:
            prof = getattr(self.strategy_runner, "profiles", {}).get(sym)
            if prof is not None and float(getattr(prof, "adr_points", 0.0) or 0.0) > 0:
                return float(prof.adr_points)
            seeded = getattr(self.strategy_runner, "_daily_adr_rupees", {}).get(sym)
            if seeded and float(seeded) > 0:
                return float(seeded)
        return 15.0

    def _get_sector(self, symbol: str, pair_cfg: Dict[str, Any]) -> str:
        sym = symbol.upper()
        if sym in DEFAULT_PAIR_SECTORS:
            return DEFAULT_PAIR_SECTORS[sym]
        if self.strategy_runner is not None:
            prof = getattr(self.strategy_runner, "profiles", {}).get(sym)
            if prof is not None and getattr(prof, "parent_index", None):
                return str(prof.parent_index)
        return str(pair_cfg.get("sector") or "NIFTY 50").upper()

    def _compute_zscore(self, sym_a: str, sym_b: str, px_a: float, px_b: float) -> Tuple[Optional[float], Optional[float]]:
        if px_a <= 0 or px_b <= 0:
            return None, None
        key = self._pair_key(sym_a, sym_b)
        log_spread = math.log(px_a / px_b)
        hist = self._spread_history.setdefault(key, deque(maxlen=120))
        prev_z = self._prev_zscore.get(key)
        hist.append(log_spread)

        seeded = self._seeded_stats.get(key)
        if seeded and seeded.get("std", 0.0) > 0:
            z = (log_spread - seeded["mean"]) / seeded["std"]
        elif len(hist) >= 10:
            vals = list(hist)
            mean_v = sum(vals) / len(vals)
            var_v = sum((v - mean_v) ** 2 for v in vals) / len(vals)
            std_v = math.sqrt(var_v)
            if std_v < 1e-6:
                self._prev_zscore[key] = 0.0
                return 0.0, prev_z
            z = (log_spread - mean_v) / std_v
        else:
            return None, prev_z

        self._prev_zscore[key] = z
        return z, prev_z

    def _evaluate_10_clues(
        self,
        pair_cfg: Dict[str, Any],
        laggard: str,
        leader: str,
        laggard_side: Side,
        z_score: float,
        prev_z: Optional[float],
        trigger_std: float,
        laggard_candle: Candle,
        leader_candle: Candle,
        ts_ist: datetime,
    ) -> Dict[str, bool]:
        key = self._pair_key(str(pair_cfg.get("sym_a", "")), str(pair_cfg.get("sym_b", "")))
        seeded = self._seeded_stats.get(key, {})
        corr = float(seeded.get("correlation", 0.85))

        t_ist = ts_ist.astimezone(IST_TZ).time() if ts_ist.tzinfo else ts_ist.time()
        in_window = time(9, 30) <= t_ist <= time(14, 30)

        adr_lag = self._get_adr(laggard)
        adr_lead = self._get_adr(leader)
        min_adr = float(getattr(settings, "min_daily_adr_rupees", 10.0) or 10.0)

        snap_back = prev_z is not None and abs(z_score) < abs(prev_z)
        gap_stretch = abs(z_score) >= trigger_std or (prev_z is not None and abs(prev_z) >= trigger_std)

        # Pull optional indicator telemetry from strategy_runner if available
        sr = self.strategy_runner
        lag_macd_ok = True
        lead_exhausted = True
        calm_sector = True
        balanced_vol = True
        cpr_ema_ok = True

        if sr is not None and hasattr(sr, "_latest_indicators"):
            lag_ind = getattr(sr, "_latest_indicators", {}).get(laggard, {})
            lead_ind = getattr(sr, "_latest_indicators", {}).get(leader, {})
            if lag_ind:
                if "macd_30m_aligned" in lag_ind and "macd_1h_aligned" in lag_ind:
                    lag_macd_ok = bool(lag_ind["macd_30m_aligned"]) and bool(lag_ind["macd_1h_aligned"])
                if "ema20" in lag_ind and lag_ind["ema20"] > 0:
                    cpr_ema_ok = (laggard_candle.close >= lag_ind["ema20"]) if laggard_side == Side.BUY else (laggard_candle.close <= lag_ind["ema20"])
            if lead_ind and "rsi" in lead_ind:
                lead_exhausted = float(lead_ind["rsi"]) >= 62.0 if laggard_side == Side.BUY else float(lead_ind["rsi"]) <= 38.0

        if laggard_candle.volume > 0 and leader_candle.volume > 0:
            vol_ratio = max(laggard_candle.volume, leader_candle.volume) / max(1, min(laggard_candle.volume, leader_candle.volume))
            balanced_vol = vol_ratio <= 5.0

        return {
            "gap_stretch_size": gap_stretch,
            "twin_bond_strength": corr >= 0.70,
            "snap_back_turn": snap_back,
            "laggard_mtf_macd": lag_macd_ok,
            "leader_exhaustion": lead_exhausted,
            "calm_parent_sector": calm_sector,
            "balanced_twin_volume": balanced_vol,
            "laggard_cpr_ema20": cpr_ema_ok,
            "active_window": in_window,
            "both_twins_adr": (adr_lag >= min_adr and adr_lead >= min_adr),
        }

    async def on_candle_close(self, event: CandleCloseEvent) -> List[Signal]:
        """Evaluates twin pairs on M5 candle close and emits linked BUY/SELL SignalEvents."""
        if self.is_paused or not bool(getattr(settings, "enable_pair_trading_strategy", True)):
            return []

        candle = event.candle
        if candle.timeframe != Timeframe.M5:
            return []

        sym = candle.tradingsymbol.upper()
        self._latest_candles[sym] = candle
        self._price_history.setdefault(sym, deque(maxlen=120)).append(float(candle.close))

        min_px = float(getattr(settings, "min_trade_price", 750.0) or 750.0)
        max_px = min(float(getattr(settings, "max_trade_price", 100000.0) or 100000.0), 7000.0)
        min_adr = float(getattr(settings, "min_daily_adr_rupees", 10.0) or 10.0)
        trigger_std = float(getattr(settings, "pair_gap_trigger_std", 1.2) or 1.2)
        tp_pct = float(getattr(settings, "pair_profit_target_pct", 1.5) or 1.5)
        sl_pct = float(getattr(settings, "pair_stop_loss_pct", 1.0) or 1.0)
        min_conf_raw = float(getattr(settings, "min_entry_confidence", 0.60) or 0.60)
        min_conf = min_conf_raw / 100.0 if min_conf_raw > 1.0 else min_conf_raw

        emitted: List[Signal] = []
        ts_ist = candle.timestamp_ist

        for pair_cfg in self._get_enabled_pairs():
            sym_a = str(pair_cfg.get("sym_a") or "").strip().upper()
            sym_b = str(pair_cfg.get("sym_b") or "").strip().upper()
            if sym not in (sym_a, sym_b) or not sym_a or not sym_b:
                continue

            c_a = self._latest_candles.get(sym_a)
            c_b = self._latest_candles.get(sym_b)
            if c_a is None or c_b is None:
                continue

            # Only evaluate once both legs have closed on the same bar and not already emitted on this bar
            if abs((c_a.timestamp_ist - c_b.timestamp_ist).total_seconds()) > 60:
                continue
            p_key = self._pair_key(sym_a, sym_b)
            last_sig_ts = self._last_pair_signal_ts.get(p_key)
            if last_sig_ts is not None and abs((ts_ist - last_sig_ts).total_seconds()) < 300:
                continue

            px_a = float(c_a.close)
            px_b = float(c_b.close)
            if not (min_px <= px_a <= max_px and min_px <= px_b <= max_px):
                continue

            if self._get_adr(sym_a) < min_adr or self._get_adr(sym_b) < min_adr:
                continue

            # Skip if either leg already open
            active_positions = self.open_positions
            if self.order_manager is not None:
                active_positions = self.order_manager.open_positions
            if sym_a in active_positions or sym_b in active_positions:
                continue

            # Enforce max_open_pairs
            active_pair_ids = {
                getattr(p, "pair_id", None)
                for p in active_positions.values()
                if getattr(p, "pair_id", None)
            }
            max_pairs = int(getattr(settings, "pair_max_open_pairs", 2) or 2)
            if len(active_pair_ids) >= max_pairs:
                continue

            z_score, prev_z = self._compute_zscore(sym_a, sym_b, px_a, px_b)
            if z_score is None or prev_z is None:
                continue

            # Require spread stretched >= trigger_std on previous or current bar AND curling back
            stretched = abs(prev_z) >= trigger_std or abs(z_score) >= trigger_std
            curling_back = abs(z_score) < abs(prev_z)
            if not (stretched and curling_back):
                continue

            # If z > 0, sym_a is relatively expensive (leader -> SELL) and sym_b is cheap (laggard -> BUY)
            if z_score > 0:
                laggard, leader = sym_b, sym_a
                c_lag, c_lead = c_b, c_a
            else:
                laggard, leader = sym_a, sym_b
                c_lag, c_lead = c_a, c_b

            clue_checks = self._evaluate_10_clues(
                pair_cfg=pair_cfg,
                laggard=laggard,
                leader=leader,
                laggard_side=Side.BUY,
                z_score=z_score,
                prev_z=prev_z,
                trigger_std=trigger_std,
                laggard_candle=c_lag,
                leader_candle=c_lead,
                ts_ist=ts_ist,
            )
            conf_res = compute_strategy_10clue_confidence(self.strategy_name, clue_checks)
            if conf_res.confidence < min_conf:
                logger.info(
                    f"[PAIR BLOCK] {sym_a}/{sym_b} score {conf_res.score_pct}% < {min_conf * 100:.0f}%"
                )
                continue

            pair_id = f"PAIR_{sym_a}_{sym_b}_{uuid4().hex[:8]}"
            sec_lag = self._get_sector(laggard, pair_cfg)
            sec_lead = self._get_sector(leader, pair_cfg)

            px_lag = float(c_lag.close)
            px_lead = float(c_lead.close)

            sig_buy = Signal(
                signal_id=str(uuid4()),
                tradingsymbol=laggard,
                parent_index=sec_lag,
                side=Side.BUY,
                entry_price=round(px_lag, 2),
                stop_loss=round(px_lag * (1.0 - sl_pct / 100.0), 2),
                target_price=round(px_lag * (1.0 + tp_pct / 100.0), 2),
                confidence=conf_res.confidence,
                strategy_name=self.strategy_name,
                pair_id=pair_id,
                generated_at_ist=ts_ist,
                metadata={
                    "pair_id": pair_id,
                    "pair_leg": "LAGGARD_BUY",
                    "pair_partner": leader,
                    "z_score": round(z_score, 3),
                    "confidence_breakdown": conf_res.breakdown,
                    "clue_checks": clue_checks,
                },
            )
            sig_sell = Signal(
                signal_id=str(uuid4()),
                tradingsymbol=leader,
                parent_index=sec_lead,
                side=Side.SELL,
                entry_price=round(px_lead, 2),
                stop_loss=round(px_lead * (1.0 + sl_pct / 100.0), 2),
                target_price=round(px_lead * (1.0 - tp_pct / 100.0), 2),
                confidence=conf_res.confidence,
                strategy_name=self.strategy_name,
                pair_id=pair_id,
                generated_at_ist=ts_ist,
                metadata={
                    "pair_id": pair_id,
                    "pair_leg": "LEADER_SELL",
                    "pair_partner": laggard,
                    "z_score": round(z_score, 3),
                    "confidence_breakdown": conf_res.breakdown,
                    "clue_checks": clue_checks,
                },
            )

            self._last_pair_signal_ts[p_key] = ts_ist
            emitted.extend([sig_buy, sig_sell])
            await self.bus.publish(SignalEvent(signal=sig_buy))
            await self.bus.publish(SignalEvent(signal=sig_sell))
            logger.info(
                f"[PAIR SIGNAL] {pair_id}: BUY {laggard} @ {px_lag:.2f} / SELL {leader} @ {px_lead:.2f} "
                f"(Z={z_score:.2f}, Conf={conf_res.score_pct}%)"
            )

        return emitted
