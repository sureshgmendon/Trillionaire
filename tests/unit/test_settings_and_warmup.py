"""
Unit tests for Settings & Credentials Manager, Engine Lifecycle Control,
Universe Expansion (100 Stocks), Parquet Pre-Warmup, and Strategy Funnel Metrics.
"""

import json
import os
import tempfile
from datetime import datetime
from pathlib import Path
from unittest.mock import MagicMock, patch
import pytest
import yaml
from fastapi.testclient import TestClient

from api_bridge.main import app
from api_bridge.routes.engine_control import set_engine
from config.settings import settings, persist_env_updates, reload_settings_from_env
from shared.constants import IST_TZ
from shared.enums import ClusterRegime, Side, Timeframe, TradingMode
from shared.schemas import Candle, StockProfile, Tick
from trading_engine.core.engine import TrillionaireEngine
from trading_engine.core.event_bus import EventBus
from trading_engine.data.candle_aggregator import CandleAggregator
from trading_engine.execution.order_manager import OrderManager
from trading_engine.execution.paper_broker import PaperBroker
from trading_engine.risk.portfolio_risk import PortfolioRiskGatekeeper
from trading_engine.strategy.live_runner import LiveStrategyRunner


@pytest.fixture
def mock_engine_and_client():
    """Sets up an engine attached to FastAPI TestClient with admin key authentication."""
    bus = EventBus()
    risk_guard = PortfolioRiskGatekeeper(event_bus=bus, allocated_capital=100000.0)
    broker = PaperBroker(event_bus=bus)
    om = OrderManager(event_bus=bus, broker=broker, risk_gatekeeper=risk_guard)
    strategy_runner = LiveStrategyRunner(event_bus=bus)

    engine = TrillionaireEngine(
        trading_mode=TradingMode.PAPER,
        event_bus=bus,
        risk_gatekeeper=risk_guard,
        order_manager=om,
        broker=broker,
        strategy_runner=strategy_runner,
    )
    engine.is_booted = True
    set_engine(engine)

    client = TestClient(app)
    return engine, client, bus, strategy_runner, risk_guard


# ==============================================================================
# 1. Dashboard Settings API Tests
# ==============================================================================

def test_settings_get_requires_auth(mock_engine_and_client):
    _, client, _, _, _ = mock_engine_and_client
    # No auth header -> 403
    resp = client.get("/api/v1/settings")
    assert resp.status_code == 403

    # Invalid auth header -> 403
    resp_bad = client.get("/api/v1/settings", headers={"X-API-Key": "invalid_key"})
    assert resp_bad.status_code == 403


def test_settings_get_masks_credentials(mock_engine_and_client):
    _, client, _, _, _ = mock_engine_and_client
    admin_key = settings.trillionaire_admin_key
    resp = client.get("/api/v1/settings", headers={"X-API-Key": admin_key})
    assert resp.status_code == 200

    data = resp.json()
    assert "kite_api_key_masked" in data
    assert "has_kite_key" in data
    assert "has_kite_secret" in data
    assert "has_totp_secret" in data
    assert "trading_mode" in data
    assert "active_capital_tier" in data
    assert "engine_running" in data

    # Raw secrets must never appear in response
    assert "kite_password" not in data
    assert "kite_api_secret" not in data


def test_persist_env_updates_and_reload():
    """Validates updating .env file safely without clobbering other properties."""
    with tempfile.NamedTemporaryFile("w+", suffix=".env", delete=False) as f:
        f.write("# Sample configuration\nTRADING_MODE=PAPER\nACTIVE_CAPITAL_TIER=TIER_0_PAPER\nFOO=BAR\n")
        temp_env = Path(f.name)

    try:
        # Update trading mode and capital tier
        updates = {
            "TRADING_MODE": "LIVE",
            "ACTIVE_CAPITAL_TIER": "TIER_1_PILOT",
            "NEW_VAR": "TEST_VAL",
        }
        persist_env_updates(updates, env_path=temp_env)

        content = temp_env.read_text(encoding="utf-8")
        assert 'TRADING_MODE="LIVE"' in content or "TRADING_MODE=LIVE" in content
        assert 'ACTIVE_CAPITAL_TIER="TIER_1_PILOT"' in content or "ACTIVE_CAPITAL_TIER=TIER_1_PILOT" in content
        assert "FOO=BAR" in content
        assert 'NEW_VAR="TEST_VAL"' in content or "NEW_VAR=TEST_VAL" in content
        assert "# Sample configuration" in content

        # Reload settings using this temp env
        reload_settings_from_env(env_path=temp_env)
        assert settings.trading_mode == "LIVE"
        assert settings.active_capital_tier == "TIER_1_PILOT"
    finally:
        if temp_env.exists():
            os.remove(temp_env)


def test_settings_post_updates_runtime_and_engine(mock_engine_and_client):
    engine, client, _, _, risk_guard = mock_engine_and_client
    admin_key = settings.trillionaire_admin_key

    try:
        # Call POST /api/v1/settings to change capital tier to TIER_1_MICRO
        payload = {
            "active_capital_tier": "TIER_1_MICRO",
            "trading_mode": "PAPER",
        }
        resp = client.post("/api/v1/settings", json=payload, headers={"X-API-Key": admin_key})
        assert resp.status_code == 200
        res_data = resp.json()
        assert res_data["status"] == "saved"

        # Verify risk_guard tier was updated
        assert risk_guard.tier_name == "TIER_1_MICRO"
        assert risk_guard.allocated_capital == 100000.0
    finally:
        # Reset back to TIER_0_PAPER
        client.post(
            "/api/v1/settings",
            json={"active_capital_tier": "TIER_0_PAPER", "trading_mode": "PAPER"},
            headers={"X-API-Key": admin_key},
        )


# ==============================================================================
# 2. Engine Start & Stop Control API Tests
# ==============================================================================

def test_engine_start_stop_controls(mock_engine_and_client):
    engine, client, _, _, _ = mock_engine_and_client
    admin_key = settings.trillionaire_admin_key

    # 1. Stop engine
    stop_resp = client.post("/api/v1/control/engine/stop", headers={"X-API-Key": admin_key})
    assert stop_resp.status_code == 200
    assert engine.is_running is False

    # 2. Start engine
    start_resp = client.post("/api/v1/control/engine/start", headers={"X-API-Key": admin_key})
    assert start_resp.status_code == 200
    assert engine.is_running is True

    # Check status endpoint reflects is_running
    status_resp = client.get("/api/v1/status")
    assert status_resp.status_code == 200
    assert status_resp.json()["is_running"] is True


# ==============================================================================
# 3. 100-Stock Universe & Stock Profiles Validation
# ==============================================================================

def test_100_stock_universe_and_profiles():
    """Validates config/sector_map.yaml contains 100 symbols across 8 sector indices."""
    sector_yaml = Path("config/sector_map.yaml")
    assert sector_yaml.exists(), "config/sector_map.yaml must exist"

    with open(sector_yaml, "r", encoding="utf-8") as f:
        data = yaml.safe_load(f)

    benchmark_indices = data.get("benchmark_indices", {})
    expected_indices = [
        "NIFTY 50",
        "NIFTY BANK",
        "NIFTY IT",
        "NIFTY AUTO",
        "NIFTY PHARMA",
        "NIFTY ENERGY",
        "NIFTY FMCG",
        "NIFTY METAL",
    ]
    for idx in expected_indices:
        assert idx in benchmark_indices, f"Index {idx} must be present in sector_map.yaml"

    stocks = data.get("stocks", [])
    assert len(stocks) == 64, f"Expected exactly 64 tracked >= Rs.750 stocks, found {len(stocks)}"

    # Validate stock_profiles.json
    profiles_json = Path("research_lab/artifacts/stock_profiles.json")
    assert profiles_json.exists(), "stock_profiles.json must exist"

    with open(profiles_json, "r", encoding="utf-8") as f:
        profiles_data = json.load(f)

    assert len(profiles_data) == 64, f"Expected 64 profiles in stock_profiles.json, found {len(profiles_data)}"
    profile_syms = {p["tradingsymbol"] for p in profiles_data}
    assert "UNITDSPR" in profile_syms, "Renamed symbol UNITDSPR must be present in stock_profiles.json"
    assert "LTM" in profile_syms, "Renamed symbol LTM must be present in stock_profiles.json"
    for sub_750 in ("ITC", "ONGC", "GAIL", "PNB", "PETRONET", "NTPC", "NHPC", "TMPV", "WIPRO", "KOTAKBANK"):
        assert sub_750 not in profile_syms, f"Sub-Rs.750 stock {sub_750} must be excluded"
    assert "MCDOWELL-N" not in profile_syms, "Legacy symbol MCDOWELL-N must not be in stock_profiles.json"
    assert "LTIM" not in profile_syms, "Legacy symbol LTIM must not be in stock_profiles.json"
    assert "TATAMOTORS" not in profile_syms, "Legacy symbol TATAMOTORS must not be in stock_profiles.json"


# ==============================================================================
# 4. Parquet Warmup & Funnel Metrics Tests
# ==============================================================================

def test_candle_aggregator_warmup_from_parquet():
    """Validates warmup_from_parquet seeds EMA(200), EMA(20), and ATR(14)."""
    bus = EventBus()
    agg = CandleAggregator(event_bus=bus)

    # Warmup for RELIANCE and TCS
    warmed = agg.warmup_from_parquet(symbols=["RELIANCE", "TCS"], bars_count=250)
    assert "RELIANCE" in warmed
    assert "TCS" in warmed
    assert warmed["RELIANCE"]["ema_200"] > 0
    assert warmed["RELIANCE"]["bars_loaded"] > 0
    assert warmed["TCS"]["ema_200"] > 0

    # Verify state has seeded indicators
    rel_m1_state = agg.get_state("RELIANCE", Timeframe.M1)
    assert rel_m1_state.ema_200 > 0
    assert rel_m1_state.ema_20 > 0
    assert rel_m1_state.atr_14 > 0
    assert rel_m1_state.prev_close > 0


@pytest.mark.asyncio
async def test_strategy_runner_funnel_metrics(mock_engine_and_client):
    """Validates funnel_metrics increments upon candle evaluation."""
    engine, client, bus, runner, _ = mock_engine_and_client

    assert "candles_evaluated" in runner.funnel_metrics
    assert "passed_stock_rule" in runner.funnel_metrics
    assert "passed_sector_filter" in runner.funnel_metrics
    assert "signals_emitted" in runner.funnel_metrics

    initial_evaluated = runner.funnel_metrics["candles_evaluated"]

    # Create a profile and simulate candle evaluation
    profile = StockProfile(
        tradingsymbol="RELIANCE",
        instrument_token=738561,
        parent_index="NIFTY ENERGY",
        index_token=260105,
        cluster_regime=ClusterRegime.TREND_MOMENTUM,
        beta_5y=1.15,
        adr_pct=2.45,
        atr_multiplier_sl=1.5,
        atr_multiplier_tp=3.0,
        min_rvol_threshold=1.5,
        oos_sharpe=1.65,
        oos_profit_factor=1.85,
        is_active=True,
    )
    runner.profiles["RELIANCE"] = profile

    candle = Candle(
        tradingsymbol="RELIANCE",
        timeframe=Timeframe.M5,
        timestamp_ist=datetime.now(IST_TZ),
        open=2500.0,
        high=2515.0,
        low=2495.0,
        close=2510.0,
        volume=15000,
        vwap=2505.0,
        ema_200=2490.0,
        atr_14=12.5,
        rvol=1.8,
    )

    # Evaluate candle via on_candle_close
    from trading_engine.core.event_bus import CandleCloseEvent
    await runner.on_candle_close(CandleCloseEvent(candle=candle))
    assert runner.funnel_metrics["candles_evaluated"] == initial_evaluated + 1

    # Verify status API exposes funnel_metrics
    resp = client.get("/api/v1/status")
    assert resp.status_code == 200
    body = resp.json()
    assert "funnel_metrics" in body
    assert body["funnel_metrics"]["candles_evaluated"] >= 1


def test_warmup_from_live_history_when_data_store_empty(tmp_path: Path):
    """
    Verifies that when research_lab/data_store is empty or missing,
    CandleAggregator automatically falls back to live history retrieval (via Kite or Yahoo)
    and seeds EMA(200), EMA(20), ATR(14), and RVOL baselines.
    """
    bus = EventBus()
    agg = CandleAggregator(event_bus=bus)
    empty_store = tmp_path / "empty_store"
    empty_store.mkdir()

    # Mock Kite historical data
    mock_kite = MagicMock()
    mock_kite.historical_data.return_value = [
        {"date": "2026-03-01 09:15:00", "open": 2500.0, "high": 2510.0, "low": 2490.0, "close": 2505.0, "volume": 10000},
        {"date": "2026-03-01 09:20:00", "open": 2505.0, "high": 2515.0, "low": 2500.0, "close": 2510.0, "volume": 12000},
        {"date": "2026-03-01 09:25:00", "open": 2510.0, "high": 2520.0, "low": 2505.0, "close": 2518.0, "volume": 15000},
    ]

    mock_sync = MagicMock()
    mock_sync.get_token.return_value = 738561

    warmed = agg.warmup_from_parquet(
        symbols=["RELIANCE"],
        data_dir=empty_store,
        kite_client=mock_kite,
        instrument_sync=mock_sync,
        fetch_live_fallback=True,
    )

    assert "RELIANCE" in warmed
    assert warmed["RELIANCE"]["source"] == "live_history"
    assert warmed["RELIANCE"]["ema_200"] > 0
    assert warmed["RELIANCE"]["ema_20"] > 0
    assert warmed["RELIANCE"]["atr_14"] > 0
    assert warmed["RELIANCE"]["prev_close"] == 2518.0

    # Verify state in aggregator
    m5_state = agg.get_state("RELIANCE", Timeframe.M5)
    assert m5_state.ema_200 > 0
    assert m5_state.rvol_baselines["DEFAULT"] > 0


@pytest.mark.asyncio
async def test_live_m5_candle_close_increments_funnel_eval_on_boot(mock_engine_and_client):
    """
    Verifies that upon premarket boot and the very first live M5 candle close,
    LiveStrategyRunner increments funnel_metrics["candles_evaluated"] immediately.
    """
    engine, client, bus, runner, _ = mock_engine_and_client

    # Profile for RELIANCE
    profile = StockProfile(
        tradingsymbol="RELIANCE",
        instrument_token=738561,
        parent_index="NIFTY ENERGY",
        index_token=260105,
        cluster_regime=ClusterRegime.TREND_MOMENTUM,
        beta_5y=1.15,
        adr_pct=2.45,
        atr_multiplier_sl=1.5,
        atr_multiplier_tp=3.0,
        min_rvol_threshold=1.5,
        oos_sharpe=1.65,
        oos_profit_factor=1.85,
        is_active=True,
    )
    runner.profiles["RELIANCE"] = profile

    initial_eval = runner.funnel_metrics["candles_evaluated"]

    # Construct and publish an M5 candle close event
    from trading_engine.core.event_bus import CandleCloseEvent
    m5_candle = Candle(
        tradingsymbol="RELIANCE",
        timeframe=Timeframe.M5,
        timestamp_ist=datetime.now(IST_TZ),
        open=2500.0,
        high=2520.0,
        low=2495.0,
        close=2515.0,
        volume=25000,
        vwap=2510.0,
        ema_200=2490.0,
        atr_14=15.0,
        rvol=1.8,
    )
    await bus.publish(CandleCloseEvent(candle=m5_candle))

    # Funnel evaluated count must have incremented
    assert runner.funnel_metrics["candles_evaluated"] == initial_eval + 1

    # Verify status API exposes updated funnel_metrics
    resp = client.get("/api/v1/status")
    assert resp.status_code == 200
    status_data = resp.json()
    assert status_data["funnel_metrics"]["candles_evaluated"] >= 1


@pytest.mark.asyncio
async def test_engine_start_runs_boot_premarket_every_time(mock_engine_and_client):
    """
    Verifies that POST /api/v1/control/engine/start with boot_premarket=True
    invokes engine.boot_premarket() even if engine.is_booted is already True.
    """
    engine, client, _, _, _ = mock_engine_and_client
    admin_key = settings.trillionaire_admin_key

    # Ensure engine is marked booted
    engine.is_booted = True
    boot_called = False

    async def mock_boot(**kwargs):
        nonlocal boot_called
        boot_called = True
        return {"status": "booted"}

    engine.boot_premarket = mock_boot

    # Request start with boot_premarket=True (default)
    resp = client.post("/api/v1/control/engine/start?boot_premarket=true", headers={"X-API-Key": admin_key})
    assert resp.status_code == 200
    assert boot_called is True, "boot_premarket() must be invoked whenever boot_premarket=True"


@pytest.mark.asyncio
async def test_replay_auto_seeds_when_datastore_empty(mock_engine_and_client, tmp_path):
    """
    Verifies that POST /api/v1/control/replay with an empty temporary data_store directory
    auto-generates synthetic Parquet files via worker thread, returns HTTP 200 valid JSON,
    and replays > 0 ticks cleanly without blocking the event loop.
    """
    engine, client, _, _, _ = mock_engine_and_client
    admin_key = settings.trillionaire_admin_key

    # Ensure tmp_path is completely empty
    empty_dir = tmp_path / "empty_store"
    empty_dir.mkdir(parents=True, exist_ok=True)
    assert len(list(empty_dir.glob("*.parquet"))) == 0

    with patch("api_bridge.routes.engine_control.DATA_STORE_DIR", empty_dir):
        with patch("trading_engine.data.tick_replayer.DATA_STORE_DIR", empty_dir):
            resp = client.post(
                "/api/v1/control/replay",
                headers={"X-API-Key": admin_key},
                json={"speed": "MAX_SPEED", "symbols": ["RELIANCE"]},
            )
            assert resp.status_code == 200, f"Expected 200 OK, got {resp.status_code}: {resp.text}"
            
            # Response must be valid JSON
            data = resp.json()
            assert data["status"] == "completed"
            assert data["speed"] == "MAX_SPEED"
            assert data["ticks_replayed"] > 0
            assert "timestamp_ist" in data

            # Confirm Parquet files were actually generated on disk in empty_dir
            generated_parquets = list(empty_dir.glob("*.parquet"))
            assert len(generated_parquets) > 0, "Synthetic parquet files must exist on disk"
            assert (empty_dir / "RELIANCE_1m.parquet").exists()


@pytest.mark.asyncio
async def test_replay_exception_returns_structured_json_500(mock_engine_and_client, tmp_path):
    """
    Verifies that any unexpected error during replay is wrapped in a structured
    HTTPException(500) returning valid JSON with detail rather than raw plain text.
    """
    engine, client, _, _, _ = mock_engine_and_client
    admin_key = settings.trillionaire_admin_key

    with patch(
        "api_bridge.routes.engine_control._generate_synthetic_universe_sync",
        side_effect=RuntimeError("Disk I/O failure simulated"),
    ):
        with patch("api_bridge.routes.engine_control.DATA_STORE_DIR", tmp_path):
            resp = client.post(
                "/api/v1/control/replay",
                headers={"X-API-Key": admin_key},
                json={"speed": "MAX_SPEED"},
            )
            assert resp.status_code == 500
            err_data = resp.json()
            assert "detail" in err_data
            assert "Disk I/O failure simulated" in err_data["detail"]


@pytest.mark.asyncio
async def test_replay_permission_denied_falls_back_to_writable_dir(mock_engine_and_client, tmp_path):
    """
    Verifies that when preferred data_dir raises PermissionError (simulating host volume UID mismatch),
    the system automatically falls back to /tmp/trillionaire_data_store, generates files, and replays cleanly.
    """
    engine, client, _, _, _ = mock_engine_and_client
    admin_key = settings.trillionaire_admin_key

    read_only_dir = tmp_path / "read_only_store"
    fallback_dir = tmp_path / "fallback_store"
    fallback_dir.mkdir(parents=True, exist_ok=True)

    orig_access = os.access

    def mock_access(path, mode, *args, **kwargs):
        if str(read_only_dir) in str(path):
            return False
        return orig_access(path, mode, *args, **kwargs)

    with patch("api_bridge.routes.engine_control.DATA_STORE_DIR", read_only_dir):
        with patch("api_bridge.routes.engine_control.FALLBACK_DATA_STORE_DIR", fallback_dir):
            with patch("research_lab.data_loader.synthetic_generator.FALLBACK_DATA_STORE_DIR", fallback_dir):
                with patch("trading_engine.data.tick_replayer.FALLBACK_DATA_STORE_DIR", fallback_dir):
                    with patch("os.access", side_effect=mock_access):
                        resp = client.post(
                            "/api/v1/control/replay",
                            headers={"X-API-Key": admin_key},
                            json={"speed": "MAX_SPEED", "symbols": ["RELIANCE"]},
                        )
                        assert resp.status_code == 200, f"Expected 200 OK, got {resp.status_code}: {resp.text}"
                        data = resp.json()
                        assert data["status"] == "completed"
                        assert data["ticks_replayed"] > 0
                        assert (fallback_dir / "RELIANCE_1m.parquet").exists()


def test_warmup_from_live_history_210_bars(tmp_path: Path):
    """
    Validates warmup_from_live_history with 220 bars to ensure full EMA(200) warmup on Bar #1.
    """
    bus = EventBus()
    agg = CandleAggregator(event_bus=bus)

    # Mock 220 5-minute bars
    bars = []
    base_price = 2500.0
    for i in range(220):
        p = base_price + (i * 0.5)
        bars.append({
            "date": f"2026-03-01 09:{15 + (i % 60):02d}:00",
            "open": p,
            "high": p + 2.0,
            "low": p - 2.0,
            "close": p + 1.0,
            "volume": 5000 + i * 10,
        })

    mock_kite = MagicMock()
    mock_kite.historical_data.return_value = bars

    mock_sync = MagicMock()
    mock_sync.get_token.return_value = 738561

    warmed = agg.warmup_from_live_history(
        symbols=["RELIANCE"],
        kite_client=mock_kite,
        instrument_sync=mock_sync,
        days=5,
        save_to_parquet=False,
        data_dir=tmp_path,
    )

    assert "RELIANCE" in warmed
    assert warmed["RELIANCE"]["bars_loaded"] == 220
    assert warmed["RELIANCE"]["ema_200"] > 0
    assert warmed["RELIANCE"]["ema_20"] > 0
    assert warmed["RELIANCE"]["atr_14"] > 0

    st = agg.get_state("RELIANCE", Timeframe.M5)
    assert st.ema_200 == warmed["RELIANCE"]["ema_200"]
    assert st.ema_20 == warmed["RELIANCE"]["ema_20"]


def test_warmup_from_live_history_persists_decimal_index_parquet(tmp_path: Path):
    """
    Validates that warmup_from_live_history saves parquet cache with strict=False
    and correctly handles decimal index values like NIFTY METAL 12750.3.
    """
    import polars as pl
    bus = EventBus()
    agg = CandleAggregator(event_bus=bus)

    bars = [
        {"open": 12740.25, "high": 12755.80, "low": 12735.10, "close": 12750.30, "volume": 150000},
        {"open": 12750.30, "high": 12765.45, "low": 12745.00, "close": 12760.15, "volume": 180000},
    ]

    mock_kite = MagicMock()
    mock_kite.historical_data.return_value = bars
    mock_sync = MagicMock()
    mock_sync.get_token.return_value = 261377

    warmed = agg.warmup_from_live_history(
        symbols=["NIFTY METAL"],
        kite_client=mock_kite,
        instrument_sync=mock_sync,
        days=5,
        save_to_parquet=True,
        data_dir=tmp_path,
    )

    assert "NIFTY METAL" in warmed
    assert warmed["NIFTY METAL"]["prev_close"] == 12760.15

    # Verify parquet file was written and can be read cleanly
    target_parquet = tmp_path / "NIFTY_METAL_1m.parquet"
    assert target_parquet.exists()
    df = pl.read_parquet(target_parquet)
    assert len(df) == 2
    assert "timestamp" in df.columns
    assert df["close"].dtype == pl.Float64
    assert df["volume"].dtype == pl.Int64
    assert df["close"][0] == 12750.30


@pytest.mark.asyncio
async def test_tick_replayer_resilient_to_missing_and_variant_timestamp_columns(tmp_path: Path):
    """
    Verifies that TickReplayer handles:
    1. Parquet files with only ["open", "high", "low", "close", "volume"] (no timestamp).
    2. Parquet files with alternative timestamp columns like ["timestamp_ist"].
    Synthesizes market timestamps and replays ticks cleanly without ColumnNotFoundError.
    """
    import polars as pl
    from trading_engine.core.event_bus import TickEvent
    from trading_engine.data.tick_replayer import HistoricalTickReplayer

    bus = EventBus()
    published_ticks = []

    async def record_tick(event):
        published_ticks.append(event.tick)

    bus.subscribe(TickEvent, record_tick)

    # 1. Parquet with NO timestamp column at all (only OHLCV)
    reliance_path = tmp_path / "RELIANCE_1m.parquet"
    df_no_ts = pl.DataFrame({
        "open": [2500.0, 2505.0, 2502.0],
        "high": [2510.0, 2512.0, 2508.0],
        "low": [2498.0, 2501.0, 2500.0],
        "close": [2505.0, 2503.0, 2507.0],
        "volume": [10000, 15000, 12000],
    })
    df_no_ts.write_parquet(reliance_path)

    # 2. Parquet with 'timestamp_ist' column (RELIANCE parent index is NIFTY ENERGY)
    nifty_path = tmp_path / "NIFTY_ENERGY_1m.parquet"
    df_with_ist = pl.DataFrame({
        "timestamp_ist": [
            datetime.now(IST_TZ).replace(hour=9, minute=15, second=0, microsecond=0),
            datetime.now(IST_TZ).replace(hour=9, minute=16, second=0, microsecond=0),
            datetime.now(IST_TZ).replace(hour=9, minute=17, second=0, microsecond=0),
        ],
        "open": [24000.0, 24010.0, 24005.0],
        "high": [24020.0, 24025.0, 24015.0],
        "low": [23990.0, 24000.0, 23995.0],
        "close": [24010.0, 24008.0, 24012.0],
        "volume": [50000, 48000, 52000],
    })
    df_with_ist.write_parquet(nifty_path)

    replayer = HistoricalTickReplayer(event_bus=bus, data_dir=tmp_path)
    total_ticks = await replayer.replay_session(symbols=["RELIANCE"], speed="MAX_SPEED")

    assert total_ticks > 0
    assert len(published_ticks) == total_ticks
    # RELIANCE has 3 bars -> 3 * 4 ticks = 12 ticks; NIFTY 50 parent index has 3 bars -> 12 ticks
    assert total_ticks == 24
    for t in published_ticks:
        assert t.ltp > 0
        assert t.timestamp_ist is not None
        assert t.timestamp_ist.tzinfo is not None


@pytest.mark.asyncio
async def test_replay_with_empty_instruments_includes_parent_sectors_and_updates_funnel(mock_engine_and_client, tmp_path):
    """
    Verifies that running Replay with empty/blank instruments:
    1. Defaults to the rich multi-sector basket including parent sector indices (NIFTY BANK, NIFTY ENERGY, NIFTY IT).
    2. Auto-generates parquets for stocks and their parent indices if missing.
    3. Replays ticks through CandleAggregator, LiveStrategyRunner, and OrderManager.
    4. Increments engine.funnel_metrics['candles_evaluated'] > 0.
    5. Updates telemetry state and GET /api/v1/status.
    """
    engine, client, _, _, _ = mock_engine_and_client
    admin_key = settings.trillionaire_admin_key

    store_dir = tmp_path / "replay_full_basket"
    store_dir.mkdir(parents=True, exist_ok=True)

    with patch("api_bridge.routes.engine_control.DATA_STORE_DIR", store_dir):
        with patch("trading_engine.data.tick_replayer.DATA_STORE_DIR", store_dir):
            resp = client.post(
                "/api/v1/control/replay",
                headers={"X-API-Key": admin_key},
                json={"speed": "MAX_SPEED"},  # symbols omitted/blank
            )
            assert resp.status_code == 200, f"Expected 200 OK, got {resp.status_code}: {resp.text}"
            data = resp.json()
            assert data["status"] == "completed"
            assert data["ticks_replayed"] > 0
            assert "funnel_metrics" in data
            assert data["funnel_metrics"]["candles_evaluated"] > 0

            # 1. Assert parent sector indices were generated in store_dir
            assert (store_dir / "NIFTY_ENERGY_1m.parquet").exists()
            assert (store_dir / "NIFTY_BANK_1m.parquet").exists()
            assert (store_dir / "NIFTY_IT_1m.parquet").exists()

            # 2. Assert multi-sector stocks were generated
            assert (store_dir / "RELIANCE_1m.parquet").exists()
            assert (store_dir / "HDFCBANK_1m.parquet").exists()
            assert (store_dir / "SBIN_1m.parquet").exists()
            assert (store_dir / "INFY_1m.parquet").exists()
            assert (store_dir / "TCS_1m.parquet").exists()

            # 3. Assert engine.funnel_metrics is updated
            assert engine.funnel_metrics["candles_evaluated"] > 0

            # 4. Assert GET /api/v1/status returns the updated funnel metrics
            status_resp = client.get("/api/v1/status")
            assert status_resp.status_code == 200
            status_data = status_resp.json()
            assert status_data["funnel_metrics"]["candles_evaluated"] > 0


@pytest.mark.asyncio
async def test_post_control_engine_start_resets_kill_switch_and_restarts(mock_engine_and_client):
    """
    Verifies that POST /api/v1/control/engine/start:
    1. Stops running engine session if already running.
    2. Resets risk gatekeeper daily state and clears any tripped kill-switch.
    3. Runs boot_premarket and starts engine cleanly.
    4. Returns HTTP 200 with status='started' and is_running=True.
    """
    engine, client, _, _, risk_guard = mock_engine_and_client
    admin_key = settings.trillionaire_admin_key

    # Trip kill switch
    risk_guard.kill_switch_active = True
    risk_guard.realized_daily_pnl = -1800.0
    assert risk_guard.kill_switch_active is True

    # Call POST /api/v1/control/engine/start
    resp = client.post(
        "/api/v1/control/engine/start",
        headers={"X-API-Key": admin_key},
        params={"boot_premarket": "true"},
    )
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert data["status"] == "started"
    assert data["is_running"] is True
    assert data["is_booted"] is True

    # Kill switch must be cleared
    assert risk_guard.kill_switch_active is False
    assert risk_guard.realized_daily_pnl == 0.0


def test_kite_oauth_login_redirect(mock_engine_and_client):
    """
    Verifies GET /api/v1/kite/login redirects to Kite Connect OAuth login.
    """
    _, client, _, _, _ = mock_engine_and_client

    with patch.object(settings, "kite_api_key", "test_kite_api_key_123"):
        resp = client.get("/api/v1/kite/login", follow_redirects=False)
        assert resp.status_code == 302
        assert "kite.zerodha.com/connect/login" in resp.headers["location"]
        assert "api_key=test_kite_api_key_123" in resp.headers["location"]


def test_kite_oauth_callback_flow(mock_engine_and_client):
    """
    Verifies GET /api/v1/kite/callback exchanges token, switches feeder, and redirects to dashboard.
    """
    engine, client, _, _, _ = mock_engine_and_client

    mock_auth = MagicMock()
    mock_auth.exchange_and_save_request_token.return_value = "mock_access_token_xyz"
    engine.auth_manager = mock_auth

    with patch("api_bridge.routes.settings_control.persist_env_updates") as mock_persist:
        resp = client.get(
            "/api/v1/kite/callback?request_token=mock_req_tok_999&action=login&status=success",
            follow_redirects=False,
        )
        assert resp.status_code == 302
        assert resp.headers["location"] == "/?kite_auth=success"
        mock_auth.exchange_and_save_request_token.assert_called_once()
        mock_persist.assert_called_with({"DATA_FEEDER": "ZERODHA_KITE"})
        assert engine.data_feeder.value == "ZERODHA_KITE"


@pytest.mark.asyncio
async def test_midday_boot_hydrates_intraday_history_4h_macd_orh_orl_vwap_and_parquet(tmp_path: Path):
    """
    Simulates a mid-day restart at 12:45 IST and verifies engine.boot_premarket():
    1. Fetches both M1 ('minute') and M5 ('5minute') bars across prior 5 days + today 09:15-12:44 IST.
    2. Persists Float64 parquet files in data_dir across restarts.
    3. Immediately warms 1m, 5m, 15m, 30m, 1H, 2H, 4H MACD waves in CandleAggregator & Nifty50Scalper.
    4. Reconstructs true 09:15-09:30 IST ORH/ORL & session VWAP in LiveStrategyRunner.
    """
    from datetime import date, timedelta
    import polars as pl
    from trading_engine.brokers.kite.auth import KiteAuthManager

    bus = EventBus()
    agg = CandleAggregator(event_bus=bus, data_dir=tmp_path)
    trade_day = date(2026, 6, 15)

    def _build_multi_day_bars(step_min: int, base_price: float) -> list[dict]:
        rows = []
        # 5 prior sessions + today up to 12:44 IST
        for day_offset in range(5, -1, -1):
            d = trade_day - timedelta(days=day_offset if day_offset < 4 else day_offset + 2)
            end_hour, end_min = (15, 29) if day_offset > 0 else (12, 44)
            cur = datetime(d.year, d.month, d.day, 9, 15, tzinfo=IST_TZ)
            end_dt = datetime(d.year, d.month, d.day, end_hour, end_min, tzinfo=IST_TZ)
            px = base_price + (5 - day_offset) * 12.0
            while cur <= end_dt:
                # Special exact 09:15-09:29 ORH/ORL on today's session for deterministic assertion
                if day_offset == 0 and cur.hour == 9 and 15 <= cur.minute < 30:
                    op, hi, lo, cl = 1410.0, 1428.5, 1396.0, 1415.0
                elif day_offset == 0:
                    # Post-09:30 rally rises above ORH smoothly up to 1445 (must NOT overwrite 09:15-09:30 ORH!)
                    step_inc = 0.05 if step_min == 1 else 0.25
                    op = 1435.0
                    hi = 1455.0
                    lo = 1430.0
                    cl = min(1445.0, 1435.0 + step_inc * ((cur.hour - 9) * 60 + cur.minute - 30) / max(1, step_min))
                else:
                    op, hi, lo, cl = px, px + 4.0, px - 3.0, px + 1.5
                    px += 0.25 if step_min == 5 else 0.05
                rows.append({
                    "date": cur,
                    "open": round(op, 2),
                    "high": round(hi, 2),
                    "low": round(lo, 2),
                    "close": round(cl, 2),
                    "volume": 10000,
                })
                cur += timedelta(minutes=step_min)
        return rows

    m1_stock = _build_multi_day_bars(1, 1340.0)
    m5_stock = _build_multi_day_bars(5, 1340.0)
    m1_idx = _build_multi_day_bars(1, 42000.0)
    m5_idx = _build_multi_day_bars(5, 42000.0)

    def _hist_side_effect(instrument_token, from_date, to_date, interval):
        if instrument_token == 738561:
            return m1_stock if interval == "minute" else m5_stock
        if instrument_token == 260105:
            return m1_idx if interval == "minute" else m5_idx
        return []

    mock_kite = MagicMock()
    mock_kite.historical_data.side_effect = _hist_side_effect

    mock_auth = MagicMock(spec=KiteAuthManager)
    mock_auth.get_valid_access_token.return_value = "tok"
    mock_auth.get_kite_client.return_value = mock_kite

    mock_sync = MagicMock()
    mock_sync.get_token.side_effect = lambda s: {"RELIANCE": 738561, "NIFTY ENERGY": 260105}.get(s)

    engine = TrillionaireEngine(
        trading_mode=TradingMode.PAPER,
        event_bus=bus,
        candle_aggregator=agg,
        auth_manager=mock_auth,
        instrument_sync=mock_sync,
        broker=PaperBroker(event_bus=bus),
    )

    boot_res = await engine.boot_premarket(trade_date=trade_day)
    assert boot_res["status"] == "booted"
    assert boot_res["warmed_up_symbols"] >= 2

    # 1. Parquet persistence with Float64 schema for both M1 and M5 archives
    for fname in ("RELIANCE_1m.parquet", "RELIANCE_5m.parquet", "NIFTY_ENERGY_1m.parquet", "NIFTY_ENERGY_5m.parquet"):
        p_file = tmp_path / fname
        assert p_file.exists(), f"{fname} must be persisted to disk"
        df = pl.read_parquet(p_file)
        assert len(df) > 100
        assert df["open"].dtype == pl.Float64
        assert df["high"].dtype == pl.Float64
        assert df["low"].dtype == pl.Float64
        assert df["close"].dtype == pl.Float64
        assert df["volume"].dtype == pl.Int64

    # 2. Immediate 1m, 5m, 15m, 30m, 1H, 2H, 4H MACD warmup (zero 4H cold-start wait)
    for tf_min in (1, 5, 15, 30, 60, 120, 240):
        closes = agg.get_timeframe_closes("RELIANCE", tf_min)
        assert len(closes) >= 10, f"Expected >= 10 hydrated closes for interval {tf_min}m, got {len(closes)}"
        macd_snap = agg.get_macd("RELIANCE", tf_min)
        assert macd_snap.macd != 0.0
    assert len(engine.nifty50_scalper._resampled_closes[("RELIANCE", 240)]) >= 10
    assert len(engine.nifty50_scalper._completed_m5_closes["RELIANCE"]) >= 50

    # 3. Exact 09:15-09:30 IST ORH/ORL & true cumulative session VWAP on LiveStrategyRunner
    assert agg.get_opening_range("RELIANCE") == (1428.5, 1396.0)
    assert engine.strategy_runner._opening_ranges["RELIANCE"] == (1428.5, 1396.0)
    m5_state = agg.get_state("RELIANCE", Timeframe.M5)
    assert m5_state.current_trade_date == trade_day
    assert m5_state.vwap_cum_vol > 0
    sess_vwap = round(m5_state.vwap_cum_pv / m5_state.vwap_cum_vol, 2)
    assert 1410.0 < sess_vwap < 1455.0
    assert ("NIFTY ENERGY", Timeframe.M5) in engine.strategy_runner._latest_candles
    assert engine.strategy_runner._latest_candles[("RELIANCE", Timeframe.M5)].close >= 1435.0


def test_warmup_from_live_history_yfinance_fallback_and_restart_persistence(monkeypatch, tmp_path: Path):
    """
    Verifies yfinance fallback when Kite historical data is unavailable, Float64 parquet storage,
    and full hydration (4H MACD + 09:15-09:30 ORH/ORL) when reloading from saved disk parquet on restart.
    """
    import sys
    import types
    from datetime import date, timedelta

    trade_day = date(2026, 6, 15)

    def _make_df(freq_min: int):
        ts_list = []
        opens, highs, lows, closes, vols = [], [], [], [], []
        for day_offset in range(5, -1, -1):
            d = trade_day - timedelta(days=day_offset if day_offset < 4 else day_offset + 2)
            cur = datetime(d.year, d.month, d.day, 9, 15, tzinfo=IST_TZ)
            end_dt = datetime(d.year, d.month, d.day, 15 if day_offset > 0 else 11, 25 if day_offset > 0 else 30, tzinfo=IST_TZ)
            px = 2100.0 + (5 - day_offset) * 10.0
            while cur <= end_dt:
                ts_list.append(cur)
                if day_offset == 0 and cur.hour == 9 and 15 <= cur.minute < 30:
                    opens.append(2160.0)
                    highs.append(2182.0)
                    lows.append(2148.0)
                    closes.append(2170.0)
                else:
                    opens.append(px)
                    highs.append(px + 3.0)
                    lows.append(px - 2.0)
                    closes.append(px + 1.0)
                    px += 0.2
                vols.append(8000)
                cur += timedelta(minutes=freq_min)

        class _FakeHist:
            def __init__(self):
                self._rows = [
                    (ts_list[i], {"Open": opens[i], "High": highs[i], "Low": lows[i], "Close": closes[i], "Volume": vols[i]})
                    for i in range(len(ts_list))
                ]

            def __len__(self):
                return len(self._rows)

            def iterrows(self):
                return iter(self._rows)

        return _FakeHist()

    class _FakeTicker:
        def __init__(self, sym: str):
            self.sym = sym

        def history(self, period: str, interval: str, auto_adjust: bool = False):
            return _make_df(1 if interval == "1m" else 5)

    fake_yf = types.ModuleType("yfinance")
    fake_yf.Ticker = _FakeTicker
    monkeypatch.setitem(sys.modules, "yfinance", fake_yf)

    # First boot: fetch via yfinance fallback & persist parquet
    agg1 = CandleAggregator(event_bus=EventBus(), data_dir=tmp_path)
    warmed1 = agg1.warmup_from_live_history(symbols=["INFY"], kite_client=None, days=5, save_to_parquet=True, trade_date=trade_day)
    assert warmed1["INFY"]["data_source"] == "yfinance"
    assert (tmp_path / "INFY_1m.parquet").exists()
    assert (tmp_path / "INFY_5m.parquet").exists()
    assert agg1.get_opening_range("INFY") == (2182.0, 2148.0)
    assert len(agg1.get_timeframe_closes("INFY", 240)) >= 10

    # Restart simulation: new CandleAggregator boots cleanly from persisted disk parquet
    agg2 = CandleAggregator(event_bus=EventBus(), data_dir=tmp_path)
    warmed2 = agg2.warmup_from_parquet(symbols=["INFY"], data_dir=tmp_path, fetch_live_fallback=False, trade_date=trade_day)
    assert warmed2["INFY"]["source"] == "parquet"
    assert agg2.get_opening_range("INFY") == (2182.0, 2148.0)
    assert len(agg2.get_timeframe_closes("INFY", 240)) >= 10
    assert agg2.get_macd("INFY", 240).macd != 0.0





