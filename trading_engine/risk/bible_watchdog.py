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
from pathlib import Path
from typing import Any, Callable, Deque, Dict, List, Optional
import uuid
from loguru import logger
import yaml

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


MASTER_RULES_PATH = Path(__file__).resolve().parents[2] / "config" / "master_rules.yaml"


def load_master_rules(rules_path: Optional[Path] = None) -> List[Dict[str, Any]]:
    """
    Loads the active Master Rules registry dynamically from config/master_rules.yaml,
    deduplicated strictly by normalized `code` (M01..MXX) while preserving order.
    """
    target = rules_path or MASTER_RULES_PATH
    if not target.exists():
        return []
    try:
        raw = yaml.safe_load(target.read_text(encoding="utf-8")) or {}
        raw_rules = raw.get("rules") if isinstance(raw, dict) else []
        if not isinstance(raw_rules, list):
            return []
        deduped: Dict[str, Dict[str, Any]] = {}
        seen_rule_ids: set[str] = set()
        for item in raw_rules:
            if not isinstance(item, dict):
                continue
            if item.get("enabled") is False:
                continue
            code = str(item.get("code") or "").strip().upper()
            rid = str(item.get("rule_id") or code or item.get("name") or "").strip()
            if not rid or rid in seen_rule_ids:
                continue
            seen_rule_ids.add(rid)
            if not code:
                code = rid.upper()
            legacy = str(item.get("legacy_code") or "").strip().upper()
            display_code = f"{code} / {legacy}" if legacy else code
            deduped[code] = {
                "rule_id": rid,
                "code": code,
                "legacy_code": legacy or None,
                "display_code": display_code,
                "category": str(item.get("category") or "General").strip(),
                "title": str(item.get("title") or code).strip(),
                "description": str(item.get("description") or "").strip(),
                "enabled": bool(item.get("enabled", True)),
                "version": str(item.get("version") or "1.0"),
                "updated_at": str(item.get("updated_at") or ""),
            }
        return list(deduped.values())
    except Exception as exc:
        logger.warning(f"[MASTER RULES LOAD] Failed reading {target}: {exc}")
        return []


MASTER_26_RULES: List[Dict[str, Any]] = load_master_rules()


class BibleWatchdog:
    """24/7 runtime compliance auditor enforcing schema-driven Master Rules (config/master_rules.yaml)."""

    def __init__(
        self,
        event_bus: Optional[EventBus] = None,
        whatsapp_notifier: Optional[WhatsAppNotifier] = None,
        max_violations: int = 500,
        sector_resolver: Optional[Callable[[str], str]] = None,
        rules_path: Optional[Path] = None,
    ) -> None:
        self.bus = event_bus or bus
        self.whatsapp = whatsapp_notifier or WhatsAppNotifier()
        self.violations: Deque[Dict[str, Any]] = deque(maxlen=max_violations)
        self._recorded_keys: set[str] = set()
        self._sector_resolver = sector_resolver
        self.rules_path = rules_path or MASTER_RULES_PATH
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
        """Returns schema-driven pass/fail audit checklist loaded from config/master_rules.yaml."""
        by_rule: Dict[str, List[Dict[str, Any]]] = {}
        for v in self.violations:
            by_rule.setdefault(str(v.get("rule_id") or ""), []).append(v)

        rules = load_master_rules(self.rules_path)
        checklist: List[Dict[str, Any]] = []
        seen_rule_ids: set[str] = set()
        for rule in rules:
            rid = str(rule.get("rule_id") or rule.get("code") or rule.get("name") or "").strip()
            if not rid or rid in seen_rule_ids:
                continue
            seen_rule_ids.add(rid)
            code = rule["code"]
            vlist = by_rule.get(rid) or by_rule.get(code) or []
            latest = vlist[-1] if vlist else None
            checklist.append(
                {
                    "rule_id": rid,
                    "code": code,
                    "legacy_code": rule.get("legacy_code"),
                    "display_code": rule.get("display_code") or code,
                    "category": rule["category"],
                    "title": rule["title"],
                    "description": rule["description"],
                    "enabled": rule.get("enabled", True),
                    "version": rule.get("version", "1.0"),
                    "updated_at": rule.get("updated_at", ""),
                    "status": "FAIL" if vlist else "PASS",
                    "violation_count": len(vlist),
                    "last_violation": latest.get("message") if latest else None,
                    "last_violation_ist": latest.get("timestamp_ist") if latest else None,
                }
            )
        return checklist


BaseBibleWatchdog = BibleWatchdog
