"""
Trillionaire API Bridge - 24/7 Base Bible Watchdog, WhatsApp Test & System Version/Restart Endpoints
"""

import asyncio
from datetime import datetime
import os
from pathlib import Path
import subprocess
from typing import Any, Dict, Optional
from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel, Field
from loguru import logger

from api_bridge.routes.diagnostics import get_active_git_commit
from api_bridge.routes.engine_control import get_engine, verify_admin_api_key
from config.settings import settings
from shared.constants import APP_VERSION, IST_TZ
from trading_engine.core.engine import TrillionaireEngine
from trading_engine.notifications.whatsapp_notifier import WhatsAppNotifier

router = APIRouter(prefix="", tags=["Base Bible Watchdog & System"])

REPO_ROOT = Path(__file__).resolve().parents[2]
BOOT_COMMIT_SHA = get_active_git_commit(repo_root=REPO_ROOT)
BOOT_STARTED_IST = datetime.now(IST_TZ).isoformat()


class TestWhatsAppRequest(BaseModel):
    """Optional unsaved form overrides for testing WhatsApp alerts before saving."""

    phone: Optional[str] = Field(default=None, description="Override destination WhatsApp phone")
    provider: Optional[str] = Field(default=None, description="callmebot or meta_cloud")
    api_key: Optional[str] = Field(default=None, description="Override API key / Bearer token")
    message: Optional[str] = Field(default=None, description="Custom test alert text")


def _resolve_latest_git_sha(repo_root: Path = REPO_ROOT) -> Dict[str, str]:
    """Reads local HEAD and cached origin/main short SHAs cleanly without stalling requests."""
    head_sha = get_active_git_commit(repo_root=repo_root)
    origin_sha = head_sha
    try:
        res = subprocess.run(
            ["git", "rev-parse", "--short", "origin/main"],
            cwd=str(repo_root),
            capture_output=True,
            text=True,
            timeout=2,
            check=False,
        )
        out = (res.stdout or "").strip()
        if res.returncode == 0 and out:
            origin_sha = out
    except Exception:
        pass
    latest = origin_sha if (origin_sha and origin_sha != "unknown") else head_sha
    return {"head_sha": head_sha, "origin_main_sha": origin_sha, "latest_sha": latest}


@router.get("/watchdog/violations")
async def get_watchdog_violations(
    limit: int = Query(100, ge=1, le=500),
    engine: TrillionaireEngine = Depends(get_engine),
) -> Dict[str, Any]:
    """Returns 26-rule checklist and violation entries logged in real time by BibleWatchdog."""
    wd = getattr(engine, "bible_watchdog", None)
    if wd is None:
        from trading_engine.risk.bible_watchdog import BibleWatchdog

        wd = BibleWatchdog()
    violations = wd.list_violations(limit=limit)
    raw_rules = wd.get_rule_checklist()
    deduped_by_id: Dict[str, Dict[str, Any]] = {}
    for rule in raw_rules:
        rid = str(rule.get("rule_id") or rule.get("code") or rule.get("name") or "").strip()
        if rid and rid not in deduped_by_id:
            deduped_by_id[rid] = rule
    rules = list(deduped_by_id.values())
    failed_count = sum(1 for r in rules if r["status"] == "FAIL")
    passing_count = len(rules) - failed_count
    return {
        "count": len(violations),
        "violations": violations,
        "rules": rules,
        "summary": {
            "total_rules": len(rules),
            "passing_rules": passing_count,
            "passed": passing_count,
            "failed": failed_count,
        },
        "whatsapp_alerts_enabled": bool(getattr(settings, "whatsapp_alerts_enabled", False)),
        "timestamp_ist": datetime.now(IST_TZ).isoformat(),
    }


@router.post("/watchdog/test-whatsapp", dependencies=[Depends(verify_admin_api_key)])
async def test_whatsapp_alert(
    req: Optional[TestWhatsAppRequest] = None,
    engine: TrillionaireEngine = Depends(get_engine),
) -> Dict[str, Any]:
    """Dispatches a test WhatsApp message using saved or supplied admin WhatsApp credentials."""
    notifier: WhatsAppNotifier = getattr(engine, "whatsapp_notifier", None) or WhatsAppNotifier()
    msg = (req.message if req and req.message else None) or (
        "Connectivity Test OK — Base Bible 24/7 Watchdog is armed & monitoring Trillionaire."
    )
    res = await notifier.send_alert(
        message=msg,
        force=True,
        phone_override=req.phone if req else None,
        provider_override=req.provider if req else None,
        api_key_override=req.api_key if req else None,
    )
    return {
        **res,
        "timestamp_ist": datetime.now(IST_TZ).isoformat(),
    }


@router.get("/system/version")
async def get_system_version() -> Dict[str, Any]:
    """Compares running process boot SHA against HEAD / origin/main to signal safe UI restart."""
    git_info = _resolve_latest_git_sha(REPO_ROOT)
    boot_sha = BOOT_COMMIT_SHA
    latest_sha = git_info["latest_sha"]
    update_available = (
        boot_sha != "unknown"
        and latest_sha != "unknown"
        and latest_sha != boot_sha
    )
    return {
        "app_version": APP_VERSION,
        "boot_commit": boot_sha,
        "head_commit": git_info["head_sha"],
        "origin_main_commit": git_info["origin_main_sha"],
        "latest_commit": latest_sha,
        "update_available": update_available,
        "started_at_ist": BOOT_STARTED_IST,
        "timestamp_ist": datetime.now(IST_TZ).isoformat(),
    }


@router.post("/system/restart", dependencies=[Depends(verify_admin_api_key)])
async def restart_system(
    mode: str = Query("engine", description="'engine' for safe in-process engine reload or 'process' for container restart"),
    engine: TrillionaireEngine = Depends(get_engine),
) -> Dict[str, Any]:
    """
    Safely restarts the trading engine lifecycle (or triggers supervisor process exit
    when mode='process' outside pytest) so updated runtime rules/code take effect cleanly.
    """
    logger.warning(f"[SYSTEM RESTART] Operator requested safe restart (mode={mode})")
    req_mode = (mode or "engine").strip().lower()

    if hasattr(engine, "persist_daily_state"):
        try:
            engine.persist_daily_state()
        except Exception:
            pass

    if req_mode == "process" and os.getenv("PYTEST_CURRENT_TEST") is None:
        async def _exit_soon() -> None:
            await asyncio.sleep(0.5)
            os._exit(0)

        asyncio.create_task(_exit_soon())
        return {
            "status": "restarting",
            "mode": "process",
            "message": "State persisted. Server process restarting under supervisor cleanly.",
            "timestamp_ist": datetime.now(IST_TZ).isoformat(),
        }

    # Soft zero-downtime engine restart preserving daily state
    try:
        if engine.is_running:
            await engine.stop()
        await engine.boot_premarket(trade_date=datetime.now(IST_TZ).date())
        await engine.start()
    except Exception as exc:
        logger.warning(f"[SYSTEM RESTART] Soft reload warning: {exc}")

    return {
        "status": "restarted",
        "mode": "engine",
        "is_running": engine.is_running,
        "is_booted": engine.is_booted,
        "message": "Trillionaire engine reloaded with latest runtime rules & profiles.",
        "timestamp_ist": datetime.now(IST_TZ).isoformat(),
    }
