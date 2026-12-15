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
        default=0.60,
        description="Minimum signal conviction fraction (0.60 = 60%) required before opening a new trade",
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

    # Pair Trading (PAIR_TRADING) & Strategy-Specific Settings + Customizable 10-Clue Confidence Builders
    enable_pair_trading_strategy: bool = Field(
        default=True,
        description="Enable PAIR_TRADING (Market-Neutral Same-Sector Twin Pair Mean Reversion) strategy",
    )
    enable_deep_stock_forecast: bool = Field(
        default=False,
        description="Enable DEEP_STOCK_FORECAST strategy (default False until researched & enabled)",
    )
    deep_stock_live_symbols: List[str] = Field(
        default_factory=list,
        description="Symbols researched in Deep Stock Lab enabled for live paper/live execution",
    )
    pair_max_open_pairs: int = Field(
        default=2,
        description="Maximum concurrent open twin pairs for PAIR_TRADING (1 pair = 1 slot)",
    )
    pair_gap_trigger_std: float = Field(
        default=1.2,
        description="Normalized spread std-dev stretch threshold to trigger PAIR_TRADING entry",
    )
    pair_profit_target_pct: float = Field(
        default=1.5,
        description="Combined profit target percentage on pair notional for PAIR_TRADING",
    )
    pair_stop_loss_pct: float = Field(
        default=1.0,
        description="Combined stop-loss percentage on pair notional for PAIR_TRADING",
    )
    pair_trading_pairs: List[Dict[str, Any]] = Field(
        default_factory=lambda: [
            {"id": "HDFCBANK_ICICIBANK", "sector": "Banking & Finance", "sym_a": "HDFCBANK", "sym_b": "ICICIBANK", "enabled": True},
            {"id": "AXISBANK_SBIN", "sector": "Banking & Finance", "sym_a": "AXISBANK", "sym_b": "SBIN", "enabled": True},
            {"id": "KOTAKBANK_AUBANK", "sector": "Banking & Finance", "sym_a": "KOTAKBANK", "sym_b": "AUBANK", "enabled": True},
            {"id": "BAJFINANCE_BAJAJFINSV", "sector": "Banking & Finance", "sym_a": "BAJFINANCE", "sym_b": "BAJAJFINSV", "enabled": True},
            {"id": "TCS_INFY", "sector": "IT Services", "sym_a": "TCS", "sym_b": "INFY", "enabled": True},
            {"id": "HCLTECH_WIPRO", "sector": "IT Services", "sym_a": "HCLTECH", "sym_b": "WIPRO", "enabled": True},
            {"id": "COFORGE_MPHASIS", "sector": "IT Services", "sym_a": "COFORGE", "sym_b": "MPHASIS", "enabled": True},
            {"id": "LTM_LTTS", "sector": "IT Services", "sym_a": "LTM", "sym_b": "LTTS", "enabled": True},
            {"id": "SUNPHARMA_CIPLA", "sector": "Pharma & Healthcare", "sym_a": "SUNPHARMA", "sym_b": "CIPLA", "enabled": True},
            {"id": "DRREDDY_LUPIN", "sector": "Pharma & Healthcare", "sym_a": "DRREDDY", "sym_b": "LUPIN", "enabled": True},
            {"id": "AUROPHARMA_ZYDUSLIFE", "sector": "Pharma & Healthcare", "sym_a": "AUROPHARMA", "sym_b": "ZYDUSLIFE", "enabled": True},
            {"id": "TORNTPHARM_ALKEM", "sector": "Pharma & Healthcare", "sym_a": "TORNTPHARM", "sym_b": "ALKEM", "enabled": True},
            {"id": "MM_MARUTI", "sector": "Auto, Metals & Energy", "sym_a": "M&M", "sym_b": "MARUTI", "enabled": True},
            {"id": "HEROMOTOCO_TVSMOTOR", "sector": "Auto, Metals & Energy", "sym_a": "HEROMOTOCO", "sym_b": "TVSMOTOR", "enabled": True},
            {"id": "JSWSTEEL_JINDALSTEL", "sector": "Auto, Metals & Energy", "sym_a": "JSWSTEEL", "sym_b": "JINDALSTEL", "enabled": True},
            {"id": "RELIANCE_ONGC", "sector": "Auto, Metals & Energy", "sym_a": "RELIANCE", "sym_b": "ONGC", "enabled": True},
        ],
        description="Configured same-sector twin pairs for PAIR_TRADING",
    )
    trend_min_adx: float = Field(
        default=20.0,
        description="Minimum ADX threshold for TREND_MOMENTUM entries",
    )
    mean_reversion_vwap_std: float = Field(
        default=1.5,
        description="Minimum VWAP std-dev stretch for MEAN_REVERSION entries",
    )
    rvol_min_multiplier: float = Field(
        default=2.0,
        description="Minimum relative volume multiplier for HIGH_RVOL_BREAKOUT entries",
    )
    gap_fill_min_pct: float = Field(
        default=1.0,
        description="Minimum overnight gap percentage for MORNING_GAP_FILL entries",
    )
    gap_fill_max_pct: float = Field(
        default=2.5,
        description="Maximum overnight gap percentage for MORNING_GAP_FILL entries",
    )
    strategy_clue_configs: Dict[str, List[Dict[str, Any]]] = Field(
        default_factory=lambda: {
            "PAIR_TRADING": [
                {"id": "gap_stretch_size", "label": "Gap Stretch Size (>= Trigger)", "enabled": True, "points": 10},
                {"id": "twin_bond_strength", "label": "6-Month Twin Bond Strength", "enabled": True, "points": 10},
                {"id": "snap_back_turn", "label": "5m Snap-Back Turn", "enabled": True, "points": 10},
                {"id": "laggard_mtf_macd", "label": "Laggard 30m+1h MACD Alignment", "enabled": True, "points": 10},
                {"id": "leader_exhaustion", "label": "Leader Exhaustion Check", "enabled": True, "points": 10},
                {"id": "calm_parent_sector", "label": "Calm Parent Sector", "enabled": True, "points": 10},
                {"id": "balanced_twin_volume", "label": "Balanced Volume on Both Twins", "enabled": True, "points": 10},
                {"id": "laggard_cpr_ema20", "label": "Laggard CPR & EMA 20 Support", "enabled": True, "points": 10},
                {"id": "active_window", "label": "Active Window 09:30-14:30 IST", "enabled": True, "points": 10},
                {"id": "both_twins_adr", "label": "Both Twins Daily Range >= Rs.10", "enabled": True, "points": 10},
            ],
            "TREND_MOMENTUM": [
                {"id": "morning_range_breakout", "label": "Morning Range Breakout", "enabled": True, "points": 10},
                {"id": "mtf_macd_align", "label": "30m+1h MACD Alignment", "enabled": True, "points": 10},
                {"id": "parent_sector_strength", "label": "Parent Sector Strength", "enabled": True, "points": 10},
                {"id": "steep_ema20_slope", "label": "Steep EMA 20 Slope", "enabled": True, "points": 10},
                {"id": "ema200_align", "label": "Above/Below EMA 200", "enabled": True, "points": 10},
                {"id": "vwap_confirmation", "label": "VWAP Side Confirmation", "enabled": True, "points": 10},
                {"id": "volume_expansion", "label": "Volume Expansion (>= 1.3x)", "enabled": True, "points": 10},
                {"id": "thin_daily_cpr", "label": "Thin Daily CPR (< 0.25%)", "enabled": True, "points": 10},
                {"id": "ema20_past_cpr", "label": "Clean EMA 20 Break Past CPR", "enabled": True, "points": 10},
                {"id": "nifty50_align", "label": "Broad Nifty 50 Alignment", "enabled": True, "points": 10},
            ],
            "MEAN_REVERSION": [
                {"id": "vwap_stretch", "label": "VWAP Stretch Distance (>= 1.5x)", "enabled": True, "points": 10},
                {"id": "exhaustion_rejection", "label": "Exhaustion Candle Rejection", "enabled": True, "points": 10},
                {"id": "calm_parent_sector", "label": "Calm Parent Sector", "enabled": True, "points": 10},
                {"id": "rsi_extreme", "label": "RSI Extreme (< 30 / > 70)", "enabled": True, "points": 10},
                {"id": "fading_volume_climax", "label": "Fading Volume Climax", "enabled": True, "points": 10},
                {"id": "cpr_pivot_support", "label": "CPR Pivot Support/Ceiling", "enabled": True, "points": 10},
                {"id": "mtf_macd_turn", "label": "30m+1h MACD Turning Back", "enabled": True, "points": 10},
                {"id": "broad_market_calm", "label": "Broad Market Calmness", "enabled": True, "points": 10},
                {"id": "reversal_bar_close", "label": "Clean Reversal Bar Close", "enabled": True, "points": 10},
                {"id": "remaining_breathing_room", "label": "Remaining Daily Breathing Room (>= 40%)", "enabled": True, "points": 10},
            ],
            "HIGH_RVOL_BREAKOUT": [
                {"id": "rvol_surge", "label": "Relative Volume Surge (>= 2.0x)", "enabled": True, "points": 10},
                {"id": "morning_range_break", "label": "Morning Range Break", "enabled": True, "points": 10},
                {"id": "sector_outperformance", "label": "Sector Outperformance (>= 0.4%)", "enabled": True, "points": 10},
                {"id": "tight_morning_consolidation", "label": "Tight Morning Consolidation", "enabled": True, "points": 10},
                {"id": "vwap_hold", "label": "VWAP Hold", "enabled": True, "points": 10},
                {"id": "clean_break_cpr", "label": "Clean Break Past CPR", "enabled": True, "points": 10},
                {"id": "mtf_macd_surge", "label": "30m+1h MACD Surge", "enabled": True, "points": 10},
                {"id": "nifty50_support", "label": "Broad Nifty 50 Support", "enabled": True, "points": 10},
                {"id": "full_bar_breakout", "label": "Clean Full-Bar Breakout Close", "enabled": True, "points": 10},
                {"id": "remaining_breathing_room", "label": "Remaining Daily Breathing Room (>= 35%)", "enabled": True, "points": 10},
            ],
            "MORNING_GAP_FILL": [
                {"id": "clean_gap_size", "label": "Clean Gap Size (1.0%-2.5%)", "enabled": True, "points": 10},
                {"id": "first_15m_stall", "label": "First 15-Min Stall", "enabled": True, "points": 10},
                {"id": "vwap_reclaim_break", "label": "VWAP Reclaim/Breakdown", "enabled": True, "points": 10},
                {"id": "no_news_shock", "label": "No Major Earnings/News Shock", "enabled": True, "points": 10},
                {"id": "mtf_macd_turn_close", "label": "30m+1h MACD Turning Toward Close", "enabled": True, "points": 10},
                {"id": "calm_parent_sector", "label": "Calm Parent Sector", "enabled": True, "points": 10},
                {"id": "exhaustion_rejection", "label": "Exhaustion Candle Rejection", "enabled": True, "points": 10},
                {"id": "clear_cpr_path", "label": "Clear CPR Pivot Path", "enabled": True, "points": 10},
                {"id": "fading_opening_volume", "label": "Fading Opening Volume", "enabled": True, "points": 10},
                {"id": "broad_market_calm", "label": "Broad Market Calmness", "enabled": True, "points": 10},
            ],
            "DEEP_STOCK_FORECAST": [
                {"id": "seasonal_peer_rank", "label": "5-Year Seasonal & Peer-Rank Strength", "enabled": True, "points": 10},
                {"id": "global_macro_align", "label": "US & Global Macro Cue Alignment", "enabled": True, "points": 10},
                {"id": "filing_ownership_match", "label": "Official Filing / Shareholding / News Match", "enabled": True, "points": 10},
                {"id": "forecast_breathing_room", "label": "Forecast Range Breathing Room (>= Rs.10)", "enabled": True, "points": 10},
                {"id": "near_forecast_oi_wall", "label": "Entry Near Predicted Low/High & Option OI Wall", "enabled": True, "points": 10},
                {"id": "mtf_macd_turn", "label": "30m + 1h MACD Momentum Turn", "enabled": True, "points": 10},
                {"id": "vwap_cpr_agreement", "label": "VWAP & CPR Pivot Agreement", "enabled": True, "points": 10},
                {"id": "calm_sector_vix", "label": "Calm Parent Sector, Nifty 50 & India VIX", "enabled": True, "points": 10},
                {"id": "volume_delivery_fiidii", "label": "Healthy Volume, Delivery % & FII/DII Flow", "enabled": True, "points": 10},
                {"id": "forecast_hit_streak", "label": "Saved AI Forecast Hit-Rate Streak (>= 60%)", "enabled": True, "points": 10},
            ],
        },
        description="Customizable 10-clue confidence definitions per strategy (100 points total)",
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
        elif isinstance(current_val, (dict, list)):
            if isinstance(raw_val, (dict, list)):
                setattr(settings, field_name, raw_val)
            elif isinstance(raw_val, str):
                try:
                    import json as _json
                    parsed_json = _json.loads(raw_val)
                    if isinstance(parsed_json, type(current_val)):
                        setattr(settings, field_name, parsed_json)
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

    # Map of UPPERCASE_KEY -> str_value (skip structured/JSON/multiline values that break Docker Compose .env)
    formatted_updates: Dict[str, str] = {}
    for k, v in updates.items():
        if v is None or isinstance(v, (dict, list)):
            continue
        key_upper = k.upper()
        if hasattr(v, "value"):
            str_val = str(v.value)
        else:
            str_val = str(v)
        stripped_val = str_val.strip()
        if stripped_val.startswith(("[", "{")) or "\n" in str_val or "\r" in str_val:
            continue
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
