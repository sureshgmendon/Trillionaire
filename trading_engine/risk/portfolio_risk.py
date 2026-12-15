"""
Trillionaire Trading Engine - Institutional Risk Gatekeeper & Position Sizer
Implements capital tier risk controls, dynamic position sizing, and intraday circuit breakers:
1. Dynamic Position Sizing: Risk-based sizing scaled by Sentinel multiplier and leverage caps.
2. Hard Daily MTM Kill-Switch: Immediate portfolio liquidation and lockout at -1.5% drawdown.
3. Profit-Locking Trailing Floor: Arms at +1.2% daily profit; locks and liquidates if MTM retraces to +0.6%.
4. Mandatory 15:10 IST Auto-Square-Off: Closes all open MIS positions ahead of Zerodha broker cut-off.
"""

import asyncio
from datetime import date, datetime, time
from typing import Any, Callable, Coroutine, Dict, List, Optional
from loguru import logger

from config.settings import settings
from research_lab.profiler.indian_charges import calculate_mis_net_pnl
from shared.constants import (
    ENTRY_WINDOW_END,
    ENTRY_WINDOW_START,
    FORCE_SQUARE_OFF_TRIGGER,
    IST_TZ,
)
from shared.enums import Side, TradingMode
from shared.schemas import Position, Signal, Tick
from trading_engine.core.event_bus import EventBus, RiskAlertEvent, TickEvent, bus

FlattenCallback = Callable[[str], Coroutine[Any, Any, Any]] | Callable[[str], Any]


class PortfolioRiskGatekeeper:
    """Institutional portfolio risk gatekeeper enforcing statutory limits and capital protection."""

    def __init__(
        self,
        event_bus: Optional[EventBus] = None,
        tier_name: Optional[str] = None,
        allocated_capital: Optional[float] = None,
        max_daily_loss_pct: Optional[float] = None,
        risk_per_trade_pct: Optional[float] = None,
        profit_lock_trigger_pct: Optional[float] = None,
        profit_lock_floor_pct: Optional[float] = None,
        max_open_positions: Optional[int] = None,
        max_mis_leverage: Optional[float] = None,
        max_scalp_positions: Optional[int] = None,
        max_daily_trades: Optional[int] = None,
        max_single_trade_notional: Optional[float] = None,
        max_positions_per_sector: int = 1,
        profit_lock_arm_pct: Optional[float] = None,
        scalp_risk_pct: float = 0.002,
        flatten_handler: Optional[FlattenCallback] = None,
        enable_profit_lock: Optional[bool] = None,
        trading_mode: TradingMode = TradingMode.LIVE,
        disable_daily_loss_limit_in_paper: Optional[bool] = None,
    ):
        self.bus = event_bus or bus
        self.flatten_handler = flatten_handler
        self._explicit_enable_profit_lock = enable_profit_lock
        self._custom_profit_lock_thresholds = (
            profit_lock_trigger_pct is not None or profit_lock_floor_pct is not None
        )
        self.trading_mode = trading_mode
        self._explicit_disable_loss_in_paper = disable_daily_loss_limit_in_paper

        # Load tier configuration
        tier_config = self._load_tier_config(tier_name)

        self.tier_name = tier_name or settings.active_capital_tier
        self.allocated_capital: float = (
            allocated_capital if allocated_capital is not None else float(tier_config.get("allocated_capital", 500000.0))
        )
        self.max_daily_loss_pct: float = (
            max_daily_loss_pct if max_daily_loss_pct is not None else float(tier_config.get("max_daily_loss_pct", 1.5))
        )
        self.risk_per_trade_pct: float = (
            risk_per_trade_pct if risk_per_trade_pct is not None else float(tier_config.get("risk_per_trade_pct", 0.5))
        )
        self.profit_lock_trigger_pct: float = (
            profit_lock_trigger_pct
            if profit_lock_trigger_pct is not None
            else float(tier_config.get("profit_lock_trigger_pct", 1.2))
        )
        self.profit_lock_floor_pct: float = (
            profit_lock_floor_pct
            if profit_lock_floor_pct is not None
            else float(tier_config.get("profit_lock_floor_pct", 0.6))
        )
        self.max_open_positions: int = (
            max_open_positions
            if max_open_positions is not None
            else int(tier_config.get("max_open_positions", getattr(settings, "max_positions", 3)))
        )
        default_lev = float(getattr(settings, "max_gross_leverage", 4.5)) if self.tier_name == "TIER_0_PAPER" else 3.0
        self.max_mis_leverage: float = (
            max_mis_leverage if max_mis_leverage is not None else float(tier_config.get("max_mis_leverage", default_lev))
        )
        self.max_scalp_positions: int = (
            max_scalp_positions if max_scalp_positions is not None else int(getattr(settings, "max_scalp_positions", 2))
        )
        self.max_daily_trades: int = (
            max_daily_trades if max_daily_trades is not None else int(getattr(settings, "max_daily_trades", 20))
        )
        self.max_single_trade_notional: float = float(
            max_single_trade_notional
            if max_single_trade_notional is not None
            else tier_config.get(
                "max_single_trade_notional",
                getattr(settings, "max_single_trade_notional", 150000.0),
            )
        )
        self.profit_lock_arm_pct: float = float(
            profit_lock_arm_pct
            if profit_lock_arm_pct is not None
            else getattr(settings, "profit_lock_arm_pct", 0.01)
        )
        self.scalp_risk_pct: float = scalp_risk_pct
        self.max_positions_per_sector: int = max(0, int(max_positions_per_sector))
        self._symbol_sector_map: Dict[str, str] = self._load_symbol_sector_map()

        # Active portfolio state
        self.realized_daily_pnl: float = 0.0
        self.open_positions: Dict[str, Position] = {}
        self.kill_switch_active: bool = False
        self.profit_lock_armed: bool = False
        self.profit_lock_floor_hit: bool = False
        self.force_square_off_done: bool = False
        self.current_trade_date: Optional[date] = None
        self.circuit_breaker_reason: Optional[str] = None
        self.completed_trades_count: int = 0
        self.winning_trades_count: int = 0
        self.peak_daily_mtm: float = 0.0
        self.bonus_ladder_mode: str = "INACTIVE"
        self.active_profit_floor_inr: Optional[float] = None
        self.bonus_half_size_active: bool = False

        # Track risk alert history
        self.risk_alerts: List[RiskAlertEvent] = []

        # Wire event listener
        self.bus.subscribe(TickEvent, self.on_tick)

        logger.info(
            f"PortfolioRiskGatekeeper initialized [{self.tier_name}]: Capital=Rs.{self.allocated_capital:,.2f}, "
            f"MaxDailyLoss={self.max_daily_loss_pct}%, RiskPerTrade={self.risk_per_trade_pct}%, "
            f"MaxPositions={self.max_open_positions}, MaxLeverage={self.max_mis_leverage}x"
        )

    def _load_tier_config(self, tier_name: Optional[str] = None) -> Dict[str, Any]:
        """Loads tier parameters from settings/capital_tiers.yaml."""
        try:
            tiers = settings.load_capital_tiers()
            key = tier_name or settings.active_capital_tier
            if key in tiers:
                return tiers[key]
            return settings.get_active_capital_tier_config()
        except Exception as e:
            logger.warning(f"Could not load capital tier config from file ({e}), using default fallback.")
            return {
                "allocated_capital": 500000.0,
                "max_daily_loss_pct": 1.5,
                "risk_per_trade_pct": 0.35,
                "profit_lock_trigger_pct": 1.0,
                "profit_lock_floor_pct": 0.9,
                "max_open_positions": 3,
                "max_mis_leverage": 4.5,
            }

    def set_capital_tier(self, tier_name: str) -> Dict[str, Any]:
        """Dynamically reconfigures risk limits and allocated capital based on selected capital tier."""
        self.tier_name = tier_name
        tier_config = self._load_tier_config(tier_name)
        self.allocated_capital = float(tier_config.get("allocated_capital", 500000.0))
        self.max_daily_loss_pct = float(tier_config.get("max_daily_loss_pct", 1.5))
        self.risk_per_trade_pct = float(tier_config.get("risk_per_trade_pct", 0.35))
        self.profit_lock_trigger_pct = float(tier_config.get("profit_lock_trigger_pct", 1.0))
        self.profit_lock_floor_pct = float(tier_config.get("profit_lock_floor_pct", 0.9))
        self.max_open_positions = int(tier_config.get("max_open_positions", getattr(settings, "max_positions", 3)))
        self.max_mis_leverage = float(tier_config.get("max_mis_leverage", 4.5 if tier_name == "TIER_0_PAPER" else 3.0))
        self.max_single_trade_notional = float(
            tier_config.get("max_single_trade_notional", getattr(settings, "max_single_trade_notional", 250000.0))
        )
        logger.info(
            f"[RISK TIER UPDATED] Switched to {tier_name}: Capital=Rs.{self.allocated_capital:,.2f}, "
            f"Risk/Trade={self.risk_per_trade_pct}%, MaxPositions={self.max_open_positions}"
        )
        return tier_config

    def set_flatten_handler(self, handler: FlattenCallback) -> None:
        """Sets the liquidation callback invoked when circuit breakers trip."""
        self.flatten_handler = handler

    def reset_daily_state(self, trade_date: Optional[date] = None) -> None:
        """Resets PnL and circuit breaker flags at market open (09:15 IST)."""
        self.realized_daily_pnl = 0.0
        self.open_positions.clear()
        self.kill_switch_active = False
        self.profit_lock_armed = False
        self.profit_lock_floor_hit = False
        self.force_square_off_done = False
        self.circuit_breaker_reason = None
        self.completed_trades_count = 0
        self.winning_trades_count = 0
        self.peak_daily_mtm = 0.0
        self.bonus_ladder_mode = "INACTIVE"
        self.active_profit_floor_inr = None
        self.bonus_half_size_active = False
        self.current_trade_date = trade_date or datetime.now(IST_TZ).date()
        logger.info(f"PortfolioRiskGatekeeper reset for trade date: {self.current_trade_date}")

    def _load_symbol_sector_map(self) -> Dict[str, str]:
        """Builds a normalized symbol -> parent_index sector map from config/sector_map.yaml."""
        mapping: Dict[str, str] = {}
        try:
            raw = settings.load_sector_map()
            for item in raw.get("stocks") or []:
                if not isinstance(item, dict):
                    continue
                sym = str(item.get("tradingsymbol") or "").strip().upper()
                sec = str(item.get("parent_index") or "").strip().upper()
                if sym and sec:
                    mapping[sym] = sec
            for sector_name, info in (raw.get("sectors") or {}).items():
                if not isinstance(info, dict):
                    continue
                for sym in info.get("stocks") or []:
                    mapping[str(sym).strip().upper()] = str(sector_name).strip().upper()
        except Exception:
            pass
        return mapping

    def get_sector_for_symbol(self, symbol: str, parent_index: Optional[str] = None) -> str:
        """Resolves canonical sector index name for a symbol."""
        sym_u = str(symbol or "").strip().upper()
        if sym_u in self._symbol_sector_map:
            return self._symbol_sector_map[sym_u]
        if parent_index:
            return str(parent_index).strip().upper()
        return ""

    def register_position(self, position: Position) -> None:
        """Registers a newly opened or filled position."""
        self.open_positions[position.tradingsymbol] = position
        logger.info(
            f"[POSITION REGISTERED] {position.tradingsymbol} {position.side.value} x {position.quantity} "
            f"@ {position.average_entry_price:.2f}"
        )

    @property
    def realized_pnl(self) -> float:
        """Cumulative realized PnL for the current trading day in INR."""
        return self.realized_daily_pnl

    @realized_pnl.setter
    def realized_pnl(self, value: float) -> None:
        self.realized_daily_pnl = round(float(value), 2)

    @property
    def enable_profit_lock(self) -> bool:
        """Whether intraday profit-lock trailing floor liquidation is enabled."""
        if self._explicit_enable_profit_lock is not None:
            return bool(self._explicit_enable_profit_lock)
        return bool(getattr(settings, "enable_profit_lock", True))

    @enable_profit_lock.setter
    def enable_profit_lock(self, value: Optional[bool]) -> None:
        self._explicit_enable_profit_lock = value

    @property
    def win_rate_pct(self) -> float:
        """Completed intraday trade win rate percentage."""
        if self.completed_trades_count <= 0:
            return 0.0
        return (self.winning_trades_count / self.completed_trades_count) * 100.0

    def set_trade_stats(self, winning_trades: int, completed_trades: int) -> None:
        """Sets completed trade win-rate counters (e.g. after rehydration or closed trade sync)."""
        self.completed_trades_count = max(0, int(completed_trades))
        self.winning_trades_count = max(0, min(int(winning_trades), self.completed_trades_count))

    @property
    def disable_daily_loss_limit_in_paper(self) -> bool:
        """Whether -1.5% daily drawdown kill-switch is bypassed in PAPER mode."""
        if self._explicit_disable_loss_in_paper is not None:
            return bool(self._explicit_disable_loss_in_paper)
        return bool(getattr(settings, "disable_daily_loss_limit_in_paper", True))

    @disable_daily_loss_limit_in_paper.setter
    def disable_daily_loss_limit_in_paper(self, value: Optional[bool]) -> None:
        self._explicit_disable_loss_in_paper = value

    def close_position(self, symbol: str, realized_pnl: float) -> Optional[Position]:
        """Removes an active position and updates realized daily PnL."""
        pos = self.open_positions.pop(symbol, None)
        self.realized_daily_pnl = round(self.realized_daily_pnl + realized_pnl, 2)
        self.completed_trades_count += 1
        if realized_pnl > 0:
            self.winning_trades_count += 1
        logger.info(
            f"[POSITION CLOSED] {symbol} realized PnL: Rs.{realized_pnl:,.2f} | "
            f"Cumulative Realized: Rs.{self.realized_daily_pnl:,.2f} "
            f"(WinRate={self.win_rate_pct:.1f}% [{self.winning_trades_count}/{self.completed_trades_count}])"
        )
        return pos

    def get_total_daily_mtm(self) -> float:
        """Calculates total mark-to-market daily PnL (realized + unrealized)."""
        unrealized = sum(pos.unrealized_pnl for pos in self.open_positions.values())
        return round(self.realized_daily_pnl + unrealized, 2)

    def calculate_position_size(
        self,
        signal: Signal,
        sentinel_multiplier: float = 1.0,
        current_time: Optional[datetime] = None,
    ) -> int:
        """
        Dynamically computes share quantity for an entry signal.
        Enforces:
        - Circuit breaker lockouts (kill-switch or profit floor)
        - Session entry window: 09:25:00 <= time <= 14:30:00 IST
        - Max concurrent open positions
        - Risk per trade percentage scaled by Sentinel multiplier
        - Gross portfolio leverage constraint (allocated_capital * max_mis_leverage)
        """
        # 1. Circuit Breaker Checks
        if self.kill_switch_active:
            logger.warning(
                f"[RISK REJECTED] Cannot size {signal.tradingsymbol}: Daily kill switch is ACTIVE ({self.circuit_breaker_reason})"
            )
            return 0

        if self.profit_lock_floor_hit:
            logger.warning(
                f"[RISK REJECTED] Cannot size {signal.tradingsymbol}: Profit lock floor hit ({self.circuit_breaker_reason})"
            )
            return 0

        min_entry_raw = float(getattr(settings, "min_entry_confidence", 0.60))
        min_entry_conf = max(0.50, min_entry_raw / 100.0 if min_entry_raw > 1.0 else min_entry_raw)
        if signal.confidence is not None and float(signal.confidence) < min_entry_conf:
            logger.warning(
                f"[RISK REJECTED] Cannot size {signal.tradingsymbol}: Entry confidence "
                f"{float(signal.confidence) * 100:.0f}% < min_entry_confidence {min_entry_conf * 100:.0f}%"
            )
            return 0

        if sentinel_multiplier <= 0.0:
            logger.warning(
                f"[RISK REJECTED] Cannot size {signal.tradingsymbol}: Sentinel risk multiplier is 0.0 (Lockout)"
            )
            return 0

        # 2. Timing Window Check (configured 09:25/09:30 - 14:30 IST, or isolated scalp windows)
        eval_dt = current_time or signal.generated_at_ist
        if eval_dt.tzinfo is None:
            eval_dt = eval_dt.replace(tzinfo=IST_TZ)
        t = eval_dt.time()
        is_scalp = signal.strategy_name == "NIFTY50_SCALP"

        if is_scalp:
            if not (time(9, 18) <= t <= time(14, 15)):
                logger.warning(
                    f"[SCALP RISK REJECTED] Cannot size {signal.tradingsymbol}: Time {t.strftime('%H:%M:%S')} "
                    "outside NIFTY50_SCALP window (09:18-14:15 IST)"
                )
                return 0
        else:
            entry_start = getattr(settings, "effective_entry_start_time", ENTRY_WINDOW_START)
            if not (entry_start <= t <= ENTRY_WINDOW_END):
                logger.warning(
                    f"[RISK REJECTED] Cannot size {signal.tradingsymbol}: Current time {t.strftime('%H:%M:%S')} is outside entry window ({entry_start.strftime('%H:%M')} - 14:30 IST)"
                )
                return 0

        # 3. Maximum Open Positions Constraint (Isolated scalp bucket vs main bucket; 1 pair = 1 slot)
        scalp_positions = {
            s: p for s, p in self.open_positions.items() if p.strategy_name == "NIFTY50_SCALP"
        }
        main_positions = {
            s: p for s, p in self.open_positions.items() if p.strategy_name != "NIFTY50_SCALP"
        }

        def _count_effective_slots(positions: Dict[str, Position]) -> int:
            seen_pairs = set()
            slots = 0
            for p in positions.values():
                pid = getattr(p, "pair_id", None)
                if pid:
                    if pid not in seen_pairs:
                        seen_pairs.add(pid)
                        slots += 1
                else:
                    slots += 1
            return slots

        sig_pair_id = getattr(signal, "pair_id", None)
        open_pair_ids = {
            getattr(p, "pair_id", None) for p in main_positions.values() if getattr(p, "pair_id", None)
        }
        is_second_pair_leg = bool(sig_pair_id and sig_pair_id in open_pair_ids)

        if is_scalp:
            if signal.tradingsymbol not in scalp_positions and len(scalp_positions) >= self.max_scalp_positions:
                logger.warning(
                    f"[SCALP RISK REJECTED] Cannot size {signal.tradingsymbol}: Isolated scalp slot full ({len(scalp_positions)}/{self.max_scalp_positions})"
                )
                return 0
        else:
            effective_main_slots = _count_effective_slots(main_positions)
            if signal.tradingsymbol not in self.open_positions and not is_second_pair_leg and effective_main_slots >= self.max_open_positions:
                logger.warning(
                    f"[RISK REJECTED] Cannot size {signal.tradingsymbol}: Max positions ({self.max_open_positions}) reached"
                )
                return 0
            if signal.strategy_name == "PAIR_TRADING" and not is_second_pair_leg:
                max_pairs = int(getattr(settings, "pair_max_open_pairs", 2) or 2)
                if len(open_pair_ids) >= max_pairs:
                    logger.warning(
                        f"[PAIR RISK REJECTED] Cannot size {signal.tradingsymbol}: Max open pairs ({len(open_pair_ids)}/{max_pairs}) reached"
                    )
                    return 0

        # Strict 1-position-per-symbol lock across all strategies
        if signal.tradingsymbol in self.open_positions:
            logger.warning(
                f"[DUPLICATE LOCK] Cannot size {signal.tradingsymbol}: open position already exists"
            )
            return 0

        # 3a-bis. Max 1 Open Position Per Sector Guard (prevents correlated sector overexposure; paired legs share 1 slot)
        if signal.parent_index and signal.tradingsymbol.upper() not in self._symbol_sector_map:
            self._symbol_sector_map[signal.tradingsymbol.upper()] = str(signal.parent_index).strip().upper()
        if self.max_positions_per_sector > 0:
            sig_sector = self.get_sector_for_symbol(signal.tradingsymbol, signal.parent_index)
            if sig_sector:
                same_sector_open = [
                    sym for sym, pos_obj in self.open_positions.items()
                    if self.get_sector_for_symbol(sym) == sig_sector
                    and not (sig_pair_id and getattr(pos_obj, "pair_id", None) == sig_pair_id)
                ]
                if len(same_sector_open) >= self.max_positions_per_sector:
                    logger.warning(
                        f"[SECTOR GUARD REJECTED] Cannot size {signal.tradingsymbol}: "
                        f"Already holding {len(same_sector_open)}/{self.max_positions_per_sector} "
                        f"in {sig_sector} ({', '.join(same_sector_open)})"
                    )
                    return 0

        # 3b. Daily Overtrading Cap (default max_daily_trades = 20 across all strategies)
        total_trades_today = _count_effective_slots(self.open_positions) + self.completed_trades_count
        if (
            self.max_daily_trades > 0
            and signal.tradingsymbol not in self.open_positions
            and not is_second_pair_leg
            and total_trades_today >= self.max_daily_trades
        ):
            logger.warning(
                f"[DAILY TRADE CAP] Cannot size {signal.tradingsymbol}: Max daily trades "
                f"({total_trades_today}/{self.max_daily_trades}) reached"
            )
            return 0

        # 4. Strict Mathematical Expectancy Gate (TP >= 1.75 * SL) & Risk-Budget Sizing
        risk_per_share = abs(signal.entry_price - signal.stop_loss)
        if risk_per_share <= 0.01:
            logger.warning(
                f"[RISK REJECTED] Cannot size {signal.tradingsymbol}: Risk per share ({risk_per_share}) is negligible or zero"
            )
            return 0

        reward_per_share = abs(signal.target_price - signal.entry_price)
        wrong_side_tp = (
            (signal.side == Side.BUY and signal.target_price <= signal.entry_price)
            or (signal.side == Side.SELL and signal.target_price >= signal.entry_price)
        )
        min_rr_req = 1.0 if signal.strategy_name == "PAIR_TRADING" else 1.75
        if wrong_side_tp or reward_per_share < (risk_per_share * min_rr_req - 1e-6):
            logger.warning(
                f"[EXPECTANCY GATE REJECTED] Cannot size {signal.tradingsymbol}: "
                f"TP distance Rs.{reward_per_share:.2f} < {min_rr_req}x SL distance Rs.{risk_per_share:.2f}"
            )
            return 0

        hc_raw = float(getattr(settings, "high_confidence_threshold", 0.80))
        hc_thresh = hc_raw / 100.0 if hc_raw > 1.0 else hc_raw
        sig_conf = float(signal.confidence or 0.0)
        conf_mult = 1.5 if sig_conf >= hc_thresh else 1.0
        pair_leg_mult = 0.5 if (signal.strategy_name == "PAIR_TRADING" or sig_pair_id) else 1.0

        ladder_mult = 0.5 if self.bonus_half_size_active else 1.0
        if is_scalp:
            capital_at_risk = (
                self.allocated_capital * self.scalp_risk_pct * sentinel_multiplier * ladder_mult * conf_mult
            )
        else:
            risk_fraction = (
                self.risk_per_trade_pct
                if 0.0 < self.risk_per_trade_pct <= 0.02
                else (self.risk_per_trade_pct / 100.0)
            )
            capital_at_risk = (
                self.allocated_capital * risk_fraction * sentinel_multiplier * ladder_mult * conf_mult * pair_leg_mult
            )
        target_shares = int(capital_at_risk // risk_per_share)
        if target_shares <= 0:
            logger.info(
                f"[RISK SIZING] {signal.tradingsymbol}: Target shares calculated as 0 (RiskBudget={capital_at_risk:.2f}, Risk/Share={risk_per_share:.2f})"
            )
            return 0

        # 5. Sizing by Maximum Gross MIS Leverage, Single-Trade Notional Cap, & 15-Slot Per-Slot Allocation
        max_allowed_exposure = self.allocated_capital * self.max_mis_leverage
        total_slot_capacity = max(1, self.max_open_positions + self.max_scalp_positions)

        if self.max_open_positions >= 5:
            # Combined 15-slot portfolio budget: each slot is capped evenly so slots 11-15 always retain capacity
            current_exposure = sum(pos.quantity * pos.ltp for pos in self.open_positions.values())
            available_exposure = max(0.0, max_allowed_exposure - current_exposure)
            per_slot_notional_cap = (max_allowed_exposure / total_slot_capacity) * conf_mult
            available_exposure = min(available_exposure, per_slot_notional_cap)
        else:
            bucket_positions = scalp_positions if is_scalp else main_positions
            current_exposure = sum(pos.quantity * pos.ltp for pos in bucket_positions.values())
            available_exposure = max(0.0, max_allowed_exposure - current_exposure)

        available_exposure = min(available_exposure, self.max_single_trade_notional * ladder_mult * conf_mult * pair_leg_mult)

        if available_exposure <= 0.0:
            logger.warning(
                f"[RISK REJECTED] Cannot size {signal.tradingsymbol}: Maximum gross leverage ({self.max_mis_leverage}x) fully utilized"
            )
            return 0

        max_shares_by_leverage = int(available_exposure // signal.entry_price)
        final_shares = min(target_shares, max_shares_by_leverage)

        if final_shares <= 0:
            logger.warning(
                f"[RISK REJECTED] {signal.tradingsymbol}: Available leverage allows 0 shares"
            )
            return 0

        # 6. Hard Post-Tax Expectancy Gate: gross TP must be >= 4.0x estimated Zerodha MIS round-trip charges
        try:
            tp_breakdown = calculate_mis_net_pnl(
                entry_price=float(signal.entry_price),
                exit_price=float(signal.target_price),
                quantity=final_shares,
                side=signal.side,
            )
            if tp_breakdown.gross_pnl <= 0 or tp_breakdown.gross_pnl < (4.0 * tp_breakdown.total_charges):
                logger.warning(
                    f"[POST-TAX GATE REJECTED] {signal.tradingsymbol}: Gross TP Rs.{tp_breakdown.gross_pnl:.2f} "
                    f"< 4.0x est. Zerodha MIS charges Rs.{tp_breakdown.total_charges:.2f}"
                )
                return 0
        except Exception as exc:
            logger.debug(f"[POST-TAX CHECK] Skipped charge estimation for {signal.tradingsymbol}: {exc}")

        logger.info(
            f"[RISK APPROVED] {signal.tradingsymbol} sized to {final_shares} shares "
            f"(TargetRiskShares={target_shares}, MaxLeverageShares={max_shares_by_leverage}, Mult={sentinel_multiplier:.2f})"
        )
        return final_shares

    async def on_tick(self, event: TickEvent) -> None:
        """
        Consumes live market ticks, recalculates open position MTM, and guards portfolio:
        - -1.5% Daily MTM Kill Switch
        - +1.2% / +0.6% Profit Lock
        - 15:10 IST Mandatory Square-Off
        """
        await self.process_tick(event.tick)

    async def process_tick(self, tick: Tick) -> None:
        """Processes tick update and evaluates risk circuit breakers."""
        sym = tick.tradingsymbol
        now_dt = tick.timestamp_ist
        if now_dt.tzinfo is None:
            now_dt = now_dt.replace(tzinfo=IST_TZ)

        # 1. Update MTM for matching open position
        if sym in self.open_positions:
            pos = self.open_positions[sym]
            pos.ltp = tick.ltp
            if pos.side == Side.BUY:
                pos.unrealized_pnl = round((tick.ltp - pos.average_entry_price) * pos.quantity, 2)
            else:
                pos.unrealized_pnl = round((pos.average_entry_price - tick.ltp) * pos.quantity, 2)

        total_daily_mtm = self.get_total_daily_mtm()

        # 2. Hard Daily MTM Kill-Switch (-1.5% of allocated capital)
        # Strictly enforced in LIVE mode; optionally bypassed in PAPER mode for full-day forward testing.
        mode_val = getattr(self.trading_mode, "value", str(self.trading_mode))
        enforce_daily_loss_limit = (mode_val == TradingMode.LIVE.value) or not (
            mode_val == TradingMode.PAPER.value and self.disable_daily_loss_limit_in_paper
        )
        max_daily_loss_inr = -1.0 * (self.allocated_capital * (self.max_daily_loss_pct / 100.0))
        if enforce_daily_loss_limit and not self.kill_switch_active and total_daily_mtm <= max_daily_loss_inr:
            self.kill_switch_active = True
            self.circuit_breaker_reason = (
                f"Daily MTM drawdown Rs.{total_daily_mtm:,.2f} breached -{self.max_daily_loss_pct}% limit (Rs.{max_daily_loss_inr:,.2f})"
            )
            logger.critical(f"[CIRCUIT BREAKER] {self.circuit_breaker_reason}")
            alert = RiskAlertEvent(
                symbol="ALL",
                level="CIRCUIT_BREAKER",
                message=self.circuit_breaker_reason,
                timestamp_ist=now_dt,
            )
            self.risk_alerts.append(alert)
            await self.bus.publish(alert)
            await self._trigger_flatten("DAILY_LOSS_KILL_SWITCH_TRIPPED")
            return

        # 3. Profit-Locking Trailing Floor & Strong-Day +Rs.6,000 Bonus Ladder
        if self.enable_profit_lock:
            if self._custom_profit_lock_thresholds:
                trigger_inr = self.allocated_capital * (self.profit_lock_trigger_pct / 100.0)
                floor_inr = self.allocated_capital * (self.profit_lock_floor_pct / 100.0)

                if not self.profit_lock_armed and total_daily_mtm >= trigger_inr:
                    self.profit_lock_armed = True
                    self.active_profit_floor_inr = floor_inr
                    msg = f"Profit lock floor armed at +{self.profit_lock_floor_pct}% (MTM reached Rs.{total_daily_mtm:,.2f} >= Rs.{trigger_inr:,.2f})"
                    logger.info(f"[PROFIT LOCK] {msg}")
                    alert = RiskAlertEvent(
                        symbol="ALL",
                        level="INFO",
                        message=msg,
                        timestamp_ist=now_dt,
                    )
                    self.risk_alerts.append(alert)
                    await self.bus.publish(alert)

                if self.profit_lock_armed and not self.profit_lock_floor_hit and total_daily_mtm <= floor_inr:
                    self.profit_lock_floor_hit = True
                    self.circuit_breaker_reason = (
                        f"Daily profit retraced to floor: MTM Rs.{total_daily_mtm:,.2f} <= +{self.profit_lock_floor_pct}% (Rs.{floor_inr:,.2f})"
                    )
                    logger.warning(f"[PROFIT LOCK FLOOR] {self.circuit_breaker_reason}")
                    alert = RiskAlertEvent(
                        symbol="ALL",
                        level="CIRCUIT_BREAKER",
                        message=self.circuit_breaker_reason,
                        timestamp_ist=now_dt,
                    )
                    self.risk_alerts.append(alert)
                    await self.bus.publish(alert)
                    await self._trigger_flatten("PROFIT_LOCK_FLOOR_REACHED")
                    return
            else:
                self.peak_daily_mtm = max(self.peak_daily_mtm, total_daily_mtm)
                arm_inr = round(self.allocated_capital * self.profit_lock_arm_pct, 2)
                pullback_inr = round(max(1000.0, self.allocated_capital * 0.002), 2)
                buffer_inr = round(arm_inr + pullback_inr, 2)  # +Rs.6,000 (+1.2%)
                bonus_cap_inr = round(self.allocated_capital * (self.profit_lock_arm_pct + 0.005), 2)  # +Rs.7,500 (+1.5%)
                tight_floor_inr = round(self.allocated_capital * max(0.0, self.profit_lock_arm_pct - 0.001), 2)  # +Rs.4,500 (+0.9%)

                if not self.profit_lock_armed and total_daily_mtm >= arm_inr:
                    self.profit_lock_armed = True
                    is_strong_day = (
                        now_dt.time() < time(11, 30)
                        and self.completed_trades_count > 0
                        and self.win_rate_pct >= 60.0
                    )
                    if is_strong_day:
                        if total_daily_mtm >= buffer_inr:
                            self.bonus_ladder_mode = "BONUS_HALF_SIZE"
                            self.bonus_half_size_active = True
                            self.active_profit_floor_inr = max(arm_inr, round(self.peak_daily_mtm - pullback_inr, 2))
                            msg = (
                                f"Strong-Day Bonus Ladder ACTIVE (0.5x half-size up to Rs.{bonus_cap_inr:,.0f}): "
                                f"MTM Rs.{total_daily_mtm:,.2f} >= Rs.{buffer_inr:,.0f} | Hard floor Rs.{self.active_profit_floor_inr:,.0f}"
                            )
                        else:
                            self.bonus_ladder_mode = "BUILDING_BUFFER"
                            self.bonus_half_size_active = False
                            self.active_profit_floor_inr = tight_floor_inr
                            msg = (
                                f"Strong-Day Profit-Lock armed before 11:30 (WR={self.win_rate_pct:.0f}%): "
                                f"building +Rs.1,000 buffer to Rs.{buffer_inr:,.0f} (safety floor Rs.{tight_floor_inr:,.0f})"
                            )
                    else:
                        self.bonus_ladder_mode = "NORMAL_TRAILING"
                        self.bonus_half_size_active = False
                        self.active_profit_floor_inr = max(tight_floor_inr, round(self.peak_daily_mtm - pullback_inr, 2))
                        msg = (
                            f"Normal-Day Profit-Lock armed at Rs.{self.active_profit_floor_inr:,.0f} "
                            f"(MTM Rs.{total_daily_mtm:,.2f} >= Rs.{arm_inr:,.0f})"
                        )
                    logger.info(f"[PROFIT LOCK] {msg}")
                    alert = RiskAlertEvent(symbol="ALL", level="INFO", message=msg, timestamp_ist=now_dt)
                    self.risk_alerts.append(alert)
                    await self.bus.publish(alert)

                if self.profit_lock_armed and not self.profit_lock_floor_hit:
                    if self.bonus_ladder_mode == "BUILDING_BUFFER" and total_daily_mtm >= buffer_inr:
                        self.bonus_ladder_mode = "BONUS_HALF_SIZE"
                        self.bonus_half_size_active = True
                        self.active_profit_floor_inr = max(arm_inr, round(self.peak_daily_mtm - pullback_inr, 2))
                        msg = (
                            f"+Rs.6,000 Buffer Reached (MTM Rs.{total_daily_mtm:,.2f}): switched to 0.5x half-size "
                            f"up to Rs.{bonus_cap_inr:,.0f} with guaranteed floor Rs.{self.active_profit_floor_inr:,.0f}"
                        )
                        logger.info(f"[PROFIT LOCK BONUS] {msg}")
                        alert = RiskAlertEvent(symbol="ALL", level="INFO", message=msg, timestamp_ist=now_dt)
                        self.risk_alerts.append(alert)
                        await self.bus.publish(alert)

                    if self.bonus_ladder_mode == "BONUS_HALF_SIZE":
                        self.active_profit_floor_inr = max(arm_inr, round(self.peak_daily_mtm - pullback_inr, 2))
                        if total_daily_mtm >= bonus_cap_inr:
                            self.profit_lock_floor_hit = True
                            self.bonus_ladder_mode = "FLOOR_HIT"
                            self.bonus_half_size_active = False
                            self.circuit_breaker_reason = (
                                f"Strong-Day Bonus Target reached: MTM Rs.{total_daily_mtm:,.2f} >= Rs.{bonus_cap_inr:,.2f}"
                            )
                            logger.info(f"[PROFIT LOCK TARGET] {self.circuit_breaker_reason}")
                            alert = RiskAlertEvent(
                                symbol="ALL",
                                level="CIRCUIT_BREAKER",
                                message=self.circuit_breaker_reason,
                                timestamp_ist=now_dt,
                            )
                            self.risk_alerts.append(alert)
                            await self.bus.publish(alert)
                            await self._trigger_flatten("PROFIT_LOCK_FLOOR_REACHED")
                            return
                    elif self.bonus_ladder_mode == "NORMAL_TRAILING":
                        self.active_profit_floor_inr = max(tight_floor_inr, round(self.peak_daily_mtm - pullback_inr, 2))

                    if self.active_profit_floor_inr is not None and total_daily_mtm <= self.active_profit_floor_inr:
                        self.profit_lock_floor_hit = True
                        self.bonus_ladder_mode = "FLOOR_HIT"
                        self.bonus_half_size_active = False
                        self.circuit_breaker_reason = (
                            f"Profit-Lock Floor hit: MTM Rs.{total_daily_mtm:,.2f} <= Rs.{self.active_profit_floor_inr:,.2f} "
                            f"(Peak Rs.{self.peak_daily_mtm:,.2f})"
                        )
                        logger.warning(f"[PROFIT LOCK FLOOR] {self.circuit_breaker_reason}")
                        alert = RiskAlertEvent(
                            symbol="ALL",
                            level="CIRCUIT_BREAKER",
                            message=self.circuit_breaker_reason,
                            timestamp_ist=now_dt,
                        )
                        self.risk_alerts.append(alert)
                        await self.bus.publish(alert)
                        await self._trigger_flatten("PROFIT_LOCK_FLOOR_REACHED")
                        return

        # 4. Mandatory 15:10 IST Auto-Square-Off
        t = now_dt.time()
        if t >= FORCE_SQUARE_OFF_TRIGGER and not self.force_square_off_done:
            if len(self.open_positions) > 0:
                self.force_square_off_done = True
                msg = f"Mandatory 15:10 IST MIS Square-Off Triggered ({len(self.open_positions)} open positions)"
                logger.warning(f"[SQUARE OFF 15:10] {msg}")
                alert = RiskAlertEvent(
                    symbol="ALL",
                    level="CRITICAL",
                    message=msg,
                    timestamp_ist=now_dt,
                )
                self.risk_alerts.append(alert)
                await self.bus.publish(alert)
                await self._trigger_flatten("MANDATORY_1510_SQUARE_OFF")

    async def _trigger_flatten(self, reason: str) -> None:
        """Invokes the external order flattening handler if configured."""
        if self.flatten_handler is not None:
            try:
                res = self.flatten_handler(reason)
                if asyncio.iscoroutine(res):
                    await res
            except Exception as e:
                logger.error(f"Error during emergency position flattening: {e}")
