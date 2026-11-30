"""
Unit tests for the Parallel NIFTY 50 Quick Scalp (NIFTY50_SCALP) strategy,
persistent Redis + .env runtime toggle, and isolated 1-slot risk bucket.
"""

from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List
import json
import sys
import types
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from api_bridge.routes.engine_control import get_engine, router as engine_router
from api_bridge.routes.settings_control import router as settings_router
from config.settings import persist_runtime_settings_to_redis, settings, sync_runtime_settings_from_redis
from shared.constants import IST_TZ, KEY_RUNTIME_SETTINGS
from shared.enums import SentinelStatus, Side, Timeframe, TradingMode
from shared.schemas import Candle, NewsSentinelTag, Position, Signal, Tick
from trading_engine.core.event_bus import CandleCloseEvent, EventBus, SignalEvent, TickEvent
from trading_engine.risk.portfolio_risk import PortfolioRiskGatekeeper
from trading_engine.strategy.nifty50_scalper import Nifty50Scalper


def _ist(hour: int, minute: int) -> datetime:
    return datetime(2026, 6, 15, hour, minute, 0, tzinfo=IST_TZ)


def _candle(
    symbol: str,
    tf: Timeframe,
    hour: int,
    minute: int,
    open_p: float,
    high_p: float,
    low_p: float,
    close_p: float,
    vwap: float,
    atr_14: float = 10.0,
    rvol: float = 1.6,
    volume: int = 50000,
) -> Candle:
    return Candle(
        tradingsymbol=symbol,
        timeframe=tf,
        timestamp_ist=_ist(hour, minute),
        open=open_p,
        high=high_p,
        low=low_p,
        close=close_p,
        volume=volume,
        vwap=vwap,
        ema_200=vwap,
        atr_14=atr_14,
        rvol=rvol,
    )


class _DummySentinel:
    def __init__(self, blocked: set[str] | None = None):
        self.blocked = blocked or set()

    def get_effective_risk_multiplier(self, symbol: str) -> NewsSentinelTag:
        if symbol in self.blocked:
            return NewsSentinelTag(
                tradingsymbol=symbol,
                status=SentinelStatus.DO_NOT_TRADE,
                risk_multiplier=0.0,
                reason="Test halt",
                updated_at_ist=_ist(9, 15),
            )
        return NewsSentinelTag(
            tradingsymbol=symbol,
            status=SentinelStatus.NORMAL,
            risk_multiplier=1.0,
            reason="Clear",
            updated_at_ist=_ist(9, 15),
        )


class _FakeRedisStore:
    def __init__(self):
        self.kv: Dict[str, str] = {}

    def get(self, key: str) -> str | None:
        return self.kv.get(key)

    def set(self, key: str, val: str) -> bool:
        self.kv[key] = val
        return True


def test_runtime_toggle_persists_env_and_redis_across_reload(monkeypatch, tmp_path: Path):
    """POST /settings persists enable_nifty50_scalp to .env + Redis and survives state reset."""
    fake_redis = _FakeRedisStore()
    fake_redis_mod = types.ModuleType("redis")
    fake_redis_mod.from_url = lambda *args, **kwargs: fake_redis
    monkeypatch.setitem(sys.modules, "redis", fake_redis_mod)

    temp_env = tmp_path / ".env"
    temp_env.write_text('TRADING_MODE="PAPER"\nENABLE_NIFTY50_SCALP="false"\n', encoding="utf-8")

    cfg_mod = sys.modules["config.settings"]

    orig_persist = cfg_mod.persist_env_updates
    orig_reload = cfg_mod.reload_settings_from_env
    monkeypatch.setattr(cfg_mod, "persist_env_updates", lambda u, env_path=None: orig_persist(u, env_path=temp_env))
    monkeypatch.setattr(cfg_mod, "reload_settings_from_env", lambda env_path=None: orig_reload(env_path=temp_env))
    import api_bridge.routes.settings_control as sc_mod
    monkeypatch.setattr(sc_mod, "persist_env_updates", lambda u, env_path=None: orig_persist(u, env_path=temp_env))
    monkeypatch.setattr(sc_mod, "reload_settings_from_env", lambda env_path=None: orig_reload(env_path=temp_env))

    class _StubRisk:
        tier_name = "PRO_1L"
        allocated_capital = 100000.0
        risk_per_trade_pct = 0.5

    class _StubOM:
        open_positions = {}
        closed_trades = []

    class _StubRunner:
        profiles = {"RELIANCE": True}

    class _StubEngine:
        trading_mode = TradingMode.PAPER
        data_feeder = type("DF", (), {"value": "ZERODHA_KITE"})()
        risk_gatekeeper = _StubRisk()
        order_manager = _StubOM()
        strategy_runner = _StubRunner()
        broker = type("BR", (), {"token_expired": False})()
        is_running = True
        is_booted = True

        def get_lifecycle_milestones(self):
            return {}

        def get_status(self):
            return {
                "trading_mode": "PAPER",
                "data_feeder": "ZERODHA_KITE",
                "is_running": True,
                "is_booted": True,
                "trading_paused": False,
                "capital_tier": "PRO_1L",
                "allocated_capital": 100000.0,
                "paper_balance": 100000.0,
                "risk_per_trade_pct": 0.5,
                "daily_total_mtm": 0.0,
                "daily_realized_pnl": 0.0,
                "kill_switch_active": False,
                "profit_lock_armed": False,
                "token_expired": False,
                "ticker_reconnecting": False,
                "open_positions_count": 0,
                "closed_trades_count": 0,
                "enable_nifty50_scalp": bool(settings.enable_nifty50_scalp),
            }

    app = FastAPI()
    app.include_router(settings_router, prefix="/api/v1")
    app.include_router(engine_router, prefix="/api/v1")
    stub_engine = _StubEngine()
    app.dependency_overrides[get_engine] = lambda: stub_engine

    client = TestClient(app)
    monkeypatch.setattr(settings, "enable_nifty50_scalp", False)

    # Save toggle ON via POST /api/v1/settings
    resp = client.post(
        "/api/v1/settings",
        headers={"X-API-Key": settings.trillionaire_admin_key},
        json={"enable_nifty50_scalp": True},
    )
    assert resp.status_code == 200
    assert resp.json()["settings"]["enable_nifty50_scalp"] is True
    assert 'ENABLE_NIFTY50_SCALP="true"' in temp_env.read_text(encoding="utf-8")
    assert json.loads(fake_redis.kv[KEY_RUNTIME_SETTINGS])["enable_nifty50_scalp"] == "true"

    # Simulate container/memory reset: Redis rehydrates enable_nifty50_scalp back to True on GET /settings
    settings.enable_nifty50_scalp = False
    get_res = client.get("/api/v1/settings", headers={"X-API-Key": settings.trillionaire_admin_key})
    assert get_res.status_code == 200
    assert get_res.json()["enable_nifty50_scalp"] is True

    status_res = client.get("/api/v1/status")
    assert status_res.status_code == 200
    assert status_res.json()["enable_nifty50_scalp"] is True


@pytest.mark.asyncio
async def test_nifty50_scalper_buy_sell_filters_and_cooldown(monkeypatch):
    """Validates toggle gate, universe/price >= 1500, IST windows, BUY/SELL rules, TP/SL, and 15m cooldown."""
    bus = EventBus()
    emitted: List[Signal] = []

    async def _capture(evt: SignalEvent):
        emitted.append(evt.signal)

    bus.subscribe(SignalEvent, _capture)
    scalper = Nifty50Scalper(event_bus=bus, sentinel_orchestrator=_DummySentinel(blocked={"INFY"}))

    # Context candles: NIFTY 50 bullish (> VWAP), RELIANCE bullish M5 (> VWAP), INFY bullish M5
    await bus.publish(CandleCloseEvent(candle=_candle("NIFTY 50", Timeframe.M5, 10, 0, 24000, 24060, 23990, 24050, vwap=24010)))
    await bus.publish(CandleCloseEvent(candle=_candle("RELIANCE", Timeframe.M5, 10, 0, 2990, 3015, 2988, 3010, vwap=2995)))
    await bus.publish(CandleCloseEvent(candle=_candle("SBIN", Timeframe.M5, 10, 0, 795, 805, 792, 802, vwap=798)))
    await bus.publish(CandleCloseEvent(candle=_candle("ZOMATO", Timeframe.M5, 10, 0, 1795, 1810, 1790, 1808, vwap=1800)))
    await bus.publish(CandleCloseEvent(candle=_candle("INFY", Timeframe.M5, 10, 0, 1600, 1615, 1595, 1612, vwap=1602)))

    # 1) Disabled toggle emits nothing even on textbook setup
    monkeypatch.setattr(settings, "enable_nifty50_scalp", False)
    await bus.publish(
        CandleCloseEvent(candle=_candle("RELIANCE", Timeframe.M1, 10, 1, 3001, 3012, 2999.5, 3010, vwap=3000, atr_14=10.0, rvol=1.5))
    )
    assert len(emitted) == 0

    monkeypatch.setattr(settings, "enable_nifty50_scalp", True)

    # 2) Rejected: SBIN < Rs.1500, ZOMATO not NIFTY 50, INFY Sentinel DO_NOT_TRADE
    await bus.publish(CandleCloseEvent(candle=_candle("SBIN", Timeframe.M1, 10, 2, 798.5, 803, 798.2, 802, vwap=798.5, atr_14=4.0, rvol=1.6)))
    await bus.publish(CandleCloseEvent(candle=_candle("ZOMATO", Timeframe.M1, 10, 2, 1801, 1810, 1800, 1808, vwap=1800, atr_14=10.0, rvol=1.6)))
    await bus.publish(CandleCloseEvent(candle=_candle("INFY", Timeframe.M1, 10, 2, 1603, 1612, 1602, 1610, vwap=1602, atr_14=10.0, rvol=1.6)))
    assert len(emitted) == 0

    # 3) Rejected: Outside IST windows (09:20 and 12:30)
    await bus.publish(CandleCloseEvent(candle=_candle("RELIANCE", Timeframe.M1, 9, 20, 3001, 3012, 2999.5, 3010, vwap=3000, atr_14=10.0, rvol=1.5)))
    await bus.publish(CandleCloseEvent(candle=_candle("RELIANCE", Timeframe.M1, 12, 30, 3001, 3012, 2999.5, 3010, vwap=3000, atr_14=10.0, rvol=1.5)))
    assert len(emitted) == 0

    # 4) Valid BUY scalp at 10:05 IST (low 2999.2 is within 0.15 * 10.0 = 1.5 of vwap=3000)
    await bus.publish(TickEvent(tick=Tick(tradingsymbol="RELIANCE", instrument_token=738561, ltp=3010.0, volume=100000, bid=3009.9, ask=3010.1, timestamp_ist=_ist(10, 5))))
    await bus.publish(
        CandleCloseEvent(candle=_candle("RELIANCE", Timeframe.M1, 10, 5, 3000.0, 3012.0, 2999.2, 3010.0, vwap=3000.0, atr_14=10.0, rvol=1.5))
    )
    assert len(emitted) == 1
    buy_sig = emitted[0]
    assert buy_sig.strategy_name == "NIFTY50_SCALP"
    assert buy_sig.side == Side.BUY
    assert buy_sig.target_price == round(3010.0 * 1.0028, 2)
    assert buy_sig.stop_loss == round(3010.0 * (1.0 - 0.0018), 2)

    # 5) 15-min cooldown blocks signal at 10:12 IST, allows at 10:21 IST
    await bus.publish(
        CandleCloseEvent(candle=_candle("RELIANCE", Timeframe.M1, 10, 12, 3000.5, 3012.0, 2999.8, 3010.0, vwap=3000.0, atr_14=10.0, rvol=1.5))
    )
    assert len(emitted) == 1
    await bus.publish(
        CandleCloseEvent(candle=_candle("RELIANCE", Timeframe.M1, 10, 21, 3000.5, 3012.0, 2999.8, 3010.0, vwap=3000.0, atr_14=10.0, rvol=1.5))
    )
    assert len(emitted) == 2

    # 6) Afternoon window (13:30-14:15 IST) SELL scalp via streaming M1 EMA(20)
    await bus.publish(CandleCloseEvent(candle=_candle("NIFTY 50", Timeframe.M5, 13, 40, 24010, 24015, 23940, 23950, vwap=24000)))
    await bus.publish(CandleCloseEvent(candle=_candle("TCS", Timeframe.M5, 13, 40, 3810, 3812, 3780, 3785, vwap=3800)))
    # Seed TCS M1 EMA(20) cleanly around ~3800 then rally into EMA(20) & close red
    await bus.publish(CandleCloseEvent(candle=_candle("TCS", Timeframe.M1, 13, 41, 3802, 3803, 3798, 3800, vwap=3820, atr_14=10.0, rvol=1.0)))
    await bus.publish(CandleCloseEvent(candle=_candle("TCS", Timeframe.M1, 13, 42, 3798, 3799.5, 3788, 3790, vwap=3820, atr_14=10.0, rvol=1.45)))
    assert len(emitted) == 3
    sell_sig = emitted[2]
    assert sell_sig.tradingsymbol == "TCS"
    assert sell_sig.side == Side.SELL
    assert sell_sig.target_price == round(3790.0 * (1.0 - 0.0028), 2)
    assert sell_sig.stop_loss == round(3790.0 * 1.0018, 2)
    assert len(scalper.emitted_signals) == 3


def test_portfolio_risk_isolated_scalp_slot_and_sizing():
    """NIFTY50_SCALP uses a separate 1-slot bucket with 0.20% risk independent of 3 main M5 slots."""
    gatekeeper = PortfolioRiskGatekeeper(trading_mode=TradingMode.PAPER, allocated_capital=200000.0)
    gatekeeper.max_open_positions = 3
    gatekeeper.max_scalp_positions = 1
    gatekeeper.scalp_risk_pct = 0.002  # 0.20% => Rs.400 max risk

    # Occupy all 3 main M5 slots
    for idx, sym in enumerate(["HDFCBANK", "ICICIBANK", "AXISBANK"]):
        gatekeeper.register_position(
            Position(
                tradingsymbol=sym,
                side=Side.BUY,
                quantity=30,
                average_entry_price=1500.0,
                ltp=1500.0,
                stop_loss=1490.0,
                target_price=1520.0,
                strategy_name="TREND_MOMENTUM",
                entry_time=_ist(9, 35 + idx),
            )
        )

    # A 4th main M5 signal must be blocked
    main_sig = Signal(
        signal_id="sig-main-4",
        tradingsymbol="BAJFINANCE",
        parent_index="NIFTY 50",
        side=Side.BUY,
        entry_price=7000.0,
        stop_loss=6965.0,
        target_price=7070.0,
        confidence=0.85,
        strategy_name="TREND_MOMENTUM",
        generated_at_ist=_ist(10, 5),
    )
    assert gatekeeper.calculate_position_size(main_sig) == 0

    # Outside scalp window rejected
    off_window_scalp = Signal(
        signal_id="sig-scalp-off",
        tradingsymbol="RELIANCE",
        parent_index="NIFTY 50",
        side=Side.BUY,
        entry_price=2500.0,
        stop_loss=2495.5,
        target_price=2507.0,
        confidence=0.82,
        strategy_name="NIFTY50_SCALP",
        generated_at_ist=_ist(12, 30),
    )
    assert gatekeeper.calculate_position_size(off_window_scalp) == 0

    # Inside scalp window APPROVED despite all 3 main slots full, sized at 0.20% risk (Rs.400 / Rs.4.5 risk/sh = 88)
    scalp_sig = Signal(
        signal_id="sig-scalp-1",
        tradingsymbol="RELIANCE",
        parent_index="NIFTY 50",
        side=Side.BUY,
        entry_price=2500.0,
        stop_loss=2495.5,
        target_price=2507.0,
        confidence=0.82,
        strategy_name="NIFTY50_SCALP",
        generated_at_ist=_ist(10, 5),
    )
    qty = gatekeeper.calculate_position_size(scalp_sig)
    assert qty == 88

    # Register 1 active scalp position -> 2nd concurrent scalp signal must be blocked
    gatekeeper.register_position(
        Position(
            tradingsymbol="RELIANCE",
            side=Side.BUY,
            quantity=88,
            average_entry_price=2500.0,
            ltp=2500.0,
            stop_loss=2495.5,
            target_price=2507.0,
            strategy_name="NIFTY50_SCALP",
            entry_time=_ist(10, 5),
        )
    )
    second_scalp = Signal(
        signal_id="sig-scalp-2",
        tradingsymbol="TCS",
        parent_index="NIFTY 50",
        side=Side.SELL,
        entry_price=3800.0,
        stop_loss=3806.84,
        target_price=3789.36,
        confidence=0.82,
        strategy_name="NIFTY50_SCALP",
        generated_at_ist=_ist(10, 10),
    )
    assert gatekeeper.calculate_position_size(second_scalp) == 0


@pytest.mark.asyncio
async def test_scalper_cutoff_1430_funnel_logs_and_health(monkeypatch):
    """Validates extended 13:30-14:30 IST cutoff, M1 funnel increments, health.py str fallback, and Enum sync."""
    from collections import deque
    from api_bridge.routes.health import router as health_router
    from trading_engine.core.event_bus import FunnelLogEvent

    # 1) health.py handles raw str trading_mode defensively and Redis sync preserves TradingMode Enum
    fake_redis = _FakeRedisStore()
    fake_redis.kv[KEY_RUNTIME_SETTINGS] = json.dumps({"trading_mode": "PAPER", "enable_early_trend_exit": "true"})
    fake_redis_mod = types.ModuleType("redis")
    fake_redis_mod.from_url = lambda *args, **kwargs: fake_redis
    monkeypatch.setitem(sys.modules, "redis", fake_redis_mod)

    sync_runtime_settings_from_redis()
    assert isinstance(settings.trading_mode, TradingMode)
    assert settings.enable_early_trend_exit is True

    app = FastAPI()
    app.include_router(health_router, prefix="/api/v1")
    client = TestClient(app)
    monkeypatch.setattr(settings, "trading_mode", "PAPER")
    h_res = client.get("/api/v1/health")
    assert h_res.status_code == 200
    assert h_res.json()["trading_mode"] == "PAPER"

    # 2) Extended 14:25 IST scalp window + funnel_metrics + FunnelLogEvent
    monkeypatch.setattr(settings, "enable_nifty50_scalp", True)
    bus = EventBus()
    emitted_signals: List[Signal] = []
    emitted_logs: List[Dict[str, Any]] = []

    async def _on_sig(evt: SignalEvent):
        emitted_signals.append(evt.signal)

    async def _on_log(evt: FunnelLogEvent):
        emitted_logs.append(evt.log)

    bus.subscribe(SignalEvent, _on_sig)
    bus.subscribe(FunnelLogEvent, _on_log)

    stub_runner = types.SimpleNamespace(
        funnel_metrics={"candles_evaluated": 0, "passed_stock_rule": 0, "passed_sector_filter": 0, "signals_emitted": 0},
        funnel_logs=deque(maxlen=100),
    )
    Nifty50Scalper(event_bus=bus, sentinel_orchestrator=_DummySentinel(), strategy_runner=stub_runner)

    await bus.publish(CandleCloseEvent(candle=_candle("NIFTY 50", Timeframe.M5, 14, 20, 24000, 24060, 23990, 24050, vwap=24010)))
    await bus.publish(CandleCloseEvent(candle=_candle("RELIANCE", Timeframe.M5, 14, 20, 2990, 3015, 2988, 3010, vwap=2995)))

    # At 14:25 IST (valid inside extended 13:30-14:30 window)
    await bus.publish(
        CandleCloseEvent(candle=_candle("RELIANCE", Timeframe.M1, 14, 25, 3000.5, 3012.0, 2999.8, 3010.0, vwap=3000.0, atr_14=10.0, rvol=1.5))
    )
    assert len(emitted_signals) == 1
    assert stub_runner.funnel_metrics["candles_evaluated"] >= 1
    assert stub_runner.funnel_metrics["signals_emitted"] == 1
    assert any(row["symbol"] == "RELIANCE" and row["regime"] == "NIFTY50_SCALP" for row in emitted_logs)

    # At 14:31 IST (blocked after 14:30 cutoff)
    await bus.publish(
        CandleCloseEvent(candle=_candle("TCS", Timeframe.M1, 14, 31, 3801.0, 3812.0, 3799.5, 3810.0, vwap=3800.0, atr_14=10.0, rvol=1.5))
    )
    assert len(emitted_signals) == 1

    # Risk gatekeeper accepts 14:25 IST scalp and rejects 14:31 IST
    gk = PortfolioRiskGatekeeper(trading_mode=TradingMode.PAPER, allocated_capital=200000.0)
    assert gk.calculate_position_size(emitted_signals[0]) > 0
    late_sig = Signal(
        signal_id="sig-late",
        tradingsymbol="HDFCBANK",
        parent_index="NIFTY 50",
        side=Side.BUY,
        entry_price=1600.0,
        stop_loss=1597.12,
        target_price=1604.48,
        confidence=0.82,
        strategy_name="NIFTY50_SCALP",
        generated_at_ist=_ist(14, 31),
    )
    assert gk.calculate_position_size(late_sig) == 0


@pytest.mark.asyncio
async def test_stock_details_endpoint_and_early_trend_exit(monkeypatch):
    """Verifies GET /stocks/{symbol}/details payload and Early Trend-Break Exit on M5 close."""
    from shared.enums import ClusterRegime
    from shared.schemas import StockProfile
    from trading_engine.core.event_bus import EarlyExitEvent
    from trading_engine.data.candle_aggregator import CandleAggregator
    from trading_engine.strategy.live_runner import LiveStrategyRunner

    # 1) Stock details endpoint
    agg = CandleAggregator(event_bus=EventBus())
    st = agg.get_state("HDFCBANK", Timeframe.M5)
    st.prev_close = 1620.0
    st.ema_200 = 1605.0
    m5_c = _candle("HDFCBANK", Timeframe.M5, 10, 0, 1625.0, 1645.0, 1618.0, 1640.0, vwap=1630.0, volume=125000)
    agg._latest_closed_candles[("HDFCBANK", Timeframe.M5)] = m5_c
    agg.candle_history[("HDFCBANK", Timeframe.M5)] = [m5_c]

    class _StubKite:
        def quote(self, instruments):
            return {
                "NSE:HDFCBANK": {
                    "last_price": 1642.5,
                    "volume": 2500000,
                    "ohlc": {"open": 1625.0, "high": 1648.0, "low": 1617.0, "close": 1620.0},
                }
            }

        def historical_data(self, token, start, end, interval):
            return [{"high": 1790.0, "low": 1390.0}, {"high": 1750.0, "low": 1410.0}]

    class _StubSentinelObj:
        def get_effective_risk_multiplier(self, sym):
            return NewsSentinelTag(tradingsymbol=sym, status=SentinelStatus.NORMAL, risk_multiplier=1.0, reason="Clear", updated_at_ist=_ist(9, 15))

        async def get_sentinel_summary_async(self):
            return {
                "headlines": [
                    {"title": "HDFCBANK quarterly deposit growth beats consensus", "summary": "Strong retail deposits", "source": "ET", "time": "10:15 IST", "category": "BANKING"},
                    {"title": "Crude oil eases slightly", "summary": "Brent flat", "source": "Reuters", "time": "09:45 IST", "category": "MACRO"},
                ]
            }

    profile = StockProfile(
        tradingsymbol="HDFCBANK",
        instrument_token=341249,
        parent_index="NIFTY BANK",
        index_token=260105,
        cluster_regime=ClusterRegime.TREND_MOMENTUM,
        beta_5y=1.05,
        adr_pct=1.8,
        atr_multiplier_sl=1.5,
        atr_multiplier_tp=3.0,
        min_rvol_threshold=1.5,
        oos_sharpe=1.4,
        oos_profit_factor=1.6,
        is_active=True,
    )

    class _MockEngine:
        candle_aggregator = agg
        instrument_sync = None
        sentinel = _StubSentinelObj()
        broker = types.SimpleNamespace(kite=_StubKite(), latest_ticks={})
        order_manager = types.SimpleNamespace(_latest_ticks={})
        strategy_runner = types.SimpleNamespace(profiles={"HDFCBANK": profile}, _latest_candles={}, _latest_ticks={})

    app = FastAPI()
    app.include_router(engine_router, prefix="/api/v1")
    app.dependency_overrides[get_engine] = lambda: _MockEngine()
    client = TestClient(app)

    det_res = client.get("/api/v1/stocks/HDFCBANK/details")
    assert det_res.status_code == 200
    body = det_res.json()
    assert body["symbol"] == "HDFCBANK"
    assert body["ltp"] == 1642.5
    assert body["prev_close"] == 1620.0
    assert body["open"] == 1625.0
    assert body["high"] == 1648.0
    assert body["low"] == 1617.0
    assert body["week_52_high"] == 1790.0
    assert body["week_52_low"] == 1390.0
    assert body["vwap"] == 1630.0
    assert body["parent_index"] == "NIFTY BANK"
    assert body["news"][0]["matched_symbol"] is True

    # 2) Early Trend-Break Exit on M5 close
    bus = EventBus()
    exits: List[EarlyExitEvent] = []

    async def _cap_exit(evt: EarlyExitEvent):
        exits.append(evt)

    bus.subscribe(EarlyExitEvent, _cap_exit)
    runner = LiveStrategyRunner(
        event_bus=bus,
        profiles={"HDFCBANK": profile},
        sentinel_orchestrator=_DummySentinel(),
    )
    runner.open_positions = {
        "HDFCBANK": Position(
            tradingsymbol="HDFCBANK",
            side=Side.BUY,
            quantity=50,
            average_entry_price=1635.0,
            ltp=1635.0,
            stop_loss=1615.0,
            target_price=1675.0,
            strategy_name="TREND_MOMENTUM",
            entry_time=_ist(9, 45),
        )
    }

    # Toggle OFF: crossing below VWAP + flipped sector does NOT trigger exit
    monkeypatch.setattr(settings, "enable_early_trend_exit", False)
    await bus.publish(CandleCloseEvent(candle=_candle("NIFTY BANK", Timeframe.M5, 10, 5, 49000, 49020, 48800, 48850, vwap=48950)))
    await bus.publish(CandleCloseEvent(candle=_candle("HDFCBANK", Timeframe.M5, 10, 5, 1632, 1634, 1624, 1625, vwap=1630)))
    assert len(exits) == 0

    # Toggle ON: emits EarlyExitEvent("EARLY_TREND_EXIT")
    monkeypatch.setattr(settings, "enable_early_trend_exit", True)
    await bus.publish(CandleCloseEvent(candle=_candle("HDFCBANK", Timeframe.M5, 10, 10, 1626, 1629, 1620, 1622, vwap=1630)))
    assert len(exits) == 1
    assert exits[0].symbol == "HDFCBANK"
    assert exits[0].reason == "EARLY_TREND_EXIT"
