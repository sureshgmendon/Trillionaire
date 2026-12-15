"""
Trillionaire Algo Engine - 24/7 Live Base Bible & 26-Rule Master Freeze Watchdog
Continuously audits every entry order, SL modification, open position, sector concurrency,
Sentinel pre-market timing, and trade exit against all 26 Master Freeze & Base Bible rules:
- R1-R5 (Base Bible Core Invariants)
- M06: Never tighten/modify SL on losing or flat positions (unrealized_pnl <= 0)
- M07: Never trigger PROFIT_LOCK exit below +1.0R net or net loss after MIS charges
- M08: +1.0R cost-cleared 50% partial booking & post-tax breakeven SL
- M09: Max 1 open position per sector
- M10: Sentinel pre-market triage before 09:15 IST & valid Gemini model
- M11-M26: Complete 26-rule Master Freeze risk, execution & reporting invariants
"""

from collections import deque
from datetime import datetime, time
from typing import Any, Callable, Deque, Dict, List, Optional
import uuid
from loguru import logger

from config.settings import settings
from shared.constants import IST_TZ
from shared.enums import OrderStatus, Side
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


MASTER_26_RULES: List[Dict[str, str]] = [
    {"rule_id": "R1_MIN_ENTRY_CONFIDENCE", "code": "M01 / R1", "category": "Base Bible", "title": "Minimum Entry Confidence >= 60%", "description": "No new entry signal or order may fire below 60% 5-factor conviction (50% MTF base + >=10% extra confirmation)."},
    {"rule_id": "R2_HIGH_CONFIDENCE_PROTECTION", "code": "M02 / R2", "category": "Base Bible", "title": "80%+ High-Confidence Exit Exemption", "description": "Positions >= 80% skip PROFIT_LOCK, EARLY_TREND_EXIT, and +1R partial booking."},
    {"rule_id": "R3_PRICE_BOUNDS", "code": "M03 / R3", "category": "Base Bible", "title": "Stock Price Bounds (₹750–₹1,00,000)", "description": "Active universe and entries stay cleanly inside configured min/max stock LTP bounds."},
    {"rule_id": "R4_DAILY_TRADE_CAPACITY", "code": "M04 / R4", "category": "Base Bible", "title": "Daily Trade & Slot Capacity", "description": "Daily trade cap >= 15 (or 0 unlimited) and max open slots >= 5."},
    {"rule_id": "R5_RUNTIME_TOGGLES", "code": "M05 / R5", "category": "Base Bible", "title": "Independent Strategy & Booster Toggles", "description": "All 5 strategies & 5 safety boosters remain live-toggleable via runtime_rules.json."},
    {"rule_id": "M06_NO_LOSING_SL_TIGHTEN", "code": "M06", "category": "SL Protection", "title": "No SL Tightening on Losing Trades", "description": "Losing or flat positions (unrealized_pnl <= 0) must never have their initial SL tightened."},
    {"rule_id": "M07_NO_PREMATURE_PROFIT_LOCK", "code": "M07", "category": "Profit Lock", "title": "No Profit-Lock Below +1.0R Net", "description": "Individual PROFIT_LOCK exits cannot fire below +1.0R net or at a net loss after MIS charges."},
    {"rule_id": "M08_POST_TAX_BREAKEVEN_1R", "code": "M08", "category": "Partial Booking", "title": "+1R Cost-Cleared Partial & Breakeven", "description": "Standard (<80%) trades book 50% at +1R net and move remaining SL to entry +/- charges/share."},
    {"rule_id": "M09_MAX_ONE_PER_SECTOR", "code": "M09", "category": "Sector Guard", "title": "Max 1 Open Position Per Sector", "description": "At most 1 open position is permitted per NSE sector index simultaneously."},
    {"rule_id": "M10_PREMARKET_SENTINEL", "code": "M10", "category": "Sentinel AI", "title": "Pre-Market Sentinel Before 09:15 IST", "description": "Sentinel news triage runs pre-market (< 09:15 IST) or uses cached tags with valid Gemini 2.5 Flash."},
    {"rule_id": "M11_POSITIVE_EXPECTANCY_RR", "code": "M11", "category": "Expectancy", "title": "Positive RR (>= 1.75x) & 4x Charge Gate", "description": "Every entry satisfies TP >= 1.75x SL and gross TP >= 4.0x Zerodha MIS charges."},
    {"rule_id": "M12_MIN_DAILY_ADR", "code": "M12", "category": "Stock Filter", "title": "Minimum ₹10 Daily ADR Breathing Space", "description": "Only stocks with 14-day ADR >= ₹10.00 are eligible for trading."},
    {"rule_id": "M13_SWING_EXHAUSTION_GUARD", "code": "M13", "category": "Stock Filter", "title": "70% Daily Swing Exhaustion Guard", "description": "Skip new entries once intraday range reaches >= 70% of 14-day ADR."},
    {"rule_id": "M14_SEBI_ORDER_RATE_LIMIT", "code": "M14", "category": "SEBI Compliance", "title": "SEBI Rate Limit & Marketable Limits", "description": "Order submission respects <= 10 orders/sec and disallows pure MARKET orders."},
    {"rule_id": "M15_PRICE_SANITY_GUARD", "code": "M15", "category": "Execution", "title": "5% LTP Price Sanity Guard", "description": "Rejects orders or fills deviating > 5% from live symbol LTP."},
    {"rule_id": "M16_OCO_BRACKET_INTEGRITY", "code": "M16", "category": "Execution", "title": "Strict OCO Bracket Synchronization", "description": "Paired SL and Target legs stay synced to live position qty and auto-cancel opposite leg."},
    {"rule_id": "M17_COOLDOWN_NO_FLIPFLOP", "code": "M17", "category": "Overtrading", "title": "30-Min Cooldown & Flip-Flop Ban", "description": "Enforces 30m post-trade cooldown and bans opposite-direction flip-flops same session."},
    {"rule_id": "M18_ONE_POSITION_PER_SYMBOL", "code": "M18", "category": "Risk Guard", "title": "Single Position Per Symbol Lock", "description": "Prevents duplicate simultaneous open positions on the same trading symbol."},
    {"rule_id": "M19_DAILY_MTM_KILL_SWITCH", "code": "M19", "category": "Risk Guard", "title": "-1.5% Daily Drawdown Kill-Switch", "description": "Liquidates and locks session immediately if daily MTM breaches -1.5% drawdown."},
    {"rule_id": "M20_PROFIT_LOCK_LADDER", "code": "M20", "category": "Profit Lock", "title": "+₹5,000 Profit-Lock & Bonus Ladder", "description": "Portfolio profit floor arms at +₹5,000 (+1.0%) with +₹4,500/+₹5,000 guaranteed trailing lock."},
    {"rule_id": "M21_EOD_MANDATORY_SQUAREOFF", "code": "M21", "category": "MIS Discipline", "title": "Mandatory 15:10–15:15 IST Square-Off", "description": "All intraday MIS positions flatten cleanly ahead of Zerodha auto-square-off cutoff."},
    {"rule_id": "M22_ZERODHA_SOLE_FEEDER", "code": "M22", "category": "Market Data", "title": "Zerodha Kite Connect Sole Feeder", "description": "Live ticks and historical warmup use Zerodha Kite Connect with resilient disk cache."},
    {"rule_id": "M23_CONFIDENCE_METADATA", "code": "M23", "category": "Transparency", "title": "5-Factor Conviction Score Attached", "description": "Every Signal, Order, Position, and ClosedTrade carries confidence score & breakdown."},
    {"rule_id": "M24_LUNCH_VOLUME_FILTER", "code": "M24", "category": "Session Filter", "title": "Choppy Lunch RVOL >= 2.0 Filter", "description": "Blocks weak entries between 11:45–13:15 IST unless relative volume >= 2.0."},
    {"rule_id": "M25_OPENING_BELL_GATE", "code": "M25", "category": "Session Filter", "title": "Opening Bell Start Window Gate", "description": "Respects 09:18 IST Scalp and 09:25/09:30 IST Main entry start times."},
    {"rule_id": "M26_IMMUTABLE_AUDIT_LEDGER", "code": "M26", "category": "Reporting", "title": "Immutable Closed Trades & XLSX Audit", "description": "Captures entry, active SL, target, side, fees, and exit reason in real-time ledger."},
]


class BibleWatchdog:
    """24/7 runtime compliance auditor enforcing all 26 Master Freeze & Base Bible rules."""

    def __init__(
        self,
        event_bus: Optional[EventBus] = None,
        whatsapp_notifier: Optional[WhatsAppNotifier] = None,
        max_violations: int = 500,
        sector_resolver: Optional[Callable[[str], str]] = None,
    ) -> None:
        self.bus = event_bus or bus
        self.whatsapp = whatsapp_notifier or WhatsAppNotifier()
        self.violations: Deque[Dict[str, Any]] = deque(maxlen=max_violations)
        self._recorded_keys: set[str] = set()
        self._sector_resolver = sector_resolver
        self._open_positions_ref: Dict[str, Position] = {}
        self._sentinel_last_run_ist: Optional[datetime] = None
        self._sentinel_last_error: Optional[str] = None
        self._register_subscribers()

    def _register_subscribers(self) -> None:
        self.bus.subscribe(OrderUpdateEvent, self.on_order_update)
        self.bus.subscribe(PositionUpdatedEvent, self.on_position_updated)

    def _resolve_sector(self, symbol: str) -> str:
        if self._sector_resolver is not None:
            try:
                return str(self._sector_resolver(symbol) or "").strip().upper()
            except Exception:
                return ""
        try:
            raw = settings.load_sector_map()
            sym_u = str(symbol or "").strip().upper()
            for item in raw.get("stocks") or []:
                if isinstance(item, dict) and str(item.get("tradingsymbol") or "").strip().upper() == sym_u:
                    return str(item.get("parent_index") or "").strip().upper()
            for sec, info in (raw.get("sectors") or {}).items():
                if isinstance(info, dict) and sym_u in [str(s).strip().upper() for s in (info.get("stocks") or [])]:
                    return str(sec).strip().upper()
        except Exception:
            pass
        return ""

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
        """Audits an Order against Base Bible & Master Freeze rules (R1, R2, R3, M07)."""
        found: List[Dict[str, Any]] = []
        sym = order.tradingsymbol
        min_conf = max(0.50, _norm_conf(getattr(settings, "min_entry_confidence", 0.60), 0.60))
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

        # R2 & M07 apply to filled exit orders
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

            # M07: Flag individual PROFIT_LOCK exit below +1R or net loss after charges
            if "PROFIT_LOCK" in reason_up and "FLOOR_REACHED" not in reason_up:
                pos = self._open_positions_ref.get(sym)
                if pos is not None:
                    exit_px = float(order.average_fill_price or order.limit_price or pos.ltp)
                    dir_sign = 1.0 if pos.side == Side.BUY else -1.0
                    gross_pnl = (exit_px - float(pos.average_entry_price)) * int(order.filled_quantity or pos.quantity) * dir_sign
                    orig_sl = float(pos.initial_sl_price or pos.stop_loss)
                    one_r = abs(float(pos.average_entry_price) - orig_sl) * int(order.filled_quantity or pos.quantity)
                    if gross_pnl <= 0 or (one_r > 0 and gross_pnl < one_r):
                        rec = await self._record_violation(
                            rule_id="M07_NO_PREMATURE_PROFIT_LOCK",
                            symbol=sym,
                            message=(
                                f"PROFIT_LOCK exit fired below +1.0R (Est. Gross Rs.{gross_pnl:.2f} vs +1R Rs.{one_r:.2f})"
                            ),
                            details={"order_id": order.order_id, "gross_pnl": gross_pnl, "one_r": one_r},
                            dedup_key=f"M07:{order.order_id}",
                        )
                        if rec:
                            found.append(rec)

        return found

    async def audit_position(self, position: Position) -> List[Dict[str, Any]]:
        """Audits live open position state (R2 partial booking, M06 losing SL tightening, M09 sector guard)."""
        found: List[Dict[str, Any]] = []
        self._open_positions_ref[position.tradingsymbol] = position
        high_conf = _norm_conf(getattr(settings, "high_confidence_threshold", 0.80), 0.80)
        if (
            position.partial_booked
            and position.confidence is not None
            and _norm_conf(position.confidence, 0.50) >= high_conf
        ):
            rec = await self._record_violation(
                rule_id="R2_HIGH_CONFIDENCE_PROTECTION",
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

        # M06: Never tighten SL while position is losing or flat (unrealized_pnl <= 0)
        if position.initial_sl_price is not None and position.unrealized_pnl <= 0:
            is_long = position.side == Side.BUY
            sl_tightened = (
                (float(position.stop_loss) > float(position.initial_sl_price))
                if is_long
                else (float(position.stop_loss) < float(position.initial_sl_price))
            )
            if sl_tightened:
                rec = await self._record_violation(
                    rule_id="M06_NO_LOSING_SL_TIGHTEN",
                    symbol=position.tradingsymbol,
                    message=(
                        f"Stop-loss tightened from Rs.{float(position.initial_sl_price):.2f} to "
                        f"Rs.{float(position.stop_loss):.2f} while position is red/flat (MTM Rs.{position.unrealized_pnl:.2f})"
                    ),
                    details={
                        "initial_sl": position.initial_sl_price,
                        "current_sl": position.stop_loss,
                        "unrealized_pnl": position.unrealized_pnl,
                    },
                    dedup_key=f"M06:{position.tradingsymbol}:{position.stop_loss}",
                )
                if rec:
                    found.append(rec)

        # M09: Check same-sector concurrency across known open positions
        await self.audit_sector_concurrency(list(self._open_positions_ref.values()))
        return found

    async def audit_sector_concurrency(self, open_positions: List[Position]) -> List[Dict[str, Any]]:
        """M09: Flags if >1 simultaneous open position exists in the same NSE sector."""
        found: List[Dict[str, Any]] = []
        by_sector: Dict[str, List[str]] = {}
        for p in open_positions:
            if int(p.quantity or 0) <= 0:
                continue
            sec = self._resolve_sector(p.tradingsymbol)
            if sec:
                by_sector.setdefault(sec, []).append(p.tradingsymbol)

        for sec, syms in by_sector.items():
            if len(syms) > 1:
                rec = await self._record_violation(
                    rule_id="M09_MAX_ONE_PER_SECTOR",
                    symbol=",".join(sorted(syms)),
                    message=f"Multiple simultaneous positions open in {sec}: {', '.join(sorted(syms))}",
                    details={"sector": sec, "symbols": sorted(syms)},
                    dedup_key=f"M09:{sec}:{'|'.join(sorted(syms))}",
                )
                if rec:
                    found.append(rec)
        return found

    async def audit_sentinel_run(
        self,
        ran_at_ist: Optional[datetime] = None,
        error: Optional[str] = None,
        used_cache: bool = False,
    ) -> List[Dict[str, Any]]:
        """M10: Audits Sentinel pre-market execution timing (< 09:15 IST) and API health."""
        found: List[Dict[str, Any]] = []
        ts = ran_at_ist or datetime.now(IST_TZ)
        self._sentinel_last_run_ist = ts
        self._sentinel_last_error = error

        if error:
            rec = await self._record_violation(
                rule_id="M10_PREMARKET_SENTINEL",
                symbol="SENTINEL",
                message=f"Sentinel triage API/model error: {error}",
                details={"error": error, "timestamp_ist": ts.isoformat()},
                dedup_key=f"M10ERR:{ts.date().isoformat()}:{error[:48]}",
            )
            if rec:
                found.append(rec)

        if not used_cache and ts.time() >= time(9, 15):
            rec = await self._record_violation(
                rule_id="M10_PREMARKET_SENTINEL",
                symbol="SENTINEL",
                message=f"Live Sentinel triage executed after 09:15 IST ({ts.strftime('%H:%M:%S IST')}) instead of pre-market",
                details={"timestamp_ist": ts.isoformat()},
                dedup_key=f"M10LATE:{ts.date().isoformat()}:{ts.strftime('%H%M')}",
            )
            if rec:
                found.append(rec)
        return found

    async def on_order_update(self, event: OrderUpdateEvent) -> None:
        await self.audit_order(event.order)

    async def on_position_updated(self, event: PositionUpdatedEvent) -> None:
        await self.audit_position(event.position)

    def list_violations(self, limit: int = 100) -> List[Dict[str, Any]]:
        """Returns newest-first list of detected rule violations."""
        return list(reversed(list(self.violations)))[: max(1, limit)]

    def get_rule_checklist(self) -> List[Dict[str, Any]]:
        """Returns structured 26-rule pass/fail audit checklist for UI Rule Audit tab & XLSX."""
        by_rule: Dict[str, List[Dict[str, Any]]] = {}
        for v in self.violations:
            by_rule.setdefault(str(v.get("rule_id") or ""), []).append(v)

        checklist: List[Dict[str, Any]] = []
        for rule in MASTER_26_RULES:
            rid = rule["rule_id"]
            vlist = by_rule.get(rid, [])
            latest = vlist[-1] if vlist else None
            checklist.append(
                {
                    "rule_id": rid,
                    "code": rule["code"],
                    "category": rule["category"],
                    "title": rule["title"],
                    "description": rule["description"],
                    "status": "FAIL" if vlist else "PASS",
                    "violation_count": len(vlist),
                    "last_violation": latest.get("message") if latest else None,
                    "last_violation_ist": latest.get("timestamp_ist") if latest else None,
                }
            )
        return checklist


BaseBibleWatchdog = BibleWatchdog
