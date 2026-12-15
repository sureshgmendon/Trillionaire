"""
Trillionaire Reporting Engine - Multi-Tab XLSX Workbook Generator & Date-Wise Archive
Generates institutional multi-worksheet Excel (.xlsx) workbooks via openpyxl:
1. Trillionaire_Evaluation_Report_{label}.xlsx -> Tabs: All | Eval | Stock | Sector | Signal
2. Trillionaire_PL_Report_{label}.xlsx         -> Tabs: PL Report | Executed Orders | Rule Audit
Stores daily EOD finalized reports under research_lab/artifacts/reports/{YYYY}/{MM}/{YYYY-MM-DD}/
and aggregates historical archives + live intraday buffers across custom or preset date ranges.
"""

from datetime import date, datetime, time, timedelta
from io import BytesIO
import os
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple
from loguru import logger
from openpyxl import Workbook, load_workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter
from pydantic import BaseModel

from shared.constants import IST_TZ

ROOT_DIR = Path(__file__).resolve().parents[2]
DEFAULT_REPORTS_DIR = ROOT_DIR / "research_lab" / "artifacts" / "reports"

EVAL_SHEET_NAMES = ["All", "Eval", "Stock", "Sector", "Signal"]
EVAL_HEADERS = [
    "Date",
    "Time IST",
    "Stage",
    "Symbol",
    "Sector",
    "Regime",
    "Passed",
    "Close",
    "VWAP",
    "EMA200",
    "RVOL",
    "Reason",
]

PL_HEADERS = [
    "Product",
    "Instruments",
    "Side",
    "Qty",
    "Entry",
    "Target",
    "LTP",
    "SL",
    "PL BAR",
    "PL",
    "CHG",
    "Strategy",
    "Status / Reason",
    "Date",
    "Time (IST)",
]

RULE_AUDIT_HEADERS = [
    "Code",
    "Rule ID",
    "Category",
    "Rule Title",
    "Status",
    "Violations",
    "Last Violation (IST)",
    "Details / Description",
]


def _normalize_pl_exit_status(raw_status: Any, net_pnl: float) -> str:
    """Maps protective SL exits closing in net profit (> 0) to PROFIT_LOCK, keeping losses as SL_HIT."""
    reason = str(raw_status or "").strip()
    if not reason:
        return "CLOSED"
    upper = reason.upper()
    if "PROFIT_LOCK" in upper:
        return "PROFIT_LOCK"
    is_sl = (
        "SL_HIT" in upper
        or "STOP_LOSS" in upper
        or "BREAKEVEN" in upper
        or upper in ("SL", "SL-L", "SL-M")
        or upper.startswith("SL_")
        or upper.startswith("SL-")
    )
    if is_sl:
        return "PROFIT_LOCK" if net_pnl > 0 else "SL_HIT"
    return reason


def _format_pl_bar(
    entry: float,
    ltp: float,
    sl: float,
    target: float,
    side: str,
    pnl: float,
) -> Tuple[str, bool]:
    """
    Formats a zero-centered visual progress bar for Excel P&L rows:
    - Green/right half toward Target when pnl >= 0
    - Red/left half toward SL when pnl < 0
    """
    is_profit = pnl >= 0
    is_short = str(side or "").upper() in ("SELL", "SHORT")
    blocks = 6

    if is_profit:
        t_dist = abs(target - entry) if target > 0 and entry > 0 else 0.0
        move = (entry - ltp) if is_short else (ltp - entry)
        pct = min(1.0, max(0.0, move / t_dist)) if t_dist > 0 else (0.5 if pnl > 0 else 0.0)
        filled = int(round(pct * blocks)) if pnl > 0 else 0
        bar = f"[{'·' * blocks}|{'█' * filled}{'░' * (blocks - filled)}] +{int(round(pct * 100))}%"
    else:
        s_dist = abs(entry - sl) if sl > 0 and entry > 0 else 0.0
        adverse = (ltp - entry) if is_short else (entry - ltp)
        pct = min(1.0, max(0.0, adverse / s_dist)) if s_dist > 0 else 0.5
        filled = max(1, int(round(pct * blocks)))
        bar = f"[{'░' * (blocks - filled)}{'█' * filled}|{'·' * blocks}] -{int(round(pct * 100))}%"
    return bar, is_profit

EXECUTED_HEADERS = [
    "Date",
    "Time IST",
    "Type",
    "Instrument",
    "Product",
    "Qty",
    "Avg Price",
    "Status",
    "Reason",
]


def resolve_reports_root(reports_dir: Optional[Path] = None) -> Path:
    """Resolves writable root archive folder for date-wise XLSX workbooks."""
    if reports_dir is not None:
        return reports_dir
    env_dir = os.environ.get("TRILLIONAIRE_REPORTS_DIR")
    if env_dir:
        return Path(env_dir)
    return DEFAULT_REPORTS_DIR


def date_folder_for(target_date: date, reports_dir: Optional[Path] = None) -> Path:
    """Returns date-wise folder path YYYY/MM/YYYY-MM-DD under reports root."""
    root = resolve_reports_root(reports_dir)
    return root / f"{target_date.year:04d}" / f"{target_date.month:02d}" / target_date.isoformat()


def _style_sheet(ws: Any, headers: List[str], header_color: str = "0F172A") -> None:
    header_fill = PatternFill(start_color=header_color, end_color=header_color, fill_type="solid")
    header_font = Font(color="F8FAFC", bold=True, size=10)
    ws.append(headers)
    for col_idx in range(1, len(headers) + 1):
        cell = ws.cell(row=1, column=col_idx)
        cell.fill = header_fill
        cell.font = header_font
        cell.alignment = Alignment(horizontal="center" if col_idx > 1 else "left", vertical="center")
    ws.freeze_panes = "A2"


def _autofit_columns(ws: Any, min_width: int = 10, max_width: int = 48) -> None:
    for col_cells in ws.columns:
        max_len = 0
        col_letter = get_column_letter(col_cells[0].column)
        for c in col_cells:
            val_str = "" if c.value is None else str(c.value)
            if len(val_str) > max_len:
                max_len = len(val_str)
        ws.column_dimensions[col_letter].width = max(min_width, min(max_width, max_len + 3))


def _serialize_item(item: Any) -> Dict[str, Any]:
    if isinstance(item, BaseModel):
        return item.model_dump(mode="json")
    if isinstance(item, dict):
        return dict(item)
    return {}


def _format_ist_time(iso_val: Any) -> Tuple[str, str]:
    """Returns (YYYY-MM-DD, HH:MM:SS) IST strings from an ISO datetime or date/time."""
    if not iso_val:
        now = datetime.now(IST_TZ)
        return now.date().isoformat(), now.strftime("%H:%M:%S")
    try:
        dt = iso_val if isinstance(iso_val, datetime) else datetime.fromisoformat(str(iso_val))
        dt_ist = dt.astimezone(IST_TZ) if dt.tzinfo else dt.replace(tzinfo=IST_TZ)
        return dt_ist.date().isoformat(), dt_ist.strftime("%H:%M:%S")
    except Exception:
        s = str(iso_val)
        return datetime.now(IST_TZ).date().isoformat(), s[:8]


def _sort_executed_orders_stock_first(orders: Iterable[Any]) -> List[Dict[str, Any]]:
    """
    Groups executed orders (FILLED / CANCELLED / REJECTED) by tradingsymbol ordered by
    earliest order timestamp, and within each stock sorts Entries chronologically ascending
    followed chronologically by Exit / SL / TP / Cancelled legs.
    """
    normalized: List[Dict[str, Any]] = []
    for raw in orders or []:
        d = _serialize_item(raw)
        status = str(d.get("status") or "").upper()
        if status not in ("FILLED", "COMPLETE", "CANCELLED", "REJECTED"):
            continue
        if status == "CANCELLED":
            ts_iso = str(d.get("cancelled_at_ist") or d.get("updated_at_ist") or d.get("created_at_ist") or "")
        elif d.get("is_exit") and status in ("FILLED", "COMPLETE"):
            ts_iso = str(d.get("executed_at_ist") or d.get("updated_at_ist") or d.get("created_at_ist") or "")
        else:
            ts_iso = str(d.get("executed_at_ist") or d.get("created_at_ist") or "")
        d_str, t_str = _format_ist_time(ts_iso)
        d["_sort_date"] = d.get("date_ist") or d_str
        d["_sort_time"] = d.get("time_ist") or t_str
        d["_sort_key"] = f"{d['_sort_date']} {d['_sort_time']}"
        normalized.append(d)

    by_symbol: Dict[str, List[Dict[str, Any]]] = {}
    for ord_d in normalized:
        sym = str(ord_d.get("tradingsymbol") or ord_d.get("symbol") or "UNKNOWN")
        by_symbol.setdefault(sym, []).append(ord_d)

    # Order stock groups by earliest order timestamp ascending
    ordered_symbols = sorted(
        by_symbol.keys(),
        key=lambda sym: min(item["_sort_key"] for item in by_symbol[sym]),
    )

    result: List[Dict[str, Any]] = []
    for sym in ordered_symbols:
        sym_orders = sorted(
            by_symbol[sym],
            key=lambda item: (
                1 if (item.get("is_exit") or str(item.get("status")).upper() == "CANCELLED") else 0,
                item["_sort_key"],
            ),
        )
        result.extend(sym_orders)
    return result


def build_evaluation_report_workbook(
    logs: List[Dict[str, Any]],
    is_live: bool = False,
    live_hhmm: Optional[str] = None,
) -> Workbook:
    """Builds 5-tab Trillionaire_Evaluation_Report workbook: All | Eval | Stock | Sector | Signal."""
    wb = Workbook()
    # Remove default sheet after creating named tabs cleanly
    default_ws = wb.active

    sorted_logs = sorted(
        [_serialize_item(x) for x in (logs or [])],
        key=lambda x: (str(x.get("date_ist") or ""), str(x.get("timestamp_ist") or "")),
    )

    tab_colors = {
        "All": "1E293B",
        "Eval": "1D4ED8",
        "Stock": "0E7490",
        "Sector": "B45309",
        "Signal": "047857",
    }

    for sheet_name in EVAL_SHEET_NAMES:
        ws = wb.create_sheet(title=sheet_name)
        ws.sheet_properties.tabColor = tab_colors[sheet_name]
        _style_sheet(ws, EVAL_HEADERS, header_color="0F172A")

        stage_upper = sheet_name.upper()
        rows = (
            sorted_logs
            if stage_upper == "ALL"
            else [row for row in sorted_logs if str(row.get("stage") or "").upper() == stage_upper]
        )

        for row in rows:
            ws.append([
                row.get("date_ist", ""),
                row.get("timestamp_ist", ""),
                row.get("stage", ""),
                row.get("symbol", ""),
                row.get("parent_index", ""),
                row.get("regime", ""),
                "PASS" if row.get("passed") else "BLOCK/SKIP",
                row.get("close", ""),
                row.get("vwap", ""),
                row.get("ema200", ""),
                row.get("rvol", ""),
                row.get("reason", ""),
            ])

        if is_live and live_hhmm:
            ws.oddHeader.right.text = f"LIVE AS OF {live_hhmm} IST"
        _autofit_columns(ws)

    wb.remove(default_ws)
    return wb


def _prepare_pl_rows(
    closed_trades: Iterable[Any],
    open_positions: Iterable[Any],
    ticks: Optional[Dict[str, Any]] = None,
) -> Tuple[List[Dict[str, Any]], float, float, float]:
    rows: List[Dict[str, Any]] = []
    realized_total = 0.0
    unrealized_total = 0.0
    ticks_map = ticks or {}

    for pos_raw in open_positions or []:
        p = _serialize_item(pos_raw)
        qty = abs(int(p.get("quantity") or 0))
        if qty == 0:
            continue
        sym = str(p.get("tradingsymbol") or p.get("symbol") or "")
        side_str = str(p.get("side") or "BUY").upper()
        is_short = side_str in ("SELL", "SHORT")
        avg_p = float(p.get("average_entry_price") or p.get("avg_price") or 0.0)
        tick_entry = ticks_map.get(sym)
        live_ltp = float(
            (tick_entry.get("ltp") if isinstance(tick_entry, dict) else getattr(tick_entry, "ltp", None))
            or p.get("ltp")
            or avg_p
        )
        unrealized = round((avg_p - live_ltp) * qty if is_short else (live_ltp - avg_p) * qty, 2)
        chg_pct = round(
            (((avg_p - live_ltp) / avg_p) * 100.0 if is_short else ((live_ltp - avg_p) / avg_p) * 100.0)
            if avg_p > 0
            else 0.0,
            2,
        )
        d_str, t_str = _format_ist_time(p.get("entry_time"))
        unrealized_total += unrealized
        rows.append({
            "date": d_str,
            "time_ist": t_str,
            "product": "MIS",
            "instrument": sym,
            "strategy_name": str(p.get("strategy_name") or ""),
            "side": side_str,
            "qty": -qty if is_short else qty,
            "avg_price": round(avg_p, 2),
            "ltp": round(live_ltp, 2),
            "sl_price": round(float(p.get("stop_loss") or 0.0), 2),
            "target_price": round(float(p.get("target_price") or 0.0), 2),
            "exit_price": "",
            "pnl": unrealized,
            "chg_pct": chg_pct,
            "status": "OPEN",
        })

    for ct_raw in closed_trades or []:
        ct = _serialize_item(ct_raw)
        pnl_val = round(float(ct.get("realized_pnl") or ct.get("net_pnl") or 0.0), 2)
        realized_total += pnl_val
        d_str = str(ct.get("date") or "")
        entry_or_exit = ct.get("entry_time") or ct.get("exit_time")
        fmt_date, t_str = _format_ist_time(entry_or_exit)
        if not d_str:
            d_str = fmt_date
        eff_status = _normalize_pl_exit_status(ct.get("exit_reason") or "CLOSED", pnl_val)
        ct_side = str(ct.get("side") or "BUY").upper()
        ct_qty_abs = abs(int(ct.get("filled_qty") or 0))
        ct_qty_signed = -ct_qty_abs if ct_side in ("SELL", "SHORT") else ct_qty_abs
        rows.append({
            "date": d_str,
            "time_ist": t_str,
            "product": str(ct.get("product") or "MIS"),
            "instrument": str(ct.get("symbol") or ct.get("instrument") or ""),
            "strategy_name": str(ct.get("strategy_name") or ""),
            "side": ct_side,
            "qty": ct_qty_signed,
            "avg_price": round(float(ct.get("entry_price") or 0.0), 2),
            "ltp": round(float(ct.get("actual_exit_price") or 0.0), 2),
            "sl_price": round(float(ct.get("sl_price") or 0.0), 2),
            "target_price": round(float(ct.get("target_price") or 0.0), 2),
            "exit_price": round(float(ct.get("actual_exit_price") or 0.0), 2),
            "pnl": pnl_val,
            "chg_pct": round(float(ct.get("pnl_pct") or 0.0), 2),
            "status": eff_status,
        })

    realized_total = round(realized_total, 2)
    unrealized_total = round(unrealized_total, 2)
    net_total = round(realized_total + unrealized_total, 2)
    return rows, realized_total, unrealized_total, net_total


def build_pl_report_workbook(
    pl_rows: List[Dict[str, Any]],
    executed_orders: List[Dict[str, Any]],
    realized_total: float,
    unrealized_total: float,
    net_total: float,
    is_live: bool = False,
    live_hhmm: Optional[str] = None,
    rule_checklist: Optional[List[Dict[str, Any]]] = None,
    rule_violations: Optional[List[Dict[str, Any]]] = None,
) -> Workbook:
    """Builds 3-tab Trillionaire_PL_Report workbook: PL Report | Executed Orders | Rule Audit."""
    wb = Workbook()
    default_ws = wb.active

    # 1. PL Report Sheet
    ws_pl = wb.create_sheet(title="PL Report")
    ws_pl.sheet_properties.tabColor = "047857"
    _style_sheet(ws_pl, PL_HEADERS, header_color="0F172A")

    for r in pl_rows:
        entry_px = float(r.get("avg_price") or 0.0)
        ltp_px = float(r.get("ltp") or 0.0)
        sl_px = float(r.get("sl_price") or 0.0)
        tp_px = float(r.get("target_price") or 0.0)
        pnl_val = float(r.get("pnl") or 0.0)
        side_str = str(r.get("side") or ("SELL" if int(r.get("qty") or 0) < 0 else "BUY")).upper()
        bar_str, is_profit = _format_pl_bar(
            entry=entry_px,
            ltp=ltp_px,
            sl=sl_px,
            target=tp_px,
            side=side_str,
            pnl=pnl_val,
        )
        ws_pl.append([
            r.get("product", "MIS"),
            r.get("instrument", ""),
            side_str,
            r.get("qty", 0),
            entry_px,
            tp_px,
            ltp_px,
            sl_px,
            bar_str,
            round(pnl_val, 2),
            r.get("chg_pct", 0.0),
            r.get("strategy_name", ""),
            r.get("status", ""),
            r.get("date", ""),
            r.get("time_ist", ""),
        ])
        row_idx = ws_pl.max_row
        is_sell = side_str in ("SELL", "SHORT")
        ws_pl.cell(row=row_idx, column=3).font = Font(bold=True, size=9, color="B91C1C" if is_sell else "047857")
        ws_pl.cell(row=row_idx, column=3).fill = PatternFill(
            start_color="FCE8E6" if is_sell else "E6F4EA",
            end_color="FCE8E6" if is_sell else "E6F4EA",
            fill_type="solid",
        )
        bar_font = Font(bold=True, size=9, color="047857" if is_profit else "B91C1C")
        bar_fill = PatternFill(
            start_color="E6F4EA" if is_profit else "FCE8E6",
            end_color="E6F4EA" if is_profit else "FCE8E6",
            fill_type="solid",
        )
        ws_pl.cell(row=row_idx, column=9).font = bar_font
        ws_pl.cell(row=row_idx, column=9).fill = bar_fill
        ws_pl.cell(row=row_idx, column=9).alignment = Alignment(horizontal="center", vertical="center")
        ws_pl.cell(row=row_idx, column=10).font = Font(bold=True, size=10, color="047857" if is_profit else "B91C1C")
        status_str = str(r.get("status") or "").upper()
        if status_str in ("PROFIT_LOCK", "TARGET_HIT"):
            ws_pl.cell(row=row_idx, column=13).font = Font(bold=True, size=9, color="047857")
            ws_pl.cell(row=row_idx, column=13).fill = PatternFill(start_color="E6F4EA", end_color="E6F4EA", fill_type="solid")
        elif status_str == "SL_HIT":
            ws_pl.cell(row=row_idx, column=13).font = Font(bold=True, size=9, color="B91C1C")
            ws_pl.cell(row=row_idx, column=13).fill = PatternFill(start_color="FCE8E6", end_color="FCE8E6", fill_type="solid")

    total_row_idx = ws_pl.max_row + 1
    ws_pl.append([
        "TOTAL",
        f"Realized: {realized_total:+.2f} | Unrealized: {unrealized_total:+.2f}",
        "",
        "",
        "",
        "",
        "",
        "",
        "COMBINED TOTAL P&L",
        round(net_total, 2),
        "",
        "",
        "",
        "",
        "",
    ])
    total_fill = PatternFill(start_color="E2E8F0", end_color="E2E8F0", fill_type="solid")
    total_font = Font(bold=True, size=10, color="0F172A")
    for col_idx in range(1, len(PL_HEADERS) + 1):
        c = ws_pl.cell(row=total_row_idx, column=col_idx)
        c.fill = total_fill
        c.font = total_font

    if is_live and live_hhmm:
        ws_pl.oddHeader.right.text = f"LIVE AS OF {live_hhmm} IST"
    _autofit_columns(ws_pl)

    # 2. Executed Orders Sheet (stock-grouped chronologically)
    ws_ord = wb.create_sheet(title="Executed Orders")
    ws_ord.sheet_properties.tabColor = "6D28D9"
    _style_sheet(ws_ord, EXECUTED_HEADERS, header_color="0F172A")

    sorted_orders = _sort_executed_orders_stock_first(executed_orders)
    entry_avg_by_sym: Dict[str, float] = {}
    entry_side_by_sym: Dict[str, str] = {}
    for ord_d in sorted_orders:
        if not ord_d.get("is_exit") and str(ord_d.get("status") or "").upper() in ("FILLED", "COMPLETE"):
            sym_k = str(ord_d.get("tradingsymbol") or "")
            px_k = float(ord_d.get("average_fill_price") or ord_d.get("limit_price") or 0.0)
            if sym_k and px_k > 0:
                entry_avg_by_sym[sym_k] = px_k
                entry_side_by_sym[sym_k] = str(ord_d.get("side") or "BUY").upper()
    pl_pnl_by_sym = {
        str(r.get("instrument") or ""): float(r.get("pnl") or 0.0)
        for r in pl_rows
        if r.get("status") not in ("OPEN",)
    }

    for ord_d in sorted_orders:
        exec_price = float(ord_d.get("average_fill_price") or ord_d.get("limit_price") or ord_d.get("trigger_price") or 0.0)
        status_raw = str(ord_d.get("status") or "")
        status_label = "COMPLETE" if status_raw == "FILLED" else status_raw
        qty_str = f"{ord_d.get('filled_quantity', 0)}/{ord_d.get('quantity', 0)}"
        reason = ord_d.get("rejection_reason") or ord_d.get("exit_reason") or ("ENTRY" if not ord_d.get("is_exit") else "")
        if ord_d.get("is_exit") and status_label == "COMPLETE" and reason:
            sym_k = str(ord_d.get("tradingsymbol") or "")
            est_pnl = pl_pnl_by_sym.get(sym_k, 0.0)
            if est_pnl == 0.0 and sym_k in entry_avg_by_sym and exec_price > 0:
                ent_px = entry_avg_by_sym[sym_k]
                est_pnl = (exec_price - ent_px) if entry_side_by_sym.get(sym_k) == "BUY" else (ent_px - exec_price)
            reason = _normalize_pl_exit_status(reason, est_pnl)
        ws_ord.append([
            ord_d.get("_sort_date", ""),
            ord_d.get("_sort_time", ""),
            ord_d.get("side", ""),
            ord_d.get("tradingsymbol", ""),
            ord_d.get("product", "MIS"),
            qty_str,
            round(float(exec_price), 2),
            status_label,
            reason,
        ])

    if is_live and live_hhmm:
        ws_ord.oddHeader.right.text = f"LIVE AS OF {live_hhmm} IST"
    _autofit_columns(ws_ord)

    # 3. Rule Audit Sheet (Schema-Driven Master Rule Checklist + Violation Log)
    ws_audit = wb.create_sheet(title="Rule Audit")
    ws_audit.sheet_properties.tabColor = "0F766E"
    _style_sheet(ws_audit, RULE_AUDIT_HEADERS, header_color="0F172A")
    checklist = rule_checklist
    if checklist is None:
        try:
            from trading_engine.risk.bible_watchdog import BibleWatchdog

            checklist = BibleWatchdog().get_rule_checklist()
        except Exception:
            checklist = []

    for rule in checklist:
        status_val = str(rule.get("status") or "PASS").upper()
        v_msg = rule.get("last_violation") or rule.get("description") or ""
        ws_audit.append([
            rule.get("display_code") or rule.get("code", ""),
            rule.get("rule_id", ""),
            rule.get("category", ""),
            rule.get("title", ""),
            status_val,
            int(rule.get("violation_count") or 0),
            rule.get("last_violation_ist") or "—",
            v_msg,
        ])
        r_idx = ws_audit.max_row
        is_pass = status_val == "PASS"
        ws_audit.cell(row=r_idx, column=5).font = Font(bold=True, size=9, color="047857" if is_pass else "B91C1C")
        ws_audit.cell(row=r_idx, column=5).fill = PatternFill(
            start_color="E6F4EA" if is_pass else "FCE8E6",
            end_color="E6F4EA" if is_pass else "FCE8E6",
            fill_type="solid",
        )

    if rule_violations:
        ws_audit.append([])
        ws_audit.append(["LOG", "TIMESTAMP IST", "RULE ID", "SYMBOL", "SEVERITY", "MESSAGE", "", ""])
        for v in rule_violations:
            ws_audit.append([
                "VIOLATION",
                v.get("timestamp_ist", ""),
                v.get("rule_id", ""),
                v.get("symbol", ""),
                v.get("severity", "HIGH"),
                v.get("message", ""),
                "",
                "",
            ])

    if is_live and live_hhmm:
        ws_audit.oddHeader.right.text = f"LIVE AS OF {live_hhmm} IST"
    _autofit_columns(ws_audit)

    wb.remove(default_ws)
    return wb


def _workbook_to_bytes(wb: Workbook) -> bytes:
    buf = BytesIO()
    wb.save(buf)
    return buf.getvalue()


def archive_daily_reports(
    trade_date: date,
    funnel_logs: List[Dict[str, Any]],
    closed_trades: List[Any],
    open_positions: List[Any],
    orders: List[Any],
    ticks: Optional[Dict[str, Any]] = None,
    reports_dir: Optional[Path] = None,
    rule_checklist: Optional[List[Dict[str, Any]]] = None,
    rule_violations: Optional[List[Dict[str, Any]]] = None,
) -> Dict[str, Path]:
    """
    Writes finalized daily 5-tab Evaluation & 2-tab PL Report XLSX workbooks
    into date-wise folder YYYY/MM/YYYY-MM-DD/.
    """
    target_dir = date_folder_for(trade_date, reports_dir=reports_dir)
    target_dir.mkdir(parents=True, exist_ok=True)
    date_iso = trade_date.isoformat()

    eval_wb = build_evaluation_report_workbook(funnel_logs, is_live=False)
    eval_path = target_dir / f"Trillionaire_Evaluation_Report_{date_iso}.xlsx"
    eval_tmp = eval_path.with_suffix(".tmp.xlsx")
    eval_wb.save(eval_tmp)
    os.replace(eval_tmp, eval_path)

    pl_rows, real_tot, unreal_tot, net_tot = _prepare_pl_rows(closed_trades, open_positions, ticks=ticks)
    pl_wb = build_pl_report_workbook(
        pl_rows=pl_rows,
        executed_orders=list(orders or []),
        realized_total=real_tot,
        unrealized_total=unreal_tot,
        net_total=net_tot,
        is_live=False,
        rule_checklist=rule_checklist,
        rule_violations=rule_violations,
    )
    pl_path = target_dir / f"Trillionaire_PL_Report_{date_iso}.xlsx"
    pl_tmp = pl_path.with_suffix(".tmp.xlsx")
    pl_wb.save(pl_tmp)
    os.replace(pl_tmp, pl_path)

    logger.info(f"[XLSX ARCHIVE] Archived daily reports for {date_iso} -> {target_dir}")
    return {"evaluation": eval_path, "pl": pl_path}


def resolve_date_range(
    preset: str = "today",
    from_date: Optional[str] = None,
    to_date: Optional[str] = None,
    today: Optional[date] = None,
) -> Tuple[date, date]:
    """Resolves preset or custom range into inclusive (start_date, end_date) IST dates."""
    anchor = today or datetime.now(IST_TZ).date()
    p = (preset or "today").lower().strip()

    if p == "yesterday":
        y = anchor - timedelta(days=1)
        return y, y
    if p == "this_week":
        monday = anchor - timedelta(days=anchor.weekday())
        return monday, anchor
    if p == "this_month":
        return date(anchor.year, anchor.month, 1), anchor
    if p == "quarterly":
        q_start_month = ((anchor.month - 1) // 3) * 3 + 1
        return date(anchor.year, q_start_month, 1), anchor
    if p == "half_yearly":
        return anchor - timedelta(days=182), anchor
    if p == "yearly":
        return date(anchor.year, 1, 1), anchor
    if p == "five_years":
        try:
            start_5y = date(anchor.year - 5, anchor.month, anchor.day)
        except ValueError:
            start_5y = date(anchor.year - 5, anchor.month, 28)
        return start_5y, anchor
    if p == "custom":
        start_d = date.fromisoformat(from_date) if from_date else anchor
        end_d = date.fromisoformat(to_date) if to_date else anchor
        if start_d > end_d:
            start_d, end_d = end_d, start_d
        return start_d, end_d

    return anchor, anchor


def _read_archived_eval_logs(file_path: Path) -> List[Dict[str, Any]]:
    logs: List[Dict[str, Any]] = []
    if not file_path.exists():
        return logs
    wb = load_workbook(file_path, read_only=True, data_only=True)
    try:
        sheet = wb["All"] if "All" in wb.sheetnames else wb.active
        rows_iter = sheet.iter_rows(values_only=True)
        headers = next(rows_iter, None)
        if not headers:
            return logs
        for vals in rows_iter:
            if not any(vals):
                continue
            logs.append({
                "date_ist": str(vals[0] or ""),
                "timestamp_ist": str(vals[1] or ""),
                "stage": str(vals[2] or ""),
                "symbol": str(vals[3] or ""),
                "parent_index": str(vals[4] or ""),
                "regime": str(vals[5] or ""),
                "passed": str(vals[6] or "").upper() == "PASS",
                "close": vals[7],
                "vwap": vals[8],
                "ema200": vals[9],
                "rvol": vals[10],
                "reason": str(vals[11] or ""),
            })
    finally:
        wb.close()
    return logs


def _read_archived_pl_and_orders(file_path: Path) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    pl_rows: List[Dict[str, Any]] = []
    orders: List[Dict[str, Any]] = []
    if not file_path.exists():
        return pl_rows, orders
    wb = load_workbook(file_path, read_only=True, data_only=True)
    try:
        if "PL Report" in wb.sheetnames:
            ws_pl = wb["PL Report"]
            rows_iter = ws_pl.iter_rows(values_only=True)
            header_vals = list(next(rows_iter, None) or [])
            is_product_first = bool(header_vals and str(header_vals[0] or "").strip().lower() == "product")
            has_strategy_col = len(header_vals) >= 14 or any(
                str(h or "").strip().lower() == "strategy" for h in header_vals
            )
            for vals in rows_iter:
                if not any(vals) or str(vals[0] or "").upper() == "TOTAL":
                    continue
                if is_product_first:
                    has_side_col = len(header_vals) >= 15 or any(
                        str(h or "").strip().lower() == "side" for h in header_vals
                    )
                    if has_side_col:
                        q_val = int(vals[3] or 0)
                        side_v = str(vals[2] or ("SELL" if q_val < 0 else "BUY")).upper()
                        pl_rows.append({
                            "product": str(vals[0] or "MIS"),
                            "instrument": str(vals[1] or ""),
                            "side": side_v,
                            "qty": q_val,
                            "avg_price": float(vals[4] or 0.0),
                            "target_price": float(vals[5] or 0.0),
                            "ltp": float(vals[6] or 0.0),
                            "sl_price": float(vals[7] or 0.0),
                            "pnl": float(vals[9] or 0.0),
                            "chg_pct": float(vals[10] or 0.0),
                            "strategy_name": str(vals[11] or "") if len(vals) > 11 else "",
                            "status": str(vals[12] or "") if len(vals) > 12 else "",
                            "date": str(vals[13] or "") if len(vals) > 13 else "",
                            "time_ist": str(vals[14] or "") if len(vals) > 14 else "",
                        })
                    else:
                        q_val = int(vals[2] or 0)
                        pl_rows.append({
                            "product": str(vals[0] or "MIS"),
                            "instrument": str(vals[1] or ""),
                            "qty": q_val,
                            "side": "SELL" if q_val < 0 else "BUY",
                            "avg_price": float(vals[3] or 0.0),
                            "target_price": float(vals[4] or 0.0),
                            "ltp": float(vals[5] or 0.0),
                            "sl_price": float(vals[6] or 0.0),
                            "pnl": float(vals[8] or 0.0),
                            "chg_pct": float(vals[9] or 0.0),
                            "strategy_name": str(vals[10] or "") if len(vals) > 10 else "",
                            "status": str(vals[11] or "") if len(vals) > 11 else "",
                            "date": str(vals[12] or "") if len(vals) > 12 else "",
                        })
                elif has_strategy_col:
                    pl_rows.append({
                        "date": str(vals[0] or ""),
                        "product": str(vals[1] or "MIS"),
                        "instrument": str(vals[2] or ""),
                        "strategy_name": str(vals[3] or ""),
                        "side": str(vals[4] or ""),
                        "qty": int(vals[5] or 0),
                        "avg_price": float(vals[6] or 0.0),
                        "ltp": float(vals[7] or 0.0),
                        "sl_price": float(vals[8] or 0.0),
                        "target_price": float(vals[9] or 0.0),
                        "exit_price": vals[10] if vals[10] is not None else "",
                        "pnl": float(vals[11] or 0.0),
                        "chg_pct": float(vals[12] or 0.0),
                        "status": str(vals[13] or ""),
                    })
                else:
                    pl_rows.append({
                        "date": str(vals[0] or ""),
                        "product": str(vals[1] or "MIS"),
                        "instrument": str(vals[2] or ""),
                        "strategy_name": "",
                        "side": str(vals[3] or ""),
                        "qty": int(vals[4] or 0),
                        "avg_price": float(vals[5] or 0.0),
                        "ltp": float(vals[6] or 0.0),
                        "sl_price": float(vals[7] or 0.0),
                        "target_price": float(vals[8] or 0.0),
                        "exit_price": vals[9] if vals[9] is not None else "",
                        "pnl": float(vals[10] or 0.0),
                        "chg_pct": float(vals[11] or 0.0),
                        "status": str(vals[12] or ""),
                    })
        if "Executed Orders" in wb.sheetnames:
            ws_ord = wb["Executed Orders"]
            rows_iter = ws_ord.iter_rows(values_only=True)
            next(rows_iter, None)
            for vals in rows_iter:
                if not any(vals):
                    continue
                qty_raw = str(vals[5] or "0/0")
                filled_q, tot_q = (qty_raw.split("/", 1) + ["0"])[:2]
                status_str = str(vals[7] or "")
                reason_str = str(vals[8] or "")
                orders.append({
                    "date_ist": str(vals[0] or ""),
                    "time_ist": str(vals[1] or ""),
                    "created_at_ist": f"{vals[0]}T{vals[1]}+05:30" if vals[0] and vals[1] else "",
                    "side": str(vals[2] or ""),
                    "tradingsymbol": str(vals[3] or ""),
                    "product": str(vals[4] or "MIS"),
                    "filled_quantity": int(filled_q or 0),
                    "quantity": int(tot_q or filled_q or 0),
                    "average_fill_price": float(vals[6] or 0.0),
                    "status": "FILLED" if status_str == "COMPLETE" else status_str,
                    "is_exit": reason_str not in ("", "ENTRY"),
                    "exit_reason": reason_str if reason_str not in ("", "ENTRY") else None,
                })
    finally:
        wb.close()
    return pl_rows, orders


def export_reports_xlsx(
    preset: str = "today",
    report_type: str = "evaluation",
    engine: Optional[Any] = None,
    from_date: Optional[str] = None,
    to_date: Optional[str] = None,
    reports_dir: Optional[Path] = None,
    now_ist: Optional[datetime] = None,
) -> Tuple[bytes, str, bool, str]:
    """
    Exports multi-tab XLSX bytes for either `evaluation` (5 tabs) or `pl` (2 tabs) across any date range,
    combining archived YYYY/MM/YYYY-MM-DD/ folders with today's live in-memory data when applicable.
    Returns (xlsx_bytes, filename, is_live, live_hhmm_label).
    """
    now = now_ist or datetime.now(IST_TZ)
    today_d = now.date()
    start_d, end_d = resolve_date_range(preset=preset, from_date=from_date, to_date=to_date, today=today_d)

    includes_today = start_d <= today_d <= end_d
    is_live = includes_today and (time(9, 15) <= now.time() < time(15, 35))
    live_hhmm = now.strftime("%H%M")
    live_label = now.strftime("%H:%M IST")

    label = start_d.isoformat() if start_d == end_d else f"{start_d.isoformat()}_to_{end_d.isoformat()}"
    live_suffix = f"_LIVE_AS_OF_{live_hhmm}IST" if is_live else ""

    # Gather historical archived days strictly before today (and today too if already archived & engine empty)
    day_cursor = start_d
    archived_eval_logs: List[Dict[str, Any]] = []
    archived_pl_rows: List[Dict[str, Any]] = []
    archived_orders: List[Dict[str, Any]] = []

    while day_cursor <= end_d:
        day_dir = date_folder_for(day_cursor, reports_dir=reports_dir)
        d_iso = day_cursor.isoformat()
        if report_type == "evaluation":
            eval_file = day_dir / f"Trillionaire_Evaluation_Report_{d_iso}.xlsx"
            if eval_file.exists() and (day_cursor != today_d or engine is None or len(getattr(engine.strategy_runner, "funnel_logs", [])) == 0):
                archived_eval_logs.extend(_read_archived_eval_logs(eval_file))
        else:
            pl_file = day_dir / f"Trillionaire_PL_Report_{d_iso}.xlsx"
            if pl_file.exists() and (day_cursor != today_d or engine is None):
                rows_d, ords_d = _read_archived_pl_and_orders(pl_file)
                archived_pl_rows.extend(rows_d)
                archived_orders.extend(ords_d)
        day_cursor += timedelta(days=1)

    if report_type == "evaluation":
        live_logs: List[Dict[str, Any]] = []
        if includes_today and engine is not None and hasattr(engine, "strategy_runner"):
            live_logs = [
                row for row in list(getattr(engine.strategy_runner, "funnel_logs", []))
                if str(row.get("date_ist") or "") == today_d.isoformat()
            ]
        combined_logs = archived_eval_logs + live_logs
        wb = build_evaluation_report_workbook(combined_logs, is_live=is_live, live_hhmm=live_hhmm)
        filename = f"Trillionaire_Evaluation_Report_{label}{live_suffix}.xlsx"
        return _workbook_to_bytes(wb), filename, is_live, live_label

    # P&L + Executed Orders workbook
    live_pl_rows: List[Dict[str, Any]] = []
    live_orders: List[Dict[str, Any]] = []
    real_today = 0.0
    unreal_today = 0.0
    if includes_today and engine is not None and hasattr(engine, "order_manager"):
        om = engine.order_manager
        ticks_cache = getattr(om, "_latest_ticks", {})
        live_pl_rows, real_today, unreal_today, _ = _prepare_pl_rows(
            closed_trades=list(getattr(om, "closed_trades", [])),
            open_positions=list(getattr(om, "open_positions", {}).values()),
            ticks=ticks_cache,
        )
        live_orders = [_serialize_item(o) for o in getattr(om, "orders", {}).values()]

    combined_pl = archived_pl_rows + live_pl_rows
    hist_realized = round(
        sum(float(r.get("pnl") or 0.0) for r in archived_pl_rows if r.get("status") != "OPEN"),
        2,
    )
    real_tot = round(hist_realized + real_today, 2)
    unreal_tot = round(unreal_today, 2)
    net_tot = round(real_tot + unreal_tot, 2)
    combined_orders = archived_orders + live_orders

    wd = getattr(engine, "bible_watchdog", None) if engine is not None else None
    wb = build_pl_report_workbook(
        pl_rows=combined_pl,
        executed_orders=combined_orders,
        realized_total=real_tot,
        unrealized_total=unreal_tot,
        net_total=net_tot,
        is_live=is_live,
        live_hhmm=live_hhmm,
        rule_checklist=wd.get_rule_checklist() if wd is not None else None,
        rule_violations=wd.list_violations(limit=200) if wd is not None else None,
    )
    filename = f"Trillionaire_PL_Report_{label}{live_suffix}.xlsx"
    return _workbook_to_bytes(wb), filename, is_live, live_label
