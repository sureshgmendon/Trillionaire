import asyncio
import os
import signal
"""
Trillionaire API Bridge - Settings & Engine Lifecycle Control REST Endpoints
Provides administrative control over runtime configuration, credentials, capital tiers,
and engine startup/shutdown directly from the Next.js Cockpit.
"""

from datetime import datetime
from typing import Any, Dict, List, Optional
from fastapi import APIRouter, Depends, Header, HTTPException, Query, status
from fastapi.responses import JSONResponse, RedirectResponse
from pydantic import BaseModel, Field
from loguru import logger

from api_bridge.routes.engine_control import get_engine, verify_admin_api_key
from config.settings import (
    _apply_runtime_dict_to_settings,
    persist_env_updates,
    persist_runtime_rules_json,
    persist_runtime_settings_to_redis,
    reload_settings_from_env,
    settings,
    sync_runtime_rules_from_json,
    sync_runtime_settings_from_redis,
)
from shared.constants import IST_TZ
from shared.enums import DataFeederType, TradingMode
from trading_engine.core.engine import TrillionaireEngine



def _load_env_map() -> dict:

    env_map = {}

    for path in ["/opt/trillionaire/.env", ".env"]:

        try:

            with open(path, encoding="utf-8") as f:

                for ln in f:

                    ln = ln.strip()

                    if ln and not ln.startswith("#") and "=" in ln:

                        k, v = ln.split("=", 1)

                        env_map[k.strip()] = v.strip().strip('"').strip("'")

            if env_map:

                break

        except Exception:

            pass

    return env_map


router = APIRouter(prefix="", tags=["Settings & Lifecycle Control"])


def mask_secret(val: Optional[str], visible_chars: int = 4) -> str:
    """Masks sensitive API secrets for secure telemetry inspection."""
    if not val or val.startswith("your_") or len(val.strip()) == 0:
        return ""
    clean_val = val.strip()
    if len(clean_val) <= visible_chars:
        return "*" * len(clean_val)
    return clean_val[:visible_chars] + "****"


def is_credential_configured(val: Optional[str]) -> bool:
    """Determines if a credential string is non-empty and non-placeholder."""
    if not val:
        return False
    clean = val.strip()
    return len(clean) > 0 and not clean.startswith("your_")


# -----------------------------------------------------------------------------
# Request & Response Schemas
# -----------------------------------------------------------------------------

class UpdateSettingsRequest(BaseModel):
    """Payload schema for updating runtime settings and broker credentials."""
    kite_api_key: Optional[str] = Field(default=None, description="Zerodha Kite Connect API Key")
    kite_api_secret: Optional[str] = Field(default=None, description="Zerodha Kite Connect API Secret")
    kite_user_id: Optional[str] = Field(default=None, description="Zerodha Client Login User ID")
    kite_password: Optional[str] = Field(default=None, description="Zerodha Client Password")
    kite_totp_secret: Optional[str] = Field(default=None, description="Base32 TOTP Secret Key")
    gemini_api_key: Optional[str] = Field(default=None, description="Google Gemini API Key for Sentinel")
    telegram_bot_token: Optional[str] = Field(default=None, description="Telegram Bot API Token")
    telegram_chat_id: Optional[str] = Field(default=None, description="Telegram Chat ID")
    whatsapp_phone: Optional[str] = Field(default=None, description="Admin WhatsApp phone number (+91...)")
    whatsapp_provider: Optional[str] = Field(default=None, description="WhatsApp provider: callmebot or meta_cloud")
    whatsapp_api_key: Optional[str] = Field(default=None, description="CallMeBot or Meta WhatsApp Cloud API Key")
    whatsapp_alerts_enabled: Optional[bool] = Field(default=None, description="Enable Base Bible Watchdog WhatsApp alerts")
    trading_mode: Optional[TradingMode] = Field(default=None, description="REPLAY, PAPER, or LIVE")
    data_feeder: Optional[DataFeederType] = Field(default=DataFeederType.ZERODHA_KITE, description="ZERODHA_KITE")
    active_capital_tier: Optional[str] = Field(default=None, description="Tier key in capital_tiers.yaml")
    allocated_capital: Optional[float] = Field(default=None, gt=0, description="Custom paper/live allocated capital override")
    risk_per_trade_pct: Optional[float] = Field(default=None, gt=0, le=10.0, description="Risk per trade percentage override")
    max_daily_trades: Optional[int] = Field(default=None, ge=0, le=500, description="Max daily trades (0 = unlimited)")
    max_open_positions: Optional[int] = Field(default=None, ge=1, le=50, description="Max concurrent open main positions")
    max_positions: Optional[int] = Field(default=None, ge=1, le=50, description="Alias for max_open_positions")
    max_scalp_positions: Optional[int] = Field(default=None, ge=0, le=20, description="Max concurrent Quick Scalp slots")
    max_position_value_inr: Optional[float] = Field(default=None, gt=0, description="Max single-position notional cap (INR)")
    max_single_trade_notional: Optional[float] = Field(default=None, gt=0, description="Alias for max_position_value_inr")
    min_stock_price: Optional[float] = Field(default=None, ge=0, description="Minimum share price (INR) allowed across all strategies")
    max_stock_price: Optional[float] = Field(default=None, gt=0, description="Maximum share price (INR) allowed across all strategies")
    min_trade_price: Optional[float] = Field(default=None, ge=0, description="Minimum share price (INR) alias")
    max_trade_price: Optional[float] = Field(default=None, gt=0, description="Maximum share price (INR) alias")
    min_daily_adr: Optional[float] = Field(default=None, ge=0, description="Minimum 14-day daily ADR / swing (INR)")
    min_daily_adr_rupees: Optional[float] = Field(default=None, ge=0, description="Alias for min_daily_adr")
    min_entry_confidence: Optional[float] = Field(default=None, ge=0.0, le=100.0, description="Min signal confidence (0.60-1.0 or 60-100)")
    high_confidence_threshold: Optional[float] = Field(default=None, ge=0.5, le=100.0, description="High conviction ride threshold (0.80 or 80)")
    enforce_top20_watchlist: Optional[bool] = Field(default=None, description="Restrict trading strictly to Top 20 Nifty 50 watchlist")
    enable_profit_lock: Optional[bool] = Field(default=None, description="Enable +Rs.5,000 (+1.0%) Profit-Lock & +Rs.6,000 Bonus Ladder")
    enable_trend_strategy: Optional[bool] = Field(default=None, description="Enable TREND_MOMENTUM strategy")
    enable_trend_momentum: Optional[bool] = Field(default=None, description="Alias for enable_trend_strategy")
    enable_mean_reversion_strategy: Optional[bool] = Field(default=None, description="Enable MEAN_REVERSION strategy")
    enable_mean_reversion: Optional[bool] = Field(default=None, description="Alias for enable_mean_reversion_strategy")
    enable_rvol_breakout_strategy: Optional[bool] = Field(default=None, description="Enable HIGH_RVOL_BREAKOUT strategy")
    enable_high_rvol_breakout: Optional[bool] = Field(default=None, description="Alias for enable_rvol_breakout_strategy")
    enable_gap_fill_strategy: Optional[bool] = Field(default=None, description="Enable MORNING_GAP_FILL strategy")
    enable_morning_gap_fill: Optional[bool] = Field(default=None, description="Alias for enable_gap_fill_strategy")
    enable_profit_trade_manager: Optional[bool] = Field(default=None, description="Enable Profit-Only Active Trade Manager")
    enable_profit_only_watcher: Optional[bool] = Field(default=None, description="Alias for enable_profit_trade_manager")
    enable_partial_booking: Optional[bool] = Field(default=None, description="Enable 50% Partial Profit Booking at +1R")
    enable_lunch_volume_filter: Optional[bool] = Field(default=None, description="Require RVOL >= 2.0 between 11:45 and 13:15 IST")
    enable_vision_filter: Optional[bool] = Field(default=None, description="Enable Gemini Vision chart trap filter")
    enable_nifty50_scalp: Optional[bool] = Field(default=None, description="Enable Parallel NIFTY 50 Quick Scalp (M1 VWAP Pullback)")
    enable_early_trend_exit: Optional[bool] = Field(default=None, description="Exit open position early on M5 close if stock crosses back across VWAP and parent sector flips against position")
    entry_start_time_ist: Optional[str] = Field(default=None, description="Opening bell entry start time in IST ('09:25' or '09:30')")
    enable_pair_trading_strategy: Optional[bool] = Field(default=None, description="Enable PAIR_TRADING strategy")
    enable_deep_stock_forecast: Optional[bool] = Field(default=None, description="Enable DEEP_STOCK_FORECAST strategy")
    deep_stock_live_symbols: Optional[List[str]] = Field(default=None, description="Symbols enabled for DEEP_STOCK_FORECAST")
    pair_max_open_pairs: Optional[int] = Field(default=None, ge=1, le=20, description="Max concurrent open twin pairs")
    pair_gap_trigger_std: Optional[float] = Field(default=None, gt=0, le=10.0, description="Gap stretch std-dev trigger")
    pair_profit_target_pct: Optional[float] = Field(default=None, gt=0, le=20.0, description="Combined pair target %")
    pair_stop_loss_pct: Optional[float] = Field(default=None, gt=0, le=20.0, description="Combined pair stop-loss %")
    pair_trading_pairs: Optional[List[Dict[str, Any]]] = Field(default=None, description="Sector-grouped twin pairs watchlist")
    trend_min_adx: Optional[float] = Field(default=None, ge=0, le=100.0, description="Minimum ADX for TREND_MOMENTUM")
    mean_reversion_vwap_std: Optional[float] = Field(default=None, gt=0, le=10.0, description="Minimum VWAP std stretch for MEAN_REVERSION")
    rvol_min_multiplier: Optional[float] = Field(default=None, gt=0, le=20.0, description="Minimum RVOL for HIGH_RVOL_BREAKOUT")
    gap_fill_min_pct: Optional[float] = Field(default=None, gt=0, le=20.0, description="Min gap % for MORNING_GAP_FILL")
    gap_fill_max_pct: Optional[float] = Field(default=None, gt=0, le=20.0, description="Max gap % for MORNING_GAP_FILL")
    strategy_clue_configs: Optional[Dict[str, List[Dict[str, Any]]]] = Field(default=None, description="Customizable 10-clue confidence definitions per strategy")


class PushTokenRequest(BaseModel):
    """Payload schema for pushing a daily Kite access token or request token to the engine."""
    access_token: Optional[str] = Field(default=None, description="Zerodha Kite Connect access token")
    request_token: Optional[str] = Field(default=None, description="Zerodha Kite Connect request token to exchange")


# -----------------------------------------------------------------------------
# Settings Inspection & Mutation Endpoints
# -----------------------------------------------------------------------------

@router.get("/settings", dependencies=[Depends(verify_admin_api_key)])
async def get_runtime_settings(engine: TrillionaireEngine = Depends(get_engine)) -> Dict[str, Any]:
    """
    Returns current runtime configuration with all sensitive credentials masked.
    Protected by X-API-Key matching TRILLIONAIRE_ADMIN_KEY.
    """
    if os.getenv("PYTEST_CURRENT_TEST") is None:
        sync_runtime_rules_from_json()
    sync_runtime_settings_from_redis()
    available_tiers = list(settings.load_capital_tiers().keys())

    env_map = _load_env_map()

    def _real(v: str) -> str:

        v = (v or "").strip()

        return "" if not v or v.startswith("your_") else v

    kite_key = _real(settings.kite_api_key) or _real(os.environ.get("KITE_API_KEY")) or _real(env_map.get("KITE_API_KEY"))

    kite_uid = _real(settings.kite_user_id) or _real(os.environ.get("KITE_USER_ID")) or _real(env_map.get("KITE_USER_ID"))

    totp_sec = _real(settings.kite_totp_secret) or _real(os.environ.get("KITE_TOTP_SECRET")) or _real(env_map.get("KITE_TOTP_SECRET"))

    
    return {
        "has_kite_key": is_credential_configured(settings.kite_api_key),
        "kite_api_key_masked": mask_secret(settings.kite_api_key),
        "kite_user_id": settings.kite_user_id if is_credential_configured(settings.kite_user_id) else "",
        "has_kite_secret": is_credential_configured(settings.kite_api_secret),
        "has_kite_password": is_credential_configured(settings.kite_password),
        "has_totp_secret": is_credential_configured(settings.kite_totp_secret),
        "has_gemini_key": is_credential_configured(settings.gemini_api_key),
        "has_telegram": is_credential_configured(settings.telegram_bot_token) and is_credential_configured(settings.telegram_chat_id),
        "whatsapp_phone": settings.whatsapp_phone if is_credential_configured(settings.whatsapp_phone) else "",
        "whatsapp_provider": getattr(settings, "whatsapp_provider", "callmebot"),
        "has_whatsapp_key": is_credential_configured(settings.whatsapp_api_key),
        "whatsapp_api_key_masked": mask_secret(settings.whatsapp_api_key),
        "whatsapp_alerts_enabled": bool(getattr(settings, "whatsapp_alerts_enabled", False)),
        "trading_mode": engine.trading_mode.value,
        "data_feeder": engine.data_feeder.value,
        "active_capital_tier": engine.risk_gatekeeper.tier_name,
        "allocated_capital": engine.risk_gatekeeper.allocated_capital,
        "risk_per_trade_pct": engine.risk_gatekeeper.risk_per_trade_pct,
        "max_daily_trades": int(getattr(engine.risk_gatekeeper, "max_daily_trades", getattr(settings, "max_daily_trades", 20))),
        "max_open_positions": int(getattr(engine.risk_gatekeeper, "max_open_positions", getattr(settings, "max_positions", 5))),
        "max_positions": int(getattr(engine.risk_gatekeeper, "max_open_positions", getattr(settings, "max_positions", 5))),
        "max_scalp_positions": int(getattr(engine.risk_gatekeeper, "max_scalp_positions", getattr(settings, "max_scalp_positions", 2))),
        "max_position_value_inr": float(getattr(engine.risk_gatekeeper, "max_single_trade_notional", getattr(settings, "max_single_trade_notional", 150000.0))),
        "max_single_trade_notional": float(getattr(engine.risk_gatekeeper, "max_single_trade_notional", getattr(settings, "max_single_trade_notional", 150000.0))),
        "min_stock_price": float(getattr(settings, "effective_min_stock_price", getattr(settings, "min_stock_price", 750.0))),
        "max_stock_price": float(getattr(settings, "effective_max_stock_price", getattr(settings, "max_stock_price", 100000.0))),
        "min_trade_price": float(getattr(settings, "effective_min_stock_price", getattr(settings, "min_trade_price", 750.0))),
        "max_trade_price": float(getattr(settings, "effective_max_stock_price", getattr(settings, "max_trade_price", 100000.0))),
        "min_daily_adr": float(getattr(settings, "min_daily_adr_rupees", 10.0)),
        "min_daily_adr_rupees": float(getattr(settings, "min_daily_adr_rupees", 10.0)),
        "min_entry_confidence": float(getattr(settings, "min_entry_confidence", 0.60)),
        "high_confidence_threshold": float(getattr(settings, "high_confidence_threshold", 0.80)),
        "enforce_top20_watchlist": bool(getattr(settings, "enforce_top20_watchlist", False)),
        "enable_profit_lock": bool(getattr(settings, "enable_profit_lock", True)),
        "profit_lock_arm_pct": float(getattr(settings, "profit_lock_arm_pct", 0.01)),
        "token_expired": bool(getattr(engine.broker, "token_expired", False)),
        "available_capital_tiers": available_tiers,
        "enable_trend_strategy": bool(getattr(settings, "enable_trend_strategy", True)),
        "enable_trend_momentum": bool(getattr(settings, "enable_trend_strategy", True)),
        "enable_mean_reversion_strategy": bool(getattr(settings, "enable_mean_reversion_strategy", True)),
        "enable_mean_reversion": bool(getattr(settings, "enable_mean_reversion_strategy", True)),
        "enable_rvol_breakout_strategy": bool(getattr(settings, "enable_rvol_breakout_strategy", True)),
        "enable_high_rvol_breakout": bool(getattr(settings, "enable_rvol_breakout_strategy", True)),
        "enable_gap_fill_strategy": bool(getattr(settings, "enable_gap_fill_strategy", True)),
        "enable_morning_gap_fill": bool(getattr(settings, "enable_gap_fill_strategy", True)),
        "enable_profit_trade_manager": bool(getattr(settings, "enable_profit_trade_manager", True)),
        "enable_profit_only_watcher": bool(getattr(settings, "enable_profit_trade_manager", True)),
        "enable_partial_booking": bool(getattr(settings, "enable_partial_booking", True)),
        "enable_lunch_volume_filter": bool(getattr(settings, "enable_lunch_volume_filter", True)),
        "enable_vision_filter": bool(getattr(settings, "enable_vision_filter", True)),
        "enable_nifty50_scalp": bool(getattr(settings, "enable_nifty50_scalp", True)),
        "enable_early_trend_exit": bool(getattr(settings, "enable_early_trend_exit", False)),
        "entry_start_time_ist": str(getattr(settings, "entry_start_time_ist", "09:25")),
        "enable_pair_trading_strategy": bool(getattr(settings, "enable_pair_trading_strategy", True)),
        "enable_deep_stock_forecast": bool(getattr(settings, "enable_deep_stock_forecast", False)),
        "deep_stock_live_symbols": list(getattr(settings, "deep_stock_live_symbols", []) or []),
        "pair_max_open_pairs": int(getattr(settings, "pair_max_open_pairs", 2)),
        "pair_gap_trigger_std": float(getattr(settings, "pair_gap_trigger_std", 1.2)),
        "pair_profit_target_pct": float(getattr(settings, "pair_profit_target_pct", 1.5)),
        "pair_stop_loss_pct": float(getattr(settings, "pair_stop_loss_pct", 1.0)),
        "pair_trading_pairs": list(getattr(settings, "pair_trading_pairs", []) or []),
        "trend_min_adx": float(getattr(settings, "trend_min_adx", 20.0)),
        "mean_reversion_vwap_std": float(getattr(settings, "mean_reversion_vwap_std", 1.5)),
        "rvol_min_multiplier": float(getattr(settings, "rvol_min_multiplier", 2.0)),
        "gap_fill_min_pct": float(getattr(settings, "gap_fill_min_pct", 1.0)),
        "gap_fill_max_pct": float(getattr(settings, "gap_fill_max_pct", 2.5)),
        "strategy_clue_configs": dict(getattr(settings, "strategy_clue_configs", {}) or {}),
        "engine_running": engine.is_running,
        "engine_booted": engine.is_booted,
        "timestamp_ist": datetime.now(IST_TZ).isoformat(),
    }


@router.post("/settings", dependencies=[Depends(verify_admin_api_key)])
async def update_runtime_settings(
    req: UpdateSettingsRequest,
    engine: TrillionaireEngine = Depends(get_engine),
) -> Dict[str, Any]:
    """
    Persists updated fields safely into the root .env file, reloads settings in-memory,
    and updates active capital tier and trading mode on the engine.
    Blank/omitted fields do not overwrite existing credentials.
    """
    raw_payload = req.model_dump(exclude_unset=True)
    alias_pairs = [
        ("max_open_positions", "max_positions"),
        ("max_position_value_inr", "max_single_trade_notional"),
        ("min_daily_adr", "min_daily_adr_rupees"),
        ("enable_trend_momentum", "enable_trend_strategy"),
        ("enable_mean_reversion", "enable_mean_reversion_strategy"),
        ("enable_high_rvol_breakout", "enable_rvol_breakout_strategy"),
        ("enable_morning_gap_fill", "enable_gap_fill_strategy"),
        ("enable_profit_only_watcher", "enable_profit_trade_manager"),
    ]
    for alias_key, canonical_key in alias_pairs:
        if alias_key in raw_payload and canonical_key not in raw_payload:
            raw_payload[canonical_key] = raw_payload.pop(alias_key)
        else:
            raw_payload.pop(alias_key, None)

    for conf_key in ("min_entry_confidence", "high_confidence_threshold"):
        if conf_key in raw_payload and raw_payload[conf_key] is not None:
            v = float(raw_payload[conf_key])
            raw_payload[conf_key] = round(v / 100.0, 4) if v > 1.0 else round(v, 4)

    # Map request fields, ignoring None or empty strings (so blank inputs don't overwrite saved secrets)
    updates: Dict[str, Any] = {}
    for field_name, value in raw_payload.items():
        if value is not None:
            if isinstance(value, str):
                cleaned = value.strip()
                if len(cleaned) > 0:
                    updates[field_name] = cleaned
            elif isinstance(value, TradingMode):
                updates[field_name] = value.value
            elif isinstance(value, DataFeederType):
                updates[field_name] = value.value
            elif isinstance(value, bool):
                updates[field_name] = "true" if value else "false"
            else:
                updates[field_name] = value

    if "entry_start_time_ist" in updates:
        updates["no_entry_before"] = updates["entry_start_time_ist"]
    if "min_stock_price" in updates and "min_trade_price" not in updates:
        updates["min_trade_price"] = updates["min_stock_price"]
    elif "min_trade_price" in updates and "min_stock_price" not in updates:
        updates["min_stock_price"] = updates["min_trade_price"]
    if "max_stock_price" in updates and "max_trade_price" not in updates:
        updates["max_trade_price"] = updates["max_stock_price"]
    elif "max_trade_price" in updates and "max_stock_price" not in updates:
        updates["max_stock_price"] = updates["max_trade_price"]

    if updates:
        logger.info(f"[SETTINGS UPDATE] Persisting {len(updates)} updated fields: {list(updates.keys())}")
        persist_env_updates(updates)
        reload_settings_from_env()

        # Always persist live rules to runtime_rules.json + apply in-memory + mirror to Redis
        if os.getenv("PYTEST_CURRENT_TEST") is None:
            persist_runtime_rules_json(updates)
        _apply_runtime_dict_to_settings(updates)
        persist_runtime_settings_to_redis(updates)

        # Update active capital tier on risk gatekeeper if updated
        if "active_capital_tier" in updates:
            tier_name = updates["active_capital_tier"]
            engine.risk_gatekeeper.set_capital_tier(tier_name)

        # Apply live numeric & risk overrides immediately onto active engine components
        if "allocated_capital" in updates:
            engine.risk_gatekeeper.allocated_capital = float(updates["allocated_capital"])
        if "risk_per_trade_pct" in updates:
            engine.risk_gatekeeper.risk_per_trade_pct = float(updates["risk_per_trade_pct"])
        if "max_daily_trades" in updates:
            val_trades = int(float(updates["max_daily_trades"]))
            engine.risk_gatekeeper.max_daily_trades = val_trades
            engine.order_manager.max_daily_trades = val_trades
        if "max_positions" in updates:
            engine.risk_gatekeeper.max_open_positions = int(float(updates["max_positions"]))
        if "max_scalp_positions" in updates:
            engine.risk_gatekeeper.max_scalp_positions = int(float(updates["max_scalp_positions"]))
        if "max_single_trade_notional" in updates:
            engine.risk_gatekeeper.max_single_trade_notional = float(updates["max_single_trade_notional"])
        if "enable_profit_lock" in updates:
            engine.risk_gatekeeper.enable_profit_lock = updates["enable_profit_lock"] == "true"
        if "enable_partial_booking" in updates:
            engine.order_manager._explicit_enable_partial_booking = None

        # Update trading mode / data feeder on engine if updated
        if "trading_mode" in updates:
            new_mode = TradingMode(updates["trading_mode"])
            engine.set_trading_mode(new_mode)
        if "data_feeder" in updates:
            new_feeder = DataFeederType(updates["data_feeder"])
            engine.set_data_feeder(new_feeder)

        if hasattr(engine, "persist_daily_state"):
            engine.persist_daily_state()

    # Return refreshed settings
    return {
        "status": "saved",
        "message": f"Successfully updated {len(updates)} configuration parameters",
        "updated_keys": list(updates.keys()),
        "settings": await get_runtime_settings(engine=engine),
    }


# -----------------------------------------------------------------------------
# Engine Lifecycle Control Endpoints
# -----------------------------------------------------------------------------

@router.post("/control/engine/start", dependencies=[Depends(verify_admin_api_key)])
async def start_trading_engine(
    boot_premarket: bool = Query(True, description="Whether to execute pre-market boot if not yet booted"),
    engine: TrillionaireEngine = Depends(get_engine),
) -> Dict[str, Any]:
    """
    Stops any stale sessions, resets daily risk gatekeeper state / circuit breakers,
    boots pre-market routine (syncs instruments, warms indicators, Sentinel triage),
    starts real-time streaming operations, and broadcasts fresh telemetry snapshot.
    """
    logger.info(f"[API LIFECYCLE] Engine START requested via REST API (boot_premarket={boot_premarket})")

    # 1. Halt stale or existing session if running
    if engine.is_running:
        logger.info("[API LIFECYCLE] Halting existing engine session prior to restart.")
        await engine.stop()

    # 2. Reset daily risk gatekeeper state and clear kill-switch
    today = datetime.now(IST_TZ).date()
    if hasattr(engine, "risk_gatekeeper") and engine.risk_gatekeeper is not None:
        engine.risk_gatekeeper.reset_daily_state(trade_date=today)

    # 3. Boot premarket sequence
    if boot_premarket:
        try:
            await engine.boot_premarket(trade_date=today)
        except Exception as e:
            logger.warning(f"[API LIFECYCLE] Premarket boot encountered error: {e}. Continuing with engine start.")

    # 4. Start engine streaming
    if not engine.is_running:
        await engine.start()

    # 5. Broadcast fresh snapshot to all UI clients
    from api_bridge.ws.telemetry_manager import telemetry_manager
    try:
        await telemetry_manager.broadcast_snapshot()
    except Exception as e:
        logger.debug(f"[API LIFECYCLE] Snapshot broadcast error: {e}")

    return {
        "status": "started",
        "is_running": engine.is_running,
        "is_booted": engine.is_booted,
        "trading_mode": engine.trading_mode.value,
        "capital_tier": engine.risk_gatekeeper.tier_name,
        "allocated_capital": engine.risk_gatekeeper.allocated_capital,
        "monitored_stocks": len(engine.strategy_runner.profiles),
        "timestamp_ist": datetime.now(IST_TZ).isoformat(),
    }


@router.post("/control/engine/pause", dependencies=[Depends(verify_admin_api_key)])
async def pause_trading_engine(
    engine: TrillionaireEngine = Depends(get_engine),
) -> Dict[str, Any]:
    """
    Safely pauses strategy entry signal evaluations and order placement,
    while KiteTicker feed remains connected and streaming live ticks.
    """
    logger.info("[API CONTROL] Engine PAUSE requested via REST API")
    res = engine.pause_trading()
    from api_bridge.ws.telemetry_manager import telemetry_manager
    try:
        await telemetry_manager.broadcast_snapshot()
    except Exception as e:
        logger.debug(f"[API CONTROL] Snapshot broadcast error: {e}")
    return {
        **res,
        "is_running": engine.is_running,
        "timestamp_ist": datetime.now(IST_TZ).isoformat(),
    }


@router.post("/control/engine/resume", dependencies=[Depends(verify_admin_api_key)])
async def resume_trading_engine(
    engine: TrillionaireEngine = Depends(get_engine),
) -> Dict[str, Any]:
    """
    Resumes strategy entry signal evaluations and order placement.
    """
    logger.info("[API CONTROL] Engine RESUME requested via REST API")
    res = engine.resume_trading()
    from api_bridge.ws.telemetry_manager import telemetry_manager
    try:
        await telemetry_manager.broadcast_snapshot()
    except Exception as e:
        logger.debug(f"[API CONTROL] Snapshot broadcast error: {e}")
    return {
        **res,
        "is_running": engine.is_running,
        "timestamp_ist": datetime.now(IST_TZ).isoformat(),
    }


@router.post("/control/engine/stop", dependencies=[Depends(verify_admin_api_key)])
async def stop_trading_engine(
    engine: TrillionaireEngine = Depends(get_engine),
) -> Dict[str, Any]:
    """
    Gracefully halts trading operations, halts ticker feeds, and flattens any open positions.
    """
    logger.warning("[API LIFECYCLE] Engine STOP requested via REST API")

    if engine.is_running:
        await engine.stop()

    return {
        "status": "stopped",
        "is_running": engine.is_running,
        "is_booted": engine.is_booted,
        "trading_mode": engine.trading_mode.value,
        "timestamp_ist": datetime.now(IST_TZ).isoformat(),
    }


# -----------------------------------------------------------------------------
# 1-Click Zerodha Kite Connect Browser OAuth Login & Callback
# -----------------------------------------------------------------------------

@router.get("/kite/login")
async def kite_oauth_login() -> RedirectResponse:
    """
    Redirects user's browser to official Zerodha Kite Connect login screen.
    Uses KITE_API_KEY from configuration.
    """
    api_key = settings.kite_api_key
    if not api_key or api_key.startswith("your_") or len(api_key.strip()) == 0:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="KITE_API_KEY is not configured. Please set your Kite Connect API key in Settings.",
        )
    kite_login_url = f"https://kite.zerodha.com/connect/login?v=3&api_key={api_key.strip()}"
    logger.info(f"[KITE OAUTH] Initiating 1-click browser login redirect -> {kite_login_url}")
    return RedirectResponse(url=kite_login_url, status_code=status.HTTP_302_FOUND)


async def _delayed_worker_sigterm(delay_sec: float = 1.0) -> None:
    """Waits briefly so the HTTP response flushes before triggering Docker restart via SIGTERM."""
    await asyncio.sleep(delay_sec)
    logger.warning("[WORKER RESPAWN] Sending SIGTERM so container restarts with fresh KiteTicker reactor.")
    os.kill(os.getpid(), signal.SIGTERM)


def _schedule_worker_respawn(delay_sec: float = 1.0) -> bool:
    """Schedules graceful SIGTERM worker respawn on the active asyncio event loop."""
    try:
        loop = asyncio.get_running_loop()
        loop.create_task(_delayed_worker_sigterm(delay_sec=delay_sec))
        return True
    except RuntimeError:
        return False


async def _handle_kite_oauth_callback(
    request_token: Optional[str],
    status_param: Optional[str],
    action: Optional[str],
    engine: TrillionaireEngine,
    response_format: Optional[str] = None,
) -> Any:
    """
    Exchanges request_token for Kite Connect access_token, persists to Redis & disk,
    switches data_feeder to ZERODHA_KITE, restarts engine if running, and redirects to dashboard.
    """
    logger.info(f"[KITE OAUTH CALLBACK] Received: status={status_param}, action={action}, has_token={bool(request_token)}")

    if status_param == "cancelled" or not request_token:
        logger.warning(f"[KITE OAUTH CALLBACK] Login cancelled or missing request_token (status={status_param})")
        return RedirectResponse(url="/?error=kite_login_cancelled", status_code=status.HTTP_302_FOUND)

    try:
        from trading_engine.brokers.kite.auth import KiteAuthManager

        auth_mgr = engine.auth_manager
        if auth_mgr is None:
            auth_mgr = KiteAuthManager()
            engine.auth_manager = auth_mgr

        today = datetime.now(IST_TZ).date()
        access_token = auth_mgr.exchange_and_save_request_token(request_token=request_token, today_date=today)
        logger.info(f"[KITE OAUTH CALLBACK] Successfully exchanged and saved access_token for {today}")

        # Persist DATA_FEEDER=ZERODHA_KITE into .env
        persist_env_updates({"DATA_FEEDER": DataFeederType.ZERODHA_KITE.value})
        reload_settings_from_env()

        # Update engine data feeder
        engine.set_data_feeder(DataFeederType.ZERODHA_KITE)

        kite_client = auth_mgr.get_kite_client()

        # Re-initialize instrument sync if needed
        if engine.instrument_sync is not None:
            try:
                engine.instrument_sync.kite = kite_client
                engine.instrument_sync.sync_instruments()
            except Exception as e:
                logger.warning(f"[KITE OAUTH CALLBACK] Instrument sync kite client assignment: {e}")

        # Resolve all 100 universe stocks + 8 parent sector indices tokens
        resolved_tokens = engine._resolve_subscribed_tokens()

        # Reconnect KiteTicker cleanly in-place without stopping the engine or flattening positions
        await engine.reconnect_kite_ticker(
            kite_client=kite_client,
            access_token=access_token,
            resolved_tokens=resolved_tokens,
        )

        # Broadcast telemetry snapshot to all UI clients
        from api_bridge.ws.telemetry_manager import telemetry_manager
        try:
            await telemetry_manager.broadcast_snapshot()
        except Exception:
            pass

        respawn_scheduled = _schedule_worker_respawn(delay_sec=1.0)
        if response_format == "json":
            return JSONResponse(
                status_code=status.HTTP_200_OK,
                content={
                    "status": "ok",
                    "message": "Token saved; respawning engine worker for fresh KiteTicker reactor",
                    "respawn_scheduled": respawn_scheduled,
                },
            )
        return RedirectResponse(url="/?kite_auth=success", status_code=status.HTTP_302_FOUND)

    except Exception as e:
        logger.error(f"[KITE OAUTH CALLBACK ERROR] Token exchange failed: {e}")
        return RedirectResponse(url=f"/?error={str(e)}", status_code=status.HTTP_302_FOUND)


@router.get("/callback")
async def generic_oauth_callback(
    request_token: Optional[str] = Query(None),
    status: Optional[str] = Query(None),
    action: Optional[str] = Query(None),
    format: Optional[str] = Query(None),
    engine: TrillionaireEngine = Depends(get_engine),
) -> Any:
    """Zerodha Kite Connect redirect callback (/api/v1/callback)."""
    return await _handle_kite_oauth_callback(request_token, status, action, engine, response_format=format)


@router.get("/kite/callback")
async def kite_oauth_callback(
    request_token: Optional[str] = Query(None),
    status: Optional[str] = Query(None),
    action: Optional[str] = Query(None),
    format: Optional[str] = Query(None),
    engine: TrillionaireEngine = Depends(get_engine),
) -> Any:
    """Zerodha Kite Connect redirect callback (/api/v1/kite/callback)."""
    return await _handle_kite_oauth_callback(request_token, status, action, engine, response_format=format)


@router.get("/auth/callback")
async def auth_oauth_callback(
    request_token: Optional[str] = Query(None),
    status: Optional[str] = Query(None),
    action: Optional[str] = Query(None),
    format: Optional[str] = Query(None),
    engine: TrillionaireEngine = Depends(get_engine),
) -> Any:
    """Alternative Zerodha Kite Connect redirect callback (/api/v1/auth/callback)."""
    return await _handle_kite_oauth_callback(request_token, status, action, engine, response_format=format)


@router.post("/kite/push-token", dependencies=[Depends(verify_admin_api_key)])
async def push_kite_token(
    payload: PushTokenRequest,
    engine: TrillionaireEngine = Depends(get_engine),
) -> Dict[str, Any]:
    """
    Accepts daily Kite access_token or request_token from external automated runner (e.g. residential PC),
    caches in Redis and disk vault, initializes KiteTicker, subscribes universe tokens, and starts live streaming.
    Protected by X-API-Key matching TRILLIONAIRE_ADMIN_KEY.
    """
    if not payload.access_token and not payload.request_token:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Either access_token or request_token must be provided.",
        )

    from trading_engine.brokers.kite.auth import KiteAuthManager
    auth_mgr = engine.auth_manager
    if auth_mgr is None:
        auth_mgr = KiteAuthManager()
        engine.auth_manager = auth_mgr

    today = datetime.now(IST_TZ).date()

    if payload.request_token:
        try:
            access_token = auth_mgr.exchange_and_save_request_token(
                request_token=payload.request_token.strip(),
                today_date=today,
            )
            logger.info(f"[PUSH TOKEN] Successfully exchanged request_token for access_token on {today}")
        except Exception as e:
            logger.error(f"[PUSH TOKEN ERROR] Token exchange failed: {e}")
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Failed to exchange request_token: {str(e)}",
            )
    else:
        access_token = payload.access_token.strip()
        auth_mgr.save_access_token(access_token=access_token, today_date=today)
        logger.info(f"[PUSH TOKEN] Successfully saved external access_token for {today}")

    # Persist in-memory & .env
    settings.kite_access_token = access_token
    persist_env_updates({"KITE_ACCESS_TOKEN": access_token, "DATA_FEEDER": DataFeederType.ZERODHA_KITE.value})
    reload_settings_from_env()

    # Update engine data feeder
    engine.set_data_feeder(DataFeederType.ZERODHA_KITE)

    kite_client = auth_mgr.get_kite_client()

    # Sync instruments if needed
    if engine.instrument_sync is not None:
        try:
            engine.instrument_sync.kite = kite_client
            engine.instrument_sync.sync_instruments()
        except Exception as e:
            logger.warning(f"[PUSH TOKEN] Instrument sync kite client assignment: {e}")

    # Resolve all 100 universe stocks + 8 parent sector indices tokens & reconnect KiteTicker immediately
    resolved_tokens = engine._resolve_subscribed_tokens()
    await engine.reconnect_kite_ticker(
        kite_client=kite_client,
        access_token=access_token,
        resolved_tokens=resolved_tokens,
    )

    # Broadcast telemetry snapshot
    from api_bridge.ws.telemetry_manager import telemetry_manager
    try:
        await telemetry_manager.broadcast_snapshot()
    except Exception as e:
        logger.debug(f"[PUSH TOKEN] Snapshot broadcast: {e}")

    respawn_scheduled = _schedule_worker_respawn(delay_sec=1.0)

    return {
        "status": "ok",
        "message": "Kite token activated — token saved; respawning engine worker for fresh KiteTicker reactor",
        "respawn_scheduled": respawn_scheduled,
        "active_tokens": len(resolved_tokens),
        "engine_running": engine.is_running,
        "trading_mode": engine.trading_mode.value,
        "timestamp_ist": datetime.now(IST_TZ).isoformat(),
    }


@router.post("/auth/kite-token", dependencies=[Depends(verify_admin_api_key)])
async def push_kite_token_alias(
    payload: PushTokenRequest,
    engine: TrillionaireEngine = Depends(get_engine),
) -> Dict[str, Any]:
    """Alias for /api/v1/kite/push-token accepting fresh daily Kite token pushes."""
    return await push_kite_token(payload=payload, engine=engine)

