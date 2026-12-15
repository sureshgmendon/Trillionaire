"""
Unit tests for Single-Stock Deep Core AI Lab (`DEEP_STOCK_FORECAST`):
- 5-year DNA & peer-rank extraction
- NSE filings / option chain OI walls / Max Pain / global macro cue parsing
- Rolling 10-day forecast with India VIX band calibration
- 15:35 IST self-learning weight recalibration
- Historical Forecast Backtester with exact Zerodha MIS statutory charges
- DeepStockForecastRunner 10-clue confidence gating & Deep Lab REST endpoints
"""

from datetime import datetime, timedelta
import json
from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from api_bridge.routes.deep_lab import router as deep_lab_router
from api_bridge.routes.engine_control import get_engine
from config.settings import settings
from research_lab.deep_stock_lab.analyzer import run_deep_stock_research
from research_lab.deep_stock_lab.backtester import run_forecast_backtest
from research_lab.deep_stock_lab.filings_fetcher import (
    compute_max_pain_and_walls,
    fetch_global_macro_cues,
    fetch_nse_stock_filings,
)
from research_lab.deep_stock_lab.forecaster import (
    generate_10day_forecast,
    run_evening_self_learning,
)
from shared.constants import IST_TZ
from shared.enums import Timeframe, TradingMode
from shared.schemas import Candle
from trading_engine.core.engine import TrillionaireEngine
from trading_engine.core.event_bus import CandleCloseEvent, EventBus
from trading_engine.strategy.deep_stock_runner import DeepStockForecastRunner


def _sample_bars(n: int = 260):
    bars = []
    start = datetime(2025, 1, 1, tzinfo=IST_TZ)
    px = 2400.0
    for i in range(n):
        d = (start + timedelta(days=i)).strftime("%Y-%m-%d")
        o = round(px + (i % 7) * 4.0, 2)
        c = round(o + (8.0 if i % 2 == 0 else -5.0), 2)
        h = round(max(o, c) + 14.0, 2)
        l = round(min(o, c) - 11.0, 2)
        bars.append({"date": d, "open": o, "high": h, "low": l, "close": c, "volume": 1200000})
    return bars


def test_5y_dna_filings_option_walls_and_vix_10day_forecast(tmp_path):
    """Verifies 5Y DNA, peer rank, option OI walls/Max Pain, and India VIX forecast calibration."""
    bars = _sample_bars(260)
    res = run_deep_stock_research("RELIANCE", ohlcv_bars=bars, offline=True, base_dir=tmp_path)
    dna = res["dna_profile"]
    filings = res["filings_summary"]

    assert dna["symbol"] == "RELIANCE"
    assert dna["sessions_analyzed"] == 260
    assert dna["adr_14_rupees"] >= 10.0
    assert "Mon" in dna["day_of_week_seasonality"]
    assert dna["peer_group_rank"]["total_peers"] >= 1
    assert "^IXIC" in dna["global_macro_correlations"]
    assert (tmp_path / "RELIANCE" / "dna_profile.json").exists()
    assert (tmp_path / "RELIANCE" / "filings_summary.json").exists()

    # Option Chain OI wall & Max Pain parser
    oc = compute_max_pain_and_walls(
        [
            {"strikePrice": 2400, "CE": {"openInterest": 1000}, "PE": {"openInterest": 5000}},
            {"strikePrice": 2500, "CE": {"openInterest": 8000}, "PE": {"openInterest": 1200}},
        ],
        spot_price=2450.0,
    )
    assert oc["call_oi_wall"] == 2500.0
    assert oc["put_oi_wall"] == 2400.0
    assert oc["max_pain"] in (2400.0, 2500.0)

    cues_low_vix = fetch_global_macro_cues(offline=True)
    cues_low_vix["india_vix"] = 13.0
    fc_low = generate_10day_forecast("RELIANCE", dna_profile=dna, filings_summary=filings, macro_cues=cues_low_vix, base_dir=tmp_path)

    cues_high_vix = fetch_global_macro_cues(offline=True)
    cues_high_vix["india_vix"] = 24.0
    fc_high = generate_10day_forecast("RELIANCE", dna_profile=dna, filings_summary=filings, macro_cues=cues_high_vix, base_dir=tmp_path)

    assert len(fc_low["days"]) == 10
    assert fc_high["vix_band_multiplier"] > fc_low["vix_band_multiplier"]
    assert fc_high["days"][0]["expected_range_rupees"] >= fc_low["days"][0]["expected_range_rupees"]
    assert (tmp_path / "RELIANCE" / "forecast_history.jsonl").exists()


def test_self_learning_weight_recalibration_and_mis_backtester(tmp_path):
    """15:35 IST autopsy updates weights and MIS backtester computes charges/win-rate/PF."""
    bars = _sample_bars(150)
    run_deep_stock_research("TCS", ohlcv_bars=bars, offline=True, base_dir=tmp_path)
    generate_10day_forecast("TCS", base_dir=tmp_path)

    # Divergent actual bar triggers global macro weight shift
    rep = run_evening_self_learning(
        "TCS",
        actual_bar={"open": 2400.0, "high": 2650.0, "low": 2250.0, "close": 2600.0},
        base_dir=tmp_path,
    )
    assert rep["updated_weights"]["global"] > 0.25
    assert "rules_updated_for_future" in rep
    assert (tmp_path / "TCS" / "learning_reports.jsonl").exists()

    bt = run_forecast_backtest("TCS", ohlcv_bars=bars, capital=500000.0, risk_pct=0.0035, base_dir=tmp_path)
    assert bt["total_trades"] > 0
    assert bt["total_charges_rupees"] > 0.0
    assert "win_rate_pct" in bt and "profit_factor" in bt and "max_drawdown_rupees" in bt


@pytest.mark.asyncio
async def test_deep_stock_runner_opt_in_and_api_endpoints(tmp_path, monkeypatch):
    """DEEP_STOCK_FORECAST defaults OFF, emits >=60% signal when enabled, and Deep Lab API responds."""
    assert settings.enable_deep_stock_forecast is False
    bars = _sample_bars(60)
    run_deep_stock_research("HDFCBANK", ohlcv_bars=bars, offline=True, base_dir=tmp_path)
    generate_10day_forecast("HDFCBANK", base_dir=tmp_path)

    dna_path = tmp_path / "HDFCBANK" / "dna_profile.json"
    dna = json.loads(dna_path.read_text(encoding="utf-8"))
    dna["live_monitor_enabled"] = True
    dna_path.write_text(json.dumps(dna, indent=2), encoding="utf-8")

    bus = EventBus()
    runner = DeepStockForecastRunner(event_bus=bus, lab_root=tmp_path)
    c = Candle(
        tradingsymbol="HDFCBANK",
        timeframe=Timeframe.M5,
        open=2400.0,
        high=2420.0,
        low=2395.0,
        close=2415.0,
        volume=50000,
        vwap=2405.0,
        ema_200=2380.0,
        atr_14=18.0,
        rvol=1.5,
        timestamp_ist=datetime(2026, 12, 15, 10, 15, 0, tzinfo=IST_TZ),
    )
    # Disabled by default -> returns None
    assert await runner.on_candle_close(CandleCloseEvent(candle=c)) is None

    monkeypatch.setattr(settings, "enable_deep_stock_forecast", True)
    sig = await runner.on_candle_close(CandleCloseEvent(candle=c))
    assert sig is not None
    assert sig.strategy_name == "DEEP_STOCK_FORECAST"
    assert sig.confidence >= 0.60

    # REST endpoints check
    monkeypatch.setattr("api_bridge.routes.deep_lab.get_symbol_lab_dir", lambda sym, base_dir=None: tmp_path / sym.upper())
    monkeypatch.setattr("research_lab.deep_stock_lab.forecaster.get_symbol_lab_dir", lambda sym, base_dir=None: tmp_path / sym.upper())
    engine = TrillionaireEngine(trading_mode=TradingMode.PAPER, event_bus=bus)
    app = FastAPI()
    app.include_router(deep_lab_router, prefix="/api/v1")
    app.dependency_overrides[get_engine] = lambda: engine
    client = TestClient(app)
    headers = {"X-API-Key": settings.trillionaire_admin_key}

    get_resp = client.get("/api/v1/deep-lab/HDFCBANK", headers=headers)
    assert get_resp.status_code == 200
    assert get_resp.json()["symbol"] == "HDFCBANK"

    mon_resp = client.post("/api/v1/deep-lab/HDFCBANK/monitor", headers=headers, json={"live_monitor_enabled": True})
    assert mon_resp.status_code == 200
    assert mon_resp.json()["live_monitor_enabled"] is True

    learn_resp = client.post("/api/v1/deep-lab/HDFCBANK/learn-now", headers=headers, json={})
    assert learn_resp.status_code == 200
    assert len(learn_resp.json()["learning_reports"]) >= 1

    bt_resp = client.post("/api/v1/deep-lab/HDFCBANK/backtest", headers=headers, json={})
    assert bt_resp.status_code == 200
    assert "total_trades" in bt_resp.json()
