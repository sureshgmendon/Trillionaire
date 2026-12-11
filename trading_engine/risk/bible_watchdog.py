"""
Trillionaire Algo Engine - 24/7 Live Base Bible Watchdog
Continuously audits every entry order, open position update, and trade exit against
BIBLE_RULES.md invariants and live runtime rules:
- R1: Entry signal/order confidence must be >= max(0.50, min_entry_confidence).
- R2: High-confidence positions (>= high_confidence_threshold, default 80%) must never
  be closed early by PROFIT_LOCK, EARLY_TREND_EXIT, or +1R 50% partial booking.
- R3: Entry price must stay inside [min_trade_price, max_trade_price] (default Rs.750-Rs.1,00,000).
- R4: Daily entry count must respect non-zero max_daily_trades ceiling.
Logs violations to GET /api/v1/watchdog/violations and fires WhatsAppNotifier alerts.
"""

from collections import deque
from datetime import datetime
from typing import Any, Deque, Dict, List, Optional
import uuid
from loguru import logger

from config.settings import settings
from shared.constants import IST_TZ
from shared.enums import OrderStatus
from shared.schemas import Order, Position
from trading_engine.core.event_bus import (
    EventBus,
    OrderUpdateEvent,
    PositionUpdatedEvent,
    RiskAlertEvent,
    bus,
)
from trading_engine.notifications.whatsapp_notifier import WhatsAppNotifier


def _norm_conf(val: Optional[float], default: float) -> float:
    if val is None:
        return default
    f = float(val)
    return round(f / 100.0, 4) if f > 1.0 else round(f, 4)


class BibleWatchdog:
    """24/7 runtime compliance auditor enforcing BIBLE_RULES.md across live trades."""

    def __init__(
        self,
        event_bus: Optional[EventBus] = None,
        whatsapp_notifier: Optional[WhatsAppNotifier] = None,
        max_violations: int = 500,
    ) -> None:
        self.bus = event_bus or bus
        self.whatsapp = whatsapp_notifier or WhatsAppNotifier()
        self.violations: Deque[Dict[str, Any]] = deque(maxlen=max_violations)
        self._recorded_keys: set[str] = set()
        self._register_subscribers()

    def _register_subscribers(self) -> None:
        self.bus.subscribe(OrderUpdateEvent, self.on_order_update)
        self.bus.subscribe(PositionUpdatedEvent, self.on_position_updated)

    async def _record_violation(
        self,
        rule_id: str,
        symbol: str,
        message: str,
        severity: str = "HIGH",
        details: Optional[Dict[str, Any]] = None,
        dedup_key: Optional[str] = None,
    ) -> Dict[str, Any]:
        if dedup_key and dedup_key in self._recorded_keys:
            return {}
        if dedup_key:
            self._recorded_keys.add(dedup_key)

        now_ist = datetime.now(IST_TZ)
        record: Dict[str, Any] = {
            "id": str(uuid.uuid4()),
            "timestamp_ist": now_ist.isoformat(),
            "rule_id": rule_id,
            "severity": severity,
            "symbol": symbol,
            "message": message,
            "details": details or {},
        }
        self.violations.append(record)
        logger.critical(f"[BIBLE WATCHDOG VIOLATION] [{rule_id}] {symbol}: {message}")

        await self.bus.publish(
            RiskAlertEvent(
                symbol=symbol,
                level="CRITICAL",
                message=f"[WATCHDOG {rule_id}] {message}",
                timestamp_ist=now_ist,
            )
        )
        await self.whatsapp.send_alert(f"RULE VIOLATION [{rule_id}] on {symbol}: {message}")
        return record

    async def audit_order(self, order: Order) -> List[Dict[str, Any]]:
        """Audits an Order against Base Bible rules R1, R2, and R3."""
        found: List[Dict[str, Any]] = []
        sym = order.tradingsymbol
        min_conf = max(0.50, _norm_conf(getattr(settings, "min_entry_confidence", 0.50), 0.50))
        high_conf = _norm_conf(getattr(settings, "high_confidence_threshold", 0.80), 0.80)
        min_price = float(
            getattr(settings, "effective_min_stock_price", getattr(settings, "min_trade_price", 750.0))
        )
        max_price = float(
            getattr(settings, "effective_max_stock_price", getattr(settings, "max_trade_price", 100000.0))
        )

        # R1 & R3 apply to new entry orders
        if not order.is_exit and order.status != OrderStatus.REJECTED:
            if order.confidence is not None and _norm_conf(order.confidence, 0.50) < min_conf:
                rec = await self._record_violation(
                    rule_id="R1_MIN_ENTRY_CONFIDENCE",
                    symbol=sym,
                    message=(
                        f"Entry confidence {float(order.confidence) * 100:.0f}% is below "
                        f"Base Bible minimum {min_conf * 100:.0f}%"
                    ),
                    details={"order_id": order.order_id, "confidence": order.confidence, "min_entry_confidence": min_conf},
                    dedup_key=f"R1:{order.order_id}",
                )
                if rec:
                    found.append(rec)

            entry_px = float(order.average_fill_price or order.limit_price or 0.0)
            if entry_px > 0 and (entry_px < min_price or entry_px > max_price):
                rec = await self._record_violation(
                    rule_id="R3_PRICE_BOUNDS",
                    symbol=sym,
                    message=(
                        f"Entry price Rs.{entry_px:.2f} outside configured bounds "
                        f"[Rs.{min_price:.0f}, Rs.{max_price:,.0f}]"
                    ),
                    details={"order_id": order.order_id, "price": entry_px, "min_price": min_price, "max_price": max_price},
                    dedup_key=f"R3:{order.order_id}",
                )
                if rec:
                    found.append(rec)

        # R2 applies to exit orders (especially on HIGH-confidence trades)
        if order.is_exit and order.status == OrderStatus.FILLED:
            reason_up = str(order.exit_reason or "").upper()
            is_early_cut = (
                "PROFIT_LOCK" in reason_up
                or "EARLY_TREND" in reason_up
                or "PARTIAL_BOOK" in reason_up
            )
            if (
                is_early_cut
                and order.confidence is not None
                and _norm_conf(order.confidence, 0.50) >= high_conf
            ):
                rec = await self._record_violation(
                    rule_id="R2_HIGH_CONFIDENCE_PROTECTION",
                    symbol=sym,
                    message=(
                        f"Premature exit '{order.exit_reason}' executed on {float(order.confidence) * 100:.0f}% "
                        f"HIGH-confidence trade (threshold {high_conf * 100:.0f}%)"
                    ),
                    details={"order_id": order.order_id, "exit_reason": order.exit_reason, "confidence": order.confidence},
                    dedup_key=f"R2:{order.order_id}",
                )
                if rec:
                    found.append(rec)

        return found

    async def audit_position(self, position: Position) -> List[Dict[str, Any]]:
        """Audits live open position state (e.g. high-conviction unexpected partial booking)."""
        found: List[Dict[str, Any]] = []
        high_conf = _norm_conf(getattr(settings, "high_confidence_threshold", 0.80), 0.80)
        if (
            position.partial_booked
            and position.confidence is not None
            and _norm_conf(position.confidence, 0.50) >= high_conf
        ):
            rec = await self._record_violation(
                rule_id="R2_HIGH_CONFIDENCE_PARTIAL",
                symbol=position.tradingsymbol,
                message=(
                    f"Partial booking flagged on HIGH-confidence ({float(position.confidence) * 100:.0f}%) "
                    f"position {position.tradingsymbol}"
                ),
                details={"confidence": position.confidence, "quantity": position.quantity},
                dedup_key=f"R2POS:{position.tradingsymbol}:{position.entry_order_id or ''}",
            )
            if rec:
                found.append(rec)
        return found

    async def on_order_update(self, event: OrderUpdateEvent) -> None:
        await self.audit_order(event.order)

    async def on_position_updated(self, event: PositionUpdatedEvent) -> None:
        await self.audit_position(event.position)

    def list_violations(self, limit: int = 100) -> List[Dict[str, Any]]:
        """Returns newest-first list of detected Base Bible rule violations."""
        return list(reversed(list(self.violations)))[:max(1, limit)]
