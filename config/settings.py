"""
Trillionaire Algo Engine - Global Configuration & Settings
Loads runtime environment variables and YAML configurations using pydantic-settings.
"""

from datetime import datetime, time
from pathlib import Path
from typing import Any, Dict, List, Optional
import yaml
from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from shared.constants import IST_TZ
from shared.enums import DataFeederType, TradingMode
from shared.exceptions import ConfigurationError

CONFIG_DIR = Path(__file__).parent.resolve()
CAPITAL_TIERS_FILE = CONFIG_DIR / "capital_tiers.yaml"
SECTOR_MAP_FILE = CONFIG_DIR / "sector_map.yaml"


class Settings(BaseSettings):
    """Production runtime settings loaded from environment and .env."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    # Core Application Identity
    app_name: str = Field(default="Trillionaire Algo Engine", description="Application display name")
    environment: str = Field(default="development", description="Environment: development, staging, production")
    trading_mode: TradingMode = Field(default=TradingMode.PAPER, description="PAPER, LIVE, or REPLAY")
    data_feeder: DataFeederType = Field(
        default=DataFeederType.ZERODHA_KITE,
        description="Sole market data feeder: ZERODHA_KITE (Zerodha Kite Connect WebSocket)",
    )
    active_capital_tier: str = Field(default="TIER_0_PAPER", description="Key for active tier in capital_tiers.yaml")

    # Zerodha Kite Connect Credentials
    kite_api_key: str = Field(default="", description="Zerodha Kite API Key")
    kite_api_secret: str = Field(default="", description="Zerodha Kite API Secret")
    kite_access_token: Optional[str] = Field(default=None, description="Active session access token")
    kite_totp_secret: str = Field(default="", description="Base32 TOTP secret for headless 2FA auth")
    kite_user_id: str = Field(default="", description="Zerodha Client Login ID")
    kite_password: str = Field(default="", description="Zerodha Client Login Password for Headless Auth")

    # Infrastructure Connection URIs
    redis_url: str = Field(default="redis://localhost:6379/0", description="Redis pub/sub & caching URI")
    postgres_url: str = Field(
        default="postgresql+asyncpg://postgres:postgres@localhost:5432/trillionaire",
        description="Async PostgreSQL connection URI",
    )

    # Sentinel AI & News API Keys
    gemini_api_key: str = Field(default="", description="Google Gemini API key for pre-market headline triage")
    news_api_key: str = Field(default="", description="Financial news feed API key (optional)")

    # Telegram Bot, WhatsApp Admin Alerts & Operator Security
    telegram_bot_token: str = Field(default="", description="Telegram Bot API token for mobile push alerts")
    telegram_chat_id: str = Field(default="", description="Authorized Telegram Chat ID for alerts and /kill command")
    whatsapp_phone: str = Field(default="", description="Admin WhatsApp phone number in E.164 format (e.g. +91...)")
    whatsapp_provider: str = Field(default="callmebot", description="WhatsApp alert provider: 'callmebot' or 'meta_cloud'")
    whatsapp_api_key: str = Field(default="", description="CallMeBot API key or Meta WhatsApp Cloud Bearer token")
    whatsapp_alerts_enabled: bool = Field(default=False, description="Enable real-time Base Bible Watchdog WhatsApp alerts")
    trillionaire_admin_key: str = Field(
        default="trillionaire-dev-secret-key-change-in-prod",
        description="Admin API Secret Key for Mutating /control/* Endpoints",
    )

    # IST Algorithmic Session Boundaries & Risk Switches
    no_entry_before: str = Field(default="09:25", description="Earliest time (IST HH:MM) for new entries")
    entry_start_time_ist: str = Field(
        default="09:25",
        description="Opening bell strategy entry start time in IST ('09:25' or '09:30')",
    )
    no_entry_after: str = Field(default="14:30", description="Latest time (IST HH:MM) for new entries")
    force_square_off: str = Field(default="15:10", description="Mandatory time (IST HH:MM) to square off all MIS")
    enable_profit_lock: bool = Field(
        default=True,
        description="Enable intraday +1.0% (+Rs.5,000) profit-lock & Strong-Day +Rs.6,000 Bonus Ladder",
    )
    profit_lock_arm_pct: float = Field(
        default=0.01,
        description="Daily net MTM fraction to arm Profit-Lock (0.01 = +1.0% / +Rs.5,000 on Rs.5L)",
    )
    enforce_top20_watchlist: bool = Field(
        default=False,
        description="Restrict live/paper trading strictly to the Top 20 Nifty 50 Trade Book watchlist",
    )
    min_stock_price: float = Field(
        default=750.0,
        description="Minimum stock share price (INR) allowed across all trading strategies",
    )
    max_stock_price: float = Field(
        default=100000.0,
        description="Maximum stock share price (INR) allowed across all trading strategies",
    )
    min_trade_price: float = Field(
        default=750.0,
        description="Minimum stock share price (INR) alias for backward compatibility",
    )
    max_trade_price: float = Field(
        default=100000.0,
        description="Maximum stock share price (INR) alias for backward compatibility",
    )
    min_daily_adr_rupees: float = Field(
        default=10.0,
        description="Minimum 14-day Average Daily Range / swing (INR) required per stock",
    )
    max_daily_swing_used_pct: float = Field(
        default=0.70,
        description="Maximum fraction (0.70 = 70%) of daily ADR breathing space allowed to be consumed before blocking new entries",
    )
    max_single_trade_notional: float = Field(
        default=150000.0,
        description="Maximum single-trade notional exposure cap (INR) on TIER_0_PAPER",
    )
    risk_per_trade_pct: float = Field(
        default=0.0035,
        description="TIER_0_PAPER 1R risk per trade fraction (0.0035 = 0.35% / Rs.1,750 on Rs.5,00,000)",
    )
    disable_daily_loss_limit_in_paper: bool = Field(
        default=True,
        description="Disable -1.5% daily loss circuit breaker in PAPER mode so forward tests run until 15:10 IST",
    )

    # Strategy & Execution Booster Toggles (persisted in .env, controllable via Settings & Keys)
    enable_trend_strategy: bool = Field(
        default=True,
        description="Enable TREND_MOMENTUM (Opening Range Breakout + Trend Continuation) strategy",
    )
    enable_mean_reversion_strategy: bool = Field(
        default=True,
        description="Enable MEAN_REVERSION (VWAP + CPR Stretch Fade) strategy",
    )
    enable_rvol_breakout_strategy: bool = Field(
        default=True,
        description="Enable HIGH_RVOL_BREAKOUT (Relative Volume Institutional Breakout) strategy",
    )
    enable_gap_fill_strategy: bool = Field(
        default=True,
        description="Enable MORNING_GAP_FILL overnight gap reversal strategy (09:30-11:00 IST)",
    )
    max_daily_trades: int = Field(
        default=20,
        description="Maximum total new trade entries allowed per IST trading session (0 = unlimited)",
    )
    max_positions: int = Field(
        default=5,
        description="Max concurrent open positions dedicated to main strategies",
    )
    max_scalp_positions: int = Field(
        default=2,
        description="Dedicated concurrent open slots for isolated NIFTY50_SCALP strategy",
    )
    min_entry_confidence: float = Field(
        default=0.50,
        description="Minimum signal conviction fraction (0.50 = 50%) required before opening a new trade",
    )
    high_confidence_threshold: float = Field(
        default=0.80,
        description="Conviction threshold (0.80 = 80%) above which full-target runner exempts early PROFIT_LOCK/partial exits",
    )
    max_gross_leverage: float = Field(
        default=4.5,
        description="Maximum gross MIS leverage across active positions",
    )
    enable_profit_trade_manager: bool = Field(
        default=True,
        description="Enable Profit-Only Active Trade Manager on M5 candle closes",
    )
    enable_partial_booking: bool = Field(
        default=True,
        description="Book 50% partial profits at +1R and move remaining 50% SL to breakeven",
    )
    enable_lunch_volume_filter: bool = Field(
        default=True,
        description="Require RVOL >= 2.0 for new entries between 11:45 and 13:15 IST",
    )
    enable_vision_filter: bool = Field(
        default=True,
        description="Screen confirmed trade signals using Gemini Vision chart trap filter",
    )
    enable_nifty50_scalp: bool = Field(
        default=True,
        description="Enable Quick Scalp (1m) — Fast 1-minute pullback scalps on liquid NIFTY 50 leaders",
    )
    enable_early_trend_exit: bool = Field(
        default=False,
        description="Exit open positions early on M5 close if stock crosses back across VWAP and parent sector flips against position",
    )

    # Logging & Observability
    log_level: str = Field(default="INFO", description="Loguru logging level")

    @field_validator("no_entry_before", "entry_start_time_ist", "no_entry_after", "force_square_off")
    @classmethod
    def validate_time_format(cls, v: str) -> str:
        try:
            parts = [int(p) for p in v.split(":")]
            if len(parts) != 2 or not (0 <= parts[0] <= 23 and 0 <= parts[1] <= 59):
                raise ValueError
        except Exception:
            raise ValueError(f"Invalid time format '{v}', expected HH:MM (e.g., 09:25)")
        return v

    def get_time(self, field_val: str) -> time:
        """Parse 'HH:MM' string to datetime.time."""
        hour, minute = map(int, field_val.split(":"))
        return time(hour, minute, 0)

    @property
    def effective_min_stock_price(self) -> float:
        if float(self.min_stock_price) != 750.0:
            return float(self.min_stock_price)
        if float(self.min_trade_price) != 750.0:
            return float(self.min_trade_price)
        return 750.0

    @property
    def effective_max_stock_price(self) -> float:
        if float(self.max_stock_price) != 100000.0:
            return float(self.max_stock_price)
        if float(self.max_trade_price) != 100000.0:
            return float(self.max_trade_price)
        return 100000.0

    @property
    def no_entry_before_time(self) -> time:
        if self.entry_start_time_ist and self.entry_start_time_ist != "09:25":
            return self.get_time(self.entry_start_time_ist)
        return self.get_time(self.no_entry_before)

    @property
    def effective_entry_start_time(self) -> time:
        return self.get_time(self.entry_start_time_ist or self.no_entry_before)

    @property
    def no_entry_after_time(self) -> time:
        return self.get_time(self.no_entry_after)

    @property
    def force_square_off_time(self) -> time:
        return self.get_time(self.force_square_off)

    def is_entry_allowed(self, current_dt: Optional[datetime] = None) -> bool:
        """Check if current IST timestamp falls within the allowed entry window."""
        if current_dt is None:
            current_dt = datetime.now(IST_TZ)
        elif current_dt.tzinfo is None:
            current_dt = current_dt.replace(tzinfo=IST_TZ)
        else:
            current_dt = current_dt.astimezone(IST_TZ)

        curr_time = current_dt.time()
        return self.no_entry_before_time <= curr_time <= self.no_entry_after_time

    def is_force_square_off_due(self, current_dt: Optional[datetime] = None) -> bool:
        """Check if current IST timestamp is at or past force square-off time."""
        if current_dt is None:
            current_dt = datetime.now(IST_TZ)
        elif current_dt.tzinfo is None:
            current_dt = current_dt.replace(tzinfo=IST_TZ)
        else:
            current_dt = current_dt.astimezone(IST_TZ)

        curr_time = current_dt.time()
        return curr_time >= self.force_square_off_time

    def load_capital_tiers(self) -> Dict[str, Any]:
        """Load and return the raw capital tiers mapping from capital_tiers.yaml."""
        if not CAPITAL_TIERS_FILE.exists():
            raise ConfigurationError(f"Capital tiers config file not found: {CAPITAL_TIERS_FILE}")
        with open(CAPITAL_TIERS_FILE, "r", encoding="utf-8") as f:
            data = yaml.safe_load(f)
        return data.get("tiers", {})

    def get_active_capital_tier_config(self) -> Dict[str, Any]:
        """Fetch the dictionary configuration for the currently active capital tier."""
        tiers = self.load_capital_tiers()
        if self.active_capital_tier not in tiers:
            raise ConfigurationError(
                f"Active capital tier '{self.active_capital_tier}' not defined in {CAPITAL_TIERS_FILE}."
            )
        return tiers[self.active_capital_tier]

    def load_sector_map(self) -> Dict[str, Any]:
        """Load and return the sector index and stock mappings from sector_map.yaml."""
        if not SECTOR_MAP_FILE.exists():
            raise ConfigurationError(f"Sector map config file not found: {SECTOR_MAP_FILE}")
        with open(SECTOR_MAP_FILE, "r", encoding="utf-8") as f:
            return yaml.safe_load(f)

    def get_tracked_symbols(self) -> List[str]:
        """Retrieve list of all active tradingsymbols defined in sector_map.yaml."""
        sector_data = self.load_sector_map()
        return [stock["tradingsymbol"] for stock in sector_data.get("stocks", [])]


# Singleton instance
settings = Settings()

ROOT_DIR = Path(__file__).resolve().parent.parent
DEFAULT_ENV_FILE = ROOT_DIR / ".env"
RUNTIME_RULES_FILE = ROOT_DIR / "research_lab" / "artifacts" / "runtime_rules.json"


def _apply_runtime_dict_to_settings(data: Dict[str, Any]) -> None:
    """Applies a coerced key/value dictionary onto the global settings singleton."""
    from enum import Enum as _Enum

    for field_name, raw_val in data.items():
        if field_name not in settings.model_fields or raw_val is None:
            continue
        current_val = getattr(settings, field_name)
        if isinstance(current_val, _Enum):
            try:
                setattr(settings, field_name, type(current_val)(str(raw_val)))
            except Exception:
                pass
        elif isinstance(current_val, bool):
            if isinstance(raw_val, bool):
                parsed = raw_val
            else:
                parsed = str(raw_val).strip().lower() in ("true", "1", "yes", "on")
            setattr(settings, field_name, parsed)
        elif isinstance(current_val, float):
            try:
                setattr(settings, field_name, float(raw_val))
            except Exception:
                pass
        elif isinstance(current_val, int):
            try:
                setattr(settings, field_name, int(float(raw_val)))
            except Exception:
                pass
        elif isinstance(current_val, str) or current_val is None:
            setattr(settings, field_name, str(raw_val))


def persist_runtime_rules_json(
    updates: Dict[str, Any],
    rules_path: Optional[Path] = None,
) -> Path:
    """
    Persists live UI rule overrides cleanly to research_lab/artifacts/runtime_rules.json
    so rule changes survive container/engine restarts without editing .env or code.
    """
    import json as _json

    target = rules_path or RUNTIME_RULES_FILE
    target.parent.mkdir(parents=True, exist_ok=True)
    payload: Dict[str, Any] = {}
    if target.exists():
        try:
            loaded = _json.loads(target.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                payload = loaded
        except Exception:
            payload = {}

    secret_fields = {
        "kite_api_key",
        "kite_api_secret",
        "kite_access_token",
        "kite_password",
        "kite_totp_secret",
        "gemini_api_key",
        "news_api_key",
        "telegram_bot_token",
        "whatsapp_api_key",
        "trillionaire_admin_key",
    }
    for k, v in updates.items():
        if v is None or k in secret_fields:
            continue
        payload[k] = v.value if hasattr(v, "value") else v

    target.write_text(_json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    return target


def sync_runtime_rules_from_json(rules_path: Optional[Path] = None) -> Dict[str, Any]:
    """Loads saved UI rule overrides from runtime_rules.json onto global settings."""
    import json as _json

    target = rules_path or RUNTIME_RULES_FILE
    if not target.exists():
        return {}
    try:
        data = _json.loads(target.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return {}
        _apply_runtime_dict_to_settings(data)
        return data
    except Exception:
        return {}


def persist_env_updates(updates: Dict[str, Any], env_path: Optional[Path] = None) -> None:
    """
    Safely writes updated environment variables to .env file,
    preserving existing keys, comments, and file structure.
    """
    target_env = env_path or DEFAULT_ENV_FILE
    existing_lines: List[str] = []
    if target_env.exists():
        with open(target_env, "r", encoding="utf-8") as f:
            existing_lines = f.readlines()
    elif (ROOT_DIR / ".env.example").exists():
        with open(ROOT_DIR / ".env.example", "r", encoding="utf-8") as f:
            existing_lines = f.readlines()

    # Map of UPPERCASE_KEY -> str_value
    formatted_updates: Dict[str, str] = {}
    for k, v in updates.items():
        if v is None:
            continue
        key_upper = k.upper()
        if hasattr(v, "value"):
            str_val = str(v.value)
        else:
            str_val = str(v)
        formatted_updates[key_upper] = str_val

    updated_keys = set()
    new_lines: List[str] = []

    for line in existing_lines:
        stripped = line.strip()
        if stripped and not stripped.startswith("#") and "=" in stripped:
            var_name = stripped.split("=", 1)[0].strip()
            if var_name in formatted_updates:
                val = formatted_updates[var_name]
                new_lines.append(f'{var_name}="{val}"\n')
                updated_keys.add(var_name)
                continue
        new_lines.append(line)

    # Append any keys that were not already in the file
    for var_name, val in formatted_updates.items():
        if var_name not in updated_keys:
            new_lines.append(f'{var_name}="{val}"\n')

    with open(target_env, "w", encoding="utf-8") as f:
        f.writelines(new_lines)


def reload_settings_from_env(env_path: Optional[Path] = None) -> Settings:
    """Reloads the global settings singleton from .env file."""
    global settings
    target_env = env_path or DEFAULT_ENV_FILE
    new_settings = Settings(_env_file=target_env)
    for field_name in new_settings.model_fields.keys():
        val = getattr(new_settings, field_name)
        setattr(settings, field_name, val)
    return settings


def persist_runtime_settings_to_redis(updates: Dict[str, Any], redis_url: Optional[str] = None) -> bool:
    """Persists mutable runtime toggles into Redis hash trillionaire:settings:runtime."""
    if not updates:
        return False
    try:
        import json as _json
        import redis as _redis
        from shared.constants import KEY_RUNTIME_SETTINGS

        r = _redis.from_url(
            redis_url or settings.redis_url,
            decode_responses=True,
            socket_connect_timeout=0.25,
            socket_timeout=0.25,
        )
        existing_raw = r.get(KEY_RUNTIME_SETTINGS)
        payload: Dict[str, Any] = _json.loads(existing_raw) if existing_raw else {}
        for k, v in updates.items():
            if v is not None:
                payload[k] = v
        r.set(KEY_RUNTIME_SETTINGS, _json.dumps(payload))
        return True
    except Exception:
        return False


def sync_runtime_settings_from_redis(redis_url: Optional[str] = None) -> Dict[str, Any]:
    """Hydrates persisted runtime toggles from Redis hash trillionaire:settings:runtime into settings."""
    try:
        import json as _json
        import redis as _redis
        from shared.constants import KEY_RUNTIME_SETTINGS

        r = _redis.from_url(
            redis_url or settings.redis_url,
            decode_responses=True,
            socket_connect_timeout=0.25,
            socket_timeout=0.25,
        )
        raw = r.get(KEY_RUNTIME_SETTINGS)
        if not raw:
            return {}
        data = _json.loads(raw)
        if not isinstance(data, dict):
            return {}
        _apply_runtime_dict_to_settings(data)
        return data
    except Exception:
        return {}
