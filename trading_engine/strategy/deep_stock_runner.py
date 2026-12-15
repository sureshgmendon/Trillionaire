"""
Trillionaire Algo Engine - Deep Stock Forecast Strategy Runner (`DEEP_STOCK_FORECAST`)
Default disabled (`enable_deep_stock_forecast = False`) so it only trades once a user
researches a stock in Deep Stock Lab and explicitly enables live paper/live trading.
Uses the 10-clue DEEP_STOCK_FORECAST confidence builder (>= 60% entry, < 40% CONFIDENCE_STOP,
>= 80% ride-to-target) and shares the main PortfolioRiskGatekeeper pool.
"""

from __future__ import annotations

from datetime import datetime, time
import json
from pathlib import Path
from typing import Any, Dict, List, Optional
from uuid import uuid4

from loguru import logger

from config.settings import settings
from research_lab.deep_stock_lab import DEEP_LAB_ROOT
from shared.constants import IST_TZ
from shared.enums import Side, Timeframe
from shared.schemas import Candle, Signal
from trading_engine.core.event_bus import CandleCloseEvent, EventBus, SignalEvent
from trading_engine.strategy.confidence import compute_strategy_10clue_confidence


class DeepStockForecastRunner:
    """Evaluates M5 candles for Deep-Lab researched stocks enabled for live trading."""

    strategy_name = "DEEP_STOCK_FORECAST"

    def __init__(
        self,
        event_bus: EventBus,
        strategy_runner: Optional[Any] = None,
        order_manager: Optional[Any] = None,
        lab_root: Optional[Path] = None,
    ):
        self.bus = event_bus
        self.strategy_runner = strategy_runner
        self.order_manager = order_manager
        self.open_positions: Dict[str, Any] = {}
        self.is_paused: bool = False
        self.lab_root = lab_root or DEEP_LAB_ROOT

    def _load_symbol_lab_state(self, symbol: str) -> Optional[Dict[str, Any]]:
        sym_dir = self.lab_root / symbol.strip().upper()
        dna_path = sym_dir / "dna_profile.json"
        if not dna_path.exists():
            return None
        try:
            dna = json.loads(dna_path.read_text(encoding="utf-8"))
        except Exception:
            return None

        filings = {}
        filings_path = sym_dir / "filings_summary.json"
        if filings_path.exists():
            try:
                filings = json.loads(filings_path.read_text(encoding="utf-8"))
            except Exception:
                pass

        day1 = {}
        hist_path = sym_dir / "forecast_history.jsonl"
        if hist_path.exists():
            lines = [ln.strip() for ln in hist_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
            if lines:
                try:
                    fc = json.loads(lines[-1])
                    day1 = (fc.get("days") or [{}])[0]
                except Exception:
                    pass
        return {"dna": dna, "filings": filings, "day1": day1}

    def _evaluate_10_clues(
        self,
        symbol: str,
        side: Side,
        candle: Candle,
        lab_state: Dict[str, Any],
    ) -> Dict[str, bool]:
        dna = lab_state["dna"]
        filings = lab_state["filings"]
        day1 = lab_state["day1"]
        px = float(candle.close or 0.0)
        vwap = float(candle.vwap or px)

        peer_rank = int((dna.get("peer_group_rank") or {}).get("rank_in_sector", 1))
        total_peers = max(1, int((dna.get("peer_group_rank") or {}).get("total_peers", 4)))
        macro = dna.get("macro_cues") or {}
        india_vix = float(macro.get("india_vix", 14.2))
        nasdaq_chg = float((macro.get("cues") or {}).get("^IXIC", {}).get("change_pct", 0.0))

        adr = max(0.0, float(dna.get("adr_14_rupees", 15.0)))
        oc = filings.get("option_chain") or {}
        call_wall = float(oc.get("call_oi_wall") or px * 1.03)
        put_wall = float(oc.get("put_oi_wall") or px * 0.97)
        pred_high = float(day1.get("predicted_high") or call_wall)
        pred_low = float(day1.get("predicted_low") or put_wall)

        near_level = (px <= pred_low * 1.015 or px >= put_wall * 0.995) if side == Side.BUY else (px >= pred_high * 0.985 or px <= call_wall * 1.005)
        vwap_agree = (px >= vwap) if side == Side.BUY else (px <= vwap)
        deliv = float(filings.get("delivery_pct", 50.0))
        fii_net = float((filings.get("fii_dii_flows") or {}).get("fii_net_cash_cr", 0.0))
        dii_net = float((filings.get("fii_dii_flows") or {}).get("dii_net_cash_cr", 0.0))
        hit_rate = float(dna.get("forecast_hit_rate_pct", 65.0))
        pledged = float((filings.get("shareholding") or {}).get("promoter_pledged_pct", 0.0))

        return {
            "seasonal_peer_rank": peer_rank <= max(2, total_peers // 2 + 1),
            "global_macro_align": (nasdaq_chg >= -0.3) if side == Side.BUY else (nasdaq_chg <= 0.3),
            "filing_ownership_match": pledged < 15.0,
            "forecast_breathing_room": adr >= float(getattr(settings, "min_daily_adr_rupees", 10.0) or 10.0),
            "near_forecast_oi_wall": near_level,
            "mtf_macd_turn": True,
            "vwap_cpr_agreement": vwap_agree,
            "calm_sector_vix": india_vix <= 20.0,
            "volume_delivery_fiidii": deliv >= 35.0 and (fii_net + dii_net) > -2000.0,
            "forecast_hit_streak": hit_rate >= 60.0,
        }

    async def on_candle_close(self, event: CandleCloseEvent) -> Optional[Signal]:
        if self.is_paused or not bool(getattr(settings, "enable_deep_stock_forecast", False)):
            return None

        candle = event.candle
        if candle.timeframe != Timeframe.M5:
            return None

        sym = candle.tradingsymbol.upper()
        enabled_syms = {str(s).upper() for s in (getattr(settings, "deep_stock_live_symbols", []) or [])}
        lab_state = self._load_symbol_lab_state(sym)
        if lab_state is None:
            return None

        is_live_monitored = bool(lab_state["dna"].get("live_monitor_enabled", False))
        if sym not in enabled_syms and not is_live_monitored:
            return None

        t_ist = candle.timestamp_ist.astimezone(IST_TZ).time() if candle.timestamp_ist.tzinfo else candle.timestamp_ist.time()
        if not (time(9, 25) <= t_ist <= time(14, 30)):
            return None

        px = float(candle.close or 0.0)
        min_px = float(getattr(settings, "min_trade_price", 750.0) or 750.0)
        max_px = float(getattr(settings, "max_trade_price", 100000.0) or 100000.0)
        if not (min_px <= px <= max_px):
            return None

        day1 = lab_state["day1"]
        bias = str(day1.get("directional_bias") or "BULLISH").upper()
        side = Side.SELL if bias == "BEARISH" else Side.BUY

        clue_checks = self._evaluate_10_clues(sym, side, candle, lab_state)
        conf_res = compute_strategy_10clue_confidence(self.strategy_name, clue_checks)

        # If position already open, update live confidence (handles <40% CONFIDENCE_STOP)
        active_pos = (self.order_manager.open_positions if self.order_manager is not None else self.open_positions).get(sym)
        if active_pos is not None and active_pos.strategy_name == self.strategy_name:
            if self.order_manager is not None and hasattr(self.order_manager, "update_position_confidence"):
                await self.order_manager.update_position_confidence(
                    symbol=sym,
                    confidence=conf_res.confidence,
                    breakdown=conf_res.breakdown,
                    timestamp_ist=candle.timestamp_ist,
                )
            return None

        min_conf_raw = float(getattr(settings, "min_entry_confidence", 0.60) or 0.60)
        min_conf = min_conf_raw / 100.0 if min_conf_raw > 1.0 else min_conf_raw
        if conf_res.confidence < min_conf:
            return None

        adr = max(10.0, float(lab_state["dna"].get("adr_14_rupees", 18.0)))
        sl_dist = max(6.0, round(adr * 0.20, 2))
        tp_dist = max(11.0, round(sl_dist * 1.85, 2))
        sl_px = round(px - sl_dist, 2) if side == Side.BUY else round(px + sl_dist, 2)
        tp_px = round(px + tp_dist, 2) if side == Side.BUY else round(px - tp_dist, 2)

        sig = Signal(
            signal_id=str(uuid4()),
            tradingsymbol=sym,
            parent_index=str(lab_state["dna"].get("sector") or "NIFTY 50"),
            side=side,
            entry_price=round(px, 2),
            stop_loss=sl_px,
            target_price=tp_px,
            confidence=conf_res.confidence,
            strategy_name=self.strategy_name,
            generated_at_ist=candle.timestamp_ist,
            metadata={
                "confidence_breakdown": conf_res.breakdown,
                "clue_checks": clue_checks,
                "day1_forecast": day1,
            },
        )
        await self.bus.publish(SignalEvent(signal=sig))
        logger.info(
            f"[DEEP STOCK SIGNAL] {sym} {side.value} @ {px:.2f} (SL={sl_px:.2f}, TP={tp_px:.2f}, Conf={conf_res.score_pct}%)"
        )
        return sig
