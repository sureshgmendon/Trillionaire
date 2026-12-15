"""
Trillionaire Trading Engine - SEBI-Compliant Order Manager & State Machine
Coordinates order execution, rate limiting, OCO exit brackets, immutable closed-trade ledger,
and real-time position monitoring:
1. SEBI Retail Rate Limiter: Enforces statutory ceiling of <= 10 orders per second.
2. SEBI-Compliant Marketable Limit Orders: Disallows pure MARKET orders, applying protective buffers.
3. Price Sanity Guard: Rejects any order/fill deviating >5% from live symbol tick LTP.
4. Strict OCO Exit Management: Tracks paired SL & Target exit legs; cancels opposite leg immediately
   when one fills or when FLATTEN ALL runs.
5. Immutable Closed-Trades Ledger: Captures complete round-trip snapshots (entry/SL/target/exit/PnL/reason)
   BEFORE deleting open positions, syncing daily realized PnL cleanly.
6. Live 1R Breakeven Trailing Stop Manager & Daily Session Persistence (Redis + Disk).
"""

import asyncio
from collections import deque
from datetime import date, datetime
import json
import time
from typing import Any, Callable, Dict, List, Optional, Tuple
import uuid
from loguru import logger

from research_lab.profiler.indian_charges import calculate_mis_net_pnl
from shared.constants import IST_TZ
from shared.enums import OrderStatus, OrderType, Side, Timeframe
from shared.exceptions import RateLimitExceededException
from shared.schemas import Candle, ClosedTrade, Order, Position, Signal, Tick
from trading_engine.core.event_bus import (
    CandleCloseEvent,
    EarlyExitEvent,
    EventBus,
    OrderUpdateEvent,
    PositionUpdatedEvent,
    RiskAlertEvent,
    TickEvent,
    bus,
)
from trading_engine.execution.paper_broker import PaperBroker
from trading_engine.risk.portfolio_risk import PortfolioRiskGatekeeper

SEBI_MAX_ORDERS_PER_SEC = 10
DEFAULT_MARKETABLE_BUFFER_PCT = 0.001  # 0.1% buffer above ask / below bid
MAX_PRICE_DEVIATION_PCT = 0.05  # 5% sanity ceiling vs live tick LTP


def normalize_exit_reason(
    raw_reason: Optional[str],
    breakeven_advanced: bool = False,
    realized_pnl: Optional[float] = None,
) -> str:
    """Normalizes internal exit reasons to canonical codes: TARGET_HIT, PROFIT_LOCK, SL_HIT, PARTIAL_BOOK_1R, FLATTEN_ALL, MANUAL_EXIT, EOD_SQUARE_OFF."""
    if not raw_reason:
        return "MANUAL_EXIT"
    upper = raw_reason.upper()
    if "PAIR_TARGET" in upper:
        return "PAIR_TARGET_HIT"
    if "PAIR_SL" in upper:
        return "PAIR_SL_HIT"
    if "CONFIDENCE_STOP" in upper:
        return "CONFIDENCE_STOP"
    if "PROFIT_LOCK" in upper:
        return "PROFIT_LOCK"
    if "PARTIAL" in upper:
        return "PARTIAL_BOOK_1R"
    if "TARGET" in upper or upper == "TP_HIT":
        return "TARGET_HIT"
    if "FLATTEN" in upper or "KILL" in upper or "SHUTDOWN" in upper or "LOSS" in upper or "FLOOR" in upper:
        return "FLATTEN_ALL"
    if "1510" in upper or "EOD" in upper or "SQUARE_OFF" in upper or "TIME" in upper:
        return "EOD_SQUARE_OFF"
    if "SL" in upper or "STOP_LOSS" in upper or "BREAKEVEN" in upper:
        if realized_pnl is not None and realized_pnl > 0:
            return "PROFIT_LOCK"
        return "SL_HIT"
    if "MANUAL" in upper:
        return "MANUAL_EXIT"
    return upper


class OrderManager:
    """Manages order submission, rate limiting, OCO exit legs, state tracking, and immutable trade ledger."""

    def __init__(
        self,
        event_bus: Optional[EventBus] = None,
        broker: Optional[Any] = None,
        risk_gatekeeper: Optional[PortfolioRiskGatekeeper] = None,
        max_orders_per_sec: int = SEBI_MAX_ORDERS_PER_SEC,
        marketable_buffer_pct: float = DEFAULT_MARKETABLE_BUFFER_PCT,
        enable_oco_brackets: bool = True,
        enable_partial_booking: Optional[bool] = None,
        on_state_change: Optional[Callable[[], None]] = None,
        on_trade_closed: Optional[Callable[[ClosedTrade], None]] = None,
        candle_aggregator: Optional[Any] = None,
        max_positions_per_sector: Optional[int] = None,
    ):
        self.bus = event_bus or bus
        self.broker = broker or PaperBroker(event_bus=self.bus)
        self.risk_gatekeeper = risk_gatekeeper
        self.max_orders_per_sec = max_orders_per_sec
        self.marketable_buffer_pct = marketable_buffer_pct
        self.enable_oco_brackets = enable_oco_brackets
        self._explicit_enable_partial_booking = enable_partial_booking
        self.on_state_change = on_state_change
        self.on_trade_closed = on_trade_closed
        self.candle_aggregator = candle_aggregator

        # Rate Limiting: timestamps of sent orders
        self._order_timestamps: deque[float] = deque()

        # State tracking: order_id -> Order
        self.orders: Dict[str, Order] = {}
        # Active positions: symbol -> Position
        self.open_positions: Dict[str, Position] = {}
        # Immutable closed round-trip trades ledger for active IST day
        self.closed_trades: List[ClosedTrade] = []
        # Symbols currently pending exit order execution (to prevent duplicate exits)
        self._exiting_symbols: set[str] = set()
        self._exiting_pairs: set[str] = set()
        # Atomic per-symbol duplicate entry locks, 30-min post-trade cooldown, & session direction locks
        self._symbol_locks: Dict[str, asyncio.Lock] = {}
        self._sector_entry_lock: asyncio.Lock = asyncio.Lock()
        self._pending_entry_symbols: set[str] = set()
        self._pending_entry_pair_ids: Dict[str, Optional[str]] = {}
        self._last_loss_exit_at: Dict[str, datetime] = {}
        self._last_closed_exit_at: Dict[str, datetime] = {}
        self._session_traded_sides: Dict[Tuple[str, date], Side] = {}
        self.max_daily_trades: Optional[int] = (
            getattr(risk_gatekeeper, "max_daily_trades", None) if risk_gatekeeper is not None else None
        )
        self._explicit_max_positions_per_sector = max_positions_per_sector
        # Live tick cache for price sanity validation
        self._latest_ticks: Dict[str, Tick] = {}
        # Active OCO exit legs: symbol -> {"sl_order_id": ..., "tp_order_id": ...}
        self._oco_legs: Dict[str, Dict[str, str]] = {}

        # Bracket tracking: symbol -> initial_sl, initial_tp, target, initial_risk, entry_time, entry_order_id
        self._bracket_sl: Dict[str, float] = {}
        self._bracket_tp: Dict[str, float] = {}
        self._initial_sl: Dict[str, float] = {}
        self._initial_tp: Dict[str, float] = {}
        self._initial_risk: Dict[str, float] = {}
        self._breakeven_advanced: Dict[str, bool] = {}
        self._tp_sl_lock_level: Dict[str, float] = {}
        self._entry_times: Dict[str, datetime] = {}
        self._entry_order_ids: Dict[str, str] = {}
        self._entry_strategies: Dict[str, str] = {}
        self._entry_confidence: Dict[str, Optional[float]] = {}
        self._entry_confidence_breakdown: Dict[str, Optional[Dict[str, Any]]] = {}
        self._symbol_sector_map: Dict[str, str] = self._load_symbol_sector_map()

        # Wire up risk gatekeeper flatten handler
        if self.risk_gatekeeper is not None:
            self.risk_gatekeeper.set_flatten_handler(self.flatten_all_positions)

        # Wire up event subscribers
        self._register_subscribers()

    def _load_symbol_sector_map(self) -> Dict[str, str]:
        """Builds a normalized symbol -> parent_index sector map from config/sector_map.yaml."""
        mapping: Dict[str, str] = {}
        try:
            from config.settings import settings as _cfg_settings

            raw = _cfg_settings.load_sector_map()
            for item in raw.get("stocks") or []:
                if not isinstance(item, dict):
                    continue
                sym = str(item.get("tradingsymbol") or "").strip().upper()
                sec = str(item.get("parent_index") or "").strip().upper()
                if sym and sec:
                    mapping[sym] = sec
        except Exception:
            pass
        return mapping

    def _get_sector_for_symbol(self, symbol: str, parent_index: Optional[str] = None) -> str:
        sym_u = str(symbol or "").strip().upper()
        if sym_u in self._symbol_sector_map:
            return self._symbol_sector_map[sym_u]
        if parent_index:
            return str(parent_index).strip().upper()
        return ""

    def has_active_sector_position(
        self,
        symbol: str,
        parent_index: Optional[str] = None,
        pair_id: Optional[str] = None,
    ) -> Optional[str]:
        """Returns conflicting open/pending symbol in the same NSE sector if M09 (max 1/sector) would be violated."""
        if self._explicit_max_positions_per_sector is not None:
            max_sec = int(self._explicit_max_positions_per_sector)
        elif self.risk_gatekeeper is not None:
            max_sec = int(getattr(self.risk_gatekeeper, "max_positions_per_sector", 1))
        else:
            max_sec = 1
        if max_sec <= 0:
            return None
        if parent_index and str(symbol or "").strip().upper() not in self._symbol_sector_map:
            self._symbol_sector_map[str(symbol).strip().upper()] = str(parent_index).strip().upper()
        target_sec = self._get_sector_for_symbol(symbol, parent_index)
        if not target_sec:
            return None

        active_syms = {
            s for s, p in self.open_positions.items() if abs(int(getattr(p, "quantity", 0) or 0)) > 0
        } | set(self._pending_entry_symbols)

        matches = []
        for s in active_syms:
            if s == symbol or self._get_sector_for_symbol(s) != target_sec:
                continue
            if pair_id:
                open_pid = getattr(self.open_positions.get(s), "pair_id", None)
                pend_pid = self._pending_entry_pair_ids.get(s)
                if open_pid == pair_id or pend_pid == pair_id:
                    continue
            matches.append(s)
        if len(matches) >= max_sec:
            return matches[0]
        return None

    def _can_tighten_stop_loss(
        self,
        pos: Position,
        new_sl: float,
        current_ltp: Optional[float] = None,
        effective_mtm: Optional[float] = None,
    ) -> bool:
        """
        M06 Hard Invariant:
        Never tighten active SL (raise SL on BUY or lower SL on SELL) unless:
        1. Unrealized MTM profit is strictly positive (> 0), AND
        2. Current LTP is strictly in the profitable direction vs entry_price, AND
        3. New SL stays at least 1 tick (Rs.0.05) away from current LTP so it never fills immediately at a loss.
        """
        is_long = pos.side == Side.BUY
        is_tightening = (new_sl > pos.stop_loss) if is_long else (new_sl < pos.stop_loss)
        if not is_tightening:
            return True

        px = float(current_ltp or pos.ltp or 0.0)
        entry = float(pos.average_entry_price)
        mtm = float(effective_mtm if effective_mtm is not None else pos.unrealized_pnl)

        if mtm <= 0.0:
            logger.warning(
                f"[M06 GUARD BLOCKED] {pos.tradingsymbol}: Refused SL tighten {pos.stop_loss:.2f} -> {new_sl:.2f} "
                f"while MTM Rs.{mtm:.2f} <= 0"
            )
            return False

        in_profit_dir = (px > entry) if is_long else (px < entry)
        if not in_profit_dir:
            logger.warning(
                f"[M06 GUARD BLOCKED] {pos.tradingsymbol}: Refused SL tighten {pos.stop_loss:.2f} -> {new_sl:.2f} "
                f"at LTP Rs.{px:.2f} vs Entry Rs.{entry:.2f}"
            )
            return False

        safe_gap = (new_sl < px - 0.05) if is_long else (new_sl > px + 0.05)
        if not safe_gap:
            logger.warning(
                f"[M06 GUARD BLOCKED] {pos.tradingsymbol}: Refused SL tighten to {new_sl:.2f} "
                f"within 1 tick of LTP Rs.{px:.2f}"
            )
            return False

        return True

    def _notify_state_change(self) -> None:
        if self.on_state_change is not None:
            try:
                self.on_state_change()
            except Exception as e:
                logger.debug(f"[ORDER MANAGER] State persist callback skipped: {e}")

    def _persist_order_to_redis(self, order: Order) -> None:
        """Mirrors order state to Redis hash trillionaire:orders:{YYYY-MM-DD} with 48h TTL."""
        try:
            import redis
            from config.settings import settings
            r = redis.from_url(
                settings.redis_url,
                decode_responses=True,
                socket_connect_timeout=0.2,
                socket_timeout=0.2,
            )
            today_iso = datetime.now(IST_TZ).date().isoformat()
            key = f"trillionaire:orders:{today_iso}"
            order_data = order.model_dump(mode="json")
            r.hset(key, order.order_id, json.dumps(order_data))
            r.expire(key, 172800)  # 48h TTL
        except Exception as e:
            logger.debug(f"[REDIS ORDER PERSIST] Bypassed: {e}")

    def _persist_closed_trade_to_redis(self, trade: ClosedTrade) -> None:
        """Mirrors immutable closed trade record to Redis list/hash trillionaire:closed_trades:{YYYY-MM-DD}."""
        try:
            import redis
            from config.settings import settings
            r = redis.from_url(
                settings.redis_url,
                decode_responses=True,
                socket_connect_timeout=0.2,
                socket_timeout=0.2,
            )
            today_iso = datetime.now(IST_TZ).date().isoformat()
            key = f"trillionaire:closed_trades:{today_iso}"
            r.hset(key, trade.order_id, trade.model_dump_json())
            r.expire(key, 172800)
        except Exception as e:
            logger.debug(f"[REDIS CLOSED TRADE PERSIST] Bypassed: {e}")

    def _persist_realized_pnl_to_redis(self, realized_pnl: float) -> None:
        """Mirrors today's cumulative realized PnL to Redis under trillionaire:realized_pnl:{YYYY-MM-DD} with 48h TTL."""
        try:
            import redis
            from config.settings import settings
            r = redis.from_url(
                settings.redis_url,
                decode_responses=True,
                socket_connect_timeout=0.2,
                socket_timeout=0.2,
            )
            today_iso = datetime.now(IST_TZ).date().isoformat()
            key = f"trillionaire:realized_pnl:{today_iso}"
            r.set(key, str(round(realized_pnl, 2)), ex=172800)
        except Exception as e:
            logger.debug(f"[REDIS PNL PERSIST] Bypassed: {e}")

    def _register_subscribers(self) -> None:
        """Subscribes to EventBus topics."""
        self.bus.subscribe(TickEvent, self.on_tick)
        self.bus.subscribe(CandleCloseEvent, self.on_candle_close)
        self.bus.subscribe(OrderUpdateEvent, self.on_order_update)
        self.bus.subscribe(EarlyExitEvent, self.on_early_exit)

    async def on_early_exit(self, event: EarlyExitEvent) -> None:
        """Handles Early Trend-Break Exit signals emitted on M5 close."""
        if event.symbol in self.open_positions:
            await self.exit_position(event.symbol, reason=event.reason)

    def _check_rate_limit(self) -> None:
        """Enforces SEBI retail rate limiter (<= 10 orders per sliding second)."""
        now = time.monotonic()
        while self._order_timestamps and (now - self._order_timestamps[0] >= 1.0):
            self._order_timestamps.popleft()

        if len(self._order_timestamps) >= self.max_orders_per_sec:
            msg = (
                f"SEBI retail rate limit exceeded: {len(self._order_timestamps)} orders dispatched in last 1.0s "
                f"(Max allowed: {self.max_orders_per_sec}/sec)"
            )
            logger.error(f"[RATE LIMIT] {msg}")
            raise RateLimitExceededException(msg)

        self._order_timestamps.append(now)

    def _get_live_tick_ltp(self, symbol: str) -> Optional[float]:
        """Returns latest cached tick LTP from OrderManager or attached broker."""
        tick = self._latest_ticks.get(symbol)
        if tick is None and hasattr(self.broker, "latest_ticks"):
            tick = self.broker.latest_ticks.get(symbol)
        if tick is not None and getattr(tick, "ltp", 0.0) > 0:
            return float(tick.ltp)
        return None

    def _validate_price_sanity(self, symbol: str, price: float) -> Optional[str]:
        """Validates execution/order price is within +/-5% of live symbol LTP when live tick exists."""
        live_ltp = self._get_live_tick_ltp(symbol)
        if live_ltp is None or price <= 0:
            return None
        dev = abs(price - live_ltp) / live_ltp
        if dev > MAX_PRICE_DEVIATION_PCT:
            return (
                f"Price sanity guard triggered for {symbol}: execution price Rs.{price:.2f} "
                f"deviates {dev * 100:.2f}% (>5.0%) from live tick LTP Rs.{live_ltp:.2f}"
            )
        return None

    def calculate_marketable_limit_price(self, side: Side, reference_price: float) -> float:
        """
        Calculates SEBI-compliant marketable limit price with protective buffer:
        - BUY: reference_price * (1 + buffer)
        - SELL: reference_price * (1 - buffer)
        """
        if side == Side.BUY:
            return round(reference_price * (1.0 + self.marketable_buffer_pct), 2)
        else:
            return round(reference_price * (1.0 - self.marketable_buffer_pct), 2)

    async def _record_rejection(self, order: Order, reason: str) -> Order:
        """Records rejected order in orders ledger, Redis, disk, EventBus, and RiskAlert."""
        order.status = OrderStatus.REJECTED
        order.rejection_reason = reason
        self.orders[order.order_id] = order
        self._persist_order_to_redis(order)
        self._notify_state_change()
        logger.error(f"[ORDER REJECTED] {order.tradingsymbol}: {reason}")
        await self.bus.publish(OrderUpdateEvent(order=order))
        await self.bus.publish(
            RiskAlertEvent(symbol=order.tradingsymbol, level="CRITICAL", message=reason)
        )
        return order

    def _get_symbol_lock(self, symbol: str) -> asyncio.Lock:
        lock = self._symbol_locks.get(symbol)
        if lock is None:
            lock = asyncio.Lock()
            self._symbol_locks[symbol] = lock
        return lock

    def has_active_or_pending_entry(self, symbol: str) -> bool:
        """Returns True if symbol already has an open position or any active pending entry order."""
        if symbol in self.open_positions or symbol in self._pending_entry_symbols:
            return True
        pending_statuses = (OrderStatus.PENDING_NEW, OrderStatus.OPEN, OrderStatus.TRIGGER_PENDING)
        for o in self.orders.values():
            if o.tradingsymbol == symbol and not o.is_exit and o.status in pending_statuses:
                return True
        return False

    def is_in_post_loss_cooldown(
        self,
        symbol: str,
        now_ts: Optional[datetime] = None,
        cooldown_seconds: int = 1800,
    ) -> bool:
        """Returns True when symbol closed any trade (win or loss) within the last 30 minutes."""
        ref = now_ts or datetime.now(IST_TZ)
        ref_ist = ref.astimezone(IST_TZ) if ref.tzinfo else ref.replace(tzinfo=IST_TZ)
        for ts in (self._last_closed_exit_at.get(symbol), self._last_loss_exit_at.get(symbol)):
            if ts is None:
                continue
            exit_ist = ts.astimezone(IST_TZ) if ts.tzinfo else ts.replace(tzinfo=IST_TZ)
            if (ref_ist - exit_ist).total_seconds() < cooldown_seconds:
                return True
        return False

    def has_opposite_session_trade(
        self,
        symbol: str,
        side: Side,
        eval_dt: Optional[datetime] = None,
    ) -> bool:
        """Returns True if symbol already traded the opposite direction in today's IST session."""
        ref = eval_dt or datetime.now(IST_TZ)
        ref_ist = ref.astimezone(IST_TZ) if ref.tzinfo else ref.replace(tzinfo=IST_TZ)
        target_date = ref_ist.date()

        recorded_side = self._session_traded_sides.get((symbol, target_date))
        if recorded_side is not None and recorded_side != side:
            return True

        pos = self.open_positions.get(symbol)
        if pos is not None and pos.side != side:
            pos_dt = (
                pos.entry_time.astimezone(IST_TZ)
                if getattr(pos.entry_time, "tzinfo", None)
                else pos.entry_time.replace(tzinfo=IST_TZ)
            )
            if pos_dt.date() == target_date:
                return True

        for ct in self.closed_trades:
            if ct.symbol != symbol:
                continue
            ct_dt = ct.entry_time.astimezone(IST_TZ) if ct.entry_time.tzinfo else ct.entry_time.replace(tzinfo=IST_TZ)
            if ct_dt.date() == target_date and ct.side != side:
                return True
        return False

    def count_daily_entries(self, trade_date: Optional[date] = None) -> int:
        """Counts total non-rejected entry trades opened or completed on trade_date."""
        target_date = trade_date or datetime.now(IST_TZ).date()
        entry_ids_today = {
            o.order_id
            for o in self.orders.values()
            if not o.is_exit
            and o.status not in (OrderStatus.CANCELLED, OrderStatus.REJECTED)
            and (
                o.created_at_ist.astimezone(IST_TZ)
                if o.created_at_ist.tzinfo
                else o.created_at_ist.replace(tzinfo=IST_TZ)
            ).date() == target_date
        }
        closed_non_partial_today = {
            t.order_id
            for t in self.closed_trades
            if not t.is_partial
            and (
                t.entry_time.astimezone(IST_TZ)
                if t.entry_time.tzinfo
                else t.entry_time.replace(tzinfo=IST_TZ)
            ).date() == target_date
        }
        open_today = sum(
            1
            for p in self.open_positions.values()
            if (
                p.entry_time.astimezone(IST_TZ)
                if getattr(p.entry_time, "tzinfo", None)
                else p.entry_time.replace(tzinfo=IST_TZ)
            ).date() == target_date
        )
        return max(len(entry_ids_today), len(closed_non_partial_today) + open_today)

    async def submit_signal_order(self, signal: Signal, quantity: int) -> Optional[Order]:
        """
        Converts an approved strategy signal into an actionable marketable limit Order.
        Enforces strict 1-position-per-symbol duplicate lock, 30m post-trade cooldown,
        same-session flip-flop ban, daily trade cap, rate limit, and price sanity guard.
        """
        now_ist = datetime.now(IST_TZ)
        if quantity <= 0:
            logger.warning(f"Order rejected for {signal.tradingsymbol}: Quantity <= 0 ({quantity})")
            return None

        sym = signal.tradingsymbol
        eval_ts = signal.generated_at_ist or now_ist
        eval_ist = eval_ts.astimezone(IST_TZ) if eval_ts.tzinfo else eval_ts.replace(tzinfo=IST_TZ)

        async with self._get_symbol_lock(sym):
            from config.settings import settings as _cfg_settings

            min_entry_raw = float(getattr(_cfg_settings, "min_entry_confidence", 0.60))
            min_entry_conf = max(0.50, min_entry_raw / 100.0 if min_entry_raw > 1.0 else min_entry_raw)
            if signal.confidence is not None and float(signal.confidence) < min_entry_conf:
                logger.warning(
                    f"[CONFIDENCE GATE BLOCKED] Blocked {sym} {signal.side.value}: "
                    f"confidence {float(signal.confidence) * 100:.0f}% < min_entry_confidence {min_entry_conf * 100:.0f}%"
                )
                return None

            async with self._sector_entry_lock:
                if self.has_active_or_pending_entry(sym):
                    logger.warning(
                        f"[DUPLICATE LOCK] Blocked duplicate entry order for {sym}: active position or pending entry already exists"
                    )
                    return None

                sector_conflict = self.has_active_sector_position(sym, signal.parent_index, pair_id=signal.pair_id)
                if sector_conflict:
                    logger.warning(
                        f"[M09 SECTOR GUARD BLOCKED] Blocked {sym} ({signal.parent_index}): "
                        f"active/pending position {sector_conflict} already open in same sector"
                    )
                    return None

                if self.is_in_post_loss_cooldown(sym, eval_ist):
                    logger.warning(
                        f"[COOLDOWN LOCK] Blocked re-entry for {sym}: 30-minute post-trade cooldown active"
                    )
                    return None

                if self.has_opposite_session_trade(sym, signal.side, eval_ist):
                    logger.warning(
                        f"[FLIP-FLOP LOCK] Blocked {signal.side.value} on {sym}: opposite direction already traded today"
                    )
                    return None

                effective_max_daily = (
                    self.max_daily_trades
                    if self.max_daily_trades is not None
                    else (getattr(self.risk_gatekeeper, "max_daily_trades", None) if self.risk_gatekeeper is not None else None)
                )
                if effective_max_daily is not None and effective_max_daily > 0:
                    entries_today = self.count_daily_entries(eval_ist.date())
                    if entries_today >= effective_max_daily:
                        logger.warning(
                            f"[DAILY TRADE CAP] Blocked {sym}: max_daily_trades ({entries_today}/{effective_max_daily}) reached"
                        )
                        return None

                self._pending_entry_symbols.add(sym)
                self._pending_entry_pair_ids[sym] = signal.pair_id
            try:
                # 1. Rate limiter check
                self._check_rate_limit()

                # 2. Marketable limit price determination
                limit_price = self.calculate_marketable_limit_price(signal.side, signal.entry_price)
                order_id = str(uuid.uuid4())
                client_tag = f"tril_{order_id[:12]}"

                conf_breakdown = signal.metadata.get("confidence_breakdown") if isinstance(signal.metadata, dict) else None
                order = Order(
                    order_id=order_id,
                    signal_id=signal.signal_id,
                    tradingsymbol=sym,
                    side=signal.side,
                    product="MIS",
                    order_type=OrderType.LIMIT,
                    quantity=quantity,
                    limit_price=limit_price,
                    sl_price=signal.stop_loss,
                    target_price=signal.target_price,
                    strategy_name=signal.strategy_name,
                    pair_id=signal.pair_id,
                    confidence=signal.confidence,
                    confidence_breakdown=conf_breakdown,
                    entry_confidence=signal.confidence,
                    entry_confidence_breakdown=conf_breakdown,
                    trade_group_id=order_id,
                    client_order_tag=client_tag,
                    status=OrderStatus.PENDING_NEW,
                    created_at_ist=now_ist,
                )
                self._entry_strategies[sym] = signal.strategy_name
                self._entry_confidence[sym] = signal.confidence
                self._entry_confidence_breakdown[sym] = conf_breakdown

                # 3. Price Sanity Check (>5% deviation vs live symbol tick LTP)
                sanity_err = self._validate_price_sanity(sym, limit_price)
                if sanity_err:
                    return await self._record_rejection(order, sanity_err)

                # 4. Cache bracket parameters
                self._bracket_sl[sym] = signal.stop_loss
                self._bracket_tp[sym] = signal.target_price
                self._initial_sl[sym] = signal.stop_loss
                self._initial_tp[sym] = signal.target_price
                self._initial_risk[sym] = abs(signal.entry_price - signal.stop_loss)
                self._breakeven_advanced[sym] = False
                self._tp_sl_lock_level.pop(sym, None)

                self.orders[order.order_id] = order
                self._session_traded_sides[(sym, eval_ist.date())] = signal.side
                self._persist_order_to_redis(order)
                self._notify_state_change()
                logger.info(
                    f"[ORDER SUBMITTED] {order.tradingsymbol} {order.side.value} x {order.quantity} "
                    f"@ Marketable Limit Rs.{order.limit_price:.2f} (SL: {signal.stop_loss}, TP: {signal.target_price})"
                )

                # 5. Dispatch to broker
                try:
                    executed_order = await self.broker.submit_order(order)
                    return executed_order
                except Exception as e:
                    if order.status != OrderStatus.REJECTED:
                        await self._record_rejection(order, str(e))
                    return order
            finally:
                self._pending_entry_symbols.discard(sym)

    async def place_oco_exit_legs(self, symbol: str) -> Dict[str, Optional[Order]]:
        """
        Places paired SL (SL_LIMIT -> TRIGGER PENDING) and Target (LIMIT -> OPEN) exit orders
        for an active position in LIVE mode or OCO simulation.
        """
        pos = self.open_positions.get(symbol)
        if pos is None:
            return {"sl_order": None, "tp_order": None}

        exit_side = Side.SELL if pos.side == Side.BUY else Side.BUY
        now_ist = datetime.now(IST_TZ)

        # 1. Stop Loss leg (SL_LIMIT -> TRIGGER PENDING)
        sl_lim = self.calculate_marketable_limit_price(exit_side, pos.stop_loss)
        sl_id = str(uuid.uuid4())
        sl_order = Order(
            order_id=sl_id,
            tradingsymbol=symbol,
            side=exit_side,
            product="MIS",
            order_type=OrderType.SL_LIMIT,
            quantity=pos.quantity,
            trigger_price=pos.stop_loss,
            limit_price=sl_lim,
            sl_price=pos.stop_loss,
            target_price=pos.target_price,
            is_exit=True,
            strategy_name=pos.strategy_name,
            pair_id=pos.pair_id,
            confidence=pos.confidence,
            confidence_breakdown=pos.confidence_breakdown,
            parent_order_id=pos.entry_order_id,
            trade_group_id=pos.entry_order_id,
            exit_reason="SL_HIT",
            client_order_tag=f"sl_{sl_id[:12]}",
            status=OrderStatus.PENDING_NEW,
            created_at_ist=now_ist,
        )

        # 2. Target leg (LIMIT -> OPEN / LIMIT PENDING)
        tp_id = str(uuid.uuid4())
        tp_order = Order(
            order_id=tp_id,
            tradingsymbol=symbol,
            side=exit_side,
            product="MIS",
            order_type=OrderType.LIMIT,
            quantity=pos.quantity,
            limit_price=pos.target_price,
            sl_price=pos.stop_loss,
            target_price=pos.target_price,
            is_exit=True,
            strategy_name=pos.strategy_name,
            pair_id=pos.pair_id,
            confidence=pos.confidence,
            confidence_breakdown=pos.confidence_breakdown,
            parent_order_id=pos.entry_order_id,
            trade_group_id=pos.entry_order_id,
            exit_reason="TARGET_HIT",
            client_order_tag=f"tp_{tp_id[:12]}",
            status=OrderStatus.PENDING_NEW,
            created_at_ist=now_ist,
        )

        self.orders[sl_order.order_id] = sl_order
        self.orders[tp_order.order_id] = tp_order
        self._oco_legs[symbol] = {"sl_order_id": sl_order.order_id, "tp_order_id": tp_order.order_id}
        pos.sl_order_id = sl_order.order_id
        pos.tp_order_id = tp_order.order_id

        is_live_broker = not isinstance(self.broker, PaperBroker)
        placed_sl: Optional[Order] = None
        placed_tp: Optional[Order] = None
        try:
            if is_live_broker:
                self._check_rate_limit()
            placed_sl = await self.broker.submit_order(sl_order)
        except Exception as e:
            logger.error(f"[OCO] Failed to place SL exit leg for {symbol}: {e}")

        try:
            if is_live_broker:
                self._check_rate_limit()
            placed_tp = await self.broker.submit_order(tp_order)
        except Exception as e:
            logger.error(f"[OCO] Failed to place Target exit leg for {symbol}: {e}")

        self._notify_state_change()
        return {"sl_order": placed_sl, "tp_order": placed_tp}

    async def sync_oco_exit_legs(self, symbol: str) -> None:
        """Synchronizes resting SL and TP OCO child orders when position SL, TP, or quantity changes."""
        pos = self.open_positions.get(symbol)
        if pos is None:
            return
        legs = self._oco_legs.get(symbol, {})
        exit_side = Side.SELL if pos.side == Side.BUY else Side.BUY
        sl_oid = legs.get("sl_order_id") or pos.sl_order_id
        tp_oid = legs.get("tp_order_id") or pos.tp_order_id

        if sl_oid and sl_oid in self.orders:
            sl_ord = self.orders[sl_oid]
            if sl_ord.status in (OrderStatus.OPEN, OrderStatus.TRIGGER_PENDING, OrderStatus.PENDING_NEW):
                new_sl_lim = self.calculate_marketable_limit_price(exit_side, pos.stop_loss)
                if hasattr(self.broker, "modify_order"):
                    await self.broker.modify_order(
                        sl_oid,
                        trigger_price=pos.stop_loss,
                        limit_price=new_sl_lim,
                        quantity=pos.quantity,
                    )
                else:
                    sl_ord.trigger_price = round(pos.stop_loss, 2)
                    sl_ord.sl_price = round(pos.stop_loss, 2)
                    sl_ord.limit_price = new_sl_lim
                    sl_ord.quantity = pos.quantity
                    await self.bus.publish(OrderUpdateEvent(order=sl_ord))
                self._persist_order_to_redis(sl_ord)

        if tp_oid and tp_oid in self.orders:
            tp_ord = self.orders[tp_oid]
            if tp_ord.status in (OrderStatus.OPEN, OrderStatus.TRIGGER_PENDING, OrderStatus.PENDING_NEW):
                if hasattr(self.broker, "modify_order"):
                    await self.broker.modify_order(
                        tp_oid,
                        limit_price=pos.target_price,
                        quantity=pos.quantity,
                    )
                else:
                    tp_ord.limit_price = round(pos.target_price, 2)
                    tp_ord.target_price = round(pos.target_price, 2)
                    tp_ord.quantity = pos.quantity
                    await self.bus.publish(OrderUpdateEvent(order=tp_ord))
                self._persist_order_to_redis(tp_ord)

        self._notify_state_change()

    async def modify_order(
        self,
        order_id: str,
        trigger_price: Optional[float] = None,
        limit_price: Optional[float] = None,
        enforce_m06: bool = False,
    ) -> Optional[Order]:
        """Modifies a pending SL/TP/LIMIT order price and keeps the attached Position bracket in sync."""
        ord_obj = self.orders.get(order_id)
        if ord_obj is None:
            return None
        if ord_obj.status not in (OrderStatus.OPEN, OrderStatus.TRIGGER_PENDING, OrderStatus.PENDING_NEW):
            return ord_obj

        sym = ord_obj.tradingsymbol
        new_trig = round(float(trigger_price), 2) if trigger_price and trigger_price > 0 else ord_obj.trigger_price
        new_lim = round(float(limit_price), 2) if limit_price and limit_price > 0 else ord_obj.limit_price

        if enforce_m06:
            pos_chk = self.open_positions.get(sym)
            is_sl_chk = ord_obj.order_type == OrderType.SL_LIMIT or (ord_obj.client_order_tag or "").startswith("sl_")
            if pos_chk is not None and is_sl_chk and new_trig is not None:
                if not self._can_tighten_stop_loss(pos_chk, new_trig, current_ltp=pos_chk.ltp):
                    return ord_obj

        if hasattr(self.broker, "modify_order"):
            updated = await self.broker.modify_order(order_id, trigger_price=new_trig, limit_price=new_lim)
            if updated is not None:
                ord_obj = updated
        else:
            kite = getattr(self.broker, "kite", None)
            if kite is not None and ord_obj.broker_order_id:
                try:
                    kite.modify_order(
                        variety="regular",
                        order_id=ord_obj.broker_order_id,
                        trigger_price=new_trig,
                        price=new_lim,
                    )
                except Exception as exc:
                    logger.warning(f"[MODIFY ORDER] Kite modify warning for {order_id}: {exc}")
            ord_obj.trigger_price = new_trig
            ord_obj.limit_price = new_lim
            await self.bus.publish(OrderUpdateEvent(order=ord_obj))

        pos = self.open_positions.get(sym)
        if pos is not None:
            is_sl = ord_obj.order_type == OrderType.SL_LIMIT or (ord_obj.client_order_tag or "").startswith("sl_")
            if is_sl and new_trig is not None:
                if (not enforce_m06) or self._can_tighten_stop_loss(pos, new_trig, current_ltp=pos.ltp):
                    pos.stop_loss = new_trig
                    self._bracket_sl[sym] = new_trig
                    ord_obj.sl_price = new_trig
                else:
                    return ord_obj
            elif new_lim is not None and (ord_obj.is_exit or (ord_obj.client_order_tag or "").startswith("tp_")):
                pos.target_price = new_lim
                self._bracket_tp[sym] = new_lim
                ord_obj.target_price = new_lim

        self.orders[order_id] = ord_obj
        self._persist_order_to_redis(ord_obj)
        self._notify_state_change()
        return ord_obj

    async def cancel_pending_exit_orders(
        self,
        symbol: str,
        exclude_order_id: Optional[str] = None,
    ) -> List[Order]:
        """
        Strict OCO cleanup: Cancels all pending OPEN / TRIGGER_PENDING / PENDING_NEW
        exit orders for `symbol` (excluding `exclude_order_id`) so zero orphan legs remain.
        """
        cancelled: List[Order] = []
        pending_statuses = {OrderStatus.OPEN, OrderStatus.TRIGGER_PENDING, OrderStatus.PENDING_NEW}

        # Collect candidate order IDs from tracked OCO legs + full orders book
        candidate_ids: set[str] = set()
        legs = self._oco_legs.get(symbol, {})
        for leg_id in legs.values():
            if leg_id and leg_id != exclude_order_id:
                candidate_ids.add(leg_id)

        for oid, ord_obj in list(self.orders.items()):
            if (
                ord_obj.tradingsymbol == symbol
                and oid != exclude_order_id
                and ord_obj.status in pending_statuses
                and (ord_obj.is_exit or ord_obj.order_type == OrderType.SL_LIMIT or oid in candidate_ids)
            ):
                candidate_ids.add(oid)

        for oid in candidate_ids:
            ord_obj = self.orders.get(oid)
            if ord_obj is None or ord_obj.status not in pending_statuses:
                continue
            try:
                res = await self.broker.cancel_order(oid)
                cancel_ts = getattr(res, "cancelled_at_ist", None) or getattr(ord_obj, "cancelled_at_ist", None) or datetime.now(IST_TZ)
                ord_obj.status = OrderStatus.CANCELLED
                ord_obj.cancelled_at_ist = cancel_ts
                ord_obj.updated_at_ist = cancel_ts
                self._persist_order_to_redis(ord_obj)
                cancelled.append(ord_obj)
                logger.info(f"[OCO CANCELLED] Paired exit leg {oid} cancelled for {symbol} @ {cancel_ts.strftime('%H:%M:%S')}")
            except Exception as e:
                logger.error(f"[OCO CANCEL ERROR] Failed cancelling exit leg {oid} for {symbol}: {e}")

        if symbol in self._oco_legs and exclude_order_id is not None:
            self._oco_legs.pop(symbol, None)
        elif exclude_order_id is None:
            self._oco_legs.pop(symbol, None)

        if cancelled:
            self._notify_state_change()
        return cancelled

    async def exit_position(
        self,
        symbol: str,
        reason: str,
        tick: Optional[Tick] = None,
    ) -> Optional[Order]:
        """
        Cancels any pending OCO exit legs first and submits an immediate marketable
        limit order to close an open position. Prevents duplicate exit orders.
        """
        if symbol not in self.open_positions:
            logger.debug(f"Exit skipped for {symbol}: Position not open")
            return None

        pos = self.open_positions[symbol]
        from config.settings import settings as _cfg_settings
        _hc_raw = float(getattr(_cfg_settings, "high_confidence_threshold", 0.80))
        _hc_thresh = _hc_raw / 100.0 if _hc_raw > 1.0 else _hc_raw
        reason_upper = (reason or "").upper()
        if (
            ("PROFIT_LOCK" in reason_upper or "EARLY_TREND" in reason_upper)
            and pos.confidence is not None
            and float(pos.confidence) >= _hc_thresh
        ):
            logger.info(
                f"[HIGH CONVICTION EXEMPT] Skipped {reason} exit on {symbol} "
                f"(Conf={float(pos.confidence) * 100:.0f}% >= {_hc_thresh * 100:.0f}%): OCO SL/TP remains active"
            )
            return None

        # Never trigger individual PROFIT_LOCK exits on tiny moves (< +1R net or net loss after MIS charges)
        if "PROFIT_LOCK" in reason_upper and "FLOOR_REACHED" not in reason_upper:
            check_px = float(tick.ltp if tick is not None else pos.ltp)
            orig_sl_px = float(pos.initial_sl_price or self._initial_sl.get(symbol) or pos.stop_loss)
            one_r_inr = abs(float(pos.average_entry_price) - orig_sl_px) * int(pos.quantity)
            try:
                est_net = calculate_mis_net_pnl(
                    entry_price=float(pos.average_entry_price),
                    exit_price=check_px,
                    quantity=int(pos.quantity),
                    side=pos.side,
                ).net_pnl
            except Exception:
                dir_sign = 1.0 if pos.side == Side.BUY else -1.0
                est_net = (check_px - float(pos.average_entry_price)) * int(pos.quantity) * dir_sign
            if est_net <= 0 or (one_r_inr > 0 and est_net < one_r_inr):
                logger.info(
                    f"[PROFIT_LOCK BLOCKED] {symbol}: Net unrealized Rs.{est_net:.2f} "
                    f"< +1R target Rs.{one_r_inr:.2f} after MIS charges"
                )
                return None

        if symbol in self._exiting_symbols:
            logger.debug(f"Exit already in progress for {symbol}")
            return None

        self._exiting_symbols.add(symbol)

        # 1. Cancel any paired pending OCO SL/Target legs before squaring off
        await self.cancel_pending_exit_orders(symbol)

        # Determine exit side
        exit_side = Side.SELL if pos.side == Side.BUY else Side.BUY

        # Rate limiter check
        self._check_rate_limit()

        ref_price = tick.ltp if tick is not None else pos.ltp
        limit_price = self.calculate_marketable_limit_price(exit_side, ref_price)

        exit_code = normalize_exit_reason(
            reason, breakeven_advanced=self._breakeven_advanced.get(symbol, False)
        )

        now_ist = (tick.timestamp_ist if tick is not None else None) or datetime.now(IST_TZ)
        exit_oid = str(uuid.uuid4())
        exit_order = Order(
            order_id=exit_oid,
            signal_id=None,
            tradingsymbol=symbol,
            side=exit_side,
            product="MIS",
            order_type=OrderType.LIMIT,
            quantity=pos.quantity,
            limit_price=limit_price,
            sl_price=pos.stop_loss,
            target_price=pos.target_price,
            is_exit=True,
            strategy_name=pos.strategy_name,
            pair_id=pos.pair_id,
            confidence=pos.confidence,
            confidence_breakdown=pos.confidence_breakdown,
            parent_order_id=pos.entry_order_id,
            trade_group_id=pos.entry_order_id,
            client_order_tag=f"ex_{exit_oid[:12]}",
            status=OrderStatus.PENDING_NEW,
            exit_reason=exit_code,
            created_at_ist=now_ist,
        )

        self.orders[exit_order.order_id] = exit_order
        self._persist_order_to_redis(exit_order)
        self._notify_state_change()
        logger.info(
            f"[EXIT ORDER PLACED] {symbol} {exit_side.value} x {exit_order.quantity} @ Rs.{limit_price:.2f} "
            f"(Reason: {exit_code})"
        )

        try:
            executed_order = await self.broker.submit_order(exit_order)
            if executed_order is not None and getattr(executed_order, "exit_reason", None) is None:
                executed_order.exit_reason = exit_code
            if pos.pair_id and pos.pair_id not in self._exiting_pairs:
                self._exiting_pairs.add(pos.pair_id)
                try:
                    paired_syms = [
                        other_sym
                        for other_sym, other_pos in list(self.open_positions.items())
                        if other_sym != symbol and getattr(other_pos, "pair_id", None) == pos.pair_id
                    ]
                    for other_sym in paired_syms:
                        await self.exit_position(other_sym, reason=reason, tick=None)
                finally:
                    self._exiting_pairs.discard(pos.pair_id)
            return executed_order
        except Exception as e:
            self._exiting_symbols.discard(symbol)
            if exit_order.status != OrderStatus.REJECTED:
                await self._record_rejection(exit_order, str(e))
            return exit_order

    async def flatten_all_positions(self, reason: str = "FLATTEN_ALL") -> List[Order]:
        """
        Liquidates all active open positions immediately (emergency circuit breaker, FLATTEN ALL, or 15:10 IST):
        1. Cancels all pending OPEN / TRIGGER PENDING exit orders across all symbols first.
        2. Squares off all active positions at current LTP with normalized FLATTEN_ALL / EOD_SQUARE_OFF reason.
        """
        logger.warning(f"[FLATTEN ALL] Triggered: {reason} on {len(self.open_positions)} active positions")
        flatten_orders: List[Order] = []

        from config.settings import settings as _cfg_settings
        _hc_raw = float(getattr(_cfg_settings, "high_confidence_threshold", 0.80))
        _hc_thresh = _hc_raw / 100.0 if _hc_raw > 1.0 else _hc_raw
        is_profit_lock_flatten = "PROFIT_LOCK" in reason.upper()
        exempt_syms = {
            sym
            for sym, p in self.open_positions.items()
            if is_profit_lock_flatten and p.confidence is not None and p.confidence >= _hc_thresh
        }

        # 1. Cancel open / trigger pending orders for non-exempt symbols so zero orphan legs remain
        pending_statuses = {OrderStatus.OPEN, OrderStatus.TRIGGER_PENDING, OrderStatus.PENDING_NEW}
        all_pending_syms = {
            ord_obj.tradingsymbol
            for ord_obj in self.orders.values()
            if ord_obj.status in pending_statuses and ord_obj.tradingsymbol not in exempt_syms
        }
        for sym in (all_pending_syms | set(self._oco_legs.keys())) - exempt_syms:
            await self.cancel_pending_exit_orders(sym)

        # Also cancel any remaining non-exit pending orders (except exempt HIGH-confidence symbols)
        for oid, ord_obj in list(self.orders.items()):
            if ord_obj.status in pending_statuses and ord_obj.tradingsymbol not in exempt_syms:
                try:
                    await self.broker.cancel_order(oid)
                    cancel_ts = datetime.now(IST_TZ)
                    ord_obj.status = OrderStatus.CANCELLED
                    ord_obj.cancelled_at_ist = ord_obj.cancelled_at_ist or cancel_ts
                    ord_obj.updated_at_ist = cancel_ts
                    self._persist_order_to_redis(ord_obj)
                except Exception as e:
                    logger.debug(f"[FLATTEN ALL] Cancel pending order {oid}: {e}")

        # 2. Square off non-exempt active positions at current LTP
        norm_reason = normalize_exit_reason(reason) if ("1510" in reason.upper() or "EOD" in reason.upper() or "SQUARE_OFF" in reason.upper()) else "FLATTEN_ALL"
        symbols_to_flatten = [
            sym
            for sym in list(self.open_positions.keys())
            if sym not in exempt_syms
        ]
        for sym in symbols_to_flatten:
            try:
                tick = self._latest_ticks.get(sym)
                order = await self.exit_position(sym, reason=norm_reason, tick=tick)
                if order is not None:
                    flatten_orders.append(order)
            except Exception as e:
                logger.error(f"Failed to flatten position for {sym}: {e}")

        return flatten_orders

    async def on_order_update(self, event: OrderUpdateEvent) -> None:
        """
        Lifecycle state machine listener for OrderUpdateEvent.
        Handles fill transitions, price sanity checks, OCO opposite-leg cancellation,
        immutable ClosedTrade recording BEFORE deleting open position, and PnL sync.
        """
        order = event.order
        broker_orders = getattr(self.broker, "orders", None)
        if (
            order.order_id not in self.orders
            and isinstance(broker_orders, dict)
            and order.order_id not in broker_orders
        ):
            # Ignore OrderUpdateEvents emitted by another broker/engine sharing the same EventBus
            return

        self.orders[order.order_id] = order
        self._persist_order_to_redis(order)
        sym = order.tradingsymbol

        if order.status == OrderStatus.FILLED:
            exec_ts = order.executed_at_ist or datetime.now(IST_TZ)
            order.executed_at_ist = exec_ts
            order.updated_at_ist = exec_ts
            fill_price = float(order.average_fill_price or order.limit_price or 0.0)

            # Enforce fill price sanity guard (>5% deviation check)
            if fill_price > 0:
                sanity_err = self._validate_price_sanity(sym, fill_price)
                if sanity_err:
                    await self._record_rejection(order, sanity_err)
                    self._exiting_symbols.discard(sym)
                    return

            # 1. Entry order fill: Create Position (ignore exit orders when position already closed)
            if sym not in self.open_positions and not order.is_exit:
                sl = order.sl_price or self._bracket_sl.get(sym, round(fill_price * 0.99, 2))
                init_sl = order.sl_price or self._initial_sl.get(sym) or sl
                self._initial_sl[sym] = init_sl
                tp = order.target_price or self._bracket_tp.get(sym, round(fill_price * 1.02, 2))
                init_tp = order.target_price or self._initial_tp.get(sym) or tp
                self._initial_tp[sym] = init_tp
                entry_ts = order.created_at_ist or datetime.now(IST_TZ)

                self._entry_times[sym] = entry_ts
                self._entry_order_ids[sym] = order.order_id
                if order.trade_group_id is None:
                    order.trade_group_id = order.order_id

                pos = Position(
                    tradingsymbol=sym,
                    side=order.side,
                    quantity=order.filled_quantity,
                    average_entry_price=fill_price,
                    ltp=fill_price,
                    unrealized_pnl=0.0,
                    realized_pnl=0.0,
                    stop_loss=sl,
                    initial_sl_price=init_sl,
                    target_price=tp,
                    original_target_price=init_tp,
                    entry_time=entry_ts,
                    entry_order_id=order.order_id,
                    strategy_name=order.strategy_name or self._entry_strategies.get(sym),
                    pair_id=order.pair_id,
                    confidence=order.confidence if order.confidence is not None else self._entry_confidence.get(sym),
                    confidence_breakdown=order.confidence_breakdown or self._entry_confidence_breakdown.get(sym),
                    entry_confidence=(
                        order.entry_confidence
                        if order.entry_confidence is not None
                        else (order.confidence if order.confidence is not None else self._entry_confidence.get(sym))
                    ),
                    entry_confidence_breakdown=(
                        order.entry_confidence_breakdown
                        or order.confidence_breakdown
                        or self._entry_confidence_breakdown.get(sym)
                    ),
                )
                self.open_positions[sym] = pos
                if self.risk_gatekeeper is not None:
                    self.risk_gatekeeper.register_position(pos)

                logger.info(
                    f"[STATE MACHINE] Position opened: {sym} {pos.side.value} x {pos.quantity} "
                    f"@ Rs.{pos.average_entry_price:.2f} (SL={sl:.2f}, TP={tp:.2f})"
                )

                # In both PAPER and LIVE modes (or explicit OCO mode), place paired SL + Target resting exit legs
                is_live_broker = not isinstance(self.broker, PaperBroker)
                if is_live_broker or self.enable_oco_brackets:
                    await self.place_oco_exit_legs(sym)

                self._notify_state_change()

            # 2. Exit order fill: Capture immutable ClosedTrade BEFORE modifying or closing Position
            elif sym in self.open_positions:
                pos = self.open_positions[sym]
                is_exit = (pos.side == Side.BUY and order.side == Side.SELL) or (
                    pos.side == Side.SELL and order.side == Side.BUY
                )
                if is_exit:
                    exit_price = float(order.average_fill_price or order.limit_price or pos.ltp)
                    filled_qty = int(order.filled_quantity or pos.quantity)
                    is_partial_leg = (
                        order.exit_reason == "PARTIAL_BOOK_1R" and filled_qty < pos.quantity
                    )

                    # Deduct exact Zerodha statutory charges
                    if hasattr(self.broker, "record_completed_trade"):
                        breakdown = self.broker.record_completed_trade(
                            entry_price=pos.average_entry_price,
                            exit_price=exit_price,
                            quantity=filled_qty,
                            side=pos.side,
                        )
                        realized_pnl = breakdown.net_pnl
                    else:
                        gross = (
                            (exit_price - pos.average_entry_price) * filled_qty
                            if pos.side == Side.BUY
                            else (pos.average_entry_price - exit_price) * filled_qty
                        )
                        realized_pnl = round(gross, 2)

                    pnl_pct = 0.0
                    if pos.average_entry_price > 0:
                        direction = 1.0 if pos.side == Side.BUY else -1.0
                        pnl_pct = round(
                            ((exit_price - pos.average_entry_price) / pos.average_entry_price) * 100.0 * direction,
                            2,
                        )

                    norm_exit_reason = normalize_exit_reason(
                        order.exit_reason,
                        breakeven_advanced=self._breakeven_advanced.get(sym, False),
                        realized_pnl=realized_pnl,
                    )
                    order.exit_reason = norm_exit_reason
                    if order.parent_order_id is None and pos.entry_order_id:
                        order.parent_order_id = pos.entry_order_id
                    if order.trade_group_id is None and pos.entry_order_id:
                        order.trade_group_id = pos.entry_order_id

                    exit_ts = order.executed_at_ist or datetime.now(IST_TZ)
                    entry_ts = pos.entry_time or self._entry_times.get(sym) or order.created_at_ist or exit_ts

                    resolved_strategy = (
                        pos.strategy_name
                        or order.strategy_name
                        or self._entry_strategies.get(sym)
                    )
                    resolved_conf = pos.confidence if pos.confidence is not None else order.confidence
                    resolved_breakdown = pos.confidence_breakdown or order.confidence_breakdown
                    resolved_entry_conf = (
                        pos.entry_confidence
                        if pos.entry_confidence is not None
                        else (order.entry_confidence if order.entry_confidence is not None else resolved_conf)
                    )
                    resolved_entry_bd = (
                        pos.entry_confidence_breakdown
                        or order.entry_confidence_breakdown
                        or resolved_breakdown
                    )
                    # Capture IMMUTABLE snapshot BEFORE modifying/deleting open position (preserving original initial_sl_price)
                    original_sl = pos.initial_sl_price or self._initial_sl.get(sym) or pos.stop_loss
                    closed_record = ClosedTrade(
                        order_id=order.order_id,
                        symbol=sym,
                        product=order.product or "MIS",
                        side=pos.side,
                        filled_qty=filled_qty,
                        entry_price=round(pos.average_entry_price, 2),
                        sl_price=round(original_sl, 2),
                        target_price=round(pos.target_price, 2),
                        actual_exit_price=round(exit_price, 2),
                        realized_pnl=round(realized_pnl, 2),
                        pnl_pct=pnl_pct,
                        exit_reason=norm_exit_reason,
                        strategy_name=resolved_strategy,
                        pair_id=pos.pair_id or order.pair_id,
                        confidence=resolved_conf,
                        confidence_breakdown=resolved_breakdown,
                        entry_confidence=resolved_entry_conf,
                        entry_confidence_breakdown=resolved_entry_bd,
                        is_partial=is_partial_leg,
                        entry_time=entry_ts,
                        exit_time=exit_ts,
                    )
                    self.closed_trades.append(closed_record)
                    self._persist_closed_trade_to_redis(closed_record)

                    if is_partial_leg:
                        # 50% Partial Booking at +1R: reduce remaining qty, preserve/set post-tax breakeven SL, sync OCO legs
                        rem_qty = pos.quantity - filled_qty
                        pos.quantity = rem_qty
                        pos.realized_pnl = round(pos.realized_pnl + realized_pnl, 2)
                        pos.partial_booked = True
                        is_long_pos = pos.side == Side.BUY
                        already_post_tax_be = (
                            (pos.stop_loss > pos.average_entry_price)
                            if is_long_pos
                            else (pos.stop_loss < pos.average_entry_price)
                        )
                        if not already_post_tax_be:
                            try:
                                rt_c = float(
                                    calculate_mis_net_pnl(
                                        entry_price=pos.average_entry_price,
                                        exit_price=exit_price,
                                        quantity=max(1, rem_qty + filled_qty),
                                        side=pos.side,
                                    ).total_charges
                                )
                                c_per_sh = round(rt_c / max(1, rem_qty + filled_qty), 2)
                            except Exception:
                                c_per_sh = 0.0
                            cand_sl = (
                                round(pos.average_entry_price + c_per_sh, 2)
                                if is_long_pos
                                else round(pos.average_entry_price - c_per_sh, 2)
                            )
                            if self._can_tighten_stop_loss(pos, cand_sl, current_ltp=exit_price):
                                pos.stop_loss = cand_sl
                        self._breakeven_advanced[sym] = True
                        self._bracket_sl[sym] = pos.stop_loss
                        dir_sign = 1.0 if is_long_pos else -1.0
                        pos.unrealized_pnl = round(
                            (pos.ltp - pos.average_entry_price) * pos.quantity * dir_sign, 2
                        )
                        if self.risk_gatekeeper is not None:
                            self.risk_gatekeeper.realized_daily_pnl = round(
                                sum(t.realized_pnl for t in self.closed_trades), 2
                            )
                            self._persist_realized_pnl_to_redis(self.risk_gatekeeper.realized_daily_pnl)
                        await self.sync_oco_exit_legs(sym)
                        self._notify_state_change()
                        await self.bus.publish(
                            PositionUpdatedEvent(symbol=sym, position=pos, timestamp_ist=datetime.now(IST_TZ))
                        )
                        logger.info(
                            f"[PARTIAL BOOKING 50%] {sym} booked {filled_qty} shares @ Rs.{exit_price:.2f} "
                            f"(Realized: Rs.{realized_pnl:,.2f}); remaining {pos.quantity} shares SL -> Post-Tax BE Rs.{pos.stop_loss:.2f}"
                        )
                    else:
                        # Full Exit: Immediately cancel opposite paired OCO leg (if any) so zero orphan orders remain
                        await self.cancel_pending_exit_orders(sym, exclude_order_id=order.order_id)

                        pos.realized_pnl = round(pos.realized_pnl + realized_pnl, 2)
                        del self.open_positions[sym]
                        self._exiting_symbols.discard(sym)
                        self._entry_times.pop(sym, None)
                        self._entry_order_ids.pop(sym, None)
                        self._tp_sl_lock_level.pop(sym, None)
                        self._initial_tp.pop(sym, None)

                        # Notify risk gatekeeper and sync cumulative realized PnL
                        if self.risk_gatekeeper is not None:
                            self.risk_gatekeeper.close_position(sym, realized_pnl)
                            self.risk_gatekeeper.realized_daily_pnl = round(
                                sum(t.realized_pnl for t in self.closed_trades), 2
                            )
                            self._persist_realized_pnl_to_redis(self.risk_gatekeeper.realized_daily_pnl)

                        self._last_closed_exit_at[sym] = exit_ts
                        entry_dt_ist = entry_ts.astimezone(IST_TZ) if entry_ts.tzinfo else entry_ts.replace(tzinfo=IST_TZ)
                        self._session_traded_sides[(sym, exit_ts.date())] = pos.side
                        self._session_traded_sides[(sym, entry_dt_ist.date())] = pos.side
                        if realized_pnl < 0:
                            self._last_loss_exit_at[sym] = exit_ts

                        if self.on_trade_closed is not None:
                            try:
                                self.on_trade_closed(closed_record)
                            except Exception as cb_err:
                                logger.debug(f"[ORDER MANAGER] on_trade_closed callback skipped: {cb_err}")

                        self._notify_state_change()

                        logger.info(
                            f"[STATE MACHINE] Position closed [{norm_exit_reason}]: {sym} | Entry: {pos.average_entry_price:.2f} | "
                            f"Exit: {exit_price:.2f} | Net Realized PnL: Rs.{realized_pnl:,.2f}"
                        )

        elif order.status in (OrderStatus.CANCELLED, OrderStatus.REJECTED):
            self._exiting_symbols.discard(sym)
            ts_now = datetime.now(IST_TZ)
            if order.status == OrderStatus.CANCELLED and order.cancelled_at_ist is None:
                order.cancelled_at_ist = ts_now
            if order.updated_at_ist is None:
                order.updated_at_ist = order.cancelled_at_ist or ts_now
            self._persist_order_to_redis(order)
            self._notify_state_change()
            logger.warning(f"[STATE MACHINE] Order {order.order_id} ({sym}) reached {order.status.value}")

    async def execute_partial_booking(
        self,
        symbol: str,
        qty_to_book: int,
        tick: Optional[Tick] = None,
    ) -> Optional[Order]:
        """Books partial 50% profits at +1R without closing remaining runner or cancelling OCO brackets."""
        pos = self.open_positions.get(symbol)
        if pos is None or qty_to_book <= 0 or qty_to_book >= pos.quantity or pos.partial_booked:
            return None
        from config.settings import settings as _cfg_settings
        _hc_raw = float(getattr(_cfg_settings, "high_confidence_threshold", 0.80))
        _hc_thresh = _hc_raw / 100.0 if _hc_raw > 1.0 else _hc_raw
        if pos.confidence is not None and float(pos.confidence) >= _hc_thresh:
            logger.info(
                f"[HIGH CONVICTION EXEMPT] Skipped +1R 50% partial booking on {symbol} "
                f"(Conf={float(pos.confidence) * 100:.0f}% >= {_hc_thresh * 100:.0f}%)"
            )
            return None

        pos.partial_booked = True
        exit_side = Side.SELL if pos.side == Side.BUY else Side.BUY
        self._check_rate_limit()

        ref_price = tick.ltp if tick is not None else pos.ltp
        limit_price = self.calculate_marketable_limit_price(exit_side, ref_price)
        now_ist = datetime.now(IST_TZ)
        oid = str(uuid.uuid4())
        partial_order = Order(
            order_id=oid,
            signal_id=None,
            tradingsymbol=symbol,
            side=exit_side,
            product="MIS",
            order_type=OrderType.LIMIT,
            quantity=qty_to_book,
            limit_price=limit_price,
            sl_price=pos.stop_loss,
            target_price=pos.target_price,
            is_exit=True,
            strategy_name=pos.strategy_name,
            pair_id=pos.pair_id,
            confidence=pos.confidence,
            confidence_breakdown=pos.confidence_breakdown,
            parent_order_id=pos.entry_order_id,
            trade_group_id=pos.entry_order_id,
            client_order_tag=f"pb_{oid[:12]}",
            status=OrderStatus.PENDING_NEW,
            exit_reason="PARTIAL_BOOK_1R",
            created_at_ist=now_ist,
        )

        self.orders[oid] = partial_order
        self._persist_order_to_redis(partial_order)
        try:
            executed = await self.broker.submit_order(partial_order)
            return executed
        except Exception as exc:
            pos.partial_booked = False
            logger.error(f"[PARTIAL BOOKING ERROR] {symbol}: {exc}")
            return None

    async def on_candle_close(self, event: CandleCloseEvent) -> None:
        """Evaluates Profit-Only Active Trade Manager on every 5-minute candle close."""
        candle = event.candle
        if candle.timeframe != Timeframe.M5:
            return
        await self.evaluate_profit_trade_manager(candle)

    async def evaluate_profit_trade_manager(self, candle: Candle) -> Optional[str]:
        """
        Profit-Only Active Trade Manager evaluated on M5 candle closes.
        STRICT RULE: Never alters losing or breakeven open positions.
        1. Unrealized gain >= 50% of distance to TP: steps SL 50% closer to Entry Price.
        2. Price approaches within 15% of TP with RVOL >= 1.5: extends TP by +1.0R and locks SL at original TP.
        """
        from config.settings import settings

        if not getattr(settings, "enable_profit_trade_manager", True):
            return None

        sym = candle.tradingsymbol
        pos = self.open_positions.get(sym)
        if pos is None:
            return None
        _hc_raw = float(getattr(settings, "high_confidence_threshold", 0.80))
        _hc_thresh = _hc_raw / 100.0 if _hc_raw > 1.0 else _hc_raw
        if pos.confidence is not None and float(pos.confidence) >= _hc_thresh:
            return None

        entry = float(pos.average_entry_price)
        orig_sl = float(pos.initial_sl_price or self._initial_sl.get(sym) or pos.stop_loss)
        orig_tp = float(pos.original_target_price or self._initial_tp.get(sym) or pos.target_price)
        risk_r = float(self._initial_risk.get(sym) or abs(entry - orig_sl))
        if risk_r <= 0.0:
            risk_r = max(0.5, abs(entry - orig_sl))

        is_long = pos.side == Side.BUY
        price = float(candle.close)
        gain = (price - entry) if is_long else (entry - price)
        live_unrealized = round(gain * pos.quantity, 2)
        tp_dist = (orig_tp - entry) if is_long else (entry - orig_tp)

        # STRICT PROFIT-ONLY GUARD: never alter losing or flat positions
        if pos.unrealized_pnl < 0 or live_unrealized <= 0 or gain <= 0 or tp_dist <= 0:
            return None

        progress = gain / tp_dist
        action_taken: Optional[str] = None
        legs_changed = False

        # Rule 1: >= 50% of distance to TP -> step SL 50% closer to Entry Price
        if progress >= 0.50 and not pos.halfway_sl_stepped:
            halfway_sl = round((orig_sl + entry) / 2.0, 2)
            improved = (halfway_sl > pos.stop_loss) if is_long else (halfway_sl < pos.stop_loss)
            if improved and self._can_tighten_stop_loss(
                pos,
                halfway_sl,
                current_ltp=price,
                effective_mtm=pos.unrealized_pnl if pos.unrealized_pnl != 0 else live_unrealized,
            ):
                pos.stop_loss = halfway_sl
                self._bracket_sl[sym] = halfway_sl
                legs_changed = True
                action_taken = "HALFWAY_SL_STEPPED"
                logger.info(
                    f"[PROFIT MANAGER] {sym} reached {progress * 100:.0f}% to TP; "
                    f"SL stepped 50% closer to Entry -> Rs.{pos.stop_loss:.2f}"
                )
            pos.halfway_sl_stepped = True

        # Rule 2: Within 15% of TP (or CPR breakout on NIFTY50_SCALP) -> extend TP +1.0R and hold winner
        is_scalp = pos.strategy_name == "NIFTY50_SCALP"
        cpr_breakout = False
        if is_scalp and self.candle_aggregator is not None and hasattr(self.candle_aggregator, "get_daily_cpr"):
            cpr = self.candle_aggregator.get_daily_cpr(sym)
            if isinstance(cpr, dict) and cpr.get("tc") is not None and cpr.get("bc") is not None:
                cpr_breakout = (price > float(cpr["tc"])) if is_long else (price < float(cpr["bc"]))

        allow_runner_extension = (progress >= 0.85 and float(candle.rvol or 0.0) >= 1.5) or (
            is_scalp and (cpr_breakout or progress >= 0.85)
        )
        if allow_runner_extension and not pos.profit_locked_at_tp:
            extended_tp = round(orig_tp + risk_r, 2) if is_long else round(orig_tp - risk_r, 2)
            pos.target_price = extended_tp
            self._bracket_tp[sym] = extended_tp

            # Guard against instant self-stop-out when close is 85%-99% of orig_tp:
            # lock at orig_tp immediately if price >= orig_tp, otherwise lock at 75% gain now & snap to orig_tp once crossed.
            at_or_past_orig_tp = (price >= orig_tp) if is_long else (price <= orig_tp)
            if at_or_past_orig_tp:
                safe_sl = round(orig_tp, 2)
            else:
                safe_sl = round(entry + 0.75 * tp_dist, 2) if is_long else round(entry - 0.75 * tp_dist, 2)
                self._tp_sl_lock_level[sym] = round(orig_tp, 2)

            if (
                ((safe_sl > pos.stop_loss) if is_long else (safe_sl < pos.stop_loss))
                and self._can_tighten_stop_loss(
                    pos,
                    safe_sl,
                    current_ltp=price,
                    effective_mtm=pos.unrealized_pnl if pos.unrealized_pnl != 0 else live_unrealized,
                )
            ):
                pos.stop_loss = safe_sl
                self._bracket_sl[sym] = safe_sl
            pos.profit_locked_at_tp = True
            legs_changed = True
            action_taken = "TP_EXTENDED_SL_LOCKED"
            logger.info(
                f"[PROFIT MANAGER RUNNER] {sym} within 15% of TP with RVOL={candle.rvol:.2f} -> "
                f"TP extended +1.0R to Rs.{pos.target_price:.2f}, SL locked at Rs.{pos.stop_loss:.2f}"
            )

        if legs_changed:
            await self.sync_oco_exit_legs(sym)
            self._notify_state_change()
            await self.bus.publish(
                PositionUpdatedEvent(symbol=sym, position=pos, timestamp_ist=candle.timestamp_ist)
            )
        return action_taken

    async def on_tick(self, event: TickEvent) -> None:
        """
        Consumes live ticks to monitor bracket orders, 1R breakeven advance,
        50% partial profit booking, and hard SL / TP exits.
        """
        from config.settings import settings

        tick = event.tick
        sym = tick.tradingsymbol
        self._latest_ticks[sym] = tick

        if sym not in self.open_positions:
            return

        pos = self.open_positions[sym]
        pos.ltp = tick.ltp
        is_long = pos.side == Side.BUY
        dir_sign = 1.0 if is_long else -1.0
        pos.unrealized_pnl = round((tick.ltp - pos.average_entry_price) * pos.quantity * dir_sign, 2)

        init_sl = self._initial_sl.get(sym, pos.stop_loss)
        initial_r = self._initial_risk.get(sym, max(0.5, abs(pos.average_entry_price - init_sl)))
        sl_changed = False

        # Snap SL to original TP once extended runner crosses original TP
        pending_lock = self._tp_sl_lock_level.get(sym)
        if pending_lock is not None:
            crossed = (tick.ltp >= pending_lock) if is_long else (tick.ltp <= pending_lock)
            if (
                crossed
                and ((pending_lock > pos.stop_loss) if is_long else (pending_lock < pos.stop_loss))
                and self._can_tighten_stop_loss(pos, pending_lock, current_ltp=tick.ltp)
            ):
                pos.stop_loss = pending_lock
                self._bracket_sl[sym] = pending_lock
                self._tp_sl_lock_level.pop(sym, None)
                sl_changed = True

        _hc_raw = float(getattr(settings, "high_confidence_threshold", 0.80))
        _hc_thresh = _hc_raw / 100.0 if _hc_raw > 1.0 else _hc_raw
        # Tick-level Profit-Only halfway SL trailing for STD NIFTY50_SCALP (<high_confidence_threshold)
        if (
            pos.strategy_name == "NIFTY50_SCALP"
            and getattr(settings, "enable_profit_trade_manager", True)
            and not pos.halfway_sl_stepped
            and pos.unrealized_pnl > 0
            and not (pos.confidence is not None and float(pos.confidence) >= _hc_thresh)
        ):
            orig_tp = float(pos.original_target_price or self._initial_tp.get(sym) or pos.target_price)
            tp_dist = (orig_tp - pos.average_entry_price) if is_long else (pos.average_entry_price - orig_tp)
            gain = (tick.ltp - pos.average_entry_price) * dir_sign
            if gain > 0 and tp_dist > 0 and (gain / tp_dist) >= 0.50:
                halfway_sl = round((init_sl + pos.average_entry_price) / 2.0, 2)
                improved = (halfway_sl > pos.stop_loss) if is_long else (halfway_sl < pos.stop_loss)
                if improved and self._can_tighten_stop_loss(pos, halfway_sl, current_ltp=tick.ltp):
                    pos.stop_loss = halfway_sl
                    self._bracket_sl[sym] = halfway_sl
                    sl_changed = True
                pos.halfway_sl_stepped = True

        # 1. Check +1R Net Profit Milestone (after estimated MIS round-trip charges) -> 50% Partial Booking & Post-Tax Breakeven
        try:
            rt_breakdown = calculate_mis_net_pnl(
                entry_price=pos.average_entry_price,
                exit_price=tick.ltp,
                quantity=pos.quantity,
                side=pos.side,
            )
            rt_charges = float(rt_breakdown.total_charges)
            net_unrealized = float(rt_breakdown.net_pnl)
        except Exception:
            rt_charges = 0.0
            net_unrealized = pos.unrealized_pnl

        one_r_total = initial_r * pos.quantity
        hit_1r_net = net_unrealized >= one_r_total and net_unrealized > 0
        charges_per_share = round(rt_charges / max(1, pos.quantity), 2)
        post_tax_breakeven = (
            round(pos.average_entry_price + charges_per_share, 2)
            if is_long
            else round(pos.average_entry_price - charges_per_share, 2)
        )

        # HIGH confidence (80%-100%) lets 100% of shares ride to Target (no +1R 50% partial booking);
        # STD confidence (50%-79%) books 50% at +1R net and moves SL to post-tax breakeven.
        is_high_confidence = pos.confidence is not None and float(pos.confidence) >= _hc_thresh
        if hit_1r_net:
            if not self._breakeven_advanced.get(sym, False):
                improved_be = (
                    (post_tax_breakeven > pos.stop_loss)
                    if is_long
                    else (post_tax_breakeven < pos.stop_loss)
                )
                if improved_be and self._can_tighten_stop_loss(pos, post_tax_breakeven, current_ltp=tick.ltp):
                    pos.stop_loss = post_tax_breakeven
                    self._breakeven_advanced[sym] = True
                    self._bracket_sl[sym] = pos.stop_loss
                    sl_changed = True
                    logger.info(
                        f"[1R POST-TAX BREAKEVEN] {sym} {pos.side.value} cleared +1R net (LTP={tick.ltp:.2f}). "
                        f"SL moved to post-tax breakeven: Rs.{pos.stop_loss:.2f} (charges/sh Rs.{charges_per_share:.2f})"
                    )

            if (
                (
                    self._explicit_enable_partial_booking
                    if self._explicit_enable_partial_booking is not None
                    else getattr(settings, "enable_partial_booking", True)
                )
                and not is_high_confidence
                and not pos.partial_booked
                and pos.quantity >= 2
            ):
                if sym not in self._exiting_symbols:
                    qty_to_book = pos.quantity // 2
                    await self.execute_partial_booking(sym, qty_to_book, tick=tick)
                    if sym not in self.open_positions:
                        return
                    sl_changed = False  # Already synced on partial fill

        if sl_changed:
            await self.sync_oco_exit_legs(sym)
            self._notify_state_change()
            await self.bus.publish(
                PositionUpdatedEvent(symbol=sym, position=pos, timestamp_ist=tick.timestamp_ist)
            )

        # 1b. Combined Pair Trading Target / Stop-Loss Check (atomic closeout of both legs)
        if pos.pair_id and sym not in self._exiting_symbols:
            pair_legs = [
                p for p in self.open_positions.values() if getattr(p, "pair_id", None) == pos.pair_id
            ]
            if len(pair_legs) >= 2:
                combined_pnl = sum(
                    (float(p.ltp) - float(p.average_entry_price)) * int(p.quantity) * (1.0 if p.side == Side.BUY else -1.0)
                    for p in pair_legs
                )
                combined_notional = sum(float(p.average_entry_price) * int(p.quantity) for p in pair_legs)
                if combined_notional > 0:
                    from config.settings import settings as _cfg_settings
                    pair_tp_pct = float(getattr(_cfg_settings, "pair_profit_target_pct", 1.5) or 1.5)
                    pair_sl_pct = float(getattr(_cfg_settings, "pair_stop_loss_pct", 1.0) or 1.0)
                    if combined_pnl >= combined_notional * (pair_tp_pct / 100.0):
                        logger.info(
                            f"[PAIR TARGET HIT] {pos.pair_id}: Combined PnL +Rs.{combined_pnl:.2f} >= {pair_tp_pct}%"
                        )
                        await self.exit_position(sym, reason="PAIR_TARGET_HIT", tick=tick)
                        return
                    if combined_pnl <= -combined_notional * (pair_sl_pct / 100.0):
                        logger.warning(
                            f"[PAIR SL HIT] {pos.pair_id}: Combined PnL Rs.{combined_pnl:.2f} <= -{pair_sl_pct}%"
                        )
                        await self.exit_position(sym, reason="PAIR_SL_HIT", tick=tick)
                        return

        # 2. Check Hard Stop Loss Trigger
        hit_sl = (tick.ltp <= pos.stop_loss) if is_long else (tick.ltp >= pos.stop_loss)
        if hit_sl:
            logger.warning(
                f"[STOP LOSS TRIGGERED] {sym} {pos.side.value} hit SL: LTP Rs.{tick.ltp:.2f} vs SL Rs.{pos.stop_loss:.2f}"
            )
            await self.exit_position(sym, reason="SL_HIT", tick=tick)
            return

        # 3. Check Take Profit Target Trigger
        hit_tp = (tick.ltp >= pos.target_price) if is_long else (tick.ltp <= pos.target_price)
        if hit_tp:
            logger.info(
                f"[TARGET TRIGGERED] {sym} {pos.side.value} hit Target: LTP Rs.{tick.ltp:.2f} vs TP Rs.{pos.target_price:.2f}"
            )
            await self.exit_position(sym, reason="TARGET_HIT", tick=tick)
            return

    async def update_position_confidence(
        self,
        symbol: str,
        confidence: float,
        breakdown: Optional[Dict[str, Any]],
        timestamp_ist: Optional[datetime] = None,
    ) -> bool:
        """
        Updates an open position's live dynamic confidence score & breakdown,
        syncs linked entry/active orders so Open/Executed/P&L tabs reflect it,
        and emits PositionUpdatedEvent for real-time WebSocket broadcast.
        """
        pos = self.open_positions.get(symbol)
        if pos is None:
            return False

        new_conf = round(float(confidence), 2)
        if pos.confidence == new_conf and pos.confidence_breakdown == breakdown:
            return False

        pos.confidence = new_conf
        pos.confidence_breakdown = dict(breakdown) if breakdown is not None else None
        # Immutable entry_confidence: NEVER overwrite self._entry_confidence or pos.entry_confidence

        pending_statuses = {
            OrderStatus.OPEN,
            OrderStatus.TRIGGER_PENDING,
            OrderStatus.PENDING_NEW,
            OrderStatus.PARTIALLY_FILLED,
        }
        ts = timestamp_ist or datetime.now(IST_TZ)
        for oid, ord_obj in list(self.orders.items()):
            if ord_obj.tradingsymbol != symbol:
                continue
            if ord_obj.status in pending_statuses:
                ord_obj.confidence = new_conf
                ord_obj.confidence_breakdown = pos.confidence_breakdown
                if ord_obj.entry_confidence is None:
                    ord_obj.entry_confidence = pos.entry_confidence
                self._persist_order_to_redis(ord_obj)

        self._notify_state_change()
        await self.bus.publish(PositionUpdatedEvent(symbol=symbol, position=pos, timestamp_ist=ts))

        # Emergency exit if live confidence collapses below 40% (< 0.40)
        if new_conf < 0.40 and symbol in self.open_positions:
            logger.warning(
                f"[CONFIDENCE STOP] {symbol} live confidence dropped to {new_conf * 100:.0f}% (< 40%) — "
                f"triggering immediate CONFIDENCE_STOP exit"
            )
            await self.exit_position(symbol, reason="CONFIDENCE_STOP")

        return True
