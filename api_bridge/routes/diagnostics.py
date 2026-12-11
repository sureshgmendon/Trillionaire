"""
Trillionaire API Bridge - Zero-SSH Diagnostics Bundle & Telegram Webhook Endpoints
Provides:
1. GET /api/v1/diagnostics/bundle (X-API-Key Protected):
   Structured JSON & downloadable plain-text health, risk, funnel, order/position,
   git SHA, and redacted log report (excluding healthcheck probes).
2. POST /api/v1/telegram/webhook:
   Receives inbound Telegram Bot API updates and routes /check, /diag, /status,
   /positions, and /kill through TelegramNotifier.
"""

import os
from pathlib import Path
import re
import subprocess
from typing import Any, Dict, List, Optional, Tuple
from datetime import datetime
from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import JSONResponse, PlainTextResponse
from loguru import logger

from api_bridge.routes.engine_control import get_engine, verify_admin_api_key
from config.settings import settings
from shared.constants import APP_NAME, APP_VERSION, IST_TZ
from shared.enums import OrderStatus
from trading_engine.core.engine import TrillionaireEngine

router = APIRouter(prefix="", tags=["Zero-SSH Diagnostics"])

REPO_ROOT = Path(__file__).resolve().parents[2]
_HEALTHCHECK_PATTERN = re.compile(r"(/api/v1/health\b|GET\s+/health\b|healthcheck)", re.IGNORECASE)

_SENSITIVE_KV_PATTERN = re.compile(
    r"(?i)"
    r"((?:x-api-key|authorization|kite_api_key|kite_api_secret|kite_access_token|"
    r"kite_totp_secret|kite_password|gemini_api_key|news_api_key|telegram_bot_token|whatsapp_api_key|"
    r"trillionaire_admin_key|api_key|api_secret|access_token|request_token|"
    r"totp_secret|enctoken|secret_key|password)[\"']?\s*(?:=|:)\s*[\"']?)"
    r"([^\s\"',;\}\]]+)"
)
_AUTH_HEADER_PATTERN = re.compile(
    r"(?i)(authorization\s*[:=]\s*(?:bearer|token)\s+)([^\s\"',;]+)"
)
_KITE_TOKEN_PAIR_PATTERN = re.compile(
    r"(?i)\b((?:token|enctoken)\s+)[A-Za-z0-9._-]+:[A-Za-z0-9._-]+"
)
_TELEGRAM_URL_PATTERN = re.compile(r"(https://api\.telegram\.org/bot)([^/\s\"']+)")
_TELEGRAM_TOKEN_PATTERN = re.compile(r"\b\d{6,12}:[A-Za-z0-9_-]{25,}\b")
_GEMINI_KEY_PATTERN = re.compile(r"\bAIza[0-9A-Za-z_-]{20,}\b")

_telegram_notifier_ref: Optional[Any] = None


def set_telegram_notifier(notifier: Optional[Any]) -> None:
    """Stores active TelegramNotifier singleton for incoming webhook dispatch."""
    global _telegram_notifier_ref
    _telegram_notifier_ref = notifier


def get_telegram_notifier() -> Optional[Any]:
    """Returns active TelegramNotifier instance if initialized."""
    return _telegram_notifier_ref


def redact_secrets(text: str) -> str:
    """
    Strictly scrubs API keys, Kite credentials/access tokens, Telegram bot tokens,
    Gemini keys, passwords, and admin secrets from diagnostic logs/output.
    """
    if not text:
        return ""

    scrubbed = _TELEGRAM_URL_PATTERN.sub(r"\1***REDACTED***", text)
    scrubbed = _AUTH_HEADER_PATTERN.sub(r"\1***REDACTED***", scrubbed)
    scrubbed = _KITE_TOKEN_PAIR_PATTERN.sub(r"\1***REDACTED***", scrubbed)
    scrubbed = _SENSITIVE_KV_PATTERN.sub(r"\1***REDACTED***", scrubbed)
    scrubbed = _TELEGRAM_TOKEN_PATTERN.sub("***REDACTED***", scrubbed)
    scrubbed = _GEMINI_KEY_PATTERN.sub("***REDACTED***", scrubbed)

    # Also scrub exact live runtime credential values as defense-in-depth
    secret_attrs = (
        "kite_api_key",
        "kite_api_secret",
        "kite_access_token",
        "kite_totp_secret",
        "kite_password",
        "gemini_api_key",
        "news_api_key",
        "telegram_bot_token",
        "whatsapp_api_key",
        "trillionaire_admin_key",
    )
    for attr in secret_attrs:
        val = getattr(settings, attr, None)
        if isinstance(val, str):
            clean = val.strip()
            if len(clean) >= 4 and not clean.startswith("your_"):
                scrubbed = scrubbed.replace(clean, "***REDACTED***")

    return scrubbed


def get_active_git_commit(repo_root: Path = REPO_ROOT) -> str:
    """Resolves active short Git commit SHA safely without failing if .git is absent."""
    try:
        res = subprocess.run(
            ["git", "rev-parse", "--short", "HEAD"],
            cwd=str(repo_root),
            capture_output=True,
            text=True,
            timeout=3,
            check=False,
        )
        sha = (res.stdout or "").strip()
        if res.returncode == 0 and sha:
            return sha
    except Exception:
        pass
    env_sha = os.getenv("GIT_COMMIT_SHA", "").strip()
    return env_sha[:12] if env_sha else "unknown"


def _tail_non_healthcheck_lines(file_path: Path, max_lines: int = 150) -> List[str]:
    """Reads trailing non-healthcheck log lines cleanly and redacts secrets."""
    if not file_path.exists() or not file_path.is_file():
        return []
    try:
        raw_lines = file_path.read_text(encoding="utf-8", errors="replace").splitlines()
    except Exception as exc:
        return [f"[LOG READ ERROR] {file_path.name}: {exc}"]

    filtered = [ln for ln in raw_lines if ln.strip() and not _HEALTHCHECK_PATTERN.search(ln)]
    tail = filtered[-max_lines:]
    return [redact_secrets(ln) for ln in tail]


def collect_recent_logs(
    logs_dir: Optional[Path] = None,
    max_lines: int = 150,
) -> Tuple[List[str], List[str]]:
    """
    Collects up to `max_lines` non-healthcheck lines from general `logs/*.log` files
    plus `logs/autodeploy.log` separately, with all secrets redacted.
    """
    target_dir = logs_dir or (REPO_ROOT / "logs")
    if not target_dir.exists() or not target_dir.is_dir():
        return [], []

    autodeploy_path = target_dir / "autodeploy.log"
    autodeploy_lines = _tail_non_healthcheck_lines(autodeploy_path, max_lines=max_lines)

    log_files = sorted(
        (
            p
            for p in target_dir.glob("*.log")
            if p.is_file() and p.name.lower() != "autodeploy.log"
        ),
        key=lambda p: p.stat().st_mtime,
    )
    combined_general: List[str] = []
    for lf in log_files:
        file_lines = _tail_non_healthcheck_lines(lf, max_lines=max_lines)
        if file_lines:
            if len(log_files) > 1:
                combined_general.extend(f"[{lf.name}] {ln}" for ln in file_lines)
            else:
                combined_general.extend(file_lines)

    return combined_general[-max_lines:], autodeploy_lines


def build_diagnostic_bundle(
    engine: TrillionaireEngine,
    repo_root: Path = REPO_ROOT,
    logs_dir: Optional[Path] = None,
    max_log_lines: int = 150,
) -> Tuple[Dict[str, Any], str]:
    """
    Constructs a structured JSON diagnostic snapshot AND formatted plain-text
    diagnostic report for one-click download and Telegram `/check` | `/diag`.
    """
    now_ist = datetime.now(IST_TZ)
    filename = f"trillionaire_diagnostics_{now_ist.strftime('%Y-%m-%d_%H%M')}.txt"
    git_commit = get_active_git_commit(repo_root=repo_root)

    st = engine.get_status() if hasattr(engine, "get_status") else {}
    om = getattr(engine, "order_manager", None)
    rg = getattr(engine, "risk_gatekeeper", None)
    sr = getattr(engine, "strategy_runner", None)

    open_positions = (
        [pos.model_dump(mode="json") for pos in om.open_positions.values()]
        if om is not None and hasattr(om, "open_positions")
        else []
    )
    all_orders = (
        list(om.orders.values())
        if om is not None and hasattr(om, "orders")
        else []
    )
    pending_statuses = {
        OrderStatus.OPEN.value,
        OrderStatus.TRIGGER_PENDING.value,
        OrderStatus.PENDING_NEW.value,
        OrderStatus.PARTIALLY_FILLED.value,
        "TRIGGER_PENDING",
    }
    active_orders = [
        o.model_dump(mode="json")
        for o in all_orders
        if (o.status.value if hasattr(o.status, "value") else str(o.status)) in pending_statuses
    ]

    closed_trades = list(getattr(om, "closed_trades", []) or [])
    winners = sum(1 for t in closed_trades if float(getattr(t, "realized_pnl", 0.0)) > 0)
    losers = sum(1 for t in closed_trades if float(getattr(t, "realized_pnl", 0.0)) < 0)
    realized_total = (
        round(sum(float(getattr(t, "realized_pnl", 0.0)) for t in closed_trades), 2)
        if closed_trades
        else float(st.get("daily_realized_pnl", getattr(rg, "realized_daily_pnl", 0.0)))
    )
    unrealized_total = float(
        st.get(
            "daily_unrealized_pnl",
            sum(float(p.get("unrealized_pnl", 0.0)) for p in open_positions),
        )
    )
    daily_mtm = round(realized_total + unrealized_total, 2)

    milestones = st.get("milestones") or (
        engine.get_lifecycle_milestones() if hasattr(engine, "get_lifecycle_milestones") else {}
    )
    funnel_metrics = st.get("funnel_metrics") or getattr(
        sr,
        "funnel_metrics",
        {
            "candles_evaluated": 0,
            "passed_stock_rule": 0,
            "passed_sector_filter": 0,
            "signals_emitted": 0,
        },
    )

    risk_state = {
        "tier_name": getattr(rg, "tier_name", st.get("capital_tier", "UNKNOWN")),
        "allocated_capital": float(getattr(rg, "allocated_capital", st.get("allocated_capital", 0.0))),
        "realized_pnl": realized_total,
        "unrealized_pnl": round(unrealized_total, 2),
        "daily_mtm": daily_mtm,
        "kill_switch_tripped": bool(getattr(rg, "kill_switch_active", st.get("kill_switch_active", False))),
        "profit_lock_armed": bool(getattr(rg, "profit_lock_armed", st.get("profit_lock_armed", False))),
        "risk_per_trade_pct": float(getattr(rg, "risk_per_trade_pct", st.get("risk_per_trade_pct", 0.0))),
        "max_daily_trades": int(getattr(rg, "max_daily_trades", getattr(settings, "max_daily_trades", 0))),
        "open_positions_count": len(open_positions),
    }

    closed_trades_summary = {
        "count": len(closed_trades),
        "winners": winners,
        "losers": losers,
        "realized_pnl": realized_total,
        "recent_trades": [t.model_dump(mode="json") for t in closed_trades[-25:]],
    }

    engine_logs, autodeploy_logs = collect_recent_logs(
        logs_dir=logs_dir or (repo_root / "logs"),
        max_lines=max_log_lines,
    )

    payload: Dict[str, Any] = {
        "app_name": APP_NAME,
        "version": APP_VERSION,
        "filename": filename,
        "timestamp_ist": now_ist.isoformat(),
        "git_commit": git_commit,
        "engine": {
            "is_running": bool(st.get("is_running", getattr(engine, "is_running", False))),
            "is_booted": bool(st.get("is_booted", getattr(engine, "is_booted", False))),
            "trading_mode": st.get("trading_mode", "UNKNOWN"),
            "data_feeder": st.get("data_feeder", "ZERODHA_KITE"),
            "trading_paused": bool(st.get("trading_paused", getattr(engine, "trading_paused", False))),
            "token_expired": bool(st.get("token_expired", False)),
            "ticker_reconnecting": bool(st.get("ticker_reconnecting", False)),
            "active_stocks_count": len(getattr(sr, "profiles", {}) or {}),
            "milestones": milestones,
            "funnel_metrics": funnel_metrics,
        },
        "risk_gatekeeper": risk_state,
        "open_positions": open_positions,
        "active_orders": active_orders,
        "orders_total_count": len(all_orders),
        "closed_trades_summary": closed_trades_summary,
        "logs": {
            "engine_logs": engine_logs,
            "autodeploy_logs": autodeploy_logs,
        },
    }

    lines_out: List[str] = [
        "=" * 78,
        f"TRILLIONAIRE DIAGNOSTIC BUNDLE | {APP_NAME} v{APP_VERSION}",
        "=" * 78,
        f"Generated IST   : {now_ist.strftime('%Y-%m-%d %H:%M:%S %Z')}",
        f"Git Commit SHA  : {git_commit}",
        f"Engine Running  : {payload['engine']['is_running']} (Booted={payload['engine']['is_booted']}, Paused={payload['engine']['trading_paused']})",
        f"Trading Mode    : {payload['engine']['trading_mode']} | Feeder={payload['engine']['data_feeder']}",
        f"Active Universe : {payload['engine']['active_stocks_count']} symbols | TokenExpired={payload['engine']['token_expired']} | Reconnecting={payload['engine']['ticker_reconnecting']}",
        "",
        "--- PIPELINE READINESS MILESTONES ---",
    ]
    for k, v in milestones.items():
        lines_out.append(f"  {k:<22}: {'READY' if v else 'PENDING'}")

    lines_out.extend(
        [
            "",
            "--- FUNNEL METRICS ---",
            f"  candles_evaluated    : {funnel_metrics.get('candles_evaluated', 0)}",
            f"  passed_stock_rule    : {funnel_metrics.get('passed_stock_rule', 0)}",
            f"  passed_sector_filter : {funnel_metrics.get('passed_sector_filter', 0)}",
            f"  signals_emitted      : {funnel_metrics.get('signals_emitted', 0)}",
            "",
            "--- PORTFOLIO RISK GATEKEEPER ---",
            f"  Tier / Capital       : {risk_state['tier_name']} | Rs.{risk_state['allocated_capital']:,.2f}",
            f"  Realized PnL         : Rs.{risk_state['realized_pnl']:,.2f}",
            f"  Unrealized PnL       : Rs.{risk_state['unrealized_pnl']:,.2f}",
            f"  Daily Total MTM      : Rs.{risk_state['daily_mtm']:,.2f}",
            f"  Kill Switch Tripped  : {risk_state['kill_switch_tripped']} | ProfitLock Armed: {risk_state['profit_lock_armed']}",
            "",
            f"--- OPEN POSITIONS ({len(open_positions)}) ---",
        ]
    )
    if open_positions:
        for p in open_positions:
            lines_out.append(
                f"  {p.get('tradingsymbol')} {p.get('side')} qty={p.get('quantity')} "
                f"entry={p.get('average_entry_price')} ltp={p.get('ltp')} "
                f"sl={p.get('stop_loss')} tp={p.get('target_price')} "
                f"uPnL={p.get('unrealized_pnl')} conf={p.get('confidence')}"
            )
    else:
        lines_out.append("  (none)")

    lines_out.append("")
    lines_out.append(f"--- ACTIVE / PENDING ORDERS ({len(active_orders)} pending / {len(all_orders)} total) ---")
    if active_orders:
        for o in active_orders:
            lines_out.append(
                f"  {o.get('tradingsymbol')} {o.get('side')} {o.get('order_type')} qty={o.get('quantity')} "
                f"status={o.get('status')} trig={o.get('trigger_price')} lim={o.get('limit_price')}"
            )
    else:
        lines_out.append("  (none)")

    lines_out.extend(
        [
            "",
            f"--- CLOSED TRADES SUMMARY (count={closed_trades_summary['count']}, W={winners}, L={losers}, Realized=Rs.{realized_total:,.2f}) ---",
        ]
    )
    if closed_trades_summary["recent_trades"]:
        for t in closed_trades_summary["recent_trades"][-10:]:
            lines_out.append(
                f"  {t.get('symbol')} {t.get('side')} qty={t.get('filled_qty')} "
                f"in={t.get('entry_price')} out={t.get('actual_exit_price')} "
                f"pnl={t.get('realized_pnl')} reason={t.get('exit_reason')}"
            )
    else:
        lines_out.append("  (none)")

    lines_out.append("")
    lines_out.append(f"--- RECENT AUTODEPLOY LOGS ({len(autodeploy_logs)} lines) ---")
    lines_out.extend(autodeploy_logs if autodeploy_logs else ["  (logs/autodeploy.log not found or empty)"])

    lines_out.append("")
    lines_out.append(f"--- RECENT ENGINE LOGS (last {len(engine_logs)} non-healthcheck lines) ---")
    lines_out.extend(engine_logs if engine_logs else ["  (no recent non-healthcheck log files in logs/)"])
    lines_out.append("=" * 78)

    report_text = redact_secrets("\n".join(lines_out))
    payload["report_text"] = report_text
    return payload, report_text


@router.get("/diagnostics/bundle")
async def get_diagnostics_bundle(
    request: Request,
    format: Optional[str] = Query(None, description="Output format: 'json' or 'text'"),
    lines: int = Query(150, ge=10, le=1000, description="Max trailing non-healthcheck log lines"),
    _: None = Depends(verify_admin_api_key),
    engine: TrillionaireEngine = Depends(get_engine),
):
    """
    Returns a complete zero-SSH diagnostic bundle (JSON by default, or downloadable
    plain-text report via ?format=text or Accept: text/plain) with secrets redacted.
    """
    payload, report_text = build_diagnostic_bundle(engine=engine, max_log_lines=lines)
    filename = payload["filename"]

    fmt = (format or "").strip().lower()
    accept_hdr = (request.headers.get("accept") or "").lower()
    wants_text = fmt == "text" or (not fmt and "text/plain" in accept_hdr and "application/json" not in accept_hdr)

    if wants_text:
        return PlainTextResponse(
            content=report_text,
            media_type="text/plain; charset=utf-8",
            headers={
                "Content-Disposition": f'attachment; filename="{filename}"',
                "Access-Control-Expose-Headers": "Content-Disposition",
            },
        )

    return JSONResponse(
        content=payload,
        headers={
            "X-Diagnostic-Filename": filename,
            "Access-Control-Expose-Headers": "X-Diagnostic-Filename",
        },
    )


@router.post("/telegram/webhook")
async def telegram_webhook_handler(
    update: Dict[str, Any],
    engine: TrillionaireEngine = Depends(get_engine),
) -> Dict[str, Any]:
    """Inbound Telegram webhook receiver routing /check, /diag, /status, /positions, /kill."""
    notifier = _telegram_notifier_ref
    if notifier is None:
        from trading_engine.core.telegram_bot import TelegramNotifier

        notifier = TelegramNotifier(engine=engine)
        set_telegram_notifier(notifier)
    elif getattr(notifier, "engine", None) is None:
        notifier.set_engine(engine)

    reply = await notifier.process_webhook_update(update)
    return {"ok": True, "handled": reply is not None, "reply_preview": (reply or "")[:120]}
